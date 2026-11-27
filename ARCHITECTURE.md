# Pure-Gemini V4.3 Architecture Specification

## V4.4 companion layer

Gemini remains the task UI. The macOS AppKit helper invokes only fixed JSON commands in `pure_gemini_desktop.py`; it does not host a web page. The private per-user runtime uses versioned app bundles with atomic `current` and `previous` links. Supervisor and companion login jobs are independently managed.

`activity.py` provides process-held operation leases and exclusive maintenance admission. An interrupted activation journal prevents new operations until recovery. Supervisor and runner execution paths participate; `desktop_health` is deliberately read-only and available while maintenance owns admission. `update_manager.py` stages bounded archives and rolls back failed health checks; `release_feed.py` accepts only assets belonging to the pinned project release.

`browser_ops.py` controls a dedicated browser profile through a bundled or explicitly trusted native driver. It does not discover or attach to the user's personal browser debugging endpoint. Browser state, installation status, self-reported MCP client metadata and real response checks are separate evidence classes.


## 1. Tri-Modal System Topology (MCP + Sync CLI + File Mailbox)

```text
+-------------------------------------------------------------------------------+
| AI Coding Clients                                                             |
|  [A] Mainstream Agents (Claude Code, Cursor, Antigravity, Windsurf, Codex)    |
|       |-- stdio JSON-RPC 2.0 --> pure_gemini_mcp.py (19 atomic `pg_*` tools)  |
|       |-- 1-step sync CLI -----> pure_gemini_v4.py call / supervisor call     |
|  [B] File-Only Sandboxes (Gemini Desktop Connected Folders)                   |
|       |-- JSON file mailbox ---> ~/ag-workspaces/{_supervisor,<slot>}/ctl/    |
+---------------------------------------+---------------------------------------+
                                        | Lock-Aware HarnessBridge
                                        v
+-------------------------------------------------------------------------------+
| Tier 1 & Tier 2 Deterministic Engine (`ag_v4_lib/`)                           |
|  - Worktree Isolation (`~/ag-workspaces/<slot>/worktree`, main repo untouched)|
|  - `FastTreeHasher`: Git Index OIDs + Dirty-Only SHA-256 (`O(N_dirty)`)       |
|  - Polyglot SQLite WAL Index: Python AST + TS/JS Barrels + Go + Rust + FTS5   |
|  - `test_impact`: Transitive `ImportedBy` BFS affected-test selector          |
|  - `sub_worktree`: In-memory `git merge-tree --write-tree` 3-way preflight    |
|  - `probe_ui`: Static HTML/JS check + Headless Chrome/Edge PNG & DOM capture  |
|  - `REVIEW_DIFF.html` + `REVIEW_FEEDBACK.json`: Hard `must_fix` commit gate   |
|  - `checkpoint`: Clean symlink-free `git archive` snapshot gatekeeper         |
|  - Optional Container Sandbox (`isolation="docker"`): `--network none` runner |
+---------------------------------------+---------------------------------------+
                                        | Cross-OS Exclusive Lock (`flock` / `msvcrt`)
                                        v
+-------------------------------------------------------------------------------+
| Disjoint Private State: ~/ag-runner-state/ (INVISIBLE to Connected Folders)   |
|  - <slot>/code_index.db   (SQLite WAL Incremental AST + Dual FTS5)            |
|  - <slot>/receipts/       (Private, request-bound execution receipts)         |
|  - <slot>/dep_cache/      (Lockfile + isolation-keyed dependency cache)       |
|  - <slot>/backups/        (Verified rollback_epoch tarballs)                  |
|  - repo_memory/<uid>/     (Cross-slot persistent learnings `knowledge.db`)    |
+-------------------------------------------------------------------------------+
```

## 2. Core Subsystems

### 2.1 Lock-Aware Tri-Modal Bridge & Native `stdio` MCP Server (`ag_v4_lib/mcp_server.py`)
- **`MCPStdioServer` (`pure_gemini_mcp.py`)**: Zero-dependency JSON-RPC 2.0 server over `stdio`. Auto-detects both newline-delimited JSON-RPC (MCP `2024-11-05` / `2025-03-26` / `2025-06-18`) and `Content-Length` framed streams, isolating `stdout` strictly to RPC frames.
- **`HarnessBridge`**: Automatically detects whether background `GlobalSupervisor` (`supervisor.lock`) or `V4Runner` (`runner.lock`) daemons are active:
  - **Daemon active**: Dispatches via `ctl/requests/` and reads private `0o600` receipts from `~/ag-runner-state/.../receipts/`, validating request ID, action, and payload hash before accepting a result.
  - **Serverless / On-Demand**: Executes directly in-process while enforcing `host_policy.json` (`standard` vs `turbo`) and state invariants. `slot_open` defaults to `spawn_daemon=false`; an explicit `true` returns `BACKGROUND_SUPERVISOR_REQUIRED` without an active Supervisor.
- **Resource reads**: Validate containment, reject symlinks/junctions and non-regular files, use no-follow opens where supported, and cap returned file content at 1 MiB with a visible truncation marker.
- **Protocol scope**: Supports the documented transports and tool flows; malformed-ID and empty-batch corner cases remain deferred. This release does not claim full MCP/JSON-RPC standards certification.

### 2.2 `KqueueWorkspaceWatcher` & Cross-Platform Compat (`ag_v4_lib/kqueue_watcher.py`, `ag_v4_lib/platform_compat.py`)
- Uses BSD/macOS `select.kqueue` (`O_EVTONLY`, 5 vnode FDs regardless of repo size, event-driven idle waits) and automatically falls back to lightweight `(mtime_ns, size)` change detection on Windows and Linux.
- `platform_compat.py` provides zero-dependency cross-OS file locking (`fcntl.flock` on POSIX; beyond-EOF virtual offset `0x40000000` `msvcrt.locking` on Windows so offset-0 PID metadata stays readable), NTFS Junction detection (`is_symlink_or_junction`), UTF-8 stdio reconfiguration, and retry-hardened atomic file replacement.

### 2.3 Polyglot SQLite WAL 3-in-1 Engine & `test_impact` (`ag_v4_lib/sqlite_index.py`)
1. **Incremental Polyglot AST & Dependency Graph (`file_ast_cache`)**:
   - Parses Python via `ast` (resolving absolute & relative imports plus `__init__.py` barrel re-exports).
   - Strips comments lexically (preserving line numbers) across TypeScript/JavaScript, Go, and Rust; resolves multi-line TS/JS imports, `tsconfig.json` `paths` aliases, transitive `index.ts` barrel re-exports (`export { X } from` / `export * from`), Go `go.mod` internal and same-package edges, and Rust `mod` / grouped `use crate::` imports; dynamically uses `tree_sitter_languages` if installed.
   - Powers `test_impact` (`pg_test_impact`), traversing transitive `ImportedBy` edges from every changed input. Selection and execution use the requested `sub_id` worktree and its index; every selected test is executed in batches of at most 25. Go targets execute their packages.
   - Deleted/unindexed inputs, syntax errors, or no affected tests trigger the configured `full` recipe in the same worktree. `dry_run=true` reports `FULL_VERIFY_REQUIRED` without running it; no changed files reports `NO_CHANGED_FILES`. Dependency analysis remains conservative and does not replace the full checkpoint gate.
2. **Dual-FTS5 Hybrid Search (`code_fts_sym` + `code_fts_tri`)**: Combines weighted `unicode61` BM25 symbol search with `trigram` exact substring search via Reciprocal Rank Fusion (RRF).
3. **Cross-Slot Persistent Repo Memory (`PersistentRepoMemory`)**: Stores durable engineering rules in `knowledge.db` alongside `.agents/rules/*.md`.

### 2.4 Hermetic Clean-Archive Commit Gate & Optional Docker Sandbox (`ag_v4_lib/git_ops.py`)
On every `checkpoint`:
1. Verifies zero unresolved `must_fix` comments in `ctl/REVIEW_FEEDBACK.json` and strips ephemeral caches (`__pycache__`, `node_modules`, `.venv`, etc.) from the Git index.
2. Creates the candidate commit and materializes a 100% pure snapshot in a temporary directory via pure-stdlib pre-audited `git archive` + `tarfile` extraction (blocking any escaping symlink before disk write).
3. Executes the full verification recipe either in sanitized host mode (`HERMETIC_PURE_ARCHIVE`) or inside a network-disabled container (`DOCKER_NETWORK_NONE(<image>)`: `--network none --cap-drop ALL --security-opt no-new-privileges`).
4. If clean-snapshot verification fails, automatically executes `git reset --soft <pre_head>` + `git reset HEAD`, rolling back the broken commit while preserving all working-tree edits.

Container test-runner auto-detection honors configured pytest/unittest recipes instead of probing host installations. Default container diagnostics perform Python AST parsing only and skip external host linters; an explicit `diag_cmd` runs inside the container. Each container stage receives a unique name, allowing forced removal after timeout. Images and required dependencies must be available before network-disabled execution; see [SECURITY.md](./SECURITY.md) for isolation limits and [release notes](./docs/RELEASE_NOTES_v4.3.0.md) for validation evidence.
