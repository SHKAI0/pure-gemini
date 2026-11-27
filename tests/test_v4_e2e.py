from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ag_v4_lib.git_ops import provision_workspace_slot, sh_git
from ag_v4_lib.runner_v4 import V4Runner


class TestV4EndToEndWorkflow(unittest.TestCase):
    def test_full_hermetic_workflow_merge_tree_and_review_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            main_repo = root / "main_repo"
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            main_repo.mkdir()

            sh_git(["init", "-q", "-b", "main"], cwd=main_repo)
            sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=main_repo)
            sh_git(["config", "user.name", "CIRunner"], cwd=main_repo)

            (main_repo / "calc.py").write_text(
                "def add_ints(a: int, b: int) -> int:\n    return a + b\n",
                encoding="utf-8",
            )
            (main_repo / "test_calc.py").write_text(
                "import unittest\nfrom calc import add_ints\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self):\n        self.assertEqual(add_ints(2, 3), 5)\n",
                encoding="utf-8",
            )
            sh_git(["add", "-A"], cwd=main_repo)
            sh_git(["commit", "-q", "-m", "initial"], cwd=main_repo)

            wt, ctl, st = provision_workspace_slot(main_repo, ws_root, st_root, "feat/test-v4", "demo-slot")
            sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=wt)
            sh_git(["config", "user.name", "CIRunner"], cwd=wt)

            runner = V4Runner(
                worktree=wt,
                ctl_dir=ctl,
                state_dir=st,
                verify_cmd=f'"{sys.executable}" -m unittest discover -s . -p test_*.py -q',
                main_repo=main_repo,
                workspaces_root=ws_root,
                state_root=st_root,
                quiet=True,
            )
            try:
                # 1. Reject custom verify_cmd injection
                rc_inj, out_inj = runner.execute_payload("t1_0001", {"action": "verify", "verify_cmd": "echo pwned"})
                self.assertEqual(rc_inj, 1)
                self.assertIn("SECURITY_REJECTED", out_inj)

                # 2. Frontend static probe catches missing asset, then passes when fixed
                (wt / "index.html").write_text(
                    "<!DOCTYPE html><html><head><script src='missing.js'></script></head><body>Hi</body></html>",
                    encoding="utf-8",
                )
                rc_ui1, out_ui1 = runner.execute_payload("t1_0002", {"action": "probe_ui", "target": "index.html"})
                self.assertEqual(rc_ui1, 1)
                self.assertIn("[MISSING_ASSET]", out_ui1)

                (wt / "index.html").write_text(
                    "<!DOCTYPE html><html><head><title>OK</title></head><body><main><button id='go'>Go</button></main></body></html>",
                    encoding="utf-8",
                )
                rc_ui2, out_ui2 = runner.execute_payload("t1_0003", {"action": "probe_ui", "target": "index.html"})
                self.assertEqual(rc_ui2, 0, out_ui2)
                (wt / "index.html").unlink()

                # 3. Parallel sub_worktrees: 3-way conflict caught with zero main worktree touch + clean merge invalidates PASS
                runner.execute_payload("t1_0004", {"action": "sub_worktree", "sub_action": "create", "sub_id": "sub-a"})
                runner.execute_payload("t1_0005", {"action": "sub_worktree", "sub_action": "create", "sub_id": "sub-conflict"})
                runner.execute_payload("t1_0006", {"action": "sub_worktree", "sub_action": "create", "sub_id": "sub-clean"})

                sub_a = ctl.parent / "sub_worktrees" / "sub-a"
                sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=sub_a)
                sh_git(["config", "user.name", "CIRunner"], cwd=sub_a)
                (sub_a / "calc.py").write_text(
                    "def add_ints(a: int, b: int) -> int:\n    return int(a) + int(b)\n",
                    encoding="utf-8",
                )
                rc_ma, _ = runner.execute_payload("t1_0007", {"action": "sub_worktree", "sub_action": "merge", "sub_id": "sub-a"})
                self.assertEqual(rc_ma, 0)

                sub_conf = ctl.parent / "sub_worktrees" / "sub-conflict"
                sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=sub_conf)
                sh_git(["config", "user.name", "CIRunner"], cwd=sub_conf)
                (sub_conf / "calc.py").write_text(
                    "def add_ints(a: int, b: int) -> int:\n    return a + b + 0  # conflict\n",
                    encoding="utf-8",
                )
                rc_mc, out_mc = runner.execute_payload("t1_0008", {"action": "sub_worktree", "sub_action": "merge", "sub_id": "sub-conflict"})
                self.assertEqual(rc_mc, 1)
                self.assertIn("MERGE_PREFLIGHT_CONFLICT_REJECTED", out_mc)
                runner.execute_payload("t1_0009", {"action": "sub_worktree", "sub_action": "remove", "sub_id": "sub-conflict"})

                # Verify main worktree -> PASS, then merge sub-clean -> must invalidate to STALE
                rc_vp, _ = runner.execute_payload("t1_0010", {"action": "verify", "recipe_id": "full"})
                self.assertEqual(rc_vp, 0)

                sub_cl = ctl.parent / "sub_worktrees" / "sub-clean"
                sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=sub_cl)
                sh_git(["config", "user.name", "CIRunner"], cwd=sub_cl)
                (sub_cl / "extra.py").write_text("def mul(a: int, b: int) -> int:\n    return a * b\n", encoding="utf-8")
                rc_mcl, _ = runner.execute_payload("t1_0011", {"action": "sub_worktree", "sub_action": "merge", "sub_id": "sub-clean"})
                self.assertEqual(rc_mcl, 0)
                ok_fresh, _ = runner.is_fresh_full_pass()
                self.assertFalse(ok_fresh)

                # 4. Review feedback gate blocks checkpoint until resolved, then clean-archive checkpoint commits zero .pyc
                (wt / "test_calc.py").write_text(
                    "import unittest\nfrom calc import add_ints\nfrom extra import mul\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_all(self):\n"
                    "        self.assertEqual(add_ints(2, 3), 5)\n"
                    "        self.assertEqual(mul(3, 4), 12)\n",
                    encoding="utf-8",
                )
                rc_v2, _ = runner.execute_payload("t1_0012", {"action": "verify", "recipe_id": "full"})
                self.assertEqual(rc_v2, 0)

                (ctl / "REVIEW_FEEDBACK.json").write_text(
                    json.dumps({
                        "decision": "changes_requested",
                        "comments": [{"id": "c_doc", "file": "extra.py", "line": 1, "severity": "must_fix", "body": "Add docstring", "status": "open"}],
                    }),
                    encoding="utf-8",
                )
                rc_cp_blk, out_cp_blk = runner.execute_payload("t1_0013", {"action": "checkpoint", "msg": "blocked"})
                self.assertEqual(rc_cp_blk, 1)
                self.assertIn("REVIEW_CHANGES_REQUESTED", out_cp_blk)

                runner.execute_payload("t1_0014", {"action": "resolve_feedback", "comment_ids": ["c_doc"]})
                rc_cp_ok, out_cp_ok = runner.execute_payload("t1_0015", {"action": "checkpoint", "msg": "add mul test"})
                self.assertEqual(rc_cp_ok, 0)
                self.assertIn("COMMIT_VERIFIED_AND_SAVED", out_cp_ok)

                _, committed_files = sh_git(["show", "--name-only", "--format=", "HEAD"], cwd=wt)
                self.assertFalse(any("__pycache__" in f or f.endswith(".pyc") for f in committed_files.splitlines()))
                self.assertTrue((ctl / "WALKTHROUGH.md").is_file())
                self.assertTrue((ctl / "REVIEW_DIFF.html").is_file())
            finally:
                runner.close()


if __name__ == "__main__":
    unittest.main()
