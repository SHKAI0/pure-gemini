from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
import zipfile

import ag_v4_lib
from ag_v4_lib.runner_v4 import V4Runner

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]


class TestV480Upgrade(unittest.TestCase):
    def _make_git_runner(self, root: pathlib.Path, verify_cmd: str) -> tuple[V4Runner, pathlib.Path, pathlib.Path]:
        wt = root / "ws" / "demo" / "worktree"
        ctl = root / "ws" / "demo" / "ctl"
        st = root / "state" / "demo"
        wt.mkdir(parents=True)
        ctl.mkdir(parents=True)
        st.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=wt, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=wt, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=wt, check=True)
        target = wt / "app.py"
        target.write_text("VALUE = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=wt, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=wt, check=True)
        runner = V4Runner(
            worktree=wt,
            ctl_dir=ctl,
            state_dir=st,
            verify_cmd=verify_cmd,
            quick_verify_cmd="none",
            deps_cmd="",
            dev_cmd="",
            main_repo=wt,
            workspaces_root=root / "ws",
            state_root=root / "state",
            quiet=True,
        )
        return runner, target, st

    def test_01_no_change_retry_loop_circuit_breaker_triggers_on_3rd_identical_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, target, st = self._make_git_runner(
                pathlib.Path(tmp).resolve(),
                f'"{sys.executable}" -c "import app; assert app.VALUE == 2"',
            )
            try:
                rc1, out1 = runner.execute_payload("r1", {"action": "verify"})
                rc2, out2 = runner.execute_payload("r2", {"action": "verify"})
                self.assertNotEqual(rc1, 0)
                self.assertNotEqual(rc2, 0)
                self.assertNotIn("[NO_CHANGE_LOOP_DETECTED]", out1)
                self.assertNotIn("[NO_CHANGE_LOOP_DETECTED]", out2)

                rc3, out3 = runner.execute_payload("r3", {"action": "verify"})
                self.assertNotEqual(rc3, 0)
                self.assertIn("[NO_CHANGE_LOOP_DETECTED]", out3)
                self.assertIn("3 consecutive times", out3)

                target.write_text("VALUE = 3\n", encoding="utf-8")
                rc4, out4 = runner.execute_payload("r4", {"action": "verify"})
                self.assertNotEqual(rc4, 0)
                self.assertNotIn("[NO_CHANGE_LOOP_DETECTED]", out4)

                target.write_text("VALUE = 2\n", encoding="utf-8")
                rc5, out5 = runner.execute_payload("r5", {"action": "verify"})
                self.assertEqual(rc5, 0, out5)
                self.assertFalse((st / "retry_loop_guard.json").exists())
            finally:
                runner.close()

    def test_02_project_task_rc0_failed_task_state_triggers_loop_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, target, st = self._make_git_runner(pathlib.Path(tmp).resolve(), "none")
            try:
                for i in range(1, 4):
                    body = json.dumps({"name": "prepare", "run_id": f"run_{i}", "task_state": "failed", "exit_code": 1})
                    rc, out = runner._apply_no_change_loop_guard(
                        {"action": "project_task", "op": "wait", "name": "prepare", "run_id": f"run_{i}"},
                        0,
                        body,
                    )
                    self.assertEqual(rc, 0)
                    parsed = json.loads(out)
                    if i < 3:
                        self.assertNotIn("no_change_loop_detected", parsed)
                    else:
                        self.assertTrue(parsed.get("no_change_loop_detected"))
                        self.assertEqual(parsed.get("no_change_loop_streak"), 3)
                        self.assertIn("[NO_CHANGE_LOOP_DETECTED]", parsed.get("no_change_loop_warning", ""))

                # Running state must not clear streak; passing state clears guard
                rc_run, _ = runner._apply_no_change_loop_guard(
                    {"action": "project_task", "op": "status", "name": "prepare"},
                    0,
                    json.dumps({"name": "prepare", "task_state": "running"}),
                )
                self.assertEqual(rc_run, 0)
                self.assertTrue((st / "retry_loop_guard.json").exists())

                rc_ok, _ = runner._apply_no_change_loop_guard(
                    {"action": "project_task", "op": "wait", "name": "prepare"},
                    0,
                    json.dumps({"name": "prepare", "task_state": "exited", "exit_code": 0}),
                )
                self.assertEqual(rc_ok, 0)
                self.assertFalse((st / "retry_loop_guard.json").exists())
            finally:
                runner.close()

    def test_03_windows_tray_flags_and_skill_only_packaging(self):
        tray = PROJECT_ROOT / "scripts" / "windows_tray.ps1"
        self.assertTrue(tray.is_file())
        txt = tray.read_text(encoding="utf-8")
        self.assertIn("NotifyIcon", txt)
        self.assertIn("-STA", txt)
        self.assertIn("[switch]$DryRun", txt)
        self.assertIn('--payload', txt)
        self.assertIn('--port', txt)
        self.assertIn('--skill-only', txt)
        self.assertNotIn("--ttl-minutes", txt)
        self.assertNotIn("--open", txt)

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = pathlib.Path(tmp)
            p = subprocess.run(
                [sys.executable, str(PROJECT_ROOT / "scripts" / "package_release.py"), "--output-dir", str(out_dir), "--skill-only"],
                capture_output=True, text=True, check=True,
            )
            self.assertIn("PACKAGED:", p.stdout)
            files = sorted(f.name for f in out_dir.iterdir())
            self.assertEqual(files, [f"pure-gemini-v4-skill-v{ag_v4_lib.__version__}.zip"])

    def test_04_bundled_skill_zip_helper_produces_valid_archive(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("build_macos_app", PROJECT_ROOT / "scripts" / "build_macos_app.py")
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            res = pathlib.Path(tmp) / "Resources"
            mod._bundle_default_skill_zip(PROJECT_ROOT, res)
            zpath = res / "skills" / "pure-gemini-v4-skill.zip"
            self.assertTrue(zpath.is_file())
            with zipfile.ZipFile(zpath) as zf:
                names = set(zf.namelist())
                self.assertIn("pure-gemini-v4/SKILL.md", names)
                self.assertIn("pure-gemini-v4/references/brainstorm-and-contract.md", names)

    def test_05_version_is_4_9_0(self):
        self.assertEqual(ag_v4_lib.__version__, "4.10.0")


if __name__ == "__main__":
    unittest.main()
