"""Persistent single-WebSocket local CDP multiplexer for personal Chrome & Chrome Beta (dual-channel isolated)."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

from .platform_compat import IS_WINDOWS, is_symlink_or_junction, lock_file, real_user_home

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_DEVTOOLS_WS_PATH = re.compile(r"/devtools/browser/[A-Za-z0-9._-]{1,128}")
_MAX_FRAME_BYTES = 32 * 1024 * 1024
_PING_INTERVAL = 25.0
_VALID_CHANNELS = ("auto", "chrome", "chrome_beta")


def _devtools_channel_candidates(home: Path, channel: str = "auto") -> tuple[tuple[str, str, Path], ...]:
    """Return (channel_key, app_name, DevToolsActivePort_path) tuples ordered by preference."""
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
        all_cands = (
            ("chrome", "Google Chrome", base / "Google" / "Chrome" / "DevToolsActivePort"),
            ("chrome", "Chromium", base / "Chromium" / "DevToolsActivePort"),
            ("chrome", "Google Chrome Canary", base / "Google" / "Chrome Canary" / "DevToolsActivePort"),
            ("chrome_beta", "Google Chrome Beta", base / "Google" / "Chrome Beta" / "DevToolsActivePort"),
        )
    elif IS_WINDOWS:
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        all_cands = (
            ("chrome", "Google Chrome", local_app / "Google" / "Chrome" / "User Data" / "DevToolsActivePort"),
            ("chrome", "Chromium", local_app / "Chromium" / "User Data" / "DevToolsActivePort"),
            ("chrome_beta", "Google Chrome Beta", local_app / "Google" / "Chrome Beta" / "User Data" / "DevToolsActivePort"),
        )
    else:
        cfg = home / ".config"
        all_cands = (
            ("chrome", "Google Chrome", cfg / "google-chrome" / "DevToolsActivePort"),
            ("chrome", "Chromium", cfg / "chromium" / "DevToolsActivePort"),
            ("chrome_beta", "Google Chrome Beta", cfg / "google-chrome-beta" / "DevToolsActivePort"),
        )
    if channel == "chrome":
        return tuple(item for item in all_cands if item[0] == "chrome")
    if channel == "chrome_beta":
        return tuple(item for item in all_cands if item[0] == "chrome_beta")
    return all_cands


def _devtools_candidates(home: Path) -> tuple[tuple[str, Path], ...]:
    return tuple((app_name, path) for _, app_name, path in _devtools_channel_candidates(home, "auto"))


def _normalize_channel(channel: str | None, app_name: str = "") -> str:
    if channel in ("chrome", "chrome_beta"):
        return channel
    if "beta" in (app_name or "").lower():
        return "chrome_beta"
    return "chrome"


def tcp_reachable(port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def discover_user_chrome_target(home: Path | None = None, *, channel: str = "auto") -> dict | None:
    if channel not in _VALID_CHANNELS:
        raise ValueError(f"Unsupported user browser channel: {channel}")
    user_home = home if home is not None else real_user_home()
    for chan_key, app_name, candidate in _devtools_channel_candidates(user_home, channel):
        try:
            if is_symlink_or_junction(candidate) or not candidate.is_file() or candidate.stat().st_size > 1024:
                continue
            lines = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
            if len(lines) < 2:
                continue
            port = int(lines[0].strip())
            ws_path = lines[1].strip()
            if 1 <= port <= 65535 and _DEVTOOLS_WS_PATH.fullmatch(ws_path) and tcp_reachable(port):
                return {
                    "channel": chan_key,
                    "app_name": app_name,
                    "port": port,
                    "ws_path": ws_path,
                    "ws_url": f"ws://127.0.0.1:{port}{ws_path}",
                }
        except (OSError, ValueError):
            continue
    return None


def _bridge_meta_path(state_root: Path, channel: str = "chrome") -> Path:
    norm = _normalize_channel(channel)
    return state_root / "_browser" / f"user-bridge-{norm}.json"


def _legacy_bridge_meta_path(state_root: Path) -> Path:
    return state_root / "_browser" / "user-bridge.json"


def _probe_meta_file(meta_path: Path, timeout: float = 0.35) -> dict | None:
    try:
        if is_symlink_or_junction(meta_path) or not meta_path.is_file() or meta_path.stat().st_size > 4096:
            return None
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        port = meta.get("bridge_port")
        if type(port) is not int or not (1 <= port <= 65535):
            return None
        raw = bytearray()
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode("ascii"))
            while len(raw) < 8192:
                try:
                    chunk = sock.recv(2048)
                except socket.timeout:
                    break
                if not chunk:
                    break
                raw.extend(chunk)
        header_end = raw.find(b"\r\n\r\n")
        if header_end < 0 or not raw.startswith(b"HTTP/1.1 200"):
            return None
        body = json.loads(raw[header_end + 4:].decode("utf-8", errors="replace"))
        if isinstance(body, dict) and body.get("ok") is True and body.get("upstream_connected") is True:
            body.setdefault("channel", _normalize_channel(body.get("channel"), str(body.get("app_name", ""))))
            return body
    except (OSError, ValueError, KeyError):
        return None
    return None


def bridge_health(state_root: Path, timeout: float = 0.35, *, channel: str = "auto") -> dict | None:
    if channel not in _VALID_CHANNELS:
        return None
    if channel in ("chrome", "auto"):
        live_c = _probe_meta_file(_bridge_meta_path(state_root, "chrome"), timeout)
        if live_c is not None:
            return live_c
    if channel in ("chrome_beta", "auto"):
        live_b = _probe_meta_file(_bridge_meta_path(state_root, "chrome_beta"), timeout)
        if live_b is not None:
            return live_b
    legacy = _probe_meta_file(_legacy_bridge_meta_path(state_root), timeout)
    if legacy is not None:
        leg_chan = _normalize_channel(legacy.get("channel"), str(legacy.get("app_name", "")))
        if channel == "auto" or channel == leg_chan:
            return legacy
    return None


def user_browser_status(state_root: Path, home: Path | None = None, *, channel: str = "auto") -> dict:
    """Passive, zero-write status check safe to call from Companion status()."""
    label_hint = (
        "Google Chrome" if channel == "chrome"
        else ("Chrome Beta" if channel == "chrome_beta" else "个人浏览器")
    )
    btn_hint = (
        "连接日常 Chrome" if channel == "chrome"
        else ("连接 Chrome Beta" if channel == "chrome_beta" else "连接个人浏览器")
    )
    live = bridge_health(state_root, channel=channel)
    if live is not None:
        app = str(live.get("app_name") or label_hint)[:48]
        uport = live.get("upstream_port")
        return {
            "state": "ready",
            "version": f":{uport}" if isinstance(uport, int) else None,
            "message": f"已连接 {app}（单连接常驻复用，零弹窗）。",
        }
    target = discover_user_chrome_target(home, channel=channel)
    if target is not None:
        app = target["app_name"]
        return {
            "state": "awaiting-allow",
            "version": f":{target['port']}",
            "message": f"检测到 {app}，点「{btn_hint}」并在浏览器点一次 Allow 即可常驻。",
        }
    return {
        "state": "not-configured",
        "version": None,
        "message": f"在 {label_hint} 打开 chrome://inspect/#remote-debugging 勾选后点「{btn_hint}」。",
    }


def _xor_mask(data: bytes, mask: bytes) -> bytes:
    if not data:
        return b""
    n = len(data)
    expanded = (mask * ((n // 4) + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(expanded, "big")).to_bytes(n, "big")


def _recv_exact(sock: socket.socket, count: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < count:
        try:
            chunk = sock.recv(count - len(buf))
        except socket.timeout:
            continue
        except OSError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _read_http_headers(sock: socket.socket, limit: int = 8192) -> bytes | None:
    buf = bytearray()
    while len(buf) < limit:
        try:
            chunk = sock.recv(1)
        except OSError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
        if buf.endswith(b"\r\n\r\n"):
            return bytes(buf)
    return None


def _ws_send_frame(sock: socket.socket, send_lock: threading.Lock, opcode: int, payload: bytes, *, masked: bool) -> bool:
    length = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    mask_bit = 0x80 if masked else 0x00
    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))
    if masked:
        mask = os.urandom(4)
        header.extend(mask)
        body = _xor_mask(payload, mask)
    else:
        body = payload
    frame = bytes(header) + body
    try:
        with send_lock:
            sock.sendall(frame)
        return True
    except OSError:
        # Never leave a half-written WebSocket frame open on TCP stream; close immediately
        # so subsequent frames cannot inject raw 0x81 headers mid-payload.
        try:
            sock.close()
        except OSError:
            pass
        return False


def _ws_read_message(sock: socket.socket, *, on_ping) -> bytes | None:
    fragments = bytearray()
    collecting = False
    while True:
        head = _recv_exact(sock, 2)
        if head is None:
            return None
        fin = bool(head[0] & 0x80)
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        length = head[1] & 0x7F
        if length == 126:
            ext = _recv_exact(sock, 2)
            if ext is None:
                return None
            length = struct.unpack("!H", ext)[0]
        elif length == 127:
            ext = _recv_exact(sock, 8)
            if ext is None:
                return None
            length = struct.unpack("!Q", ext)[0]
        if length > _MAX_FRAME_BYTES:
            return None
        mask = _recv_exact(sock, 4) if masked else b""
        if masked and mask is None:
            return None
        payload = _recv_exact(sock, length) if length > 0 else b""
        if payload is None:
            return None
        if masked and length > 0:
            payload = _xor_mask(payload, mask)

        if opcode == 0x8:
            return None
        if opcode == 0x9:
            on_ping(payload)
            continue
        if opcode == 0xA:
            continue
        if opcode in (0x1, 0x2):
            fragments.clear()
            fragments.extend(payload)
            if fin:
                return bytes(fragments)
            collecting = True
        elif opcode == 0x0 and collecting:
            fragments.extend(payload)
            if len(fragments) > _MAX_FRAME_BYTES:
                return None
            if fin:
                collecting = False
                return bytes(fragments)
        else:
            return None


def _connect_upstream_ws(port: int, ws_path: str, handshake_timeout: float) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", port), timeout=min(5.0, handshake_timeout))
    sock.settimeout(handshake_timeout)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        f"GET {ws_path} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")
    sock.sendall(req)
    headers = _read_http_headers(sock)
    if not headers or not headers.startswith(b"HTTP/1.1 101"):
        sock.close()
        first = headers.splitlines()[0].decode("utf-8", errors="replace") if headers else "timeout"
        raise ConnectionError(f"Upstream Chrome WebSocket rejected handshake: {first}")
    sock.settimeout(30.0)
    return sock


def run_bridge_daemon(
    state_root: Path,
    upstream_port: int,
    ws_path: str,
    app_name: str,
    handshake_timeout: float,
    *,
    channel: str = "auto",
) -> int:
    norm_channel = _normalize_channel(channel, app_name)
    browser_dir = state_root.resolve() / "_browser"
    browser_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = browser_dir / f"user-bridge-{norm_channel}.lock"
    meta_path = _bridge_meta_path(state_root.resolve(), norm_channel)
    legacy_meta_path = _legacy_bridge_meta_path(state_root.resolve())

    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    lock_handle = os.fdopen(fd, "r+b")
    try:
        lock_file(lock_handle)
    except BlockingIOError:
        lock_handle.close()
        return 0

    try:
        upstream = _connect_upstream_ws(upstream_port, ws_path, handshake_timeout)
    except (OSError, ConnectionError):
        lock_handle.close()
        return 2

    upstream_lock = threading.Lock()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    bridge_port = server.getsockname()[1]
    bridge_ws_url = f"ws://127.0.0.1:{bridge_port}/devtools/browser/pg-bridge"

    meta = {
        "ok": True,
        "upstream_connected": True,
        "channel": norm_channel,
        "pid": os.getpid(),
        "bridge_port": bridge_port,
        "bridge_ws_url": bridge_ws_url,
        "upstream_port": upstream_port,
        "app_name": app_name,
        "connected_at": time.time(),
    }
    tmp_meta = browser_dir / f".user-bridge-{norm_channel}-{os.getpid()}.tmp"
    tmp_meta.write_text(json.dumps(meta, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp_meta, 0o600)
    tmp_meta.replace(meta_path)

    wrote_legacy = False
    if _probe_meta_file(legacy_meta_path) is None:
        tmp_leg = browser_dir / f".user-bridge-leg-{os.getpid()}.tmp"
        tmp_leg.write_text(json.dumps(meta, ensure_ascii=False) + "\n", encoding="utf-8")
        os.chmod(tmp_leg, 0o600)
        tmp_leg.replace(legacy_meta_path)
        wrote_legacy = True

    alive = threading.Event()
    alive.set()
    clients_lock = threading.Lock()
    clients: dict[int, tuple[socket.socket, threading.Lock]] = {}
    client_sessions: dict[int, set[str]] = {}
    pending_ids: dict[int, tuple[int, int, str]] = {}
    next_client_id = 0

    def drop_client(cid: int) -> None:
        with clients_lock:
            entry = clients.pop(cid, None)
            client_sessions.pop(cid, None)
            stale = [k for k, v in pending_ids.items() if v[0] == cid]
            for k in stale:
                pending_ids.pop(k, None)
        if entry is not None:
            try:
                entry[0].close()
            except OSError:
                pass

    def shutdown_all() -> None:
        if not alive.is_set():
            return
        alive.clear()
        meta_path.unlink(missing_ok=True)
        if wrote_legacy:
            try:
                cur_leg = json.loads(legacy_meta_path.read_text(encoding="utf-8"))
                if cur_leg.get("pid") == os.getpid():
                    legacy_meta_path.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass
        try:
            server.close()
        except OSError:
            pass
        try:
            upstream.close()
        except OSError:
            pass
        with clients_lock:
            active_clients = list(clients.values())
            clients.clear()
            client_sessions.clear()
        for csock, _ in active_clients:
            try:
                csock.close()
            except OSError:
                pass

    def upstream_reader() -> None:
        try:
            while alive.is_set():
                raw = _ws_read_message(
                    upstream,
                    on_ping=lambda p: _ws_send_frame(upstream, upstream_lock, 0xA, p, masked=True),
                )
                if raw is None:
                    break
                try:
                    msg = json.loads(raw.decode("utf-8"))
                except ValueError:
                    continue
                if isinstance(msg, dict) and type(msg.get("id")) is int:
                    rewritten_id = msg["id"]
                    with clients_lock:
                        route = pending_ids.pop(rewritten_id, None)
                        target_cid = route[0] if route is not None else -1
                        target_entry = clients.get(target_cid) if route is not None else None
                        if route is not None and route[2] == "Target.attachToTarget":
                            res_sid = (msg.get("result") or {}).get("sessionId") if isinstance(msg.get("result"), dict) else None
                            if isinstance(res_sid, str) and res_sid and target_cid in client_sessions:
                                client_sessions[target_cid].add(res_sid)
                    if route is not None and target_entry is not None:
                        msg["id"] = route[1]
                        out_bytes = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                        if not _ws_send_frame(target_entry[0], target_entry[1], 0x1, out_bytes, masked=False):
                            drop_client(target_cid)
                else:
                    ev_sid = msg.get("sessionId") if isinstance(msg, dict) else None
                    with clients_lock:
                        if isinstance(ev_sid, str) and ev_sid:
                            owners = [
                                (cid, entry)
                                for cid, entry in clients.items()
                                if ev_sid in client_sessions.get(cid, set())
                            ]
                            targets_to_send = owners if owners else list(clients.items())
                        else:
                            targets_to_send = list(clients.items())
                    for cid, (csock, clock) in targets_to_send:
                        if not _ws_send_frame(csock, clock, 0x1, raw, masked=False):
                            drop_client(cid)
        finally:
            shutdown_all()

    def ping_loop() -> None:
        while alive.is_set():
            time.sleep(_PING_INTERVAL)
            if not alive.is_set():
                break
            if not _ws_send_frame(upstream, upstream_lock, 0x9, b"pg", masked=True):
                shutdown_all()
                break

    def handle_local_client(conn: socket.socket, cid: int) -> None:
        conn.settimeout(5.0)
        clock = threading.Lock()
        try:
            headers = _read_http_headers(conn)
            if not headers:
                return
            lines = headers.decode("utf-8", errors="replace").splitlines()
            request_line = lines[0] if lines else ""
            parts = request_line.split(" ")
            path = parts[1] if len(parts) >= 2 else "/"

            if path == "/health":
                body = json.dumps({**meta, "upstream_connected": alive.is_set()}).encode("utf-8")
                resp = (
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
                conn.sendall(resp)
                return

            if path.startswith("/json/version"):
                body = json.dumps({
                    "Browser": "Chrome/PureGeminiBridge",
                    "Protocol-Version": "1.3",
                    "webSocketDebuggerUrl": bridge_ws_url,
                }).encode("utf-8")
                resp = (
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
                conn.sendall(resp)
                return

            ws_key = ""
            for ln in lines[1:]:
                if ln.lower().startswith("sec-websocket-key:"):
                    ws_key = ln.split(":", 1)[1].strip()
                    break
            if not ws_key:
                conn.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                return

            accept = base64.b64encode(hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )
            # Use generous 30s socket timeout after WebSocket upgrade so multi-MB screenshot
            # frames never hit a 2s partial sendall timeout while _recv_exact still loops cleanly.
            conn.settimeout(30.0)
            with clients_lock:
                clients[cid] = (conn, clock)
                client_sessions[cid] = set()

            while alive.is_set():
                raw = _ws_read_message(
                    conn,
                    on_ping=lambda p: _ws_send_frame(conn, clock, 0xA, p, masked=False),
                )
                if raw is None:
                    break
                try:
                    msg = json.loads(raw.decode("utf-8"))
                except ValueError:
                    continue
                if isinstance(msg, dict) and type(msg.get("id")) is int:
                    orig_id = msg["id"]
                    method_str = str(msg.get("method") or "")
                    req_sid = msg.get("sessionId")
                    mux_id = (cid << 20) + (orig_id & 0xFFFFF)
                    with clients_lock:
                        if isinstance(req_sid, str) and req_sid and cid in client_sessions:
                            client_sessions[cid].add(req_sid)
                        pending_ids[mux_id] = (cid, orig_id, method_str)
                    msg["id"] = mux_id
                    out_bytes = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    if not _ws_send_frame(upstream, upstream_lock, 0x1, out_bytes, masked=True):
                        shutdown_all()
                        break
                else:
                    if not _ws_send_frame(upstream, upstream_lock, 0x1, raw, masked=True):
                        shutdown_all()
                        break
        finally:
            drop_client(cid)
            try:
                conn.close()
            except OSError:
                pass

    threading.Thread(target=upstream_reader, daemon=True).start()
    threading.Thread(target=ping_loop, daemon=True).start()

    try:
        while alive.is_set():
            try:
                server.settimeout(1.0)
                client_sock, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            next_client_id = (next_client_id % 1024) + 1
            threading.Thread(target=handle_local_client, args=(client_sock, next_client_id), daemon=True).start()
    finally:
        shutdown_all()
        lock_handle.close()
    return 0


def _terminate_stale_unconnected_daemons(port: int) -> None:
    if sys.platform != "darwin":
        return
    try:
        out = subprocess.run(
            ["/usr/sbin/lsof", "-nP", f"-iTCP:{port}"],
            capture_output=True, text=True, timeout=2.0,
        ).stdout
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[0].startswith("agent-bro"):
                pid = int(parts[1])
                try:
                    os.kill(pid, 15)
                except OSError:
                    pass
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


def connect_user_chrome(
    state_root: Path,
    *,
    home: Path | None = None,
    channel: str = "auto",
    wait_seconds: float = 75.0,
    activate_browser: bool = True,
    python_executable: str | None = None,
) -> tuple[bool, str]:
    if channel not in _VALID_CHANNELS:
        return False, f"不支持的浏览器通道：{channel}"

    # When channel="auto", if a preferred target (e.g. daily Chrome) has an open DevTools port
    # that is NOT bridged yet while only Chrome Beta is bridged, connect the newly opened one!
    target = discover_user_chrome_target(home, channel=channel)
    if channel != "auto":
        live = bridge_health(state_root, channel=channel)
        if live is not None:
            return True, f"已连接 {live.get('app_name', '个人浏览器')}（端口 {live.get('upstream_port')}），可直接无弹窗复用。"
    else:
        if target is not None:
            live_target = bridge_health(state_root, channel=target["channel"])
            if live_target is not None:
                return True, f"已连接 {live_target.get('app_name', '个人浏览器')}（端口 {live_target.get('upstream_port')}），可直接无弹窗复用。"
        else:
            live_any = bridge_health(state_root, channel="auto")
            if live_any is not None:
                return True, f"已连接 {live_any.get('app_name', '个人浏览器')}（端口 {live_any.get('upstream_port')}），可直接无弹窗复用。"

    if target is None:
        browser_label = (
            "正式版 Google Chrome" if channel == "chrome"
            else ("Google Chrome Beta" if channel == "chrome_beta" else "Google Chrome 或 Chrome Beta")
        )
        return (
            False,
            f"未检测到开启远程调试的 {browser_label}。请在该浏览器打开 chrome://inspect/#remote-debugging 勾选允许远程调试后再点此按钮。",
        )

    eff_channel = target["channel"]
    _terminate_stale_unconnected_daemons(target["port"])

    if activate_browser and sys.platform == "darwin":
        try:
            subprocess.run(
                ["/usr/bin/open", "-a", target["app_name"]],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=3.0, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    py_bin = python_executable or sys.executable
    pkg_root = str(Path(__file__).resolve().parents[1])
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home or real_user_home()),
        "PYTHONPATH": pkg_root,
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.Popen(
        [
            py_bin, "-B", "-m", "ag_v4_lib.user_chrome_bridge",
            "--state-root", str(state_root.resolve()),
            "--channel", eff_channel,
            "--upstream-port", str(target["port"]),
            "--ws-path", target["ws_path"],
            "--app-name", target["app_name"],
            "--handshake-timeout", str(max(2.0, float(wait_seconds))),
        ],
        cwd=pkg_root,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=not IS_WINDOWS,
    )

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        live = bridge_health(state_root, channel=eff_channel)
        if live is not None:
            proc.returncode = 0
            return True, f"已连接 {target['app_name']}（端口 {target['port']}），常驻桥接已就绪，后续操作全程零弹窗。"
        if proc.poll() is not None:
            break
        time.sleep(0.15)

    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except (OSError, subprocess.SubprocessError):
            pass

    return (
        False,
        f"等待 {target['app_name']} 远程调试放行超时。请在该浏览器弹出的确认框中点击「Allow / 允许」后重试。",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", required=True, type=Path)
    parser.add_argument("--channel", default="auto", choices=_VALID_CHANNELS)
    parser.add_argument("--upstream-port", required=True, type=int)
    parser.add_argument("--ws-path", required=True)
    parser.add_argument("--app-name", default="Google Chrome")
    parser.add_argument("--handshake-timeout", type=float, default=75.0)
    args = parser.parse_args(argv)
    if not (1 <= args.upstream_port <= 65535) or not _DEVTOOLS_WS_PATH.fullmatch(args.ws_path):
        return 2
    return run_bridge_daemon(
        args.state_root,
        args.upstream_port,
        args.ws_path,
        args.app_name[:64],
        max(1.0, min(300.0, args.handshake_timeout)),
        channel=args.channel,
    )


if __name__ == "__main__":
    raise SystemExit(main())
