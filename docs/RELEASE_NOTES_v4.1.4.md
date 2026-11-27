# Pure-Gemini v4.1.4 — Keychain Capability Probe & All-Green Cross-OS CI Release

`v4.1.4` builds on the full red-team security closure of `v4.1.3`, resolving `ping` Keychain `HOME` environment propagation under LaunchAgent and consolidating macOS CI jobs into a single multi-Python VM so private repositories never hit GitHub parallel macOS runner queue timeouts.

---

## 1. What's New in `v4.1.4`

- **LaunchAgent `ping` Keychain Probe Fix (`ag_v4_lib/supervisor.py`)**: `_probe_host_capabilities()` now sets `env["HOME"] = str(real_user_home())` before running `gh auth status`, matching `gh_status` / `host_exec` and reporting `gh_keychain_authenticated: true` accurately on `ping`.
- **Single-VM Multi-Python macOS CI Matrix (`.github/workflows/ci.yml`)**: Runs `Python 3.9` (minimum macOS baseline) and `Python 3.13` sequentially inside a single `macos-latest` VM alongside 3 parallel `ubuntu-latest` (`3.10`, `3.11`, `3.13`) jobs with `concurrency` stale-run cancellation—keeping full OS (`kqueue` + Seatbelt + Linux poll) and Python (`3.9`–`3.13`) coverage while eliminating private-repo parallel macOS queue cancellations.

---

## 2. Cumulative Security & Performance Highlights (`v4.1.1` – `v4.1.4`)

- **Anti-Masquerading System Binary Pinning & Universal Seatbelt Write-Sandbox**: Pins `host_exec` tools to verified system/Homebrew paths, enforces `ALLOWED_GIT_SUBCOMMANDS` / `ALLOWED_GH_SUBCOMMANDS` + `-c core.hooksPath=/dev/null`, validates glued short flags (`-D/tmp`) and `cwd` symlinks, unlocks `git-common-dir` only for verified bound slots, and places trailing high-priority `deny file-write*` rules on `.git/hooks`, `.git/config`, supervisor scripts, `_supervisor`, `state_root`, and user credentials.
- **Strict Slot Identity, Tokenized `standard` Presets & Private Receipts**: Validates `SLOT_NAME_SAFE_RE`, blocks `branch="HEAD"` detached specifiers, tokenizes `standard` recipes via `shlex.split`, and reads `slot_dispatch` exit codes exclusively from tamper-proof `~/ag-runner-state/<slot>/receipts/`.
- **Lossless `-z` Rollback & XSS-Hardened `REVIEW_DIFF.html`**: Preserves leading/trailing whitespace and Unicode filenames across `rollback_epoch` and `REVIEW_DIFF.html`, archives untracked nested Git subrepos, prunes newly created empty parent directories, and renders review comments via escaped DOM nodes.

| Metric (Apple Silicon macOS, Python 3.14.4) | 5,000 Files (V3.0) | 5,000 Files (V4.1.4) | 20,000 Files (V3.0) | 20,000 Files (V4.1.4) |
| :--- | :--- | :--- | :--- | :--- |
| **Tree Hash (1 Dirty File)** | `292.34 ms` | Cold `41.96 ms` / Warm `20.34 ms` | `2878.54 ms` | Cold `106.33 ms` / Warm `40.53 ms` |
| **Idle Window CPU (`getrusage`) / Wall** | `197.933 ms` / `605.07 ms` | **`0.094 ms`** / `601.13 ms` | `643.670 ms` / `655.33 ms` | **`0.074 ms`** / `601.09 ms` |
| **Incremental AST Sync (1 File Edit)** | `98.10 ms` (Full) | **`31.08 ms`** (`reparsed=1`) | `566.92 ms` (Full) | **`130.68 ms`** (`reparsed=1`) |
| **FTS5 `BM25` / `trigram` Search** | N/A | **`0.671 ms` / `0.205 ms`** | N/A | **`1.800 ms` / `0.209 ms`** |
