# AGENTS.md - Guide for AI Coding Agents Auditing & Optimizing Pure-Gemini

Welcome! This repository is actively iterated by multiple AI coding agents (Claude Code, OpenAI Codex, Google Antigravity, Cursor, Gemini Desktop). Read this document **first** before proposing architectural changes, performance optimizations, or security refactors.

## 1. Problem Domain & Real-World Execution Constraints

Pure-Gemini acts as a high-trust local execution, indexing, and verification harness between an AI coding agent and a developer's Git repository on macOS/POSIX:

1. **Sandboxed Agent Constraints (macOS Seatbelt)**:
   - Desktop agent subprocesses running without explicit network elevation cannot bind `127.0.0.1` TCP loopback sockets or `/tmp` `AF_UNIX` sockets (`PermissionError: [Errno 1] Operation not permitted`), and `/Applications` (e.g. Chrome) is masked.
   - Inside agent tool subprocesses, `$HOME` may be redirected to a private sandbox directory rather than the user's real macOS home directory. Always resolve home paths via `pwd.getpwuid(os.getuid()).pw_dir` (`real_user_home()` in `ag_v4_lib/git_ops.py`).
   - Cloud subagents (`invoke_subagent`) execute in remote Linux containers without local filesystem mounts, which is why `export_review_bundle` produces a self-contained `ctl/DIFF_BUNDLE.md`.
2. **Three Disjoint Trust Zones**:
   - **Main Repository (`--main-repo`)**: Never mounted in the agent, never mutated directly by the agent.
   - **Mounted Workspace Slot (`~/ag-workspaces/<slot>/{worktree,ctl,sub_worktrees}`)**: Exposed to the agent's native file tools. The agent edits `worktree/` directly and drops JSON action requests into `ctl/requests/req_<id>.json`.
   - **Private Runner State (`~/ag-runner-state/<slot>` & `repo_memory/`)**: Strictly disjoint from `--workspaces-root`. Holds `fcntl.flock` locks, idempotent request ledgers, rollback tarballs, hermetic dependency caches, and SQLite WAL databases.

## 2. Non-Negotiable Safety & Correctness Invariants

Any optimization or V5.0 upgrade **MUST preserve all 8 invariants below** (enforced by `tests/`):

1. **Zero Arbitrary Command Injection from Mailbox JSON**:
   - Never accept raw shell command strings in `ctl/requests/*.json` (e.g. `verify_cmd` in `verify` payload MUST remain rejected with `SECURITY_REJECTED`).
   - All subprocesses MUST execute with `shell=False` (parsed argv lists).
2. **Strict Disjoint Directory & Symlink Escape Defense**:
   - `validate_layout_dirs()` must reject overlapping or nested `worktree`, `ctl`, `state`, and `main_repo` paths.
   - `resolve_safe_repo_path()` must reject leading hyphens (`-foo` option injection), `..`, `.git`, absolute paths, and any symlink component along the path.
3. **Hermetic Clean-Archive Pre-Commit Gate (`verify_committed_head_snapshot`)**:
   - Every verified `checkpoint` commit MUST be exported via `git archive` into a fresh temporary directory with **zero symlinks back to `worktree` or `main_repo`**, sanitized `PYTHONPATH`/`MYPYPATH`/`NODE_PATH`/`VIRTUAL_ENV`, and re-verified before keeping the commit. If snapshot verification fails, `HEAD` must soft-reset cleanly back to `pre_head` while preserving the user's working files.
4. **Ephemeral Cache Stripping Before Commit**:
   - `checkpoint` and `_auto_commit_sub_worktree_if_dirty` MUST unstage any path matching `is_ephemeral_cache_path()` (including nested `src/__pycache__/*.pyc` even when `GIT_LITERAL_PATHSPECS=1` is active).
5. **Manual Partial-Staging (`git add -p`) Protection**:
   - `partial_staged_files()` must detect `MM`/`AM` states and refuse destructive `checkpoint` or `rollback_epoch` (`STAGED_CONFLICT`), while permitting `RM` (`git mv` followed by file edit).
6. **Zero-Pollution 3-Way Sub-Worktree Merge Preflight & Post-Merge `STALE` Invalidation**:
   - `sub_worktree` `merge` must run `git merge-tree --write-tree` *before* touching the main worktree or Git index, and must invalidate `verify_state.json` from `PASS` to `STALE` after merging so integration tests cannot be bypassed.
7. **Line-Level Review Feedback Gate (`ctl/REVIEW_FEEDBACK.json`)**:
   - Any unresolved `must_fix` comment (or `decision == "changes_requested"` with open comments) MUST block `checkpoint` with `REVIEW_CHANGES_REQUESTED` until `resolve_feedback` marks it resolved.
8. **Zero External PyPI Runtime Dependencies & Python 3.9+ Compatibility**:
   - Core runtime (`pure_gemini_v4.py` and `ag_v4_lib/`) must run out-of-the-box on macOS system Python (`/usr/bin/python3`, Python 3.9.6+) as well as modern Python 3.11–3.14 without `pip install` requirements (optional accelerators may be loaded dynamically if fallback to stdlib is 100% seamless). Always keep `from __future__ import annotations` at the top of every module.

## 3. Repository Module Map

- `pure_gemini_mcp.py` & `ag_v4_lib/mcp_server.py`: Native zero-dependency `stdio` JSON-RPC 2.0 MCP Server (`MCPStdioServer`) + lock-aware `HarnessBridge` unifying MCP tools (`pg_*`), one-shot sync CLI (`call`), and file mailboxes.
- `pure_gemini_v4.py`: V4.3 CLI entrypoint (`start`, `watch`, `once`, `check`, `call`).
- `pure_gemini_supervisor.py`: Global Supervisor CLI entrypoint (`watch`, `once`, `call`).
- `ag_v4_lib/git_ops.py`: `FastTreeHasher`, `preflight_merge_tree`, `run_cmd_stages_bounded` (host + optional `isolation="docker"` `--network none` container sandbox), `prepare_hermetic_deps`, `verify_committed_head_snapshot`, `provision_workspace_slot`.
- `ag_v4_lib/kqueue_watcher.py` & `ag_v4_lib/platform_compat.py`: Cross-OS event watcher (`select.kqueue` + fallback) and POSIX/Windows OS primitives.
- `ag_v4_lib/sqlite_index.py`: `IncrementalCodeIndex` (polyglot Python AST + TS/JS barrel re-exports + Go + Rust + optional `tree-sitter` + dual FTS5 `unicode61` BM25 & `trigram` RRF hybrid search), `PersistentRepoMemory`, `load_active_repo_rules`.
- `ag_v4_lib/ui_probe.py`: `probe_frontend_target` (HTML AST + Node `--check` JS syntax + relative asset verifier + Headless Chromium/Edge `--headless=new` screenshot/DOM/console capture).
- `ag_v4_lib/review_board.py`: Unified diff parser, self-contained `REVIEW_DIFF.html` generator, `REVIEW_FEEDBACK.json` gate/resolver, and `DIFF_BUNDLE.md` cloud blind-review packet exporter.
- `ag_v4_lib/runner_v4.py`: `V4Runner` state machine, concurrency locks, idempotent request replay, `test_impact` affected-test selector, and full action router.
- `pure_gemini_v3.py`, `ag_v3_lib/`, & `pure_gemini_runner.py`: **Frozen legacy baseline implementations** (kept strictly for `benchmarks/bench_v3_vs_v4.py` and historical regression tests; installers deploy V4.3 single-engine only by default).

## 4. High-Leverage Optimization Frontiers (Ideas for V4.x / V5.0)

If you are tasked with pushing Pure-Gemini even further, evaluate these high-impact engineering opportunities:

1. **Direct `.git/index` Binary `mmap` Parser + Linux `inotify` Watcher**:
   - Currently, cold `FastTreeHasher.compute` spawns `git ls-files -s -z` (`~65 ms` at 20k files). Parsing Git index v2/v3/v4 binary entries via `mmap` in pure Python could drop cold OID loading under `15 ms`.
   - Add native Linux `inotify` (`ctypes` `libc`) alongside BSD/macOS `select.kqueue` in `kqueue_watcher.py` so Linux hosts also enjoy `0.0%` idle CPU without polling fallback.
2. **Faster Initial Cold Indexing in `IncrementalCodeIndex`**:
   - Cold population on 4,000 Python files takes `~3.8–4.5 s` due to per-symbol FTS5 row inserts and full-file SHA-256 reads. Batching `executemany()`, deferring `sha256` to Git index OIDs for clean files, or parallelizing cold AST parsing via `ProcessPoolExecutor` could cut cold indexing by `4x–6x`.
3. **Polyglot Symbol & Call-Graph Depth (TypeScript/Go/Rust + Optional `tree-sitter`)**:
   - Enhance `sqlite_index.py` with multi-line TypeScript `export { a, b } from './mod'` barrel re-exports, Go package directory resolution, Rust `mod` / `use crate::` edges, and an optional `tree-sitter` fast path when installed.
4. **Interactive Headless Browser Flows in `ui_probe.py`**:
   - Add declarative assertion specs in `probe_ui` (e.g. `expect_selectors`, `forbid_text`, multi-viewport responsive screenshots `[390x844, 1440x900]`, and visual pixel-diff against baseline PNGs).
5. **Side-by-Side Split Diff & Multi-Line Range Comments in `REVIEW_DIFF.html`**:
   - Upgrade `review_board.py` with a Unified/Split toggle, keyboard navigation (`j`/`k` across hunks, `c` to comment), syntax highlighting tokens, and `Shift+Click` multi-line range selection.
6. **Smart Affected-Test Selection (`test_impact` Action)**:
   - Traverse `CODE_GRAPH.md` transitive `ImportedBy` edges from `current_dirty_files()` to `tests/**/test_*.py` so a new `action: "test_impact"` automatically runs *only* unit tests transitively affected by the modified modules!

## 5. Mandatory Verification Before Submitting Changes

Always run all three commands below and confirm zero warnings / zero failures:

```bash
python3 -W error -m py_compile pure_gemini_v4.py pure_gemini_v3.py pure_gemini_runner.py ag_v4_lib/*.py ag_v3_lib/*.py tests/*.py benchmarks/*.py
python3 -m unittest discover -s tests -v
python3 benchmarks/bench_v3_vs_v4.py --files 5000
```
