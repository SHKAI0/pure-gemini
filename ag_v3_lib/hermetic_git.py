"""Git worktree helpers, bounded argv execution, and zero-symlink hermetic snapshot verification."""
from __future__ import annotations

import collections
import fcntl
import hashlib
import json
import os
import pathlib
import pwd
import re
import select
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import uuid

EPHEMERAL_CACHE_DIRS = {
    ".git", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "node_modules", ".next", ".turbo", ".cache",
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


def real_user_home() -> pathlib.Path:
    try:
        return pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except Exception:
        return pathlib.Path.home().resolve()


def expand_user_path(raw: str) -> pathlib.Path:
    home = real_user_home()
    if raw == "~":
        return home
    if raw.startswith("~/"):
        return (home / raw[2:]).resolve()
    return pathlib.Path(raw).expanduser().resolve()


def standard_tool_paths() -> list[str]:
    home = real_user_home()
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
        p = subprocess.run(
            ["git"] + args,
            cwd=str(cwd),
            env=host_breakout_env(),
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        return p.returncode, (p.stdout + ("\n" + p.stderr if p.stderr else "")).rstrip("\r\n")
    except subprocess.TimeoutExpired:
        return 124, f"git command timed out after {timeout}s"


def parse_porcelain_z(cwd: pathlib.Path, untracked_all: bool = True) -> list[tuple[str, str, str | None]]:
    cmd = ["git", "status", "--porcelain=v1", "-z"]
    if untracked_all:
        cmd.append("-uall")
    p = subprocess.run(cmd, cwd=str(cwd), env=host_breakout_env(), capture_output=True, timeout=60)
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
        xy, rel_path = entry[:2], entry[3:]
        orig_path: str | None = None
        if xy[0] in {"R", "C"} and (i + 1) < len(tokens) and tokens[i + 1]:
            orig_path = tokens[i + 1].decode("utf-8", errors="surrogateescape")
            i += 1
        records.append((xy, rel_path, orig_path))
        i += 1
    return records


def list_untracked_files_z(cwd: pathlib.Path) -> list[str]:
    p = subprocess.run(
        ["git", "ls-files", "-z", "--others", "--exclude-standard"],
        cwd=str(cwd),
        env=host_breakout_env(),
        capture_output=True,
        timeout=60,
    )
    if p.returncode != 0:
        return []
    return [tok.decode("utf-8", errors="surrogateescape") for tok in p.stdout.split(b"\0") if tok]


def list_tracked_files_z(cwd: pathlib.Path) -> set[str]:
    p = subprocess.run(
        ["git", "ls-files", "-z", "--cached"],
        cwd=str(cwd),
        env=host_breakout_env(),
        capture_output=True,
        timeout=60,
    )
    if p.returncode != 0:
        return set()
    return {tok.decode("utf-8", errors="surrogateescape") for tok in p.stdout.split(b"\0") if tok}


def list_staged_files_z(cwd: pathlib.Path) -> list[str]:
    p = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "-z"],
        cwd=str(cwd),
        env=host_breakout_env(),
        capture_output=True,
        timeout=60,
    )
    if p.returncode != 0:
        return []
    return sorted(tok.decode("utf-8", errors="surrogateescape") for tok in p.stdout.split(b"\0") if tok)


def bytes_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


def canonical_payload_hash(payload: dict) -> str:
    return bytes_hash(json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))


def atomic_write_bytes(dest: pathlib.Path, data: bytes, mode: int | None = 0o644) -> None:
    if dest.is_symlink() or dest.parent.is_symlink():
        raise ValueError(f"CTL_SYMLINK_FORBIDDEN: Refusing atomic write through symlink target `{dest}`.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink() or dest.parent.is_symlink():
        raise ValueError(f"CTL_SYMLINK_FORBIDDEN: Refusing atomic write through symlink target `{dest}`.")
    fd, tmp_str = tempfile.mkstemp(prefix=".agv3_tmp_", dir=str(dest.parent))
    tmp_path = pathlib.Path(tmp_str)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp_path, stat.S_IMODE(mode))
        if dest.is_symlink() or dest.parent.is_symlink():
            raise ValueError(f"CTL_SYMLINK_FORBIDDEN: Symlink appeared before replace at `{dest}`.")
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_json(dest: pathlib.Path, obj: dict, mode: int = 0o600) -> None:
    atomic_write_bytes(dest, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mode=mode)


def load_json_dict(path: pathlib.Path, default: dict) -> dict:
    if path.is_symlink() or not path.is_file():
        return json.loads(json.dumps(default))
    try:
        val = json.loads(path.read_text(encoding="utf-8"))
        return val if isinstance(val, dict) else json.loads(json.dumps(default))
    except Exception:
        return json.loads(json.dumps(default))


def is_ephemeral_cache_path(rel_str: str) -> bool:
    p = pathlib.PurePosixPath(rel_str)
    return (
        any(part in EPHEMERAL_CACHE_DIRS for part in p.parts)
        or p.suffix.lower() in EPHEMERAL_CACHE_SUFFIXES
        or p.name.startswith(".agv3_tmp_")
        or p.name.startswith(".grun_tmp_")
    )


def is_ignored_ephemeral_path(rel_str: str, tracked_files: set[str] | None = None) -> bool:
    clean = rel_str.rstrip("/")
    if not clean:
        return True
    parts = pathlib.PurePosixPath(clean).parts
    if ".git" in parts:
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
    raw_p = pathlib.PurePosixPath(s)
    if raw_p.is_absolute() or ".." in raw_p.parts or ".git" in raw_p.parts:
        raise ValueError(f"Unsafe or protected path refused: {rel_input}")
    curr = root
    for part in raw_p.parts:
        curr = curr / part
        if curr.is_symlink():
            raise ValueError(f"Symlink path refused: {rel_input}")
    resolved = curr.resolve()
    if resolved == root or root not in resolved.parents:
        raise ValueError(f"Path escapes workspace root: {rel_input}")
    if must_exist and not resolved.exists():
        raise ValueError(f"Path does not exist: {rel_input}")
    return resolved


def list_all_verify_inputs(root: pathlib.Path) -> list[str]:
    rc, _ = sh_git(["rev-parse", "--is-inside-work-tree"], cwd=root)
    if rc == 0:
        env = host_breakout_env()
        p_tr = subprocess.run(["git", "ls-files", "-z", "--cached"], cwd=str(root), env=env, capture_output=True)
        p_un = subprocess.run(["git", "ls-files", "-z", "--others", "--exclude-standard"], cwd=str(root), env=env, capture_output=True)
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
        str(f.relative_to(root))
        for f in root.rglob("*")
        if not is_ephemeral_cache_path(str(f.relative_to(root))) and (f.is_file() or f.is_symlink())
    )


def compute_metadata_fingerprint(root: pathlib.Path) -> str:
    h = hashlib.sha256()
    for rel in list_all_verify_inputs(root):
        p = root / rel
        try:
            st = p.lstat()
            h.update(f"{rel}:{st.st_mode}:{st.st_size}:{st.st_mtime_ns}\0".encode("utf-8", errors="surrogateescape"))
        except OSError:
            h.update(f"MISSING:{rel}\0".encode("utf-8", errors="surrogateescape"))
    return h.hexdigest()[:32]


def compute_verify_tree_hash(root: pathlib.Path) -> str:
    h = hashlib.sha256()
    for rel in list_all_verify_inputs(root):
        p = root / rel
        if p.is_symlink():
            h.update(f"SYM:{rel}:{os.readlink(p)}\0".encode("utf-8", errors="surrogateescape"))
        elif not p.exists():
            h.update(f"DEL:{rel}\0".encode("utf-8", errors="surrogateescape"))
        elif p.is_file():
            try:
                st = p.stat()
                h.update(f"FILE:{rel}:{stat.S_IMODE(st.st_mode):o}:{bytes_hash(p.read_bytes())}\0".encode("utf-8", errors="surrogateescape"))
            except OSError:
                h.update(f"ERR:{rel}\0".encode("utf-8", errors="surrogateescape"))
    return h.hexdigest()[:32]


def parse_command_stages(cmd: str | list[str]) -> list[list[str]]:
    if isinstance(cmd, list):
        return [cmd]
    stages: list[list[str]] = []
    for raw_part in cmd.split("&&"):
        part = raw_part.strip()
        if part:
            argv = shlex.split(part)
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
        )
    except FileNotFoundError as exc:
        msg = f"Executable not found: {argv[0]} ({exc})"
        log_fh.write((msg + "\n").encode("utf-8"))
        commit_line(msg)
        return 127, head_lines, tail_lines, total_lines

    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    os.set_blocking(fd, False)
    deadline = time.monotonic() + timeout
    written = 0
    try:
        while True:
            now = time.monotonic()
            if now >= deadline:
                timed_out = True
                proc.kill()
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
        proc.stdout.close()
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


def run_cmd_stages_bounded(
    cmd: str | list[str],
    cwd: pathlib.Path,
    log_path: pathlib.Path,
    timeout: float = 240.0,
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    run_env = env if env is not None else host_breakout_env()
    stages = parse_command_stages(cmd)
    if not stages:
        return 1, "Empty command."

    combined_parts: list[str] = []
    final_rc = 0
    log_fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.chmod(log_path, 0o600)
    except OSError:
        pass
    with os.fdopen(log_fd, "wb") as log_fh:
        for argv in stages:
            rc, head_l, tail_l, tot_l = _run_single_argv_bounded(argv, cwd, log_fh, timeout, run_env)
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


def audit_archive_symlinks(snap_dir: pathlib.Path, forbidden_roots: list[pathlib.Path] | None = None) -> tuple[bool, str]:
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
                return False, f"ARCHIVE_SYMLINK_ESCAPE: Committed absolute symlink `{rel}` -> `{raw_target}` is forbidden."
            lex_target = pathlib.Path(os.path.normpath(os.path.join(str(item.parent), raw_target)))
            if lex_target != snap_root and snap_root not in lex_target.parents:
                return False, f"ARCHIVE_SYMLINK_ESCAPE: Committed symlink `{rel}` -> `{raw_target}` escapes clean archive root."
            try:
                res_target = item.resolve(strict=False)
            except OSError as exc:
                return False, f"ARCHIVE_SYMLINK_ESCAPE: Symlink resolution error on `{rel}` ({exc})."
            if res_target != snap_root and snap_root not in res_target.parents:
                return False, f"ARCHIVE_SYMLINK_ESCAPE: Committed symlink `{rel}` resolves outside clean archive."
            for froot in forb:
                if res_target == froot or froot in res_target.parents:
                    return False, f"ARCHIVE_SYMLINK_ESCAPE: Committed symlink `{rel}` reaches forbidden root `{froot}`."
    return True, ""


def extract_git_archive(
    repo_root: pathlib.Path,
    head_sha: str,
    dest: pathlib.Path,
    forbidden_roots: list[pathlib.Path] | None = None,
) -> tuple[bool, str]:
    p_arch = subprocess.Popen(
        ["git", "archive", "--format=tar", head_sha],
        cwd=str(repo_root),
        env=host_breakout_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    p_tar = subprocess.Popen(
        ["tar", "-xf", "-"],
        cwd=str(dest),
        stdin=p_arch.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert p_arch.stdout is not None
    p_arch.stdout.close()
    _, tar_err = p_tar.communicate(timeout=60)
    arch_err = b""
    if p_arch.stderr is not None:
        arch_err = p_arch.stderr.read()
        p_arch.stderr.close()
    if p_arch.wait(timeout=60) != 0 or p_tar.returncode != 0:
        return False, f"Archive export failed: {(tar_err + b' ' + arch_err).decode('utf-8', errors='replace').strip()}"
    return audit_archive_symlinks(dest, forbidden_roots=forbidden_roots)


def prepare_hermetic_deps(
    repo_root: pathlib.Path,
    forbidden_roots: list[pathlib.Path],
    head_sha: str,
    snap_dir: pathlib.Path,
    state_dir: pathlib.Path,
    deps_cmd: str,
    timeout: float = 300.0,
) -> tuple[bool, str, list[pathlib.Path]]:
    h = hashlib.sha256()
    h.update(f"CMD:{deps_cmd.strip()}\0".encode("utf-8"))
    archived_rels: list[str] = []
    for p in sorted(snap_dir.rglob("*")):
        if p.is_file() or p.is_symlink():
            rel = str(p.relative_to(snap_dir))
            archived_rels.append(rel)
            if p.name in DEFAULT_LOCKFILES or (p.name.startswith("requirements") and p.name.endswith(".txt")):
                if p.is_file() and not p.is_symlink():
                    h.update(f"LOCK:{rel}:{bytes_hash(p.read_bytes())}\0".encode("utf-8"))
    deps_key = h.hexdigest()[:24]
    cache_root = state_dir / "dep_cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    lock_fh = (cache_root / "dep_build.lock").open("a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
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
                    safe_lines = [
                        ln for ln in lines
                        if not _path_touches_any(ln, forbidden_roots) and str(cache_dir) not in ln
                    ]
                    pth.write_text("\n".join(safe_lines) + ("\n" if safe_lines else ""), encoding="utf-8")
            for d in sorted((x for x in cache_dir.rglob("*") if x.is_dir() and not x.is_symlink()), reverse=True):
                try:
                    d.rmdir()
                except OSError:
                    pass
            atomic_write_json(
                ready_marker,
                {"deps_cmd": deps_cmd, "deps_key": deps_key, "created_at": time.strftime("%Y-%m-%d %H:%M:%S")},
            )

        for item in cache_dir.iterdir():
            if item.name == ".hermetic_ready.json":
                continue
            dest = snap_dir / item.name
            if not dest.exists() and not dest.is_symlink():
                os.symlink(item, dest)
        extra_bins = [
            cache_dir / ".venv" / "bin",
            cache_dir / "venv" / "bin",
            cache_dir / "node_modules" / ".bin",
        ]
        return True, f"HERMETIC_DEPS_CACHE({deps_key[:10]})", extra_bins
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fh.close()


def verify_committed_head_snapshot(
    repo_root: pathlib.Path,
    state_dir: pathlib.Path,
    verify_cmd: str,
    deps_cmd: str = "",
    main_repo: pathlib.Path | None = None,
    timeout: float = 240.0,
) -> tuple[bool, str, str, str]:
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
    with tempfile.TemporaryDirectory(prefix="agv3_clean_head_") as tmp_dir:
        snap = pathlib.Path(tmp_dir).resolve()
        ok_a, err_a = extract_git_archive(repo_root, head_sha, snap, forbidden_roots=forbidden_roots)
        if not ok_a:
            return False, head_sha, "ARCHIVE_ERROR", err_a

        norm_deps = deps_cmd.strip()
        extra_bins: list[pathlib.Path] = []
        if norm_deps.lower() not in {"", "none", "skip"}:
            ok_d, env_mode, extra_bins = prepare_hermetic_deps(
                repo_root, forbidden_roots, head_sha, snap, state_dir, norm_deps, timeout=max(timeout, 300.0)
            )
            if not ok_d:
                return False, head_sha, "DEPS_ERROR", env_mode
        else:
            env_mode = "HERMETIC_PURE_ARCHIVE"

        log_path = log_dir / f"verify_head_{head_sha[:8]}_{uuid.uuid4().hex[:6]}.log"
        rc, excerpt = run_cmd_stages_bounded(
            norm_cmd,
            snap,
            log_path,
            timeout=timeout,
            env=sanitized_snapshot_env(forbidden_roots, extra_bins),
        )
        if rc == 0:
            return True, head_sha, env_mode, excerpt
        return False, head_sha, env_mode, f"Clean HEAD `{head_sha[:12]}` [{env_mode}] failed `{norm_cmd}` (exit {rc}):\n{excerpt}"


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

    clean_branch = branch.strip() or "feat/ag-v3"
    if clean_branch.upper() == "HEAD" or clean_branch.startswith("-") or ".." in clean_branch:
        raise ValueError(f"SLOT_BRANCH_MISMATCH: Invalid or detached branch specifier `{clean_branch}`.")

    raw_slot = slot_name.strip()
    if raw_slot:
        if raw_slot.lower() in RESERVED_SLOT_NAMES or not SLOT_NAME_SAFE_RE.match(raw_slot):
            raise ValueError(f"INVALID_SLOT_NAME: Slot name `{raw_slot}` is reserved or contains unsafe path characters.")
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
        raise ValueError(f"SLOT_REPO_MISMATCH: Slot `{safe_slot}` is bound to `{bound_main}`, cannot reuse for `{main_repo}`.")

    if slot_dir.is_symlink() or ctl.is_symlink():
        raise ValueError(f"CTL_SYMLINK_FORBIDDEN: Slot or control directory `{ctl}` must not be a symlink.")
    slot_dir.mkdir(parents=True, exist_ok=True)
    ctl.mkdir(parents=True, exist_ok=True)
    if not (worktree / ".git").exists():
        if worktree.exists() and any(worktree.iterdir()):
            raise ValueError(f"SLOT_REPO_MISMATCH: Existing directory `{worktree}` is non-empty and not a Git worktree.")
        rc_b, _ = sh_git(["show-ref", "--verify", "--quiet", f"refs/heads/{clean_branch}"], cwd=main_repo)
        wt_args = ["worktree", "add", str(worktree), clean_branch] if rc_b == 0 else ["worktree", "add", "-b", clean_branch, str(worktree)]
        rc_w, out_w = sh_git(wt_args, cwd=main_repo)
        if rc_w != 0:
            raise RuntimeError(f"Failed provisioning git worktree at {worktree}:\n{out_w}")
    else:
        rc_wc, wt_common_raw = sh_git(["rev-parse", "--git-common-dir"], cwd=worktree)
        wt_common_dir = (worktree / wt_common_raw.strip()).resolve() if (rc_wc == 0 and wt_common_raw.strip()) else None
        if wt_common_dir != main_common_dir:
            raise ValueError(f"SLOT_REPO_MISMATCH: Slot `{safe_slot}` belongs to `{wt_common_dir}`, not `{main_repo}`.")
        rc_wb, wt_branch_raw = sh_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=worktree)
        wt_branch = wt_branch_raw.strip() if rc_wb == 0 else ""
        if wt_branch == "HEAD" or wt_branch != clean_branch:
            raise ValueError(f"SLOT_BRANCH_MISMATCH: Slot `{safe_slot}` is on `{wt_branch}`, not `{clean_branch}`.")
    return worktree.resolve(), ctl.resolve(), state.resolve()
