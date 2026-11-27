# Pure-Gemini v4.1.2 — Round-2 Security Hardening, Slot Identity Isolation & Empirical Benchmark Release

`v4.1.2` closes all Round-2 external security & engineering audit findings across binary path pinning, universal macOS Seatbelt write-sandboxing, NUL-safe untracked rollback cleanup, slot identity/branch binding verification, pre-commit untracked review rendering, cross-OS GitHub Actions CI, and empirical `resource.getrusage` idle-CPU benchmarking.

---

## 1. Security & Isolation Fixes (`[P1]` / `[P2]`)

### `[P1]` Anti-Masquerading Binary Pinning & Universal Seatbelt Write-Sandbox (`ag_v4_lib/supervisor.py`)
- **Trusted System Binary Resolution (`resolve_trusted_host_binary`)**: Rejects any relative or explicit path in `argv[0]` (`./gh`, `../gh`, `/tmp/gh`), searches exclusively across system/Homebrew directories (`TRUSTED_SYSTEM_BIN_DIRS`), verifies executable + non-world-writable mode bits, rejects binaries inside `$HOME` or `/tmp`, and confirms canonical prefix containment inside `TRUSTED_INSTALL_PREFIXES`.
- **Universal macOS Seatbelt `cwd` Write-Containment**: Removes the `gh` Seatbelt exemption—every `host_exec` tool (including verified system `gh`) now runs inside kernel Seatbelt `cwd` write-containment (allowing read access to `~/.config/gh` only for verified system `gh` while denying filesystem writes across `$HOME` and system temp roots outside `cwd`).

### `[P1]` Lossless `git ls-files -z` Untracked Cleanup & Tracked-Set Guard (`ag_v4_lib/git_ops.py`, `ag_v4_lib/runner_v4.py`, `ag_v3_lib/*`)
- Replaced remaining line-based `.strip()` untracked/staged path enumeration with NUL-delimited `list_untracked_files_z()`, `list_tracked_files_z()`, and `list_staged_files_z()`.
- Added an explicit `rel not in tracked_set` guard during `rollback_epoch` cleanup so untracked files with leading or trailing whitespace (`" foo.py"`) are removed cleanly without ever unlinking an adjacent tracked file (`"foo.py"`).

### `[P1]` Existing Slot Repository & Branch Identity Verification (`ag_v4_lib/git_ops.py`, `ag_v4_lib/supervisor.py`, `ag_v3_lib/hermetic_git.py`)
- Whenever a target slot directory already exists, `provision_workspace_slot` and `slot_open` now verify:
  1. `git rev-parse --git-common-dir` matches `(main_repo / ".git").resolve()`,
  2. `<state_root>/<slot>/binding.json` matches `main_repo`, and
  3. Checked-out `HEAD` branch matches `--branch`.
- Mismatches fail closed with `SLOT_REPO_MISMATCH` or `SLOT_BRANCH_MISMATCH` instead of silently reusing another repository's worktree.

### Two-Tier Trust Model & `standard` Mode Recipe Preset Guard (`SECURITY.md`, `ag_v4_lib/supervisor.py`)
- Documented the explicit two-tier trust boundary between **Tier 1** (`_supervisor/ctl`, host autonomy plane authorized in `turbo` mode to bind slot test recipes during `slot_open`) and **Tier 2** (`<slot>/ctl`, locked task execution plane rejecting arbitrary `verify_cmd`).
- Added `allow_dynamic_slot_recipes` (`false` in `standard` mode), restricting `slot_open` recipes to `STANDARD_RECIPE_PREFIXES` unless `turbo` dynamic recipes are enabled, plus a zero-popup `reload` action for `launchd` `KeepAlive` supervisor hot-reloads.

### `[P2]` Pre-Commit Untracked New Files in `REVIEW_DIFF.html` & `DIFF_BUNDLE.md` (`ag_v4_lib/review_board.py`)
- Synthesizes unified `new file mode` diff blocks for untracked worktree files (`git ls-files --others --exclude-standard -z`) in both `generate_review_diff_html(include_worktree=True)` and `export_diff_bundle(include_uncommitted=True)` without mutating `.git/index`.

---

## 2. CI & Empirical `resource.getrusage` Benchmark (`v4.1.2`)

- **Cross-OS GitHub Actions Matrix (`.github/workflows/ci.yml`)**: Adjusted matrix to run `macos-latest` (`Python 3.9, 3.11, 3.13`) and `ubuntu-latest` (`Python 3.10, 3.11, 3.13`, excluding end-of-build Python `3.9` on Ubuntu 24.04/26.04), with `-W error` enforced on both `py_compile` (including `pure_gemini_supervisor.py`) and `unittest`.
- **Empirical Idle-CPU Measurement (`benchmarks/bench_v3_vs_v4.py`)**: Replaced hardcoded `0.0` constants with live `resource.getrusage(RUSAGE_SELF) + resource.getrusage(RUSAGE_CHILDREN)` CPU delta measurements across identical `0.6s` idle windows:

| Metric (Apple Silicon macOS, Python 3.14.4) | 5,000 Files (V3.0) | 5,000 Files (V4.1.2) | 20,000 Files (V3.0) | 20,000 Files (V4.1.2) |
| :--- | :--- | :--- | :--- | :--- |
| **Tree Hash (1 Dirty File)** | `290.54 ms` | Cold `42.40 ms` / Warm `22.02 ms` | `3042.14 ms` | Cold `105.96 ms` / Warm `41.37 ms` |
| **`0.6s` Idle Window CPU (`getrusage`)** | `192.454 ms` CPU | **`0.101 ms` CPU** (`spurious=0`) | `655.199 ms` CPU | **`0.061 ms` CPU** (`spurious=0`) |
| **Incremental AST Sync (1 File Edit)** | `82.31 ms` (Full) | **`40.41 ms`** (`reparsed=1`) | `530.28 ms` (Full) | **`127.44 ms`** (`reparsed=1`) |
| **FTS5 `BM25` Symbol Query** | N/A | **`0.629 ms`** | N/A | **`1.444 ms`** |
| **FTS5 `trigram` Substring Query** | N/A | **`0.146 ms`** | N/A | **`0.149 ms`** |

---

## 3. Verification Summary

- `17 / 17` unit, supervisor security, adversarial audit, and end-to-end tests passing with `-W error` under both macOS system `Python 3.9.6` and Homebrew `Python 3.14.4`.
- Strict `python3 -W error -m py_compile` across all Python entrypoints, libraries, benchmarks, and tests + `bash -n scripts/*.sh`.
