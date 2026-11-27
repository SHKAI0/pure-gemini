from __future__ import annotations

import pathlib
import subprocess
import tempfile
import unittest
import zipfile

import ag_v4_lib
from ag_v4_lib.runner_v4 import V4Runner

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]


class TestV480Upgrade(unittest.TestCase):
    def test_01_no_change_retry_loop_circuit_breaker_triggers_on_3rd_identical_failure(self):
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
            target = wt / "app.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=wt, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=wt, check=True)

            runner = V4Runner(
                worktree=wt,
                ctl_dir=ctl,
                state_dir=st,
                verify_cmd="python3 -c \"import app; assert app.VALUE == 2\"",
                quick_verify_cmd="none",
                deps_cmd="",
                dev_cmd="",
                main_repo=wt,
                workspaces_root=root / "ws",
                state_root=root / "state",
                quiet=True,
            )
            try:
                # 1st & 2nd failure: normal diagnostic without loop breaker banner
                rc1, out1 = runner.execute_payload("r1", {"action": "verify"})
                rc2, out2 = runner.execute_payload("r2", {"action": "verify"})
                self.assertNotEqual(rc1, 0)
                self.assertNotEqual(rc2, 0)
                self.assertNotIn("[NO_CHANGE_LOOP_DETECTED]", out1)
                self.assertNotIn("[NO_CHANGE_LOOP_DETECTED]", out2)

                # 3rd identical failure with ZERO edits: circuit breaker MUST fire!
                rc3, out3 = runner.execute_payload("r3", {"action": "verify"})
                self.assertNotEqual(rc3, 0)
                self.assertIn("[NO_CHANGE_LOOP_DETECTED]", out3)
                self.assertIn("3 consecutive times", out3)

                # Modifying the file resets the streak cleanly!
                target.write_text("VALUE = 3\n", encoding="utf-8")
                rc4, out4 = runner.execute_payload("r4", {"action": "verify"})
                self.assertNotEqual(rc4, 0)
                self.assertNotIn("[NO_CHANGE_LOOP_DETECTED]", out4)

                # Fixing the file clears the guard file cleanly
                target.write_text("VALUE = 2\n", encoding="utf-8")
                rc5, out5 = runner.execute_payload("r5", {"action": "verify"})
                self.assertEqual(rc5, 0, out5)
                self.assertFalse((st / "retry_loop_guard.json").exists())
            finally:
                runner.close()

    def test_02_windows_tray_and_cloud_release_workflow_present(self):
        tray = PROJECT_ROOT / "scripts" / "windows_tray.ps1"
        self.assertTrue(tray.is_file())
        txt = tray.read_text(encoding="utf-8")
        self.assertIn("NotifyIcon", txt)
        self.assertIn("plan_lock", txt)
        self.assertIn("package_release.py", txt)

    def test_03_bundled_skill_zip_helper_produces_valid_archive(self):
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

    def test_04_version_is_4_8_0(self):
        self.assertEqual(ag_v4_lib.__version__, "4.8.0")


if __name__ == "__main__":
    unittest.main()
