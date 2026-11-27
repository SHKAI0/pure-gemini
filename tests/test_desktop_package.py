"""Exercise the macOS bundle layout and portable runtime input boundary."""

from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BUILDER = PROJECT_ROOT / "scripts" / "build_macos_app.py"
ENTRYPOINTS = (
    "pure_gemini_desktop.py",
    "pure_gemini_v4.py",
    "pure_gemini_supervisor.py",
    "pure_gemini_mcp.py",
    "pure_gemini_client.py",
)


@unittest.skipUnless(sys.platform == "darwin", "macOS SDK is required")
class DesktopPackageTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runtime = self.root / "python-runtime"
        self.source = self.root / "source"
        self.output = self.root / "build" / "PureGemini.app"
        (self.runtime / "bin").mkdir(parents=True)
        python = self.runtime / "bin" / "python3.12"
        python.write_text("#!/bin/sh\nprintf 'Python 3.12.0\\n'\n", encoding="utf-8")
        python.chmod(0o755)
        (self.runtime / "bin" / "python3").symlink_to("python3.12")
        (self.runtime / ".git").mkdir()
        runtime_license = self.runtime / "lib" / "python3.12" / "LICENSE.txt"
        runtime_license.parent.mkdir(parents=True)
        runtime_license.write_text("fixture Python license", encoding="utf-8")
        (self.source / "ag_v4_lib" / "__pycache__").mkdir(parents=True)
        for name in ENTRYPOINTS:
            (self.source / name).write_text("# test source\n", encoding="utf-8")
        (self.source / "ag_v4_lib" / "__init__.py").touch()
        (self.source / "ag_v4_lib" / "__pycache__" / "cache.pyc").touch()
        (self.source / "local-service.json").touch()

    def build(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable, str(BUILDER), "--python-runtime", str(self.runtime),
                "--source-root", str(self.source), "--output", str(self.output), *args,
            ],
            capture_output=True, text=True, timeout=120, check=False,
        )

    def test_bundle_layout_and_input_filtering(self) -> None:
        self.assertTrue(BUILDER.is_file(), "macOS bundle builder is missing")
        sdk = subprocess.run(["/usr/bin/xcrun", "--find", "swiftc"], capture_output=True)
        if sdk.returncode:
            self.skipTest("Xcode command-line tools are unavailable")
        browser = self.root / "agent-browser"
        browser.write_text("#!/bin/sh\nprintf 'agent-browser 0.38.1\\n'\n", encoding="utf-8")
        browser.chmod(0o755)
        license_file = self.root / "agent-browser-license"
        license_file.write_text("fixture agent-browser license", encoding="utf-8")

        result = self.build("--agent-browser-bin", str(browser), "--agent-browser-license", str(license_file))

        self.assertEqual(result.returncode, 0, result.stderr)
        contents = self.output / "Contents"
        with (contents / "Info.plist").open("rb") as file:
            metadata = plistlib.load(file)
        self.assertEqual(metadata["CFBundleIdentifier"], "local.puregemini.companion")
        source_info = plistlib.loads((PROJECT_ROOT / 'desktop/macos/Info.plist').read_bytes())
        self.assertEqual(metadata["CFBundleShortVersionString"], source_info["CFBundleShortVersionString"])
        self.assertEqual(metadata["CFBundleVersion"], source_info["CFBundleVersion"])
        self.assertTrue(metadata["LSUIElement"])
        self.assertTrue(os.access(contents / "MacOS" / metadata["CFBundleExecutable"], os.X_OK))
        resources = contents / "Resources"
        release = json.loads((resources / "release.json").read_text(encoding="utf-8"))
        self.assertEqual(release["version"], metadata["CFBundleShortVersionString"])
        self.assertEqual(release["python_version"], "3.12.0")
        self.assertEqual(release["agent_browser_version"], "0.38.1")
        python = resources / "runtime" / "python" / "bin" / "python3"
        self.assertEqual(os.readlink(python), "python3.12")
        self.assertTrue(os.access(python, os.X_OK))
        self.assertTrue(os.access(resources / "bin" / "agent-browser", os.X_OK))
        self.assertTrue((resources / "runtime" / "python" / "lib" / "python3.12" / "LICENSE.txt").is_file())
        self.assertEqual((resources / "licenses" / "agent-browser.txt").read_bytes(), license_file.read_bytes())
        self.assertTrue((resources / "runtime" / "app" / "ag_v4_lib" / "__init__.py").is_file())
        for name in ENTRYPOINTS:
            self.assertTrue((resources / "runtime" / "app" / name).is_file(), name)
        for name in (".git", "__pycache__", "local-service.json"):
            self.assertEqual(list(contents.rglob(name)), [], name)

        again = self.build()
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("already exists", again.stderr)
        self.assertTrue(python.exists())

    def test_outside_runtime_link_is_rejected_without_publishing_app(self) -> None:
        self.assertTrue(BUILDER.is_file(), "macOS bundle builder is missing")
        (self.root / "external").touch()
        (self.runtime / "bin" / "external").symlink_to("../../external")

        result = self.build()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("runtime symlink", result.stderr)
        self.assertFalse(self.output.exists())

    def test_browser_binary_requires_license(self) -> None:
        browser = self.root / "agent-browser" / "bin" / "agent-browser"
        browser.parent.mkdir(parents=True)
        browser.write_text("#!/bin/sh\nprintf 'agent-browser 0.38.1\\n'\n", encoding="utf-8")
        browser.chmod(0o755)

        result = self.build("--agent-browser-bin", str(browser))

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("agent-browser license", result.stderr)
        self.assertFalse(self.output.exists())
