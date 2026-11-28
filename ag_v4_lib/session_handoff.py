"""Session fatigue tracking and Claude-Code-style compact cross-window handoff."""
from __future__ import annotations

import datetime as dt
import os
import pathlib
import time
from typing import Any

from .gemini_health import inspect_gemini_health
from .git_ops import (
    atomic_write_json,
    load_json_dict,
    parse_porcelain_z,
    safe_ctl_write_bytes,
    sh_git,
)

DEFAULT_TURN_THRESHOLD = 20
DEFAULT_BYTES_THRESHOLD = 120 * 1024
REMIND_EVERY_TURNS = 5


def _fatigue_path(state_dir: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(state_dir).resolve() / "session_fatigue.json"


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def read_session_fatigue(
    state_dir: pathlib.Path,
    *,
    turn_threshold: int | None = None,
    bytes_threshold: int | None = None,
) -> dict[str, Any]:
    """Strictly read-only view of a slot/project's current session fatigue metrics."""
    t_lim = turn_threshold if turn_threshold is not None else _env_int("PURE_GEMINI_HANDOFF_TURNS", DEFAULT_TURN_THRESHOLD)
    b_lim = bytes_threshold if bytes_threshold is not None else _env_int("PURE_GEMINI_HANDOFF_BYTES", DEFAULT_BYTES_THRESHOLD)
    raw = load_json_dict(_fatigue_path(state_dir), {})
    turns = int(raw.get("turn_count") or 0)
    total_bytes = int(raw.get("receipt_bytes") or 0)
    lagging = bool(raw.get("gemini_ui_lag", False))
    reasons: list[str] = []
    if turns >= t_lim:
        reasons.append(f"已累计 {turns} 轮工具往返")
    if total_bytes >= b_lim:
        reasons.append(f"累计回执 {total_bytes // 1024} KB")
    if lagging:
        lag_detail = str(raw.get("gemini_lag_detail") or "老对话加载缓慢")
        reasons.append(lag_detail)
    recommended = bool(reasons)
    return {
        "turn_count": turns,
        "receipt_bytes": total_bytes,
        "turn_threshold": t_lim,
        "bytes_threshold": b_lim,
        "gemini_ui_lag": lagging,
        "recommended": recommended,
        "reasons": reasons,
        "label": f"{turns} 轮 · {total_bytes // 1024} KB" + (" · 建议换新窗" if recommended else ""),
        "last_reset_at": str(raw.get("last_reset_at") or ""),
        "updated_at": float(raw.get("updated_at") or 0.0),
    }


def record_session_turn(
    state_dir: pathlib.Path,
    *,
    action: str,
    receipt_bytes: int,
    home: pathlib.Path | None = None,
    log_dir: pathlib.Path | None = None,
    now: dt.datetime | None = None,
    turn_threshold: int | None = None,
    bytes_threshold: int | None = None,
) -> dict[str, Any]:
    """Record one runner execution turn and evaluate whether to emit a throttled `[HANDOFF_RECOMMENDED]` cue."""
    t_lim = turn_threshold if turn_threshold is not None else _env_int("PURE_GEMINI_HANDOFF_TURNS", DEFAULT_TURN_THRESHOLD)
    b_lim = bytes_threshold if bytes_threshold is not None else _env_int("PURE_GEMINI_HANDOFF_BYTES", DEFAULT_BYTES_THRESHOLD)
    fpath = _fatigue_path(state_dir)
    raw = load_json_dict(fpath, {})
    turns = int(raw.get("turn_count") or 0) + 1
    total_bytes = int(raw.get("receipt_bytes") or 0) + max(0, int(receipt_bytes))
    last_reminded = int(raw.get("last_reminded_turn") or 0)

    last_reset_ts = float(raw.get("last_reset_ts") or 0.0)
    lagging = False
    lag_detail = ""
    # Only consider host Gemini.app UI lag after >=3 turns in this session (prevents stale pre-handoff lag logs
    # from immediately nagging turn 1 of a brand-new chat window).
    if turns >= 3 and (time.time() - last_reset_ts) >= 120.0:
        health = inspect_gemini_health(home=home, log_dir=log_dir, now=now)
        lagging = bool(health.get("lagging"))
        if lagging:
            bits: list[str] = []
            lat_ms = float(health.get("max_turn_latency_ms") or 0.0)
            hitch_ms = float(health.get("max_hitch_ratio_ms") or 0.0)
            if lat_ms >= 2500.0:
                bits.append(f"加载 {lat_ms / 1000.0:.1f}s")
            if hitch_ms >= 400.0:
                bits.append(f"卡顿 {int(round(hitch_ms))}ms/s")
            lag_detail = "Gemini " + " / ".join(bits) if bits else "Gemini 老对话卡顿"

    reasons: list[str] = []
    if turns >= t_lim:
        reasons.append(f"已累计 {turns} 轮工具往返（阈值 {t_lim}）")
    if total_bytes >= b_lim:
        reasons.append(f"累计回执 {total_bytes // 1024} KB（阈值 {b_lim // 1024} KB）")
    if lagging:
        reasons.append(lag_detail)

    recommended = bool(reasons)
    should_remind = False
    if recommended:
        if last_reminded <= 0 or (turns - last_reminded) >= REMIND_EVERY_TURNS:
            should_remind = True
            last_reminded = turns

    doc = {
        "turn_count": turns,
        "receipt_bytes": total_bytes,
        "last_action": action,
        "last_reminded_turn": last_reminded,
        "gemini_ui_lag": lagging,
        "gemini_lag_detail": lag_detail,
        "recommended": recommended,
        "last_reset_at": str(raw.get("last_reset_at") or ""),
        "last_reset_ts": last_reset_ts,
        "updated_at": time.time(),
    }
    try:
        fpath.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(fpath, doc)
    except OSError:
        pass

    footer = ""
    if should_remind:
        reason_str = "；".join(reasons)
        footer = (
            f"[HANDOFF_RECOMMENDED] 本会话已进入重上下文区（{reason_str}）。"
            "请在本轮回答末尾用 3 句话总结当前结论、调用 `ledger_update` 落盘进度，"
            "并提醒用户点击 PureGemini 菜单栏「✨ 一键无损换窗交接」在新会话继续。"
        )
    return {
        "turn_count": turns,
        "receipt_bytes": total_bytes,
        "recommended": recommended,
        "should_remind": should_remind,
        "reasons": reasons,
        "footer": footer,
    }


def reset_session_fatigue(state_dir: pathlib.Path, *, reason: str = "compact_handoff") -> dict[str, Any]:
    """Reset fatigue counters when user performs a compact handoff to a fresh chat window."""
    fpath = _fatigue_path(state_dir)
    doc = {
        "turn_count": 0,
        "receipt_bytes": 0,
        "last_action": reason,
        "last_reminded_turn": 0,
        "gemini_ui_lag": False,
        "gemini_lag_detail": "",
        "recommended": False,
        "last_reset_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "last_reset_ts": time.time(),
        "updated_at": time.time(),
    }
    try:
        fpath.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(fpath, doc)
    except OSError:
        pass
    return doc


def prepare_compact_handoff(
    ws_root: pathlib.Path,
    state_root: pathlib.Path,
    project_name: str = "",
    *,
    chrome_ready: bool = False,
    beta_ready: bool = False,
) -> dict[str, Any]:
    """Snapshot state, reset fatigue counter, refresh ledger & NEXT_CHAT_PROMPT.md, and return a compact prompt."""
    from .harness_control import (
        create_turn_snapshot,
        discover_projects,
        get_plan_mode_status,
        render_session_ledger,
        resolve_project,
    )

    ws = ws_root.resolve()
    st = state_root.resolve()
    sup_handoff = ws / "_supervisor" / "ctl" / "HANDOFF.md"
    chrome_note = (
        '日常 Google Chrome 已常驻 -> target="chrome"（配合 session="<项目名>"）'
        if chrome_ready
        else "日常 Google Chrome 未连接"
    )
    beta_note = 'Chrome Beta 已常驻 -> target="chrome_beta"' if beta_ready else "Chrome Beta 未连接"

    if project_name.strip():
        proj = resolve_project(ws, st, project_name.strip())
        if proj is None:
            return {"ok": False, "message": f"未找到项目 `{project_name}`。"}
        snap_id = ""
        try:
            snap = create_turn_snapshot(proj, trigger="compact_handoff")
            snap_id = str(snap.get("snapshot_id") or "")
        except Exception:
            snap_id = str(proj.get("latest_snapshot_id") or "")

        state_dir = pathlib.Path(proj["state_dir"]).resolve()
        prev_fatigue = read_session_fatigue(state_dir)
        reset_session_fatigue(state_dir, reason="compact_handoff")
        ledger_md = render_session_ledger(ws, st)
        proj = resolve_project(ws, st, project_name.strip()) or proj
        led = proj.get("ledger") or {}

        work_dir = pathlib.Path(proj["work_dir"]).resolve()
        git_line = ""
        if proj["kind"] == "git_slot" and work_dir.is_dir():
            rc_b, branch = sh_git(["branch", "--show-current"], cwd=work_dir)
            rc_h, head = sh_git(["rev-parse", "--short=12", "HEAD"], cwd=work_dir)
            dirty = [rel for _, rel, _ in parse_porcelain_z(work_dir, untracked_all=False) if rel]
            dirty_preview = ", ".join(dirty[:10]) + (f" (+{len(dirty) - 10})" if len(dirty) > 10 else "")
            git_line = f"\n- Git 状态：分支 `{branch.strip() if rc_b == 0 else '?'}` @ `{head.strip() if rc_h == 0 else '?'}`"
            git_line += f"；未提交改动（{len(dirty)}）：{dirty_preview}" if dirty else "；工作树干净"

        vs = load_json_dict(state_dir / "verify_state.json", {})
        verify_line = ""
        if vs:
            verify_line = f"\n- 最近验证：`{vs.get('status', 'UNVERIFIED')}`（{vs.get('timestamp', '')}）"

        if proj["plan_locked"]:
            lock_line = "🔒 只读讨论锁（Plan Mode）已开启：严禁修改任何文件或调用浏览器点击/输入，先讨论等解锁。"
        elif proj.get("timed_unlock_remaining_min", 0) > 0:
            lock_line = f"⏳ 限时放行态（剩余约 {proj['timed_unlock_remaining_min']} 分钟后自动复锁）。"
        else:
            lock_line = "🔓 允许执行态（已留存交接快照；遵守 L0/L1/L2 门禁，严禁私自扩大范围）。"

        lines = [
            f"【无损换窗交接 · Compact Handoff】请在新会话接续项目 `{proj['name']}`（{proj['kind']}），彻底丢弃旧窗冗余历史，仅以本地真源为准：",
            f"- Connected Folders 目录：`{ws}`",
            f"- 项目工作目录：`{proj['work_dir']}`" + (f"（快照 `{snap_id}` 已留存）" if snap_id else ""),
            f"- 真源台账：先读 `{ledger_md}` 与 `{sup_handoff}`"
            + (f"，项目地图 `{pathlib.Path(proj['ctl_dir']) / 'CODE_MAP_COMPACT.md'}`" if proj.get("ctl_dir") else ""),
            f"- 权限状态：{lock_line}",
        ]
        if git_line:
            lines.append(git_line.lstrip("\n"))
        if verify_line:
            lines.append(verify_line.lstrip("\n"))
        if led.get("approved_goal") or led.get("goal"):
            lines.append(f"- 当前目标：{led.get('approved_goal') or led.get('goal')}")
        if led.get("current_step"):
            lines.append(f"- 当前进度 / 下一步：{led['current_step']}")
        if led.get("completed"):
            lines.append("- 已完成里程碑：" + "；".join(led["completed"][-5:]))
        if led.get("pending_decisions"):
            lines.append("- 待拍板事项：" + "；".join(led["pending_decisions"]))
        if led.get("pitfalls"):
            lines.append("- 禁止重踩的坑：" + "；".join(led["pitfalls"]))
        sess_name = led.get("browser_session") or proj["name"]
        lines.append(f'- 浏览器通道：{chrome_note}；{beta_note}；本项目请传 session="{sess_name}"。严禁调用 Computer Use / invoke_subagent。')
        lines.append("- 接力要求：先确认本地最新状态，直接从「当前进度 / 下一步」推进；本阶段完成后用 `ledger_update` 写回进度。")
        details = "\n".join(lines)

        if proj.get("ctl_dir"):
            ctl_dir = pathlib.Path(proj["ctl_dir"]).resolve()
            try:
                safe_ctl_write_bytes(ctl_dir, ctl_dir / "NEXT_CHAT_PROMPT.md", details.encode("utf-8"), mode=0o644)
            except OSError:
                pass

        return {
            "ok": True,
            "project": proj["name"],
            "snapshot_id": snap_id,
            "previous_turns": prev_fatigue["turn_count"],
            "message": f"已为 `{proj['name']}` 打包无损交接并重置轮次计数（原 {prev_fatigue['turn_count']} 轮），请在新对话 Cmd+V 粘贴。",
            "details": details,
        }

    # Overview compact handoff across active projects
    ledger_md = render_session_ledger(ws, st)
    projects = [p for p in discover_projects(ws, st, include_dirty=False) if not p["is_archived"]]
    reset_names: list[str] = []
    bullets: list[str] = []
    for p in projects[:8]:
        st_dir = pathlib.Path(p["state_dir"]).resolve()
        fat = read_session_fatigue(st_dir)
        if fat["recommended"] or fat["turn_count"] > 0:
            reset_session_fatigue(st_dir, reason="compact_handoff_overview")
            reset_names.append(p["name"])
        tag = "🔒" if p["plan_locked"] else ("🛡️" if p["daemon_exempt"] else "🔓")
        step = (p.get("ledger") or {}).get("current_step") or "待继续"
        bullets.append(f"  - {tag} `{p['name']}`（{p['work_dir']}）：{step[:80]}")

    plan = get_plan_mode_status(ws, st)
    lock_banner = (
        "🔒 全局只读讨论锁已开启：严禁修改文件或操作浏览器写动作。"
        if plan["global_locked"]
        else "🔓 允许执行态（遵守 L0/L1/L2 门禁）。"
    )
    details = "\n".join(
        [
            "【无损换窗交接 · Compact Handoff】请在新会话接续本地工作区，彻底丢弃旧窗冗余历史：",
            f"- Connected Folders 目录：`{ws}`",
            f"- 真源台账：先读 `{sup_handoff}` 与 `{ledger_md}`",
            f"- 权限状态：{lock_banner}",
            f"- 浏览器通道：{chrome_note}；{beta_note}。严禁调用 Computer Use / invoke_subagent。",
            "- 活跃项目进度：",
            *(bullets or ["  - （当前暂无活跃项目）"]),
        ]
    )
    return {
        "ok": True,
        "project": "",
        "reset_projects": reset_names,
        "message": "已打包全局无损交接并重置会话计数，请在新对话 Cmd+V 粘贴。",
        "details": details,
    }
