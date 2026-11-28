"""Read-only Gemini Desktop (macOS) iRPC & UI-lag diagnostics, 1-click reconnect, and opt-in auto-heal."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from .git_ops import atomic_write_json, ensure_safe_ctl_path, load_json_dict
from .platform_compat import hidden_subprocess_kwargs, real_user_home

TAIL_BYTES = 96 * 1024
WEDGED_WINDOW_SECONDS = 90
WEDGED_MIN_ERRORS = 6
LAG_WINDOW_SECONDS = 120
LAG_TURN_LATENCY_MS = 2500.0
LAG_HITCH_RATIO_MS = 400.0
AUTO_HEAL_COOLDOWN_SECONDS = 180

_TS_RE = re.compile(r"^(\d{8}-\d{6})\.(\d{3})\b")
_TURN_LATENCY_RE = re.compile(
    r'method=NoPII<String>\(value:\s*"ListConversationTurns"\).*?'
    r'latencyMs=NoPII<String>\(value:\s*"([0-9]+(?:\.[0-9]+)?)"\)'
)
_HITCH_RE = re.compile(r"\[ScrollPerf\]\s+hitchRatio=([0-9]+(?:\.[0-9]+)?)ms/s")


def _config_path(state_root: Path) -> Path:
    return Path(state_root).resolve() / "_desktop" / "gemini_health_config.json"


def _default_log_dir(home: Path | None = None) -> Path:
    base = Path(home).resolve() if home is not None else real_user_home()
    return base / "Library" / "Caches" / "com.google.GeminiMacOS" / "Logs"


def get_auto_heal_config(state_root: Path) -> dict[str, Any]:
    """Read opt-in auto-heal configuration (defaults to disabled)."""
    p = _config_path(state_root)
    raw = load_json_dict(p, {})
    return {
        "enabled": bool(raw.get("enabled", False)),
        "last_restart_ts": float(raw.get("last_restart_ts") or 0.0),
        "restart_count": int(raw.get("restart_count") or 0),
        "last_restart_at": str(raw.get("last_restart_at") or ""),
        "updated_at": str(raw.get("updated_at") or ""),
    }


def set_auto_heal_enabled(state_root: Path, enabled: bool) -> dict[str, Any]:
    """Persist opt-in auto-heal toggle under state_root/_desktop/gemini_health_config.json."""
    cfg = get_auto_heal_config(state_root)
    cfg["enabled"] = bool(enabled)
    cfg["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    p = _config_path(state_root)
    ensure_safe_ctl_path(Path(state_root).resolve(), p.parent)
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(p, cfg)
    return cfg


def _latest_diagnostic_log(log_dir: Path) -> Path | None:
    if not log_dir.is_dir():
        return None
    best: Path | None = None
    best_mtime = -1.0
    try:
        for entry in log_dir.glob("diagnostic*.log"):
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                mt = entry.stat().st_mtime
                if mt > best_mtime:
                    best_mtime = mt
                    best = entry
            except OSError:
                continue
    except OSError:
        return None
    return best


def _read_tail_lines(path: Path, max_bytes: int = TAIL_BYTES) -> list[str]:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            raw = fh.read()
        return raw.decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


def analyze_diagnostic_lines(lines: list[str], now: dt.datetime) -> dict[str, Any]:
    """Analyze bounded diagnostic log lines for wedged iRPC (code=4) or severe old-chat lag."""
    wedged_cutoff = now - dt.timedelta(seconds=WEDGED_WINDOW_SECONDS)
    lag_cutoff = now - dt.timedelta(seconds=LAG_WINDOW_SECONDS)
    future_cap = now + dt.timedelta(seconds=15)

    rpc_code4_count = 0
    last_err_ts: dt.datetime | None = None
    last_ok_ts: dt.datetime | None = None
    max_turn_latency_ms = 0.0
    max_hitch_ratio_ms = 0.0

    for line in lines:
        m = _TS_RE.match(line)
        if not m:
            continue
        try:
            ts = dt.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S")
        except ValueError:
            continue
        if ts > future_cap:
            continue

        if ts >= wedged_cutoff:
            if "com.google.iRPC.Error code=4" in line:
                rpc_code4_count += 1
                last_err_ts = ts
            elif "rpcDidFinish(" in line:
                # Only genuine iRPC completions prove the gRPC/HTTP2 channel recovered.
                # Punctual HttpStatus(200) uses a separate HTTP socket and must NOT reset this.
                last_ok_ts = ts

        if ts >= lag_cutoff:
            m_lat = _TURN_LATENCY_RE.search(line)
            if m_lat:
                try:
                    lat = float(m_lat.group(1))
                    if lat > max_turn_latency_ms:
                        max_turn_latency_ms = lat
                except ValueError:
                    pass
            m_hitch = _HITCH_RE.search(line)
            if m_hitch:
                try:
                    hitch = float(m_hitch.group(1))
                    if hitch > max_hitch_ratio_ms:
                        max_hitch_ratio_ms = hitch
                except ValueError:
                    pass

    wedged = bool(
        rpc_code4_count >= WEDGED_MIN_ERRORS
        and last_err_ts is not None
        and (last_ok_ts is None or last_err_ts > last_ok_ts)
    )
    lagging = bool(
        max_turn_latency_ms >= LAG_TURN_LATENCY_MS or max_hitch_ratio_ms >= LAG_HITCH_RATIO_MS
    )

    if wedged:
        state = "wedged"
        message = (
            f"检测到 Gemini.app 长连接僵死（最近 {WEDGED_WINDOW_SECONDS}s 内 {rpc_code4_count} 次 iRPC code=4 超时），"
            "非 Pure-Gemini 故障；可点「重启 Gemini 修复卡死」。"
        )
    elif lagging:
        state = "lagging"
        parts: list[str] = []
        if max_turn_latency_ms >= LAG_TURN_LATENCY_MS:
            parts.append(f"历史对话拉取 {max_turn_latency_ms / 1000.0:.1f}s")
        if max_hitch_ratio_ms >= LAG_HITCH_RATIO_MS:
            parts.append(f"主线程卡顿 {int(round(max_hitch_ratio_ms))}ms/s")
        message = f"当前 Gemini 老对话较重（{' · '.join(parts)}），建议点「一键无损换窗交接」。"
    else:
        state = "healthy"
        message = "Gemini 客户端连接与响应正常。"

    return {
        "state": state,
        "wedged": wedged,
        "lagging": lagging,
        "rpc_code4_count": rpc_code4_count,
        "last_err_at": last_err_ts.strftime("%H:%M:%S") if last_err_ts else "",
        "last_ok_at": last_ok_ts.strftime("%H:%M:%S") if last_ok_ts else "",
        "max_turn_latency_ms": round(max_turn_latency_ms, 1),
        "max_hitch_ratio_ms": round(max_hitch_ratio_ms, 1),
        "message": message,
    }


def inspect_gemini_health(
    state_root: Path | None = None,
    *,
    home: Path | None = None,
    log_dir: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Read-only inspection of Gemini Desktop diagnostic log health (macOS; graceful no-op elsewhere)."""
    auto_heal = get_auto_heal_config(state_root) if state_root is not None else {"enabled": False, "restart_count": 0}
    if log_dir is None and sys.platform != "darwin":
        return {
            "state": "unsupported",
            "wedged": False,
            "lagging": False,
            "rpc_code4_count": 0,
            "max_turn_latency_ms": 0.0,
            "max_hitch_ratio_ms": 0.0,
            "auto_heal_enabled": bool(auto_heal.get("enabled", False)),
            "auto_heal_restarts": int(auto_heal.get("restart_count", 0)),
            "message": "仅 macOS Gemini Desktop 支持客户端日志健康探测。",
        }

    target_dir = Path(log_dir) if log_dir is not None else _default_log_dir(home)
    latest = _latest_diagnostic_log(target_dir)
    if latest is None:
        return {
            "state": "no_logs",
            "wedged": False,
            "lagging": False,
            "rpc_code4_count": 0,
            "max_turn_latency_ms": 0.0,
            "max_hitch_ratio_ms": 0.0,
            "auto_heal_enabled": bool(auto_heal.get("enabled", False)),
            "auto_heal_restarts": int(auto_heal.get("restart_count", 0)),
            "message": "未发现 Gemini Desktop 诊断日志。",
        }

    report = analyze_diagnostic_lines(_read_tail_lines(latest), now or dt.datetime.now())
    report["log_name"] = latest.name
    report["auto_heal_enabled"] = bool(auto_heal.get("enabled", False))
    report["auto_heal_restarts"] = int(auto_heal.get("restart_count", 0))
    return report


def is_gemini_app_running() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        res = subprocess.run(
            ["/usr/bin/pgrep", "-x", "Gemini"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            **hidden_subprocess_kwargs(),
        )
        return res.returncode == 0
    except Exception:
        return False


def _gemini_is_frontmost() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        out = subprocess.check_output(
            [
                "/usr/bin/osascript",
                "-e",
                'tell application "System Events" to get name of first application process whose frontmost is true',
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
            **hidden_subprocess_kwargs(),
        ).strip()
        return out == "Gemini"
    except Exception:
        return False


def fresh_google_rpc_reachable() -> bool:
    """Verify a fresh HTTPS/HTTP2 connection to Google's Robin RPC host works (respecting macOS system proxy)."""
    proxy_args: list[str] = []
    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["/usr/sbin/scutil", "--proxy"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=3,
                **hidden_subprocess_kwargs(),
            )
            en = re.search(r"HTTPSEnable\s*:\s*1", out)
            host = re.search(r"HTTPSProxy\s*:\s*(\S+)", out)
            port = re.search(r"HTTPSPort\s*:\s*(\d+)", out)
            if en and host and port:
                proxy_args = ["--proxy", f"http://{host.group(1)}:{port.group(1)}"]
            else:
                s_en = re.search(r"SOCKSEnable\s*:\s*1", out)
                s_host = re.search(r"SOCKSProxy\s*:\s*(\S+)", out)
                s_port = re.search(r"SOCKSPort\s*:\s*(\d+)", out)
                if s_en and s_host and s_port:
                    proxy_args = ["--proxy", f"socks5h://{s_host.group(1)}:{s_port.group(1)}"]
        except Exception:
            proxy_args = []

    curl_bin = "/usr/bin/curl" if os.path.isfile("/usr/bin/curl") else "curl"
    cmd = [
        curl_bin,
        "-sS",
        "-o",
        os.devnull,
        "--http2",
        "--max-time",
        "4",
        "-w",
        "%{http_code}",
        *proxy_args,
        "https://robinfrontend-pa.googleapis.com",
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=6, **hidden_subprocess_kwargs())
        code = (res.stdout or "").strip()
        return res.returncode == 0 and code.isdigit() and int(code) >= 200
    except Exception:
        return False


def reconnect_gemini_app(*, gemini_app: Path | None = None, preserve_focus: bool = False, notify: bool = False) -> dict[str, Any]:
    """Cleanly quit and relaunch macOS Gemini.app to rebuild a wedged iRPC/Fake-IP socket."""
    if sys.platform != "darwin":
        return {"ok": False, "message": "一键重启 Gemini 客户端仅支持 macOS。"}
    app_path = Path(gemini_app) if gemini_app is not None else Path("/Applications/Gemini.app")
    if not app_path.exists():
        return {"ok": False, "message": f"未找到 Gemini 客户端：{app_path}"}

    was_front = _gemini_is_frontmost() if preserve_focus else True
    if notify:
        try:
            subprocess.run(
                [
                    "/usr/bin/osascript",
                    "-e",
                    'display notification "检测到 Gemini 长连接僵死（iRPC code=4），正在自动重连恢复…" with title "Pure Gemini"',
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
                **hidden_subprocess_kwargs(),
            )
        except Exception:
            pass

    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e", 'tell application "Gemini" to quit'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=6,
            **hidden_subprocess_kwargs(),
        )
    except Exception:
        pass
    for _ in range(10):
        if not is_gemini_app_running():
            break
        time.sleep(0.5)
    if is_gemini_app_running():
        try:
            subprocess.run(["/usr/bin/pkill", "-TERM", "-x", "Gemini"], check=False, timeout=3, **hidden_subprocess_kwargs())
            time.sleep(0.8)
        except Exception:
            pass

    open_cmd = ["/usr/bin/open", "-a", str(app_path)] if was_front else ["/usr/bin/open", "-g", "-a", str(app_path)]
    try:
        res = subprocess.run(open_cmd, capture_output=True, text=True, timeout=10, **hidden_subprocess_kwargs())
        if res.returncode != 0:
            return {"ok": False, "message": f"重新打开 Gemini 失败：{(res.stderr or '').strip()[:200]}"}
    except Exception as exc:
        return {"ok": False, "message": f"重新打开 Gemini 失败：{exc}"}
    return {"ok": True, "message": "已平滑重启 Gemini 客户端，僵死长连接已重建。"}


def maybe_auto_heal_gemini(
    state_root: Path,
    *,
    home: Path | None = None,
    log_dir: Path | None = None,
    now: dt.datetime | None = None,
    now_ts: float | None = None,
    running_fn: Callable[[], bool] | None = None,
    network_probe: Callable[[], bool] | None = None,
    restart_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run 4-guard opt-in auto-heal check. Safe to call periodically from Supervisor.poll_once()."""
    cfg = get_auto_heal_config(state_root)
    if not cfg["enabled"]:
        return {"triggered": False, "reason": "disabled"}

    is_running = running_fn if running_fn is not None else is_gemini_app_running
    if not is_running():
        return {"triggered": False, "reason": "not_running"}

    health = inspect_gemini_health(state_root, home=home, log_dir=log_dir, now=now)
    if not health.get("wedged"):
        return {"triggered": False, "reason": health.get("state", "healthy"), "health": health}

    cur_ts = time.time() if now_ts is None else float(now_ts)
    if cur_ts - float(cfg.get("last_restart_ts") or 0.0) < AUTO_HEAL_COOLDOWN_SECONDS:
        return {"triggered": False, "reason": "cooldown", "health": health}

    probe = network_probe if network_probe is not None else fresh_google_rpc_reachable
    if not probe():
        return {"triggered": False, "reason": "network_offline", "health": health}

    cfg["last_restart_ts"] = cur_ts
    cfg["restart_count"] = int(cfg.get("restart_count") or 0) + 1
    cfg["last_restart_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    cfg["updated_at"] = cfg["last_restart_at"]
    p = _config_path(state_root)
    ensure_safe_ctl_path(Path(state_root).resolve(), p.parent)
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(p, cfg)

    do_restart = restart_fn if restart_fn is not None else (lambda: reconnect_gemini_app(preserve_focus=True, notify=True))
    res = do_restart()
    return {"triggered": True, "reason": "wedged_healed", "restart": res, "health": health}
