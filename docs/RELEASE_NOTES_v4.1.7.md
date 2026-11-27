# Pure-Gemini v4.1.7 Release Notes

## Highlights
Closes all 5 concrete engineering & security findings (**2 `[P1]` + 2 `[P2]` + 1 `[P3]`**) surfaced by the Round-6 deep source-code review, and expands the Chinese usage manual:

- **Named-Remote-Only `git push / fetch / pull` in `host_exec` (`ag_v4_lib/supervisor.py`)**: Rejects direct external URLs (`https://`, `http://`, `ssh://`, `git@`, `file:`, `ext::`) in `check_argv_safety()` so `host_exec` cannot bypass `gh_create_private` protections by pushing directly to arbitrary external repositories.
- **Strict `file://` DNS Isolation in `probe_ui` (`ag_v4_lib/ui_probe.py`)**: Uses `FILE_HOST_RESOLVER_ISOLATION_FLAG` (`MAP * ~NOTFOUND`, blocking even `localhost` / `127.0.0.1` / `::1`) when probing local `file://` targets to prevent runtime JS SSRF against local services, and adds `--disable-background-networking` + `--disable-sync`.
- **Extended macOS Seatbelt Credential Read-Denies (`ag_v4_lib/supervisor.py`)**: Adds `deny file-read*` rules for `~/.kube`, `~/.docker`, `~/.config/gcloud`, `~/.netrc`, `~/.git-credentials`, `~/.npmrc`, `~/.pypirc`, `~/.zsh_history`, and `~/.bash_history`.
- **Installer Policy Mode Flag (`scripts/install_autonomy.sh`)**: Supports `--policy standard|turbo` when registering the macOS LaunchAgent.
- **Batched SQLite FTS5 Writes & Complete V4.1.7 Usage Guide (`ag_v4_lib/sqlite_index.py`, `docs/Pure_Gemini_V4_Manual_CN.md`, `README.md`)**: Switches FTS5 indexing to `executemany()` and documents end-to-end setup, policy modes, supervisor/slot workflows, and troubleshooting (`40/40` zero-warning tests passing on Python 3.9–3.14).
