# Pure-Gemini v4.2.2 Release Notes

## Highlights
Closes all 9 residual real-world Windows & cross-platform edge cases identified in the post-v4.2.1 review:

- **Zero-Elevation Windows Installer (`scripts/install_windows.ps1`)**: Works in both Administrator PowerShell (Scheduled Task) and normal non-elevated PowerShell (automatic `HKCU:\Software\Microsoft\Windows\CurrentVersion\Run` logon autostart + hidden `Start-Process`), and defaults to V4-only on Windows.
- **Pure-Stdlib In-Memory Pre-Audited `extract_git_archive()` & `kill_process_tree()` (`ag_v4_lib/git_ops.py`, `ag_v4_lib/platform_compat.py`)**: Eliminates external `tar` subprocess dependency and pipe deadlocks, validates every tar member and symlink in memory before extraction, supports copy fallback for internal links on unprivileged Windows, and cleans up full process trees via `taskkill /F /T` on timeout.
- **Quote-Aware Windows Stage Tokenizer (`ag_v4_lib/git_ops.py`)**: Handles `--flag="a b"` mid-token quotes and quoted `&&` cleanly while preserving Windows backslashes.
- **Windows/Linux Auto-`STALE` Detection & Windows `reload` Self-Respawn (`ag_v4_lib/kqueue_watcher.py`, `ag_v4_lib/runner_v4.py`, `pure_gemini_supervisor.py`)**: Emits `git_index` / `git_head` / `worktree_root` change events on non-`kqueue` hosts and respawns cleanly after releasing `supervisor.lock` on Windows `reload`.
- **Supervisor `safe_replace` / Junction Alignment, Per-User Windows Python & Friendly Legacy Exit (`ag_v4_lib/supervisor.py`, `pure_gemini_v3.py`, `pure_gemini_runner.py`)**.
