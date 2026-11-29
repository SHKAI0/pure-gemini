"""
Pure-Gemini V4.12 Controlled Read-Only File Relay & Temporary Workspace Sharing (`ag_v4_lib/read_relay.py`).

Two strictly bounded tracks for passing files outside `~/ag-workspaces` to sandboxed clients (e.g. Gemini Desktop):
  - Track 1 (Human-Selected Share): User picks a file/folder via native OS picker -> copied read-only into
    `~/ag-workspaces/_shared/<YYYYMMDD_HHMMSS_xxxx>/` with automatic 24-hour expiration + 1-click clear.
  - Track 2 (Explicit Allowlist Read-Only Relay): Default OFF & empty allowlist; human explicitly adds
    specific subdirectories (never `$HOME`, `~/Library`, `/`, or `state_root`). AI can strictly list,
    read redacted text (`<= 256 KiB` per slice with `redact_secrets` + Secret Vault scrubbing), or one-way
    stage safe-extension artifacts (`.zip`, `.md`, `.txt`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.pdf`, `.csv`)
    into `~/ag-workspaces/_shared/<batch>/`.

Hard security invariants:
  - AI/MCP/Mailbox can NEVER toggle `enabled` or mutate `allow_dirs` (human host DesktopService / CLI only).
  - Hardcoded credential & state-root blocklist (`state_root`, `~/.ssh`, `~/.aws`, `~/.gnupg`, `Keychains`,
    `Messages`, browser `Cookies`/`Login Data`, `.db`/`.sqlite`/`.plist`/`.env`/`.pem`/`.key`,
    `*oauth*`/`*auth*`/`*cred*`/`*secret*`/`*token*`, `mcp_config*`, `unlock_challenge.json`, etc.) applies
    UNCONDITIONALLY even inside allowlisted directories and inside staged `.zip` archives.
  - Every path lookup enforces zero-symlink / zero-junction containment (`O_NOFOLLOW`).
"""
from __future__ import annotations

import datetime as dt
import fnmatch
import json
import os
import pathlib
import re
import secrets
import shutil
import stat
import time
import zipfile

from .git_ops import atomic_write_bytes, atomic_write_json, load_json_dict
from .platform_compat import IS_WINDOWS, is_symlink_or_junction, real_user_home, rmtree_robust
from .secret_vault import load_project_secret_env, scrub_exact_secrets

SHARED_DIR_NAME = "_shared"
SHARED_TTL_SECONDS = 24 * 3600
SHARED_BATCH_RE = re.compile(r"^\d{8}_\d{6}_[0-9a-f]{4,8}$")

MAX_ALLOW_DIRS = 20
MAX_LIST_ENTRIES = 200
MAX_READ_TEXT_BYTES = 256 * 1024
MAX_RELAY_STAGE_BYTES = 50 * 1024 * 1024
MAX_HUMAN_SHARE_BYTES = 200 * 1024 * 1024
MAX_ZIP_UNCOMPRESSED_BYTES = 500 * 1024 * 1024
MAX_ZIP_MEMBERS = 20000

SAFE_RELAY_STAGE_EXTS = frozenset({
    ".zip", ".md", ".txt", ".png", ".jpg", ".jpeg", ".webp", ".pdf", ".csv",
})
TEXT_STAGE_REDACT_EXTS = frozenset({".md", ".txt", ".csv"})

FORBIDDEN_EXTENSIONS = frozenset({
    ".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm",
    ".plist", ".pem", ".key", ".p12", ".pfx", ".jks",
    ".kdbx", ".keychain", ".keychain-db", ".env", ".der",
})

# Case-insensitive filename globs unconditionally blocked in read_relay & inside allowlisted trees.
FORBIDDEN_NAME_GLOBS = (
    ".env",
    ".env.*",
    "*oauth*",
    "*auth*",
    "*cred*",
    "*secret*",
    "*token*",
    "*password*",
    "*passwd*",
    "*private_key*",
    "*api_key*",
    "*apikey*",
    "mcp_config*",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "id_dsa*",
    "hosts.yml",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    ".zsh_history",
    ".bash_history",
    "unlock_challenge.json",
    "cookies",
    "login data",
    "web data",
    "local state",
)

# Narrower credential filename globs audited inside `.zip` archives so legitimate code/docs zips pass
# while credential smuggling is still blocked.
FORBIDDEN_ZIP_MEMBER_GLOBS = (
    ".env",
    ".env.*",
    "auth.json",
    "oauth_creds.json",
    "credentials.json",
    "mcp_config.json",
    "unlock_challenge.json",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "hosts.yml",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "cookies",
    "login data",
)

# Sensitive directory names unconditionally blocked anywhere in a path.
FORBIDDEN_DIR_NAMES = frozenset({
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    "keychains",
    "_secrets",
    "_browser_profile",
})

# Sensitive home-relative subtrees unconditionally blocked.
FORBIDDEN_HOME_SUBTREES = (
    ("ag-runner-state",),
    (".ssh",),
    (".gnupg",),
    (".aws",),
    (".kube",),
    (".docker",),
    (".config", "gh"),
    ("Library", "Keychains"),
    ("Library", "Messages"),
    ("Library", "Mail"),
    ("Library", "Cookies"),
    ("Library", "Safari"),
    ("Library", "Accounts"),
    ("Library", "Passwords"),
)

# Overly broad roots that must NEVER be added as an allowlist directory.
FORBIDDEN_BROAD_HOME_REL = (
    (),
    ("Library",),
    ("Library", "Application Support"),
    ("AppData",),
    ("AppData", "Roaming"),
    ("AppData", "Local"),
)
FORBIDDEN_SYSTEM_ROOTS = ("/", "/etc", "/private", "/private/etc", "/System", "/usr", "/var", "/bin", "/sbin")


def _config_path(state_root: pathlib.Path) -> pathlib.Path:
    return state_root.resolve() / "_desktop" / "read_relay.json"


def _audit_path(state_root: pathlib.Path) -> pathlib.Path:
    return state_root.resolve() / "_desktop" / "relay_audit.jsonl"


def _shared_root(ws_root: pathlib.Path) -> pathlib.Path:
    return ws_root.resolve() / SHARED_DIR_NAME


def _effective_home(home: pathlib.Path | None = None) -> pathlib.Path:
    return (home or real_user_home()).resolve()


def _is_within(child: pathlib.Path, parent: pathlib.Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _has_symlink_component(path: pathlib.Path, stop_at: pathlib.Path | None = None) -> bool:
    """Return True if `path` or any ancestor down from `stop_at` (or root) is a symlink/junction."""
    cur = pathlib.Path(os.path.abspath(str(path)))
    stop = pathlib.Path(os.path.abspath(str(stop_at))) if stop_at is not None else None
    visited: set[str] = set()
    while True:
        s = str(cur)
        if s in visited:
            break
        visited.add(s)
        if is_symlink_or_junction(cur):
            return True
        if stop is not None and cur == stop:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


def _check_filename_forbidden(name: str, *, for_zip_member: bool = False) -> tuple[bool, str]:
    low = name.lower().strip()
    if not low:
        return True, "空文件名不允许访问。"
    suffix = pathlib.Path(low).suffix
    if suffix in FORBIDDEN_EXTENSIONS:
        return True, f"安全策略禁止读取或中转敏感后缀 `{suffix}`（{name}）。"
    # Catch compound extensions like `.sqlite-wal` or `.env.local`
    globs = FORBIDDEN_ZIP_MEMBER_GLOBS if for_zip_member else FORBIDDEN_NAME_GLOBS
    for pat in globs:
        if fnmatch.fnmatch(low, pat):
            return True, f"安全策略禁止读取或中转凭据/敏感文件 `{name}`。"
    return False, ""


def is_forbidden_path(
    target: pathlib.Path,
    *,
    state_root: pathlib.Path,
    home: pathlib.Path | None = None,
    check_filename: bool = True,
) -> tuple[bool, str]:
    """Check whether `target` violates any hardcoded security blocklist."""
    st = state_root.resolve()
    hm = _effective_home(home)
    try:
        resolved = target.resolve()
    except OSError:
        return True, f"无法解析路径：`{target}`。"

    # 1. Pure-Gemini's own private state root is ALWAYS strictly off-limits.
    if _is_within(resolved, st):
        return True, "安全死线：严禁访问 Pure-Gemini 私有状态目录（保护密钥箱与解锁确认码）。"

    # 2. Hardcoded sensitive home subtrees.
    for rel_parts in FORBIDDEN_HOME_SUBTREES:
        sub = (hm.joinpath(*rel_parts)).resolve()
        if _is_within(resolved, sub):
            return True, f"安全死线：禁止访问敏感系统/凭据目录 `~/{'/'.join(rel_parts)}`。"

    # 3. Sensitive directory names anywhere in path components.
    for part in resolved.parts:
        if part.lower() in FORBIDDEN_DIR_NAMES:
            return True, f"安全死线：路径包含受保护凭据目录 `{part}`。"

    # 4. Filename / extension blocklist.
    if check_filename:
        blocked, reason = _check_filename_forbidden(resolved.name, for_zip_member=False)
        if blocked:
            return True, reason

    return False, ""


def _is_too_broad_allow_dir(target: pathlib.Path, *, home: pathlib.Path | None = None) -> tuple[bool, str]:
    hm = _effective_home(home)
    resolved = target.resolve()
    # System roots or drive root
    if resolved == resolved.parent or str(resolved) in FORBIDDEN_SYSTEM_ROOTS:
        return True, f"不允许把系统根目录 `{resolved}` 加入白名单，请选择具体业务子目录。"
    for rel_parts in FORBIDDEN_BROAD_HOME_REL:
        broad = (hm.joinpath(*rel_parts) if rel_parts else hm).resolve()
        if resolved == broad:
            label = "~/" + "/".join(rel_parts) if rel_parts else "~"
            return True, f"不允许把宽泛目录 `{label}` 整体加入白名单，请选择具体子目录（如 `~/.gemini/antigravity` 或 `~/.claude/skills`）。"
    return False, ""


def _append_audit(state_root: pathlib.Path, op: str, target: str, ok: bool, detail: str = "") -> None:
    try:
        p = _audit_path(state_root)
        p.parent.mkdir(parents=True, exist_ok=True)
        if is_symlink_or_junction(p) or is_symlink_or_junction(p.parent):
            return
        entry = {
            "at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "op": op,
            "target": target,
            "ok": bool(ok),
            "detail": detail[:240],
        }
        line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(p, flags, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
        if not IS_WINDOWS:
            os.chmod(p, 0o600)
    except OSError:
        pass


def _redact_text(state_root: pathlib.Path, text: str) -> str:
    if not text:
        return text
    from .supervisor import redact_secrets

    vault_vals = list(load_project_secret_env(state_root).values())
    cleaned = redact_secrets(text)
    cleaned = scrub_exact_secrets(cleaned, extra_values=vault_vals)
    return cleaned


def _safe_open_regular_readonly(path: pathlib.Path) -> int:
    """Open an existing regular file strictly with O_NOFOLLOW and verify S_ISREG."""
    if is_symlink_or_junction(path):
        raise ValueError(f"SYMLINK_BLOCKED: 拒绝读取符号链接 `{path.name}`。")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"NOT_REGULAR_FILE: `{path.name}` 不是普通文件。")
        return fd
    except Exception:
        os.close(fd)
        raise


def _audit_zip_archive(zip_path: pathlib.Path) -> tuple[bool, str]:
    """Verify `.zip` archive contains no symlink entries, path traversals, zip bombs, or credential files."""
    if not zipfile.is_zipfile(zip_path):
        return False, f"INVALID_ZIP: `{zip_path.name}` 不是有效的 ZIP 压缩包。"
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_MEMBERS:
                return False, f"ZIP_LIMIT_EXCEEDED: 压缩包内文件过多（>{MAX_ZIP_MEMBERS}）。"
            total_uncompressed = 0
            for info in infos:
                raw_name = info.filename.replace("\\", "/")
                if raw_name.startswith("/") or ".." in pathlib.PurePosixPath(raw_name).parts:
                    return False, f"ZIP_TRAVERSAL_BLOCKED: 压缩包内含危险路径 `{info.filename}`。"
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    return False, f"ZIP_SYMLINK_BLOCKED: 压缩包内含符号链接 `{info.filename}`。"
                total_uncompressed += max(0, int(info.file_size))
                if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                    return False, "ZIP_BOMB_BLOCKED: 压缩包解压体积超过安全上限（500 MB）。"
                if not info.is_dir():
                    base = pathlib.PurePosixPath(raw_name).name
                    blocked, reason = _check_filename_forbidden(base, for_zip_member=True)
                    if blocked:
                        return False, f"ZIP_CREDENTIAL_BLOCKED: 压缩包内含敏感文件 `{info.filename}`（{reason}）。"
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        return False, f"ZIP_AUDIT_FAILED: 无法校验压缩包 `{zip_path.name}`（{exc}）。"
    return True, "OK"


# ---------------------------------------------------------------------------
# Human-only Allowlist Configuration (DesktopService / macOS UI / Host CLI)
# ---------------------------------------------------------------------------

def read_relay_config(state_root: pathlib.Path) -> dict:
    p = _config_path(state_root)
    raw = load_json_dict(p, {})
    if not isinstance(raw, dict):
        raw = {}
    raw_dirs = raw.get("allow_dirs")
    clean_dirs: list[str] = []
    if isinstance(raw_dirs, list):
        for item in raw_dirs:
            s = str(item or "").strip()
            if s and s not in clean_dirs:
                clean_dirs.append(s)
    return {
        "enabled": bool(raw.get("enabled", False)),
        "allow_dirs": clean_dirs[:MAX_ALLOW_DIRS],
        "updated_at": str(raw.get("updated_at") or ""),
    }


def _save_relay_config(state_root: pathlib.Path, cfg: dict) -> dict:
    p = _config_path(state_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    if is_symlink_or_junction(p.parent):
        raise ValueError(f"Refusing to write relay config into symlink dir: {p.parent}")
    out = {
        "enabled": bool(cfg.get("enabled", False)),
        "allow_dirs": list(cfg.get("allow_dirs") or [])[:MAX_ALLOW_DIRS],
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    atomic_write_json(p, out)
    try:
        if not IS_WINDOWS:
            os.chmod(p, 0o600)
    except OSError:
        pass
    return out


def set_read_relay_enabled(state_root: pathlib.Path, enabled: bool) -> dict:
    cfg = read_relay_config(state_root)
    cfg["enabled"] = bool(enabled)
    saved = _save_relay_config(state_root, cfg)
    _append_audit(state_root, "config_toggle", f"enabled={saved['enabled']}", True)
    return saved


def add_read_relay_dir(
    state_root: pathlib.Path,
    folder: pathlib.Path,
    *,
    home: pathlib.Path | None = None,
) -> dict:
    raw_p = pathlib.Path(os.path.expanduser(str(folder)))
    if not raw_p.is_absolute():
        return {"ok": False, "message": "白名单目录必须是绝对路径。"}
    if not raw_p.exists() or not raw_p.is_dir():
        return {"ok": False, "message": f"目录不存在：{raw_p}"}
    if is_symlink_or_junction(raw_p):
        return {"ok": False, "message": f"不允许把符号链接目录加入白名单：{raw_p}"}
    resolved = raw_p.resolve()

    broad, broad_msg = _is_too_broad_allow_dir(resolved, home=home)
    if broad:
        return {"ok": False, "message": broad_msg}
    forb, forb_msg = is_forbidden_path(resolved, state_root=state_root, home=home, check_filename=False)
    if forb:
        return {"ok": False, "message": forb_msg}

    cfg = read_relay_config(state_root)
    s = str(resolved)
    if s not in cfg["allow_dirs"]:
        if len(cfg["allow_dirs"]) >= MAX_ALLOW_DIRS:
            return {"ok": False, "message": f"白名单目录已达上限（{MAX_ALLOW_DIRS} 个），请先移除不需要的目录。"}
        cfg["allow_dirs"].append(s)
    saved = _save_relay_config(state_root, cfg)
    _append_audit(state_root, "config_add_dir", s, True)
    return {"ok": True, "added": s, "config": saved, "message": f"已将只读白名单目录加入配置：{resolved.name}"}


def remove_read_relay_dir(state_root: pathlib.Path, folder: str) -> dict:
    target_raw = str(folder or "").strip()
    if not target_raw:
        return {"ok": False, "message": "请指定要移除的白名单目录。"}
    target_norm = str(pathlib.Path(os.path.expanduser(target_raw)).resolve()) if os.path.exists(os.path.expanduser(target_raw)) else target_raw
    cfg = read_relay_config(state_root)
    before = len(cfg["allow_dirs"])
    cfg["allow_dirs"] = [d for d in cfg["allow_dirs"] if d != target_raw and d != target_norm]
    removed = len(cfg["allow_dirs"]) < before
    saved = _save_relay_config(state_root, cfg)
    _append_audit(state_root, "config_remove_dir", target_raw, removed)
    return {
        "ok": True,
        "removed": removed,
        "config": saved,
        "message": f"已从白名单移除：{pathlib.Path(target_raw).name}" if removed else f"白名单中未找到：{target_raw}",
    }


# ---------------------------------------------------------------------------
# Track 1: Temporary `_shared/<YYYYMMDD_HHMMSS_xxxx>/` Staging & 24h Cleanup
# ---------------------------------------------------------------------------

def prune_expired_shared(
    ws_root: pathlib.Path,
    *,
    ttl_seconds: float = SHARED_TTL_SECONDS,
    now_ts: float | None = None,
) -> dict:
    """Delete timestamped `_shared/<YYYYMMDD_HHMMSS_xxxx>` batch folders older than 24h."""
    sroot = _shared_root(ws_root)
    if not sroot.is_dir() or is_symlink_or_junction(sroot):
        return {"pruned_count": 0, "remaining_batches": 0}
    now = time.time() if now_ts is None else float(now_ts)
    pruned = 0
    remaining = 0
    try:
        for entry in sorted(sroot.iterdir()):
            if not SHARED_BATCH_RE.match(entry.name):
                continue
            if is_symlink_or_junction(entry):
                try:
                    entry.unlink()
                    pruned += 1
                except OSError:
                    pass
                continue
            try:
                age = now - entry.stat().st_mtime
            except OSError:
                continue
            if age >= ttl_seconds:
                try:
                    rmtree_robust(entry)
                    pruned += 1
                except OSError:
                    remaining += 1
            else:
                remaining += 1
    except OSError:
        pass
    return {"pruned_count": pruned, "remaining_batches": remaining}


def list_shared_batches(ws_root: pathlib.Path) -> dict:
    sroot = _shared_root(ws_root)
    if not sroot.is_dir() or is_symlink_or_junction(sroot):
        return {"shared_root": str(sroot), "batch_count": 0, "total_bytes": 0, "batches": []}
    batches: list[dict] = []
    total_bytes = 0
    try:
        for entry in sorted(sroot.iterdir(), reverse=True):
            if not SHARED_BATCH_RE.match(entry.name) or not entry.is_dir() or is_symlink_or_junction(entry):
                continue
            b_bytes = 0
            files: list[str] = []
            for root_d, _dirs, fnames in os.walk(entry, followlinks=False):
                for fn in fnames:
                    fp = pathlib.Path(root_d) / fn
                    if is_symlink_or_junction(fp):
                        continue
                    try:
                        b_bytes += fp.stat().st_size
                    except OSError:
                        pass
                    if len(files) < 5:
                        files.append(fn)
            total_bytes += b_bytes
            batches.append({"batch": entry.name, "bytes": b_bytes, "sample_files": files})
    except OSError:
        pass
    return {
        "shared_root": str(sroot),
        "batch_count": len(batches),
        "total_bytes": total_bytes,
        "batches": batches[:20],
    }


def clear_shared_dir(ws_root: pathlib.Path) -> dict:
    sroot = _shared_root(ws_root)
    if not sroot.is_dir() or is_symlink_or_junction(sroot):
        return {"ok": True, "removed_count": 0, "message": "临时共享区 `_shared` 当前为空。"}
    removed = 0
    for entry in list(sroot.iterdir()):
        if not SHARED_BATCH_RE.match(entry.name):
            continue
        try:
            if entry.is_dir() and not is_symlink_or_junction(entry):
                rmtree_robust(entry)
            else:
                entry.unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass
    return {
        "ok": True,
        "removed_count": removed,
        "message": f"已清空临时共享区 `_shared`（移除 {removed} 个批次）。" if removed else "临时共享区 `_shared` 当前为空。",
    }


def _create_batch_dir(ws_root: pathlib.Path) -> pathlib.Path:
    sroot = _shared_root(ws_root)
    if sroot.exists() and is_symlink_or_junction(sroot):
        raise ValueError("SECURITY_REJECTED: `~/ag-workspaces/_shared` 不得为符号链接。")
    sroot.mkdir(parents=True, exist_ok=True)
    batch_name = f"{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(2)}"
    bdir = sroot / batch_name
    bdir.mkdir(parents=True, exist_ok=False)
    return bdir


def _safe_copy_single_file(src: pathlib.Path, dst: pathlib.Path, max_bytes: int) -> int:
    fd = _safe_open_regular_readonly(src)
    total = 0
    try:
        st = os.fstat(fd)
        if st.st_size > max_bytes:
            raise ValueError(f"FILE_TOO_LARGE: `{src.name}` 超过单次共享上限（{max_bytes // (1024 * 1024)} MB）。")
        tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}"
        with os.fdopen(fd, "rb") as rf:
            fd = -1
            with tmp.open("wb") as wf:
                while True:
                    chunk = rf.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"FILE_TOO_LARGE: `{src.name}` 超过单次共享上限。")
                    wf.write(chunk)
        os.replace(tmp, dst)
        return total
    finally:
        if fd >= 0:
            os.close(fd)


def share_path_to_workspace(
    ws_root: pathlib.Path,
    state_root: pathlib.Path,
    source: pathlib.Path,
    *,
    home: pathlib.Path | None = None,
    max_bytes: int = MAX_HUMAN_SHARE_BYTES,
) -> dict:
    """Track 1: Copy a human-selected file or folder read-only into `~/ag-workspaces/_shared/<batch>/`."""
    prune_expired_shared(ws_root)
    src = pathlib.Path(os.path.expanduser(str(source)))
    if not src.exists():
        return {"ok": False, "message": f"所选文件或目录不存在：{src}"}
    if is_symlink_or_junction(src):
        return {"ok": False, "message": f"拒绝共享符号链接：{src.name}"}

    forb, reason = is_forbidden_path(
        src, state_root=state_root, home=home, check_filename=src.is_file()
    )
    if forb:
        return {"ok": False, "message": reason}

    try:
        bdir = _create_batch_dir(ws_root)
    except (OSError, ValueError) as exc:
        return {"ok": False, "message": str(exc)}

    dst = bdir / src.name
    copied_bytes = 0
    skipped_sensitive: list[str] = []
    try:
        if src.is_file():
            copied_bytes = _safe_copy_single_file(src, dst, max_bytes=max_bytes)
        elif src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
            for cur_root, dirs, files in os.walk(src, followlinks=False):
                cur_p = pathlib.Path(cur_root)
                rel_dir = cur_p.relative_to(src)
                # Prune symlinked or forbidden subdirs in-place
                kept_dirs: list[str] = []
                for dname in dirs:
                    dp = cur_p / dname
                    if is_symlink_or_junction(dp):
                        continue
                    d_forb, _ = is_forbidden_path(dp, state_root=state_root, home=home, check_filename=False)
                    if d_forb:
                        skipped_sensitive.append(str(rel_dir / dname))
                        continue
                    kept_dirs.append(dname)
                dirs[:] = kept_dirs
                out_dir = dst / rel_dir
                out_dir.mkdir(parents=True, exist_ok=True)
                for fname in files:
                    fp = cur_p / fname
                    if is_symlink_or_junction(fp):
                        continue
                    f_forb, _ = is_forbidden_path(fp, state_root=state_root, home=home, check_filename=True)
                    if f_forb:
                        skipped_sensitive.append(str(rel_dir / fname))
                        continue
                    copied_bytes += _safe_copy_single_file(
                        fp, out_dir / fname, max_bytes=max(1, max_bytes - copied_bytes)
                    )
        else:
            rmtree_robust(bdir)
            return {"ok": False, "message": f"不支持共享特殊文件类型：{src.name}"}
    except Exception as exc:
        rmtree_robust(bdir)
        return {"ok": False, "message": f"共享拷贝失败：{exc}"}

    rel_path = f"{SHARED_DIR_NAME}/{bdir.name}/{src.name}"
    skip_note = f"（已自动跳过 {len(skipped_sensitive)} 个敏感/凭据文件）" if skipped_sensitive else ""
    details = (
        f"我已通过 Pure-Gemini 临时共享了只读副本到 Connected Folders：\n"
        f"- 相对路径：`{rel_path}`\n"
        f"- 完整路径：`{dst}`\n"
        f"- 提示：该临时副本将在 24 小时后自动清理（你也可以随时从菜单栏一键清空）。请直接读取查看。"
    )
    _append_audit(state_root, "human_share", str(src), True, f"-> {rel_path} ({copied_bytes} B)")
    return {
        "ok": True,
        "batch": bdir.name,
        "staged_path": str(dst),
        "rel_path": rel_path,
        "bytes": copied_bytes,
        "skipped_sensitive": skipped_sensitive[:20],
        "details": details,
        "message": f"已临时共享「{src.name}」到 `_shared/{bdir.name}/`{skip_note}，路径说明已复制。",
    }


# ---------------------------------------------------------------------------
# Track 2: Explicit Allowlist Read-Only Relay (for GlobalSupervisor & MCP)
# ---------------------------------------------------------------------------

def _resolve_allowlisted_target(
    state_root: pathlib.Path,
    path_str: str,
    *,
    home: pathlib.Path | None = None,
    check_filename: bool = True,
) -> tuple[pathlib.Path | None, pathlib.Path | None, str]:
    """
    Validate that `read_relay` is enabled, `path_str` resolves inside a configured allowlist dir
    with zero symlink components, and does not trip any hardcoded security blocklist.
    """
    cfg = read_relay_config(state_root)
    if not cfg["enabled"]:
        return None, None, (
            "READ_RELAY_DISABLED: 白名单只读中转默认关闭。"
            "请用户在菜单栏「🛠️ 工具与安全 → 📎 临时共享与白名单中转」启用并添加指定白名单目录，"
            "或直接点「📎 临时共享文件/目录给 Gemini…」单次投递。"
        )
    if not cfg["allow_dirs"]:
        return None, None, (
            "READ_RELAY_EMPTY_ALLOWLIST: 当前尚未配置任何白名单目录。"
            "请用户在菜单栏「📎 临时共享与白名单中转 → 📂 添加白名单只读目录…」选择要放行的目录。"
        )
    raw = str(path_str or "").strip()
    if not raw:
        return None, None, "INVALID_PATH: 请提供要读取的绝对路径或 `~/...` 路径。"

    expanded = pathlib.Path(os.path.expanduser(raw))
    if not expanded.is_absolute():
        return None, None, "INVALID_PATH: 仅支持绝对路径或 `~/...` 路径。"

    matched_root: pathlib.Path | None = None
    rel_parts: tuple[str, ...] | None = None
    for allowed_str in cfg["allow_dirs"]:
        aroot = pathlib.Path(allowed_str)
        if not aroot.exists() or not aroot.is_dir() or is_symlink_or_junction(aroot):
            continue
        aroot_res = aroot.resolve()
        # Re-verify allowlist root itself against hardcoded boundaries (defense in depth)
        broad, _ = _is_too_broad_allow_dir(aroot_res, home=home)
        forb_root, _ = is_forbidden_path(aroot_res, state_root=state_root, home=home, check_filename=False)
        if broad or forb_root:
            continue
        # Match against either the resolved root or unresolved allow_dir string (handles macOS /var -> /private/var)
        abs_exp = pathlib.Path(os.path.abspath(str(expanded)))
        matched_rel: pathlib.Path | None = None
        for prefix in (aroot_res, pathlib.Path(os.path.abspath(str(aroot)))):
            try:
                matched_rel = abs_exp.relative_to(prefix)
                break
            except ValueError:
                continue
        if matched_rel is None:
            # Also handle when expanded uses /var/folders while aroot_res uses /private/var/folders
            try:
                abs_parent_res = abs_exp.parent.resolve()
                if _is_within(abs_parent_res, aroot_res) and not is_symlink_or_junction(abs_exp):
                    matched_rel = (abs_parent_res / abs_exp.name).relative_to(aroot_res)
            except OSError:
                matched_rel = None
        if matched_rel is not None:
            matched_root = aroot_res
            rel_parts = matched_rel.parts
            break

    if matched_root is None or rel_parts is None:
        return None, None, (
            f"READ_RELAY_OUT_OF_ALLOWLIST: `{raw}` 不在用户已放行的白名单目录内。"
            "请提示用户在菜单栏「📎 临时共享与白名单中转」添加该目录或使用一次性临时共享。"
        )

    # Walk down from matched_root component-by-component to guarantee zero symlinks/junctions inside allow_dir.
    cur = matched_root
    for part in rel_parts:
        cur = cur / part
        if is_symlink_or_junction(cur):
            return None, None, f"SYMLINK_BLOCKED: 拒绝穿越符号链接或挂载点 `{raw}`。"

    if not cur.exists():
        return None, None, f"NOT_FOUND: 路径不存在 `{raw}`。"

    target_res = cur.resolve()
    if not _is_within(target_res, matched_root):
        return None, None, f"READ_RELAY_OUT_OF_ALLOWLIST: `{raw}` 越界逃逸白名单目录。"

    forb, reason = is_forbidden_path(
        target_res, state_root=state_root, home=home, check_filename=check_filename
    )
    if forb:
        return None, None, f"READ_RELAY_BLOCKED: {reason}"

    return target_res, matched_root, ""


def relay_status(ws_root: pathlib.Path, state_root: pathlib.Path) -> dict:
    cfg = read_relay_config(state_root)
    shared = list_shared_batches(ws_root)
    return {
        "ok": True,
        "enabled": cfg["enabled"],
        "allow_dirs": cfg["allow_dirs"],
        "allow_count": len(cfg["allow_dirs"]),
        "safe_stage_exts": sorted(SAFE_RELAY_STAGE_EXTS),
        "max_read_text_bytes": MAX_READ_TEXT_BYTES,
        "max_stage_bytes": MAX_RELAY_STAGE_BYTES,
        "shared": shared,
    }


def relay_list(
    ws_root: pathlib.Path,
    state_root: pathlib.Path,
    path_str: str,
    *,
    home: pathlib.Path | None = None,
) -> dict:
    target, _root, err = _resolve_allowlisted_target(
        state_root, path_str, home=home, check_filename=False
    )
    if err or target is None:
        _append_audit(state_root, "relay_list", str(path_str), False, err)
        return {"ok": False, "message": err}
    if not target.is_dir():
        return {"ok": False, "message": f"NOT_A_DIRECTORY: `{target}` 不是目录。"}

    entries: list[dict] = []
    skipped = 0
    try:
        for child in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            if is_symlink_or_junction(child):
                skipped += 1
                continue
            forb, _ = is_forbidden_path(
                child, state_root=state_root, home=home, check_filename=child.is_file()
            )
            if forb:
                skipped += 1
                continue
            if len(entries) >= MAX_LIST_ENTRIES:
                break
            is_dir = child.is_dir()
            size = 0
            if not is_dir:
                try:
                    size = child.stat().st_size
                except OSError:
                    pass
            entries.append({
                "name": child.name,
                "path": str(child),
                "kind": "dir" if is_dir else "file",
                "size": size,
                "stageable": (not is_dir) and (child.suffix.lower() in SAFE_RELAY_STAGE_EXTS),
            })
    except OSError as exc:
        _append_audit(state_root, "relay_list", str(target), False, str(exc))
        return {"ok": False, "message": f"无法列举目录 `{target}`：{exc}"}

    _append_audit(state_root, "relay_list", str(target), True, f"{len(entries)} entries, {skipped} skipped")
    return {
        "ok": True,
        "badge": "[READ_RELAY_OK]",
        "path": str(target),
        "count": len(entries),
        "skipped_protected": skipped,
        "entries": entries,
    }


def relay_read_text(
    ws_root: pathlib.Path,
    state_root: pathlib.Path,
    path_str: str,
    *,
    offset_bytes: int = 0,
    tail_lines: int = 0,
    home: pathlib.Path | None = None,
) -> dict:
    target, _root, err = _resolve_allowlisted_target(
        state_root, path_str, home=home, check_filename=True
    )
    if err or target is None:
        _append_audit(state_root, "relay_read_text", str(path_str), False, err)
        return {"ok": False, "message": err}
    if not target.is_file():
        return {"ok": False, "message": f"NOT_A_FILE: `{target}` 不是普通文件。"}

    try:
        fd = _safe_open_regular_readonly(target)
        try:
            st = os.fstat(fd)
            total_size = st.st_size
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                if tail_lines > 0:
                    start_pos = max(0, total_size - MAX_READ_TEXT_BYTES)
                    fh.seek(start_pos)
                    raw_bytes = fh.read(MAX_READ_TEXT_BYTES)
                    truncated = start_pos > 0
                else:
                    start_pos = max(0, int(offset_bytes or 0))
                    fh.seek(start_pos)
                    raw_bytes = fh.read(MAX_READ_TEXT_BYTES + 1)
                    truncated = len(raw_bytes) > MAX_READ_TEXT_BYTES
                    raw_bytes = raw_bytes[:MAX_READ_TEXT_BYTES]
        finally:
            if fd >= 0:
                os.close(fd)
    except (OSError, ValueError) as exc:
        _append_audit(state_root, "relay_read_text", str(target), False, str(exc))
        return {"ok": False, "message": f"读取失败：{exc}"}

    if b"\x00" in raw_bytes[:4096]:
        ext = target.suffix.lower()
        hint = (
            f"该文件为二进制格式，可改用 `op: \"stage\"` 单向拷贝到 `_shared/` 查看。"
            if ext in SAFE_RELAY_STAGE_EXTS
            else "该文件为二进制格式，不支持文本直读。"
        )
        _append_audit(state_root, "relay_read_text", str(target), False, "binary_file")
        return {"ok": False, "message": f"BINARY_FILE: {hint}"}

    text = raw_bytes.decode("utf-8", errors="replace")
    if tail_lines > 0:
        lines = text.splitlines()
        text = "\n".join(lines[-min(int(tail_lines), 2000):])
    redacted = _redact_text(state_root, text)
    _append_audit(state_root, "relay_read_text", str(target), True, f"{len(raw_bytes)} B")
    return {
        "ok": True,
        "badge": "[READ_RELAY_OK]",
        "path": str(target),
        "size_bytes": total_size,
        "bytes_returned": len(raw_bytes),
        "truncated": truncated,
        "content": redacted,
    }


def relay_stage_file(
    ws_root: pathlib.Path,
    state_root: pathlib.Path,
    path_str: str,
    *,
    home: pathlib.Path | None = None,
) -> dict:
    """Track 2: One-way read-only copy of a safe-extension file from an allowlisted dir into `_shared/<batch>/`."""
    prune_expired_shared(ws_root)
    target, _root, err = _resolve_allowlisted_target(
        state_root, path_str, home=home, check_filename=True
    )
    if err or target is None:
        _append_audit(state_root, "relay_stage", str(path_str), False, err)
        return {"ok": False, "message": err}
    if not target.is_file():
        return {"ok": False, "message": f"NOT_A_FILE: 仅支持拷贝单个安全后缀文件（`{target.name}` 不是普通文件）。"}

    ext = target.suffix.lower()
    if ext not in SAFE_RELAY_STAGE_EXTS:
        msg = (
            f"RELAY_STAGE_EXT_BLOCKED: 白名单单向拷贝仅允许安全后缀 "
            f"`{', '.join(sorted(SAFE_RELAY_STAGE_EXTS))}`，已拦截 `{target.name}`。"
            "普通文本/代码/配置请改用 `op: \"read_text\"`（自动脱敏）。"
        )
        _append_audit(state_root, "relay_stage", str(target), False, msg)
        return {"ok": False, "message": msg}

    try:
        st_size = target.stat().st_size
    except OSError as exc:
        return {"ok": False, "message": f"无法读取文件大小：{exc}"}
    if st_size > MAX_RELAY_STAGE_BYTES:
        msg = f"FILE_TOO_LARGE: `{target.name}` 超过白名单单向拷贝上限（{MAX_RELAY_STAGE_BYTES // (1024 * 1024)} MB）。"
        _append_audit(state_root, "relay_stage", str(target), False, msg)
        return {"ok": False, "message": msg}

    if ext == ".zip":
        ok_zip, zip_err = _audit_zip_archive(target)
        if not ok_zip:
            _append_audit(state_root, "relay_stage", str(target), False, zip_err)
            return {"ok": False, "message": zip_err}

    try:
        bdir = _create_batch_dir(ws_root)
    except (OSError, ValueError) as exc:
        return {"ok": False, "message": str(exc)}

    dst = bdir / target.name
    try:
        if ext in TEXT_STAGE_REDACT_EXTS and st_size <= 4 * 1024 * 1024:
            # Redact text docs even when staged into _shared/ so DLP never triggers
            fd = _safe_open_regular_readonly(target)
            try:
                with os.fdopen(fd, "rb") as fh:
                    fd = -1
                    raw = fh.read(4 * 1024 * 1024 + 1)
            finally:
                if fd >= 0:
                    os.close(fd)
            cleaned = _redact_text(state_root, raw.decode("utf-8", errors="replace")).encode("utf-8")
            atomic_write_bytes(dst, cleaned, mode=0o644)
            copied = len(cleaned)
        else:
            copied = _safe_copy_single_file(target, dst, max_bytes=MAX_RELAY_STAGE_BYTES)
    except Exception as exc:
        rmtree_robust(bdir)
        _append_audit(state_root, "relay_stage", str(target), False, str(exc))
        return {"ok": False, "message": f"单向拷贝失败：{exc}"}

    rel_path = f"{SHARED_DIR_NAME}/{bdir.name}/{target.name}"
    _append_audit(state_root, "relay_stage", str(target), True, f"-> {rel_path} ({copied} B)")
    return {
        "ok": True,
        "badge": "[RELAY_STAGED]",
        "source": str(target),
        "batch": bdir.name,
        "staged_path": str(dst),
        "rel_path": rel_path,
        "bytes": copied,
        "expires_hours": 24,
        "message": (
            f"[RELAY_STAGED] 已安全单向拷贝 `{target.name}` 到 Connected Folders：`{rel_path}`"
            "（24 小时后自动清理）。"
        ),
    }
