"""
Pure-Gemini V4.7 Harness Control Plane (`ag_v4_lib/harness_control.py`):
1. P0 Kernel-Level Read-Only Discussion Lock (`Plan Mode`: macOS `chflags uchg` / POSIX fallback + supervisor/runner/browser gate).
2. P0 Daemon / Background-Writer Exemption (protects live daemon directories marked with `.pure-gemini-daemon` / `*.pid` from accidental global lock) + `.pure-gemini-lockignore`.
3. P0 Timed Unlock (`ttl_minutes`) & Idle Auto-Relock (`enforce_expired_timed_unlocks`) + Pre-Unlock / Baseline Automatic Snapshots & One-Click Undo.
4. P1 Non-Git Folder Adoption & External Clone Import + Sync-Back (zero symlinks escaping `~/ag-workspaces`).
5. P1 Real-Time Per-Project Task Blackboard (`SESSION_LEDGER.md`), Active/Archive Folding, Grill-Me Execution Contract & Scope-Drift Detection.
"""
from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import os
import pathlib
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import uuid

from .git_ops import (
    assert_dirs_disjoint,
    atomic_write_json,
    is_ignored_ephemeral_path,
    list_tracked_files_z,
    list_untracked_files_z,
    load_json_dict,
    parse_porcelain_z,
    safe_ctl_write_bytes,
    sh_git,
)
from .platform_compat import (
    IS_WINDOWS,
    hidden_subprocess_kwargs,
    is_symlink_or_junction,
    real_user_home,
    rmtree_robust,
)

LOCK_SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "target", "dist", "build", ".next", ".turbo",
    ".cache", "_archive",
}
PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MAX_SNAPSHOTS_PER_PROJECT = 10

# Legacy / smoke-test slot prefixes that fold into Archived when idle > 24h
LEGACY_ARCHIVE_PREFIXES = (
    "accept-444-",
    "acceptance-",
    "v3-",
    "v4-fullstack-demo",
    "project-logic-",
)
DAEMON_MARKER_FILES = (
    ".pure-gemini-daemon",
    ".daemon-running",
    "launchd_stdout.log",
)

# Actions permitted even while Plan Mode (Read-Only Discussion Lock) is enabled
PLAN_MODE_READONLY_SUPERVISOR_ACTIONS = {
    "ping", "desktop_health", "gh_status", "slot_list", "reload",
    "plan_status", "plan_lock", "plan_unlock", "ledger_read", "ledger_update",
    "secret_list", "project_list", "detect_recipes", "compact_handoff", "snapshot_create",
    "read_relay",
}
PLAN_MODE_READONLY_SLOT_ACTIONS = {
    "ping", "pong", "status", "handoff", "graph", "refresh_map",
    "search_code", "recall", "render_review", "export_review_bundle",
    "diagnose", "task_status", "project_task_status", "ledger_read", "ledger_update",
    "blind_review",
}
# Browser actions permitted while Plan Mode is active (strictly read-only inspection!)
PLAN_MODE_READONLY_BROWSER_STEPS = {
    "tabs", "url", "title", "snapshot", "screenshot",
    "console", "errors", "network", "wait",
}


def _supports_chflags() -> bool:
    return sys.platform == "darwin" and hasattr(os, "chflags") and hasattr(stat, "UF_IMMUTABLE")


def _managed_state_dir(state_root: pathlib.Path, name: str) -> pathlib.Path:
    return state_root.resolve() / "_managed" / name


def _plan_mode_path(state_root: pathlib.Path) -> pathlib.Path:
    return state_root.resolve() / "_supervisor" / "plan_mode.json"


def _ledger_json_path(state_root: pathlib.Path) -> pathlib.Path:
    return state_root.resolve() / "_supervisor" / "session_ledger.json"


def _ledger_md_path(ws_root: pathlib.Path) -> pathlib.Path:
    return ws_root.resolve() / "_supervisor" / "ctl" / "SESSION_LEDGER.md"


def _read_plan_state(state_root: pathlib.Path) -> dict:
    data = load_json_dict(_plan_mode_path(state_root), {})
    if not isinstance(data, dict):
        data = {}
    return {
        "global_locked": bool(data.get("global_locked", False)),
        "locked_projects": dict(data.get("locked_projects") or {}),
        "timed_unlocks": dict(data.get("timed_unlocks") or {}),
        "auto_relock_projects": dict(data.get("auto_relock_projects") or {}),
        "updated_at": str(data.get("updated_at") or ""),
        "reason": str(data.get("reason") or ""),
    }


def _save_plan_state(state_root: pathlib.Path, data: dict) -> None:
    p = _plan_mode_path(state_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = dict(data)
    data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    atomic_write_json(p, data)


def _is_daemon_exempt_dir(work_dir: pathlib.Path, state_dir: pathlib.Path, binding: dict | None = None) -> tuple[bool, str]:
    """
    Detect directories hosting live background daemons (marked via `.pure-gemini-daemon`, `*.pid`,
    or `binding.json["daemon_exempt"] = true`) so global Plan Mode lock skips them instead of breaking
    active background state writes.
    """
    b = binding if isinstance(binding, dict) else load_json_dict(state_dir / "binding.json", {})
    if b.get("daemon_exempt") is True:
        return True, str(b.get("daemon_reason") or "configured daemon_exempt")
    if b.get("daemon_exempt") is False:
        return False, ""
    if not work_dir.is_dir():
        return False, ""
    for marker in DAEMON_MARKER_FILES:
        mp = work_dir / marker
        if mp.exists() and not is_symlink_or_junction(mp):
            return True, f"detected daemon marker `{marker}`"
    try:
        for child in work_dir.iterdir():
            if child.name.endswith(".pid") and child.is_file() and not is_symlink_or_junction(child):
                return True, f"detected pid file `{child.name}`"
    except OSError:
        pass
    return False, ""


def _load_lockignore_patterns(work_dir: pathlib.Path) -> list[str]:
    ig_path = work_dir / ".pure-gemini-lockignore"
    if not ig_path.is_file() or is_symlink_or_junction(ig_path):
        return []
    try:
        raw = ig_path.read_text(encoding="utf-8", errors="ignore")[:8192]
    except OSError:
        return []
    pats: list[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            pats.append(s)
    return pats


def _matches_lockignore(rel_posix: str, name: str, patterns: list[str]) -> bool:
    for pat in patterns:
        clean = pat.rstrip("/")
        if fnmatch.fnmatch(name, clean) or fnmatch.fnmatch(rel_posix, clean) or rel_posix.startswith(clean + "/"):
            return True
    return False


def _quick_git_dirty_files(work_dir: pathlib.Path) -> list[str]:
    if not (work_dir / ".git").exists():
        return []
    try:
        tracked = list_tracked_files_z(work_dir)
        return sorted(
            set(
                rel.rstrip("/")
                for xy, rel, _ in parse_porcelain_z(work_dir, untracked_all=True)
                if rel and rel.rstrip("/") and (xy != "??" or not is_ignored_ephemeral_path(rel.rstrip("/"), tracked))
            )
        )
    except Exception:
        return []


def _latest_dir_mtime(root: pathlib.Path) -> float:
    try:
        best = root.stat().st_mtime
    except OSError:
        return 0.0
    try:
        for entry in root.iterdir():
            if entry.name.startswith(".") or entry.name in LOCK_SKIP_DIRS or is_symlink_or_junction(entry):
                continue
            try:
                mt = entry.stat().st_mtime
                if mt > best:
                    best = mt
            except OSError:
                continue
    except OSError:
        pass
    return best


def _is_archived_project(
    name: str,
    last_active_ts: float,
    *,
    plan_locked: bool,
    daemon_exempt: bool,
    dirty_count: int,
    has_ledger_progress: bool,
    now_ts: float,
) -> bool:
    if plan_locked or daemon_exempt:
        return False
    age_s = max(0.0, now_ts - last_active_ts)
    if any(name.startswith(pfx) for pfx in LEGACY_ARCHIVE_PREFIXES):
        return age_s >= 24 * 3600 or (not has_ledger_progress and age_s >= 3600)
    if dirty_count == 0 and not has_ledger_progress and age_s >= 72 * 3600:
        return True
    return False


def check_scope_drift(proj: dict) -> dict:
    """
    Compare a project's current dirty files against its Grill-Me `approved_files` contract
    stored in `SESSION_LEDGER`. Returns `{has_contract, in_scope, out_of_scope}`.
    """
    led = proj.get("ledger") if isinstance(proj.get("ledger"), dict) else {}
    approved = led.get("approved_files")
    if not isinstance(approved, list) or not approved:
        return {"has_contract": False, "in_scope": [], "out_of_scope": []}
    dirty = proj.get("dirty_files") if isinstance(proj.get("dirty_files"), list) else []
    in_scope: list[str] = []
    out_of_scope: list[str] = []
    clean_pats = [str(p).strip().replace("\\", "/").lstrip("./") for p in approved if str(p).strip()]
    for rel in dirty:
        norm = str(rel).replace("\\", "/").lstrip("./")
        matched = any(
            norm == pat or norm.startswith(pat.rstrip("/") + "/") or fnmatch.fnmatch(norm, pat)
            for pat in clean_pats
        )
        if matched:
            in_scope.append(norm)
        else:
            out_of_scope.append(norm)
    return {"has_contract": True, "in_scope": in_scope, "out_of_scope": out_of_scope}


def discover_projects(ws_root: pathlib.Path, state_root: pathlib.Path, *, include_dirty: bool = True) -> list[dict]:
    """
    Discover all managed workspaces under `ws_root`:
    - `git_slot`: `<ws_root>/<name>/worktree` (standard isolated Git worktree slot)
    - `managed_dir`: non-Git folders inside `<ws_root>` (either in-place or imported clone `<name>/workspace`)
    Sorted with active projects first (most recently active descending), archived legacy slots last.
    """
    ws = ws_root.resolve()
    st = state_root.resolve()
    plan = _read_plan_state(st)
    ledger = _read_ledger_data(st).get("projects") or {}
    now_ts = time.time()
    found: list[dict] = []
    if not ws.is_dir():
        return found

    for child in ws.iterdir():
        name = child.name
        try:
            if name == "_supervisor" or name.startswith(".") or is_symlink_or_junction(child) or not child.is_dir():
                continue
            is_git_slot = (child / "worktree").is_dir() and not is_symlink_or_junction(child / "worktree")
        except OSError:
            continue
        if is_git_slot:
            kind = "git_slot"
            work_dir = (child / "worktree").resolve()
            ctl_dir = (child / "ctl").resolve()
            p_state = (st / name).resolve()
            scfg = load_json_dict(p_state / "slot_config.json", {})
            binding = load_json_dict(p_state / "binding.json", {})
            origin_dir = str(scfg.get("main_repo") or binding.get("main_repo") or "")
            hf = ctl_dir / "HANDOFF.md"
            mtime = max(
                hf.stat().st_mtime if hf.is_file() else 0.0,
                _latest_dir_mtime(work_dir),
            )
            dirty_files = _quick_git_dirty_files(work_dir) if include_dirty else []
        else:
            kind = "managed_dir"
            p_state = _managed_state_dir(st, name)
            binding = load_json_dict(p_state / "binding.json", {})
            if (child / "workspace").is_dir() and binding.get("mode") == "imported_clone":
                work_dir = (child / "workspace").resolve()
            else:
                work_dir = child.resolve()
            ctl_dir = None
            origin_dir = str(binding.get("origin_dir") or "")
            mtime = _latest_dir_mtime(work_dir)
            dirty_files = []

        daemon_exempt, daemon_reason = _is_daemon_exempt_dir(work_dir, p_state, binding=binding)
        snap_meta = load_json_dict(p_state / "snapshots" / "latest.json", {})
        # Global lock skips daemon-exempt dirs unless explicitly locked per-project
        is_locked = bool(
            plan["locked_projects"].get(name)
            or (plan["global_locked"] and not daemon_exempt)
        )
        timed_info = plan["timed_unlocks"].get(name) if isinstance(plan["timed_unlocks"].get(name), dict) else None
        rem_min = 0
        if timed_info and not is_locked:
            rem_s = float(timed_info.get("expires_at") or 0.0) - now_ts
            if rem_s > 0:
                rem_min = max(1, int((rem_s + 59) // 60))

        l_entry = ledger.get(name) if isinstance(ledger.get(name), dict) else {}
        has_ledger_progress = bool(
            l_entry.get("goal") or l_entry.get("current_step") or l_entry.get("approved_goal") or l_entry.get("last_action")
        )
        is_archived = _is_archived_project(
            name,
            mtime,
            plan_locked=is_locked,
            daemon_exempt=daemon_exempt,
            dirty_count=len(dirty_files),
            has_ledger_progress=has_ledger_progress,
            now_ts=now_ts,
        )

        item = {
            "name": name,
            "kind": kind,
            "work_dir": str(work_dir),
            "ctl_dir": str(ctl_dir) if ctl_dir else "",
            "state_dir": str(p_state),
            "origin_dir": origin_dir,
            "plan_locked": is_locked,
            "daemon_exempt": daemon_exempt,
            "daemon_reason": daemon_reason,
            "auto_relock": bool(plan["auto_relock_projects"].get(name)),
            "timed_unlock_remaining_min": rem_min,
            "has_snapshot": bool(snap_meta.get("snapshot_id")),
            "latest_snapshot_id": str(snap_meta.get("snapshot_id") or ""),
            "latest_snapshot_at": str(snap_meta.get("created_at") or ""),
            "dirty_count": len(dirty_files),
            "dirty_files": dirty_files[:50],
            "last_active_ts": mtime,
            "last_active_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)) if mtime > 0 else "",
            "is_archived": is_archived,
            "ledger": l_entry,
        }
        item["scope_drift"] = check_scope_drift(item)
        found.append(item)

    found.sort(key=lambda it: (1 if it["is_archived"] else 0, -float(it["last_active_ts"]), it["name"]))
    return found


def resolve_project(ws_root: pathlib.Path, state_root: pathlib.Path, name: str) -> dict | None:
    target = name.strip()
    if not target:
        return None
    for proj in discover_projects(ws_root, state_root):
        if proj["name"] == target:
            return proj
    return None


def _collect_lockable_paths(work_dir: pathlib.Path) -> tuple[list[pathlib.Path], list[pathlib.Path]]:
    """
    Collect regular files and directories inside `work_dir` to lock, strictly skipping
    `.git`, build/dependency caches, symlinks, and `.pure-gemini-lockignore` entries.
    Returns `(files, dirs_bottom_up)`.
    """
    root = work_dir.resolve()
    ignore_pats = _load_lockignore_patterns(root)
    files: list[pathlib.Path] = []
    dirs: list[pathlib.Path] = []
    dirs_with_ignored: set[pathlib.Path] = set()

    for cur_root, subdirs, fnames in os.walk(str(root), topdown=True, followlinks=False):
        cur_p = pathlib.Path(cur_root)
        kept_subs: list[str] = []
        for d in subdirs:
            if d in LOCK_SKIP_DIRS:
                continue
            dp = cur_p / d
            if is_symlink_or_junction(dp):
                continue
            rel_d = dp.relative_to(root).as_posix()
            if ignore_pats and _matches_lockignore(rel_d, d, ignore_pats):
                dirs_with_ignored.add(cur_p)
                continue
            kept_subs.append(d)
        subdirs[:] = kept_subs

        for fn in fnames:
            fp = cur_p / fn
            if is_symlink_or_junction(fp):
                continue
            rel_f = fp.relative_to(root).as_posix()
            if ignore_pats and _matches_lockignore(rel_f, fn, ignore_pats):
                dirs_with_ignored.add(cur_p)
                continue
            files.append(fp)

        if cur_p not in dirs_with_ignored:
            dirs.append(cur_p)

    # Bottom-up directory order (deepest first, `work_dir` root last)
    dirs.sort(key=lambda p: len(p.parts), reverse=True)
    return files, dirs


def lock_workspace_readonly(work_dir: pathlib.Path, state_dir: pathlib.Path) -> dict:
    """
    Apply kernel-level read-only protection to `work_dir` without touching `.git` or `ctl/`:
    - macOS: `os.chflags(..., UF_IMMUTABLE)` (zero POSIX rwx bit mutation, blocks writes + atomic rename + unlink + new file creation).
    - Linux/other POSIX: saves original modes and clears write bits (`& ~0o222`).
    - Windows: marks files read-only (`stat.S_IREAD`).
    """
    root = work_dir.resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    manifest_p = state_dir / "plan_lock_manifest.json"
    existing_manifest = load_json_dict(manifest_p, {})
    if existing_manifest.get("locked") and existing_manifest.get("work_dir") == str(root):
        return {"locked": True, "mechanism": existing_manifest.get("mechanism", "unknown"), "count": int(existing_manifest.get("count", 0))}

    files, dirs_bottom_up = _collect_lockable_paths(root)
    use_chflags = _supports_chflags()
    locked_entries: list[dict] = []

    if use_chflags:
        mech = "macos_uchg"
        uf_imm = stat.UF_IMMUTABLE
        for p in files + dirs_bottom_up:
            try:
                st = os.lstat(p)
                if st.st_flags & uf_imm:
                    continue  # Already user-immutable before our lock; don't unlock it later!
                os.chflags(p, st.st_flags | uf_imm)
                locked_entries.append({"path": str(p), "is_dir": stat.S_ISDIR(st.st_mode)})
            except OSError:
                continue
    elif not IS_WINDOWS:
        mech = "posix_chmod"
        for p in files + dirs_bottom_up:
            try:
                st = os.lstat(p)
                orig_mode = stat.S_IMODE(st.st_mode)
                if orig_mode & 0o222:
                    os.chmod(p, orig_mode & ~0o222)
                    locked_entries.append({"path": str(p), "mode": orig_mode, "is_dir": stat.S_ISDIR(st.st_mode)})
            except OSError:
                continue
    else:
        mech = "windows_readonly"
        for p in files:
            try:
                st = os.lstat(p)
                orig_mode = stat.S_IMODE(st.st_mode)
                os.chmod(p, stat.S_IREAD)
                locked_entries.append({"path": str(p), "mode": orig_mode, "is_dir": False})
            except OSError:
                continue

    atomic_write_json(
        manifest_p,
        {
            "locked": True,
            "mechanism": mech,
            "work_dir": str(root),
            "count": len(locked_entries),
            "entries": locked_entries,
            "locked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
    )
    return {"locked": True, "mechanism": mech, "count": len(locked_entries)}


def unlock_workspace_writable(work_dir: pathlib.Path, state_dir: pathlib.Path) -> dict:
    """Restore writeability strictly on paths locked by `lock_workspace_readonly` (top-down for directories)."""
    root = work_dir.resolve()
    manifest_p = state_dir / "plan_lock_manifest.json"
    manifest = load_json_dict(manifest_p, {})
    entries = manifest.get("entries") if isinstance(manifest.get("entries"), list) else []
    mech = str(manifest.get("mechanism") or ("macos_uchg" if _supports_chflags() else ("windows_readonly" if IS_WINDOWS else "posix_chmod")))

    # Top-down: unlock shallowest directories first so child paths are mutable!
    dirs_ent = [e for e in entries if e.get("is_dir")]
    files_ent = [e for e in entries if not e.get("is_dir")]
    dirs_ent.sort(key=lambda e: len(pathlib.Path(str(e.get("path", ""))).parts))
    ordered = dirs_ent + files_ent

    unlocked = 0
    if mech == "macos_uchg" and _supports_chflags():
        uf_imm = stat.UF_IMMUTABLE
        try:
            st0 = os.lstat(root)
            if st0.st_flags & uf_imm:
                os.chflags(root, st0.st_flags & ~uf_imm)
        except OSError:
            pass
        for item in ordered:
            p = pathlib.Path(str(item.get("path", "")))
            try:
                st = os.lstat(p)
                if st.st_flags & uf_imm:
                    os.chflags(p, st.st_flags & ~uf_imm)
                    unlocked += 1
            except OSError:
                continue
    elif mech == "posix_chmod" and not IS_WINDOWS:
        for item in ordered:
            p = pathlib.Path(str(item.get("path", "")))
            orig_mode = item.get("mode")
            if isinstance(orig_mode, int):
                try:
                    os.chmod(p, orig_mode)
                    unlocked += 1
                except OSError:
                    continue
    else:
        for item in ordered:
            p = pathlib.Path(str(item.get("path", "")))
            orig_mode = item.get("mode")
            try:
                os.chmod(p, orig_mode if isinstance(orig_mode, int) else (stat.S_IWRITE | stat.S_IREAD))
                unlocked += 1
            except OSError:
                continue

    if manifest_p.is_file():
        atomic_write_json(
            manifest_p,
            {
                "locked": False,
                "mechanism": mech,
                "work_dir": str(root),
                "count": 0,
                "entries": [],
                "unlocked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            },
        )
    return {"locked": False, "mechanism": mech, "unlocked_count": unlocked}


def _clone_tree_cow(src: pathlib.Path, dst: pathlib.Path) -> str:
    """
    Fast directory snapshot: uses macOS APFS `cp -cR` Copy-on-Write for top-level entries
    (skipping ephemeral caches like `node_modules`/`.venv`/`__pycache__`), falling back to `shutil.copytree`.
    """
    dst.mkdir(parents=True, exist_ok=True)
    used_cow = False
    for entry in src.iterdir():
        if entry.name in LOCK_SKIP_DIRS or entry.name == ".DS_Store":
            continue
        target = dst / entry.name
        if is_symlink_or_junction(entry):
            try:
                os.symlink(os.readlink(entry), target)
            except OSError:
                pass
            continue
        if sys.platform == "darwin":
            p = subprocess.run(
                ["/bin/cp", "-cR", str(entry), str(target)],
                capture_output=True,
                timeout=30,
                **hidden_subprocess_kwargs(),
            )
            if p.returncode == 0:
                used_cow = True
                continue
        if entry.is_dir():
            shutil.copytree(
                entry,
                target,
                symlinks=True,
                ignore=lambda _d, names: {n for n in names if n in LOCK_SKIP_DIRS},
            )
        else:
            shutil.copy2(entry, target, follow_symlinks=False)
    return "apfs_cow" if used_cow else "copytree"


def _prune_old_snapshots(snap_root: pathlib.Path, keep: int = MAX_SNAPSHOTS_PER_PROJECT) -> None:
    if not snap_root.is_dir():
        return
    meta_files = sorted(
        (p for p in snap_root.glob("snap_*.json") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old_meta in meta_files[keep:]:
        stem = old_meta.stem
        for aux in (snap_root / stem, snap_root / f"{stem}_dirty.tar"):
            if aux.is_dir():
                rmtree_robust(aux)
            elif aux.is_file():
                aux.unlink(missing_ok=True)
        old_meta.unlink(missing_ok=True)


def create_turn_snapshot(proj: dict, trigger: str = "pre_unlock") -> dict:
    """
    Capture an exact pre-edit snapshot BEFORE unlocking or starting a turn:
    - `git_slot`: records `head_sha` + archives any pre-existing dirty/untracked files into a verified `.tar`.
    - `managed_dir`: creates an instant APFS CoW (`cp -cR`) clone snapshot under `<state_dir>/snapshots/`.
    """
    work_dir = pathlib.Path(proj["work_dir"]).resolve()
    state_dir = pathlib.Path(proj["state_dir"]).resolve()
    snap_root = state_dir / "snapshots"
    snap_root.mkdir(parents=True, exist_ok=True)
    snap_id = f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    kind = proj["kind"]

    if kind == "git_slot":
        rc_h, head_sha = sh_git(["rev-parse", "HEAD"], cwd=work_dir)
        if rc_h != 0 or not head_sha:
            raise RuntimeError(f"Cannot read Git HEAD for snapshot on `{proj['name']}`: {head_sha}")
        tracked = list_tracked_files_z(work_dir)
        dirty_rels = sorted(
            set(
                rel.rstrip("/")
                for xy, rel, _ in parse_porcelain_z(work_dir, untracked_all=True)
                if rel and rel.rstrip("/") and (xy != "??" or not is_ignored_ephemeral_path(rel.rstrip("/"), tracked))
            )
        )
        tar_name = ""
        archived_rels: list[str] = []
        if dirty_rels:
            tar_name = f"snap_{snap_id}_dirty.tar"
            tar_path = snap_root / tar_name
            with tarfile.open(tar_path, "w") as tf:
                for rel in dirty_rels:
                    fp = work_dir / rel
                    if fp.exists() or fp.is_symlink():
                        tf.add(str(fp), arcname=rel, recursive=(fp.is_dir() and not fp.is_symlink()))
                        archived_rels.append(rel)
        meta = {
            "snapshot_id": snap_id,
            "project": proj["name"],
            "kind": "git_slot",
            "trigger": trigger,
            "head_sha": head_sha,
            "dirty_tar": tar_name,
            "dirty_files": archived_rels,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
    else:
        snap_dir = snap_root / f"snap_{snap_id}"
        mode = _clone_tree_cow(work_dir, snap_dir)
        meta = {
            "snapshot_id": snap_id,
            "project": proj["name"],
            "kind": "managed_dir",
            "trigger": trigger,
            "copy_mode": mode,
            "snap_dir": snap_dir.name,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    atomic_write_json(snap_root / f"snap_{snap_id}.json", meta)
    atomic_write_json(snap_root / "latest.json", meta)
    _prune_old_snapshots(snap_root)
    return meta


def ensure_baseline_snapshot(proj: dict, trigger: str = "baseline_auto") -> dict | None:
    """Guarantee that a project has at least one baseline snapshot so one-click undo never fails empty."""
    if proj.get("has_snapshot"):
        return None
    state_dir = pathlib.Path(proj["state_dir"]).resolve()
    if load_json_dict(state_dir / "snapshots" / "latest.json", {}).get("snapshot_id"):
        return None
    try:
        return create_turn_snapshot(proj, trigger=trigger)
    except Exception:
        return None


SKILL_PROTOCOL_VERSION = "4.12"
UNLOCK_CHALLENGE_TTL_SECONDS = 300
UNLOCK_CHALLENGE_MAX_ATTEMPTS = 5


def _unlock_challenge_path(state_root: pathlib.Path) -> pathlib.Path:
    return state_root.resolve() / "_desktop" / "unlock_challenge.json"


def clear_unlock_challenge(state_root: pathlib.Path) -> None:
    try:
        _unlock_challenge_path(state_root).unlink(missing_ok=True)
    except OSError:
        pass


def create_unlock_challenge(
    state_root: pathlib.Path,
    *,
    project_name: str = "",
    ttl_minutes: int = 0,
    notify: bool = True,
) -> dict:
    """Create a private one-time unlock code (outside ag-workspaces) and notify the human desktop."""
    st = state_root.resolve()
    p = _unlock_challenge_path(st)
    p.parent.mkdir(parents=True, exist_ok=True)
    if is_symlink_or_junction(p.parent):
        raise ValueError(f"Refusing to write unlock challenge into symlink dir: {p.parent}")
    code = f"PG-{secrets.randbelow(900000) + 100000}"
    now_ts = time.time()
    expires_at = now_ts + UNLOCK_CHALLENGE_TTL_SECONDS
    record = {
        "code": code,
        "project": project_name.strip(),
        "ttl_minutes": max(0, int(ttl_minutes or 0)),
        "created_at": now_ts,
        "expires_at": expires_at,
        "attempts": 0,
    }
    atomic_write_json(p, record)
    try:
        if not IS_WINDOWS:
            os.chmod(p, 0o600)
    except OSError:
        pass
    target_label = f"「{project_name.strip()}」" if project_name.strip() else "全部项目"
    if notify and sys.platform == "darwin" and os.environ.get("PURE_GEMINI_NO_NOTIFY") != "1":
        try:
            subprocess.run(
                [
                    "/usr/bin/osascript",
                    "-e",
                    "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run",
                    f"Pure Gemini · 确认解锁{target_label}",
                    f"模型请求解锁写权限。请在菜单栏解锁，或在对话回复一次性确认码：{code}（5分钟有效）",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
                **hidden_subprocess_kwargs(),
            )
        except Exception:
            pass
    # IMPORTANT: NEVER include the plaintext `code` in the returned tool receipt!
    return {
        "ok": False,
        "code": "UNLOCK_CONFIRMATION_REQUIRED",
        "project": project_name.strip(),
        "expires_in_seconds": UNLOCK_CHALLENGE_TTL_SECONDS,
        "message": (
            f"[UNLOCK_CONFIRMATION_REQUIRED] 模型无权自行解锁{target_label}的只读保护锁。"
            "系统已向用户桌面推送一次性 6 位确认码（5 分钟有效）。"
            "请等待用户在菜单栏点击解锁，或在对话中回复屏幕上的确认码（如 `/go PG-123456`），"
            "收到后再携带 `unlock_code` 重新调用 `plan_unlock`。"
        ),
    }


def verify_and_consume_unlock_challenge(
    state_root: pathlib.Path,
    provided_code: str,
    *,
    project_name: str = "",
) -> tuple[bool, str, dict]:
    """Verify a human-supplied one-time unlock code and immediately consume it on success."""
    st = state_root.resolve()
    p = _unlock_challenge_path(st)
    rec = load_json_dict(p, {})
    stored = str(rec.get("code") or "").strip().upper()
    if not stored:
        return False, "UNLOCK_CHALLENGE_MISSING: 当前没有待确认的解锁请求，请先发起解锁或直接在菜单栏解锁。", {}
    now_ts = time.time()
    if now_ts > float(rec.get("expires_at") or 0.0):
        clear_unlock_challenge(st)
        return False, "UNLOCK_CODE_EXPIRED: 一次性解锁确认码已过期（超过 5 分钟），请重新发起或直接在菜单栏解锁。", {}
    attempts = int(rec.get("attempts") or 0)
    if attempts >= UNLOCK_CHALLENGE_MAX_ATTEMPTS:
        clear_unlock_challenge(st)
        return False, "UNLOCK_CODE_LOCKED: 确认码输错次数过多，已作废。请重新发起解锁或在菜单栏操作。", {}

    clean = provided_code.strip().upper()
    if re.fullmatch(r"\d{6}", clean):
        clean = "PG-" + clean
    if not hmac.compare_digest(clean, stored):
        rec["attempts"] = attempts + 1
        try:
            atomic_write_json(p, rec)
        except OSError:
            pass
        return False, f"INVALID_UNLOCK_CODE: 一次性确认码不匹配（剩余 {max(0, UNLOCK_CHALLENGE_MAX_ATTEMPTS - attempts - 1)} 次机会）。", {}

    expected_proj = str(rec.get("project") or "").strip()
    if expected_proj and project_name.strip() and expected_proj != project_name.strip():
        return False, f"UNLOCK_PROJECT_MISMATCH: 该确认码仅限解锁 `{expected_proj}`。", {}

    clear_unlock_challenge(st)
    return True, "OK", rec


def preview_undo_last_turn(ws_root: pathlib.Path, state_root: pathlib.Path, project_name: str) -> dict:
    """Strictly read-only preview of files that `undo_last_turn` would revert."""
    proj = resolve_project(ws_root, state_root, project_name)
    if proj is None:
        return {"ok": False, "message": f"未找到项目 `{project_name}`。"}
    work_dir = pathlib.Path(proj["work_dir"]).resolve()
    state_dir = pathlib.Path(proj["state_dir"]).resolve()
    snap_root = state_dir / "snapshots"
    latest = load_json_dict(snap_root / "latest.json", {})
    if not latest.get("snapshot_id"):
        return {"ok": False, "message": f"项目 `{project_name}` 尚无本轮快照，无法回滚。"}

    affected: list[str] = []
    if proj["kind"] == "git_slot":
        tracked = list_tracked_files_z(work_dir)
        affected = sorted(
            set(
                rel.rstrip("/")
                for xy, rel, _ in parse_porcelain_z(work_dir, untracked_all=True)
                if rel and rel.rstrip("/") and (xy != "??" or not is_ignored_ephemeral_path(rel.rstrip("/"), tracked))
            )
        )
    else:
        snap_dir = snap_root / str(latest.get("snap_dir") or "")
        if snap_dir.is_dir():
            def _hashes(base: pathlib.Path) -> dict[str, str]:
                out: dict[str, str] = {}
                for root_d, dirs, files in os.walk(base, followlinks=False):
                    dirs[:] = [d for d in dirs if d not in LOCK_SKIP_DIRS]
                    for f in files:
                        if f == ".DS_Store":
                            continue
                        fp = pathlib.Path(root_d) / f
                        if is_symlink_or_junction(fp):
                            continue
                        rel = fp.relative_to(base).as_posix()
                        try:
                            out[rel] = hashlib.sha256(fp.read_bytes()).hexdigest()[:16]
                        except OSError:
                            continue
                return out
            cur_h = _hashes(work_dir)
            snap_h = _hashes(snap_dir)
            affected = sorted(
                (set(cur_h) ^ set(snap_h)) | {k for k in (set(cur_h) & set(snap_h)) if cur_h[k] != snap_h[k]}
            )

    preview_str = ", ".join(affected[:15]) + (f" (+{len(affected) - 15})" if len(affected) > 15 else "")
    return {
        "ok": True,
        "preview": True,
        "project": project_name,
        "snapshot_id": latest["snapshot_id"],
        "snapshot_created_at": str(latest.get("created_at") or ""),
        "affected_count": len(affected),
        "affected_files": affected[:50],
        "message": (
            f"[UNDO_PREVIEW] 将把 `{project_name}` 回滚至快照 `{latest['snapshot_id']}`"
            + (f"（影响 {len(affected)} 个文件：{preview_str}）" if affected else "（当前工作树无额外未提交差异）")
            + "。请等待用户确认后再执行正式回滚。"
        ),
    }


def undo_last_turn(ws_root: pathlib.Path, state_root: pathlib.Path, project_name: str) -> dict:
    """
    One-click lossless undo back to the latest pre-unlock / baseline / manual snapshot.
    Always saves an emergency `pre_undo` backup first so even accidental undo is recoverable.
    """
    proj = resolve_project(ws_root, state_root, project_name)
    if proj is None:
        return {"ok": False, "message": f"未找到项目 `{project_name}`。"}

    work_dir = pathlib.Path(proj["work_dir"]).resolve()
    state_dir = pathlib.Path(proj["state_dir"]).resolve()
    snap_root = state_dir / "snapshots"
    latest = load_json_dict(snap_root / "latest.json", {})
    if not latest.get("snapshot_id"):
        return {"ok": False, "message": f"项目 `{project_name}` 尚无本轮快照（解锁执行或手动打快照后即可一键撤销）。"}

    was_locked = bool(proj["plan_locked"])
    if was_locked:
        unlock_workspace_writable(work_dir, state_dir)

    bak_dir = state_dir / "backups"
    bak_dir.mkdir(parents=True, exist_ok=True)
    ts = f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    safety_backup = ""

    try:
        if proj["kind"] == "git_slot":
            tracked = list_tracked_files_z(work_dir)
            curr_dirty = sorted(
                set(
                    rel.rstrip("/")
                    for xy, rel, _ in parse_porcelain_z(work_dir, untracked_all=True)
                    if rel and rel.rstrip("/") and (xy != "??" or not is_ignored_ephemeral_path(rel.rstrip("/"), tracked))
                )
            )
            if curr_dirty:
                bak_tar = bak_dir / f"pre_undo_{ts}.tar"
                with tarfile.open(bak_tar, "w") as tf:
                    for rel in curr_dirty:
                        fp = work_dir / rel
                        if fp.exists() or fp.is_symlink():
                            tf.add(str(fp), arcname=rel, recursive=(fp.is_dir() and not fp.is_symlink()))
                safety_backup = str(bak_tar)

            snap_head = str(latest.get("head_sha") or "")
            if snap_head:
                sh_git(["reset", "--hard", snap_head], cwd=work_dir)
            else:
                sh_git(["reset", "HEAD"], cwd=work_dir)
                sh_git(["checkout", "--", "."], cwd=work_dir)

            tracked_after = list_tracked_files_z(work_dir)
            for rel in list_untracked_files_z(work_dir):
                if not rel or is_ignored_ephemeral_path(rel, tracked_after):
                    continue
                fp = work_dir / rel
                if fp.is_file() or fp.is_symlink():
                    fp.unlink(missing_ok=True)
                elif fp.is_dir():
                    rmtree_robust(fp)

            dirty_tar_name = str(latest.get("dirty_tar") or "")
            if dirty_tar_name and (snap_root / dirty_tar_name).is_file():
                with tarfile.open(snap_root / dirty_tar_name, "r") as tf:
                    for m in tf.getmembers():
                        norm = m.name.replace("\\", "/").lstrip("./")
                        if not norm or norm.startswith("/") or ".." in pathlib.PurePosixPath(norm).parts:
                            continue
                        out_p = work_dir / pathlib.Path(*pathlib.PurePosixPath(norm).parts)
                        if m.isdir():
                            out_p.mkdir(parents=True, exist_ok=True)
                        elif m.isfile():
                            out_p.parent.mkdir(parents=True, exist_ok=True)
                            src_f = tf.extractfile(m)
                            out_p.write_bytes(src_f.read() if src_f is not None else b"")
        else:
            snap_dir_name = str(latest.get("snap_dir") or "")
            snap_dir = snap_root / snap_dir_name
            if not snap_dir.is_dir():
                return {"ok": False, "message": f"快照目录缺失：`{snap_dir}`。"}
            pre_undo_dir = bak_dir / f"pre_undo_{ts}"
            _clone_tree_cow(work_dir, pre_undo_dir)
            safety_backup = str(pre_undo_dir)

            for entry in list(work_dir.iterdir()):
                if entry.name in LOCK_SKIP_DIRS or entry.name == ".DS_Store":
                    continue
                if entry.is_dir() and not is_symlink_or_junction(entry):
                    rmtree_robust(entry)
                else:
                    entry.unlink(missing_ok=True)
            _clone_tree_cow(snap_dir, work_dir)
    finally:
        if was_locked:
            lock_workspace_readonly(work_dir, state_dir)

    render_session_ledger(ws_root, state_root)
    return {
        "ok": True,
        "project": project_name,
        "restored_snapshot_id": latest["snapshot_id"],
        "safety_backup": safety_backup,
        "message": f"已将 `{project_name}` 无损还原至快照 `{latest['snapshot_id']}`（安全备份已留存）。",
    }


def set_plan_mode(
    ws_root: pathlib.Path,
    state_root: pathlib.Path,
    locked: bool,
    *,
    project_name: str = "",
    reason: str = "",
    ttl_minutes: int = 0,
    include_daemons: bool = False,
) -> dict:
    """
    Toggle Read-Only Discussion Lock (`Plan Mode`) globally or for a specific project.
    - Global lock automatically SKIPS `daemon_exempt` directories (e.g. folders with `.pure-gemini-daemon` or `*.pid`) unless `include_daemons=True` or targeted explicitly by `project_name`.
    - When unlocking (`locked=False`): restores writeability, takes a pre-unlock snapshot, and if `ttl_minutes > 0`, schedules automatic re-lock after `ttl_minutes`!
    """
    ws = ws_root.resolve()
    st = state_root.resolve()
    plan = _read_plan_state(st)
    all_projects = discover_projects(ws, st, include_dirty=False)
    explicit_proj = project_name.strip()

    if explicit_proj:
        targets = [p for p in all_projects if p["name"] == explicit_proj]
        if not targets:
            return {"ok": False, "message": f"未找到项目 `{explicit_proj}`。"}
    else:
        targets = all_projects

    snapshots_taken: list[dict] = []
    affected: list[str] = []
    skipped_daemons: list[str] = []

    if locked:
        if not explicit_proj:
            plan["global_locked"] = True
        for p in targets:
            if not explicit_proj and not include_daemons and p.get("daemon_exempt"):
                skipped_daemons.append(p["name"])
                continue
            lock_workspace_readonly(pathlib.Path(p["work_dir"]), pathlib.Path(p["state_dir"]))
            plan["locked_projects"][p["name"]] = True
            plan["timed_unlocks"].pop(p["name"], None)
            affected.append(p["name"])
        plan["reason"] = reason.strip() or "只读讨论锁已开启（严禁改码、跑写脚本或浏览器点击）"
    else:
        clear_unlock_challenge(st)
        if not explicit_proj:
            plan["global_locked"] = False
        ttl_m = max(0, min(int(ttl_minutes or 0), 480))
        for p in targets:
            unlock_workspace_writable(pathlib.Path(p["work_dir"]), pathlib.Path(p["state_dir"]))
            plan["locked_projects"].pop(p["name"], None)
            if ttl_m > 0 and not p.get("daemon_exempt"):
                plan["timed_unlocks"][p["name"]] = {
                    "expires_at": time.time() + ttl_m * 60,
                    "ttl_minutes": ttl_m,
                    "unlocked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                plan["auto_relock_projects"][p["name"]] = True
            else:
                plan["timed_unlocks"].pop(p["name"], None)
            affected.append(p["name"])
            try:
                snap = create_turn_snapshot(p, trigger="pre_unlock")
                snapshots_taken.append({"project": p["name"], "snapshot_id": snap["snapshot_id"]})
            except Exception:
                pass
        if ttl_m > 0:
            plan["reason"] = reason.strip() or f"限时放行 {ttl_m} 分钟（已自动打快照，到期自动复锁）"
        else:
            plan["reason"] = reason.strip() or "允许执行（已自动保存改前快照）"

    _save_plan_state(st, plan)
    render_session_ledger(ws, st)

    skip_note = f"；已自动豁免后台守护目录 `{', '.join(skipped_daemons)}`" if skipped_daemons else ""
    if locked:
        msg = f"已开启只读讨论锁（锁定 {len(affected)} 个工作区{skip_note}）。"
    elif int(ttl_minutes or 0) > 0:
        msg = f"已限时放行 `{', '.join(affected)}` {int(ttl_minutes)} 分钟（已保存 {len(snapshots_taken)} 份改前快照，到期自动复锁）。"
    else:
        msg = f"已切换为允许执行（解锁 {len(affected)} 个工作区，已自动保存 {len(snapshots_taken)} 份改前快照）。"

    return {
        "ok": True,
        "locked": locked,
        "global_locked": plan["global_locked"],
        "affected_projects": affected,
        "skipped_daemons": skipped_daemons,
        "snapshots_taken": snapshots_taken,
        "ttl_minutes": int(ttl_minutes or 0) if not locked else 0,
        "message": msg,
    }


def enforce_expired_timed_unlocks(ws_root: pathlib.Path, state_root: pathlib.Path) -> list[str]:
    """
    Check for expired timed unlocks and automatically re-lock those projects with `UF_IMMUTABLE`.
    Called from supervisor idle poll loop & status checks (zero extra background threads).
    """
    st = state_root.resolve()
    plan = _read_plan_state(st)
    timed = plan.get("timed_unlocks") or {}
    if not timed:
        return []

    now = time.time()
    expired_names = [
        name for name, info in list(timed.items())
        if isinstance(info, dict) and float(info.get("expires_at") or 0.0) <= now
    ]
    if not expired_names:
        return []

    ws = ws_root.resolve()
    relocked: list[str] = []
    projects_by_name = {p["name"]: p for p in discover_projects(ws, st, include_dirty=False)}
    for name in expired_names:
        plan["timed_unlocks"].pop(name, None)
        proj = projects_by_name.get(name)
        if proj is None or proj.get("daemon_exempt"):
            continue
        try:
            lock_workspace_readonly(pathlib.Path(proj["work_dir"]), pathlib.Path(proj["state_dir"]))
            plan["locked_projects"][name] = True
            relocked.append(name)
        except Exception:
            continue

    if relocked or expired_names:
        if relocked:
            plan["reason"] = f"限时放行已到期，自动复锁：{', '.join(relocked)}"
        _save_plan_state(st, plan)
        render_session_ledger(ws, st)
    return relocked


def get_plan_mode_status(ws_root: pathlib.Path, state_root: pathlib.Path) -> dict:
    enforce_expired_timed_unlocks(ws_root, state_root)
    plan = _read_plan_state(state_root)
    projects = discover_projects(ws_root, state_root, include_dirty=False)
    locked_names = [p["name"] for p in projects if p["plan_locked"]]
    daemon_exempt_names = [p["name"] for p in projects if p["daemon_exempt"]]
    timed_active = {
        p["name"]: p["timed_unlock_remaining_min"]
        for p in projects
        if p.get("timed_unlock_remaining_min", 0) > 0
    }
    if plan["global_locked"]:
        msg = "只读讨论锁开启（禁止改码/浏览器点击" + (f"；豁免守护: {', '.join(daemon_exempt_names)}" if daemon_exempt_names else "") + "）"
    elif locked_names:
        msg = f"按项目锁定（{', '.join(locked_names[:3])}{'…' if len(locked_names) > 3 else ''}）"
    elif timed_active:
        t_str = ", ".join(f"{k} 剩{v}分" for k, v in list(timed_active.items())[:2])
        msg = f"限时放行中（{t_str}）"
    else:
        msg = "允许执行（可改码）"
    return {
        "global_locked": plan["global_locked"],
        "locked_projects": locked_names,
        "daemon_exempt_projects": daemon_exempt_names,
        "timed_unlocks": timed_active,
        "state": "locked" if (plan["global_locked"] or locked_names) else "unlocked",
        "updated_at": plan["updated_at"],
        "reason": plan["reason"],
        "message": msg,
    }


def is_plan_mode_blocked(state_root: pathlib.Path, project_name: str = "") -> tuple[bool, str]:
    plan = _read_plan_state(state_root)
    if plan["global_locked"]:
        return True, (
            "PLAN_MODE_READONLY: Global Read-Only Discussion Lock (Plan Mode) is ACTIVE. "
            "STOP immediately — do NOT modify files, create alternate files, or run mutating commands. "
            "Reply with analysis/options and wait for the user to unlock execution."
        )
    if project_name and plan["locked_projects"].get(project_name):
        return True, (
            f"PLAN_MODE_READONLY: Project `{project_name}` is locked in Read-Only Discussion Mode. "
            "STOP immediately — do NOT edit files or bypass the lock; wait for the user to unlock execution."
        )
    return False, ""


def is_browser_step_blocked(state_root: pathlib.Path, request: dict) -> tuple[bool, str]:
    """
    Gate `action: "browser"` during Plan Mode:
    When global Plan Mode is active OR the request's `session` matches a locked project,
    ONLY read-only inspection steps (`tabs`, `url`, `title`, `snapshot`, `screenshot`, `console`, `errors`, `network`, `wait`)
    are permitted; mutating steps (`click`, `fill`, `press`, `open`, `tab_new`, `tab_close`, etc.) are blocked!
    """
    plan = _read_plan_state(state_root)
    sess = str(request.get("session") or "").strip()
    locked_scope = ""
    if plan["global_locked"]:
        locked_scope = "global"
    elif sess and plan["locked_projects"].get(sess):
        locked_scope = sess
    if not locked_scope:
        return False, ""

    steps = request.get("steps")
    if not isinstance(steps, list):
        return False, ""
    mutating: list[str] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        act = str(step.get("action") or "").strip().lower()
        if act and act not in PLAN_MODE_READONLY_BROWSER_STEPS:
            mutating.append(act)
    if not mutating:
        return False, ""
    scope_lbl = "Global Plan Mode" if locked_scope == "global" else f"Project `{locked_scope}` Plan Mode"
    return True, (
        f"PLAN_MODE_BROWSER_READONLY: {scope_lbl} is ACTIVE; mutating browser steps `{mutating}` are blocked "
        f"(only read-only steps `{sorted(PLAN_MODE_READONLY_BROWSER_STEPS)}` are allowed). "
        "STOP and ask the user to unlock execution before clicking, typing, or navigating."
    )


def adopt_or_import_folder(
    ws_root: pathlib.Path,
    state_root: pathlib.Path,
    raw_folder: pathlib.Path,
    *,
    daemon_exempt: bool | None = None,
) -> dict:
    """
    Bring ANY non-Git folder under Pure-Gemini Harness management (zero escaping symlinks):
    - If already inside `ws_root` (e.g. `~/ag-workspaces/scripts`): adopts in-place + takes baseline snapshot.
    - If outside `ws_root`: APFS CoW clones into `ws_root/dir-<slug>-<sha8>/workspace` + records `origin_dir` for sync-back.
    """
    ws = ws_root.resolve()
    st = state_root.resolve()
    home = real_user_home().resolve()
    folder = pathlib.Path(raw_folder).expanduser().resolve()

    if not folder.is_dir():
        return {"ok": False, "message": f"目录不存在：`{folder}`。"}
    if is_symlink_or_junction(raw_folder):
        return {"ok": False, "message": "拒绝纳管符号链接目录，请选择真实文件夹。"}
    if folder == home or folder == ws or folder == st or st in folder.parents:
        return {"ok": False, "message": "不能直接纳管用户主目录、工作区根目录或私有状态目录。"}
    for forbidden in (home / "Library", pathlib.Path("/System"), pathlib.Path("/Library"), pathlib.Path("/etc")):
        try:
            f_res = forbidden.resolve()
            if folder == f_res or f_res in folder.parents:
                return {"ok": False, "message": f"不能纳管系统受保护目录：`{folder}`。"}
        except OSError:
            pass

    if ws in folder.parents:
        rel = folder.relative_to(ws)
        if len(rel.parts) != 1 or rel.parts[0] == "_supervisor" or rel.parts[0].startswith("."):
            return {"ok": False, "message": "仅支持就地纳管 ~/ag-workspaces 下的一级项目目录。"}
        name = rel.parts[0]
        p_state = _managed_state_dir(st, name)
        p_state.mkdir(parents=True, exist_ok=True)
        binding = {
            "name": name,
            "mode": "in_place",
            "work_dir": str(folder),
            "origin_dir": "",
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if daemon_exempt is not None:
            binding["daemon_exempt"] = bool(daemon_exempt)
        atomic_write_json(p_state / "binding.json", binding)
        proj = resolve_project(ws, st, name)
        assert proj is not None
        snap = create_turn_snapshot(proj, trigger="adopt_baseline")
        render_session_ledger(ws, st)
        return {
            "ok": True,
            "mode": "in_place",
            "project": proj,
            "snapshot_id": snap["snapshot_id"],
            "details": build_project_resume_prompt(ws, st, name)["details"],
            "message": f"已就地纳管目录 `{name}` 并建立初始快照 `{snap['snapshot_id']}`。",
        }

    assert_dirs_disjoint(folder, "folder", ws, "workspaces_root")
    assert_dirs_disjoint(folder, "folder", st, "state_root")
    slug = re.sub(r"[^A-Za-z0-9-]+", "-", folder.name).strip("-")[:20] or "dir"
    name = f"dir-{slug}-{hashlib.sha256(str(folder).encode('utf-8')).hexdigest()[:8]}"
    slot_root = ws / name
    work_dir = slot_root / "workspace"
    p_state = _managed_state_dir(st, name)
    p_state.mkdir(parents=True, exist_ok=True)
    reused = work_dir.is_dir() and load_json_dict(p_state / "binding.json", {}).get("origin_dir") == str(folder)

    if not reused:
        if slot_root.exists():
            return {"ok": False, "message": f"目标槽位 `{name}` 已存在且绑定不匹配，未覆盖。"}
        copy_mode = _clone_tree_cow(folder, work_dir)
        binding = {
            "name": name,
            "mode": "imported_clone",
            "copy_mode": copy_mode,
            "work_dir": str(work_dir),
            "origin_dir": str(folder),
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if daemon_exempt is not None:
            binding["daemon_exempt"] = bool(daemon_exempt)
        atomic_write_json(p_state / "binding.json", binding)

    proj = resolve_project(ws, st, name)
    assert proj is not None
    snap = create_turn_snapshot(proj, trigger="import_baseline" if not reused else "reopen_baseline")
    render_session_ledger(ws, st)
    return {
        "ok": True,
        "mode": "imported_clone",
        "reused": reused,
        "project": proj,
        "snapshot_id": snap["snapshot_id"],
        "details": build_project_resume_prompt(ws, st, name)["details"],
        "message": (
            f"已复用已导入目录槽位 `{name}`。"
            if reused
            else f"已将 `{folder.name}` 安全克隆进隔离工作槽 `{name}`（原目录未被修改，改完可一键同步回原目录）。"
        ),
    }


def sync_back_managed_folder(ws_root: pathlib.Path, state_root: pathlib.Path, project_name: str, dry_run: bool = False) -> dict:
    """Compare and optionally sync an imported non-Git clone (`mode='imported_clone'`) back to its `origin_dir`."""
    proj = resolve_project(ws_root, state_root, project_name)
    if proj is None or proj["kind"] != "managed_dir":
        return {"ok": False, "message": f"`{project_name}` 不是已纳管的普通文件夹。"}
    state_dir = pathlib.Path(proj["state_dir"]).resolve()
    binding = load_json_dict(state_dir / "binding.json", {})
    if binding.get("mode") != "imported_clone" or not binding.get("origin_dir"):
        return {"ok": False, "message": f"`{project_name}` 是就地纳管目录，无需回写外部原目录。"}

    work_dir = pathlib.Path(proj["work_dir"]).resolve()
    origin_dir = pathlib.Path(binding["origin_dir"]).resolve()
    if not origin_dir.is_dir():
        return {"ok": False, "message": f"原始目录已不存在：`{origin_dir}`。"}

    def _rel_file_hashes(base: pathlib.Path) -> dict[str, str]:
        out: dict[str, str] = {}
        for cur_r, subdirs, fnames in os.walk(str(base), topdown=True, followlinks=False):
            subdirs[:] = [d for d in subdirs if d not in LOCK_SKIP_DIRS and not is_symlink_or_junction(pathlib.Path(cur_r) / d)]
            for fn in fnames:
                if fn == ".DS_Store":
                    continue
                fp = pathlib.Path(cur_r) / fn
                if is_symlink_or_junction(fp):
                    continue
                rel = fp.relative_to(base).as_posix()
                out[rel] = hashlib.sha256(fp.read_bytes()).hexdigest()[:16]
        return out

    work_h = _rel_file_hashes(work_dir)
    orig_h = _rel_file_hashes(origin_dir)
    added = sorted(set(work_h) - set(orig_h))
    deleted = sorted(set(orig_h) - set(work_h))
    modified = sorted(k for k in (set(work_h) & set(orig_h)) if work_h[k] != orig_h[k])

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "origin_dir": str(origin_dir),
            "added": added,
            "modified": modified,
            "deleted": deleted,
            "message": f"差异预览：新增 {len(added)}、修改 {len(modified)}、删除 {len(deleted)} 个文件。",
        }

    bak_dir = state_dir / "backups" / f"origin_pre_sync_{time.strftime('%Y%m%d_%H%M%S')}"
    _clone_tree_cow(origin_dir, bak_dir)

    for rel in added + modified:
        src_f = work_dir / pathlib.Path(*pathlib.PurePosixPath(rel).parts)
        dst_f = origin_dir / pathlib.Path(*pathlib.PurePosixPath(rel).parts)
        dst_f.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_f, dst_f, follow_symlinks=False)
    for rel in deleted:
        dst_f = origin_dir / pathlib.Path(*pathlib.PurePosixPath(rel).parts)
        dst_f.unlink(missing_ok=True)

    return {
        "ok": True,
        "origin_dir": str(origin_dir),
        "backup_path": str(bak_dir),
        "added": added,
        "modified": modified,
        "deleted": deleted,
        "message": f"已将 `{project_name}` 的改动同步回 `{origin_dir}`（新增 {len(added)}、修改 {len(modified)}、删除 {len(deleted)}；原目录已备份）。",
    }


def _read_ledger_data(state_root: pathlib.Path) -> dict:
    raw = load_json_dict(_ledger_json_path(state_root), {})
    if not isinstance(raw, dict):
        raw = {}
    if not isinstance(raw.get("projects"), dict):
        raw["projects"] = {}
    return raw


def update_ledger_entry(
    ws_root: pathlib.Path,
    state_root: pathlib.Path,
    project: str,
    *,
    goal: str | None = None,
    current_step: str | None = None,
    completed: list[str] | None = None,
    pending_decisions: list[str] | None = None,
    pitfalls: list[str] | None = None,
    browser_channel: str | None = None,
    browser_session: str | None = None,
    last_action: str | None = None,
    approved_goal: str | None = None,
    approved_files: list[str] | None = None,
    non_goals: list[str] | None = None,
    done_criteria: list[str] | None = None,
) -> dict:
    proj_name = project.strip()
    if not proj_name or not PROJECT_NAME_RE.match(proj_name):
        raise ValueError(f"INVALID_PROJECT_NAME: `{project}`")
    data = _read_ledger_data(state_root)
    entry = dict(data["projects"].get(proj_name) or {})
    if goal is not None:
        entry["goal"] = str(goal).strip()[:300]
    if current_step is not None:
        entry["current_step"] = str(current_step).strip()[:300]
    if completed is not None:
        entry["completed"] = [str(x).strip()[:200] for x in completed[:15] if str(x).strip()]
    if pending_decisions is not None:
        entry["pending_decisions"] = [str(x).strip()[:200] for x in pending_decisions[:10] if str(x).strip()]
    if pitfalls is not None:
        entry["pitfalls"] = [str(x).strip()[:200] for x in pitfalls[:10] if str(x).strip()]
    if browser_channel is not None:
        entry["browser_channel"] = str(browser_channel).strip()[:32]
    if browser_session is not None:
        entry["browser_session"] = str(browser_session).strip()[:64]
    if last_action is not None:
        entry["last_action"] = str(last_action).strip()[:160]
    if approved_goal is not None:
        entry["approved_goal"] = str(approved_goal).strip()[:300]
    if approved_files is not None:
        entry["approved_files"] = [str(x).strip()[:200] for x in approved_files[:25] if str(x).strip()]
    if non_goals is not None:
        entry["non_goals"] = [str(x).strip()[:200] for x in non_goals[:10] if str(x).strip()]
    if done_criteria is not None:
        entry["done_criteria"] = [str(x).strip()[:200] for x in done_criteria[:10] if str(x).strip()]
    entry["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    data["projects"][proj_name] = entry
    data["updated_at"] = entry["updated_at"]

    p_json = _ledger_json_path(state_root)
    p_json.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(p_json, data)
    md_path = render_session_ledger(ws_root, state_root)
    return {"project": proj_name, "entry": entry, "ledger_md": str(md_path)}


def render_session_ledger(ws_root: pathlib.Path, state_root: pathlib.Path) -> pathlib.Path:
    """Render `~/ag-workspaces/_supervisor/ctl/SESSION_LEDGER.md` across active projects + folded archived slots."""
    ws = ws_root.resolve()
    st = state_root.resolve()
    plan = _read_plan_state(st)
    projects = discover_projects(ws, st, include_dirty=True)
    locked_names = [p["name"] for p in projects if p["plan_locked"]]
    plan_badge = "LOCKED" if plan["global_locked"] else ("PARTIAL" if locked_names else "UNLOCKED")

    active_projects = [p for p in projects if not p["is_archived"]]
    archived_projects = [p for p in projects if p["is_archived"]]

    lines = [
        "# PURE-GEMINI V4.7 SESSION LEDGER (`SESSION_LEDGER.md`)",
        f"- Updated: `{time.strftime('%Y-%m-%d %H:%M:%S')}` | Active Projects: `{len(active_projects)}` | Archived Slots: `{len(archived_projects)}`",
        f"- Plan Mode (Read-Only Discussion Lock): `{plan_badge}`"
        + (f" (locked: `{', '.join(locked_names)}`)" if locked_names else " (all unlocked)"),
        "- Multi-Window Rule: Pass a unique `session=\"<project>\"` when sharing `target=\"chrome\"` / `target=\"chrome_beta\"`.",
        "- Engagement Gate: L0 questions = 100% read-only; L1 small explicit edits = execute; L2 open-ended/creative/multi-file = light Grill-Me (3-5 questions w/ recommended defaults) -> log `approved_goal`/`approved_files` -> wait for unlock!\n",
    ]
    if not active_projects:
        lines.append("_No active projects yet._\n")

    for p in active_projects:
        led = p.get("ledger") or {}
        if p["plan_locked"]:
            lock_badge = "🔒 READ-ONLY (PLAN MODE)"
        elif p.get("timed_unlock_remaining_min", 0) > 0:
            lock_badge = f"⏳ TIMED UNLOCK ({p['timed_unlock_remaining_min']}m left -> auto-relock)"
        else:
            lock_badge = "🔓 EXECUTABLE"
        daemon_tag = " | 🛡️ DAEMON-EXEMPT" if p.get("daemon_exempt") else ""
        dirty_tag = f" | dirty={p['dirty_count']}" if p["kind"] == "git_slot" else ""
        snap_badge = f"snapshot=`{p['latest_snapshot_id']}`" if p["has_snapshot"] else "no snapshot yet"

        lines.append(f"## `{p['name']}` ({p['kind']} | {lock_badge}{daemon_tag})")
        lines.append(f"- Work Dir: `{p['work_dir']}`{dirty_tag} | {snap_badge} | Active: `{p['last_active_at']}`")
        if p.get("origin_dir"):
            lines.append(f"- Origin Dir: `{p['origin_dir']}`")
        if p.get("dirty_files"):
            preview = ", ".join(f"`{f}`" for f in p["dirty_files"][:8])
            more = f" (+{len(p['dirty_files']) - 8} more)" if len(p["dirty_files"]) > 8 else ""
            lines.append(f"- Dirty Files: {preview}{more}")
        drift = p.get("scope_drift") or {}
        if drift.get("out_of_scope"):
            lines.append("- **⚠️ SCOPE DRIFT (超出约定文件范围)**: " + ", ".join(f"`{f}`" for f in drift["out_of_scope"][:8]))
        if led.get("browser_channel") or led.get("browser_session"):
            lines.append(f"- Browser Binding: channel=`{led.get('browser_channel', 'auto')}`, session=`{led.get('browser_session', p['name'])}`")
        if led.get("approved_goal"):
            lines.append(f"- Approved Contract Goal: {led['approved_goal']}")
        if led.get("approved_files"):
            lines.append("- Approved Scope Files: " + ", ".join(f"`{f}`" for f in led["approved_files"][:10]))
        if led.get("non_goals"):
            lines.append("- Non-Goals (严禁触碰): " + " ; ".join(led["non_goals"]))
        if led.get("goal"):
            lines.append(f"- Goal: {led['goal']}")
        if led.get("current_step"):
            lines.append(f"- Current Step: {led['current_step']}")
        if led.get("last_action"):
            lines.append(f"- Last Action: {led['last_action']}")
        if led.get("completed"):
            lines.append("- Completed: " + " ; ".join(led["completed"][-5:]))
        if led.get("pending_decisions"):
            lines.append("- **Pending Decisions (待拍板)**: " + " ; ".join(led["pending_decisions"]))
        if led.get("pitfalls"):
            lines.append("- **Pitfalls (已踩坑)**: " + " ; ".join(led["pitfalls"]))
        lines.append("")

    if archived_projects:
        lines.append("## Archived / Historical Slots (idle)")
        for ap in archived_projects:
            lines.append(f"- `{ap['name']}` ({ap['kind']}, last active `{ap['last_active_at']}`)")
        lines.append("")

    ctl_dir = ws / "_supervisor" / "ctl"
    ctl_dir.mkdir(parents=True, exist_ok=True)
    md_path = _ledger_md_path(ws)
    safe_ctl_write_bytes(ctl_dir, md_path, "\n".join(lines).encode("utf-8"), mode=0o644)
    return md_path


def build_project_resume_prompt(
    ws_root: pathlib.Path,
    state_root: pathlib.Path,
    project_name: str = "",
    *,
    chrome_ready: bool = False,
    beta_ready: bool = False,
) -> dict:
    """
    Build a precision cross-window resume prompt either for a specific project (Git slot or non-Git managed folder)
    or an overview prompt across all active projects. Automatically guarantees a baseline snapshot for targeted projects!
    """
    ws = ws_root.resolve()
    st = state_root.resolve()
    sup_handoff = ws / "_supervisor" / "ctl" / "HANDOFF.md"
    plan = get_plan_mode_status(ws, st)
    chrome_note = (
        '日常 Google Chrome 已常驻 -> 传 target="chrome"（配合 session="<项目名>" 隔离标签页）'
        if chrome_ready
        else '日常 Google Chrome 未连接（需在菜单栏点「连接日常 Chrome」）'
    )
    beta_note = 'Chrome Beta 已常驻 -> 传 target="chrome_beta"' if beta_ready else 'Chrome Beta 未连接'

    if project_name.strip():
        proj = resolve_project(ws, st, project_name.strip())
        if proj is None:
            return {"ok": False, "message": f"未找到项目 `{project_name}`。"}
        # Guarantee at least a baseline snapshot before the new window begins working
        ensure_baseline_snapshot(proj, trigger="resume_baseline")
        ledger_md = render_session_ledger(ws, st)
        proj = resolve_project(ws, st, project_name.strip()) or proj
        led = proj.get("ledger") or {}
        if proj["plan_locked"]:
            lock_line = "🔒 **当前处于只读讨论锁（Plan Mode）**：严禁修改任何文件、严禁建新文件绕过、严禁调用浏览器点击/输入，只做只读分析与方案讨论，等我拍板解锁后再动工！"
        elif proj.get("timed_unlock_remaining_min", 0) > 0:
            lock_line = f"⏳ 当前处于限时放行态（剩余约 {proj['timed_unlock_remaining_min']} 分钟后自动复锁，已留存改前快照）。"
        else:
            lock_line = "🔓 当前处于允许执行态（已自动留存基线快照）。遵守三档起手门禁：L0 纯问询绝不动手；L1 明确微改直接做；L2 开放/画风/多文件需求先用 3~5 个带(推荐)项的轻 Grill-Me 对齐范围并写入 `ledger_update` 契约，等我拍板再动手。"

        progress_bits: list[str] = []
        if led.get("approved_goal") or led.get("goal"):
            progress_bits.append(f"目标：{led.get('approved_goal') or led.get('goal')}")
        if led.get("current_step"):
            progress_bits.append(f"当前进度：{led['current_step']}")
        if led.get("pending_decisions"):
            progress_bits.append("待拍板：" + "；".join(led["pending_decisions"]))
        if led.get("pitfalls"):
            progress_bits.append("避坑：" + "；".join(led["pitfalls"]))
        progress_block = ("\n- 交接进度：" + " | ".join(progress_bits)) if progress_bits else ""
        slot_handoff_line = (
            f"\n- 项目说明：{pathlib.Path(proj['ctl_dir']) / 'HANDOFF.md'}（精简地图：`CODE_MAP_COMPACT.md`）"
            if proj["ctl_dir"]
            else ""
        )
        sess_name = led.get("browser_session") or proj["name"]
        details = (
            f"请接续项目 `{proj['name']}`（{proj['kind']}）。\n"
            f"- Connected Folders 挂载目录：{ws}\n"
            f"- 唯一操作目录：{proj['work_dir']}{slot_handoff_line}\n"
            f"- 总控与任务黑板：{sup_handoff} 与 {ledger_md}\n"
            f"- {lock_line}{progress_block}\n"
            f"- 浏览器规则：{chrome_note}；{beta_note}；本项目请使用 session=\"{sess_name}\"。严禁私自回退调用 Computer Use！\n"
            f"- 防断连与交接：严禁调用云端 invoke_subagent；遇只读锁报错必须立即停手文字回复；每阶段收尾请用 `ledger_update` 更新进度。"
        )
        return {"ok": True, "project": proj["name"], "message": f"已复制 `{proj['name']}` 精准续接口令。", "details": details}

    ledger_md = render_session_ledger(ws, st)
    projects = [p for p in discover_projects(ws, st, include_dirty=False) if not p["is_archived"]]
    summary_items = []
    for p in projects[:8]:
        tag = "🔒" if p["plan_locked"] else ("🛡️" if p["daemon_exempt"] else "🔓")
        step = (p.get("ledger") or {}).get("current_step") or ""
        summary_items.append(f"{tag}{p['name']}" + (f"({step[:24]})" if step else ""))
    proj_note = ("活跃项目/目录：" + ", ".join(summary_items)) if summary_items else "当前暂无活跃项目。"
    lock_banner = (
        "🔒 全局只读讨论锁已开启：严禁修改文件、跑写脚本或调用浏览器点击/输入，仅做只读方案讨论。"
        if plan["global_locked"]
        else "🔓 允许执行态（遵守 L0/L1/L2 三档门禁：纯问询绝不动手；开放/画风/多文件需求先出带推荐项的轻 Grill-Me 等我拍板）。"
    )
    details = (
        f"请先确保 Connected Folders 已挂载 {ws}，先读取 {sup_handoff} 和 {ledger_md} 了解最新进度后再继续。\n"
        f"- 行为约束：{lock_banner}\n"
        f"- 防断连规则：严禁调用云端 invoke_subagent；文件操作限定在 {ws} 内。\n"
        f"- 浏览器规则：{chrome_note}；{beta_note}。严禁私自回退调用 Computer Use！\n"
        f"- {proj_note}（可在菜单栏「复制续接口令」子菜单按项目精准复制）"
    )
    return {"ok": True, "project": "", "message": "已生成新窗无损续接口令。", "details": details}
