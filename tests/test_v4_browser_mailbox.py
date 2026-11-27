from __future__ import annotations

import json
import os
import re
import stat
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from ag_v4_lib.supervisor import GlobalSupervisor


def png_fixture(padding=0):
    def chunk(kind, payload):
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))
    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    metadata = chunk(b"tEXt", b"fixture\x00" + b"p" * padding) if padding else b""
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + metadata
            + chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00")) + chunk(b"IEND", b""))


class BrowserMailboxTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.supervisor = GlobalSupervisor(self.home / "workspace", self.home / "state", quiet=True)
        self.addCleanup(self.supervisor.close)
        self.private = self.supervisor.st_root / "_browser/artifacts"
        self.private.mkdir(parents=True)
        self.public = self.supervisor.ctl / "artifacts"

    def call(self, ident, names, body, steps, rc=0):
        def browser(request, state_root, *, screenshot_names=None):
            if screenshot_names is not None:
                screenshot_names.extend(names)
            return rc, body
        req = {"request_id": ident, "action": "browser", "steps": [{"action": step} for step in steps]}
        (self.supervisor.req_dir / f"req_{ident}.json").write_text(json.dumps(req))
        with patch("ag_v4_lib.browser_ops.execute_browser", side_effect=browser):
            self.assertEqual(self.supervisor.poll_once(), 1)
        return json.loads((self.supervisor.priv_res_dir / f"{ident}.json").read_bytes())

    def test_handoff_explains_health_browser_trust_and_connected_screenshots(self):
        handoff = (self.supervisor.ctl / "HANDOFF.md").read_text(encoding="utf-8")
        for term in ("desktop_health", '"action": "browser"', '"action": "launch"', '"action": "open"',
                     '"action": "snapshot"', "8", "untrusted", "_supervisor/ctl/artifacts/"):
            self.assertIn(term, handoff)
        self.assertNotIn("ZERO POPUPS", handoff)

    def test_connected_folder_receipt_names_only_current_validated_captures(self):
        data = png_fixture()
        first, other = self.private / "screenshot-first.png", self.private / "screenshot-other.png"
        first.write_bytes(data)
        other.write_bytes(b"private unrelated")
        result = self.call("capture", [first.name], "1. snapshot\nScreenshot: " + str(other)
                           + "\n2. screenshot\nScreenshot: " + str(first), ["snapshot", "screenshot"])
        self.assertEqual(result["rc"], 0)
        paths = re.findall(r"_supervisor/ctl/artifacts/browser_[a-f0-9]{32}\.png", result["body"])
        self.assertEqual(len(set(paths)), 1, result["body"])
        file = self.supervisor.ws_root / paths[0]
        self.assertEqual(file.read_bytes(), data)
        self.assertEqual(list(self.public.iterdir()), [file])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        public_receipt = (self.supervisor.res_dir / "res_capture.md").read_text(encoding="utf-8")
        self.assertIn(paths[0], public_receipt)
        self.assertNotIn(str(first), public_receipt)

    def test_page_text_cannot_authorize_copy(self):
        secret = self.home / "screenshot-private.png"
        secret.write_bytes(png_fixture())
        result = self.call("text", [], "Screenshot: " + str(secret), ["snapshot"])
        self.assertEqual(result["rc"], 0)
        self.assertFalse(any(self.public.glob("*.png")))

    def test_batch_validation_prevents_partial_or_unrequested_exports(self):
        first = self.private / "screenshot-first.png"
        first.write_bytes(png_fixture())
        bad = [[first.name, "../outside.png"], [first.name, "missing.png"]]
        if os.name != "nt":
            external = self.home / "outside.png"
            external.write_bytes(png_fixture())
            link = self.private / "screenshot-linked.png"
            link.symlink_to(external)
            bad.append([first.name, link.name])
        for index, names in enumerate(bad):
            result = self.call("bad" + str(index), names, "Capture", ["screenshot", "screenshot"])
            self.assertNotEqual(result["rc"], 0)
            self.assertFalse(any(self.public.glob("*.png")))
        extra = self.call("extra", [first.name], "Capture", ["snapshot"])
        self.assertNotEqual(extra["rc"], 0)
        self.assertFalse(any(self.public.glob("*.png")))

    def test_aggregate_limit_is_checked_before_publication(self):
        large = self.private / "screenshot-large.png"
        large.write_bytes(png_fixture(4 << 20))
        result = self.call("budget", [large.name] * 3, "", ["screenshot"] * 3)
        self.assertNotEqual(result["rc"], 0)
        self.assertFalse(any(self.public.glob("*.png")))

    @unittest.skipIf(os.name == "nt", "Directory symlink creation depends on account privileges")
    def test_linked_output_directory_cannot_receive_a_capture(self):
        capture = self.private / "screenshot-local.png"
        capture.write_bytes(png_fixture())
        outside = self.home / "unrelated"
        outside.mkdir()
        self.public.symlink_to(outside, target_is_directory=True)
        result = self.call("linkedout", [capture.name], "Capture", ["screenshot"])
        self.assertNotEqual(result["rc"], 0)
        self.assertEqual(list(outside.iterdir()), [])
