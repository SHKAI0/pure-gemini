from __future__ import annotations

import base64
import hashlib
import json
import os
import signal
import socket
import threading
import time
import unittest
from pathlib import Path
import tempfile

from ag_v4_lib.desktop_service import DesktopService
from ag_v4_lib.desktop_state import DesktopPaths
from ag_v4_lib.user_chrome_bridge import (
    _WS_GUID,
    _connect_upstream_ws,
    _devtools_candidates,
    _devtools_channel_candidates,
    _read_http_headers,
    _ws_read_message,
    _ws_send_frame,
    bridge_health,
    connect_user_chrome,
    user_browser_status,
)


def _start_mock_chrome(testcase: unittest.TestCase):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    testcase.addCleanup(srv.close)
    upstream_port = srv.getsockname()[1]

    state = {"ws_accept_count": 0}
    stop_event = threading.Event()
    testcase.addCleanup(stop_event.set)

    def mock_chrome_upstream():
        while not stop_event.is_set():
            try:
                srv.settimeout(0.5)
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            headers = _read_http_headers(conn)
            if not headers or b"Upgrade: websocket" not in headers:
                conn.close()
                continue
            state["ws_accept_count"] += 1
            time.sleep(0.1)
            key = ""
            for ln in headers.decode("utf-8", "replace").splitlines():
                if ln.lower().startswith("sec-websocket-key:"):
                    key = ln.split(":", 1)[1].strip()
            accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )
            send_lock = threading.Lock()
            try:
                while not stop_event.is_set():
                    raw = _ws_read_message(conn, on_ping=lambda p: _ws_send_frame(conn, send_lock, 0xA, p, masked=False))
                    if raw is None:
                        break
                    req = json.loads(raw.decode("utf-8"))
                    method = req.get("method")
                    if method == "Target.attachToTarget":
                        sid = f"sid-{req.get('params', {}).get('targetId', 'x')}"
                        reply = json.dumps({"id": req["id"], "result": {"sessionId": sid}}).encode("utf-8")
                        _ws_send_frame(conn, send_lock, 0x1, reply, masked=False)
                        # Emit a session-scoped event that should ONLY go to the client owning `sid`
                        scoped_evt = json.dumps({
                            "method": "Page.frameNavigated",
                            "sessionId": sid,
                            "params": {"sid": sid},
                        }).encode("utf-8")
                        _ws_send_frame(conn, send_lock, 0x1, scoped_evt, masked=False)
                    else:
                        reply = json.dumps({"id": req["id"], "result": {"echo": method, "port": upstream_port}}).encode("utf-8")
                        _ws_send_frame(conn, send_lock, 0x1, reply, masked=False)
                        evt = json.dumps({"method": "Target.targetInfoChanged", "params": {"ok": True}}).encode("utf-8")
                        _ws_send_frame(conn, send_lock, 0x1, evt, masked=False)
            finally:
                conn.close()

    threading.Thread(target=mock_chrome_upstream, daemon=True).start()
    return upstream_port, state


class UserChromeBridgeTests(unittest.TestCase):
    def test_status_creates_no_files_and_detects_awaiting_allow_per_channel(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            state_root = home / "ag-runner-state"
            st0 = user_browser_status(state_root, home=home)
            self.assertEqual(st0["state"], "not-configured")
            self.assertFalse(state_root.exists())

            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(2)
            self.addCleanup(srv.close)
            port = srv.getsockname()[1]

            _, _, beta_cand = _devtools_channel_candidates(home, "chrome_beta")[0]
            beta_cand.parent.mkdir(parents=True, exist_ok=True)
            ws_rel = "/dev" + "tools/browser/beta-uuid-999"
            beta_cand.write_text(f"{port}\n{ws_rel}\n", encoding="utf-8")

            st_auto = user_browser_status(state_root, home=home)
            st_beta = user_browser_status(state_root, home=home, channel="chrome_beta")
            st_chrome = user_browser_status(state_root, home=home, channel="chrome")
            self.assertEqual(st_auto["state"], "awaiting-allow")
            self.assertEqual(st_beta["state"], "awaiting-allow")
            self.assertEqual(st_beta["version"], f":{port}")
            # Daily Chrome is NOT configured even though Beta is awaiting-allow!
            self.assertEqual(st_chrome["state"], "not-configured")
            self.assertFalse(state_root.exists())

    def test_dual_channel_bridges_coexist_and_route_session_events_exclusively(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            state_root = home / "ag-runner-state"
            chrome_port, chrome_state = _start_mock_chrome(self)
            beta_port, beta_state = _start_mock_chrome(self)

            _, _, chrome_cand = _devtools_channel_candidates(home, "chrome")[0]
            chrome_cand.parent.mkdir(parents=True, exist_ok=True)
            chrome_cand.write_text(f"{chrome_port}\n/devtools/browser/chrome-uuid-111\n", encoding="utf-8")

            _, _, beta_cand = _devtools_channel_candidates(home, "chrome_beta")[0]
            beta_cand.parent.mkdir(parents=True, exist_ok=True)
            beta_cand.write_text(f"{beta_port}\n/devtools/browser/beta-uuid-222\n", encoding="utf-8")

            ok_b, msg_b = connect_user_chrome(
                state_root, home=home, channel="chrome_beta", wait_seconds=5.0, activate_browser=False
            )
            self.assertTrue(ok_b, msg_b)
            # Before connecting daily Chrome, channel="chrome" must still report awaiting-allow (not hijacking Beta!)
            self.assertIsNone(bridge_health(state_root, channel="chrome"))
            self.assertEqual(user_browser_status(state_root, home=home, channel="chrome")["state"], "awaiting-allow")

            ok_c, msg_c = connect_user_chrome(
                state_root, home=home, channel="chrome", wait_seconds=5.0, activate_browser=False
            )
            self.assertTrue(ok_c, msg_c)

            live_c = bridge_health(state_root, channel="chrome")
            live_b = bridge_health(state_root, channel="chrome_beta")
            self.assertIsNotNone(live_c)
            self.assertIsNotNone(live_b)
            assert live_c is not None and live_b is not None
            self.addCleanup(lambda: _kill_if_alive(live_c["pid"]))
            self.addCleanup(lambda: _kill_if_alive(live_b["pid"]))
            self.assertNotEqual(live_c["bridge_port"], live_b["bridge_port"])
            self.assertEqual(live_c["upstream_port"], chrome_port)
            self.assertEqual(live_b["upstream_port"], beta_port)

            # Verify sessionId-scoped CDP events only reach the owning client on the Chrome bridge!
            c1 = _connect_upstream_ws(live_c["bridge_port"], "/devtools/browser/pg-bridge", 2.0)
            c2 = _connect_upstream_ws(live_c["bridge_port"], "/devtools/browser/pg-bridge", 2.0)
            self.addCleanup(c1.close)
            self.addCleanup(c2.close)
            l1, l2 = threading.Lock(), threading.Lock()

            # Client 1 attaches to target T1 -> receives attach reply + scoped event sid-T1
            _ws_send_frame(
                c1, l1, 0x1,
                json.dumps({"id": 1, "method": "Target.attachToTarget", "params": {"targetId": "T1"}}).encode("utf-8"),
                masked=True,
            )
            r1 = json.loads(_ws_read_message(c1, on_ping=lambda p: None).decode("utf-8"))
            e1 = json.loads(_ws_read_message(c1, on_ping=lambda p: None).decode("utf-8"))
            self.assertEqual(r1["id"], 1)
            self.assertEqual(r1["result"]["sessionId"], "sid-T1")
            self.assertEqual(e1["sessionId"], "sid-T1")

            # Client 2 sends Browser.getVersion -> its first message MUST be its own id=9 reply (NOT sid-T1's event!)
            _ws_send_frame(
                c2, l2, 0x1,
                json.dumps({"id": 9, "method": "Browser.getVersion"}).encode("utf-8"),
                masked=True,
            )
            r2 = json.loads(_ws_read_message(c2, on_ping=lambda p: None).decode("utf-8"))
            self.assertEqual(r2["id"], 9)
            self.assertEqual(r2["result"]["port"], chrome_port)

            self.assertEqual(chrome_state["ws_accept_count"], 1)
            self.assertEqual(beta_state["ws_accept_count"], 1)

    def test_ws_send_frame_closes_broken_socket_immediately(self):
        a, b = socket.socketpair()
        b.close()
        ok = _ws_send_frame(a, threading.Lock(), 0x1, b"hello", masked=False)
        self.assertFalse(ok)
        self.assertEqual(a.fileno(), -1)

    def test_resume_prompt_orders_recent_slots_and_reports_dual_channels(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            paths = DesktopPaths(home)
            (paths.ws_root / "older-slot/worktree").mkdir(parents=True)
            (paths.ws_root / "newer-slot/worktree").mkdir(parents=True)
            (paths.ws_root / "ops-scripts").mkdir(parents=True)
            old_hf = paths.ws_root / "older-slot/ctl/HANDOFF.md"
            new_hf = paths.ws_root / "newer-slot/ctl/HANDOFF.md"
            old_hf.parent.mkdir(parents=True, exist_ok=True)
            new_hf.parent.mkdir(parents=True, exist_ok=True)
            old_hf.write_text("old", encoding="utf-8")
            new_hf.write_text("new", encoding="utf-8")
            os.utime(old_hf, (1000, 1000))
            os.utime(new_hf, (2000, 2000))

            svc = DesktopService(paths, gemini_app=home / "Gemini.app")
            st = svc.status()
            self.assertIn("user_chrome", st)
            self.assertIn("user_chrome_beta", st)
            reply = svc.dispatch("resume-prompt")
            self.assertTrue(reply["ok"])
            details = reply["details"]
            self.assertLess(details.index("newer-slot"), details.index("older-slot"))
            self.assertIn("ops-scripts", details)
            self.assertIn("Computer Use", details)
            self.assertNotIn(str(paths.state_root), details)


def _kill_if_alive(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


if __name__ == "__main__":
    unittest.main()
