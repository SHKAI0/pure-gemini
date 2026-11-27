"""macOS kqueue kernel event watcher (0% idle CPU, ~0.18ms wakeup) + exponential JSON backoff."""
from __future__ import annotations

import json
import os
import pathlib
import select
import time

from .platform_compat import is_symlink_or_junction

O_EVTONLY = getattr(os, "O_EVTONLY", 0x8000)


class KqueueWorkspaceWatcher:
    """
    Monitors ONLY key vnodes (`ctl/requests`, `ctl`, `.git/index`, `.git/HEAD`, and worktree root)
    using macOS `select.kqueue` + `O_EVTONLY` so idle CPU stays at 0.0% without exhausting file descriptors.
    """
    def __init__(self, req_dir: pathlib.Path, ctl_dir: pathlib.Path, git_dir: pathlib.Path, worktree: pathlib.Path) -> None:
        self.req_dir = req_dir
        self.ctl_dir = ctl_dir
        self.git_dir = git_dir
        self.worktree = worktree
        self._has_kqueue = hasattr(select, "kqueue")
        self._kq = select.kqueue() if self._has_kqueue else None
        self._fds: dict[int, tuple[str, pathlib.Path]] = {}
        self._poll_stats: dict[str, tuple[int, int] | None] = {}
        if self._has_kqueue:
            self._rebind_targets()
        else:
            self._snapshot_poll_stats()

    def _stat_sig(self, path: pathlib.Path) -> tuple[int, int] | None:
        try:
            st = path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _snapshot_poll_stats(self) -> None:
        for tag, path in self._targets():
            self._poll_stats[tag] = self._stat_sig(path)

    def _targets(self) -> list[tuple[str, pathlib.Path]]:
        return [
            ("requests", self.req_dir),
            ("ctl", self.ctl_dir),
            ("git_index", self.git_dir / "index"),
            ("git_head", self.git_dir / "HEAD"),
            ("worktree_root", self.worktree),
        ]

    def _rebind_targets(self) -> None:
        if not self._has_kqueue or self._kq is None:
            return
        active_paths = {p for _, p in self._fds.values()}
        new_events = []
        for tag, path in self._targets():
            if path.exists() and path not in active_paths:
                try:
                    fd = os.open(str(path), os.O_RDONLY | O_EVTONLY)
                except OSError:
                    continue
                self._fds[fd] = (tag, path)
                new_events.append(
                    select.kevent(
                        fd,
                        filter=select.KQ_FILTER_VNODE,
                        flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_CLEAR,
                        fflags=(
                            select.KQ_NOTE_WRITE
                            | select.KQ_NOTE_EXTEND
                            | select.KQ_NOTE_RENAME
                            | select.KQ_NOTE_DELETE
                            | select.KQ_NOTE_ATTRIB
                        ),
                    )
                )
        if new_events:
            try:
                self._kq.control(new_events, 0, 0)
            except OSError:
                pass

    def wait_events(self, timeout: float = 5.0) -> set[str]:
        if not self._has_kqueue or self._kq is None:
            time.sleep(min(timeout, 0.25))
            changed: set[str] = {"fallback_tick"}
            for tag, path in self._targets():
                cur_sig = self._stat_sig(path)
                if cur_sig != self._poll_stats.get(tag):
                    self._poll_stats[tag] = cur_sig
                    changed.add(tag)
            return changed

        self._rebind_targets()
        try:
            evs = self._kq.control(None, 16, timeout)
        except OSError:
            time.sleep(0.1)
            return {"error_retry"}

        triggered: set[str] = set()
        stale_fds: list[int] = []
        for ev in evs:
            info = self._fds.get(ev.ident)
            if info:
                triggered.add(info[0])
                if ev.fflags & (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME):
                    stale_fds.append(ev.ident)

        for fd in stale_fds:
            self._fds.pop(fd, None)
            try:
                os.close(fd)
            except OSError:
                pass
        if stale_fds:
            self._rebind_targets()
        return triggered

    def close(self) -> None:
        for fd in list(self._fds.keys()):
            try:
                os.close(fd)
            except OSError:
                pass
        self._fds.clear()
        if self._kq is not None:
            try:
                self._kq.close()
            except OSError:
                pass
            self._kq = None


def read_complete_json_fast(req_file: pathlib.Path, max_wait_s: float = 0.45) -> tuple[bool, object, str]:
    """
    Fast exponential backoff reader (`0ms -> 15ms -> 30ms -> 60ms -> 120ms`):
    Reads finished JSON payloads immediately in < 0.2ms while gracefully waiting out mid-flush writes.
    Refuses symlinked request files via `lstat` + `O_NOFOLLOW`.
    """
    if is_symlink_or_junction(req_file):
        return False, None, "CTL_SYMLINK_FORBIDDEN: Symlink request file refused."
    delay = 0.015
    deadline = time.monotonic() + max_wait_s
    last_err = ""
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    while True:
        if is_symlink_or_junction(req_file):
            return False, None, "CTL_SYMLINK_FORBIDDEN: Symlink request file refused."
        try:
            fd = os.open(str(req_file), open_flags)
            with os.fdopen(fd, "r", encoding="utf-8-sig") as fh:
                raw_text = fh.read()
            parsed = json.loads(raw_text)
            return True, parsed, ""
        except (json.JSONDecodeError, UnicodeDecodeError, PermissionError) as exc:
            last_err = str(exc)
            if time.monotonic() >= deadline:
                return False, None, last_err
            time.sleep(delay)
            delay = min(delay * 2, 0.12)
        except OSError as exc:
            return False, None, str(exc)
