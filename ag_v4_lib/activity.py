"""Multiprocess operation and maintenance admission in the private runner state.

The short registry lock serializes admission, enumeration and removal. Each
admitted owner keeps its own OS-locked file until exit. After a crash the OS
releases that lock, so no PID reuse, stale timeout or process killing is needed.
"""
from __future__ import annotations

import errno
import os
import re
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .platform_compat import is_symlink_or_junction, lock_file


class ActivityError(RuntimeError):
    """Admission was refused."""


class MaintenanceBusy(ActivityError):
    """A live operation or maintenance owner prevents admission."""


class ActivityUnknown(ActivityError):
    """The activity registry cannot be verified."""


_LOCAL = threading.local()
_RECORD = re.compile(r"(operation|maintenance)-[0-9a-f]{32}")


def _open_record(path, create=False, exclusive=False):
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    if is_symlink_or_junction(path):
        raise ActivityUnknown("Unexpected activity record link")
    if create:
        flags |= os.O_CREAT
    if exclusive:
        flags |= os.O_EXCL
    fd = os.open(path, flags, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ActivityUnknown("Invalid activity record")
    return os.fdopen(fd, "r+b")


def _try_lock(handle):
    try:
        lock_file(handle)
        return True
    except BlockingIOError as exc:
        error = exc.__cause__ or exc
        if error.errno not in (errno.EAGAIN, errno.EACCES, errno.EDEADLK):
            raise ActivityUnknown("Could not verify activity lock") from exc
        return False


@contextmanager
def _registry(state_root):
    directory = Path(state_root) / "activity-v1"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if is_symlink_or_junction(directory):
            raise ActivityUnknown("Unexpected activity directory link")
        handle = _open_record(directory / "registry.lock", create=True)
    except OSError as exc:
        raise ActivityUnknown("Activity directory is unavailable") from exc
    with handle:
        deadline = time.monotonic() + 2
        while not _try_lock(handle):
            if time.monotonic() >= deadline:
                raise ActivityUnknown("Activity registry is unavailable")
            time.sleep(0.01)
        try:
            yield directory
        except OSError as exc:
            raise ActivityUnknown("Could not verify activity records") from exc


def activation_journal(state_root: Path) -> Path:
    """Path shared by admission and the guarded activation transaction."""
    return Path(state_root) / "companion-activation-v1.json"


def _reap_if_unlocked(path):
    # A POSIX fork can retain an inherited lock after its original owner exits.
    with _open_record(path) as handle:
        abandoned = _try_lock(handle)
    if abandoned:
        path.unlink()
    return abandoned


def _scan(directory):
    count, maintenance = 0, False
    for path in directory.iterdir():
        if path.name == "registry.lock":
            continue
        record = _RECORD.fullmatch(path.name)
        if not record:
            raise ActivityUnknown("Unrecognized activity record")
        if _reap_if_unlocked(path):
            continue
        if record[1] == "maintenance":
            maintenance = True
        else:
            count += 1
    journal = activation_journal(directory.parent)
    try:
        mode = journal.lstat().st_mode
        if not stat.S_ISREG(mode) or is_symlink_or_junction(journal):
            raise ActivityUnknown("Invalid activation recovery file")
        recovery_pending = True
    except FileNotFoundError:
        recovery_pending = False
    return dict(busy=bool(count or maintenance or recovery_pending), active_count=count,
                maintenance=maintenance, recovery_pending=recovery_pending, unknown=False)


def activity_status(state_root: Path) -> dict:
    """Return safe aggregate metadata. An unverifiable registry always reports busy."""
    try:
        with _registry(state_root) as directory:
            return _scan(directory)
    except (ActivityError, OSError):
        return dict(busy=True, active_count=0, maintenance=False, recovery_pending=False, unknown=True)


@contextmanager
def _lease(state_root, kind):
    if not hasattr(_LOCAL, "leases"):
        _LOCAL.leases = set()
    try:
        key = (os.getpid(), Path(state_root).resolve(), kind)
    except (OSError, RuntimeError) as exc:
        raise ActivityUnknown("Activity directory is unavailable") from exc
    if key in _LOCAL.leases:
        yield
        return
    with _registry(state_root) as directory:
        status = _scan(directory)
        if (status["maintenance"] or (kind == "maintenance" and status["active_count"])
                or (kind == "operation" and status["recovery_pending"])):
            raise MaintenanceBusy("Active work or maintenance is in progress")
        path = directory / (kind + "-" + uuid.uuid4().hex)
        handle = _open_record(path, create=True, exclusive=True)
        try:
            if not _try_lock(handle):
                raise ActivityUnknown("Could not claim activity record")
        except BaseException:
            handle.close()
            raise
    _LOCAL.leases.add(key)
    try:
        yield handle
    finally:
        _LOCAL.leases.discard(key)
        try:
            with _registry(state_root):
                handle.close()
                _reap_if_unlocked(path)
        finally:
            handle.close()


def operation_lease(state_root: Path, action: str):
    """Admit one operation; nested operations in this thread share its lease."""
    return _lease(state_root, "operation")


def maintenance_guard(state_root: Path):
    """Admit exclusive maintenance only if no operation is active."""
    return _lease(state_root, "maintenance")
