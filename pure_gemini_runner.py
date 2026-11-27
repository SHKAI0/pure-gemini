#!/usr/bin/env python3
"""
Pure-Gemini Bridge-Isolated Refactoring Runner (V2.1 — Zero Antigravity, Hermetic & Crash-Consistent).
- `--repo`: Isolated Git worktree with project code (DO NOT mount in Gemini Connected folders).
- `--bridge`: Mailbox folder mounted in Gemini `Task -> Connected folders` (requests/responses/maps only).
- `--state`: Private runner state folder disjoint from both `--repo` and `--bridge`.
"""
from __future__ import annotations
import os, sys

if os.name == "nt":
    sys.stderr.write(
        "Pure-Gemini V2 legacy runner requires POSIX (macOS/Linux/WSL). "
        "On native Windows, please use `pure-gemini-v4` (`pure_gemini_v4.py`).\n"
    )
    raise SystemExit(2)

import argparse, collections, fcntl, hashlib, json, pathlib, re, select, shutil, signal, stat, subprocess, tempfile, time, uuid

REQ_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
EPHEMERAL_CACHE_DIRS = {
    ".git", ".gemini_spool", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "node_modules", ".next", ".turbo", ".cache",
}
EPHEMERAL_CACHE_SUFFIXES = {".pyc", ".pyo"}
DEFAULT_LOCKFILES = {
    "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "bun.lock",
    "pyproject.toml", "poetry.lock", "uv.lock", "Pipfile", "Pipfile.lock",
    "requirements.txt", "requirements-dev.txt", "setup.py", "setup.cfg",
    "Cargo.toml", "Cargo.lock", "go.mod", "go.sum", "Gemfile", "Gemfile.lock", "composer.json", "composer.lock",
}
CODE_MAP_EXTS = {
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte",
    ".py", ".go", ".rs", ".java", ".kt", ".swift", ".c", ".cpp", ".h",
    ".cs", ".php", ".rb", ".html", ".css", ".sql",
}
SYM_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?(?:async\s+)?(?:function|class|interface|type|const|enum)\s+\w+"
    r"|function\s+\w+|async\s+function\s+\w+|def\s+\w+|async\s+def\s+\w+|class\s+\w+"
    r"|func\s+(?:\([^)]+\)\s*)?\w+|pub\s+(?:async\s+)?(?:fn|struct|enum|trait)\s+\w+)"
)
MAX_LINE_CHARS = 4096
MAX_EXCERPT_BYTES = 12000
MAX_RECEIPT_CHARS = 32000


def assert_dirs_disjoint(a: pathlib.Path, a_name: str, b: pathlib.Path, b_name: str) -> None:
    if a == b or a in b.parents or b in a.parents:
        raise ValueError(f"Directory isolation violation: {a_name} ({a}) and {b_name} ({b}) must not overlap or nest!")


def validate_three_dirs(repo: pathlib.Path, bridge: pathlib.Path, state: pathlib.Path) -> None:
    assert_dirs_disjoint(repo, "--repo", bridge, "--bridge")
    assert_dirs_disjoint(repo, "--repo", state, "--state")
    assert_dirs_disjoint(bridge, "--bridge", state, "--state")


def git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_LITERAL_PATHSPECS"] = "1"
    return env


def _path_touches_repo(raw_entry: str, repo_root: pathlib.Path) -> bool:
    if not raw_entry or not raw_entry.strip():
        return False
    s = raw_entry.strip()
    try:
        lex = pathlib.Path(os.path.abspath(s))
        if lex == repo_root or repo_root in lex.parents:
            return True
    except OSError:
        pass
    try:
        res = pathlib.Path(s).resolve()
        if res == repo_root or repo_root in res.parents:
            return True
    except OSError:
        pass
    return False


def sanitized_snapshot_env(repo_root: pathlib.Path, extra_bins: list[pathlib.Path] | None = None) -> dict[str, str]:
    env = git_env()
    for var in ("PYTHONPATH", "MYPYPATH", "NODE_PATH"):
        if var in env:
            kept = [p for p in env[var].split(os.pathsep) if p and not _path_touches_repo(p, repo_root)]
            if kept:
                env[var] = os.pathsep.join(kept)
            else:
                env.pop(var, None)
    if "VIRTUAL_ENV" in env and _path_touches_repo(env["VIRTUAL_ENV"], repo_root):
        env.pop("VIRTUAL_ENV", None)
    raw_paths = [p for p in env.get("PATH", "").split(os.pathsep) if p and not _path_touches_repo(p, repo_root)]
    prepended = [str(b) for b in (extra_bins or []) if b.is_dir()]
    env["PATH"] = os.pathsep.join(prepended + raw_paths)
    return env


def sh_git(args: list[str], cwd: pathlib.Path, timeout: int = 120) -> tuple[int, str]:
    try:
        p = subprocess.run(["git"] + args, cwd=str(cwd), env=git_env(), text=True, capture_output=True, timeout=timeout)
        return p.returncode, (p.stdout + ("\n" + p.stderr if p.stderr else "")).rstrip("\r\n")
    except subprocess.TimeoutExpired:
        return 124, f"git command timed out after {timeout}s"


def bytes_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


def canonical_payload_hash(payload: dict) -> str:
    return bytes_hash(json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))


def atomic_write_bytes(dest: pathlib.Path, data: bytes, mode: int | None = None) -> None:
    if dest.is_symlink() or dest.parent.is_symlink():
        raise ValueError(f"CTL_SYMLINK_FORBIDDEN: Refusing atomic write through symlink target `{dest}`.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink() or dest.parent.is_symlink():
        raise ValueError(f"CTL_SYMLINK_FORBIDDEN: Refusing atomic write through symlink target `{dest}`.")
    fd, tmp_str = tempfile.mkstemp(prefix=".grun_tmp_", dir=str(dest.parent))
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


def exclusive_create_bytes(dest: pathlib.Path, data: bytes, mode: int = 0o644) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(dest), flags, stat.S_IMODE(mode))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(dest, stat.S_IMODE(mode))
    except Exception:
        dest.unlink(missing_ok=True)
        raise


def atomic_write_json(dest: pathlib.Path, obj: dict) -> None:
    atomic_write_bytes(dest, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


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
        or p.name.startswith(".grun_tmp_")
    )


def resolve_safe_repo_path(root: pathlib.Path, rel_input: str, must_exist: bool = True) -> pathlib.Path:
    if not isinstance(rel_input, str) or not rel_input.strip():
        raise ValueError("Empty file path")
    s = rel_input.strip()
    if s.startswith("-"):
        raise ValueError(f"Leading-hyphen path refused: {rel_input}")
    raw_p = pathlib.PurePosixPath(s)
    if raw_p.is_absolute() or ".." in raw_p.parts or any(pt in {".git", ".gemini_spool"} for pt in raw_p.parts):
        raise ValueError(f"Unsafe or protected path refused: {rel_input}")
    curr = root
    for part in raw_p.parts:
        curr = curr / part
        if curr.is_symlink():
            raise ValueError(f"Symlink path refused: {rel_input}")
    resolved = curr.resolve()
    if resolved == root or root not in resolved.parents:
        raise ValueError(f"Path escapes workspace root: {rel_input}")
    if must_exist and not resolved.is_file():
        raise ValueError(f"File does not exist: {rel_input}")
    return resolved


def list_all_verify_inputs(root: pathlib.Path) -> list[str]:
    rc, _ = sh_git(["rev-parse", "--is-inside-work-tree"], cwd=root)
    if rc == 0:
        p_tr = subprocess.run(["git", "ls-files", "-z", "--cached"], cwd=str(root), env=git_env(), capture_output=True)
        p_un = subprocess.run(["git", "ls-files", "-z", "--others", "--exclude-standard"], cwd=str(root), env=git_env(), capture_output=True)
        if p_tr.returncode == 0 and p_un.returncode == 0:
            tracked = {
                x.decode("utf-8", errors="surrogateescape")
                for x in p_tr.stdout.split(b"\0")
                if x and ".git" not in pathlib.PurePosixPath(x.decode("utf-8", errors="surrogateescape")).parts
            }
            untracked = {
                x.decode("utf-8", errors="surrogateescape")
                for x in p_un.stdout.split(b"\0")
                if x and not is_ephemeral_cache_path(x.decode("utf-8", errors="surrogateescape"))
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


def run_cmd_nonblocking_bounded(
    verify_cmd: str,
    cwd: pathlib.Path,
    log_path: pathlib.Path,
    timeout: float = 240.0,
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    head_lines: list[str] = []
    tail_lines: collections.deque[str] = collections.deque(maxlen=80)
    total_lines, curr_len, timed_out = 0, 0, False
    curr_buf: list[str] = []

    def commit_line(s: str) -> None:
        nonlocal total_lines
        total_lines += 1
        if len(head_lines) < 30:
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

    with log_path.open("wb") as log_fh:
        proc = subprocess.Popen(
            verify_cmd, shell=True, cwd=str(cwd), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        )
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
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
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
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                rc = proc.wait()
        if timed_out:
            tmsg = f"[TIMEOUT] Command exceeded {timeout}s and process group was killed: {verify_cmd}"
            log_fh.write(("\n" + tmsg + "\n").encode("utf-8"))
            commit_line(tmsg)
            rc = 124

    if total_lines == 0:
        excerpt = "(no output)"
    elif total_lines <= len(head_lines):
        excerpt = "\n".join(head_lines)
    elif total_lines <= len(head_lines) + len(tail_lines):
        overlap = len(head_lines) + len(tail_lines) - total_lines
        excerpt = "\n".join(head_lines + list(tail_lines)[overlap:])
    else:
        omitted = total_lines - len(head_lines) - len(tail_lines)
        excerpt = "\n".join(head_lines) + f"\n\n... [省略中间 {omitted} 行，完整日志: {log_path.name}] ...\n\n" + "\n".join(tail_lines)
    enc = excerpt.encode("utf-8")
    if len(enc) > MAX_EXCERPT_BYTES:
        excerpt = "... [按字节上限截断] ...\n" + enc[-MAX_EXCERPT_BYTES:].decode("utf-8", errors="ignore")
    return rc, excerpt


def extract_git_archive(repo_root: pathlib.Path, head_sha: str, dest: pathlib.Path) -> tuple[bool, str]:
    p_arch = subprocess.Popen(["git", "archive", "--format=tar", head_sha], cwd=str(repo_root), env=git_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p_tar = subprocess.Popen(["tar", "-xf", "-"], cwd=str(dest), stdin=p_arch.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert p_arch.stdout is not None
    p_arch.stdout.close()
    _, tar_err = p_tar.communicate(timeout=60)
    arch_err = b""
    if p_arch.stderr is not None:
        arch_err = p_arch.stderr.read()
        p_arch.stderr.close()
    if p_arch.wait(timeout=60) != 0 or p_tar.returncode != 0:
        return False, f"Archive export failed: {(tar_err + b' ' + arch_err).decode('utf-8', errors='replace').strip()}"
    snap_root = dest.resolve()
    for cur_root, dirs, files in os.walk(str(snap_root), followlinks=False):
        cur_p = pathlib.Path(cur_root)
        for name in list(dirs) + list(files):
            item = cur_p / name
            if not item.is_symlink():
                continue
            rel = str(item.relative_to(snap_root))
            raw_t = os.readlink(item)
            if os.path.isabs(raw_t):
                return False, f"ARCHIVE_SYMLINK_ESCAPE: Committed absolute symlink `{rel}` -> `{raw_t}` is forbidden."
            lex_t = pathlib.Path(os.path.normpath(os.path.join(str(item.parent), raw_t)))
            res_t = item.resolve(strict=False)
            if (lex_t != snap_root and snap_root not in lex_t.parents) or (res_t != snap_root and snap_root not in res_t.parents):
                return False, f"ARCHIVE_SYMLINK_ESCAPE: Committed symlink `{rel}` -> `{raw_t}` escapes clean archive."
    return True, ""


def prepare_hermetic_deps(
    repo_root: pathlib.Path,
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
            ok_a, err_a = extract_git_archive(repo_root, head_sha, cache_dir)
            if not ok_a:
                shutil.rmtree(cache_dir, ignore_errors=True)
                return False, err_a, []
            dep_log = state_dir / "logs" / f"deps_{deps_key[:10]}_{uuid.uuid4().hex[:6]}.log"
            rc_d, out_d = run_cmd_nonblocking_bounded(
                deps_cmd, cache_dir, dep_log, timeout=timeout, env=sanitized_snapshot_env(repo_root),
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
                        if not _path_touches_repo(ln, repo_root) and str(cache_dir) not in ln
                    ]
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
    timeout: float = 240.0,
) -> tuple[bool, str, str, str]:
    rc_h, head_sha = sh_git(["rev-parse", "HEAD"], cwd=repo_root)
    if rc_h != 0 or not head_sha:
        return False, "", "NONE", f"Cannot resolve HEAD: {head_sha}"
    norm_cmd = verify_cmd.strip()
    if norm_cmd.lower() in {"", "none", "skip"}:
        return False, head_sha, "NONE", "UNVERIFIED: `--verify` is none."

    log_dir = state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="gemini_clean_head_") as tmp_dir:
        snap = pathlib.Path(tmp_dir).resolve()
        ok_a, err_a = extract_git_archive(repo_root, head_sha, snap)
        if not ok_a:
            return False, head_sha, "ARCHIVE_ERROR", err_a

        norm_deps = deps_cmd.strip()
        extra_bins: list[pathlib.Path] = []
        if norm_deps.lower() not in {"", "none", "skip"}:
            ok_d, env_mode, extra_bins = prepare_hermetic_deps(repo_root, head_sha, snap, state_dir, norm_deps, timeout=max(timeout, 300.0))
            if not ok_d:
                return False, head_sha, "DEPS_ERROR", env_mode
        else:
            env_mode = "HERMETIC_PURE_ARCHIVE"

        log_path = log_dir / f"verify_head_{head_sha[:8]}_{uuid.uuid4().hex[:6]}.log"
        rc, excerpt = run_cmd_nonblocking_bounded(
            norm_cmd, snap, log_path, timeout=timeout, env=sanitized_snapshot_env(repo_root, extra_bins),
        )
        if rc == 0:
            return True, head_sha, env_mode, excerpt
        return False, head_sha, env_mode, f"Clean HEAD `{head_sha[:12]}` [{env_mode}] failed `{norm_cmd}` (exit {rc}):\n{excerpt}"


def extract_clean_req_id(fname: str, parsed: dict | None = None) -> str:
    stem = fname[:-5] if fname.endswith(".json") else fname
    stem = stem[4:] if stem.startswith("req_") else stem
    raw_id = str((parsed or {}).get("request_id") or stem).strip()
    return raw_id if REQ_ID_RE.match(raw_id) else (re.sub(r"[^A-Za-z0-9_.-]", "_", raw_id)[:64] or f"r_{uuid.uuid4().hex[:8]}")


class BridgeRunner:
    def __init__(
        self,
        repo_root: pathlib.Path,
        bridge_dir: pathlib.Path,
        state_dir: pathlib.Path,
        verify_cmd: str,
        quick_verify_cmd: str = "none",
        deps_cmd: str = "",
        task_id: str = "t1",
        allow_unverified_commit: bool = False,
        cmd_timeout: float = 240.0,
        force_rebind: bool = False,
        quiet: bool = False,
    ):
        self.repo, self.bridge, self.state = repo_root.resolve(), bridge_dir.resolve(), state_dir.resolve()
        validate_three_dirs(self.repo, self.bridge, self.state)

        rc_gd, git_dir_raw = sh_git(["rev-parse", "--git-dir"], cwd=self.repo)
        if rc_gd != 0 or not git_dir_raw:
            raise ValueError(f"`--repo` ({self.repo}) is not a valid Git worktree: {git_dir_raw}")
        self.git_dir = (self.repo / git_dir_raw).resolve()

        self.recipes = {
            "full": verify_cmd.strip() or "none",
            "quick": (quick_verify_cmd.strip() if quick_verify_cmd.strip() != "none" else verify_cmd.strip()) or "none",
        }
        self.deps_cmd = deps_cmd.strip()
        self.task_id = re.sub(r"[^A-Za-z0-9_.-]", "_", task_id)[:32] or "t1"
        self.allow_unverified_commit = allow_unverified_commit
        self.cmd_timeout = cmd_timeout
        self.quiet = quiet

        self.req_dir, self.res_dir = self.bridge / "requests", self.bridge / "responses"
        self.inflight_dir, self.done_dir, self.dead_dir = self.state / "inflight", self.state / "done", self.state / "dead"
        self.bak_dir, self.log_dir = self.state / "backups", self.state / "logs"
        self.priv_res_dir = self.state / "receipts"
        self.binding_path = self.state / "binding.json"
        self.index_path = self.state / f"completed_index_{self.task_id}.json"
        self.journal_path = self.state / f"journal_{self.task_id}.json"
        self.vstate_path = self.state / "verify_state.json"
        self.seq_path = self.state / f"seq_{self.task_id}.json"

        for d in (self.req_dir, self.res_dir, self.inflight_dir, self.done_dir, self.dead_dir, self.bak_dir, self.log_dir, self.priv_res_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._lock_fhs: list = []
        bridge_lock = pathlib.Path(tempfile.gettempdir()) / f"pure_gemini_bridge_{bytes_hash(str(self.bridge).encode('utf-8'))[:16]}.lock"
        lock_targets = [
            (self.state / "runner.lock", f"state directory {self.state}"),
            (self.git_dir / "pure_gemini_runner.lock", f"repo worktree {self.repo}"),
            (bridge_lock, f"bridge directory {self.bridge}"),
        ]
        try:
            for lpath, label in lock_targets:
                lpath.parent.mkdir(parents=True, exist_ok=True)
                fh = lpath.open("a+", encoding="utf-8")
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    fh.close()
                    raise RuntimeError(f"Another runner already holds lock on {label} ({lpath})!")
                fh.seek(0)
                fh.truncate()
                fh.write(json.dumps({"pid": os.getpid(), "repo": str(self.repo), "bridge": str(self.bridge), "state": str(self.state)}) + "\n")
                fh.flush()
                self._lock_fhs.append(fh)

            if self.binding_path.is_file() and not force_rebind:
                prev_b = load_json_dict(self.binding_path, {})
                if (prev_b.get("repo") and prev_b.get("repo") != str(self.repo)) or (prev_b.get("bridge") and prev_b.get("bridge") != str(self.bridge)):
                    raise ValueError(
                        f"STATE_BINDING_MISMATCH: {self.state} is bound to repo={prev_b.get('repo')} / bridge={prev_b.get('bridge')}. "
                        "Use a separate `--state` or pass `--force-rebind`."
                    )
            atomic_write_json(self.binding_path, {"repo": str(self.repo), "bridge": str(self.bridge), "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")})
        except Exception:
            self.close()
            raise

        self.ensure_base_head_recorded()
        self.partial_watch: dict[str, tuple[int, float]] = {}
        self.reconcile_journal_pending()
        self.recover_interrupted_inflight()

    def close(self) -> None:
        for fh in reversed(getattr(self, "_lock_fhs", [])):
            if not fh.closed:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                fh.close()
        self._lock_fhs = []

    def log_event(self, msg: str) -> None:
        if not self.quiet:
            print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    def ensure_base_head_recorded(self) -> str:
        sd = load_json_dict(self.seq_path, {"seq": 1, "base_head": None, "active_nonce": None, "interrupted": []})
        if not sd.get("base_head"):
            rc, head_sha = sh_git(["rev-parse", "HEAD"], cwd=self.repo)
            if rc == 0 and head_sha:
                sd["base_head"] = head_sha
                atomic_write_json(self.seq_path, sd)
        return str(sd.get("base_head") or "")

    def next_seq_info(self, bump: bool = False, used_req_id: str = "") -> tuple[int, str]:
        data = load_json_dict(self.seq_path, {"seq": 1, "base_head": None, "active_nonce": None, "interrupted": []})
        seq = int(data.get("seq", 1))
        if bump:
            m = re.match(rf"^{re.escape(self.task_id)}_(\d+)$", used_req_id)
            seq = max(seq + 1, int(m.group(1)) + 1) if m else (seq + 1)
            data["seq"] = seq
            atomic_write_json(self.seq_path, data)
        return seq, f"{self.task_id}_{seq:04d}"

    def load_journal(self) -> dict:
        return load_json_dict(self.journal_path, {"task_id": self.task_id, "files": {}, "pending_op": None, "reconcile_notes": []})

    def save_journal(self, j: dict) -> None:
        atomic_write_json(self.journal_path, j)

    def reconcile_journal_pending(self) -> dict:
        j = self.load_journal()
        pend = j.get("pending_op")
        if not isinstance(pend, dict):
            return j

        rel_s = str(pend.get("file", ""))
        op = str(pend.get("op", "unknown"))
        pre_exists = bool(pend.get("pre_exists", False))
        pre_hash = pend.get("pre_hash")
        post_hash = pend.get("post_hash")
        prior_rec = pend.get("prior_committed")
        next_rec = pend.get("next_committed")
        new_bak = pend.get("new_backup_created")
        notes = list(j.get("reconcile_notes") or [])

        try:
            target = resolve_safe_repo_path(self.repo, rel_s, must_exist=False)
            disk_exists = target.is_file() and not target.is_symlink()
            disk_hash = bytes_hash(target.read_bytes()) if disk_exists else None
        except Exception:
            disk_exists, disk_hash = False, None

        if (not pre_exists and not disk_exists) or (pre_exists and disk_exists and disk_hash == pre_hash):
            if isinstance(prior_rec, dict):
                j["files"][rel_s] = prior_rec
            else:
                j["files"].pop(rel_s, None)
            if new_bak:
                pathlib.Path(str(new_bak)).unlink(missing_ok=True)
            notes.append(f"reverted_unapplied_intent:{rel_s}({op})")
        elif disk_exists and disk_hash == post_hash and isinstance(next_rec, dict):
            j["files"][rel_s] = next_rec
            vst = load_json_dict(self.vstate_path, {})
            if vst.get("status") == "PASS":
                vst["status"] = "STALE"
                atomic_write_json(self.vstate_path, vst)
            notes.append(f"promoted_applied_intent:{rel_s}({op})")
        else:
            if isinstance(prior_rec, dict):
                j["files"][rel_s] = prior_rec
            elif disk_exists and rel_s:
                j["files"][rel_s] = {
                    "created_by_ai": bool(op == "create_file"),
                    "epoch_base_backup": new_bak,
                    "epoch_base_hash": pre_hash,
                    "epoch_base_mode": 0o644,
                    "last_ai_hash": post_hash,
                    "interleaved_after_prior_epoch": False,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
            notes.append(f"diverged_intent_conflict:{rel_s}({op})")

        j["pending_op"] = None
        j["reconcile_notes"] = notes[-20:]
        self.save_journal(j)
        return j

    def load_index(self) -> dict:
        return load_json_dict(self.index_path, {"requests": {}})

    def save_index(self, idx: dict) -> None:
        atomic_write_json(self.index_path, idx)

    def save_private_receipt(self, req_id: str, p_hash: str, action: str, rc: int, full_out: str) -> dict:
        body = full_out[:MAX_RECEIPT_CHARS]
        rec = {
            "req_id": req_id,
            "payload_hash": p_hash,
            "action": action,
            "rc": rc,
            "body": body,
            "completed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        atomic_write_json(self.priv_res_dir / f"{req_id}.json", rec)
        idx = self.load_index()
        idx["requests"][req_id] = {
            "payload_hash": p_hash,
            "action": action,
            "rc": rc,
            "receipt_file": f"{req_id}.json",
            "completed_at": rec["completed_at"],
        }
        self.save_index(idx)
        return rec

    def restore_public_receipt_from_private(self, req_id: str, idx_entry: dict) -> bool:
        rfile = self.priv_res_dir / str(idx_entry.get("receipt_file") or f"{req_id}.json")
        priv = load_json_dict(rfile, {})
        if "body" in priv:
            self.write_receipt(req_id, str(priv.get("action", idx_entry.get("action", "retry"))), int(priv.get("rc", idx_entry.get("rc", 0))), str(priv["body"]))
            return True
        if "summary" in idx_entry:
            self.write_receipt(req_id, str(idx_entry.get("action", "retry")), int(idx_entry.get("rc", 0)), str(idx_entry["summary"]))
            return True
        return False

    def recover_interrupted_inflight(self) -> None:
        seq_data = load_json_dict(self.seq_path, {"seq": 1, "base_head": None, "active_nonce": None, "interrupted": []})
        interrupted = list(seq_data.get("interrupted", []))
        idx = self.load_index()
        changed = False
        for inf in sorted(self.inflight_dir.glob("*.json")):
            parsed = load_json_dict(inf, {})
            req_id = extract_clean_req_id(inf.name, parsed)
            prior = idx["requests"].get(req_id)
            if prior is not None:
                p_hash = canonical_payload_hash(parsed) if parsed else ""
                if not p_hash or prior.get("payload_hash") == p_hash:
                    self.restore_public_receipt_from_private(req_id, prior)
                    inf.replace(self.done_dir / f"recovered_{req_id}_{uuid.uuid4().hex[:6]}.json")
                    changed = True
                    continue
            act = str(parsed.get("action", "unknown"))
            self.write_receipt(
                req_id, act, 1,
                f"INTERRUPTED_ON_RESTART: `{req_id}` ({act}) stopped before completion (journal reconciled against disk). "
                "Inspect target via `slice` before retrying with a fresh `request_id`.",
            )
            inf.replace(self.dead_dir / f"interrupted_{req_id}_{uuid.uuid4().hex[:6]}.json")
            interrupted.append(f"{req_id}({act})")
            changed = True
        if changed:
            seq_data["interrupted"] = interrupted[-20:]
            atomic_write_json(self.seq_path, seq_data)
            self.write_handoff_card()

    def build_repo_map(self) -> None:
        lines = [
            "# REPO SYMBOL & LINE-NUMBER MAP (BRIDGE READ-ONLY)",
            f"- TreeHash: `{compute_verify_tree_hash(self.repo)}` | Updated: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            "- Source files sit outside this bridge folder. Read via `slice` and edit via `patch` / `create_file`.\n",
        ]
        for rel in list_all_verify_inputs(self.repo):
            p = self.repo / rel
            if p.is_symlink() or not p.is_file() or p.suffix.lower() not in CODE_MAP_EXTS:
                continue
            try:
                raw = p.read_bytes()
                src = raw.decode("utf-8", errors="ignore").splitlines()
            except OSError:
                continue
            syms = [f"L{i}: {l.strip().rstrip('{:')[:70]}" for i, l in enumerate(src, 1) if SYM_RE.match(l)][:80]
            lines.append(f"## `{rel}` ({len(src)} lines | expected_hash: `{bytes_hash(raw)}`)")
            if syms:
                lines.append("- Symbols: " + " | ".join(f"`{s}`" for s in syms))
            lines.append("")
        atomic_write_bytes(self.bridge / "REPO_MAP.md", "\n".join(lines).encode("utf-8"))

    def write_handoff_card(self) -> None:
        seq_data = load_json_dict(self.seq_path, {"seq": 1, "base_head": None, "interrupted": []})
        seq_num, next_id = self.next_seq_info(bump=False)
        base_head = self.ensure_base_head_recorded()
        _, branch = sh_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo)
        _, head_info = sh_git(["log", "-1", "--oneline"], cwd=self.repo)
        _, status_s = sh_git(["status", "-s"], cwd=self.repo)
        vstate = load_json_dict(self.vstate_path, {})
        owned = sorted(self.load_journal().get("files", {}).keys())
        interrupted = seq_data.get("interrupted") or []
        md = [
            "# SESSION HANDOFF & NEXT REQUEST ID",
            f"- Next Available `request_id`: `{next_id}` (then `{self.task_id}_{seq_num + 1:04d}`, ... NEVER reuse old IDs!)",
            f"- Branch: `{branch}` | Current HEAD: `{head_info}`",
            f"- Baseline Commit (`BASE_COMMIT`): `{base_head[:12] if base_head else 'N/A'}` (Review diff: `git diff {base_head[:12]}..HEAD`)",
            f"- Configured `full` Recipe: `{self.recipes['full']}` | Deps Recipe: `{self.deps_cmd or 'none (pure archive)'}`",
            f"- Latest Verify Status: `{vstate.get('status', 'UNVERIFIED')}` (run_id=`{vstate.get('run_id', 'N/A')}`)",
            f"- Uncommitted Task Files: `{owned or 'none'}`",
        ]
        if interrupted:
            md.append(f"- WARNING Interrupted Requests: `{interrupted}`")
        md.append(f"\n## Worktree Status\n```\n{status_s or '(clean)'}\n```\n")
        atomic_write_bytes(self.bridge / "HANDOFF.md", "\n".join(md).encode("utf-8"))

    def run_recipe_verify(self, recipe_id: str, trigger: str) -> dict:
        recipe_id = recipe_id if recipe_id in self.recipes else "full"
        norm_cmd = self.recipes[recipe_id]
        run_id = f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        pre_hash = compute_verify_tree_hash(self.repo)
        vmd = self.bridge / "VERIFY_STATUS.md"

        if norm_cmd.lower() in {"", "none", "skip"}:
            st = {
                "run_id": run_id, "workspace": str(self.repo), "recipe_id": recipe_id,
                "verify_cmd": "none", "tree_hash": pre_hash, "status": "UNVERIFIED",
                "exit_code": None, "trigger": trigger, "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            atomic_write_json(self.vstate_path, st)
            atomic_write_bytes(vmd, f"# VERIFY STATUS: UNVERIFIED\n- Run ID: `{run_id}` | Tree: `{pre_hash}`\n- 未配置验证命令，默认禁止提交检查点。\n".encode("utf-8"))
            self.write_handoff_card()
            return st

        run_st = {
            "run_id": run_id, "workspace": str(self.repo), "recipe_id": recipe_id,
            "verify_cmd": norm_cmd, "tree_hash": pre_hash, "status": "RUNNING",
            "exit_code": None, "trigger": trigger, "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        atomic_write_json(self.vstate_path, run_st)
        atomic_write_bytes(vmd, f"# VERIFY STATUS: RUNNING (run_id=`{run_id}`)\n".encode("utf-8"))

        log_path = self.log_dir / f"verify_{run_id}.log"
        rc, excerpt = run_cmd_nonblocking_bounded(norm_cmd, self.repo, log_path, timeout=self.cmd_timeout)
        post_hash = compute_verify_tree_hash(self.repo)
        if post_hash != pre_hash:
            status, excerpt = "STALE", "WARNING: Files changed during verification; result invalidated.\n\n" + excerpt
        else:
            status = "PASS" if rc == 0 else (f"BLOCKED (exit {rc})" if rc in {124, 126, 127} else f"FAIL (exit {rc})")

        _, diff_s = sh_git(["status", "-s"], cwd=self.repo)
        fin = {
            "run_id": run_id, "workspace": str(self.repo), "recipe_id": recipe_id,
            "verify_cmd": norm_cmd, "tree_hash": post_hash, "status": status,
            "exit_code": rc, "trigger": trigger, "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "log_name": log_path.name,
        }
        atomic_write_json(self.vstate_path, fin)
        atomic_write_bytes(
            vmd,
            f"# VERIFY STATUS: {status}\n- Run ID: `{run_id}` | Recipe: `{recipe_id}` (`{norm_cmd}`)\n- Tree: `{post_hash}`\n\n"
            f"## Worktree Status\n```\n{diff_s or '(clean)'}\n```\n\n## Output Excerpt\n```\n{excerpt}\n```\n".encode("utf-8"),
        )
        self.write_handoff_card()
        return fin

    def is_fresh_full_pass(self) -> tuple[bool, str]:
        full_cmd = self.recipes["full"]
        if full_cmd.lower() in {"", "none", "skip"}:
            return False, "UNVERIFIED: `--verify` is `none`."
        st = load_json_dict(self.vstate_path, {})
        if st.get("status") != "PASS":
            return False, f"Status is `{st.get('status', 'NOT_RUN')}`, not `PASS`."
        if st.get("workspace") != str(self.repo) or st.get("verify_cmd") != full_cmd:
            return False, "Workspace or recipe mismatch."
        curr = compute_verify_tree_hash(self.repo)
        return (True, f"PASS (run_id={st.get('run_id')})") if st.get("tree_hash") == curr else (False, "STALE: code changed since last `full` verify.")

    def write_receipt(self, req_id: str, action: str, rc: int, body: str) -> None:
        _, next_id = self.next_seq_info(bump=False)
        st = load_json_dict(self.vstate_path, {})
        v_st = st.get("status", "UNVERIFIED")
        if v_st == "PASS" and (st.get("tree_hash") != compute_verify_tree_hash(self.repo) or st.get("verify_cmd") != self.recipes["full"]):
            v_st = "STALE"
        txt = (
            f"# RECEIPT: `{req_id}` | ACTION: `{action}` | EXIT: `{rc}`\n"
            f"- FullVerifyStatus: `{v_st}` | NextRequestId: `{next_id}`\n\n"
            f"```\n{body[:MAX_RECEIPT_CHARS]}\n```\n"
        )
        atomic_write_bytes(self.res_dir / f"res_{req_id}.md", txt.encode("utf-8"))

    def staged_files_among(self, rel_paths: list[str]) -> list[str]:
        if not rel_paths:
            return []
        rc, out = sh_git(["diff", "--cached", "--name-only", "--"] + rel_paths, cwd=self.repo)
        if rc != 0 or not out.strip():
            return []
        return [ln.strip() for ln in out.splitlines() if ln.strip()]

    def execute_payload(self, req_id: str, payload: dict) -> tuple[int, str]:
        action = str(payload.get("action", "")).strip()

        if action == "ping":
            nonce = f"NONCE-{uuid.uuid4().hex[:12]}"
            sd = load_json_dict(self.seq_path, {"seq": 1, "base_head": None, "active_nonce": None, "interrupted": []})
            sd["active_nonce"] = nonce
            atomic_write_json(self.seq_path, sd)
            return 0, f"PONG_CHALLENGE: {nonce}\nEcho back in `echo_nonce` with action=`pong`."

        if action == "pong":
            exp_n = load_json_dict(self.seq_path, {}).get("active_nonce")
            got_n = str(payload.get("echo_nonce", "")).strip()
            return (0, f"SMOKE_TEST_VERIFIED: `{got_n}` matched!") if (exp_n and got_n == exp_n) else (1, f"NONCE_MISMATCH: expected `{exp_n}`, got `{got_n}`.")

        if action == "refresh_map":
            self.build_repo_map()
            self.write_handoff_card()
            return 0, "Refreshed REPO_MAP.md and HANDOFF.md."

        if action == "slice":
            target = resolve_safe_repo_path(self.repo, str(payload.get("file", "")), must_exist=True)
            rel_s = str(target.relative_to(self.repo))
            raw = target.read_bytes()
            lines = raw.decode("utf-8", errors="replace").splitlines()
            try:
                raw_start = int(payload.get("start", 1))
                raw_end = int(payload.get("end", raw_start + 120))
            except (TypeError, ValueError):
                return 1, "REJECTED: `start` and `end` must be integers."
            if not lines:
                return 0, f"File: {rel_s} | expected_hash: {bytes_hash(raw)} | Total 0 lines (empty)\n"
            s = max(1, min(len(lines), raw_start))
            e = max(s, min(len(lines), raw_end))
            hdr = f"File: {rel_s} | expected_hash: {bytes_hash(raw)} | Total {len(lines)} lines (L{s}-L{e})\n"
            return 0, hdr + "\n".join(f"{i:5d} | {lines[i - 1][:MAX_LINE_CHARS]}" for i in range(s, e + 1))

        if action == "patch":
            journal = self.reconcile_journal_pending()
            exp_hash = payload.get("expected_hash")
            if not isinstance(exp_hash, str) or not exp_hash.strip():
                return 1, "REJECTED: `expected_hash` is mandatory. Read via `slice` first."
            target = resolve_safe_repo_path(self.repo, str(payload.get("file", "")), must_exist=True)
            rel_s = str(target.relative_to(self.repo))
            if self.staged_files_among([rel_s]):
                return 1, f"STAGED_CONFLICT: `{rel_s}` has staged changes in Git index. Commit or unstage manual index hunks first."

            st = target.stat()
            orig_bytes = target.read_bytes()
            actual_hash = bytes_hash(orig_bytes)
            if actual_hash != exp_hash.strip():
                return 1, f"OPTIMISTIC_LOCK_CONFLICT on `{rel_s}`: expected `{exp_hash.strip()}`, actual `{actual_hash}`."
            try:
                updated_text = orig_bytes.decode("utf-8")
            except UnicodeDecodeError:
                return 1, f"REJECTED: `{rel_s}` is not valid UTF-8."

            orig_lc = len(updated_text.splitlines())
            edits = payload.get("edits")
            if not isinstance(edits, list) or not edits:
                return 1, "REJECTED: non-empty `edits` list required."
            for idx, item in enumerate(edits, 1):
                if not isinstance(item, dict) or not isinstance(item.get("search"), str) or not item["search"] or not isinstance(item.get("replace"), str):
                    return 1, f"Edit #{idx} invalid schema."
                cnt = updated_text.count(item["search"])
                if cnt != 1:
                    return 1, f"Edit #{idx} ABORTED: `search` matched {cnt} times (must match EXACTLY 1 time)."
                updated_text = updated_text.replace(item["search"], item["replace"], 1)

            new_lc = len(updated_text.splitlines())
            if orig_lc > 200 and new_lc < orig_lc * 0.8 and not bool(payload.get("allow_shrink", False)):
                return 1, f"SAFETY_FUSE: `{rel_s}` shrank {orig_lc} -> {new_lc} lines (>20%). Set allow_shrink=true if intentional."

            new_bytes = updated_text.encode("utf-8")
            new_hash = bytes_hash(new_bytes)
            f_rec = journal["files"].get(rel_s)
            new_bak_str: str | None = None
            if not f_rec or f_rec.get("last_ai_hash") != actual_hash:
                bak_path = self.bak_dir / f"{uuid.uuid4().hex}.bak"
                atomic_write_bytes(bak_path, orig_bytes, mode=st.st_mode)
                new_bak_str = str(bak_path)
                eb_bak, eb_hash = new_bak_str, actual_hash
                interleave = bool(f_rec and f_rec.get("last_ai_hash") != actual_hash)
                c_ai = False
            else:
                eb_bak, eb_hash = f_rec["epoch_base_backup"], f_rec["epoch_base_hash"]
                interleave = f_rec.get("interleaved_after_prior_epoch", False)
                c_ai = f_rec.get("created_by_ai", False)

            next_rec = {
                "created_by_ai": c_ai,
                "epoch_base_backup": eb_bak,
                "epoch_base_hash": eb_hash,
                "epoch_base_mode": stat.S_IMODE(st.st_mode),
                "last_ai_hash": new_hash,
                "interleaved_after_prior_epoch": interleave,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            journal["pending_op"] = {
                "req_id": req_id,
                "op": "patch",
                "file": rel_s,
                "pre_exists": True,
                "pre_hash": actual_hash,
                "post_hash": new_hash,
                "prior_committed": f_rec,
                "next_committed": next_rec,
                "new_backup_created": new_bak_str,
            }
            self.save_journal(journal)
            try:
                atomic_write_bytes(target, new_bytes, mode=st.st_mode)
            except Exception as exc:
                try:
                    self.reconcile_journal_pending()
                except Exception:
                    pass
                return 1, f"WRITE_FAILED on `{rel_s}` (previous rollback baseline preserved): {exc}"

            journal["files"][rel_s] = next_rec
            journal["pending_op"] = None
            try:
                self.save_journal(journal)
            except Exception:
                pass

            vst = load_json_dict(self.vstate_path, {})
            if vst.get("status") == "PASS":
                vst["status"] = "STALE"
                atomic_write_json(self.vstate_path, vst)
            self.write_handoff_card()
            return 0, f"SUCCESS: Patched `{rel_s}` ({orig_lc} -> {new_lc} lines).\nnew_expected_hash: {new_hash}\nRun action=`verify` after completing batch edits."

        if action == "create_file":
            journal = self.reconcile_journal_pending()
            target = resolve_safe_repo_path(self.repo, str(payload.get("file", "")), must_exist=False)
            content = payload.get("content")
            if not isinstance(content, str):
                return 1, "REJECTED: string `content` required."
            rel_s, new_bytes = str(target.relative_to(self.repo)), content.encode("utf-8")
            if self.staged_files_among([rel_s]):
                return 1, f"STAGED_CONFLICT: `{rel_s}` already has staged changes in Git index."
            mode = 0o755 if bool(payload.get("executable", False)) else 0o644
            if target.exists():
                return 1, f"REJECTED: `{rel_s}` already exists."

            new_hash = bytes_hash(new_bytes)
            next_rec = {
                "created_by_ai": True,
                "epoch_base_backup": None,
                "epoch_base_hash": None,
                "epoch_base_mode": mode,
                "last_ai_hash": new_hash,
                "interleaved_after_prior_epoch": False,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            journal["pending_op"] = {
                "req_id": req_id,
                "op": "create_file",
                "file": rel_s,
                "pre_exists": False,
                "pre_hash": None,
                "post_hash": new_hash,
                "prior_committed": None,
                "next_committed": next_rec,
                "new_backup_created": None,
            }
            self.save_journal(journal)
            try:
                exclusive_create_bytes(target, new_bytes, mode=mode)
            except FileExistsError:
                journal["pending_op"] = None
                try:
                    self.save_journal(journal)
                except Exception:
                    pass
                return 1, f"ATOMIC_CREATE_CONFLICT: `{rel_s}` already exists."
            except Exception as exc:
                try:
                    self.reconcile_journal_pending()
                except Exception:
                    pass
                return 1, f"CREATE_WRITE_FAILED on `{rel_s}`: {exc}"

            try:
                journal["files"][rel_s] = next_rec
                journal["pending_op"] = None
                self.save_journal(journal)
            except Exception as exc:
                if target.is_file() and not target.is_symlink() and bytes_hash(target.read_bytes()) == new_hash:
                    target.unlink(missing_ok=True)
                try:
                    self.reconcile_journal_pending()
                except Exception:
                    pass
                return 1, f"JOURNAL_FINALIZE_FAILED on `{rel_s}` (rolled back file creation): {exc}"

            vst = load_json_dict(self.vstate_path, {})
            if vst.get("status") == "PASS":
                vst["status"] = "STALE"
                atomic_write_json(self.vstate_path, vst)
            self.build_repo_map()
            self.write_handoff_card()
            return 0, f"SUCCESS: Created `{rel_s}` (expected_hash: {new_hash})."

        if action == "safe_rollback":
            journal = self.reconcile_journal_pending()
            restored, conflicts = [], []
            for rel_s, rec in list(journal["files"].items()):
                try:
                    target = resolve_safe_repo_path(self.repo, rel_s, must_exist=False)
                except ValueError as e:
                    conflicts.append(f"{rel_s}: {e}")
                    continue
                if self.staged_files_among([rel_s]):
                    conflicts.append(f"{rel_s} (STAGED_CONFLICT: staged changes in Git index; preserved!)")
                    continue
                if not target.exists():
                    del journal["files"][rel_s]
                    continue
                if bytes_hash(target.read_bytes()) != rec.get("last_ai_hash"):
                    conflicts.append(f"{rel_s} (CONFLICT: modified externally after last AI edit; preserved!)")
                    continue
                if rec.get("created_by_ai"):
                    target.unlink()
                    del journal["files"][rel_s]
                    restored.append(f"{rel_s} (removed)")
                else:
                    bak_p = pathlib.Path(str(rec.get("epoch_base_backup") or ""))
                    if not bak_p.is_file() or bytes_hash(bak_p.read_bytes()) != rec.get("epoch_base_hash"):
                        conflicts.append(f"{rel_s} (backup invalid; preserved)")
                        continue
                    atomic_write_bytes(target, bak_p.read_bytes(), mode=rec.get("epoch_base_mode", 0o644))
                    note = " [stopped at prior user-edit boundary]" if rec.get("interleaved_after_prior_epoch") else ""
                    del journal["files"][rel_s]
                    restored.append(f"{rel_s}{note}")
            self.save_journal(journal)
            self.build_repo_map()
            self.write_handoff_card()
            return (1 if conflicts else 0), f"Restored: {restored or 'none'}\nConflicts preserved: {conflicts or 'none'}"

        if action == "rg":
            pat = str(payload.get("pattern", "")).strip()
            if not pat:
                return 1, "Empty pattern."
            if shutil.which("rg"):
                p = subprocess.run(["rg", "--no-config", "-n", "--max-count", "60", "-e", pat, "--", "."], cwd=str(self.repo), text=True, capture_output=True, timeout=30)
                lines = [l[:300] for l in (p.stdout or "").splitlines()[:120]]
                return (0, "\n".join(lines)) if lines else (1, "No matches.")
            hits, rx = [], re.compile(re.escape(pat))
            for rel in list_all_verify_inputs(self.repo):
                p = self.repo / rel
                if p.is_file() and not p.is_symlink():
                    for idx, l in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                        if rx.search(l):
                            hits.append(f"{rel}:{idx}: {l.strip()[:180]}")
                            if len(hits) >= 120:
                                break
            return (0, "\n".join(hits)) if hits else (1, "No matches.")

        if action == "verify":
            if "verify_cmd" in payload:
                return 1, "SECURITY_REJECTED: Custom `verify_cmd` forbidden. Use `recipe_id`: `full` or `quick`."
            rid = str(payload.get("recipe_id", "full")).strip() or "full"
            if rid not in self.recipes:
                return 1, f"Unknown recipe_id `{rid}`."
            st = self.run_recipe_verify(rid, f"verify_req:{req_id}")
            self.build_repo_map()
            return (0 if st["status"] == "PASS" else 1), f"Verify ({rid}): status={st['status']}, run_id={st['run_id']}, tree={st['tree_hash']}"

        if action == "checkpoint":
            journal = self.reconcile_journal_pending()
            owned = sorted(journal.get("files", {}).keys())
            if not owned:
                return 1, "CHECKPOINT_REFUSED: No task-owned edits to commit."
            staged_conflicts = self.staged_files_among(owned)
            if staged_conflicts:
                return 1, (
                    f"STAGED_CONFLICT: Task files `{staged_conflicts}` already have manually staged hunks in Git index. "
                    "Commit or unstage manual index changes first so partial staging is preserved."
                )
            is_unverified_recipe = self.recipes["full"].lower() in {"", "none", "skip"}
            ok_wt, wt_msg = self.is_fresh_full_pass()
            if not ok_wt and not (self.allow_unverified_commit and is_unverified_recipe):
                return 1, f"CHECKPOINT_REFUSED: {wt_msg}"
            rc_pre, pre_head = sh_git(["rev-parse", "HEAD"], cwd=self.repo)
            if rc_pre != 0:
                return 1, f"Cannot read HEAD: {pre_head}"
            msg = re.sub(r"[^A-Za-z0-9 _.-]", "", str(payload.get("msg", "batch")))[:72] or "batch"
            rc_a, out_a = sh_git(["add", "--"] + owned, cwd=self.repo)
            if rc_a != 0:
                return rc_a, f"git add failed: {out_a}"
            rc_c, out_c = sh_git(["commit", "--only", "-m", f"chore({self.task_id}): {msg}", "--"] + owned, cwd=self.repo)
            if rc_c != 0:
                sh_git(["reset", "HEAD", "--"] + owned, cwd=self.repo)
                return rc_c, f"git commit failed: {out_c}"
            env_mode = "UNVERIFIED"
            if not is_unverified_recipe:
                snap_ok, new_head, env_mode, snap_detail = verify_committed_head_snapshot(
                    self.repo, self.state, self.recipes["full"], deps_cmd=self.deps_cmd, timeout=self.cmd_timeout,
                )
                if not snap_ok:
                    sh_git(["reset", "--soft", pre_head], cwd=self.repo)
                    sh_git(["reset", "HEAD", "--"] + owned, cwd=self.repo)
                    return 1, (
                        f"COMMIT_SNAPSHOT_VERIFY_FAILED (rolled back to `{pre_head[:12]}`!): "
                        f"Hermetic exported commit `{new_head[:12]}` [{env_mode}] failed `{self.recipes['full']}` "
                        f"(missing uncommitted or gitignored dependency?).\n\n{snap_detail}"
                    )
            journal["files"] = {}
            self.save_journal(journal)
            self.build_repo_map()
            self.write_handoff_card()
            if is_unverified_recipe:
                return 0, f"COMMIT_SAVED_UNVERIFIED (WARNING: `--verify` is none; commit was NOT verified):\n{out_c}"
            return 0, f"COMMIT_VERIFIED_AND_SAVED [{env_mode}]:\n{out_c}"

        return 1, f"Unsupported action: `{action}`"

    def poll_once(self) -> int:
        processed = 0
        if self.bridge.is_symlink() or self.req_dir.is_symlink() or self.res_dir.is_symlink():
            return 0
        for req_file in sorted(self.req_dir.glob("*.json")):
            fname = req_file.name
            if req_file.is_symlink():
                req_id = extract_clean_req_id(fname, None)
                req_file.unlink(missing_ok=True)
                self.next_seq_info(bump=True, used_req_id=req_id)
                self.write_receipt(req_id, "symlink_rejected", 1, f"SECURITY_REJECTED: CTL_SYMLINK_FORBIDDEN on `{fname}`.")
                self.write_handoff_card()
                processed += 1
                continue
            try:
                st = req_file.stat()
            except OSError:
                continue
            if time.time() - st.st_mtime < 0.2:
                continue
            t_start = time.monotonic()
            try:
                parsed = json.loads(req_file.read_text(encoding="utf-8"))
            except Exception as exc:
                prev_sz, t0 = self.partial_watch.get(fname, (st.st_size, time.monotonic()))
                if st.st_size != prev_sz:
                    self.partial_watch[fname] = (st.st_size, time.monotonic())
                    continue
                self.partial_watch[fname] = (st.st_size, t0)
                if time.monotonic() - t0 < 2.5:
                    continue
                self.partial_watch.pop(fname, None)
                req_id = extract_clean_req_id(fname, None)
                req_file.replace(self.dead_dir / f"{req_id}_{uuid.uuid4().hex[:6]}.bad")
                self.next_seq_info(bump=True, used_req_id=req_id)
                self.write_receipt(req_id, "parse_error", 1, f"Malformed JSON: {exc}")
                self.write_handoff_card()
                self.log_event(f"req={req_id} action=parse_error rc=1 | Malformed JSON")
                processed += 1
                continue

            self.partial_watch.pop(fname, None)
            if not isinstance(parsed, dict):
                req_id = extract_clean_req_id(fname, None)
                req_file.replace(self.dead_dir / f"{req_id}_{uuid.uuid4().hex[:6]}.notdict")
                self.next_seq_info(bump=True, used_req_id=req_id)
                self.write_receipt(req_id, "schema_error", 1, "Request root must be a JSON object {...}.")
                self.write_handoff_card()
                self.log_event(f"req={req_id} action=schema_error rc=1 | Root not dict")
                processed += 1
                continue

            req_id = extract_clean_req_id(fname, parsed)
            p_hash = canonical_payload_hash(parsed)
            idx = self.load_index()
            prior = idx["requests"].get(req_id)
            if prior is not None:
                req_file.replace(self.done_dir / f"dup_{req_id}_{uuid.uuid4().hex[:6]}.json")
                if prior.get("payload_hash") == p_hash:
                    self.restore_public_receipt_from_private(req_id, prior)
                    self.log_event(f"req={req_id} action={prior.get('action')} rc={prior.get('rc')} (idempotent replay restored)")
                else:
                    _, suggested = self.next_seq_info(bump=False)
                    col_act = str(parsed.get("action", "collision"))
                    self.write_receipt(
                        req_id, col_act, 1,
                        f"ID_COLLISION_REJECTED: `{req_id}` already belongs to completed `{prior.get('action')}` (EXIT `{prior.get('rc')}`). "
                        f"Private canonical record for `{req_id}` is preserved untouched; re-sending original payload restores its full receipt. "
                        f"Send this new `{col_act}` request with fresh `request_id`: `{suggested}`.",
                    )
                    self.write_handoff_card()
                    self.log_event(f"req={req_id} action={col_act} rc=1 | ID_COLLISION_REJECTED -> suggest {suggested}")
                processed += 1
                continue

            inflight_path = self.inflight_dir / f"{req_id}.json"
            req_file.replace(inflight_path)
            self.next_seq_info(bump=True, used_req_id=req_id)
            act_name = str(parsed.get("action", "unknown"))
            try:
                rc, out = self.execute_payload(req_id, parsed)
            except Exception as exc:
                rc, out = 1, f"Unhandled error: {exc}"
            self.save_private_receipt(req_id, p_hash, act_name, rc, out)
            self.write_receipt(req_id, act_name, rc, out)
            inflight_path.replace(self.done_dir / f"{req_id}_{uuid.uuid4().hex[:6]}.json")
            self.write_handoff_card()
            elapsed_ms = int((time.monotonic() - t_start) * 1000)
            first_ln = (out.splitlines()[0] if out else "")[:90]
            self.log_event(f"req={req_id} action={act_name} rc={rc} ({elapsed_ms}ms) | {first_ln}")
            processed += 1
        return processed


def find_recorded_base_head(state: pathlib.Path, task_id: str) -> str:
    sd = load_json_dict(state / f"seq_{task_id}.json", {})
    if sd.get("base_head"):
        return str(sd["base_head"])
    for p in sorted(state.glob("seq_*.json")):
        d = load_json_dict(p, {})
        if d.get("base_head"):
            return str(d["base_head"])
    return ""


def run_final_delivery_check(
    repo: pathlib.Path,
    bridge: pathlib.Path,
    state: pathlib.Path,
    verify_cmd: str,
    deps_cmd: str = "",
    task_id: str = "t1",
    base_commit: str = "",
    timeout: float = 240.0,
) -> int:
    repo, bridge, state = repo.resolve(), bridge.resolve(), state.resolve()
    validate_three_dirs(repo, bridge, state)
    (state / "logs").mkdir(parents=True, exist_ok=True)
    p_st = subprocess.run(["git", "status", "--porcelain=v1", "-z", "-uall"], cwd=str(repo), env=git_env(), capture_output=True, timeout=60)
    dirty = []
    toks = p_st.stdout.split(b"\0") if p_st.returncode == 0 else []
    idx_t = 0
    while idx_t < len(toks):
        tk = toks[idx_t]
        if tk and len(tk) >= 4:
            ent = tk.decode("utf-8", errors="surrogateescape")
            xy_s, rel_s = ent[:2], ent[3:]
            if xy_s != "??" or not is_ephemeral_cache_path(rel_s):
                dirty.append(f"{xy_s} {rel_s}")
            if xy_s[0] in {"R", "C"} and (idx_t + 1) < len(toks):
                idx_t += 1
        idx_t += 1
    ok_snap, head_sha, env_mode, detail = verify_committed_head_snapshot(repo, state, verify_cmd, deps_cmd=deps_cmd, timeout=timeout)
    base_sha = base_commit.strip() or find_recorded_base_head(state, task_id)
    diff_hint = f"git diff {base_sha[:12]}..HEAD && git log --oneline {base_sha[:12]}..HEAD" if base_sha else "git show --stat HEAD"
    print(
        f"- 候选提交 (HEAD): {head_sha}\n"
        f"- 基线提交 (BASE): {base_sha or '(未记录，可用 --base 指定)'}\n"
        f"- 检查配方: {verify_cmd} | 隔离模式: {env_mode}\n"
        f"- 干净导出快照结果: {'成功 (exit 0)' if ok_snap else '未通过'}\n"
        f"- 未纳入 HEAD 的工作区变更: {'无' if not dirty else len(dirty)}"
    )
    for dl in dirty[:20]:
        print(f"    {dl}")
    if ok_snap and not dirty:
        print(
            f"\n[验收结论: 候选提交已通过所配检查] 配方 `{verify_cmd}` 已在无工作树软链的独立导出快照 `{head_sha[:12]}` [{env_mode}] 上执行成功；"
            f"自动化检查仅覆盖该命令所测范围，合并前请执行 `{diff_hint}` 审阅业务变更。"
        )
        return 0
    print(f"\n[验收结论: 未通过或存在未提交变更]\n{detail if not ok_snap else '工作区存在未纳入 HEAD 的修改，请先处理后再复检。'}")
    return 1


def main() -> None:
    ap = argparse.ArgumentParser(description="Pure-Gemini Bridge-Isolated Runner V2.1")
    ap.add_argument("mode", nargs="?", default="watch", choices=["watch", "check", "once"])
    ap.add_argument("--repo", default=".", help="Isolated Git worktree path")
    ap.add_argument("--bridge", default="", help="Gemini-mounted mailbox folder (default: ../<repo>-gemini-bridge)")
    ap.add_argument("--state", default="", help="Private state folder (default: ../.<repo>-runner-state)")
    ap.add_argument("--verify", default="none", help="Full verification command")
    ap.add_argument("--quick-verify", default="none", help="Optional quick verification command")
    ap.add_argument("--deps-cmd", default="", help="Optional hermetic dependency install command for snapshot checks (e.g. 'npm ci')")
    ap.add_argument("--task-id", default="t1", help="Task ID prefix")
    ap.add_argument("--base", default="", help="Explicit baseline commit SHA for delivery diff")
    ap.add_argument("--timeout", type=float, default=240.0, help="Command timeout seconds")
    ap.add_argument("--allow-unverified-commit", action="store_true")
    ap.add_argument("--force-rebind", action="store_true", help="Rebind existing state dir to a moved worktree")
    ap.add_argument("--quiet", action="store_true", help="Suppress per-request stdout logs")
    args = ap.parse_args()

    repo = pathlib.Path(args.repo).resolve()
    bridge = pathlib.Path(args.bridge).resolve() if args.bridge else (repo.parent / f"{repo.name}-gemini-bridge").resolve()
    state = pathlib.Path(args.state).resolve() if args.state else (repo.parent / f".{repo.name}-runner-state").resolve()
    if args.mode == "check":
        sys.exit(run_final_delivery_check(repo, bridge, state, args.verify, deps_cmd=args.deps_cmd, task_id=args.task_id, base_commit=args.base, timeout=args.timeout))

    runner = BridgeRunner(
        repo, bridge, state, args.verify, args.quick_verify,
        deps_cmd=args.deps_cmd, task_id=args.task_id,
        allow_unverified_commit=args.allow_unverified_commit,
        cmd_timeout=args.timeout, force_rebind=args.force_rebind, quiet=args.quiet,
    )
    try:
        runner.build_repo_map()
        st0 = runner.run_recipe_verify("full", "startup")
        if args.mode == "once":
            runner.poll_once()
            return
        base_h = runner.ensure_base_head_recorded()
        print(
            f"=== Pure-Gemini Bridge Runner V2.1 ===\n"
            f"[PRIVATE] Code Worktree : {repo} (BASE={base_h[:12]})\n"
            f"[MOUNT IN GEMINI TASK]  : {bridge}\n"
            f"[PRIVATE] Runner State  : {state}\n"
            f"Initial Status: {st0['status']} | Full Recipe: `{args.verify}` | Deps Recipe: `{args.deps_cmd or 'none'}`",
            flush=True,
        )
        prev_meta = compute_metadata_fingerprint(repo)
        while True:
            try:
                if runner.poll_once() == 0:
                    curr_meta = compute_metadata_fingerprint(repo)
                    if curr_meta != prev_meta:
                        prev_meta = curr_meta
                        vst = load_json_dict(runner.vstate_path, {})
                        if vst.get("status") == "PASS" and vst.get("tree_hash") != compute_verify_tree_hash(repo):
                            vst["status"] = "STALE"
                            atomic_write_json(runner.vstate_path, vst)
                        runner.build_repo_map()
                        runner.write_handoff_card()
            except KeyboardInterrupt:
                print("\nStopped.")
                break
            except Exception as exc:
                sys.stderr.write(f"[loop-guard] {exc}\n")
            time.sleep(0.3)
    finally:
        runner.close()


if __name__ == "__main__":
    main()