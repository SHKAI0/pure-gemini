"""Cross-platform OS compatibility layer (macOS / Linux / Windows) using Python stdlib only."""
from __future__ import annotations

import os
import pathlib
import shutil
import stat
import subprocess
import sys
import time
import urllib.parse
import urllib.request

IS_WINDOWS = os.name == "nt" or sys.platform == "win32"

if IS_WINDOWS:
    import msvcrt  # type: ignore[import-not-found]
else:
    import fcntl
    import pwd


def real_user_home() -> pathlib.Path:
    """Resolve the real user home directory (immune to sandboxed `$HOME` redirection on macOS)."""
    if IS_WINDOWS:
        for env_key in ("USERPROFILE", "HOME"):
            raw = os.environ.get(env_key, "").strip()
            if raw:
                try:
                    return pathlib.Path(raw).resolve()
                except OSError:
                    pass
        return pathlib.Path.home().resolve()
    try:
        return pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except Exception:
        return pathlib.Path.home().resolve()


_WIN_LOCK_OFFSET = 0x40000000


def configure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 on Windows so Chinese/Unicode CLI output never hits `cp1252` `UnicodeEncodeError`."""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def lock_file(fh, blocking: bool = False) -> None:
    """
    Acquire an exclusive file lock; raises `BlockingIOError` if already held when non-blocking.
    On Windows, locks a 1-byte virtual range at `0x40000000` (beyond EOF) so JSON metadata at offset 0
    remains readable without `ERROR_LOCK_VIOLATION`, and polls `LK_NBLCK` when `blocking=True`.
    """
    if IS_WINDOWS:
        while True:
            try:
                os.lseek(fh.fileno(), _WIN_LOCK_OFFSET, os.SEEK_SET)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                os.lseek(fh.fileno(), 0, os.SEEK_SET)
                return
            except OSError as exc:
                if not blocking:
                    raise BlockingIOError(str(exc)) from exc
                time.sleep(0.05)
    else:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        fcntl.flock(fh.fileno(), flags)


def unlock_file(fh) -> None:
    """Release a file lock acquired via `lock_file`."""
    if fh is None or fh.closed:
        return
    if IS_WINDOWS:
        try:
            os.lseek(fh.fileno(), _WIN_LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            os.lseek(fh.fileno(), 0, os.SEEK_SET)
        except OSError:
            pass
    else:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass


def safe_chmod(path: pathlib.Path, mode: int) -> None:
    """Best-effort POSIX chmod; no-op on Windows where ACLs govern permissions."""
    if IS_WINDOWS:
        return
    try:
        os.chmod(path, stat.S_IMODE(mode))
    except OSError:
        pass


def is_world_writable(st: os.stat_result) -> bool:
    """Check POSIX world-writable bit (not meaningful on Windows)."""
    if IS_WINDOWS:
        return False
    return (st.st_mode & stat.S_IWOTH) != 0


def is_symlink_or_junction(path: pathlib.Path) -> bool:
    """Detect symlinks on all OSes plus NTFS directory junctions / reparse points on Windows."""
    try:
        if path.is_symlink():
            return True
        if IS_WINDOWS:
            isjunc = getattr(os.path, "isjunction", None)
            if callable(isjunc) and isjunc(str(path)):
                return True
            st = path.lstat()
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
            if bool(getattr(st, "st_file_attributes", 0) & reparse_flag):
                return True
    except OSError:
        return False
    return False


def safe_replace(src: pathlib.Path, dst: pathlib.Path, retries: int = 8) -> None:
    """Atomic rename/replace with transient sharing-violation retry on Windows (`WinError 5/32`)."""
    delay = 0.02
    for attempt in range(max(1, retries)):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if not IS_WINDOWS or attempt + 1 >= retries:
                raise
            time.sleep(delay)
            delay = min(delay * 1.5, 0.12)


def rmtree_robust(path: pathlib.Path) -> None:
    """Remove a directory tree cleanly even when read-only files exist (e.g. Windows `.git` objects)."""
    if not path.exists() and not path.is_symlink():
        return

    def _handle_err(func, target_p, _exc_info):
        try:
            os.chmod(target_p, stat.S_IWRITE | stat.S_IREAD)
            func(target_p)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_handle_err)
    else:
        shutil.rmtree(path, onerror=_handle_err)


def file_uri_to_path(uri: str) -> pathlib.Path:
    """Convert a `file://` URI into a local `pathlib.Path` on both POSIX and Windows (`file:///C:/...`)."""
    parsed = urllib.parse.urlparse(uri)
    if IS_WINDOWS:
        # `nturl2path.url2pathname` already performs percent-unquoting; do not double-unquote.
        win_path = urllib.request.url2pathname(parsed.path or "")
        if parsed.netloc and parsed.netloc.lower() not in {"", "localhost"}:
            win_path = f"\\\\{parsed.netloc}{win_path}"
        return pathlib.Path(win_path)
    return pathlib.Path(urllib.parse.unquote(parsed.path or ""))


def hidden_subprocess_kwargs() -> dict:
    """Extra `subprocess.Popen`/`subprocess.run` kwargs to avoid console popups on Windows."""
    if IS_WINDOWS:
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": create_no_window}
    return {}


def kill_process_tree(proc: subprocess.Popen) -> None:
    """Terminate `proc` and (on Windows) its entire descendant tree so inherited stdout pipes do not hang."""
    if IS_WINDOWS:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
                **hidden_subprocess_kwargs(),
            )
        except Exception:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def trusted_system_bin_dirs() -> tuple[pathlib.Path, ...]:
    """System/package-manager directories allowed for `resolve_trusted_host_binary`."""
    if IS_WINDOWS:
        pf = pathlib.Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        pf86 = pathlib.Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        sys_root = pathlib.Path(os.environ.get("SystemRoot", r"C:\Windows"))
        prog_data = pathlib.Path(os.environ.get("ProgramData", r"C:\ProgramData"))
        cands = [
            pf / "Git" / "cmd",
            pf / "Git" / "bin",
            pf / "Git" / "usr" / "bin",
            pf / "GitHub CLI",
            pf86 / "Git" / "cmd",
            pf86 / "GitHub CLI",
            pf / "ripgrep",
            prog_data / "chocolatey" / "bin",
            sys_root / "System32",
        ]
        py_dir = pathlib.Path(sys.executable).resolve().parent
        cands.append(py_dir)
        return tuple(cands)
    return (
        pathlib.Path("/opt/homebrew/bin"),
        pathlib.Path("/opt/homebrew/sbin"),
        pathlib.Path("/usr/local/bin"),
        pathlib.Path("/", "usr", "bin"),
        pathlib.Path("/", "bin"),
    )


def trusted_install_prefixes() -> tuple[pathlib.Path, ...]:
    """Canonical root prefixes trusted for resolved host binaries."""
    if IS_WINDOWS:
        pf = pathlib.Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        pf86 = pathlib.Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        sys_root = pathlib.Path(os.environ.get("SystemRoot", r"C:\Windows"))
        prog_data = pathlib.Path(os.environ.get("ProgramData", r"C:\ProgramData"))
        py_root = pathlib.Path(sys.executable).resolve().parent
        return (pf, pf86, sys_root, prog_data / "chocolatey", py_root)
    return (
        pathlib.Path("/opt/homebrew"),
        pathlib.Path("/usr/local"),
        pathlib.Path("/", "usr"),
        pathlib.Path("/", "bin"),
        pathlib.Path("/Library/Developer/CommandLineTools"),
        pathlib.Path("/Applications/Xcode.app"),
    )


def windows_chromium_candidates() -> list[pathlib.Path]:
    """Standard Chrome / Edge / Brave executable paths on Windows."""
    if not IS_WINDOWS:
        return []
    pf = pathlib.Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    pf86 = pathlib.Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    local_app = pathlib.Path(os.environ.get("LOCALAPPDATA", str(real_user_home() / "AppData" / "Local")))
    return [
        pf / "Google" / "Chrome" / "Application" / "chrome.exe",
        pf86 / "Google" / "Chrome" / "Application" / "chrome.exe",
        local_app / "Google" / "Chrome" / "Application" / "chrome.exe",
        pf86 / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        pf / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        pf / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
        local_app / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
    ]
