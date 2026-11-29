"""Cross-platform & Windows native compatibility + security tests for Pure-Gemini V4.2.2."""
from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ag_v4_lib
from ag_v4_lib import git_ops, platform_compat, supervisor
from ag_v4_lib.git_ops import (
    extract_git_archive,
    is_ephemeral_cache_path,
    parse_command_stages,
    resolve_safe_repo_path,
    run_cmd_stages_bounded,
    sh_git,
)
from ag_v4_lib.kqueue_watcher import KqueueWorkspaceWatcher
from ag_v4_lib.platform_compat import (
    IS_WINDOWS,
    file_uri_to_path,
    hidden_subprocess_kwargs,
    lock_file,
    real_user_home,
    rmtree_robust,
    safe_chmod,
    safe_replace,
    trusted_install_prefixes,
    trusted_system_bin_dirs,
    unlock_file,
    windows_chromium_candidates,
)
from ag_v4_lib.supervisor import (
    _is_standard_preset_recipe,
    check_argv_safety,
    resolve_trusted_host_binary,
)
from ag_v4_lib.ui_probe import probe_frontend_target


class TestV4WindowsCompat(unittest.TestCase):
    def test_version_and_pyproject_windows_classifier(self) -> None:
        self.assertEqual(ag_v4_lib.__version__, "4.12.0")
        toml_txt = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('version = "4.12.0"', toml_txt)
        self.assertIn("Operating System :: Microsoft :: Windows", toml_txt)
        self.assertIn("pure-gemini-mcp", toml_txt)

    def test_cross_platform_file_lock_and_unlock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_p = pathlib.Path(tmp) / "runner.lock"
            fh1 = lock_p.open("a+", encoding="utf-8")
            fh2 = lock_p.open("a+", encoding="utf-8")
            try:
                lock_file(fh1, blocking=False)
                with self.assertRaises(BlockingIOError):
                    lock_file(fh2, blocking=False)
                unlock_file(fh1)
                lock_file(fh2, blocking=False)
                unlock_file(fh2)
            finally:
                fh1.close()
                fh2.close()

    def test_real_user_home_safe_chmod_safe_replace_and_rmtree_robust(self) -> None:
        home = real_user_home()
        self.assertTrue(home.is_dir())
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            src = root / "a.tmp"
            dst = root / "a.txt"
            src.write_text("ok", encoding="utf-8")
            safe_chmod(src, 0o600)
            safe_replace(src, dst)
            self.assertEqual(dst.read_text(encoding="utf-8"), "ok")
            sub = root / "ro_dir"
            sub.mkdir()
            ro_file = sub / "ro.txt"
            ro_file.write_text("locked", encoding="utf-8")
            ro_file.chmod(0o444)
            rmtree_robust(sub)
            self.assertFalse(sub.exists())

    def test_file_uri_to_path_posix_and_windows_no_double_unquote(self) -> None:
        if IS_WINDOWS:
            p = file_uri_to_path("file:///C:/Users/demo/web/index.html")
            self.assertEqual(str(p).lower(), r"c:\users\demo\web\index.html")
        else:
            p = file_uri_to_path("file:///tmp/demo/index.html")
            self.assertEqual(p, pathlib.Path("/tmp/demo/index.html"))
            with mock.patch.object(platform_compat, "IS_WINDOWS", True), mock.patch(
                "urllib.request.url2pathname", return_value=r"C:\Users\demo\100%20test\index.html"
            ) as mock_u2p:
                wp = file_uri_to_path("file:///C:/Users/demo/100%2520test/index.html")
                mock_u2p.assert_called_once_with("/C:/Users/demo/100%2520test/index.html")
                self.assertEqual(str(wp), r"C:\Users\demo\100%20test\index.html")

    def test_parse_command_stages_preserves_backslashes_mid_quotes_and_quoted_and(self) -> None:
        with mock.patch.object(git_ops, "IS_WINDOWS", True):
            stages = parse_command_stages(
                r'"C:\Python313\python.exe" -m pytest --junitxml="a b.xml" -k "foo && bar" && pytest -q'
            )
            self.assertEqual(
                stages,
                [
                    [r"C:\Python313\python.exe", "-m", "pytest", "--junitxml=a b.xml", "-k", "foo && bar"],
                    ["pytest", "-q"],
                ],
            )

    def test_fallback_watcher_emits_target_tags_when_kqueue_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            req_d = root / "req"
            ctl_d = root / "ctl"
            git_d = root / ".git"
            wt_d = root / "wt"
            for d in (req_d, ctl_d, git_d, wt_d):
                d.mkdir()
            idx_f = git_d / "index"
            idx_f.write_bytes(b"v1")

            with mock.patch("ag_v4_lib.kqueue_watcher.hasattr", return_value=False):
                w = KqueueWorkspaceWatcher(req_d, ctl_d, git_d, wt_d)
                try:
                    evs0 = w.wait_events(timeout=0.01)
                    self.assertIn("fallback_tick", evs0)
                    idx_f.write_bytes(b"v2_longer")
                    evs1 = w.wait_events(timeout=0.01)
                    self.assertIn("git_index", evs1)
                finally:
                    w.close()

    def test_stdlib_tarfile_extract_git_archive_and_per_user_windows_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo = root / "repo"
            snap = root / "snap"
            repo.mkdir()
            snap.mkdir()
            sh_git(["init", "-q", "-b", "main"], cwd=repo)
            sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=repo)
            sh_git(["config", "user.name", "CIRunner"], cwd=repo)
            (repo / "pkg").mkdir()
            (repo / "pkg" / "core.py").write_text("X = 7\n", encoding="utf-8")
            sh_git(["add", "-A"], cwd=repo)
            sh_git(["commit", "-q", "-m", "init"], cwd=repo)
            _, head_sha = sh_git(["rev-parse", "HEAD"], cwd=repo)
            ok, err = extract_git_archive(repo, head_sha, snap, forbidden_roots=[repo])
            self.assertTrue(ok, err)
            self.assertEqual((snap / "pkg" / "core.py").read_text(encoding="utf-8"), "X = 7\n")

            # Verify per-user Windows Python (`%USERPROFILE%\AppData\Local\Programs\Python\...`) is permitted when matching sys.executable.parent
            fake_home = root / "winhome"
            fake_py_dir = fake_home / "AppData" / "Local" / "Programs" / "Python" / "Python313"
            fake_py_dir.mkdir(parents=True)
            fake_py = fake_py_dir / ("python.exe" if IS_WINDOWS else "python3")
            fake_py.write_bytes(b"#!/bin/sh\nexit 0\n")
            fake_py.chmod(0o755)
            other_tmp = root / "other_tmp"
            other_tmp.mkdir()
            with mock.patch.object(supervisor, "IS_WINDOWS", True), mock.patch.object(
                supervisor, "real_user_home", return_value=fake_home
            ), mock.patch.object(
                supervisor.tempfile, "gettempdir", return_value=str(other_tmp)
            ), mock.patch.object(
                supervisor, "TRUSTED_SYSTEM_BIN_DIRS", (fake_py_dir,)
            ), mock.patch.object(
                supervisor, "TRUSTED_INSTALL_PREFIXES", (fake_py_dir,)
            ), mock.patch.object(
                supervisor.sys, "executable", str(fake_py)
            ):
                resolved, r_err = resolve_trusted_host_binary(fake_py.name)
                self.assertIsNotNone(resolved, r_err)

    def test_bounded_command_execution_works_on_current_os_and_thread_reader(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            log_p = root / "cmd.log"
            rc, out = run_cmd_stages_bounded([sys.executable, "-c", "print('HELLO_WIN_COMPAT')"], root, log_p, timeout=10.0)
            self.assertEqual(rc, 0, out)
            self.assertIn("HELLO_WIN_COMPAT", out)

            log_p2 = root / "cmd_thr.log"
            with mock.patch.object(git_ops, "IS_WINDOWS", True):
                rc2, out2 = run_cmd_stages_bounded([sys.executable, "-c", "print('HELLO_THREADED_PIPE')"], root, log_p2, timeout=10.0)
            self.assertEqual(rc2, 0, out2)
            self.assertIn("HELLO_THREADED_PIPE", out2)

    def test_windows_security_guardrails_suffixes_shells_backslashes_and_unc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = pathlib.Path(tmp).resolve()
            (cwd / "ok.txt").write_text("hi", encoding="utf-8")

            blocked = [
                ["cmd", "/c", "whoami"],
                ["cmd.exe", "/c", "whoami"],
                ["powershell.exe", "-Command", "Get-Process"],
                ["pwsh.exe", "-c", "ls"],
                ["bash.exe", "-c", "id"],
                ["C:git.exe", "status"],
                ["git.exe", "push", "--force", "origin", "main"],
                ["git.exe", "config", "core.hooksPath", "/tmp/x"],
                ["gh.exe", "auth", "status", "--show-token"],
                ["rg.exe", "--pre=sh", "foo"],
                ["rg", r"..\..\secret.txt"],
                ["rg", r"sub\.env"],
                ["rg", r"C:\Windows\System32\drivers\etc\hosts"],
                ["rg", r"\\attacker\share\file.txt"],
            ]
            for argv in blocked:
                ok, err = check_argv_safety(argv, cwd=cwd)
                self.assertFalse(ok, f"Expected Windows security guardrail to block {argv}")
                self.assertIn("GUARDRAIL_BLOCKED", err)

            self.assertFalse(_is_standard_preset_recipe("pytest C:/other/test_evil.py"))
            self.assertFalse(_is_standard_preset_recipe(r"pytest \\server\share\test.py"))

            for bad_rel in (r".git\config", ".GIT/config", r"C:\Windows\win.ini", r"\\server\share\a.py", r"..\escape.py"):
                with self.assertRaises(ValueError, msg=f"Expected blocked: {bad_rel}"):
                    resolve_safe_repo_path(cwd, bad_rel, must_exist=False)

            self.assertTrue(is_ephemeral_cache_path(r"node_modules\pkg\index.js"))
            self.assertTrue(is_ephemeral_cache_path(r"src\__pycache__\mod.cpython-313.pyc"))

            ctl = pathlib.Path(tmp).resolve() / "ctl"
            ctl.mkdir()
            (cwd / "smb.html").write_text('<!doctype html><img src="//attacker/share/p.png">', encoding="utf-8")
            rc_smb, out_smb = probe_frontend_target(cwd, ctl, "req_smb", "smb.html")
            self.assertEqual(rc_smb, 1)
            self.assertIn("[ASSET_ESCAPE]", out_smb)
            rc_unc, out_unc = probe_frontend_target(cwd, ctl, "req_unc", "file://attacker/share/index.html")
            self.assertEqual(rc_unc, 1)
            self.assertIn("SECURITY_REJECTED", out_unc)

    def test_windows_trusted_dirs_chromium_and_installer_script(self) -> None:
        with mock.patch.object(platform_compat, "IS_WINDOWS", True):
            bin_dirs = trusted_system_bin_dirs()
            prefixes = trusted_install_prefixes()
            chromes = windows_chromium_candidates()
            kwargs = hidden_subprocess_kwargs()
            self.assertTrue(any("Git" in str(d) for d in bin_dirs))
            self.assertFalse(any(str(p).rstrip("\\/").lower().endswith("programdata") for p in prefixes))
            self.assertTrue(any("chocolatey" in str(p).lower() for p in prefixes))
            self.assertTrue(any("chrome.exe" in str(c).lower() for c in chromes))
            self.assertIn("creationflags", kwargs)

        ps1 = REPO_ROOT / "scripts" / "install_windows.ps1"
        self.assertTrue(ps1.is_file())
        txt = ps1.read_text(encoding="utf-8")
        self.assertIn("Register-ScheduledTask", txt)
        self.assertIn("CurrentVersion\\Run", txt)
        self.assertIn("Stop-ExistingSupervisor", txt)
        self.assertIn("WindowsApps", txt)
        self.assertIn("-Policy", txt)
        self.assertIn("-Uninstall", txt)


if __name__ == "__main__":
    unittest.main()
