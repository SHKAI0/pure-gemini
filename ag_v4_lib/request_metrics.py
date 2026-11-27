"""Best-effort, bounded request timings; never an execution authority.

Records contain only fixed metadata. Platforms without directory-relative,
no-follow file operations skip diagnostics rather than weaken path boundaries.
An unavailable/busy diagnostic store must not affect the request being timed.
"""
from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .platform_compat import lock_file

_EVENTS = frozenset(('pickup', 'execution_start', 'stage_end',
                     'execution_end', 'receipt_publish'))
_STAGES = frozenset(('', 'verify', 'full', 'quick', 'prepare', 'build', 'dev',
                     'browser', 'checkpoint', 'test_impact', 'project_task',
                     'slot_dispatch', 'ui_probe'))
_REQUEST_ID = re.compile(r'[A-Za-z0-9_.-]{1,64}\Z')
_MAX_BYTES = 1024 * 1024
_LOCK_WAIT = 0.1
_SESSION_NONCE = uuid.uuid4().hex
_LOG_NAMES = ('requests.jsonl', 'requests.jsonl.1', 'requests.jsonl.2')
_SUPPORTED = (os.name == 'posix' and hasattr(os, 'O_NOFOLLOW')
              and os.open in os.supports_dir_fd and os.mkdir in os.supports_dir_fd
              and os.rename in os.supports_dir_fd and os.stat in os.supports_dir_fd)


def _owned(st, *, directory=False, private=False):
    correct_type = stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)
    if (not correct_type or st.st_uid != os.getuid()
            or st.st_mode & (0o077 if private else 0o022)
            or (not directory and st.st_nlink != 1)):
        raise ValueError('Unsafe diagnostic object')


def _normal_path(state_dir):
    path = Path(state_dir).absolute()
    if '..' in path.parts:
        raise ValueError('Unsafe diagnostic path')
    # These are macOS system aliases, not user-controlled workspace links.
    for alias in (Path('/var'), Path('/tmp')):
        if (sys.platform == 'darwin' and alias in path.parents
                and alias.is_symlink() and alias.resolve() == Path('/private') / alias.name):
            path = Path('/private') / alias.name / path.relative_to(alias)
    return path


@contextmanager
def _metrics_directory(state_dir):
    path = _normal_path(state_dir)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        _owned(os.fstat(fd), directory=True)
        try:
            os.mkdir('metrics', mode=0o700, dir_fd=fd)
        except FileExistsError:
            pass
        child = os.open('metrics', flags, dir_fd=fd)
        os.close(fd)
        fd = child
        _owned(os.fstat(fd), directory=True, private=True)
        yield fd
    finally:
        os.close(fd)


def _file(fd, name, *, create=False):
    flags = os.O_RDWR | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
    if create:
        try:
            file_fd = os.open(name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
        except FileExistsError:
            file_fd = os.open(name, flags, dir_fd=fd)
    else:
        file_fd = os.open(name, flags, dir_fd=fd)
    try:
        _owned(os.fstat(file_fd), private=True)
        return os.fdopen(file_fd, 'r+b', buffering=0)
    except Exception:
        os.close(file_fd)
        raise


def _validate_logs(fd):
    for name in _LOG_NAMES:
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        _owned(st, private=True)


def _rotate(fd):
    # Every log was checked under the exclusive diagnostic lock. Operations are
    # relative to the opened private directory, never a path re-resolution.
    try:
        os.unlink(_LOG_NAMES[2], dir_fd=fd)
    except FileNotFoundError:
        pass
    for source, destination in ((_LOG_NAMES[1], _LOG_NAMES[2]),
                                (_LOG_NAMES[0], _LOG_NAMES[1])):
        try:
            os.rename(source, destination, src_dir_fd=fd, dst_dir_fd=fd)
        except FileNotFoundError:
            pass


def _append(fd, line):
    with _file(fd, 'events.lock', create=True) as lock:
        deadline = time.monotonic() + _LOCK_WAIT
        while True:
            try:
                lock_file(lock, blocking=False)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                time.sleep(min(0.002, remaining))
        _validate_logs(fd)
        with _file(fd, _LOG_NAMES[0], create=True) as log:
            size = os.fstat(log.fileno()).st_size
        if size + len(line) > _MAX_BYTES:
            _rotate(fd)
        with _file(fd, _LOG_NAMES[0], create=True) as log:
            offset = os.lseek(log.fileno(), 0, os.SEEK_END)
            try:
                view = memoryview(line)
                while view:
                    written = os.write(log.fileno(), view)
                    if written <= 0:
                        raise OSError('Incomplete diagnostic write')
                    view = view[written:]
            except Exception:
                # Avoid leaving a partial JSON line after a short/disk-full write.
                os.ftruncate(log.fileno(), offset)
                raise


def record_request_event(state_dir: Path, request_id: str, event: str, *,
                         duration_ns: int | None = None, stage: str = '') -> None:
    """Record one event if metadata and the private store can be safely used.

    Dropped diagnostics (unsupported platform, invalid metadata, permission or
    I/O failure, or 100 ms lock contention) are silent and never fail the task.
    This function creates only ``metrics/`` beneath an existing state directory.
    """
    try:
        if (not _SUPPORTED or not isinstance(request_id, str)
                or not _REQUEST_ID.fullmatch(request_id)
                or not isinstance(event, str) or event not in _EVENTS
                or not isinstance(stage, str) or stage not in _STAGES
                or (duration_ns is not None and
                    (type(duration_ns) is not int or not 0 <= duration_ns <= 2 ** 63 - 1))):
            return
        pid = os.getpid()
        record = dict(request_id=request_id, event=event, wall_time_ns=time.time_ns(),
                      monotonic_ns=time.monotonic_ns(), pid=pid,
                      session_id=f'{pid}-{_SESSION_NONCE}')
        if duration_ns is not None:
            record['duration_ns'] = duration_ns
        if stage:
            record['stage'] = stage
        line = (json.dumps(record, ensure_ascii=True, separators=(',', ':')) + '\n').encode('ascii')
        if len(line) > _MAX_BYTES:
            return
        with _metrics_directory(state_dir) as fd:
            _append(fd, line)
    except Exception:
        # Metadata is optional; callers must never depend on diagnostic storage.
        return
