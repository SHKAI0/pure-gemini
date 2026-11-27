# Pure-Gemini v4.2.0 Release Notes

## Highlights
Brings **native Windows support** (zero external PyPI dependencies, Python `>= 3.9`) alongside macOS and Linux:

- **Cross-Platform Compatibility Layer (`ag_v4_lib/platform_compat.py`)**: Unified `lock_file`/`unlock_file` (`fcntl.flock` on POSIX, `msvcrt.locking` on Windows), `real_user_home()`, `file_uri_to_path()` (handling `file:///C:/...`), `hidden_subprocess_kwargs()` (`CREATE_NO_WINDOW`), and Windows trusted system/Chrome discovery.
- **Windows Pipe Streaming & Path Handling (`ag_v4_lib/git_ops.py`, `ag_v4_lib/runner_v4.py`, `ag_v4_lib/supervisor.py`, `ag_v4_lib/ui_probe.py`)**: Threaded pipe reader in `_run_single_argv_bounded()` on Windows, backslash-preserving `parse_command_stages()`, `.venv/Scripts` support, and copy fallback when Windows symlinks are unavailable.
- **Windows Task Scheduler Installer (`scripts/install_windows.ps1`)**: Supports `-Policy standard|turbo`, `-V4Only`, and `-Uninstall` with zero console popups via `pythonw.exe`.
- **Three-OS CI Matrix (`.github/workflows/ci.yml`)**: Adds `windows-latest` alongside `macos-latest` and `ubuntu-latest`, plus `tests/test_v4_windows_compat.py`.
