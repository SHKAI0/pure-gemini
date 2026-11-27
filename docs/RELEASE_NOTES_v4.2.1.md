# Pure-Gemini v4.2.1 Release Notes

## Highlights
Closes every concrete P1/P2/P3 finding from our 3-agent Round-1 Windows security, runtime, and CI/docs audit:

- **Windows Security Guardrails (`ag_v4_lib/supervisor.py`, `ag_v4_lib/git_ops.py`, `ag_v4_lib/ui_probe.py`)**: Blocks Windows shells/LOLBins (`cmd`, `powershell`, `pwsh`, `mshta`, `rundll32`, etc.), normalizes `.exe`/`.cmd`/`.bat`/`.com`/`.ps1` suffixes and rejects `C:exe` drive prefixes, closes backslash `..\` / `sub\.env` / `.GIT/config` / UNC / drive-letter / `//attacker/share` SMB escapes, detects NTFS junctions, and narrows `C:\ProgramData` to `C:\ProgramData\chocolatey`.
- **Windows Runtime Reliability (`ag_v4_lib/platform_compat.py`, `ag_v4_lib/git_ops.py`, `ag_v4_lib/runner_v4.py`, `ag_v4_lib/kqueue_watcher.py`, `ag_v4_lib/ui_probe.py`)**: Fixes `msvcrt` blocking lock 10s cap, `file_uri_to_path` double-`unquote`, `WinError 5/32` replace/cleanup errors, UTF-8 decoding on non-UTF-8 Windows locales, `.as_posix()` in `rollback_epoch`, and `.venv/Scripts` discovery.
- **Installer, CI & Docs (`scripts/install_windows.ps1`, `.github/workflows/ci.yml`, `docs/Pure_Gemini_V4_Manual_CN.md`, `README.md`)**: Filters out `WindowsApps` fake Python aliases, cleanly stops prior Supervisor processes on reinstall/uninstall, expands `windows-latest` CI to include `test_v4_hardening_round6.py`, and clarifies Windows/Linux Seatbelt boundaries.
