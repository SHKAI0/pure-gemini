"""
End-to-end tests for Pure-Gemini V4.7.0:
1. Per-project Plan Mode lock, daemon exemption (`bg-worker` `.pure-gemini-daemon`), and `.pure-gemini-lockignore`.
2. Browser Plan Mode write gate (`PLAN_MODE_BROWSER_READONLY` blocks click/fill/open while allowing read-only tabs/snapshot).
3. Timed unlock (`ttl_minutes`) + automatic re-lock (`enforce_expired_timed_unlocks`) + automatic baseline snapshots.
4. Real-time `HANDOFF.md` <-> `SESSION_LEDGER.md` sync, active/archive folding, Grill-Me contract & scope-drift alerts.
5. Code intelligence: `detect_project_recipes` (`slot_open verify='auto'`), `dehydrate_error_output`, PageRank `CODE_MAP_COMPACT.md`, and local zero-disconnect `blind_review` (`pg_blind_review`).
"""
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

from ag_v4_lib.code_intelligence import (
    build_compact_code_map,
    dehydrate_error_output,
    detect_project_recipes,
    run_local_blind_review,
)
from ag_v4_lib.git_ops import atomic_write_json, load_json_dict, provision_workspace_slot, sh_git
from ag_v4_lib.harness_control import (
    build_project_resume_prompt,
    check_scope_drift,
    discover_projects,
    enforce_expired_timed_unlocks,
    get_plan_mode_status,
    is_browser_step_blocked,
    render_session_ledger,
    resolve_project,
    set_plan_mode,
    update_ledger_entry,
)
from ag_v4_lib.mcp_server import HarnessBridge, MCPStdioServer
from ag_v4_lib.runner_v4 import V4Runner
from ag_v4_lib.supervisor import GlobalSupervisor


def _init_repo(repo_dir: pathlib.Path, files: dict[str, str]) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    sh_git(["init", "-b", "main"], cwd=repo_dir)
    sh_git(["config", "user.email", "test@puregemini.local"], cwd=repo_dir)
    sh_git(["config", "user.name", "PureGemini Test"], cwd=repo_dir)
    for rel, content in files.items():
        fp = repo_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    sh_git(["add", "-A"], cwd=repo_dir)
    sh_git(["commit", "-m", "initial"], cwd=repo_dir)


class TestV470Upgrade(unittest.TestCase):
    def test_01_daemon_exemption_per_project_lock_and_lockignore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td).resolve()
            ws_root = root / "ws"
            st_root = root / "state"
            ws_root.mkdir()
            st_root.mkdir()

            # Active daemon folder (bg-worker) with .pure-gemini-daemon marker
            x_ops = ws_root / "bg-worker"
            x_ops.mkdir()
            (x_ops / ".pure-gemini-daemon").write_text("worker\n", encoding="utf-8")
            (x_ops / "worker_status.json").write_text('{"ok": true}\n', encoding="utf-8")
            (x_ops / "poster.py").write_text("print('run')\n", encoding="utf-8")

            # Normal managed folder with .pure-gemini-lockignore
            studio = ws_root / "demo-app-dir"
            studio.mkdir()
            (studio / "render.py").write_text("STYLE = 'v1'\n", encoding="utf-8")
            (studio / "runtime_state.json").write_text('{"step": 1}\n', encoding="utf-8")
            (studio / ".pure-gemini-lockignore").write_text("runtime_state.json\n", encoding="utf-8")

            try:
                res_lock = set_plan_mode(ws_root, st_root, True)
                self.assertTrue(res_lock["ok"])
                self.assertIn("bg-worker", res_lock["skipped_daemons"])
                self.assertIn("demo-app-dir", res_lock["affected_projects"])
                self.assertNotIn("bg-worker", res_lock["affected_projects"])

                # bg-worker MUST remain writable even under global lock!
                (x_ops / "worker_status.json").write_text('{"ok": true, "tick": 2}\n', encoding="utf-8")
                self.assertIn("tick", (x_ops / "worker_status.json").read_text(encoding="utf-8"))

                # demo-app-dir/render.py MUST be kernel-locked, while lockignored runtime_state.json stays writable!
                with self.assertRaises(PermissionError):
                    (studio / "render.py").write_text("STYLE = 'hijacked'\n", encoding="utf-8")
                (studio / "runtime_state.json").write_text('{"step": 2}\n', encoding="utf-8")
            finally:
                set_plan_mode(ws_root, st_root, False)

    def test_02_browser_plan_mode_write_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td).resolve()
            ws_root = root / "ws"
            st_root = root / "state"
            (ws_root / "demo-app").mkdir(parents=True)
            (ws_root / "demo-app" / "a.py").write_text("x = 1\n", encoding="utf-8")

            sup = GlobalSupervisor(ws_root, st_root, quiet=True)
            try:
                # Lock only demo-app
                set_plan_mode(ws_root, st_root, True, project_name="demo-app")

                # Mutating browser step on locked session -> BLOCKED
                blk, msg = is_browser_step_blocked(
                    st_root,
                    {"target": "chrome", "session": "demo-app", "steps": [{"action": "click", "ref": "@e1"}]},
                )
                self.assertTrue(blk)
                self.assertIn("PLAN_MODE_BROWSER_READONLY", msg)

                rc, out = sup.execute_supervisor_payload(
                    "req_br_01",
                    {"action": "browser", "target": "chrome", "session": "demo-app", "steps": [{"action": "fill", "ref": "@e1", "text": "hi"}]},
                )
                self.assertEqual(rc, 1)
                self.assertIn("PLAN_MODE_BROWSER_READONLY", out)

                # Read-only browser steps on locked session -> ALLOWED by Plan Mode gate
                blk_ro, _ = is_browser_step_blocked(
                    st_root,
                    {"target": "chrome", "session": "demo-app", "steps": [{"action": "tabs"}, {"action": "snapshot"}, {"action": "screenshot"}]},
                )
                self.assertFalse(blk_ro)

                # Different unlocked session -> ALLOWED
                blk_other, _ = is_browser_step_blocked(
                    st_root,
                    {"target": "chrome", "session": "other-proj", "steps": [{"action": "click", "ref": "@e1"}]},
                )
                self.assertFalse(blk_other)

                # Global lock blocks mutating steps on ANY session
                set_plan_mode(ws_root, st_root, True)
                blk_glob, _ = is_browser_step_blocked(
                    st_root,
                    {"target": "chrome", "session": "any-session", "steps": [{"action": "open", "url": "https://example.com"}]},
                )
                self.assertTrue(blk_glob)
            finally:
                set_plan_mode(ws_root, st_root, False)
                sup.close()

    def test_03_timed_unlock_auto_relock_and_baseline_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td).resolve()
            ws_root = root / "ws"
            st_root = root / "state"
            proj_dir = ws_root / "demo-app"
            proj_dir.mkdir(parents=True)
            (proj_dir / "main.py").write_text("V = 1\n", encoding="utf-8")

            try:
                # Resume prompt auto-creates baseline snapshot even if never locked!
                rp = build_project_resume_prompt(ws_root, st_root, "demo-app")
                self.assertTrue(rp["ok"])
                p_info = resolve_project(ws_root, st_root, "demo-app")
                assert p_info is not None
                self.assertTrue(p_info["has_snapshot"])

                # Lock -> timed unlock 30 minutes
                set_plan_mode(ws_root, st_root, True, project_name="demo-app")
                un_res = set_plan_mode(ws_root, st_root, False, project_name="demo-app", ttl_minutes=30)
                self.assertTrue(un_res["ok"])
                self.assertEqual(un_res["ttl_minutes"], 30)
                st_after = get_plan_mode_status(ws_root, st_root)
                self.assertIn("demo-app", st_after["timed_unlocks"])

                # Backdate expires_at to force immediate expiry -> auto-relock!
                pm_path = st_root / "_supervisor" / "plan_mode.json"
                pm_data = load_json_dict(pm_path, {})
                pm_data["timed_unlocks"]["demo-app"]["expires_at"] = time.time() - 5
                atomic_write_json(pm_path, pm_data)

                relocked = enforce_expired_timed_unlocks(ws_root, st_root)
                self.assertEqual(relocked, ["demo-app"])
                with self.assertRaises(PermissionError):
                    (proj_dir / "main.py").write_text("V = 2\n", encoding="utf-8")
            finally:
                set_plan_mode(ws_root, st_root, False)

    def test_04_handoff_ledger_sync_archive_folding_and_scope_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td).resolve()
            main_repo = root / "repo_active"
            old_repo = root / "repo_old"
            ws_root = root / "ws"
            st_root = root / "state"
            _init_repo(main_repo, {"app.py": "def run(): return 1\n", "other.py": "X = 1\n"})
            _init_repo(old_repo, {"a.py": "A = 1\n"})

            wt, _, _ = provision_workspace_slot(main_repo, ws_root, st_root, "feat/live", "demo-app")
            wt_old, ctl_old, _ = provision_workspace_slot(old_repo, ws_root, st_root, "feat/old", "accept-444-logic")
            # Age the legacy acceptance slot by 48 hours so it folds into Archived
            old_ts = time.time() - 48 * 3600
            for p in (wt_old / "a.py", wt_old, ctl_old, wt_old.parent):
                if p.exists():
                    os.utime(p, (old_ts, old_ts))

            # Register Grill-Me contract approving only app.py, then edit both app.py and other.py
            update_ledger_entry(
                ws_root, st_root, "demo-app",
                approved_goal="Tune render style",
                approved_files=["app.py"],
                non_goals=["Do not touch other.py"],
            )
            (wt / "app.py").write_text("def run(): return 2\n", encoding="utf-8")
            (wt / "other.py").write_text("X = 999\n", encoding="utf-8")

            sup = GlobalSupervisor(ws_root, st_root, quiet=True)
            try:
                sup.write_supervisor_handoff()
                handoff_txt = (ws_root / "_supervisor" / "ctl" / "HANDOFF.md").read_text(encoding="utf-8")
                ledger_txt = (ws_root / "_supervisor" / "ctl" / "SESSION_LEDGER.md").read_text(encoding="utf-8")
                self.assertIn("SESSION_LEDGER.md", handoff_txt)
                self.assertIn("Engagement Gate & Plan Mode Rules", handoff_txt)
                self.assertIn("demo-app", ledger_txt)
                self.assertIn("dirty=2", ledger_txt)
                self.assertIn("SCOPE DRIFT", ledger_txt)
                self.assertIn("other.py", ledger_txt)
                self.assertIn("Archived / Historical Slots", ledger_txt)
                self.assertIn("accept-444-logic", ledger_txt)

                projs = {p["name"]: p for p in discover_projects(ws_root, st_root)}
                self.assertFalse(projs["demo-app"]["is_archived"])
                self.assertTrue(projs["accept-444-logic"]["is_archived"])
                self.assertEqual(check_scope_drift(projs["demo-app"])["out_of_scope"], ["other.py"])
            finally:
                sup.close()

    def test_05_auto_recipes_error_dehydration_compact_map_and_blind_review(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td).resolve()
            # 1. detect_project_recipes across stacks
            py_proj = root / "py_proj"
            (py_proj / "tests").mkdir(parents=True)
            (py_proj / "tests" / "test_demo.py").write_text("import unittest\n", encoding="utf-8")
            self.assertEqual(detect_project_recipes(py_proj)["stack"], "python-unittest")
            self.assertIn("unittest", detect_project_recipes(py_proj)["verify_cmd"])

            go_proj = root / "go_proj"
            go_proj.mkdir()
            (go_proj / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
            self.assertEqual(detect_project_recipes(go_proj)["verify_cmd"], "go test ./...")

            # 2. dehydrate_error_output
            noisy = (
                "============================= test session starts ==============================\n"
                '  File "/tmp/repo/ag_v4_lib/core.py", line 42, in compute\n'
                "    assert val == 10\n"
                "AssertionError: expected 10 got 9\n"
                "FAILED tests/test_core.py::test_compute - AssertionError: expected 10 got 9\n"
            )
            dehyd = dehydrate_error_output(noisy)
            self.assertIn("Error Summary (Dehydrated)", dehyd)
            self.assertIn("core.py:42", dehyd)
            self.assertIn("FAILED", dehyd)

            # 3. slot_open verify='auto' + PageRank CODE_MAP_COMPACT.md + local blind_review
            main_repo = root / "app_repo"
            _init_repo(
                main_repo,
                {
                    "core.py": "def helper(x):\n    return x + 1\n",
                    "service.py": "import core\ndef run():\n    return core.helper(1)\n",
                    "tests/test_service.py": (
                        "import unittest\nimport service\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_ok(self):\n"
                        "        self.assertEqual(service.run(), 2)\n"
                    ),
                },
            )
            ws_root = root / "ws"
            st_root = root / "state"
            sup = GlobalSupervisor(ws_root, st_root, quiet=True)
            try:
                rc_o, out_o = sup.execute_supervisor_payload(
                    "req_open_auto",
                    {
                        "action": "slot_open",
                        "main_repo": str(main_repo),
                        "branch": "feat/auto",
                        "slot": "auto-slot",
                        "verify": "auto",
                        "spawn_daemon": False,
                        "skip_startup_verify": True,
                    },
                )
                self.assertEqual(rc_o, 0, out_o)
                open_data = json.loads(out_o)
                self.assertIn("unittest", open_data["verify_cmd"])
                # Baseline snapshot auto-created on slot_open!
                self.assertTrue(resolve_project(ws_root, st_root, "auto-slot")["has_snapshot"])
                # Compact PageRank map written!
                compact_p = ws_root / "auto-slot" / "ctl" / "CODE_MAP_COMPACT.md"
                self.assertTrue(compact_p.is_file())
                self.assertIn("COMPACT REPO MAP", compact_p.read_text(encoding="utf-8"))
            finally:
                sup.close()

            # Introduce a security bug (`shell=True`) + scope drift -> blind_review catches both!
            update_ledger_entry(ws_root, st_root, "auto-slot", approved_files=["core.py"])
            wt = ws_root / "auto-slot" / "worktree"
            (wt / "service.py").write_text(
                "import subprocess, core\ndef run():\n    subprocess.run('echo hi', shell=True)\n    return core.helper(1)\n",
                encoding="utf-8",
            )
            srv = MCPStdioServer(HarnessBridge(ws_root, st_root))
            rc_br, out_br = srv.execute_tool(
                "pg_blind_review",
                {"slot": "auto-slot", "write_feedback": True, "reviewer_cli": "deterministic"},
            )
            self.assertEqual(rc_br, 1)  # must_fix found!
            self.assertIn("shell_true", out_br)
            self.assertIn("scope_drift", out_br)
            self.assertTrue((ws_root / "auto-slot" / "ctl" / "BLIND_REVIEW.md").is_file())
            fb_path = ws_root / "auto-slot" / "ctl" / "REVIEW_FEEDBACK.json"
            self.assertTrue(fb_path.is_file())
            self.assertIn("shell_true", fb_path.read_text(encoding="utf-8"))

            # Test compact map boosts dirty file to the top
            compact_test = build_compact_code_map(
                {
                    "a.py": {"lines": 10, "imports": ["b.py"], "imported_by": [], "symbols": ["def a()"]},
                    "b.py": {"lines": 20, "imports": [], "imported_by": ["a.py"], "symbols": ["def b()"]},
                    "c.py": {"lines": 5, "imports": [], "imported_by": [], "symbols": ["def c()"]},
                },
                dirty_files=["c.py"],
                budget_chars=2000,
            )
            self.assertLess(compact_test.index("## `c.py` [DIRTY]"), compact_test.index("## `b.py`"))

    def test_06_watch_daemon_zero_spin_no_index_rewrite_and_idle_sleep(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td).resolve()
            main_repo = root / "spin_repo"
            ws_root = root / "ws"
            st_root = root / "state"
            _init_repo(main_repo, {"app.py": "VAL = 1\n"})
            wt, ctl, slot_st = provision_workspace_slot(main_repo, ws_root, st_root, "feat/spin", "spin-slot")

            # Make worktree dirty and backdate app.py mtime slightly so git status would normally want to refresh index
            (wt / "app.py").write_text("VAL = 2\n", encoding="utf-8")
            _, git_dir_s = sh_git(["rev-parse", "--git-dir"], cwd=wt)
            idx_path = (wt / git_dir_s / "index").resolve()
            st_before = idx_path.stat()

            from ag_v4_lib.git_ops import parse_porcelain_z

            recs = parse_porcelain_z(wt, untracked_all=True)
            self.assertTrue(any(rel == "app.py" for _, rel, _ in recs))
            st_after = idx_path.stat()
            # --no-optional-locks MUST NOT rewrite .git/index inode or mtime!
            self.assertEqual((st_before.st_ino, st_before.st_mtime_ns), (st_after.st_ino, st_after.st_mtime_ns))

            # Verify mark_verify_stale_if_needed short-circuits when status != PASS & watch daemon exits cleanly on idle
            runner = V4Runner(wt, ctl, slot_st, verify_cmd="none", main_repo=main_repo, workspaces_root=ws_root, state_root=st_root, quiet=True)
            try:
                runner.write_task_summary()
                orig_hash = runner.current_tree_hash
                hash_calls = {"n": 0}

                def _counting_hash(*a, **kw):
                    hash_calls["n"] += 1
                    return orig_hash(*a, **kw)

                runner.current_tree_hash = _counting_hash  # type: ignore[method-assign]
                self.assertFalse(runner.mark_verify_stale_if_needed())
                self.assertEqual(hash_calls["n"], 0)

                t0 = time.monotonic()
                runner.run_daemon_loop(max_idle_seconds=0.6)
                elapsed = time.monotonic() - t0
                self.assertGreaterEqual(elapsed, 0.5)
                self.assertLess(elapsed, 3.0)
                self.assertEqual(hash_calls["n"], 0)
                # Confirm zero lingering activity-v1 operation lease files
                act_dir = st_root / "activity-v1"
                op_files = [p.name for p in act_dir.glob("operation-*")] if act_dir.is_dir() else []
                self.assertEqual(op_files, [])
            finally:
                runner.close()


if __name__ == "__main__":
    unittest.main()
