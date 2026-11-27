# Pure-Gemini v4.1.5 Release Notes

## Highlights
Closes all 16 findings (**5 `[P1]` + 7 `[P2]` + 4 `[P3]`**) from the Round-4 zero-context full-codebase audit across V4, in-repo V2.1/V3.0 compatibility runners, installers, benchmarks, and documentation:

- **Seatbelt Runtime, `~/.local`/`~/.cargo` & Worktree `.git` Pointer Containment**: Locks `RUNTIME_PKG_DIR`, `~/.local`, `~/.cargo`, worktree `.git` pointer files, `.git/(hooks|info)`, `.git/config*`, and `.git/worktrees/*/(config|commondir|gitdir)`.
- **Isolated `probe_ui` Stage 1 & Stage 2**: Removes `--allow-file-access-from-files`, restricts HTTP targets to loopback (`localhost` / `127.0.0.1` / `::1`), and halts before Stage 2 when `[ASSET_ESCAPE]` is detected.
- **Tracked `vendor/` / `build/` / `target/` / `dist/` Fidelity**: Preserves Git-tracked files inside common build/vendor directory names across `FastTreeHasher`, `checkpoint`, and `rollback_epoch` `.tar` backups.
- **Hardened `standard` Policy & `check_argv_safety`**: Normalizes Go/pytest flags, re-verifies persisted `slot_config.json` recipes on `slot_dispatch`, and expands `gh` / `rg` / `git` / `python -m pytest` flag containment.
- **Reliability & DX Upgrades**: Preserves active virtualenv/CI `PATH` precedence in `host_breakout_env()`, self-heals cleared `pre_existing_staged` locks, adds `GlobalSupervisor` `inflight` recovery & `0o600` streaming logs, parses `tsconfig.json` URLs/globs lexically, enables `PRAGMA busy_timeout = 5000` + signature-disambiguated `search_code()`, escapes `<`/`>`/`&` in `REVIEW_DIFF.html`, and guards `sub_worktree` against detached `HEAD` and branch switches.
