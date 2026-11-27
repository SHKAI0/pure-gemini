# Pure-Gemini v4.1.3 — Full Red-Team Blind-Audit Closure Release

`v4.1.3` closes every `[P1]`, `[P2]`, and `[P3]` finding uncovered by the zero-prior-context red-team blind audit across Seatbelt rule ordering, verified `git-common-dir` unlocking, `git` subcommand/config/hook containment, glued short-flag and symlink escapes, slot-name traversal guards, tokenized `standard`-mode presets, tamper-proof private slot receipts, nested-repo rollback, DOM XSS hardening, child-daemon `-W error` CI, and wall-clock-paced `getrusage` idle benchmarking.

---

## 1. `[P1]` Isolation & Policy Bypass Closures

1. **Seatbelt `$HOME`/Runtime Write Protection & Verified `git-common-dir` (`ag_v4_lib/supervisor.py`)**
   - `_validate_host_cwd()` rejects empty `cwd`, `cwd="~"` (home root), bare temp roots (`/tmp`, `/var/tmp`), `workspaces_root`, `_supervisor`, `state_root`, and runtime library dirs (`~/ag_v4_lib`, `~/ag_v3_lib`).
   - `_resolve_verified_slot_common_dir()` unlocks `git-common-dir` in Seatbelt **only** when `cwd` belongs to a bound slot under `workspaces_root/<slot>` and its `git-common-dir` matches `binding.json["main_repo"]/.git` (blocking forged `cwd/.git` files).
   - `_build_macos_seatbelt_profile()` appends trailing high-priority `deny file-write*` rules (last-match-wins in macOS SBPL) for `.git/hooks`, `.git/config`, supervisor scripts (`~/pure_gemini*.py`, `~/ag_v4_lib`), `_supervisor`, `state_root`, `~/.ssh`, `~/.config`, and `~/Library`.

2. **`git` Subcommand Allowlist, Read-Only `git config` & `-c core.hooksPath=/dev/null` (`ag_v4_lib/supervisor.py`)**
   - Enforces `ALLOWED_GIT_SUBCOMMANDS` in `host_exec` (blocking custom `git` aliases and `git hook`), restricts `git config` strictly to read-only `--get` / `--list` queries, blocks mutating `git remote` subcommands and destructive push flags (`-uf`, `:branch`), and prepends `-c core.hooksPath=/dev/null` on all supervisor-executed `git` commands (`host_exec`, `gh_push`, `gh_create_private`).

3. **Strict `slot` Name & Detached-`HEAD` Validation (`ag_v4_lib/git_ops.py`, `ag_v3_lib/hermetic_git.py`, `ag_v4_lib/supervisor.py`)**
   - Enforces `SLOT_NAME_SAFE_RE` (`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`) and rejects reserved `_supervisor` / `..` traversal on all non-empty slot names (`INVALID_SLOT_NAME`), rejects `branch="HEAD"` detached specifiers (`SLOT_BRANCH_MISMATCH`), and enforces `binding.json` ownership checks in V3 `provision_workspace_slot()`.

4. **Tokenized `standard`-Mode Recipe Validator & `slot_dispatch` Policy Guard (`ag_v4_lib/supervisor.py`)**
   - `_is_standard_preset_recipe()` tokenizes `&&` stages via `shlex.split`, enforcing exact `"none"`/`"skip"` and blocking `go test -exec`/`-toolexec`, `cargo test --config`/`--manifest-path`, `pytest --confcutdir`/`-o`/`-p`, external `unittest -s` paths, env-var prefixes, and `npm test` script arguments.
   - `slot_dispatch` validates `verify` overrides under `allow_dynamic_slot_recipes=false`, while `slot_open(spawn_daemon=False)` persists `slot_config.json` and `binding.json`.

---

## 2. `[P2]` & `[P3]` Hardening Closures

- **Glued Short-Flag, Symlink & Token Log Scrubbing (`ag_v4_lib/supervisor.py`)**: `_extract_candidate_paths()` splits glued short flags (`-D/tmp/out`, `-f/etc/hosts`) and explicit path-bearing flags (`-D`, `--output`), resolves relative symlinks inside `cwd` (`innocent_link -> ../secret`), blocks `gh --show-token` / `gh auth -t`, and scrubs `~/ag-runner-state/_supervisor/logs/*.log` on disk via `redact_secrets`.
- **Tamper-Proof Private Slot Receipts & Explicit `--policy` Sync (`ag_v4_lib/supervisor.py`, `pure_gemini_supervisor.py`)**: `_dispatch_via_slot_mailbox()` reads exit codes and output exclusively from `slot_st/receipts/<id>.json` (`0o600`, outside Connected Folders), and passing `--policy standard` updates an existing `host_policy.json`.
- **Nested Git Repo Rollback, Empty Parent Cleanup & V3 Staged `-z` (`ag_v4_lib/runner_v4.py`, `ag_v3_lib/runner_core.py`)**: Normalizes trailing `/` when verifying `.tar` backups of untracked nested Git repos, removes newly created empty parent directories bottom-up on rollback, switches `V3Runner.current_staged_files()` and sub-worktree auto-commit to `list_staged_files_z()`, opens lock files with `"a+"` before `flock`, forbids leading `-` in `K_FILTER_RE`, and passes `--` in `cargo_test`.
- **Lossless Whitespace/Unicode Diff Paths & DOM XSS Prevention (`ag_v4_lib/review_board.py`)**: Adds `-c core.quotePath=false` to `git diff`/`show`, preserves leading/trailing whitespace in `parse_unified_diff()`, escapes `& < > " '` in `escHtml()`, and builds comment cards via safe DOM nodes without inline `onclick` interpolation.
- **CI Child-Daemon `-W error` & Wall-Clock-Paced Idle Benchmark (`.github/workflows/ci.yml`, `benchmarks/bench_v3_vs_v4.py`)**: Exports `PYTHONWARNINGS=error` to child daemons in CI, runs `bash -n scripts/*.sh`, and paces V3 idle polling at `0.2s` intervals bounded to the `0.6s` wall-clock window:

| Metric (Apple Silicon macOS, Python 3.14.4) | 5,000 Files (V3.0) | 5,000 Files (V4.1.3) | 20,000 Files (V3.0) | 20,000 Files (V4.1.3) |
| :--- | :--- | :--- | :--- | :--- |
| **Tree Hash (1 Dirty File)** | `292.34 ms` | Cold `41.96 ms` / Warm `20.34 ms` | `2878.54 ms` | Cold `106.33 ms` / Warm `40.53 ms` |
| **Idle Window CPU (`getrusage`) / Wall** | `197.933 ms` / `605.07 ms` | **`0.094 ms`** / `601.13 ms` | `643.670 ms` / `655.33 ms` | **`0.074 ms`** / `601.09 ms` |
| **Incremental AST Sync (1 File Edit)** | `98.10 ms` (Full) | **`31.08 ms`** (`reparsed=1`) | `566.92 ms` (Full) | **`130.68 ms`** (`reparsed=1`) |
| **FTS5 `BM25` Symbol Query** | N/A | **`0.671 ms`** | N/A | **`1.800 ms`** |
| **FTS5 `trigram` Substring Query** | N/A | **`0.205 ms`** | N/A | **`0.209 ms`** |

---

## 3. Verification Summary

- `21 / 21` unit, supervisor, red-team blind-audit (`tests/test_v4_blind_audit_v413.py`), and end-to-end tests passing under both macOS system `Python 3.9.6` and Homebrew `Python 3.14.4` with `PYTHONWARNINGS=error` and `-W error`.
