from __future__ import annotations

import base64
import json
import os
import plistlib
import subprocess
import struct
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

from ag_v4_lib.activity import maintenance_guard
from ag_v4_lib.desktop_state import gemini_metadata
from ag_v4_lib.mcp_server import HarnessBridge, MCPStdioServer
from ag_v4_lib.supervisor import GlobalSupervisor
from ag_v4_lib.runner_v4 import V4Runner


ROOT = Path(__file__).resolve().parents[1]


class MaintenanceIntegration(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.state = self.home / "state"
        self.ws = self.home / "ws"
        self.bridge = HarnessBridge(self.ws, self.state)

    def maintenance_from_child(self):
        code = """
import pathlib, sys
from ag_v4_lib.activity import MaintenanceBusy, maintenance_guard
try:
    with maintenance_guard(pathlib.Path(sys.argv[1])):
        pass
except MaintenanceBusy:
    sys.exit(75)
"""
        return subprocess.run([sys.executable, "-c", code, str(self.state)], cwd=ROOT, timeout=8).returncode

    def test_finished_action_stays_active_until_durable_supervisor_and_slot_receipt(self):
        sup = GlobalSupervisor(self.ws, self.state, quiet=True)
        self.addCleanup(sup.close)
        repo = self.home / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Local", "-c", "user.email=local@invalid",
                        "commit", "-q", "--allow-empty", "-m", "fixture"], check=True)
        slot = V4Runner(repo, self.ws / "demo/ctl", self.state / "demo", "none", "none",
                        state_root=self.state, quiet=True)
        self.addCleanup(slot.close)
        for obj, receipt, action in ((sup, "save_private_sup_receipt", "slot_list"),
                                     (slot, "save_private_receipt", "not_implemented")):
            with self.subTest(receipt=receipt):
                save = getattr(obj, receipt)
                def verify_then_save(*args):
                    self.assertEqual(self.maintenance_from_child(), 75)
                    return save(*args)
                (obj.req_dir / "req_test.json").write_text(json.dumps(dict(action=action, request_id="test")))
                with mock.patch.object(obj, receipt, side_effect=verify_then_save):
                    self.assertEqual(obj.poll_once(), 1)
                self.assertTrue((obj.priv_res_dir / "test.json").is_file())

    def test_stopped_bridge_rejects_call_without_creating_or_migrating_supervisor(self):
        with maintenance_guard(self.state):
            rc, _ = self.bridge.call_supervisor({"action": "slot_list"})
            self.assertEqual(rc, 75)
            self.assertFalse((self.state / "_supervisor/host_policy.json").exists())
        rc, msg = self.bridge.call_supervisor({"action": "desktop_health"})
        self.assertNotEqual(rc, 0)
        self.assertIn("STOPPED", msg)
        self.assertFalse((self.state / "_supervisor/host_policy.json").exists())

    def test_actual_live_health_bypasses_only_health_while_normal_queue_is_preserved(self):
        proc = subprocess.Popen([sys.executable, "pure_gemini_supervisor.py", "watch",
                                 "--state-root", str(self.state), "--workspaces-root", str(self.ws), "--quiet"],
                                cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def stop():
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)
        self.addCleanup(stop)
        ctl = self.ws / "_supervisor/ctl"
        deadline = time.monotonic() + 5
        while not (ctl / "HANDOFF.md").is_file():
            if time.monotonic() > deadline or proc.poll() is not None:
                self.fail("test supervisor did not start")
            time.sleep(0.02)
        with maintenance_guard(self.state):
            req = ctl / "requests/req_queued.json"
            req.write_text(json.dumps(dict(action="slot_list", request_id="queued")))
            rc, out = self.bridge.call_supervisor({"action": "desktop_health"}, timeout=5)
            self.assertEqual(rc, 0, out)
            self.assertEqual(json.loads(out)["pid"], proc.pid)
            self.assertTrue(req.exists())
            self.assertFalse((self.state / "_supervisor/completed_sup.json").exists())
            rc, _ = self.bridge.call_supervisor({"action": "slot_list"}, timeout=2)
            self.assertEqual(rc, 75)
        deadline = time.monotonic() + 5
        self.assertEqual(self.bridge.call_supervisor({"action": "slot_list"}, timeout=5)[0], 0)
        # The bridge receives its own acknowledgement; req_bridge_* may sort ahead of req_queued.
        receipt = self.state / "_supervisor/receipts/queued.json"
        while not receipt.is_file():
            if proc.poll() is not None or time.monotonic() >= deadline:
                inflight = self.state / "_supervisor/inflight/queued.json"
                self.fail(f"Queued receipt did not arrive (exit={proc.poll()}, queued={req.exists()}, "
                          f"inflight={inflight.exists()})")
            time.sleep(0.02)
        result = json.loads(receipt.read_bytes())
        self.assertEqual((result["req_id"], result["action"], result["rc"]), ("queued", "slot_list", 0))

    def test_cli_provision_and_check_reject_existing_maintenance_before_writes(self):
        with maintenance_guard(self.state):
            for mode in ("start", "once", "check", "call"):
                result = subprocess.run([sys.executable, "pure_gemini_v4.py", mode,
                                         "--main-repo", str(self.home / "nonexistent"),
                                         "--state-root", str(self.state), "--workspaces-root", str(self.ws)],
                                        cwd=ROOT, capture_output=True, text=True, timeout=8)
                self.assertEqual(result.returncode, 75, result.stderr)
                self.assertIn("MAINTENANCE_BUSY", result.stdout + result.stderr)

    def test_once_supervisor_denied_before_policy_initialization(self):
        with maintenance_guard(self.state):
            result = subprocess.run([sys.executable, "pure_gemini_supervisor.py", "once", "--quiet",
                                     "--policy", "standard", "--workspaces-root", str(self.ws),
                                     "--state-root", str(self.state)], cwd=ROOT, capture_output=True, timeout=8)
            self.assertEqual(result.returncode, 75)
            self.assertFalse((self.state / "_supervisor/host_policy.json").exists())

    def test_malformed_gemini_plist_is_unknown(self):
        app = self.home / "Gemini.app"
        (app / "Contents").mkdir(parents=True)
        for data in (plistlib.dumps(["unexpected"]), b'<?xml version="1.0"?><plist><dict>'):
            (app / "Contents/Info.plist").write_bytes(data)
            self.assertEqual(gemini_metadata(app)["state"], "unknown")

    def test_live_bridge_wait_and_direct_final_check_hold_cross_process_admission(self):
        sup = GlobalSupervisor(self.ws, self.state, quiet=True)
        try:
            def while_waiting(*args, **kwargs):
                self.assertEqual(self.maintenance_from_child(), 75)
                return 0, "done"
            with mock.patch.object(self.bridge, "_dispatch_to_live_supervisor", side_effect=while_waiting):
                self.assertEqual(self.bridge.call_supervisor({"action": "slot_list"}), (0, "done"))
        finally:
            sup.close()
        import pure_gemini_v4
        def during_check(*args, **kwargs):
            self.assertEqual(self.maintenance_from_child(), 75)
            return 0
        argv = ["pure_gemini_v4.py", "check", "--repo", str(self.home), "--state-root", str(self.state),
                "--workspaces-root", str(self.ws)]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(pure_gemini_v4, "run_final_delivery_check",
                                                                     side_effect=during_check):
            with self.assertRaises(SystemExit) as exited:
                pure_gemini_v4.main()
        self.assertEqual(exited.exception.code, 0)

    def png(self, padding=0):
        def chunk(tag, payload):
            return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload))
        header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
        extra = chunk(b"tEXt", b"fixture\x00" + b"x"*padding) if padding else b""
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + extra
                + chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00")) + chunk(b"IEND", b""))

    def browser_rpc(self):
        server = MCPStdioServer(self.bridge)
        response = server.handle_rpc_object({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                             "params": {"name": "pg_browser", "arguments": {"steps": [{"action": "screenshot"}]}}})
        return response["result"]

    def test_mcp_returns_only_captured_png_and_preserves_failed_step_state(self):
        png = self.png()
        artifacts = self.state / "_browser/artifacts"
        artifacts.mkdir(parents=True)
        (artifacts / "screenshot-fixture.png").write_bytes(png)
        def capture(request, state, *, screenshot_names):
            screenshot_names.append("screenshot-fixture.png")
            return 1, "Screenshot: other-private-file\nA later step failed."
        with mock.patch("ag_v4_lib.browser_ops.execute_browser", side_effect=capture):
            result = self.browser_rpc()
        self.assertTrue(result["isError"])
        text, image = result["content"]
        self.assertIn("later step failed", text["text"])
        self.assertEqual(image["type"], "image")
        self.assertEqual(image["mimeType"], "image/png")
        self.assertEqual(base64.b64decode(image["data"], validate=True), png)

    def test_mcp_rejects_untrusted_names_symlinks_invalid_png_and_aggregate_overflow(self):
        artifacts = self.state / "_browser/artifacts"
        artifacts.mkdir(parents=True)
        (artifacts / "screenshot-invalid.png").write_bytes(b"invalid")
        (artifacts / "screenshot-large.png").write_bytes(self.png(4 << 20))
        batches = [["../other.png"], ["screenshot-invalid.png"], ["screenshot-large.png"] * 2]
        if os.name != "nt":
            (artifacts / "screenshot-link.png").symlink_to("screenshot-large.png")
            batches.append(["screenshot-link.png"])
        for names in batches:
            with self.subTest(names=names), mock.patch.object(self.bridge, "call_supervisor",
                    return_value=(0, json.dumps({"text": "Capture finished.", "screenshots": names}))):
                result = self.browser_rpc()
                self.assertTrue(result["isError"])
                self.assertEqual([block["type"] for block in result["content"]], ["text"])
                self.assertIn("Capture finished.", result["content"][0]["text"])
