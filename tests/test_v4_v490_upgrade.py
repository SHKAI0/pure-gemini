from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

import ag_v4_lib
from ag_v4_lib.dashboard import DashboardApp
from ag_v4_lib.git_ops import atomic_write_json, provision_workspace_slot, sh_git
from ag_v4_lib.project_tasks import parse_task_progress
from ag_v4_lib.runner_v4 import V4Runner


class TestV490Upgrade(unittest.TestCase):
    def test_01_change_landing_receipt_reports_zero_and_changed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            wt = root / "ws" / "demo" / "worktree"
            ctl = root / "ws" / "demo" / "ctl"
            st = root / "state" / "demo"
            wt.mkdir(parents=True)
            ctl.mkdir(parents=True)
            st.mkdir(parents=True)
            subprocess.run(["git", "init", "-q"], cwd=wt, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=wt, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=wt, check=True)
            f_app = wt / "app.py"
            f_app.write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=wt, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=wt, check=True)

            runner = V4Runner(
                worktree=wt,
                ctl_dir=ctl,
                state_dir=st,
                verify_cmd=f'"{sys.executable}" -c "import app; assert app.X == 2"',
                quick_verify_cmd="none",
                deps_cmd="",
                dev_cmd="",
                main_repo=wt,
                workspaces_root=root / "ws",
                state_root=root / "state",
                quiet=True,
            )
            try:
                # 1st run establishes baseline (no delta footer yet)
                rc1, out1 = runner.execute_payload("r1", {"action": "verify"})
                self.assertNotEqual(rc1, 0)
                self.assertNotIn("[CHANGE_DELTA]", out1)

                # 2nd run with ZERO edits reports 0 file(s) changed immediately!
                rc2, out2 = runner.execute_payload("r2", {"action": "verify"})
                self.assertNotEqual(rc2, 0)
                self.assertIn("[CHANGE_DELTA] Since last run: 0 file(s) changed on disk", out2)

                # 3rd run after real edit reports exact filename changed!
                f_app.write_text("X = 2\n", encoding="utf-8")
                rc3, out3 = runner.execute_payload("r3", {"action": "verify"})
                self.assertEqual(rc3, 0, out3)
                self.assertIn("[CHANGE_DELTA] Since last run: 1 file(s) changed (app.py)", out3)

                # JSON project_task replies receive structured change_delta without breaking JSON
                rc_j, out_j = runner._record_change_delta(
                    {"action": "project_task", "op": "wait", "name": "build"},
                    0,
                    json.dumps({"name": "build", "task_state": "failed"}),
                )
                self.assertEqual(rc_j, 0)
                parsed = json.loads(out_j)
                self.assertTrue(parsed["change_delta"]["zero_edits"])
                self.assertEqual(parsed["change_delta"]["changed_count"], 0)
            finally:
                runner.close()

    def test_02_parse_task_progress_ratios_percentages_eta_and_ignores_dates(self):
        now = 1000.0
        # Date alone must NOT trigger false progress
        self.assertIsNone(parse_task_progress("Build started 2026/11/27 at 14:30", started_at=990.0, now_ts=now))

        # Frame ratio + ETA
        p1 = parse_task_progress(
            "[MASTER_24FPS] frame 0060/240 (8.5s/f)\n[MASTER_24FPS] frame 0120/240 (8.5s/f)\n",
            started_at=820.0,
            now_ts=now,
        )
        self.assertIsNotNone(p1)
        assert p1 is not None
        self.assertEqual((p1["current"], p1["total"], p1["percent"]), (120, 240, 50.0))
        self.assertEqual(p1["eta_seconds"], 180)
        self.assertIn("120/240 (50.0%)", p1["label"])
        self.assertIn("ETA ~3m0s", p1["label"])

        # Bracketed ratio
        p2 = parse_task_progress("Working [3/4] done", started_at=970.0, now_ts=now)
        self.assertIsNotNone(p2)
        assert p2 is not None
        self.assertEqual((p2["current"], p2["total"], p2["percent"]), (3, 4, 75.0))
        self.assertEqual(p2["eta_seconds"], 10)

        # Percentage fallback
        p3 = parse_task_progress("Rendering progress: 80.0%", started_at=960.0, now_ts=now)
        self.assertIsNotNone(p3)
        assert p3 is not None
        self.assertEqual(p3["percent"], 80.0)
        self.assertEqual(p3["eta_seconds"], 10)

    def test_03_dashboard_overview_exposes_control_tower_telemetry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()
            sh_git(["init", "-b", "main"], cwd=repo)
            sh_git(["config", "user.name", "Test"], cwd=repo)
            sh_git(["config", "user.email", "test@example.invalid"], cwd=repo)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            sh_git(["add", "."], cwd=repo)
            sh_git(["commit", "-m", "init"], cwd=repo)

            ws, st = root / "ws", root / "state"
            provision_workspace_slot(repo, ws, st, "pure-gemini/studio", "studio")
            slot_st = st / "studio"
            atomic_write_json(slot_st / "retry_loop_guard.json", {"action": "verify", "streak": 4})
            atomic_write_json(
                slot_st / "change_delta_state.json",
                {"snapshot": {}, "last_delta": {"has_baseline": True, "changed_count": 0, "changed_files": [], "zero_edits": True}},
            )
            pt_dir = slot_st / "project-tasks"
            pt_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_json(pt_dir / "tasks.json", {"build": [sys.executable, "-c", "pass"]})
            atomic_write_json(
                pt_dir / "build.json",
                {"name": "build", "state": "exited", "nonce": "a" * 32, "run_id": "b" * 32, "started_at": time.time() - 60, "exit_code": 0},
            )
            (pt_dir / "build.log").write_text("frame 180/240 rendered\n", encoding="utf-8")

            app = DashboardApp(ws, st)
            try:
                ov = app.overview()
                self.assertEqual(ov["version"], "4.12.0")
                row = next(r for r in ov["slots"] if r["slot"] == "studio")
                self.assertFalse(row["plan_locked"])
                self.assertEqual(row["retry_loop_streak"], 4)
                self.assertTrue(row["last_change_delta"]["zero_edits"])
                self.assertEqual(len(row["active_tasks"]), 1)
                self.assertEqual(row["active_tasks"][0]["progress"]["current"], 180)
                self.assertEqual(row["active_tasks"][0]["progress"]["total"], 240)
            finally:
                app.close()

    def test_04_version_is_4_9_0(self):
        self.assertEqual(ag_v4_lib.__version__, "4.12.0")


if __name__ == "__main__":
    unittest.main()
