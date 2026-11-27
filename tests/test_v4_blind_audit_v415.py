from __future__ import annotations

import json
import os
import pathlib
import stat
import sys
import tarfile
import tempfile
import types
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ag_v4_lib
from ag_v3_lib.hermetic_git import provision_workspace_slot as v3_provision_slot
from ag_v3_lib.runner_core import V3Runner
from ag_v4_lib.git_ops import (
    FastTreeHasher,
    atomic_write_json,
    host_breakout_env,
    provision_workspace_slot,
    run_cmd_stages_bounded,
    sh_git,
)
from ag_v4_lib.review_board import generate_review_diff_html, parse_unified_diff
from ag_v4_lib.runner_v4 import V4Runner
from ag_v4_lib.sqlite_index import IncrementalCodeIndex, PersistentRepoMemory, _load_tsconfig_aliases
from ag_v4_lib.supervisor import (
    RUNTIME_PKG_DIR,
    GlobalSupervisor,
    _build_macos_seatbelt_profile,
    _is_standard_preset_recipe,
    check_argv_safety,
    redact_secrets,
)
from ag_v4_lib.ui_probe import probe_frontend_target
from pure_gemini_runner import BridgeRunner, resolve_safe_repo_path as v2_resolve_safe_path


class TestBlindAuditV415Closures(unittest.TestCase):
    def _init_repo(self, path: pathlib.Path, marker: str = "1") -> None:
        path.mkdir(parents=True, exist_ok=True)
        sh_git(["init", "-q", "-b", "main"], cwd=path)
        sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=path)
        sh_git(["config", "user.name", "CIRunner"], cwd=path)
        (path / "mod.py").write_text(f"VAL = {marker}\n", encoding="utf-8")
        (path / "test_mod.py").write_text(
            f"import unittest, mod\nclass T(unittest.TestCase):\n    def test_v(self): self.assertEqual(mod.VAL, {marker})\n",
            encoding="utf-8",
        )
        sh_git(["add", "-A"], cwd=path)
        sh_git(["commit", "-q", "-m", "init"], cwd=path)

    def test_p1_1_seatbelt_runtime_pkg_dot_local_cargo_and_worktree_git_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            repo_a = root / "repo_a"
            self._init_repo(repo_a, "11")

            sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                for bad_cwd in ("~/.local", "~/.cargo", str(RUNTIME_PKG_DIR)):
                    with self.assertRaises(ValueError, msg=f"Expected cwd blocked: {bad_cwd}"):
                        sup._validate_host_cwd(bad_cwd)

                wt, _, _ = provision_workspace_slot(repo_a, ws_root, st_root, "feat/sb415", "sb415")
                atomic_write_json(st_root / "sb415" / "binding.json", {"repo": str(wt), "main_repo": str(repo_a)})
                sb = _build_macos_seatbelt_profile(wt, st_root, ws_root=ws_root)
                allow_wt_idx = sb.find(f'(allow file-write* (subpath "{wt}"))')
                self.assertGreater(allow_wt_idx, 0)
                # Worktree `.git` pointer file MUST be explicitly denied after `allow`
                deny_wt_git_ptr = sb.find(f'(deny file-write* (literal "{wt / ".git"}"))')
                deny_rt_pkg = sb.find(f'(deny file-write* (subpath "{RUNTIME_PKG_DIR}"))')
                self.assertGreater(deny_wt_git_ptr, allow_wt_idx)
                self.assertGreater(deny_rt_pkg, allow_wt_idx)
                self.assertIn(".local", sb)
                self.assertIn(".cargo", sb)
                self.assertIn("/\\.git/worktrees/[^/]+/(config|commondir|gitdir)", sb)

                # Verify real `git status` inside bound worktree still works cleanly through `host_exec`
                rc_st, out_st = sup.execute_supervisor_payload(
                    "sup_wt_git",
                    {"action": "host_exec", "cwd": str(wt), "argv": ["git", "status", "-s"]},
                )
                self.assertEqual(rc_st, 0, out_st)
            finally:
                sup.close()

    def test_p1_2_probe_ui_loopback_gate_asset_escape_abort_and_no_file_access_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            wt = root / "wt"
            ctl = root / "ctl"
            wt.mkdir()
            ctl.mkdir()
            (root / "outside.js").write_text("window.LEAK = 1;\n", encoding="utf-8")

            # 1. Remote HTTP/HTTPS target is rejected; loopback is accepted up to browser check
            rc_rem, out_rem = probe_frontend_target(wt, ctl, "r1", "https://example.com/app")
            self.assertEqual(rc_rem, 1)
            self.assertIn("SECURITY_REJECTED", out_rem)

            # 2. Escaping relative asset or symlink asset aborts in Stage 1 BEFORE Stage 2 browser launch
            (wt / "bad.html").write_text('<!doctype html><script src="../outside.js"></script>', encoding="utf-8")
            with mock.patch("ag_v4_lib.ui_probe.discover_chromium_binary", return_value="/fake/chrome"), mock.patch(
                "ag_v4_lib.ui_probe.subprocess.run"
            ) as mock_run:
                rc_esc, out_esc = probe_frontend_target(wt, ctl, "r2", "bad.html")
                self.assertEqual(rc_esc, 1)
                self.assertIn("SECURITY_REJECTED", out_esc)
                self.assertIn("[ASSET_ESCAPE]", out_esc)
                mock_run.assert_not_called()

            # 3. Valid HTML invokes Chromium WITHOUT `--allow-file-access-from-files`
            (wt / "ok.html").write_text("<!doctype html><title>OK</title><main>Hello</main>", encoding="utf-8")
            recorded_cmds: list[list[str]] = []

            def fake_chrome(cmd, *args, **kwargs):
                recorded_cmds.append(list(cmd))
                for tok in cmd:
                    if str(tok).startswith("--screenshot="):
                        pathlib.Path(str(tok).split("=", 1)[1]).write_bytes(b"\x89PNG\r\n")
                return types.SimpleNamespace(returncode=0, stdout="<html><body>Hello</body></html>", stderr="")

            with mock.patch("ag_v4_lib.ui_probe.discover_chromium_binary", return_value="/fake/chrome"), mock.patch(
                "ag_v4_lib.ui_probe.subprocess.run", side_effect=fake_chrome
            ):
                rc_ok, out_ok = probe_frontend_target(wt, ctl, "r3", "ok.html")
                self.assertEqual(rc_ok, 0, out_ok)
                self.assertGreaterEqual(len(recorded_cmds), 2)
                for c in recorded_cmds:
                    self.assertNotIn("--allow-file-access-from-files", c)

    def test_p1_3_tracked_vendor_and_build_files_hash_backup_and_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            main_repo = root / "main_repo"
            ws_root = root / "ws"
            st_root = root / "st"
            self._init_repo(main_repo, "5")
            (main_repo / "vendor" / "sdk").mkdir(parents=True)
            (main_repo / "vendor" / "sdk" / "lib.py").write_text("SDK_VER = 1\n", encoding="utf-8")
            (main_repo / "build").mkdir()
            (main_repo / "build" / " tracked_cfg.json").write_text('{"opt": true}\n', encoding="utf-8")
            sh_git(["add", "-f", "vendor/sdk/lib.py", "build/ tracked_cfg.json"], cwd=main_repo)
            sh_git(["commit", "-q", "-m", "commit tracked vendor and build files"], cwd=main_repo)

            wt, ctl, st = provision_workspace_slot(main_repo, ws_root, st_root, "feat/vendor", "vendor-slot")
            verify_cmd = f"{sys.executable} -m unittest discover -s . -p 'test_*.py' -q"
            runner = V4Runner(wt, ctl, st, verify_cmd=verify_cmd, main_repo=main_repo, workspaces_root=ws_root, state_root=st_root, quiet=True)
            try:
                rc_v1, _ = runner.execute_payload("r1", {"action": "verify", "recipe_id": "full"})
                self.assertEqual(rc_v1, 0)
                hash_clean = runner.current_tree_hash()

                # Edit tracked `vendor/sdk/lib.py`: tree_hash MUST change and verify_state MUST become STALE!
                (wt / "vendor" / "sdk" / "lib.py").write_text("SDK_VER = 2\n", encoding="utf-8")
                hash_dirty = runner.current_tree_hash()
                self.assertNotEqual(hash_clean, hash_dirty)
                ok_fresh, reason_fresh = runner.is_fresh_full_pass()
                self.assertFalse(ok_fresh)
                self.assertIn("STALE", reason_fresh)

                # Rollback epoch: modified `vendor/sdk/lib.py` MUST be backed up in `.tar` before restoring HEAD!
                rc_rb, out_rb = runner.execute_payload("r2", {"action": "rollback_epoch"})
                self.assertEqual(rc_rb, 0, out_rb)
                self.assertEqual((wt / "vendor" / "sdk" / "lib.py").read_text(encoding="utf-8"), "SDK_VER = 1\n")
                tars = sorted((st / "backups").glob("epoch_rollback_*.tar"))
                self.assertEqual(len(tars), 1)
                with tarfile.open(tars[0], "r") as tf:
                    self.assertIn("vendor/sdk/lib.py", tf.getnames())

                # Edit tracked `vendor/sdk/lib.py` + create untracked `build/untracked_artifact.bin` + `__pycache__/x.pyc`
                (wt / "vendor" / "sdk" / "lib.py").write_text("SDK_VER = 3\n", encoding="utf-8")
                (wt / "build" / "untracked_artifact.bin").write_text("ephemeral\n", encoding="utf-8")
                (wt / "__pycache__").mkdir(exist_ok=True)
                (wt / "__pycache__" / "x.pyc").write_bytes(b"00")

                rc_v2, _ = runner.execute_payload("r3", {"action": "verify", "recipe_id": "full"})
                self.assertEqual(rc_v2, 0)
                rc_cp, out_cp = runner.execute_payload("r4", {"action": "checkpoint", "msg": "update tracked vendor"})
                self.assertEqual(rc_cp, 0, out_cp)

                _, committed_files = sh_git(["show", "--name-only", "--format=", "HEAD"], cwd=wt)
                self.assertIn("vendor/sdk/lib.py", committed_files.splitlines())
                self.assertNotIn("build/untracked_artifact.bin", committed_files.splitlines())
                self.assertNotIn("__pycache__/x.pyc", committed_files.splitlines())
            finally:
                runner.close()

    def test_p1_4_standard_double_dash_stored_recipe_recheck_and_argv_safety(self) -> None:
        for bad_preset in (
            "go test --exec=/bin/echo ./...",
            "go test --toolexec /bin/echo ./...",
            "go test --overlay=/tmp/ov.json ./...",
            "go test -C .. ./...",
            "pytest -cother.ini",
            "pytest -okey=val",
            "pytest -pbad_plugin",
            "cargo test -C ..",
        ):
            self.assertFalse(_is_standard_preset_recipe(bad_preset), f"Expected preset blocked: {bad_preset}")

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws_root = root / "ws"
            st_root = root / "st"
            repo_a = root / "repo_a"
            repo_b = root / "repo_b"
            self._init_repo(repo_a, "1")
            self._init_repo(repo_b, "2")
            (repo_b / "note.md").write_text("outside\n", encoding="utf-8")

            # Open slot with dynamic recipe in `turbo`, then switch Supervisor to `standard`:
            # `slot_dispatch` without `verify` override MUST re-validate stored `slot_config.json` and block!
            sup_turbo = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                rc_o, _ = sup_turbo.execute_supervisor_payload(
                    "sup_1",
                    {
                        "action": "slot_open",
                        "main_repo": str(repo_a),
                        "branch": "feat/dyn-stored",
                        "slot": "dyn-slot",
                        "verify": f"{sys.executable} test_mod.py",
                        "spawn_daemon": False,
                    },
                )
                self.assertEqual(rc_o, 0)
            finally:
                sup_turbo.close()

            sup_std = GlobalSupervisor(ws_root, st_root, policy_mode="standard", quiet=True)
            try:
                rc_d, out_d = sup_std.execute_supervisor_payload(
                    "sup_2",
                    {"action": "slot_dispatch", "slot": "dyn-slot", "slot_payload": {"action": "verify", "recipe_id": "full"}},
                )
                self.assertEqual(rc_d, 1)
                self.assertIn("POLICY_DENIED", out_d)
            finally:
                sup_std.close()

            for vec in (
                ["gh", "auth", "status", "-at"],
                ["gh", "pr", "create", "-F", "../repo_b/note.md"],
                ["gh", "release", "create", "v1.0.0", "--notes-file", str(repo_b / "note.md")],
                ["rg", "-L", "VAL"],
                ["rg", "--follow", "VAL"],
                ["git", "push", "--exec=/tmp/helper", "origin", "main"],
                ["git", "diff", "--ext-diff"],
                ["git", "config", f"--file={repo_b / '.git' / 'config'}", "--list"],
                ["python3", "-m", "pytest", "-cother.ini"],
            ):
                ok, reason = check_argv_safety(vec, cwd=repo_a, state_root=st_root)
                self.assertFalse(ok, f"Expected blocked argv: {vec}")
                self.assertIn("GUARDRAIL_BLOCKED", reason)

            # Benign `rg -l` (lowercase files-with-matches) and `gh pr -d create` MUST remain allowed!
            ok_rgl, msg_rgl = check_argv_safety(["rg", "-l", "VAL"], cwd=repo_a, state_root=st_root)
            self.assertTrue(ok_rgl, msg_rgl)
            ok_ghd, msg_ghd = check_argv_safety(["gh", "pr", "-d", "create", "--title", "t", "--body", "b"], cwd=repo_a, state_root=st_root)
            self.assertTrue(ok_ghd, msg_ghd)

    def test_p1_5_v2_runner_leading_hyphen_rg_terminator_and_non_truncating_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo = root / "repo"
            bridge = root / "bridge"
            state = root / "state"
            self._init_repo(repo, "99")
            (repo / "flag_text.txt").write_text("contains --pre= literal text\n", encoding="utf-8")

            with self.assertRaises(ValueError):
                v2_resolve_safe_path(repo, "-bad.py", must_exist=False)

            r_v2 = BridgeRunner(repo, bridge, state, verify_cmd="none", quiet=True)
            try:
                lock_before = (state / "runner.lock").read_text(encoding="utf-8")
                self.assertIn(str(os.getpid()), lock_before)
                with self.assertRaises(RuntimeError):
                    BridgeRunner(repo, bridge, state, verify_cmd="none", quiet=True)
                # Lock file MUST NOT have been truncated by failed contender!
                self.assertEqual((state / "runner.lock").read_text(encoding="utf-8"), lock_before)

                rc_rg, out_rg = r_v2.execute_payload("v2_rg", {"action": "rg", "pattern": "--pre="})
                self.assertEqual(rc_rg, 0, out_rg)
                self.assertIn("flag_text.txt", out_rg)
            finally:
                r_v2.close()

    def test_p2_1_to_p2_7_and_p3_closures(self) -> None:
        ver_tuple = tuple(int(x) for x in ag_v4_lib.__version__.split("."))
        self.assertGreaterEqual(ver_tuple, (4, 1, 5))

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            fake_venv_bin = root / "custom_venv" / "bin"
            fake_venv_bin.mkdir(parents=True)

            # [P2-1] `host_breakout_env` keeps active virtualenv PATH ahead of `/opt/homebrew/bin`
            with mock.patch.dict(os.environ, {"PATH": f"{fake_venv_bin}{os.pathsep}/usr/bin"}, clear=False):
                env_out = host_breakout_env()
                parts = env_out["PATH"].split(os.pathsep)
                self.assertEqual(parts[0], str(fake_venv_bin))

            # [P2-3] `0o600` initial log mode, URL/glpat/Basic redaction, `inflight` recovery & `allow_gh_push=False` on PR
            log_file = root / "logs" / "cmd.log"
            rc_cmd, _ = run_cmd_stages_bounded([sys.executable, "-c", "print('ok')"], root, log_file)
            self.assertEqual(rc_cmd, 0)
            self.assertEqual(stat.S_IMODE(log_file.stat().st_mode), 0o600)

            gl_tok = "gl" + "pat-" + ("A" * 24)
            url_cred = "https://bot:" + "superSecret99" + "@github.com/org/repo.git"
            basic_hdr = "Authorization: Basic " + "dXNlcjpwYXNz"
            scrubbed = redact_secrets(f"{gl_tok} | {url_cred} | {basic_hdr}")
            self.assertNotIn("superSecret99", scrubbed)
            self.assertNotIn(gl_tok, scrubbed)
            self.assertNotIn("dXNlcjpwYXNz", scrubbed)

            ws_root = root / "ws"
            st_root = root / "st"
            main_repo = root / "main_repo"
            self._init_repo(main_repo, "42")

            # Seed an interrupted supervisor `inflight` request before startup
            inf_dir = st_root / "_supervisor" / "inflight"
            inf_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_json(inf_dir / "sup_0099.json", {"request_id": "sup_0099", "action": "gh_push"})

            sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                rec_md = (sup.res_dir / "res_sup_0099.md").read_text(encoding="utf-8")
                self.assertIn("INTERRUPTED_ON_RESTART", rec_md)

                pol = sup.load_policy()
                pol["allow_gh_push"] = False
                atomic_write_json(sup.policy_path, pol)
                rc_pr, out_pr = sup.execute_supervisor_payload(
                    "sup_pr_deny",
                    {"action": "gh_pr_create", "repo_path": str(main_repo), "title": "test"},
                )
                self.assertEqual(rc_pr, 1)
                self.assertIn("POLICY_DENIED", out_pr)
            finally:
                sup.close()

            # [P2-2] Self-healing `pre_existing_staged` + [P2-7] `sub_worktree` detached HEAD & branch switch cleanup
            wt, ctl, st = provision_workspace_slot(main_repo, ws_root, st_root, "feat/p2", "p2-slot")
            (wt / "manual_staged.txt").write_text("staged\n", encoding="utf-8")
            sh_git(["add", "manual_staged.txt"], cwd=wt)

            verify_cmd = f"{sys.executable} -m unittest discover -s . -p 'test_*.py' -q"
            runner = V4Runner(wt, ctl, st, verify_cmd=verify_cmd, main_repo=main_repo, workspaces_root=ws_root, state_root=st_root, quiet=True)
            try:
                # While still staged, rollback is blocked
                rc_rb_blk, out_rb_blk = runner.execute_payload("p2_1", {"action": "rollback_epoch"})
                self.assertEqual(rc_rb_blk, 1)
                self.assertIn("STAGED_CONFLICT", out_rb_blk)

                # User unstages `manual_staged.txt` -> `pre_existing_staged` self-heals automatically!
                sh_git(["reset", "HEAD", "--", "manual_staged.txt"], cwd=wt)
                (wt / "manual_staged.txt").unlink()
                (wt / "mod.py").write_text("VAL = 42\n# clean change\n", encoding="utf-8")
                rc_v, _ = runner.execute_payload("p2_2", {"action": "verify", "recipe_id": "full"})
                self.assertEqual(rc_v, 0)
                rc_cp, out_cp = runner.execute_payload("p2_3", {"action": "checkpoint", "msg": "after unstage"})
                self.assertEqual(rc_cp, 0, out_cp)

                # Create sub-worktree on `feat/p2`, switch parent branch, then remove sub-worktree -> original branch deleted!
                rc_sw, _ = runner.execute_payload("p2_4", {"action": "sub_worktree", "sub_action": "create", "sub_id": "worker1"})
                self.assertEqual(rc_sw, 0)
                sh_git(["checkout", "-b", "feat/p2-switched"], cwd=wt)
                rc_rm, _ = runner.execute_payload("p2_5", {"action": "sub_worktree", "sub_action": "remove", "sub_id": "worker1"})
                self.assertEqual(rc_rm, 0)
                rc_ref, _ = sh_git(["show-ref", "--verify", "--quiet", "refs/heads/feat/p2--sub-worker1"], cwd=wt)
                self.assertNotEqual(rc_ref, 0)

                # Detached HEAD rejects `sub_worktree create`
                sh_git(["checkout", "--detach", "HEAD"], cwd=wt)
                rc_det, out_det = runner.execute_payload("p2_6", {"action": "sub_worktree", "sub_action": "create", "sub_id": "worker2"})
                self.assertEqual(rc_det, 1)
                self.assertIn("SUB_WORKTREE_DETACHED_HEAD", out_det)
            finally:
                runner.close()

            # [P2-4] & [P2-5] Lexical tsconfig JSONC + SQLite busy_timeout + same-name Go/TS symbol search
            ts_repo = root / "ts_repo"
            ts_repo.mkdir()
            (ts_repo / "tsconfig.json").write_text(
                '{\n'
                '  "$schema": "https://json.schemastore.org/tsconfig", // URL with double slash\n'
                '  /* multi-line comment */\n'
                '  "compilerOptions": {\n'
                '    "baseUrl": ".",\n'
                '    "paths": {\n'
                '      "@/*": ["src/*"],\n'
                '    },\n'
                '  },\n'
                '  "include": ["src/**/*"],\n'
                '}\n',
                encoding="utf-8",
            )
            base_u, paths_d = _load_tsconfig_aliases(ts_repo)
            self.assertEqual(base_u, ".")
            self.assertEqual(paths_d, {"@/*": ["src/*"]})

            (ts_repo / "service.go").write_text(
                "package main\n"
                "func (a *Alpha) ExecuteStep() string {\n    return \"alphaSpecialToken\"\n}\n"
                "func (b *Beta) ExecuteStep() string {\n    return \"betaSpecialToken\"\n}\n",
                encoding="utf-8",
            )
            idx_db = IncrementalCodeIndex(root / "idx" / "code_index.db")
            mem_db = PersistentRepoMemory(st_root, "ts_repo_id")
            try:
                bt_idx = idx_db.conn.execute("PRAGMA busy_timeout").fetchone()[0]
                bt_mem = mem_db.conn.execute("PRAGMA busy_timeout").fetchone()[0]
                self.assertEqual(bt_idx, 5000)
                self.assertEqual(bt_mem, 5000)
                idx_db.sync_worktree(ts_repo, ["service.go"])
                hits = idx_db.search_code("ExecuteStep", limit=10)
                sigs = [h["signature"] for h in hits]
                self.assertTrue(any("func (a *Alpha) ExecuteStep()" in s for s in sigs), sigs)
                self.assertTrue(any("func (b *Beta) ExecuteStep()" in s for s in sigs), sigs)
            finally:
                idx_db.close()
                mem_db.close()

            # [P2-6] `REVIEW_DIFF.html` escapes `<!--` / `<script>` as `\u003c` and parses binary diff lines
            bin_parsed = parse_unified_diff("diff --git a/logo.png b/logo.png\nindex 111..222 100644\nBinary files a/logo.png and b/logo.png differ\n")
            self.assertEqual(len(bin_parsed), 1)
            self.assertEqual(bin_parsed[0]["path"], "logo.png")
            self.assertEqual(len(bin_parsed[0]["hunks"]), 1)

            sh_git(["checkout", "feat/p2-switched"], cwd=wt)
            (wt / "tricky.html").write_text("<!-- <script>alert(1)</script> -->\n", encoding="utf-8")
            html_out = generate_review_diff_html(wt, ctl, "", "deadbeef1234", include_worktree=True)
            raw_html = html_out.read_text(encoding="utf-8")
            payload_block = raw_html.split('<script id="reviewPayload" type="application/json">', 1)[1].split("</script>", 1)[0]
            self.assertNotIn("<!--", payload_block)
            self.assertNotIn("<script>", payload_block)
            decoded = json.loads(payload_block)
            self.assertTrue(any(f["path"] == "tricky.html" for f in decoded["files"]))


if __name__ == "__main__":
    unittest.main()
