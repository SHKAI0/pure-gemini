from __future__ import annotations

import hashlib
import os
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock
from pathlib import Path

from ag_v4_lib.activity import MaintenanceBusy, activity_status, operation_lease
from ag_v4_lib.update_manager import activate_release, app_version, select_release, stage_release


def candidate(version="4.4.0", **fields):
    return dict(dict(version=version, channel="stable", platform="darwin", arch="arm64",
                     url="https://github.com/SHKAI0/pure-gemini/releases/download/v4.4.0/mac.zip",
                     sha256="0" * 64, required_capabilities=["mcp"]), **fields)


class Selection(unittest.TestCase):
    env = dict(platform="macos", arch="aarch64", gemini_version="1.147.6.1557", capabilities=["mcp"])

    def test_newest_compatible_stable_inclusive_min_exclusive_max(self):
        releases = [candidate("5.0.0", gemini_max="1.147.6.1557"), candidate("4.5.0", channel="beta"),
                    candidate("4.4.2", gemini_min="1.147.6.1557"), candidate("4.4.1")]
        self.assertEqual(select_release(releases, "4.3.0", self.env)["release"]["version"], "4.4.2")

    def test_unknown_host_version_and_capabilities(self):
        env = dict(self.env, gemini_version=None, capabilities=[])
        self.assertIsNone(select_release([candidate(gemini_min="1.0")], "4.3.0", env)["release"])
        self.assertIsNone(select_release([candidate()], "4.3.0", env)["release"])
        self.assertIsNotNone(select_release([candidate(required_capabilities=[], optional_capabilities=["x"])],
                                            "4.3.0", env)["release"])
        self.assertEqual(select_release([candidate()], "4.4.0", self.env)["state"], "up_to_date")

    def test_untrusted_or_malformed_manifest_cannot_be_selected(self):
        for fields in ({"url": "https://evil.example/pkg.zip"}, {"url": candidate()["url"] + "?token=123"},
                       {"sha256": "x"}, {"gemini_max": "future"}, {"required_capabilities": "mcp"},
                       {"version": "../4.4.0"}, {"platform": "linux"}, {"arch": None}):
            with self.subTest(fields=fields):
                self.assertIsNone(select_release([candidate(**fields)], "4.3.0", self.env)["release"])


class ArchiveAndActivation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.install = self.root / "install"
        self.state = self.root / "state"

    def package(self, version="4.4.0", additions=()):
        archive = self.root / "test.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            plist = plistlib.dumps({"CFBundleShortVersionString": version})
            zf.writestr("PureGemini.app/Contents/Info.plist", plist)
            for name, mode, data in [("PureGemini.app/Contents/MacOS/Test", stat.S_IFREG | 0o755, b"test"),
                                     *additions]:
                info = zipfile.ZipInfo(name)
                info.create_system = 3
                info.external_attr = mode << 16
                zf.writestr(info, data)
        return archive, hashlib.sha256(archive.read_bytes()).hexdigest()

    def stage(self, version):
        archive, digest = self.package(version)
        return stage_release(archive, digest, self.root / ("stage-" + version))

    def test_executable_and_safe_internal_link(self):
        archive, digest = self.package(additions=[("PureGemini.app/Contents/test", stat.S_IFLNK | 0o777,
                                                   b"MacOS/Test")])
        if os.name == "nt":
            self.skipTest("Windows application symlinks depend on account privilege")
        app = stage_release(archive, digest, self.root / "stage")
        self.assertEqual(app_version(app), "4.4.0")
        self.assertTrue(os.access(app / "Contents/MacOS/Test", os.X_OK))
        self.assertTrue((app / "Contents/test").is_symlink())
        self.assertEqual((app / "Contents/test").read_bytes(), b"test")

    def test_invalid_digest_version_and_paths_leave_no_partial_package(self):
        destination = self.root / "stage"
        archive, digest = self.package()
        with self.assertRaises(ValueError):
            stage_release(archive, "0" * 64, destination)
        for version in ("../bad", "04.4.0"):
            archive, digest = self.package(version)
            with self.assertRaises(ValueError):
                stage_release(archive, digest, destination)
        for entries in (
            [("../outside", stat.S_IFREG, b"data")],
            [("PureGemini.app/Contents/link", stat.S_IFLNK, b"../../outside")],
            [("PureGemini.app/Contents/link", stat.S_IFLNK, b"/tmp")],
            [("PureGemini.app/Contents/link", stat.S_IFLNK, b"MacOS"),
             ("PureGemini.app/Contents/link/child", stat.S_IFREG, b"data")],
            [("PureGemini.app/CONTENTS/Info.plist", stat.S_IFREG, b"data")],
            [("PureGemini.app/short", stat.S_IFLNK, b"."),
             ("PureGemini.app/indirect", stat.S_IFLNK, b"short/../PureGemini.app/Contents")],
            [("PureGemini.app/cycle", stat.S_IFLNK, b"cycle")],
        ):
            archive, digest = self.package(additions=entries)
            with self.assertRaises(ValueError):
                stage_release(archive, digest, destination)
            self.assertFalse((destination / "PureGemini.app").exists())

    def test_initial_activation_busy_health_failure_and_explicit_rollback(self):
        if os.name == "nt":
            self.skipTest("Windows application symlinks depend on account privilege")
        old, new = self.stage("4.4.0"), self.stage("4.5.0")
        self.state.mkdir()
        policy = self.state / "policy.json"
        policy.write_text("keep")
        current = self.install / "current"
        calls = []
        def stop():
            calls.append("stop")
            with self.assertRaises(MaintenanceBusy), operation_lease(self.state, "late"):
                self.fail()
        def start():
            calls.append("start-" + app_version(current.resolve()))
        with operation_lease(self.state, "work"):
            with self.assertRaises(MaintenanceBusy):
                activate_release(old, self.install, self.state, stop, start, lambda: True)
        self.assertEqual(calls, [])
        self.assertTrue(activate_release(old, self.install, self.state, stop, start, lambda: True)["ok"])
        original = current.resolve()
        calls.clear()
        result = activate_release(new, self.install, self.state, stop, start,
                                  lambda: app_version(current.resolve()) == "4.4.0")
        self.assertFalse(result["ok"])
        self.assertTrue(result["rolled_back"])
        self.assertEqual(calls, ["stop", "start-4.5.0", "stop", "start-4.4.0"])
        self.assertEqual(current.resolve(), original)
        prepared = self.install / "releases/4.5.0/PureGemini.app"
        self.assertTrue(activate_release(prepared, self.install, self.state, stop, start, lambda: True)["ok"])
        self.assertTrue(activate_release(original, self.install, self.state, stop, start, lambda: True)["ok"])
        self.assertEqual(policy.read_text(), "keep")

    def test_stop_failure_keeps_old_pointer(self):
        if os.name == "nt":
            self.skipTest("Windows application symlinks depend on account privilege")
        old, new = self.stage("4.4.0"), self.stage("4.5.0")
        activate_release(old, self.install, self.state, lambda: None, lambda: None, lambda: True)
        result = activate_release(new, self.install, self.state, lambda: False, lambda: None, lambda: True)
        self.assertFalse(result["ok"])
        self.assertEqual(app_version((self.install / "current").resolve()), "4.4.0")

    @unittest.skipIf(os.name == "nt", "Windows directory symlinks depend on account privilege")
    def test_crashed_update_blocks_admission_then_restores_old_before_retry(self):
        old, new = self.stage("4.4.0"), self.stage("4.5.0")
        activate_release(old, self.install, self.state, lambda: None, lambda: None, lambda: True)
        code = """
import os, sys
from pathlib import Path
from ag_v4_lib.update_manager import activate_release
activate_release(*map(Path, sys.argv[1:]), lambda: None, lambda: os._exit(31), lambda: True)
"""
        proc = subprocess.run([sys.executable, "-c", code, str(new), str(self.install), str(self.state)],
                              cwd=Path(__file__).resolve().parents[1], timeout=10)
        self.assertEqual(proc.returncode, 31)
        self.assertTrue(activity_status(self.state)["busy"])
        with self.assertRaises(MaintenanceBusy), operation_lease(self.state, "late"):
            self.fail()
        starts = []
        def start():
            starts.append(app_version((self.install / "current").resolve()))
        result = activate_release(new, self.install, self.state, lambda: None, start, lambda: True)
        self.assertTrue(result["ok"])
        self.assertEqual(starts, ["4.4.0", "4.5.0"])
        self.assertTrue((self.install / "previous").samefile(self.install / "releases/4.4.0/PureGemini.app"))
        self.assertFalse(activity_status(self.state)["busy"])

    def test_archive_limits_are_checked_at_staging(self):
        archive, digest = self.package()
        for limit in ("_ARCHIVE_LIMIT", "_ENTRY_LIMIT", "_FILE_LIMIT", "_TOTAL_LIMIT"):
            with self.subTest(limit=limit), mock.patch("ag_v4_lib.update_manager." + limit, 1):
                with self.assertRaises(ValueError):
                    stage_release(archive, digest, self.root / "stage")
                self.assertFalse((self.root / "stage/PureGemini.app").exists())

    @unittest.skipIf(os.name == "nt", "Windows directory symlinks depend on account privilege")
    def test_failed_old_health_keeps_recovery_pending(self):
        old, new = self.stage("4.4.0"), self.stage("4.5.0")
        activate_release(old, self.install, self.state, lambda: None, lambda: None, lambda: True)
        result = activate_release(new, self.install, self.state, lambda: None, lambda: None, lambda: False)
        self.assertFalse(result["ok"])
        self.assertFalse(result["rolled_back"])
        self.assertTrue(activity_status(self.state)["busy"])

    @unittest.skipIf(os.name == "nt", "Windows directory symlinks depend on account privilege")
    def test_reinstall_rejects_conflicting_existing_version(self):
        staged = self.stage("4.4.0")
        activate_release(staged, self.install, self.state, lambda: None, lambda: None, lambda: True)
        (staged / "Contents/MacOS/Test").write_bytes(b"modified")
        with self.assertRaises(ValueError):
            activate_release(staged, self.install, self.state, self.fail, self.fail, self.fail)
        self.assertEqual((self.install / "current/Contents/MacOS/Test").read_bytes(), b"test")

    def test_symlink_capability_error_precedes_lifecycle_mutation(self):
        old = self.stage("4.4.0")
        with mock.patch.object(Path, "symlink_to", side_effect=PermissionError):
            with self.assertRaisesRegex(RuntimeError, "permission to create"):
                activate_release(old, self.install, self.state, self.fail, self.fail, self.fail)
        self.assertFalse(activity_status(self.state)["busy"])
        self.assertFalse((self.install / "current").is_symlink())

    @unittest.skipIf(os.name == "nt", "Windows directory symlinks depend on account privilege")
    def test_failed_first_install_restores_empty_selection(self):
        old = self.stage("4.4.0")
        result = activate_release(old, self.install, self.state, lambda: None, lambda: None, lambda: False)
        self.assertFalse(result["ok"])
        self.assertTrue(result["rolled_back"])
        self.assertFalse(os.path.lexists(self.install / "current"))
        self.assertFalse(activity_status(self.state)["busy"])

    @unittest.skipIf(os.name == "nt", "Windows directory symlinks depend on account privilege")
    def test_explicit_recovery_restores_interrupted_first_install_without_retry(self):
        from ag_v4_lib.update_manager import recover_release

        first = self.stage("4.4.0")
        code = """
import os, sys
from pathlib import Path
from ag_v4_lib.update_manager import activate_release
activate_release(*map(Path, sys.argv[1:]), lambda: None, lambda: os._exit(31), lambda: True)
"""
        proc = subprocess.run([sys.executable, "-c", code, str(first), str(self.install), str(self.state)],
                              cwd=Path(__file__).resolve().parents[1], timeout=10)
        self.assertEqual(proc.returncode, 31)
        stopped = []
        with self.assertRaises(ValueError):
            recover_release(self.root / "other", self.state, self.fail, self.fail, self.fail)
        self.assertTrue(recover_release(self.install, self.state, lambda: stopped.append(True), self.fail, self.fail))
        self.assertEqual(stopped, [True])
        self.assertFalse(os.path.lexists(self.install / "current"))
        self.assertFalse(activity_status(self.state)["busy"])
        self.assertFalse(recover_release(self.install, self.state, self.fail, self.fail, self.fail))

    @unittest.skipIf(os.name == "nt", "Windows directory symlinks depend on account privilege")
    def test_activate_release_auto_prunes_obsolete_versions_while_keeping_current_and_previous(self):
        for ver in ("4.4.0", "4.5.0", "4.6.0", "4.7.0"):
            staged = self.stage(ver)
            res = activate_release(staged, self.install, self.state, lambda: None, lambda: None, lambda: True)
            self.assertTrue(res["ok"])
        custom_dir = self.install / "releases" / "custom-keep"
        custom_dir.mkdir(exist_ok=True)
        res5 = activate_release(self.stage("4.8.0"), self.install, self.state, lambda: None, lambda: None, lambda: True)
        self.assertTrue(res5["ok"])
        self.assertIn("4.5.0", res5.get("pruned_versions", []))
        remaining = sorted(p.name for p in (self.install / "releases").iterdir())
        self.assertEqual(remaining, ["4.6.0", "4.7.0", "4.8.0", "custom-keep"])
        self.assertEqual(app_version((self.install / "current").resolve()), "4.8.0")
        self.assertEqual(app_version((self.install / "previous").resolve()), "4.7.0")
