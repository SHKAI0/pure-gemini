from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ag_v4_lib.git_ops import (
    FastTreeHasher,
    list_all_verify_inputs,
    resolve_safe_repo_path,
    sh_git,
    validate_layout_dirs,
)
from ag_v4_lib.review_board import (
    load_review_feedback,
    parse_unified_diff,
    resolve_review_feedback,
)
from ag_v4_lib.sqlite_index import (
    IncrementalCodeIndex,
    PersistentRepoMemory,
    load_active_repo_rules,
)


class TestSecurityAndGitOps(unittest.TestCase):
    def test_validate_layout_dirs_rejects_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            wt = root / "wt"
            nested_ctl = wt / "ctl"
            st = root / "state"
            with self.assertRaises(ValueError):
                validate_layout_dirs(wt, nested_ctl, st)

    def test_resolve_safe_repo_path_defenses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            (root / "ok.py").write_text("x = 1\n", encoding="utf-8")
            os.symlink("/etc/hosts", root / "evil_link.py")

            self.assertEqual(resolve_safe_repo_path(root, "ok.py"), root / "ok.py")
            for bad in ("-option.py", "../outside.py", "/etc/passwd", ".git/config", "evil_link.py"):
                with self.assertRaises(ValueError):
                    resolve_safe_repo_path(root, bad, must_exist=False)

    def test_fast_tree_hasher_detects_dirty_and_untracked_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp).resolve()
            sh_git(["init", "-q"], cwd=repo)
            sh_git(["config", "user.email", "test@users.noreply.github.com"], cwd=repo)
            sh_git(["config", "user.name", "Tester"], cwd=repo)
            (repo / "a.py").write_text("val = 1\n", encoding="utf-8")
            sh_git(["add", "a.py"], cwd=repo)
            sh_git(["commit", "-q", "-m", "init"], cwd=repo)

            hasher = FastTreeHasher()
            h1 = hasher.compute(repo, repo / ".git")
            h1_cached = hasher.compute(repo, repo / ".git")
            self.assertEqual(h1, h1_cached)

            (repo / "a.py").write_text("val = 2\n", encoding="utf-8")
            h2 = hasher.compute(repo, repo / ".git")
            self.assertNotEqual(h1, h2)

            (repo / "untracked.txt").write_text("hello\n", encoding="utf-8")
            h3 = hasher.compute(repo, repo / ".git")
            self.assertNotEqual(h2, h3)


class TestSqliteIndexAndMemory(unittest.TestCase):
    def test_incremental_ast_barrel_tsconfig_and_dual_fts5(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo = root / "repo"
            db_path = root / "state" / "code_index.db"
            repo.mkdir()
            sh_git(["init", "-q"], cwd=repo)

            (repo / "tsconfig.json").write_text(
                json.dumps({"compilerOptions": {"baseUrl": ".", "paths": {"@shared/*": ["web/shared/*"]}}}),
                encoding="utf-8",
            )
            (repo / "pkg").mkdir()
            (repo / "pkg" / "engine.py").write_text(
                "class PricingEngine:\n"
                "    def computeNetInvoiceTotal(self, cents: int) -> int:\n"
                "        return cents\n",
                encoding="utf-8",
            )
            (repo / "pkg" / "__init__.py").write_text("from .engine import PricingEngine\n", encoding="utf-8")
            (repo / "caller.py").write_text("from pkg import PricingEngine\n", encoding="utf-8")
            (repo / "web" / "shared").mkdir(parents=True)
            (repo / "web" / "shared" / "fmt.ts").write_text("export function fmtCurrency(n: number) { return String(n); }\n", encoding="utf-8")
            (repo / "web" / "view.ts").write_text("import { fmtCurrency } from '@shared/fmt';\n", encoding="utf-8")

            idx = IncrementalCodeIndex(db_path)
            try:
                rels = list_all_verify_inputs(repo)
                graph, errs, stats1 = idx.sync_worktree(repo, rels)
                self.assertEqual(errs, [])
                self.assertEqual(stats1["reparsed"], 5)
                self.assertIn("pkg/engine.py", graph["caller.py"]["imports"])
                self.assertIn("caller.py", graph["pkg/engine.py"]["imported_by"])
                self.assertIn("web/shared/fmt.ts", graph["web/view.ts"]["imports"])

                # Modify only caller.py -> reparsed must be 1
                time.sleep(0.01)
                (repo / "caller.py").write_text("from pkg import PricingEngine\n# updated\n", encoding="utf-8")
                _, _, stats2 = idx.sync_worktree(repo, rels)
                self.assertEqual(stats2["reparsed"], 1)
                self.assertEqual(stats2["cache_hits"], 4)

                # Trigram substring query on camelCase method
                hits = idx.search_code("NetInvoice", limit=5)
                self.assertTrue(any("computeNetInvoiceTotal" in h["symbol"] for h in hits))
            finally:
                idx.close()

    def test_persistent_memory_and_repo_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            st_root = root / "state_root"
            wt = root / "wt"
            (wt / ".agents" / "rules").mkdir(parents=True)
            (wt / ".agents" / "rules" / "r1.md").write_text("---\ntrigger: always_on\n---\nGlobal rule text.", encoding="utf-8")
            (wt / ".agents" / "rules" / "r2.md").write_text("---\ntrigger: glob\nglobs: ui/*\n---\nUI glob rule.", encoding="utf-8")

            rules_no_ui = load_active_repo_rules(wt, ["backend/api.py"])
            self.assertEqual(len(rules_no_ui), 1)
            rules_with_ui = load_active_repo_rules(wt, ["ui/button.tsx"])
            self.assertEqual(len(rules_with_ui), 2)

            mem1 = PersistentRepoMemory(st_root, "repo-uid-demo")
            mem1.remember("dec-rule", "Use Decimal", "Never use float for money", "billing/*.py")
            mem1.close()

            mem2 = PersistentRepoMemory(st_root, "repo-uid-demo")
            try:
                recalled = mem2.recall(active_files=["billing/tax.py"])
                self.assertEqual(len(recalled), 1)
                self.assertEqual(recalled[0]["key_id"], "dec-rule")
            finally:
                mem2.close()


class TestReviewBoard(unittest.TestCase):
    def test_diff_parser_and_feedback_lifecycle(self) -> None:
        sample_diff = (
            "diff --git a/app.py b/app.py\n"
            "index 1111111..2222222 100644\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1,2 +1,3 @@\n"
            " x = 1\n"
            "-y = 2\n"
            "+y = 3\n"
            "+z = 4\n"
        )
        parsed = parse_unified_diff(sample_diff, {"app.py": {"imported_by": ["main.py"]}})
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["added"], 2)
        self.assertEqual(parsed[0]["deleted"], 1)
        self.assertEqual(parsed[0]["imported_by"], ["main.py"])

        with tempfile.TemporaryDirectory() as tmp:
            ctl = pathlib.Path(tmp).resolve()
            (ctl / "REVIEW_FEEDBACK.json").write_text(
                json.dumps({
                    "decision": "changes_requested",
                    "comments": [{"id": "c1", "file": "app.py", "line": 2, "severity": "must_fix", "body": "Fix y", "status": "open"}],
                }),
                encoding="utf-8",
            )
            fb1 = load_review_feedback(ctl)
            self.assertTrue(fb1["blocks_checkpoint"])

            rc, _ = resolve_review_feedback(ctl, ["c1"], note="Fixed")
            self.assertEqual(rc, 0)
            fb2 = load_review_feedback(ctl)
            self.assertFalse(fb2["blocks_checkpoint"])


class TestAuditRegressionsRollbackAndArchive(unittest.TestCase):
    def test_rollback_epoch_preserves_leading_space_and_verifies_tar_backup(self) -> None:
        import tarfile
        from ag_v3_lib.runner_core import V3Runner
        from ag_v4_lib.git_ops import parse_porcelain_z, provision_workspace_slot
        from ag_v4_lib.runner_v4 import V4Runner

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            main_repo = root / "main_repo"
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            main_repo.mkdir()
            sh_git(["init", "-q", "-b", "main"], cwd=main_repo)
            sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=main_repo)
            sh_git(["config", "user.name", "CIRunner"], cwd=main_repo)
            (main_repo / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
            (main_repo / "dir with space").mkdir()
            (main_repo / "dir with space" / "note.txt").write_text("clean\n", encoding="utf-8")
            sh_git(["add", "-A"], cwd=main_repo)
            sh_git(["commit", "-q", "-m", "init"], cwd=main_repo)

            wt, ctl, st = provision_workspace_slot(main_repo, ws_root, st_root, "feat/rb", "rb-slot")
            runner = V4Runner(wt, ctl, st, "none", main_repo=main_repo, workspaces_root=ws_root, state_root=st_root, quiet=True)
            try:
                (wt / "sample.py").write_text("VALUE = 999\n", encoding="utf-8")
                (wt / "dir with space" / "note.txt").write_text("updated\n", encoding="utf-8")

                _, raw_st = sh_git(["status", "--porcelain=v1"], cwd=wt)
                self.assertTrue(raw_st.startswith(" M "), f"Leading space lost: {raw_st!r}")
                self.assertEqual(
                    sorted((xy, rel) for xy, rel, _ in parse_porcelain_z(wt, untracked_all=True)),
                    [(" M", "dir with space/note.txt"), (" M", "sample.py")],
                )
                self.assertEqual(runner.current_dirty_files(), ["dir with space/note.txt", "sample.py"])

                rc_rb, out_rb = runner.execute_payload("t1_0001", {"action": "rollback_epoch"})
                self.assertEqual(rc_rb, 0, out_rb)
                self.assertIn("2 files archived", out_rb)
                self.assertEqual((wt / "sample.py").read_text(encoding="utf-8"), "VALUE = 1\n")

                tars = list((st / "backups").glob("epoch_rollback_*.tar"))
                self.assertEqual(len(tars), 1)
                with tarfile.open(tars[0], "r") as tf:
                    self.assertEqual(sorted(tf.getnames()), ["dir with space/note.txt", "sample.py"])
                    extracted = tf.extractfile("sample.py")
                    assert extracted is not None
                    self.assertEqual(extracted.read().decode("utf-8"), "VALUE = 999\n")
            finally:
                runner.close()

            wt3, ctl3, st3 = provision_workspace_slot(main_repo, ws_root, st_root, "feat/rb3", "rb3-slot")
            r3 = V3Runner(wt3, ctl3, st3, "none", main_repo=main_repo, workspaces_root=ws_root, quiet=True)
            try:
                (wt3 / "sample.py").write_text("VALUE = 555\n", encoding="utf-8")
                rc3, out3 = r3.execute_payload("t1_0001", {"action": "rollback_epoch"})
                self.assertEqual(rc3, 0, out3)
                self.assertIn("1 files archived", out3)
            finally:
                r3.close()

    def test_hermetic_archive_blocks_committed_symlinks_escaping_snapshot(self) -> None:
        from ag_v4_lib.git_ops import provision_workspace_slot
        from ag_v4_lib.runner_v4 import V4Runner

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            main_repo = root / "main_repo"
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            main_repo.mkdir()
            sh_git(["init", "-q", "-b", "main"], cwd=main_repo)
            sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=main_repo)
            sh_git(["config", "user.name", "CIRunner"], cwd=main_repo)
            (main_repo / ".gitignore").write_text("ignored_fixture.txt\n", encoding="utf-8")
            (main_repo / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
            (main_repo / "test_sample.py").write_text(
                "import unittest, sample\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(sample.VALUE, 1)\n",
                encoding="utf-8",
            )
            sh_git(["add", "-A"], cwd=main_repo)
            sh_git(["commit", "-q", "-m", "init"], cwd=main_repo)
            ignored_file = main_repo / "ignored_fixture.txt"
            ignored_file.write_text("MAIN_REPO_IGNORED\n", encoding="utf-8")

            wt, ctl, st = provision_workspace_slot(main_repo, ws_root, st_root, "feat/sym", "sym-slot")
            runner = V4Runner(
                wt,
                ctl,
                st,
                f"{sys.executable} -m unittest discover -s . -p 'test_*.py' -q",
                main_repo=main_repo,
                workspaces_root=ws_root,
                state_root=st_root,
                quiet=True,
            )
            try:
                _, pre_head = sh_git(["rev-parse", "HEAD"], cwd=wt)

                os.symlink(str(ignored_file), wt / "abs_ref.txt")
                (wt / "test_sample.py").write_text(
                    "import pathlib, unittest\nclass T(unittest.TestCase):\n"
                    "    def test_read(self): self.assertIn('MAIN_REPO_IGNORED', pathlib.Path('abs_ref.txt').read_text())\n",
                    encoding="utf-8",
                )
                rc_v1, _ = runner.execute_payload("t1_0001", {"action": "verify", "recipe_id": "full"})
                self.assertEqual(rc_v1, 0)
                rc_cp1, out_cp1 = runner.execute_payload("t1_0002", {"action": "checkpoint", "msg": "abs symlink"})
                self.assertEqual(rc_cp1, 1)
                self.assertIn("ARCHIVE_SYMLINK_ESCAPE", out_cp1)
                _, head_now = sh_git(["rev-parse", "HEAD"], cwd=wt)
                self.assertEqual(head_now, pre_head)

                (wt / "abs_ref.txt").unlink()
                os.symlink(os.path.relpath(ignored_file, wt), wt / "rel_ref.txt")
                (wt / "test_sample.py").write_text(
                    "import pathlib, unittest\nclass T(unittest.TestCase):\n"
                    "    def test_read(self): self.assertIn('MAIN_REPO_IGNORED', pathlib.Path('rel_ref.txt').read_text())\n",
                    encoding="utf-8",
                )
                rc_v2, _ = runner.execute_payload("t1_0003", {"action": "verify", "recipe_id": "full"})
                self.assertEqual(rc_v2, 0)
                rc_cp2, out_cp2 = runner.execute_payload("t1_0004", {"action": "checkpoint", "msg": "rel symlink"})
                self.assertEqual(rc_cp2, 1)
                self.assertIn("ARCHIVE_SYMLINK_ESCAPE", out_cp2)

                (wt / "rel_ref.txt").unlink()
                os.symlink("sample.py", wt / "alias_mod.py")
                (wt / "test_sample.py").write_text(
                    "import unittest, alias_mod\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(alias_mod.VALUE, 1)\n",
                    encoding="utf-8",
                )
                rc_v3, _ = runner.execute_payload("t1_0005", {"action": "verify", "recipe_id": "full"})
                self.assertEqual(rc_v3, 0)
                rc_cp3, out_cp3 = runner.execute_payload("t1_0006", {"action": "checkpoint", "msg": "internal symlink"})
                self.assertEqual(rc_cp3, 0, out_cp3)
                self.assertIn("HERMETIC_PURE_ARCHIVE", out_cp3)
            finally:
                runner.close()

    def test_v412_rollback_leading_space_untracked_does_not_delete_tracked_file(self) -> None:
        import tarfile
        from ag_v3_lib.runner_core import V3Runner
        from ag_v4_lib.git_ops import provision_workspace_slot
        from ag_v4_lib.runner_v4 import V4Runner

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            main_repo = root / "main_repo"
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            main_repo.mkdir()
            sh_git(["init", "-q", "-b", "main"], cwd=main_repo)
            sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=main_repo)
            sh_git(["config", "user.name", "CIRunner"], cwd=main_repo)
            (main_repo / "foo.py").write_text("TRACKED_FOO = 1\n", encoding="utf-8")
            sh_git(["add", "-A"], cwd=main_repo)
            sh_git(["commit", "-q", "-m", "init"], cwd=main_repo)

            wt, ctl, st = provision_workspace_slot(main_repo, ws_root, st_root, "feat/space-untracked", "sp-slot")
            runner = V4Runner(wt, ctl, st, "none", main_repo=main_repo, workspaces_root=ws_root, state_root=st_root, quiet=True)
            try:
                # Create untracked `" foo.py"` with a leading space right next to tracked `"foo.py"`
                spaced_file = wt / " foo.py"
                spaced_file.write_text("UNTRACKED_SPACED = 2\n", encoding="utf-8")

                rc_rb, out_rb = runner.execute_payload("t1_0001", {"action": "rollback_epoch"})
                self.assertEqual(rc_rb, 0, out_rb)
                self.assertTrue((wt / "foo.py").is_file(), "Tracked `foo.py` must NEVER be deleted!")
                self.assertEqual((wt / "foo.py").read_text(encoding="utf-8"), "TRACKED_FOO = 1\n")
                self.assertFalse(spaced_file.exists(), "Untracked ` foo.py` must be removed cleanly!")

                tars = list((st / "backups").glob("epoch_rollback_*.tar"))
                self.assertEqual(len(tars), 1)
                with tarfile.open(tars[0], "r") as tf:
                    self.assertEqual(tf.getnames(), [" foo.py"])
            finally:
                runner.close()

            # Verify repo-internal V3Runner parity on `" foo.py"`
            wt3, ctl3, st3 = provision_workspace_slot(main_repo, ws_root, st_root, "feat/space-v3", "sp-v3")
            r3 = V3Runner(wt3, ctl3, st3, "none", main_repo=main_repo, workspaces_root=ws_root, quiet=True)
            try:
                (wt3 / " foo.py").write_text("V3_SPACED = 3\n", encoding="utf-8")
                rc3, _ = r3.execute_payload("t1_0001", {"action": "rollback_epoch"})
                self.assertEqual(rc3, 0)
                self.assertTrue((wt3 / "foo.py").is_file())
                self.assertFalse((wt3 / " foo.py").exists())
            finally:
                r3.close()

    def test_v412_pre_commit_review_includes_untracked_new_files_without_index_mutation(self) -> None:
        from ag_v4_lib.git_ops import list_staged_files_z, provision_workspace_slot
        from ag_v4_lib.runner_v4 import V4Runner

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            main_repo = root / "main_repo"
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            main_repo.mkdir()
            sh_git(["init", "-q", "-b", "main"], cwd=main_repo)
            sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=main_repo)
            sh_git(["config", "user.name", "CIRunner"], cwd=main_repo)
            (main_repo / "base.py").write_text("BASE = 1\n", encoding="utf-8")
            sh_git(["add", "-A"], cwd=main_repo)
            sh_git(["commit", "-q", "-m", "init"], cwd=main_repo)

            wt, ctl, st = provision_workspace_slot(main_repo, ws_root, st_root, "feat/review-untracked", "rev-slot")
            runner = V4Runner(wt, ctl, st, "none", main_repo=main_repo, workspaces_root=ws_root, state_root=st_root, quiet=True)
            try:
                (wt / "new_module.py").write_text("def brand_new_helper() -> int:\n    return 777\n", encoding="utf-8")

                rc_rr, _ = runner.execute_payload("t1_0001", {"action": "render_review", "include_worktree": True})
                self.assertEqual(rc_rr, 0)
                html_txt = (ctl / "REVIEW_DIFF.html").read_text(encoding="utf-8")
                self.assertIn("new_module.py", html_txt)
                self.assertIn("brand_new_helper", html_txt)

                rc_eb, _ = runner.execute_payload("t1_0002", {"action": "export_review_bundle", "include_uncommitted": True})
                self.assertEqual(rc_eb, 0)
                bundle_txt = (ctl / "DIFF_BUNDLE.md").read_text(encoding="utf-8")
                self.assertIn("new_module.py", bundle_txt)
                self.assertIn("+def brand_new_helper() -> int:", bundle_txt)

                # Confirm zero mutation of `.git/index`
                self.assertEqual(list_staged_files_z(wt), [])
            finally:
                runner.close()


if __name__ == "__main__":
    unittest.main()
