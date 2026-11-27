"""Typed local browser actions for a dedicated or user-attached agent-browser session."""
from __future__ import annotations

import json
import os
import queue
import re
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from .platform_compat import IS_WINDOWS, is_symlink_or_junction, lock_file, real_user_home
from .user_chrome_bridge import bridge_health

_STEP_LIMIT = 8
_STEP_TIMEOUT = 12.0
_USER_STEP_TIMEOUT = 18.0
_TOTAL_TIMEOUT = 25.0
_USER_TOTAL_TIMEOUT = 30.0
_PROBE_TIMEOUT = 2.0
_CDP_TCP_TIMEOUT = 0.25
_DRIVER_OUTPUT_LIMIT = 64 * 1024
_RESPONSE_LIMIT = 16 * 1024
_SCREENSHOT_LIMIT = 8 * 1024 * 1024
_CONFIG = b"{}\n"
_SESSION = "m"
_USER_SESSION = "u"
_NAMESPACE = "pg"
_USER_TARGETS = {"user_chrome", "chrome", "chrome_beta"}
_TARGETS = {"managed"} | _USER_TARGETS
_VERSION = re.compile(r"agent-browser (\d{1,4})\.(\d{1,4})\.(\d{1,4})")
_REF = re.compile(r"@?e[1-9][0-9]{0,6}")
_TAB_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_SESSION_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,24}")
_DEVTOOLS_WS_PATH = re.compile(r"/devtools/browser/[A-Za-z0-9._-]{1,128}")
_WAIT_SELECTOR = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}|[.#][A-Za-z_][A-Za-z0-9_-]{0,63}")
_KEY = re.compile(
    r"(?:(?:Alt|Control|Meta|Shift)\+){0,4}"
    r"(?:[A-Za-z0-9]|F(?:[1-9]|1[0-2])|Enter|Tab|Escape|Space|Backspace|Delete|"
    r"Insert|Home|End|PageUp|PageDown|ArrowUp|ArrowDown|ArrowLeft|ArrowRight)"
)
_NO_ARGS = {
    "launch", "snapshot", "back", "forward", "reload",
    "title", "url", "screenshot", "close", "tabs",
}
_DIAGNOSTICS = {
    "console": ("messages", "console messages"),
    "errors": ("errors", "page errors"),
    "network": ("requests", "network requests"),
}
_DIAGNOSTIC_ENTRIES = 20
_DIAGNOSTIC_LINE_LIMIT = 768
_DIAGNOSTIC_URL = re.compile(r"""(?i)\b(?:https?|wss?|data|file|blob|chrome):[^\s"'<>]+""")
_DIAGNOSTIC_SENSITIVE = re.compile(
    r"""(?ix)\b(?:authorization|cookie|password|passwd|credentials?|(?:api[-_ ]?)key|"""
    r"""secret|token|(?:request|response)?[-_ ]?(?:headers?|body))["']?\s*[:=]"""
    r"""|\b(?:bearer|basic)\s+\S+"""
)
_CONSOLE_LEVELS = ("debug", "error", "info", "log", "warning", "assert", "trace")
_HTTP_METHODS = ("CONNECT", "DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT", "TRACE")
_RESOURCE_TYPES = (
    "Document", "Stylesheet", "Image", "Media", "Font", "Script", "TextTrack", "XHR", "Fetch",
    "Prefetch", "EventSource", "WebSocket", "Manifest", "SignedExchange", "Ping",
    "CSPViolationReport", "Preflight", "FedCM", "Other",
)


class _BrowserError(Exception):
    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


class _BrowserOutputLimit(_BrowserError):
    pass


def _text(value: object, max_bytes: int) -> bool:
    if not isinstance(value, str) or len(value) > max_bytes or "\0" in value:
        return False
    try:
        return len(value.encode("utf-8")) <= max_bytes
    except UnicodeEncodeError:
        return False


def _valid_url(value: object) -> bool:
    if not _text(value, 2048) or any(c.isspace() or ord(c) < 32 or c in "\\\x7f" for c in value):
        return False
    try:
        parsed = urlsplit(value)
        return (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                and parsed.username is None and (parsed.port or 0) >= 0)
    except ValueError:
        return False


def _step_argv(step: dict, action: str, *, target: str = "managed") -> list[str]:
    if target in _USER_TARGETS:
        if action == "close":
            raise ValueError(f"close is forbidden for {target}; use tab_close instead")
        if action == "launch":
            raise ValueError("launch is only supported for the managed browser")
    fields = set(step) - {"action"}
    if action in _DIAGNOSTICS and not fields:
        return ["network", "requests"] if action == "network" else [action]
    if action in _NO_ARGS and not fields:
        if action == "launch":
            return ["open", "about:blank"]
        if action == "snapshot":
            return ["snapshot", "--interactive"]
        if action in {"title", "url"}:
            return ["get", action]
        if action == "tabs":
            return ["tab", "list"]
        return [action]
    if action == "tab_new":
        if not fields:
            return ["tab", "new"]
        if fields == {"url"} and _valid_url(step["url"]):
            return ["tab", "new", step["url"]]
    if action == "tab_select" and fields == {"tab"}:
        tab = step["tab"]
        if _text(tab, 64) and _TAB_REF.fullmatch(tab):
            return ["tab", tab]
    if action == "tab_close":
        if not fields:
            return ["tab", "close"]
        if fields == {"tab"} and _text(step["tab"], 64) and _TAB_REF.fullmatch(step["tab"]):
            return ["tab", "close", step["tab"]]
    if action == "open" and fields == {"url"} and _valid_url(step["url"]):
        return ["open", step["url"]]
    if action in {"click", "fill"}:
        ref = step.get("ref")
        if _text(ref, 9) and _REF.fullmatch(ref):
            selector = "@" + ref.lstrip("@")
            if action == "click" and fields == {"ref"}:
                return ["click", selector]
            if action == "fill" and fields == {"ref", "text"}:
                text = step["text"]
                # agent-browser parses global options anywhere in argv.
                if _text(text, 4096) and not text.startswith("-"):
                    return ["fill", selector, text]
    if action == "press" and fields == {"key"}:
        key = step["key"]
        if _text(key, 48) and _KEY.fullmatch(key):
            return ["press", key]
    if action == "scroll" and fields in ({"direction"}, {"direction", "pixels"}):
        direction = step["direction"]
        pixels = step.get("pixels", 480)
        if direction in ("up", "down", "left", "right") and type(pixels) is int and 1 <= pixels <= 10000:
            return ["scroll", direction, str(pixels)]
    if action == "wait":
        if fields == {"selector"}:
            selector = step["selector"]
            if _text(selector, 65) and _WAIT_SELECTOR.fullmatch(selector):
                return ["wait", selector]
        if fields == {"text"}:
            text = step["text"]
            if _text(text, 4096):
                stripped = text.lstrip()
                if stripped and not stripped.startswith("-"):
                    return ["wait", "--text", text]
        if fields == {"load"} and step["load"] in ("load", "domcontentloaded", "networkidle"):
            return ["wait", "--load", step["load"]]
    if action == "viewport" and fields == {"width", "height"}:
        width, height = step["width"], step["height"]
        if type(width) is int and type(height) is int and 1 <= width <= 4096 and 1 <= height <= 4096:
            return ["set", "viewport", str(width), str(height)]
    raise ValueError("unsupported action or invalid fields")


def _request(payload: dict) -> tuple[list[tuple[str, list[str]]], bool | None, str, str]:
    if not isinstance(payload, dict) or set(payload) - {"steps", "visible", "target", "session"}:
        raise ValueError("expected only steps and optional visible, target or session")
    target = payload.get("target", "managed")
    if not isinstance(target, str) or target not in _TARGETS:
        raise ValueError("target must be managed, user_chrome, chrome, or chrome_beta")
    if "visible" in payload:
        if target in _USER_TARGETS:
            raise ValueError("visible is only supported for the managed browser")
        if type(payload["visible"]) is not bool:
            raise ValueError("visible must be a boolean")
    raw_session = payload.get("session")
    if raw_session is not None:
        if target not in _USER_TARGETS:
            raise ValueError("session is only supported for personal Chrome targets")
        if not _text(raw_session, 25) or not _SESSION_REF.fullmatch(raw_session):
            raise ValueError("session must be 1-25 alphanumeric, dash or underscore characters")
        user_session = f"u_{raw_session}"
    else:
        user_session = "u" if target == "user_chrome" else ("uc" if target == "chrome" else "ub")
    steps = payload.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= _STEP_LIMIT:
        raise ValueError(f"steps must contain 1–{_STEP_LIMIT} operations")
    commands = []
    for index, step in enumerate(steps, 1):
        if not isinstance(step, dict) or not _text(step.get("action"), 16):
            raise ValueError(f"step {index} must contain a supported action")
        try:
            commands.append((step["action"], _step_argv(step, step["action"], target=target)))
        except ValueError as exc:
            raise ValueError(f"step {index} has an unsupported action or invalid fields ({exc})") from exc
    return commands, payload.get("visible"), target, user_session


def _driver_candidates() -> tuple[Path, ...]:
    resources = Path(__file__).resolve().parent.parent.parent.parent
    filename = "agent-browser.exe" if IS_WINDOWS else "agent-browser"
    bundled = ()
    if resources.name == "Resources" and resources.parent.name == "Contents" and resources.parents[1].suffix == ".app":
        bundled = (resources / "bin" / filename,)
    if IS_WINDOWS:
        return bundled + (Path("C:/Program Files/agent-browser/agent-browser.exe"),)
    return bundled + tuple(Path(directory) / filename for directory in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"))


def _chrome_candidates() -> tuple[Path, ...]:
    if sys.platform == "darwin":
        return (Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path("/Applications/Chromium.app/Contents/MacOS/Chromium"))
    if IS_WINDOWS:
        suffix = "Google/Chrome/Application/chrome.exe"
        return tuple(Path(base) / suffix for base in ("C:/Program Files", "C:/Program Files (x86)"))
    return tuple(Path("/usr/bin") / name for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"))


def _devtools_active_port_candidates(home: Path, target: str = "user_chrome") -> tuple[Path, ...]:
    if sys.platform == "darwin":
        base = home / "Library/Application Support"
        chrome_cands = (
            base / "Google/Chrome/DevToolsActivePort",
            base / "Chromium/DevToolsActivePort",
            base / "Google/Chrome Canary/DevToolsActivePort",
        )
        beta_cands = (base / "Google/Chrome Beta/DevToolsActivePort",)
    elif IS_WINDOWS:
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData/Local")))
        chrome_cands = (
            local_app / "Google/Chrome/User Data/DevToolsActivePort",
            local_app / "Chromium/User Data/DevToolsActivePort",
        )
        beta_cands = (local_app / "Google/Chrome Beta/User Data/DevToolsActivePort",)
    else:
        chrome_cands = (
            home / ".config/google-chrome/DevToolsActivePort",
            home / ".config/chromium/DevToolsActivePort",
        )
        beta_cands = (home / ".config/google-chrome-beta/DevToolsActivePort",)
    if target == "chrome":
        return chrome_cands
    if target == "chrome_beta":
        return beta_cands
    return chrome_cands + beta_cands


def _tcp_reachable(port: int, timeout: float = _CDP_TCP_TIMEOUT) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _target_channel(target: str) -> str:
    if target in ("chrome", "chrome_beta"):
        return target
    return "auto"


def _discover_user_chrome_cdp(state_root: Path | None = None, target: str = "user_chrome") -> str:
    chan = _target_channel(target)
    if state_root is not None:
        live = bridge_health(state_root, channel=chan)
        if live is not None and isinstance(live.get("bridge_ws_url"), str):
            return live["bridge_ws_url"]
    for candidate in _devtools_active_port_candidates(real_user_home(), target):
        try:
            if is_symlink_or_junction(candidate) or not candidate.is_file() or candidate.stat().st_size > 1024:
                continue
            lines = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
            if len(lines) < 2:
                continue
            port = int(lines[0].strip())
            ws_path = lines[1].strip()
            if 1 <= port <= 65535 and _DEVTOOLS_WS_PATH.fullmatch(ws_path) and _tcp_reachable(port):
                return f"ws://127.0.0.1:{port}{ws_path}"
        except (OSError, ValueError):
            continue
    if target == "user_chrome" and _tcp_reachable(9222):
        return "9222"
    label = (
        "Daily Google Chrome" if target == "chrome"
        else ("Google Chrome Beta" if target == "chrome_beta" else "Personal Chrome")
    )
    btn = (
        "连接日常 Chrome" if target == "chrome"
        else ("连接 Chrome Beta" if target == "chrome_beta" else "连接个人浏览器")
    )
    raise _BrowserError(
        f"{label} remote debugging is unavailable. Open chrome://inspect/#remote-debugging in {label}, "
        f"enable remote debugging, and click '{btn}' in the Pure Gemini menu bar. "
        "Do NOT switch to Computer Use or launch a blank replacement browser.",
        69,
    )


def _program(candidates: tuple[Path, ...]) -> Path | None:
    for candidate in candidates:
        try:
            path = candidate.resolve(strict=True)
            info = path.stat()
            if stat.S_ISREG(info.st_mode) and os.access(path, os.X_OK) and (IS_WINDOWS or not (info.st_mode & 0o002)):
                return path
        except (OSError, RuntimeError):
            continue
    return None


def _environment(directory: Path | None = None, *, user_chrome: bool = False) -> dict[str, str]:
    if IS_WINDOWS:
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        home = str(directory / "home") if directory is not None else system_root
        env = {"SystemRoot": system_root, "PATH": str(Path(system_root) / "System32"),
               "USERPROFILE": home, "APPDATA": home, "LOCALAPPDATA": home}
    else:
        env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C.UTF-8",
               "HOME": str(directory / "home") if directory is not None else "/"}
    if directory is not None:
        env.update(
            AGENT_BROWSER_SOCKET_DIR="s",
            AGENT_BROWSER_DEFAULT_TIMEOUT="15000" if user_chrome else "7000",
        )
        if user_chrome:
            env["AGENT_BROWSER_IDLE_TIMEOUT_MS"] = "0"
    return env


def _capture(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> tuple[int, bytes]:
    deadline = time.monotonic() + timeout
    result: queue.Queue = queue.Queue(maxsize=1)
    try:
        with subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0) as process:
            stream = process.stdout
            assert stream is not None

            def collect() -> None:
                data = bytearray()
                try:
                    while len(data) <= _DRIVER_OUTPUT_LIMIT:
                        chunk = stream.read(min(8192, _DRIVER_OUTPUT_LIMIT + 1 - len(data)))
                        if not chunk:
                            break
                        data.extend(chunk)
                except (OSError, ValueError):
                    result.put(None)
                else:
                    result.put(data)

            threading.Thread(target=collect, daemon=True).start()
            try:
                data = result.get(timeout=max(0, deadline - time.monotonic()))
                if data is None:
                    raise _BrowserError("Could not read browser driver output.")
                if len(data) > _DRIVER_OUTPUT_LIMIT:
                    raise _BrowserOutputLimit("Browser driver exceeded the output limit.")
                return process.wait(timeout=max(0, deadline - time.monotonic())), bytes(data)
            except (queue.Empty, subprocess.TimeoutExpired) as exc:
                raise _BrowserError("Browser command timed out.", 124) from exc
            finally:
                if process.poll() is None:
                    process.kill()
    except OSError as exc:
        raise _BrowserError("Could not execute the browser driver.") from exc


def _dependencies() -> tuple[Path | None, Path | None, str | None, str | None]:
    driver = _program(_driver_candidates())
    if driver is None:
        return None, None, None, "The agent-browser dependency is unavailable. Repair the installation or install agent-browser 0.38.1 or later."
    try:
        rc, output = _capture([str(driver), "--version"], driver.parent, _environment(), _PROBE_TIMEOUT)
    except _BrowserError as exc:
        return driver, None, None, str(exc)
    version = _VERSION.fullmatch(output.decode("utf-8", "replace").strip())
    if rc or version is None:
        return driver, None, None, "Could not verify the agent-browser version."
    release = ".".join(version.groups())
    if tuple(map(int, version.groups())) < (0, 38, 1):
        return driver, None, release, "The managed browser requires agent-browser 0.38.1 or later."
    chrome = _program(_chrome_candidates())
    if chrome is None:
        return driver, None, release, "Google Chrome or Chromium is unavailable in a supported system location."
    return driver, chrome, release, None


def _private_path(path: Path, *, directory: bool, optional: bool = False) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return False
        raise
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if is_symlink_or_junction(path) or not expected(info.st_mode):
        raise _BrowserError("Invalid private browser state path.")
    if not IS_WINDOWS and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise _BrowserError("Browser state paths must be private to the current user.")
    return True


def _prepare(directory: Path) -> None:
    for path in (directory, directory / "home", directory / "profile", directory / "artifacts",
                 directory / "downloads", directory / "s", directory / "s/namespaces",
                 directory / "s/namespaces" / _NAMESPACE, directory / "s/namespaces" / _NAMESPACE / "run"):
        path.mkdir(mode=0o700, exist_ok=True)
        _private_path(path, directory=True)


def _base_argv(driver: Path, chrome: Path, directory: Path, visible: bool = False) -> list[str]:
    args = [str(driver), "--config", str(directory / "config.json"), "--namespace", _NAMESPACE, "--session", _SESSION,
            "--engine", "chrome", "--profile", str(directory / "profile"), "--executable-path", str(chrome),
            "--json", "--no-webmcp", "--download-path", str(directory / "downloads"),
            "--content-boundaries", "--max-output", "8000"]
    if visible:
        args.append("--headed")
    return args + ["--idle-timeout", "1h" if visible else "2m"]


def _base_user_argv(driver: Path, directory: Path, cdp_endpoint: str, session_name: str = _USER_SESSION) -> list[str]:
    return [
        str(driver), "--config", str(directory / "config.json"),
        "--namespace", _NAMESPACE, "--session", session_name,
        "--cdp", cdp_endpoint, "--pin-tab",
        "--json", "--no-webmcp", "--download-path", str(directory / "downloads"),
        "--content-boundaries", "--max-output", "8000",
        "--idle-timeout", "24h",
    ]


def _config_ok(directory: Path, *, create: bool = False) -> bool:
    path = directory / "config.json"
    if create and not _private_path(path, directory=False, optional=True):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(_CONFIG)
    if not _private_path(path, directory=False, optional=True):
        return False
    with path.open("rb") as handle:
        if handle.read(len(_CONFIG) + 1) != _CONFIG:
            raise _BrowserError("Invalid private browser state config.")
    return True


def _browser_json(args: list[str], cwd: Path, timeout: float, *, diagnostic: bool = False,
                  user_chrome: bool = False) -> dict:
    try:
        rc, output = _capture(args, cwd, _environment(cwd, user_chrome=user_chrome), timeout)
    except _BrowserOutputLimit as exc:
        if not diagnostic:
            raise
        raise _BrowserError(
            f"Browser diagnostics exceeded the {_DRIVER_OUTPUT_LIMIT // 1024} KiB driver output limit. "
            "Close the managed browser, reopen the page, and read diagnostics sooner after reproducing the issue. "
            "Closing discards buffered diagnostics."
        ) from exc
    try:
        response = json.loads(output)
    except (ValueError, RecursionError) as exc:
        raise _BrowserError("Browser driver returned an unreadable response.", rc if rc > 0 else 1) from exc
    if not isinstance(response, dict) or rc != 0 or response.get("success") is not True:
        error = response.get("error") if not diagnostic and isinstance(response, dict) else None
        raise _BrowserError(_display_text(error).strip()[:500] or "Browser operation failed.", rc if rc > 0 else 1)
    data = response.get("data")
    if not isinstance(data, dict):
        raise _BrowserError("Browser driver returned an unreadable response.")
    return data


def _session_runtime(base: list[str], directory: Path, timeout: float = _PROBE_TIMEOUT) -> dict | None:
    data = _browser_json(base + ["session", "info"], directory, timeout)
    if (data.get("session") != _SESSION or data.get("namespace") != _NAMESPACE
            or type(data.get("active")) is not bool or data.get("runtimeError")):
        raise _BrowserError("Could not verify the managed browser session.")
    if not data["active"]:
        return None
    runtime = data.get("runtime")
    if not isinstance(runtime, dict) or type(runtime.get("browserLaunched")) is not bool:
        raise _BrowserError("Could not verify the managed browser session.")
    return runtime


def _read_mode(directory: Path) -> bool | None:
    path = directory / "mode"
    if not _private_path(path, directory=False, optional=True):
        return None
    with path.open("rb") as handle:
        value = handle.read(10)
    if value not in {b"headless\n", b"visible\n"}:
        raise _BrowserError("Invalid private browser state mode.")
    return value == b"visible\n"


def _write_mode(directory: Path, visible: bool) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".mode-", dir=directory)
    path = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(b"visible\n" if visible else b"headless\n")
        path.replace(directory / "mode")
    finally:
        path.unlink(missing_ok=True)


def _display_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if c in "\n\t" or 32 <= ord(c) <= 126
                   or 160 <= ord(c) < 0xD800 or ord(c) > 0xDFFF)


def _diagnostic_url(value: object) -> str:
    if not _text(value, 2048) or any(c.isspace() or ord(c) < 32 or c in "\\\x7f" for c in value):
        return ""
    try:
        parsed = urlsplit(value)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not host or not re.fullmatch(r"[A-Za-z0-9.:-]+", host):
        return ""
    if ":" in host:
        host = f"[{host}]"
    authority = f"{host}:{port}" if port is not None else host
    path = "/".join(part.split(";", 1)[0] for part in parsed.path.split("/"))
    return f"{parsed.scheme}://{authority}{path}"


def _diagnostic_text(value: object) -> str:
    text = _DIAGNOSTIC_URL.sub(lambda part: _diagnostic_url(part.group()) or "[URL omitted]", _display_text(value))
    if _DIAGNOSTIC_SENSITIVE.search(text):
        return "[Sensitive diagnostic text omitted]"
    return text


def _console_argument(arg: object) -> str:
    if isinstance(arg, dict):
        value = arg.get("value")
        if arg.get("type") == "string":
            return _display_text(value)
        if type(value) in (int, float, bool):
            return str(value)
    return "[Console argument omitted]"


def _console_diagnostic(entry: dict) -> str:
    level = entry.get("type")
    if level not in _CONSOLE_LEVELS:
        level = "log"
    args = entry.get("args")
    if not isinstance(args, list):
        return ""
    return f"[{level}] {_diagnostic_text(' '.join(map(_console_argument, args)))}".rstrip()


def _page_error_diagnostic(entry: dict) -> str:
    message = _diagnostic_text(entry.get("text"))
    source = _diagnostic_url(entry.get("url"))
    line, column = entry.get("line"), entry.get("column")
    if source and all(type(value) is int and 0 <= value <= 10000000 for value in (line, column)):
        source = f"{source}:{line + 1}:{column + 1}"
    return "\n".join(filter(None, (message, source)))


def _network_diagnostic(entry: dict) -> str:
    method = entry.get("method")
    resource = entry.get("resourceType")
    status = entry.get("status")
    return " ".join((
        method if method in _HTTP_METHODS else "-",
        str(status) if type(status) is int and 100 <= status <= 599 else "-",
        resource if resource in _RESOURCE_TYPES else "-",
        _diagnostic_url(entry.get("url")) or "[URL omitted]",
    ))


def _diagnostic_result(action: str, data: dict) -> str:
    key, label = _DIAGNOSTICS[action]
    entries = data.get(key)
    if not isinstance(entries, list):
        raise _BrowserError("Browser driver returned unreadable diagnostics.")
    format_entry = {"console": _console_diagnostic, "errors": _page_error_diagnostic,
                    "network": _network_diagnostic}[action]
    lines = [format_entry(entry) for entry in reversed(entries[-_DIAGNOSTIC_ENTRIES:]) if isinstance(entry, dict)]
    return "\n".join(_bounded_text(line, _DIAGNOSTIC_LINE_LIMIT) for line in lines if line) or f"No {label}."


def _tabs_result(data: dict) -> str:
    tabs = data.get("tabs")
    if not isinstance(tabs, list):
        return _display_text(data.get("output")) or "No open tabs."
    lines = []
    for entry in tabs[:32]:
        if not isinstance(entry, dict):
            continue
        tab_id = _display_text(str(entry.get("tabId") or entry.get("id") or "?"))
        marker = "*" if entry.get("active") else "-"
        title = _display_text(entry.get("title"))[:160]
        url = _diagnostic_url(entry.get("url")) or "[URL omitted]"
        target_id = _display_text(entry.get("targetId"))[:64]
        parts = [f"{tab_id} {marker}", title, url, f"[{target_id}]" if target_id else ""]
        lines.append(" | ".join(part for part in parts if part))
    return "\n".join(lines) or "No open tabs."


def _result_text(action: str, data: dict) -> str:
    if action in _DIAGNOSTICS:
        return _diagnostic_result(action, data)
    if action == "tabs":
        return _tabs_result(data)
    if action in {"tab_new", "tab_select", "tab_close"}:
        return "\n".join(filter(None, (
            _display_text(data.get("tabId")),
            _display_text(data.get("title")),
            _display_text(data.get("url")),
        )))
    if action == "snapshot":
        return _display_text(data.get("snapshot")) or "No interactive elements returned."
    if action in {"title", "url"}:
        return _display_text(data.get(action))
    if action in {"launch", "open", "back", "forward", "reload"}:
        return "\n".join(filter(None, (_display_text(data.get("title")), _display_text(data.get("url")))))
    return ""


def _bounded_text(text: str, limit: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    marker = "\n[Browser output truncated]"
    return data[:limit - len(marker)].decode("utf-8", "ignore") + marker


def _screenshot(base: list[str], directory: Path, timeout: float, *, user_chrome: bool = False) -> Path:
    fd, name = tempfile.mkstemp(prefix="screenshot-", suffix=".png", dir=directory / "artifacts")
    os.close(fd)
    path = Path(name)
    try:
        _browser_json(base + ["screenshot", str(path)], directory, timeout, user_chrome=user_chrome)
        _private_path(path, directory=False)
        with path.open("rb") as handle:
            if path.stat().st_size > _SCREENSHOT_LIMIT or handle.read(8) != b"\x89PNG\r\n\x1a\n":
                raise _BrowserError("Browser driver did not create a supported screenshot.")
    except (OSError, _BrowserError):
        path.unlink(missing_ok=True)
        raise
    return path


def _remaining(deadline: float, per_call: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _BrowserError("Browser request timed out.", 124)
    return min(remaining, per_call)


def _wait_for_close(base: list[str], directory: Path, deadline: float) -> None:
    try:
        while _session_runtime(base, directory, _remaining(deadline, _PROBE_TIMEOUT)) is not None:
            time.sleep(_remaining(deadline, 0.05))
    except _BrowserError as exc:
        raise _BrowserError(
            "The managed browser is still closing or its exit could not be confirmed. "
            "Later steps were not run.", exc.code
        ) from exc


def _select_mode(driver: Path, chrome: Path, directory: Path, recorded: bool | None,
                 requested: bool | None, deadline: float) -> bool:
    desired = bool(recorded) if requested is None else requested
    if recorded is not None and recorded != desired:
        runtime = _session_runtime(_base_argv(driver, chrome, directory, recorded), directory,
                                   _remaining(deadline, _PROBE_TIMEOUT))
        if runtime is not None and runtime["browserLaunched"]:
            raise _BrowserError(
                "The managed browser is already open in another mode. Keep the current session; "
                "close it only if the user explicitly intends to switch modes."
            )
    if recorded != desired:
        _write_mode(directory, desired)
    return desired


def execute_browser(payload: dict, state_root: Path, *, screenshot_names: list[str] | None = None) -> tuple[int, str]:
    """Validate the complete request, then execute its typed operations in order."""
    try:
        commands, requested_mode, target, user_session = _request(payload)
    except ValueError as exc:
        return 2, f"Invalid browser request. {exc}."

    is_user_chrome = target in _USER_TARGETS
    deadline = time.monotonic() + (_USER_TOTAL_TIMEOUT if is_user_chrome else _TOTAL_TIMEOUT)
    step_budget = _USER_STEP_TIMEOUT if is_user_chrome else _STEP_TIMEOUT
    driver, chrome, _, problem = _dependencies()
    if problem is not None or driver is None or chrome is None:
        return 69, problem or "Browser dependency unavailable."

    results = []
    budget = (_RESPONSE_LIMIT - 512) // len(commands)
    try:
        cdp_endpoint = _discover_user_chrome_cdp(state_root, target) if is_user_chrome else ""
        directory = state_root.resolve() / "_browser"
        directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _prepare(directory)
        lock_name = f"lock-{target}-{user_session}" if is_user_chrome else "lock"
        lock_path = directory / lock_name
        _private_path(lock_path, directory=False, optional=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+b") as handle:
            try:
                lock_file(handle)
            except BlockingIOError:
                label = f"{target} session ({user_session})" if is_user_chrome else "managed browser"
                return 75, f"The {label} is busy. Retry after its current request finishes."
            _config_ok(directory, create=True)
            if is_user_chrome:
                base = _base_user_argv(driver, directory, cdp_endpoint, user_session)
                for index, (action, args) in enumerate(commands, 1):
                    timeout = _remaining(deadline, step_budget)
                    if action == "screenshot":
                        artifact = _screenshot(base, directory, timeout, user_chrome=True)
                        if screenshot_names is not None:
                            screenshot_names.append(artifact.name)
                        message = f"Screenshot: {artifact}"
                    else:
                        response = _browser_json(
                            base + args, directory, timeout,
                            diagnostic=action in _DIAGNOSTICS, user_chrome=True,
                        )
                        message = _result_text(action, response)
                    label = f"{index}. {action}"
                    results.append(label + ("\n" + _bounded_text(message, budget) if message else " OK"))
            else:
                visible = _read_mode(directory)
                mode_selected = False
                for index, (action, args) in enumerate(commands, 1):
                    if action != "close" and not mode_selected:
                        visible = _select_mode(driver, chrome, directory, visible, requested_mode, deadline)
                        mode_selected = True
                    base = _base_argv(driver, chrome, directory, bool(visible))
                    has_page = False
                    if action != "close":
                        runtime = _session_runtime(base, directory, _remaining(deadline, _PROBE_TIMEOUT))
                        if runtime is not None and runtime["browserLaunched"]:
                            count = runtime.get("pageCount")
                            if runtime.get("engine") != "chrome" or type(count) is not int or count < 0:
                                raise _BrowserError("Could not verify the managed browser page.")
                            has_page = count > 0
                        if not has_page and action not in {"launch", "open", "tab_new"}:
                            raise _BrowserError(
                                "The managed browser is closed or has no page. "
                                "Use an explicit launch or open request to resume the same persistent profile; "
                                "no replacement browser was started."
                            )
                    timeout = _remaining(deadline, step_budget)
                    if action == "launch" and has_page:
                        message = "Reused the managed browser; its current page is unchanged."
                    elif action == "screenshot":
                        artifact = _screenshot(base, directory, timeout)
                        if screenshot_names is not None:
                            screenshot_names.append(artifact.name)
                        message = f"Screenshot: {artifact}"
                    else:
                        response = _browser_json(base + args, directory, timeout, diagnostic=action in _DIAGNOSTICS)
                        message = _result_text(action, response)
                    if action == "close":
                        _wait_for_close(base, directory, deadline)
                        mode_selected = False
                    label = f"{index}. {action}"
                    results.append(label + ("\n" + _bounded_text(message, budget) if message else " OK"))
    except _BrowserError as exc:
        hint = ""
        if is_user_chrome and exc.code == 124 and bridge_health(state_root, channel=_target_channel(target)) is None:
            btn = "连接日常 Chrome" if target == "chrome" else ("连接 Chrome Beta" if target == "chrome_beta" else "连接个人浏览器")
            hint = f" Click '{btn}' in the Pure Gemini menu-bar helper and click Allow in that browser once. Do NOT fall back to Computer Use."
        results.append(f"Browser request stopped. {exc}{hint}")
        return exc.code, _bounded_text("\n".join(results), _RESPONSE_LIMIT)
    except (OSError, RuntimeError):
        results.append("Could not access private browser state.")
        return 1, _bounded_text("\n".join(results), _RESPONSE_LIMIT)
    return 0, _bounded_text("\n".join(results), _RESPONSE_LIMIT)


def browser_status(state_root: Path) -> dict:
    """Report the dependency and managed runtime without starting a browser."""
    driver, chrome, version, problem = _dependencies()
    if problem is not None or driver is None or chrome is None:
        return {"state": "unavailable", "version": version, "message": problem or "Browser dependency unavailable."}

    try:
        directory = state_root.resolve() / "_browser"
        if _private_path(directory, directory=True, optional=True) and _config_ok(directory):
            for name in ("home", "profile", "s", "s/namespaces", f"s/namespaces/{_NAMESPACE}",
                         f"s/namespaces/{_NAMESPACE}/run"):
                _private_path(directory / name, directory=True)
            base = _base_argv(driver, chrome, directory, bool(_read_mode(directory)))
            runtime = _session_runtime(base, directory)
            if runtime is not None and runtime["browserLaunched"]:
                count = runtime.get("pageCount")
                if runtime.get("engine") == "chrome" and type(count) is int and count > 0:
                    return {"state": "ready", "version": version, "message": "Managed browser is running."}
                raise _BrowserError("The managed browser is running but its page could not be verified.")
    except (OSError, RuntimeError, _BrowserError):
        return {"state": "unavailable", "version": version, "message": "Could not verify private browser state."}
    return {"state": "not-started", "version": version, "message": "Managed browser is available and has not started."}
