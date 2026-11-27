"""Fast Git index OID hashing, git merge-tree preflight, and zero-symlink hermetic snapshot ops."""
from __future__ import annotations

import collections
import hashlib
import io
import json
import os
import pathlib
import queue
import re
import shlex
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid

from .platform_compat import (
    IS_WINDOWS,
    hidden_subprocess_kwargs,
    is_symlink_or_junction,
    kill_process_tree,
    lock_file,
    real_user_home,
    rmtree_robust,
    safe_chmod,
    safe_replace,
    trusted_system_bin_dirs,
    unlock_file,
)

EPHEMERAL_CACHE_DIRS = {
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "node_modules", ".next", ".turbo", ".cache", ".venv", "venv",
    "target", "dist", "build", ".tox", ".nox", "vendor",
}
EPHEMERAL_CACHE_SUFFIXES = {".pyc", ".pyo"}
DEFAULT_LOCKFILES = {
    "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "bun.lock",
    "pyproject.toml", "poetry.lock", "uv.lock", "Pipfile", "Pipfile.lock",
    "requirements.txt", "requirements-dev.txt", "setup.py", "setup.cfg",
    "Cargo.toml", "Cargo.lock", "go.mod", "go.sum", "Gemfile", "Gemfile.lock", "composer.json", "composer.lock",
}
MAX_LINE_CHARS = 4096
MAX_EXCERPT_BYTES = 14000


def expand_user_path(raw: str) -> pathlib.Path:
    home = real_user_home()
    if raw == "~":
        return home
    if raw.startswith("~/") or (IS_WINDOWS and raw.startswith("~\\")):
        return (home / raw[2:]).resolve()
    return pathlib.Path(raw).expanduser().resolve()


def standard_tool_paths() -> list[str]:
    home = real_user_home()
    if IS_WINDOWS:
        candidates = list(trusted_system_bin_dirs()) + [
            home / ".local" / "bin",
            home / ".cargo" / "bin",
        ]
    else:
        candidates = [
            pathlib.Path("/opt/homebrew/bin"),
            pathlib.Path("/opt/homebrew/sbin"),
            pathlib.Path("/usr/local/bin"),
            home / ".local" / "bin",
            home / ".cargo" / "bin",
        ]
    return [str(p) for p in candidates if p.is_dir()]


def host_breakout_env(extra_bins: list[pathlib.Path] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_LITERAL_PATHSPECS"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    front = [str(b) for b in (extra_bins or []) if b.is_dir()]
    existing = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    fallback = standard_tool_paths()
    seen: set[str] = set()
    merged: list[str] = []
    for p in front + existing + fallback:
        if p not in seen:
            seen.add(p)
            merged.append(p)
    env["PATH"] = os.pathsep.join(merged)
    return env


def _path_touches_any(raw_entry: str, roots: list[pathlib.Path]) -> bool:
    if not raw_entry or not raw_entry.strip():
        return False
    s = raw_entry.strip()
    for root in roots:
        try:
            lex = pathlib.Path(os.path.abspath(s))
            if lex == root or root in lex.parents:
                return True
        except OSError:
            pass
        try:
            res = pathlib.Path(s).resolve()
            if res == root or root in res.parents:
                return True
        except OSError:
            pass
    return False


def sanitized_snapshot_env(
    forbidden_roots: list[pathlib.Path],
    extra_bins: list[pathlib.Path] | None = None,
) -> dict[str, str]:
    env = host_breakout_env(extra_bins)
    for var in ("PYTHONPATH", "MYPYPATH", "NODE_PATH"):
        if var in env:
            kept = [p for p in env[var].split(os.pathsep) if p and not _path_touches_any(p, forbidden_roots)]
            if kept:
                env[var] = os.pathsep.join(kept)
            else:
                env.pop(var, None)
    if "VIRTUAL_ENV" in env and _path_touches_any(env["VIRTUAL_ENV"], forbidden_roots):
        env.pop("VIRTUAL_ENV", None)
    raw_paths = [p for p in env.get("PATH", "").split(os.pathsep) if p and not _path_touches_any(p, forbidden_roots)]
    prepended = [str(b) for b in (extra_bins or []) if b.is_dir()]
    env["PATH"] = os.pathsep.join(prepended + [p for p in raw_paths if p not in prepended])
    return env


def assert_dirs_disjoint(a: pathlib.Path, a_name: str, b: pathlib.Path, b_name: str) -> None:
    if a == b or a in b.parents or b in a.parents:
        raise ValueError(f"Directory isolation violation: {a_name} ({a}) and {b_name} ({b}) must not overlap or nest!")


def validate_layout_dirs(
    worktree: pathlib.Path,
    ctl: pathlib.Path,
    state: pathlib.Path,
    main_repo: pathlib.Path | None = None,
    workspaces_root: pathlib.Path | None = None,
) -> None:
    assert_dirs_disjoint(worktree, "--repo/--worktree", ctl, "--ctl/--bridge")
    assert_dirs_disjoint(worktree, "--repo/--worktree", state, "--state")
    assert_dirs_disjoint(ctl, "--ctl/--bridge", state, "--state")
    if workspaces_root is not None:
        assert_dirs_disjoint(workspaces_root, "--workspaces-root", state, "--state")
    if main_repo is not None and main_repo != worktree:
        assert_dirs_disjoint(main_repo, "--main-repo", worktree, "worktree")
        assert_dirs_disjoint(main_repo, "--main-repo", ctl, "ctl")
        assert_dirs_disjoint(main_repo, "--main-repo", state, "--state")
        if workspaces_root is not None:
            assert_dirs_disjoint(main_repo, "--main-repo", workspaces_root, "--workspaces-root")


def sh_git(args: list[str], cwd: pathlib.Path, timeout: int = 120) -> tuple[int, str]:
    try:
        env = host_breakout_env()
        if args and args[0] in {"status", "diff", "rev-parse", "log", "ls-files", "show", "merge-tree", "cat-file"}:
            env["GIT_OPTIONAL_LOCKS"] = "0"
        p = subprocess.run(
            ["git"] + args,
            cwd=str(cwd),
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout,
            **hidden_subprocess_kwargs(),
        )
        # Preserve leading whitespace on line 1 (critical for `git status --porcelain` column-0 status codes).
        return p.returncode, (p.stdout + ("\n" + p.stderr if p.stderr else "")).rstrip("\r\n")
    except subprocess.TimeoutExpired:
        return 124, f"git command timed out after {timeout}s"


def parse_porcelain_z(cwd: pathlib.Path, untracked_all: bool = True) -> list[tuple[str, str, str | None]]:
    """
    Lossless binary parser for `git --no-optional-locks status --porcelain=v1 -z`.
    Returns list of `(xy_status, rel_path, orig_path_if_renamed_or_copied)`.
    Never strips leading spaces, corrupts paths containing spaces/quotes/UTF-8,
    or rewrites `.git/index` (preventing kqueue self-trigger spin loops).
    """
    cmd = ["git", "--no-optional-locks", "status", "--porcelain=v1", "-z"]
    if untracked_all:
        cmd.append("-uall")
    env = host_breakout_env()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    p = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, timeout=60, **hidden_subprocess_kwargs())
    if p.returncode != 0:
        return []
    tokens = p.stdout.split(b"\0")
    records: list[tuple[str, str, str | None]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok:
            i += 1
            continue
        entry = tok.decode("utf-8", errors="surrogateescape")
        if len(entry) < 4:
            i += 1
            continue
        xy = entry[:2]
        rel_path = entry[3:]
        orig_path: str | None = None
        if xy[0] in {"R", "C"} and (i + 1) < len(tokens) and tokens[i + 1]:
            orig_path = tokens[i + 1].decode("utf-8", errors="surrogateescape")
            i += 1
        records.append((xy, rel_path, orig_path))
        i += 1
    return records


def list_untracked_files_z(cwd: pathlib.Path) -> list[str]:
    """Lossless NUL-delimited untracked file listing (`git ls-files -z --others --exclude-standard`); never calls `.strip()`."""
    p = subprocess.run(
        ["git", "ls-files", "-z", "--others", "--exclude-standard"],
        cwd=str(cwd),
        env=host_breakout_env(),
        capture_output=True,
        timeout=60,
        **hidden_subprocess_kwargs(),
    )
    if p.returncode != 0:
        return []
    return [tok.decode("utf-8", errors="surrogateescape") for tok in p.stdout.split(b"\0") if tok]


def list_tracked_files_z(cwd: pathlib.Path) -> set[str]:
    """Lossless NUL-delimited tracked index file set (`git ls-files -z --cached`)."""
    p = subprocess.run(
        ["git", "ls-files", "-z", "--cached"],
        cwd=str(cwd),
        env=host_breakout_env(),
        capture_output=True,
        timeout=60,
        **hidden_subprocess_kwargs(),
    )
    if p.returncode != 0:
        return set()
    return {tok.decode("utf-8", errors="surrogateescape") for tok in p.stdout.split(b"\0") if tok}


def list_staged_files_z(cwd: pathlib.Path) -> list[str]:
    """Lossless NUL-delimited staged file listing (`git diff --cached --name-only -z`)."""
    p = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "-z"],
        cwd=str(cwd),
        env=host_breakout_env(),
        capture_output=True,
        timeout=60,
        **hidden_subprocess_kwargs(),
    )
    if p.returncode != 0:
        return []
    return sorted(tok.decode("utf-8", errors="surrogateescape") for tok in p.stdout.split(b"\0") if tok)


def bytes_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


def stream_file_hash(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()[:32]


def canonical_payload_hash(payload: dict) -> str:
    return bytes_hash(json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))


def receipt_matches_request(receipt: dict, request: dict) -> bool:
    """A private receipt must describe the exact request sent through the writable mailbox."""
    return (
        receipt.get("req_id") == request.get("request_id")
        and receipt.get("action") == str(request.get("action", "unknown"))
        and receipt.get("payload_hash") == canonical_payload_hash(request)
        and isinstance(receipt.get("rc"), int)
        and isinstance(receipt.get("body"), str)
    )


def atomic_write_bytes(dest: pathlib.Path, data: bytes, mode: int | None = 0o644) -> None:
    if is_symlink_or_junction(dest) or is_symlink_or_junction(dest.parent):
        raise ValueError(f"CTL_SYMLINK_FORBIDDEN: Refusing atomic write through symlink target `{dest}`.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if is_symlink_or_junction(dest) or is_symlink_or_junction(dest.parent):
        raise ValueError(f"CTL_SYMLINK_FORBIDDEN: Refusing atomic write through symlink target `{dest}`.")
    fd, tmp_str = tempfile.mkstemp(prefix=".agv4_tmp_", dir=str(dest.parent))
    tmp_path = pathlib.Path(tmp_str)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            safe_chmod(tmp_path, mode)
        if is_symlink_or_junction(dest) or is_symlink_or_junction(dest.parent):
            raise ValueError(f"CTL_SYMLINK_FORBIDDEN: Symlink appeared before replace at `{dest}`.")
        safe_replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_json(dest: pathlib.Path, obj: dict, mode: int = 0o600) -> None:
    atomic_write_bytes(dest, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mode=mode)


def ensure_safe_ctl_path(ctl_root: pathlib.Path, target: pathlib.Path) -> pathlib.Path:
    """
    Tier-2 `<slot>/ctl/` symlink write-through & read containment:
    Verifies `ctl_root` itself is not a symlink, every intermediate directory and leaf inside
    `ctl_root` is non-symlink, and the resolved destination stays strictly under `ctl_root.resolve()`.
    """
    if is_symlink_or_junction(ctl_root):
        raise ValueError(f"CTL_SYMLINK_FORBIDDEN: Control root `{ctl_root}` must not be a symlink.")
    root_res = ctl_root.resolve()
    rel_parts: tuple[str, ...] | None = None
    for cand_base in (ctl_root, root_res):
        try:
            rel = target.relative_to(cand_base)
            rel_parts = rel.parts
            break
        except ValueError:
            continue
    if rel_parts is None or ".." in rel_parts:
        raise ValueError(f"CTL_SYMLINK_FORBIDDEN: Path `{target}` is outside control directory `{ctl_root}`.")

    curr = ctl_root
    for part in rel_parts:
        curr = curr / part
        if is_symlink_or_junction(curr):
            raise ValueError(f"CTL_SYMLINK_FORBIDDEN: Symlink `{curr}` inside control directory `{ctl_root}` is forbidden.")

    resolved = curr.resolve(strict=False)
    if rel_parts:
        if resolved == root_res or root_res not in resolved.parents:
            raise ValueError(f"CTL_SYMLINK_FORBIDDEN: `{target}` resolves outside `{root_res}` (`{resolved}`).")
    elif resolved != root_res:
        raise ValueError(f"CTL_SYMLINK_FORBIDDEN: `{target}` does not resolve to `{root_res}`.")
    return curr


def safe_ctl_write_bytes(
    ctl_root: pathlib.Path,
    dest: pathlib.Path,
    data: bytes,
    mode: int | None = 0o644,
) -> pathlib.Path:
    safe_dest = ensure_safe_ctl_path(ctl_root, dest)
    safe_dest.parent.mkdir(parents=True, exist_ok=True)
    safe_dest = ensure_safe_ctl_path(ctl_root, dest)
    atomic_write_bytes(safe_dest, data, mode=mode)
    return safe_dest


def safe_ctl_write_json(
    ctl_root: pathlib.Path,
    dest: pathlib.Path,
    obj: dict,
    mode: int = 0o644,
) -> pathlib.Path:
    return safe_ctl_write_bytes(
        ctl_root,
        dest,
        (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        mode=mode,
    )


def load_json_dict(path: pathlib.Path, default: dict) -> dict:
    if is_symlink_or_junction(path) or not path.is_file():
        return json.loads(json.dumps(default))
    try:
        val = json.loads(path.read_text(encoding="utf-8-sig"))
        return val if isinstance(val, dict) else json.loads(json.dumps(default))
    except Exception:
        return json.loads(json.dumps(default))


def is_ephemeral_cache_path(rel_str: str) -> bool:
    p = pathlib.PurePosixPath(rel_str.replace("\\", "/"))
    return (
        any(part in EPHEMERAL_CACHE_DIRS for part in p.parts)
        or p.suffix.lower() in EPHEMERAL_CACHE_SUFFIXES
        or p.name.startswith(".agv4_tmp_")
        or p.name.startswith(".agv3_tmp_")
        or p.name.startswith(".grun_tmp_")
    )


def is_ignored_ephemeral_path(rel_str: str, tracked_files: set[str] | None = None) -> bool:
    """Returns True ONLY for untracked ephemeral cache paths; tracked repo files (`vendor/...`, `build/...`) are NEVER ignored."""
    clean = rel_str.replace("\\", "/").rstrip("/")
    if not clean:
        return True
    parts = pathlib.PurePosixPath(clean).parts
    if any(part.lower() == ".git" for part in parts):
        return True
    if tracked_files and (clean in tracked_files or any(tp.startswith(f"{clean}/") for tp in tracked_files)):
        return False
    return is_ephemeral_cache_path(clean)


def resolve_safe_repo_path(root: pathlib.Path, rel_input: str, must_exist: bool = True) -> pathlib.Path:
    if not isinstance(rel_input, str) or not rel_input.strip():
        raise ValueError("Empty file path")
    s = rel_input.strip()
    if s.startswith("-"):
        raise ValueError(f"Leading-hyphen path refused: {rel_input}")
    if re.match(r"^[A-Za-z]:", s) or s.startswith("\\\\"):
        raise ValueError(f"Unsafe or protected path refused: {rel_input}")
    norm_s = s.replace("\\", "/")
    raw_p = pathlib.PurePosixPath(norm_s)
    if raw_p.is_absolute() or ".." in raw_p.parts or any(part.lower() == ".git" for part in raw_p.parts):
        raise ValueError(f"Unsafe or protected path refused: {rel_input}")
    root_res = root.resolve()
    curr = root_res
    for part in raw_p.parts:
        curr = curr / part
        if is_symlink_or_junction(curr):
            raise ValueError(f"Symlink path refused: {rel_input}")
    resolved = curr.resolve()
    if resolved == root_res or root_res not in resolved.parents:
        raise ValueError(f"Path escapes workspace root: {rel_input}")
    if must_exist and not resolved.exists():
        raise ValueError(f"Path does not exist: {rel_input}")
    return resolved


def list_all_verify_inputs(root: pathlib.Path) -> list[str]:
    env = host_breakout_env()
    p_tr = subprocess.run(["git", "ls-files", "-z", "--cached"], cwd=str(root), env=env, capture_output=True, **hidden_subprocess_kwargs())
    p_un = subprocess.run(["git", "ls-files", "-z", "--others", "--exclude-standard"], cwd=str(root), env=env, capture_output=True, **hidden_subprocess_kwargs())
    if p_tr.returncode == 0 and p_un.returncode == 0:
        tracked = {
            x.decode("utf-8", errors="surrogateescape")
            for x in p_tr.stdout.split(b"\0")
            if x and ".git" not in pathlib.PurePosixPath(x.decode("utf-8", errors="surrogateescape")).parts
        }
        untracked = {
            x.decode("utf-8", errors="surrogateescape")
            for x in p_un.stdout.split(b"\0")
            if x and not is_ignored_ephemeral_path(x.decode("utf-8", errors="surrogateescape"), tracked)
        }
        return sorted(tracked | untracked)
    return sorted(
        f.relative_to(root).as_posix()
        for f in root.rglob("*")
        if not is_ephemeral_cache_path(f.relative_to(root).as_posix()) and (f.is_file() or f.is_symlink())
    )


class FastTreeHasher:
    """
    O(dirty_files) worktree content hasher:
    Reuses clean Git index Blob OIDs from `git ls-files -s -z` and only streams SHA-256
    for dirty/untracked files reported by `git status -z -uall`, eliminating 50k-file full-disk reads.
    Preserves tracked files under `vendor/`, `build/`, `target/`, and `dist/` unconditionally.
    """
    def __init__(self) -> None:
        self._last_sig: tuple | None = None
        self._last_hash: str = ""

    def compute(self, root: pathlib.Path, git_dir: pathlib.Path | None = None) -> str:
        env = host_breakout_env()
        p_st = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "-uall"],
            cwd=str(root),
            env=env,
            capture_output=True,
        )
        if p_st.returncode != 0:
            return self._fallback_full_hash(root)

        dirty_paths: set[str] = set()
        tokens = p_st.stdout.split(b"\0")
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if not tok:
                i += 1
                continue
            entry = tok.decode("utf-8", errors="surrogateescape")
            status_xy = entry[:2]
            rel_p = entry[3:]
            is_untracked_entry = (status_xy == "??")
            if not (".git" in pathlib.PurePosixPath(rel_p).parts or (is_untracked_entry and is_ephemeral_cache_path(rel_p))):
                dirty_paths.add(rel_p)
            if status_xy[0] in {"R", "C"} and (i + 1) < len(tokens):
                orig_p = tokens[i + 1].decode("utf-8", errors="surrogateescape")
                if ".git" not in pathlib.PurePosixPath(orig_p).parts:
                    dirty_paths.add(orig_p)
                i += 1
            i += 1

        resolved_gd = git_dir
        if resolved_gd is None:
            dot_git = root / ".git"
            if dot_git.is_dir():
                resolved_gd = dot_git
            elif dot_git.is_file():
                try:
                    raw_gd = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
                    if raw_gd.startswith("gitdir:"):
                        resolved_gd = (root / raw_gd.split(":", 1)[1].strip()).resolve()
                except OSError:
                    resolved_gd = None

        idx_file = (resolved_gd / "index") if resolved_gd else (root / ".git" / "index")
        try:
            idx_mtime = idx_file.stat().st_mtime_ns if idx_file.exists() else 0
        except OSError:
            idx_mtime = 0

        dirty_stat_sig: list[tuple] = []
        for dp in sorted(dirty_paths):
            fp = root / dp
            try:
                st = fp.lstat()
                dirty_stat_sig.append((dp, st.st_mode, st.st_size, st.st_mtime_ns))
            except OSError:
                dirty_stat_sig.append((dp, -1, -1, -1))

        cache_sig = (str(root), idx_mtime, tuple(dirty_stat_sig))
        if self._last_sig == cache_sig and self._last_hash:
            return self._last_hash

        p_idx = subprocess.run(
            ["git", "ls-files", "-s", "-z"],
            cwd=str(root),
            env=env,
            capture_output=True,
        )
        if p_idx.returncode != 0:
            return self._fallback_full_hash(root)

        entries: dict[str, str] = {}
        for raw_line in p_idx.stdout.split(b"\0"):
            if not raw_line:
                continue
            text_ln = raw_line.decode("utf-8", errors="surrogateescape")
            tab_pos = text_ln.find("\t")
            if tab_pos == -1:
                continue
            meta, rel = text_ln[:tab_pos], text_ln[tab_pos + 1:]
            if rel in dirty_paths or ".git" in pathlib.PurePosixPath(rel).parts:
                continue
            parts = meta.split()
            if len(parts) >= 2:
                entries[rel] = f"GIT_OID:{parts[0]}:{parts[1]}"

        for dp in sorted(dirty_paths):
            fp = root / dp
            if fp.is_symlink():
                entries[dp] = f"SYM:{os.readlink(fp)}"
            elif not fp.exists():
                entries[dp] = "DEL"
            elif fp.is_file():
                try:
                    st = fp.stat()
                    entries[dp] = f"DISK:{stat.S_IMODE(st.st_mode):o}:{stream_file_hash(fp)}"
                except OSError:
                    entries[dp] = "ERR"

        h = hashlib.sha256()
        for rel in sorted(entries.keys()):
            h.update(f"{rel}={entries[rel]}\0".encode("utf-8", errors="surrogateescape"))
        digest = h.hexdigest()[:32]
        self._last_sig = cache_sig
        self._last_hash = digest
        return digest

    @staticmethod
    def _fallback_full_hash(root: pathlib.Path) -> str:
        h = hashlib.sha256()
        for rel in list_all_verify_inputs(root):
            p = root / rel
            if p.is_symlink():
                h.update(f"SYM:{rel}:{os.readlink(p)}\0".encode("utf-8", errors="surrogateescape"))
            elif not p.exists():
                h.update(f"DEL:{rel}\0".encode("utf-8", errors="surrogateescape"))
            elif p.is_file():
                st = p.stat()
                h.update(f"FILE:{rel}:{stat.S_IMODE(st.st_mode):o}:{stream_file_hash(p)}\0".encode("utf-8", errors="surrogateescape"))
        return h.hexdigest()[:32]


def preflight_merge_tree(repo_root: pathlib.Path, target_branch: str, source_branch: str) -> tuple[bool, str, list[str]]:
    """
    Zero-disk-touch 3-way merge preflight via Git 2.38+ `git merge-tree --write-tree`.
    Never modifies working tree or index!
    """
    p = subprocess.run(
        ["git", "merge-tree", "--write-tree", target_branch, source_branch],
        cwd=str(repo_root),
        env=host_breakout_env(),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
        **hidden_subprocess_kwargs(),
    )
    combined = (p.stdout + ("\n" + p.stderr if p.stderr else "")).strip()
    if p.returncode == 0:
        tree_oid = (p.stdout.splitlines()[0].strip() if p.stdout else "")
        return True, tree_oid, []
    conflicts: list[str] = []
    for ln in combined.splitlines():
        if ln.startswith("CONFLICT "):
            conflicts.append(ln.strip())
    return False, combined, conflicts


def _split_stages_quote_aware(cmd: str) -> list[str]:
    """Split command stages on unquoted `&&` without breaking quoted strings like `--msg "a && b"`."""
    stages: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if quote is not None:
            if ch == "\\" and not IS_WINDOWS and (i + 1) < n:
                buf.append(ch)
                buf.append(cmd[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            buf.append(ch)
            i += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "&" and (i + 1) < n and cmd[i + 1] == "&":
            part = "".join(buf).strip()
            if part:
                stages.append(part)
            buf.clear()
            i += 2
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        stages.append(tail)
    return stages


def _tokenize_windows_stage(stage: str) -> list[str]:
    """Tokenize a command stage on Windows preserving literal `\\` and unwrapping mid-token quotes (`--k="a b"`)."""
    tokens: list[str] = []
    cur: list[str] = []
    in_tok = False
    quote: str | None = None
    i = 0
    n = len(stage)
    while i < n:
        ch = stage[i]
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                cur.append(ch)
            i += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            in_tok = True
            i += 1
            continue
        if ch.isspace():
            if in_tok:
                tokens.append("".join(cur))
                cur.clear()
                in_tok = False
            i += 1
            continue
        in_tok = True
        cur.append(ch)
        i += 1
    if in_tok:
        tokens.append("".join(cur))
    return tokens


def parse_command_stages(cmd: str | list[str]) -> list[list[str]]:
    if isinstance(cmd, list):
        return [cmd]
    stages: list[list[str]] = []
    for part in _split_stages_quote_aware(cmd):
        argv = _tokenize_windows_stage(part) if IS_WINDOWS else shlex.split(part)
        if argv:
            stages.append(argv)
    return stages


def _run_single_argv_bounded(
    argv: list[str],
    cwd: pathlib.Path,
    log_fh,
    timeout: float,
    env: dict[str, str],
) -> tuple[int, list[str], collections.deque[str], int]:
    head_lines: list[str] = []
    tail_lines: collections.deque[str] = collections.deque(maxlen=80)
    total_lines, curr_len, timed_out = 0, 0, False
    curr_buf: list[str] = []

    def commit_line(s: str) -> None:
        nonlocal total_lines
        total_lines += 1
        if len(head_lines) < 35:
            head_lines.append(s)
        tail_lines.append(s)

    def feed_text(chunk_s: str) -> None:
        nonlocal curr_len
        for ch in chunk_s:
            if ch == "\n":
                s = "".join(curr_buf).rstrip("\r") + (f" ... [truncated at {MAX_LINE_CHARS} chars]" if curr_len > MAX_LINE_CHARS else "")
                commit_line(s)
                curr_buf.clear()
                curr_len = 0
            else:
                curr_len += 1
                if curr_len <= MAX_LINE_CHARS:
                    curr_buf.append(ch)

    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **hidden_subprocess_kwargs(),
        )
    except FileNotFoundError as exc:
        msg = f"Executable not found: {argv[0]} ({exc})"
        log_fh.write((msg + "\n").encode("utf-8"))
        commit_line(msg)
        return 127, head_lines, tail_lines, total_lines

    assert proc.stdout is not None
    deadline = time.monotonic() + timeout
    written = 0
    try:
        if IS_WINDOWS:
            chunk_q: queue.Queue[bytes | None] = queue.Queue()

            def _reader_loop() -> None:
                try:
                    while True:
                        data = proc.stdout.read1(16384) if hasattr(proc.stdout, "read1") else proc.stdout.read(16384)  # type: ignore[union-attr]
                        if not data:
                            break
                        chunk_q.put(data)
                except OSError:
                    pass
                finally:
                    chunk_q.put(None)

            reader_t = threading.Thread(target=_reader_loop, daemon=True)
            reader_t.start()
            eof_seen = False
            while not eof_seen:
                now = time.monotonic()
                if now >= deadline:
                    timed_out = True
                    kill_process_tree(proc)
                    break
                try:
                    item = chunk_q.get(timeout=min(0.1, max(0.005, deadline - now)))
                except queue.Empty:
                    if proc.poll() is not None and not reader_t.is_alive():
                        break
                    continue
                if item is None:
                    eof_seen = True
                    break
                if written < 50 * 1024 * 1024:
                    log_fh.write(item)
                    log_fh.flush()
                    written += len(item)
                feed_text(item.decode("utf-8", errors="replace"))
            reader_t.join(timeout=1.0)
        else:
            import select

            fd = proc.stdout.fileno()
            os.set_blocking(fd, False)
            while True:
                now = time.monotonic()
                if now >= deadline:
                    timed_out = True
                    kill_process_tree(proc)
                    break
                ready, _, _ = select.select([fd], [], [], min(0.1, max(0.005, deadline - now)))
                if ready:
                    try:
                        chunk = os.read(fd, 16384)
                    except BlockingIOError:
                        chunk = b""
                    if chunk:
                        if written < 50 * 1024 * 1024:
                            log_fh.write(chunk)
                            log_fh.flush()
                            written += len(chunk)
                        feed_text(chunk.decode("utf-8", errors="replace"))
                        continue
                    if proc.poll() is not None:
                        break
                elif proc.poll() is not None:
                    while True:
                        try:
                            rem = os.read(fd, 16384)
                        except BlockingIOError:
                            break
                        if not rem:
                            break
                        if written < 50 * 1024 * 1024:
                            log_fh.write(rem)
                            written += len(rem)
                        feed_text(rem.decode("utf-8", errors="replace"))
                    break
    finally:
        if curr_buf:
            commit_line("".join(curr_buf).rstrip("\r") + (f" ... [truncated at {MAX_LINE_CHARS} chars]" if curr_len > MAX_LINE_CHARS else ""))
        try:
            proc.stdout.close()
        except (ValueError, OSError):
            pass
        try:
            rc = proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = proc.wait()

    if timed_out:
        tmsg = f"[TIMEOUT] Stage exceeded {timeout}s and was terminated: {' '.join(argv)}"
        log_fh.write(("\n" + tmsg + "\n").encode("utf-8"))
        commit_line(tmsg)
        rc = 124
    return rc, head_lines, tail_lines, total_lines


VALID_ISOLATION_MODES = {"host", "docker"}
DEFAULT_CONTAINER_IMAGE = "python:3.12-slim"
CONTAINER_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,190}$")


def normalize_isolation_config(isolation: str = "host", container_image: str = "") -> tuple[str, str]:
    raw_iso = (isolation or "host").strip().lower()
    if raw_iso in {"", "host", "none"}:
        iso = "host"
    elif raw_iso in {"docker", "podman", "container"}:
        iso = "docker"
    else:
        raise ValueError(f"INVALID_ISOLATION_MODE: Unsupported isolation `{isolation}` (expected `host` or `docker`).")

    img = (container_image or "").strip()
    if img:
        if ".." in img or not CONTAINER_IMAGE_RE.match(img):
            raise ValueError(f"INVALID_CONTAINER_IMAGE: Unsafe container image `{container_image}`.")
    elif iso == "docker":
        img = DEFAULT_CONTAINER_IMAGE
    return iso, img


def discover_container_runtime(env: dict[str, str] | None = None) -> str:
    search_path = (env or host_breakout_env()).get("PATH")
    home_res = real_user_home().resolve()
    tmp_res = pathlib.Path(tempfile.gettempdir()).resolve()
    candidates: list[pathlib.Path] = []
    for name in ("docker", "podman"):
        found = shutil.which(name, path=search_path)
        if found:
            candidates.append(pathlib.Path(found))
    if IS_WINDOWS:
        for env_k in ("ProgramFiles", "ProgramW6432"):
            base = os.environ.get(env_k, "").strip()
            if base:
                candidates.append(pathlib.Path(base) / "Docker" / "Docker" / "resources" / "bin" / "docker.exe")
                candidates.append(pathlib.Path(base) / "RedHat" / "Podman" / "podman.exe")
    else:
        for p_str in ("/usr/local/bin/docker", "/opt/homebrew/bin/docker", "/usr/bin/docker", "/opt/homebrew/bin/podman", "/usr/bin/podman"):
            candidates.append(pathlib.Path(p_str))

    for cand in candidates:
        try:
            if not cand.is_file():
                continue
            res = cand.resolve()
            if res == home_res or home_res in res.parents:
                continue
            if res == tmp_res or tmp_res in res.parents:
                continue
            return str(cand)
        except OSError:
            continue
    return ""


def build_container_stage_argv(
    stage_argv: list[str],
    cwd: pathlib.Path,
    container_bin: str,
    container_image: str,
    container_name: str = "",
) -> list[str]:
    cmd: list[str] = [
        container_bin,
        "run",
        "--rm",
        "--network",
        "none",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "-v",
        f"{cwd.resolve()}:/workspace:rw",
        "-w",
        "/workspace",
        "-e",
        "HOME=/tmp",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "-e",
        "PYTHONUTF8=1",
        "-e",
        "PYTHONIOENCODING=utf-8",
        "-e",
        "PATH=/workspace/.venv/bin:/workspace/venv/bin:/workspace/node_modules/.bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    ]
    if hasattr(os, "getuid") and hasattr(os, "getgid"):
        cmd += ["--user", f"{os.getuid()}:{os.getgid()}"]
    if container_name:
        cmd += ["--name", container_name]
    cmd.append(container_image)
    cmd.extend(stage_argv)
    return cmd


def run_cmd_stages_bounded(
    cmd: str | list[str],
    cwd: pathlib.Path,
    log_path: pathlib.Path,
    timeout: float = 240.0,
    env: dict[str, str] | None = None,
    isolation: str = "host",
    container_image: str = "",
) -> tuple[int, str]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    run_env = env if env is not None else host_breakout_env()
    iso_mode, iso_img = normalize_isolation_config(isolation, container_image)
    stages = parse_command_stages(cmd)
    if not stages:
        return 1, "Empty command."

    container_bin = ""
    if iso_mode == "docker":
        container_bin = discover_container_runtime(run_env)
        if not container_bin:
            msg = (
                f"CONTAINER_RUNTIME_UNAVAILABLE: Slot isolation is set to `docker` (`{iso_img}`), "
                "but neither `docker` nor `podman` was found in trusted system paths."
            )
            log_path.write_text(msg + "\n", encoding="utf-8")
            return 127, msg

    combined_parts: list[str] = []
    final_rc = 0
    log_fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.chmod(log_path, 0o600)
    except OSError:
        pass
    with os.fdopen(log_fd, "wb") as log_fh:
        for argv in stages:
            container_name = f"pure-gemini-{uuid.uuid4().hex}" if iso_mode == "docker" else ""
            exec_argv = (
                build_container_stage_argv(argv, cwd, container_bin, iso_img, container_name)
                if iso_mode == "docker"
                else argv
            )
            try:
                rc, head_l, tail_l, tot_l = _run_single_argv_bounded(exec_argv, cwd, log_fh, timeout, run_env)
            finally:
                if container_name:
                    # Killing the client does not terminate a daemon-owned container.
                    try:
                        subprocess.run(
                            [container_bin, "rm", "--force", container_name],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=10, env=run_env, **hidden_subprocess_kwargs(),
                        )
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        log_fh.write(f"\nCONTAINER_CLEANUP_FAILED: {container_name}: {exc}\n".encode("utf-8"))
            if tot_l == 0:
                part_ex = "(no output)"
            elif tot_l <= len(head_l):
                part_ex = "\n".join(head_l)
            elif tot_l <= len(head_l) + len(tail_l):
                overlap = len(head_l) + len(tail_l) - tot_l
                part_ex = "\n".join(head_l + list(tail_l)[overlap:])
            else:
                omitted = tot_l - len(head_l) - len(tail_l)
                part_ex = "\n".join(head_l) + f"\n\n... [省略中间 {omitted} 行，完整日志: {log_path.name}] ...\n\n" + "\n".join(tail_l)
            combined_parts.append(part_ex)
            final_rc = rc
            if rc != 0:
                break

    excerpt = "\n".join(combined_parts)
    enc = excerpt.encode("utf-8")
    if len(enc) > MAX_EXCERPT_BYTES:
        excerpt = "... [按字节上限截断] ...\n" + enc[-MAX_EXCERPT_BYTES:].decode("utf-8", errors="ignore")
    return final_rc, excerpt


def audit_archive_symlinks(
    snap_dir: pathlib.Path,
    forbidden_roots: list[pathlib.Path] | None = None,
) -> tuple[bool, str]:
    """
    Enforce true hermetic isolation on extracted `git archive` trees:
    Rejects any committed symlink (`mode 120000`) that uses an absolute target, escapes `snap_dir`
    (lexically or via chained symlink resolution), or points into `forbidden_roots`.
    """
    snap_root = snap_dir.resolve()
    forb = [r.resolve() for r in (forbidden_roots or [])]
    for cur_root, dirs, files in os.walk(str(snap_root), followlinks=False):
        cur_p = pathlib.Path(cur_root)
        for name in list(dirs) + list(files):
            item = cur_p / name
            if not item.is_symlink():
                continue
            rel = str(item.relative_to(snap_root))
            try:
                raw_target = os.readlink(item)
            except OSError as exc:
                return False, f"ARCHIVE_SYMLINK_ESCAPE: Unreadable symlink `{rel}` ({exc})."
            if os.path.isabs(raw_target):
                return False, f"ARCHIVE_SYMLINK_ESCAPE: Committed absolute symlink `{rel}` -> `{raw_target}` is forbidden in hermetic archive."
            lex_target = pathlib.Path(os.path.normpath(os.path.join(str(item.parent), raw_target)))
            if lex_target != snap_root and snap_root not in lex_target.parents:
                return False, f"ARCHIVE_SYMLINK_ESCAPE: Committed symlink `{rel}` -> `{raw_target}` escapes clean archive root."
            try:
                res_target = item.resolve(strict=False)
            except OSError as exc:
                return False, f"ARCHIVE_SYMLINK_ESCAPE: Symlink resolution error on `{rel}` -> `{raw_target}` ({exc})."
            if res_target != snap_root and snap_root not in res_target.parents:
                return False, f"ARCHIVE_SYMLINK_ESCAPE: Committed symlink `{rel}` -> `{raw_target}` resolves outside clean archive (`{res_target}`)."
            for froot in forb:
                if res_target == froot or froot in res_target.parents:
                    return False, f"ARCHIVE_SYMLINK_ESCAPE: Committed symlink `{rel}` reaches forbidden repository root `{froot}`."
    return True, ""


def extract_git_archive(
    repo_root: pathlib.Path,
    head_sha: str,
    dest: pathlib.Path,
    forbidden_roots: list[pathlib.Path] | None = None,
) -> tuple[bool, str]:
    """
    Pure-stdlib `git archive` -> `tarfile` extractor:
    1. Drains stdout/stderr via `communicate()` (zero pipe-deadlock risk, zero external `tar` dependency).
    2. Pre-audits EVERY tar member and symlink target in memory BEFORE touching `dest`.
    3. Materializes internal symlinks cleanly (with copy fallback on unprivileged Windows).
    """
    p_arch = subprocess.Popen(
        ["git", "archive", "--format=tar", head_sha],
        cwd=str(repo_root),
        env=host_breakout_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **hidden_subprocess_kwargs(),
    )
    try:
        raw_tar, arch_err = p_arch.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        kill_process_tree(p_arch)
        p_arch.communicate()
        return False, "Archive export timed out after 60s."
    if p_arch.returncode != 0:
        err_msg = (arch_err or b"").decode("utf-8", errors="replace").strip()
        return False, f"Archive export failed: {err_msg}"

    dest_res = dest.resolve()
    deferred_links: list[tuple[pathlib.Path, str, bool]] = []
    try:
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:*") as tf:
            members = tf.getmembers()
            # Pass 1: In-memory security pre-audit BEFORE extracting anything to disk
            for m in members:
                if m.name in {"", ".", "pax_global_header"}:
                    continue
                norm_name = m.name.replace("\\", "/").lstrip("./")
                if not norm_name:
                    continue
                p_rel = pathlib.PurePosixPath(norm_name)
                if (
                    m.name.startswith(("/", "\\"))
                    or re.match(r"^[A-Za-z]:", m.name)
                    or ".." in p_rel.parts
                    or any(part.lower() == ".git" for part in p_rel.parts)
                ):
                    return False, f"ARCHIVE_SYMLINK_ESCAPE: Unsafe archive member path `{m.name}` refused."
                if m.issym() or m.islnk():
                    lnk = m.linkname or ""
                    if (
                        os.path.isabs(lnk)
                        or lnk.startswith(("/", "\\"))
                        or re.match(r"^[A-Za-z]:", lnk)
                    ):
                        return False, f"ARCHIVE_SYMLINK_ESCAPE: Committed absolute symlink `{norm_name}` -> `{lnk}` is forbidden in hermetic archive."
                    base_parent = dest_res / pathlib.Path(*p_rel.parts[:-1]) if len(p_rel.parts) > 1 else dest_res
                    if m.islnk():
                        lex_t = pathlib.Path(os.path.normpath(os.path.join(str(dest_res), lnk.replace("\\", "/"))))
                    else:
                        lex_t = pathlib.Path(os.path.normpath(os.path.join(str(base_parent), lnk.replace("\\", "/"))))
                    if lex_t != dest_res and dest_res not in lex_t.parents:
                        return False, f"ARCHIVE_SYMLINK_ESCAPE: Committed symlink `{norm_name}` -> `{lnk}` escapes clean archive root."

            # Pass 2: Extract regular directories & files first, then materialize verified internal links
            for m in members:
                if m.name in {"", ".", "pax_global_header"}:
                    continue
                norm_name = m.name.replace("\\", "/").lstrip("./")
                if not norm_name:
                    continue
                out_p = dest_res / pathlib.Path(*pathlib.PurePosixPath(norm_name).parts)
                if m.isdir():
                    out_p.mkdir(parents=True, exist_ok=True)
                elif m.isfile():
                    out_p.parent.mkdir(parents=True, exist_ok=True)
                    src_f = tf.extractfile(m)
                    data = src_f.read() if src_f is not None else b""
                    out_p.write_bytes(data)
                    if not IS_WINDOWS and (m.mode & 0o111):
                        safe_chmod(out_p, 0o755)
                elif m.issym() or m.islnk():
                    deferred_links.append((out_p, m.linkname or "", m.islnk()))

        for out_p, lnk, is_hard in deferred_links:
            out_p.parent.mkdir(parents=True, exist_ok=True)
            norm_lnk = lnk.replace("\\", "/")
            target_abs = (dest_res / norm_lnk) if is_hard else pathlib.Path(os.path.normpath(os.path.join(str(out_p.parent), norm_lnk)))
            if target_abs != dest_res and dest_res not in target_abs.parents:
                return False, f"ARCHIVE_SYMLINK_ESCAPE: Link `{out_p.name}` -> `{lnk}` escapes clean archive root."
            try:
                if is_hard:
                    os.link(target_abs, out_p)
                else:
                    os.symlink(lnk, out_p)
            except OSError:
                # Unprivileged Windows fallback for verified internal archive links
                if target_abs.is_dir():
                    shutil.copytree(target_abs, out_p)
                elif target_abs.is_file():
                    shutil.copy2(target_abs, out_p)
                else:
                    return False, f"Archive link materialization failed for `{out_p.name}` -> `{lnk}`."
    except tarfile.TarError as exc:
        return False, f"Archive tar parse failed: {exc}"

    return audit_archive_symlinks(dest_res, forbidden_roots=forbidden_roots)


def prepare_hermetic_deps(
    repo_root: pathlib.Path,
    forbidden_roots: list[pathlib.Path],
    head_sha: str,
    snap_dir: pathlib.Path,
    state_dir: pathlib.Path,
    deps_cmd: str,
    timeout: float = 300.0,
    isolation: str = "host",
    container_image: str = "",
) -> tuple[bool, str, list[pathlib.Path]]:
    iso_mode, iso_img = normalize_isolation_config(isolation, container_image)
    h = hashlib.sha256()
    h.update(f"CMD:{deps_cmd.strip()}\0ISO:{iso_mode}:{iso_img}\0".encode("utf-8"))
    archived_rels: list[str] = []
    for p in sorted(snap_dir.rglob("*")):
        if p.is_file() or p.is_symlink():
            rel = str(p.relative_to(snap_dir))
            archived_rels.append(rel)
            if p.name in DEFAULT_LOCKFILES or (p.name.startswith("requirements") and p.name.endswith(".txt")):
                if p.is_file() and not p.is_symlink():
                    h.update(f"LOCK:{rel}:{stream_file_hash(p)}\0".encode("utf-8"))
    deps_key = h.hexdigest()[:24]
    cache_root = state_dir / "dep_cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    lock_fh = (cache_root / "dep_build.lock").open("a+", encoding="utf-8")
    try:
        lock_file(lock_fh, blocking=True)
        cache_dir = cache_root / deps_key
        ready_marker = cache_dir / ".hermetic_ready.json"
        if not ready_marker.is_file():
            shutil.rmtree(cache_dir, ignore_errors=True)
            cache_dir.mkdir(parents=True, exist_ok=True)
            ok_a, err_a = extract_git_archive(repo_root, head_sha, cache_dir, forbidden_roots=forbidden_roots)
            if not ok_a:
                shutil.rmtree(cache_dir, ignore_errors=True)
                return False, err_a, []
            dep_log = state_dir / "logs" / f"deps_{deps_key[:10]}_{uuid.uuid4().hex[:6]}.log"
            rc_d, out_d = run_cmd_stages_bounded(
                deps_cmd,
                cache_dir,
                dep_log,
                timeout=timeout,
                env=sanitized_snapshot_env(forbidden_roots),
                isolation=iso_mode,
                container_image=iso_img,
            )
            if rc_d != 0:
                shutil.rmtree(cache_dir, ignore_errors=True)
                return False, f"DEPS_PREP_FAILED (`{deps_cmd}` exited {rc_d}):\n{out_d}", []
            for rel in archived_rels:
                fp = cache_dir / rel
                if fp.is_file() or fp.is_symlink():
                    fp.unlink(missing_ok=True)
            for pth in list(cache_dir.rglob("*.pth")):
                if pth.is_file() and not pth.is_symlink():
                    lines = pth.read_text(encoding="utf-8", errors="ignore").splitlines()
                    safe_lines = [ln for ln in lines if not _path_touches_any(ln, forbidden_roots) and str(cache_dir) not in ln]
                    pth.write_text("\n".join(safe_lines) + ("\n" if safe_lines else ""), encoding="utf-8")
            for d in sorted((x for x in cache_dir.rglob("*") if x.is_dir() and not x.is_symlink()), reverse=True):
                try:
                    d.rmdir()
                except OSError:
                    pass
            atomic_write_json(ready_marker, {"deps_cmd": deps_cmd, "deps_key": deps_key, "created_at": time.strftime("%Y-%m-%d %H:%M:%S")})

        for item in cache_dir.iterdir():
            if item.name == ".hermetic_ready.json":
                continue
            dest = snap_dir / item.name
            if not dest.exists() and not dest.is_symlink():
                if iso_mode == "docker":
                    if item.is_dir():
                        shutil.copytree(item, dest)
                    else:
                        shutil.copy2(item, dest)
                else:
                    try:
                        os.symlink(item, dest)
                    except OSError:
                        if item.is_dir():
                            shutil.copytree(item, dest)
                        else:
                            shutil.copy2(item, dest)
        extra_bins = [
            cache_dir / ".venv" / "bin",
            cache_dir / ".venv" / "Scripts",
            cache_dir / "venv" / "bin",
            cache_dir / "venv" / "Scripts",
            cache_dir / "node_modules" / ".bin",
        ]
        return True, f"HERMETIC_DEPS_CACHE({deps_key[:10]})", extra_bins
    finally:
        unlock_file(lock_fh)
        lock_fh.close()


def verify_committed_head_snapshot(
    repo_root: pathlib.Path,
    state_dir: pathlib.Path,
    verify_cmd: str,
    deps_cmd: str = "",
    main_repo: pathlib.Path | None = None,
    timeout: float = 240.0,
    isolation: str = "host",
    container_image: str = "",
) -> tuple[bool, str, str, str]:
    iso_mode, iso_img = normalize_isolation_config(isolation, container_image)
    rc_h, head_sha = sh_git(["rev-parse", "HEAD"], cwd=repo_root)
    if rc_h != 0 or not head_sha:
        return False, "", "NONE", f"Cannot resolve HEAD: {head_sha}"
    norm_cmd = verify_cmd.strip()
    if norm_cmd.lower() in {"", "none", "skip"}:
        return False, head_sha, "NONE", "UNVERIFIED: `--verify` is none."

    forbidden_roots = [repo_root.resolve()]
    if main_repo is not None:
        forbidden_roots.append(main_repo.resolve())

    log_dir = state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir_p = pathlib.Path(tempfile.mkdtemp(prefix="agv4_clean_head_"))
    try:
        snap = tmp_dir_p.resolve()
        ok_a, err_a = extract_git_archive(repo_root, head_sha, snap, forbidden_roots=forbidden_roots)
        if not ok_a:
            return False, head_sha, "ARCHIVE_ERROR", err_a

        norm_deps = deps_cmd.strip()
        extra_bins: list[pathlib.Path] = []
        if norm_deps.lower() not in {"", "none", "skip"}:
            ok_d, env_mode, extra_bins = prepare_hermetic_deps(
                repo_root,
                forbidden_roots,
                head_sha,
                snap,
                state_dir,
                norm_deps,
                timeout=max(timeout, 300.0),
                isolation=iso_mode,
                container_image=iso_img,
            )
            if not ok_d:
                return False, head_sha, "DEPS_ERROR", env_mode
        else:
            env_mode = "HERMETIC_PURE_ARCHIVE"

        if iso_mode == "docker":
            env_mode = f"DOCKER_NETWORK_NONE({iso_img})+{env_mode}"

        log_path = log_dir / f"verify_head_{head_sha[:8]}_{uuid.uuid4().hex[:6]}.log"
        rc, excerpt = run_cmd_stages_bounded(
            norm_cmd,
            snap,
            log_path,
            timeout=timeout,
            env=sanitized_snapshot_env(forbidden_roots, extra_bins),
            isolation=iso_mode,
            container_image=iso_img,
        )
        if rc == 0:
            return True, head_sha, env_mode, excerpt
        return False, head_sha, env_mode, f"Clean HEAD `{head_sha[:12]}` [{env_mode}] failed `{norm_cmd}` (exit {rc}):\n{excerpt}"
    finally:
        rmtree_robust(tmp_dir_p)


SLOT_NAME_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RESERVED_SLOT_NAMES = {"_supervisor", ".", ".."}


def provision_workspace_slot(
    main_repo: pathlib.Path,
    workspaces_root: pathlib.Path,
    state_root: pathlib.Path,
    branch: str,
    slot_name: str = "",
) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    main_repo = main_repo.resolve()
    workspaces_root = workspaces_root.resolve()
    state_root = state_root.resolve()
    assert_dirs_disjoint(main_repo, "--main-repo", workspaces_root, "--workspaces-root")
    assert_dirs_disjoint(workspaces_root, "--workspaces-root", state_root, "--state-root")

    rc_mc, main_common_raw = sh_git(["rev-parse", "--git-common-dir"], cwd=main_repo)
    if rc_mc != 0 or not main_common_raw.strip():
        raise ValueError(f"`--main-repo` ({main_repo}) is not a Git repository.")
    main_common_dir = (main_repo / main_common_raw.strip()).resolve()

    clean_branch = branch.strip() or "feat/ag-v4"
    if clean_branch.upper() == "HEAD" or clean_branch.startswith("-") or ".." in clean_branch:
        raise ValueError(
            f"SLOT_BRANCH_MISMATCH: Invalid or detached branch specifier `{clean_branch}`; pass an explicit branch name."
        )

    raw_slot = slot_name.strip()
    if raw_slot:
        if raw_slot.lower() in RESERVED_SLOT_NAMES or not SLOT_NAME_SAFE_RE.match(raw_slot):
            raise ValueError(
                f"INVALID_SLOT_NAME: Slot name `{raw_slot}` is reserved or contains unsafe path characters."
            )
        safe_slot = raw_slot
    else:
        derived = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{main_repo.name}-{clean_branch}").strip("-.")
        safe_slot = derived[:64] or "slot-default"
        if safe_slot.lower() in RESERVED_SLOT_NAMES or not SLOT_NAME_SAFE_RE.match(safe_slot):
            raise ValueError(f"INVALID_SLOT_NAME: Derived slot name `{safe_slot}` is invalid.")

    slot_dir = (workspaces_root / safe_slot).resolve()
    state = (state_root / safe_slot).resolve()
    if workspaces_root not in slot_dir.parents or state_root not in state.parents:
        raise ValueError(f"INVALID_SLOT_NAME: Slot `{safe_slot}` escapes workspaces/state root.")

    worktree = slot_dir / "worktree"
    ctl = slot_dir / "ctl"

    prev_binding = load_json_dict(state / "binding.json", {})
    bound_main = str(prev_binding.get("main_repo") or "").strip()
    if bound_main and pathlib.Path(bound_main).resolve() != main_repo:
        raise ValueError(
            f"SLOT_REPO_MISMATCH: Slot `{safe_slot}` is already bound to `{bound_main}`, "
            f"cannot reuse for `{main_repo}`. Choose a distinct slot name."
        )

    if is_symlink_or_junction(slot_dir) or is_symlink_or_junction(ctl):
        raise ValueError(f"CTL_SYMLINK_FORBIDDEN: Slot or control directory `{ctl}` must not be a symlink.")
    slot_dir.mkdir(parents=True, exist_ok=True)
    ctl.mkdir(parents=True, exist_ok=True)
    if not (worktree / ".git").exists():
        if worktree.exists() and any(worktree.iterdir()):
            raise ValueError(
                f"SLOT_REPO_MISMATCH: Existing directory `{worktree}` is non-empty and not a valid Git worktree."
            )
        rc_b, _ = sh_git(["show-ref", "--verify", "--quiet", f"refs/heads/{clean_branch}"], cwd=main_repo)
        wt_args = ["worktree", "add", str(worktree), clean_branch] if rc_b == 0 else ["worktree", "add", "-b", clean_branch, str(worktree)]
        rc_w, out_w = sh_git(wt_args, cwd=main_repo)
        if rc_w != 0:
            raise RuntimeError(f"Failed provisioning git worktree at {worktree}:\n{out_w}")
    else:
        rc_wc, wt_common_raw = sh_git(["rev-parse", "--git-common-dir"], cwd=worktree)
        wt_common_dir = (worktree / wt_common_raw.strip()).resolve() if (rc_wc == 0 and wt_common_raw.strip()) else None
        if wt_common_dir != main_common_dir:
            raise ValueError(
                f"SLOT_REPO_MISMATCH: Slot `{safe_slot}` worktree belongs to `{wt_common_dir}`, "
                f"not requested `--main-repo` `{main_repo}` (`{main_common_dir}`). Choose a distinct slot name."
            )
        rc_wb, wt_branch_raw = sh_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=worktree)
        wt_branch = wt_branch_raw.strip() if rc_wb == 0 else ""
        if wt_branch == "HEAD" or wt_branch != clean_branch:
            raise ValueError(
                f"SLOT_BRANCH_MISMATCH: Slot `{safe_slot}` is checked out on `{wt_branch}`, "
                f"not requested branch `{clean_branch}`. Choose a distinct slot name."
            )
    sh_git(["config", "core.untrackedCache", "true"], cwd=worktree)
    return worktree.resolve(), ctl.resolve(), state.resolve()
