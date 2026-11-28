"""Registered foreground recipes run under a detached POSIX monitor."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import select
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

if __name__ == "__main__" and not __package__:
    # Isolated interpreter (-I): imports come from this installed runtime.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "ag_v4_lib"

from .activity import ActivityError, operation_lease
from .git_ops import assert_dirs_disjoint, atomic_write_bytes, atomic_write_json, sanitized_snapshot_env
from .platform_compat import IS_WINDOWS, is_symlink_or_junction, lock_file
from .request_metrics import record_request_event

_TIMEOUTS = {"prepare": 600, "build": 600, "dev": 8 * 3600}
_TAIL = 16 * 1024
_RESPONSE = 30_000  # Leave room in the runner's 32,000-character receipt.
_ACTIVE = ("starting", "running")
_STATES = _ACTIVE + ("exited", "failed", "stopped", "timed_out", "interrupted")
_PUBLIC = ("name", "run_id", "state", "started_at", "updated_at", "finished_at", "exit_code", "error")
_RUN_ID = re.compile(r"[0-9a-f]{32}\Z")


def validate_definitions(value: dict) -> dict:
    if not isinstance(value, dict) or any(k not in _TIMEOUTS for k in value):
        raise ValueError("Expected a mapping of prepare, build or dev to argv")
    for argv in value.values():
        if (not isinstance(argv, list) or not 1 <= len(argv) <= 64
                or any(not isinstance(arg, str) or "\0" in arg or len(arg.encode()) > 4096
                       for arg in argv) or not argv[0]):
            raise ValueError("Invalid registered task argv")
    return {name: list(argv) for name, argv in value.items()}


def _directory(path):
    path = Path(path).absolute()
    if ".." in path.parts:
        raise ValueError("Parent traversal in project task directory")
    for part in (path, *path.parents):
        if is_symlink_or_junction(part):
            # macOS exposes these system-wide aliases to its private directories.
            if (sys.platform == "darwin" and part in (Path("/var"), Path("/tmp"))
                    and part.resolve() == Path("/private") / part.name):
                path = part.resolve() / path.relative_to(part)
                continue
            raise ValueError("Unexpected project task directory link")
    return path


@contextmanager
def _pinned_directory(path):
    # Walk without following links. The opened inode remains the cwd even if a
    # workspace directory is renamed between admission and the monitor's exec.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            next_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


def _private(state_dir, create=False):
    directory = _directory(Path(state_dir) / "project-tasks")
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def _open(path, *, lock=False):
    if is_symlink_or_junction(path):
        raise ValueError("Unexpected project task record link")
    flags = os.O_RDWR | os.O_CREAT if lock else os.O_RDONLY
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        os.close(fd)
        raise ValueError("Invalid project task record")
    return os.fdopen(fd, "r+b" if lock else "rb")


def _read(path, limit):
    try:
        with _open(path) as fh:
            data = fh.read(limit + 1)
    except FileNotFoundError:
        return b""
    if len(data) > limit:
        raise ValueError("Oversized project task record")
    return data


def _json(path, limit=4096):
    data = _read(path, limit)
    if not data:
        return {}
    record = json.loads(data)
    if not isinstance(record, dict):
        raise ValueError("Invalid project task record")
    return record


def _definitions(directory):
    return validate_definitions(_json(directory / "definitions.json", 5 * 1024 * 1024))


def load_definitions(state_dir: Path) -> dict:
    """Return the private registration for trusted caller-side policy checks."""
    return _definitions(_private(state_dir))


def configure_tasks(state_dir: Path, definitions: dict) -> None:
    definitions = validate_definitions(definitions)
    directory = _private(state_dir, create=True)
    with _control(directory):
        previous = _definitions(directory)
        for name, argv in previous.items():
            if argv != definitions.get(name) and _snapshot(directory, name)["state"] in _ACTIVE:
                raise ValueError("Stop the active project task before changing its registration")
        atomic_write_json(directory / "definitions.json", definitions)


@contextmanager
def _control(directory, timeout=8.0):
    with _open(directory / "control.lock", lock=True) as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                lock_file(handle)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ValueError("Project task control is busy")
                time.sleep(min(.025, max(0, deadline - time.monotonic())))
        yield


def _mark_changed(directory):
    # A coalescible lifecycle notification, not an execution/replay ledger.
    try:
        atomic_write_json(directory / "changes.json", {"token": uuid.uuid4().hex, "changed_at": time.time()})
    except (OSError, ValueError):
        # The authoritative task record was already written. Notification I/O
        # cannot turn a successful task transition into an execution failure.
        pass


def _publish_record(directory, name, record):
    record["updated_at"] = time.time()
    _mark_changed(directory)
    atomic_write_json(directory / (name + ".json"), record)


def project_task_change_token(state_dir: Path) -> str:
    """Return the last lifecycle notification; log flushes do not change it."""
    directory = _private(state_dir)
    marker_token = 'unavailable'
    try:
        record = _json(directory / "changes.json")
        token = record.get("token", "")
        if isinstance(token, str) and _RUN_ID.fullmatch(token):
            marker_token = token
    except (OSError, ValueError, RecursionError):
        pass
    # Always include the bounded lstat metadata: a previous marker can still be
    # valid after a later notification write failed. Never read task bodies or
    # follow links here; snapshot construction retains their normal validation.
    # Logs do not affect this key.
    observations = []
    for name in _TIMEOUTS:
        try:
            info = (directory / (name + '.json')).lstat()
            observations.append((name, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        except OSError:
            observations.append((name, None))
    return marker_token + ':' + hashlib.sha256(repr(observations).encode('ascii')).hexdigest()


def _record(path, name):
    record = _json(path)
    if record and (record.get("name") != name or record.get("state") not in _STATES
                   or not isinstance(record.get("nonce"), str) or len(record["nonce"]) != 32):
        raise ValueError("Invalid project task state")
    if "run_id" in record and (not isinstance(record["run_id"], str) or not _RUN_ID.fullmatch(record["run_id"])):
        raise ValueError("Invalid project task run identity")
    return record


def _snapshot(directory, name):
    path = directory / (name + ".json")
    record = _record(path, name)
    if record.get("state") in _ACTIVE:
        with _open(directory / (name + ".owner"), lock=True) as owner:
            try:
                lock_file(owner)
            except BlockingIOError:
                pass
            else:
                # Monitor publishes its final state before closing the owner fd.
                record = _record(path, name)
                if record.get("state") in _ACTIVE:
                    record.update(state="interrupted", finished_at=time.time())
                    _publish_record(directory, name, record)
    return record or {"name": name, "state": "idle"}


_PROG_RATIO_RE = re.compile(
    r"(?:(?:frame|frames|step|steps|epoch|epochs|batch|batches|item|items|chunk|chunks|progress|done|completed)\s*[:=#]?\s*(\d{1,7})\s*/\s*(\d{1,7})|\[\s*(\d{1,7})\s*/\s*(\d{1,7})\s*\])",
    re.IGNORECASE,
)
_PROG_PCT_RE = re.compile(
    r"(?:progress|completed|done|rendered|finished)?\s*[:=]?\s*(\d{1,3}(?:\.\d{1,2})?)\s*%",
    re.IGNORECASE,
)


def _fmt_eta(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    mins, rem = divmod(seconds, 60)
    if mins < 60:
        return f"{mins}m{rem}s"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h{mins}m"


def parse_task_progress(log_text: str, started_at: float | None = None, now_ts: float | None = None) -> dict | None:
    """Extract the most recent progress indicator (e.g. `frame 120/240` or `68%`) and compute ETA."""
    if not log_text:
        return None
    lines = [ln.strip() for ln in log_text.splitlines() if ln.strip()][-40:]
    current = None
    total = None
    percent = None
    for line in reversed(lines):
        m = _PROG_RATIO_RE.search(line)
        if m:
            c_str = m.group(1) or m.group(3)
            t_str = m.group(2) or m.group(4)
            c_val, t_val = int(c_str), int(t_str)
            if 0 < c_val <= t_val and t_val >= 2:
                current, total = c_val, t_val
                percent = round(c_val * 100.0 / t_val, 1)
                break
        mp = _PROG_PCT_RE.search(line)
        if mp:
            p_val = float(mp.group(1))
            if 0.0 <= p_val <= 100.0:
                percent = round(p_val, 1)
                break
    if percent is None:
        return None
    out: dict = {"percent": percent}
    if current is not None and total is not None:
        out["current"] = current
        out["total"] = total
    eta_part = ""
    if isinstance(started_at, (int, float)) and started_at > 0:
        now = time.time() if now_ts is None else now_ts
        elapsed = max(0.0, now - float(started_at))
        out["elapsed_seconds"] = round(elapsed, 1)
        if 0.0 < percent < 100.0 and elapsed >= 0.5:
            eta_sec = max(1, int(round(elapsed * (100.0 - percent) / percent)))
            out["eta_seconds"] = eta_sec
            eta_part = f" · ETA ~{_fmt_eta(eta_sec)}"
    if current is not None and total is not None:
        out["label"] = f"{current}/{total} ({percent:.1f}%){eta_part}"
    else:
        out["label"] = f"{percent:.1f}%{eta_part}"
    return out


def _public(record, *, directory: Path | None = None):
    data = {key: record[key] for key in _PUBLIC if key in record}
    if directory is not None and record.get("state") in (set(_ACTIVE) | {"exited", "failed", "timed_out"}):
        name = record.get("name")
        if isinstance(name, str) and name in _TIMEOUTS:
            log_text = ""
            log_path = directory / (name + ".log")
            for _attempt in range(2):
                try:
                    log_text = _read(log_path, _TAIL).decode(errors="replace")
                    break
                except (OSError, ValueError):
                    if _attempt == 0:
                        time.sleep(0.005)
            prog = parse_task_progress(log_text, started_at=record.get("started_at"))
            if prog is not None:
                data["progress"] = prog
    return data


def _all(directory):
    registered = sorted(_definitions(directory))
    result = {}
    for name in _TIMEOUTS:
        record = _snapshot(directory, name)
        if name in registered or record["state"] != "idle":
            result[name] = _public(record, directory=directory)
    return {"registered": registered, "tasks": result}


def project_task_status(state_dir: Path) -> dict:
    directory = _private(state_dir)
    if not directory.exists():
        return {"registered": [], "tasks": {}}
    with _control(directory):
        return _all(directory)


def _reply(record):
    # Escaped controls and replacement characters can expand even a 16 KiB tail.
    if "log" in record:
        log = record["log"]
        low, high = 0, len(log)
        while low < high:
            size = (low + high + 1) // 2
            record["log"] = log[-size:]
            if len(json.dumps(record, ensure_ascii=False).encode()) <= _RESPONSE:
                low = size
            else:
                high = size - 1
        record["log"] = log[-low:] if low else ""
    result = json.dumps(record, ensure_ascii=False)
    if len(result.encode()) > _RESPONSE:
        raise ValueError("Oversized project task response")
    return result


def _wait(directory, name, run_id, seconds):
    began = time.monotonic()
    deadline = began + seconds
    if not directory.exists():
        raise ValueError("Project task has not been started")
    while True:
        # Never hold the control lock while sleeping: stop and other tasks must
        # remain available. Bound lock admission by this query's wait budget.
        with _control(directory, max(0, deadline - time.monotonic())):
            record = _snapshot(directory, name)
            if record.get("run_id") != run_id:
                return 1, _reply({"error_code": "TASK_RUN_CHANGED", "name": name,
                                  "requested_run_id": run_id,
                                  "error": "Requested run is not the current recorded run; no task was started."})
            active = record["state"] in _ACTIVE
            now = time.monotonic()
            if not active or now >= deadline:
                result = _public(record, directory=directory)
                result.update(task_state=record["state"], task_completed=not active,
                              wait_timed_out=active, waited_seconds=round(now - began, 3))
                result["log"] = _read(directory / (name + ".log"), _TAIL).decode(errors="replace")
                return 0, _reply(result)
        time.sleep(min(.05, max(0, deadline - time.monotonic())))


def execute_project_task(payload: dict, *, worktree: Path, state_dir: Path,
                         state_root: Path, isolation: str = "host",
                         approved_argv: list[str] | None = None) -> tuple[int, str]:
    try:
        if not isinstance(payload, dict):
            raise ValueError("Expected project task object")
        op, name = payload.get("op"), payload.get("name")
        allowed = {"op", "name", "run_id", "wait_seconds"} if op == "wait" else {"op", "name"}
        if set(payload) - allowed:
            raise ValueError("Unexpected project task arguments")
        if op not in ("start", "stop", "status", "logs", "wait"):
            raise ValueError("Unknown project task operation")
        if op == "status" and "name" not in payload:
            return 0, _reply(project_task_status(state_dir))
        if not isinstance(name, str) or name not in _TIMEOUTS:
            raise ValueError("Expected project task name")
        if op == "wait":
            run_id, seconds = payload.get("run_id"), payload.get("wait_seconds")
            if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
                raise ValueError("Expected a run_id from a project task start/status result")
            if type(seconds) not in (int, float) or not 0 <= seconds <= 20 or not math.isfinite(seconds):
                raise ValueError("wait_seconds must be a finite number from 0 to 20")
            return _wait(_private(state_dir), name, run_id, float(seconds))
        if op == "start":
            if isolation != "host" or IS_WINDOWS:
                raise ValueError("Project task execution requires POSIX host isolation")
            tree, root = _directory(worktree), _directory(state_root)
            assert_dirs_disjoint(tree, "worktree", root, "state root")
            assert_dirs_disjoint(tree, "worktree", _directory(state_dir), "state")
        directory = _private(state_dir, create=True)
        with _control(directory):
            if op == "start":
                with operation_lease(root, "project_task_start"):
                    record = _start(directory, tree, root, name, approved_argv)
            else:
                record = _snapshot(directory, name)
                if op == "stop" and record["state"] in _ACTIVE:
                    atomic_write_bytes(directory / (name + ".stop"), record["nonce"].encode(), mode=0o600)
                    _mark_changed(directory)
                record = _public(record, directory=directory)
                if op == "logs":
                    tail = _read(directory / (name + ".log"), _TAIL).decode(errors="replace")
                    record["log"] = tail.encode()[-_TAIL:].decode(errors="ignore")
            return 0, _reply(record)
    except (ValueError, OSError, ActivityError, subprocess.SubprocessError) as exc:
        return 1, json.dumps({"error": str(exc)[:512]}, ensure_ascii=True)


def _start(directory, tree, root, name, approved_argv):
    argv = _definitions(directory).get(name)
    if argv is None:
        raise ValueError("Project task is not registered")
    if approved_argv is not None and argv != approved_argv:
        raise ValueError("Project task registration changed after the policy check")
    path = directory / (name + ".json")
    with _open(directory / (name + ".owner"), lock=True) as owner:
        try:
            lock_file(owner)
        except BlockingIOError as exc:
            raise ValueError("Project task already active") from exc
        nonce = uuid.uuid4().hex
        atomic_write_bytes(directory / (name + ".log"), b"", mode=0o600)
        # Public correlation identity is deliberately independent of the private
        # nonce consumed by the monitor's cooperative stop channel.
        _publish_record(directory, name, dict(name=name, state="starting", nonce=nonce,
                                              run_id=uuid.uuid4().hex, started_at=time.time()))
        with _pinned_directory(tree) as tree_fd:
            monitor = subprocess.Popen(
                [sys.executable, "-I", "-B", str(Path(__file__).resolve()), str(directory), str(tree),
                 str(root), name, nonce, str(owner.fileno()), str(tree_fd), str(_TIMEOUTS[name])],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                cwd=str(directory), start_new_session=True, pass_fds=(owner.fileno(), tree_fd),
            )
    # Parent may be a long-lived runner or an ephemeral CLI process.
    threading.Thread(target=monitor.wait, daemon=True).start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        record = _snapshot(directory, name)
        if record["state"] != "starting":
            if not record.get("launched"):
                raise ValueError(record.get("error", "Project task monitor interrupted"))
            return _public(record)
        time.sleep(.02)
    atomic_write_bytes(directory / (name + ".stop"), nonce.encode(), mode=0o600)
    raise ValueError("Project task monitor did not acknowledge startup")


# The guardian leads a fresh process group. Its own PID anchors that group until
# reaped. EOF on the monitor's private pipe also cleans up after a monitor crash.
_GUARD = ("import os,select,signal,sys,time; "
          "select.select([sys.stdin],[],[],max(0,float(sys.argv[1])-time.monotonic())); "
          "os.killpg(os.getpgrp(),signal.SIGKILL)")


def _run(directory, tree, name, record, argv, lease, owner_fd, timeout):
    path = directory / (name + ".json")
    stop_path = directory / (name + ".stop")
    log_path = directory / (name + ".log")
    nonce = record["nonce"].encode()
    env = sanitized_snapshot_env([tree, directory.parent])
    deadline = time.monotonic() + timeout
    # Give the crash-backup guardian a small cushion past `deadline` so it never
    # kills its own process group before `child`'s `preexec_fn=setpgid` runs on slow hosts.
    guard = subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", _GUARD, str(deadline + 0.35)], stdin=subprocess.PIPE,
        preexec_fn=os.setpgrp, pass_fds=(owner_fd, lease.fileno()),
    )
    child = None
    try:
        if _read(stop_path, 64) == nonce:
            return "stopped", None
        if time.monotonic() >= deadline:
            return "timed_out", None
        child = subprocess.Popen(
            argv, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            preexec_fn=lambda: os.setpgid(0, guard.pid),
        )
        record.update(state="running", launched=True)
        _publish_record(directory, name, record)
        leader_exited = False
        last_flush, next_check = 0.0, 0.0
        tail = bytearray()
        dirty, eof = False, False
        state = "exited"
        while True:
            now = time.monotonic()
            if now >= next_check:
                if _read(stop_path, 64) == nonce:
                    state = "stopped"
                    break
                if now >= deadline:
                    state = "timed_out"
                    break
                if child.poll() is not None:
                    # Drain any buffered final output; a still-writing descendant
                    # must not keep the finished foreground job open indefinitely.
                    if leader_exited:
                        break
                    leader_exited = True
                next_check = now + .05
            if dirty and now - last_flush >= .12:
                atomic_write_bytes(log_path, bytes(tail), mode=0o600)
                last_flush, dirty = now, False
            if eof:
                if child.poll() is not None:
                    break
                time.sleep(.025)
            elif select.select([child.stdout], [], [], .05)[0]:
                chunk = os.read(child.stdout.fileno(), 65536)
                if chunk:
                    tail.extend(chunk)
                    del tail[:-_TAIL]
                    dirty = True
                else:
                    eof = True
            elif child.poll() is not None:
                # The leader exited; don't wait on a descendant holding stdout.
                break
        if state == "exited" and time.monotonic() >= deadline:
            state = "timed_out"
        if dirty:
            atomic_write_bytes(log_path, bytes(tail), mode=0o600)
    finally:
        # An unreaped, direct child owns this group. No persisted PID is consumed.
        try:
            os.killpg(guard.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Darwin reports EPERM when the guardian has already killed the group
            # at its own deadline and only zombies remain.
            if guard.poll() is None:
                raise
        finally:
            guard.stdin.close()
            guard.wait()
            if child is not None:
                child.stdout.close()
                # A foreground executable can change its own process group.
                child.kill()
                child.wait()
    if state == "exited" and child.returncode != 0:
        state = "failed"
    return state, child.returncode


def _monitor(args):
    directory, tree, root = map(Path, args[:3])
    name, nonce, owner_text, tree_text, timeout_text = args[3:]
    os.fchdir(int(tree_text))
    os.close(int(tree_text))
    path = directory / (name + ".json")
    with os.fdopen(int(owner_text), "r+b") as owner:
        record = _json(path)
        if record.get("nonce") != nonce:
            return
        try:
            with operation_lease(root, "project_task_monitor") as lease:
                definitions = _definitions(directory)
                argv = definitions.get(name)
                if argv is None:
                    raise ValueError("Project task is not registered")
                stage_started = time.monotonic_ns()
                try:
                    state, code = _run(directory, tree, name, record, argv, lease, owner.fileno(),
                                       min(float(timeout_text), _TIMEOUTS[name]))
                finally:
                    run_id = record.get('run_id')
                    if isinstance(run_id, str) and _RUN_ID.fullmatch(run_id):
                        record_request_event(directory.parent, 'task_' + run_id, 'stage_end',
                                             duration_ns=time.monotonic_ns() - stage_started, stage=name)
                record.update(state=state, exit_code=code)
        except (ActivityError, ValueError, OSError, subprocess.SubprocessError) as exc:
            record.update(state="failed", error="Project task monitor failed (" + type(exc).__name__ + ")")
        finally:
            record["finished_at"] = time.time()
            _publish_record(directory, name, record)


if __name__ == "__main__":
    _monitor(sys.argv[1:])
