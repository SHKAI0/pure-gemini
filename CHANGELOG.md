# Changelog

## 4.8.0 — No-Change Retry Loop Breaker, 2-Click Gemini Onboarding, Windows Tray Companion & Automated Dual-Arch Cloud Releases (2026-11-27)

- **No-Change Retry Loop Circuit Breaker (`[NO_CHANGE_LOOP_DETECTED]`)**: Tracks `(action, payload_signature, worktree_fingerprint)` across consecutive failing executions in `V4Runner` (`ag_v4_lib/runner_v4.py`). When an AI agent blindly retries the exact same failing verification/task 3+ times with zero worktree file changes, the harness injects an unmistakable diagnostic alert instructing the agent to verify its edit actually saved before retrying.
- **2-Click Gemini Desktop Onboarding (macOS `.app` Bundled Skill ZIP + Finder Reveal)**: `scripts/build_macos_app.py` bundles `skills/pure-gemini-v4` directly into `PureGemini.app/Contents/Resources/skills/pure-gemini-v4-skill.zip`, and `desktop/macos/PureGemini.swift` adds one-click menu-bar buttons (`📦 导出核心技能包` & `📂 打开工作区目录`) for instant drag-and-drop into Gemini Desktop's Skills Manager & Connected Folders.
- **Windows Lightweight System Tray Companion (`scripts/windows_tray.ps1`)**: Adds a zero-dependency PowerShell `.NET NotifyIcon` tray app giving Windows users 1-click access to Web Dashboard, Plan Mode lock/30m timed unlock, multi-project resume prompts, Skill ZIP export, and `ag-workspaces` Explorer.
- **Cloud-Native Dual-Arch GitHub Release Pipeline (`.github/workflows/release.yml`)**: Automatically runs tests and builds reproducible `arm64` (Apple Silicon) + `x86_64` (Intel) macOS `.app` ZIPs using clean upstream `python-build-standalone`, emitting a unified multi-arch `pure-gemini-desktop-manifest.json`, `pure-gemini-v4-skill-v<ver>.zip`, and `SHA256SUMS` on every `v*` tag push.
- **Cross-Platform Hardening**: Handles global/system `git-lfs` checkout filters cleanly (`ag_v4_lib/project_entry.py`), skips unreadable sibling OS directories (`ag_v4_lib/harness_control.py`, `ag_v4_lib/supervisor.py`), extends Windows headless Chrome cold-start timeout (`ag_v4_lib/ui_probe.py`), and adds Mermaid architecture & comparison docs in `README.md` / `README_EN.md`.

## 4.7.1 — eliminate kqueue `.git/index` self-trigger spin loop & auto-sleep idle slot daemons (2026-11-27)

- **Fix High-CPU `kqueue` Self-Trigger Feedback Loop**: Pass `--no-optional-locks` + `GIT_OPTIONAL_LOCKS=0` in `parse_porcelain_z` and read-only `sh_git` queries (`ag_v4_lib/git_ops.py`) so read-only status checks never rewrite `.git/index` or trigger endless `KQ_NOTE_RENAME` wakeups on dirty worktrees.
- **Zero-Churn Stale Verification Guard**: Short-circuit `mark_verify_stale_if_needed()` before hashing when `verify_state.json` is not `PASS`, debounce kqueue stale checks (`>= 1.5s`), and skip acquiring `activity-v1` leases when no `PASS` exists so idle slot watchers never block app upgrades.
- **Idle Auto-Sleep for Managed Slot Daemons**: Default `slot_open`-spawned `pure_gemini_v4.py watch` daemons to `--max-idle 900` (15 minutes, automatically extended while any registered `project_task` is running), freeing memory/locks when slots go idle while preserving transparent on-demand `slot_dispatch`.

## 4.7.0 — per-project Plan Mode & daemon exemption, browser write gate, timed auto-relock, Grill-Me contract, auto-recipes, compact PageRank map & local blind review (2026-11-27)

- **Per-Project Plan Mode, Daemon Exemption & `.pure-gemini-lockignore`**: Upgrades Read-Only Discussion Lock to per-project controls in the macOS menu bar (`🔒 只读讨论锁（按项目 / 限时放行）▸`) and automatically exempts live background daemon directories (any dir with `.pure-gemini-daemon`, `.daemon-running`, `*.pid`, or `daemon_exempt: true`) from global locks so scheduled jobs never fail mid-write.
- **Browser Read-Only Plan Mode Gate (`PLAN_MODE_BROWSER_READONLY`)**: Blocks mutating `action: "browser"` steps (`click`, `fill`, `press`, `open`, `tab_new`, `tab_close`, etc.) whenever global Plan Mode or the matching `session` project is locked, while keeping read-only inspection (`tabs`, `url`, `title`, `snapshot`, `screenshot`, `console`, `errors`, `network`) available.
- **Timed Unlock (`ttl_minutes`) + Idle Auto-Relock & Guaranteed Baseline Snapshots**: Supports timed unlocks (e.g. 30-minute window in menu bar) automatically re-locked by the supervisor idle poll loop; automatically captures a baseline snapshot on `slot_open`, `folder_adopt`, and per-project `resume-prompt`, plus a new `📸 立即保存快照 ▸` menu-bar submenu.
- **Real-Time `HANDOFF.md` ↔ `SESSION_LEDGER.md` Sync, Active/Archive Folding & Grill-Me Contract Scope-Drift**: Syncs `SESSION_LEDGER.md` on every supervisor handoff/dispatch with dirty-file counts, folds idle/historical test slots into an Archived section/submenu, adds L0/L1/L2 Engagement Gate & `approved_goal`/`approved_files`/`non_goals` contract tracking, and flags `⚠️ SCOPE DRIFT` whenever edits escape approved files.
- **Code Intelligence & Zero-Disconnect Blind Review (`ag_v4_lib/code_intelligence.py`)**: Adds safe read-only recipe sniffing (`detect_project_recipes`, `slot_open` with `verify: "auto"`, `pg_detect_recipes`), failed test error dehydration (`file:line -> error`), iterative PageRank + dirty-boosted `CODE_MAP_COMPACT.md` (~3K token budget), and local read-only `blind_review` (`pg_blind_review` -> `ctl/BLIND_REVIEW.md` + optional `ctl/REVIEW_FEEDBACK.json`) with zero cloud `invoke_subagent` disconnects.

## 4.6.0 — kernel Plan Mode lock, pre-unlock snapshots & undo, non-Git folder adoption, per-project session ledger & Local Secret Vault (2026-11-26)

- **P0 Kernel-Level Read-Only Discussion Lock (`Plan Mode`)**: Adds `ag_v4_lib/harness_control.py` applying macOS native `os.chflags(..., stat.UF_IMMUTABLE)` (zero POSIX `rwx` mutation, blocking writes, `unlink`, and atomic `rename()` at the kernel boundary while sparing `.git`, caches, and `ctl/`) with POSIX/Windows fallbacks, plus `PLAN_MODE_READONLY` enforcement in `GlobalSupervisor` and `V4Runner`. Exposed as a one-click menu-bar & window toggle (`🔒 只读讨论锁` / `🔓 解锁执行`).
- **P0 Pre-Unlock Automatic Snapshot & One-Click Undo**: Captures a verified baseline snapshot *before* unlocking for execution (Git `HEAD` + dirty tarball for Git slots; instant macOS APFS `cp -cR` Copy-on-Write clones for non-Git folders) and adds menu-bar `↩️ 一键撤销本轮改动 ▸` with automatic `pre_undo` safety backups.
- **P1 Non-Git Folder Adoption & Clone Import + Per-Project Task Blackboard (`SESSION_LEDGER.md`)**: Supports in-place adoption of non-Git directories inside `~/ag-workspaces` (such as local automation/script directories) and symlink-free APFS clone import of external folders (`📁 纳管普通目录…` + `同步回原目录`); maintains `SESSION_LEDGER.md` across all projects, upgrades menu-bar `📋 复制续接口令 ▸` to a per-project submenu, and lifts `AGENTS.md` truncation from 800 to 4,000 chars.
- **P2 Local Secret Vault (`~/ag-runner-state/_secrets/`, `0o600`) & Dynamic Exact-Value Redaction**: Adds `ag_v4_lib/secret_vault.py` and native `🔑 密钥保险箱…` dialog (piping secrets over stdin, blocking dangerous OS/linker/Git env keys), injects project/global secrets into local subprocesses without touching cloud chat DLP, and registers exact secret values into `redact_secrets()` so prefix-less custom keys are scrubbed to `[REDACTED_SECRET_VAULT]` before any log or receipt leaves the host.
- **Unified `main` Release & Native App (`4.6.0`, build `4600`)**: Consolidates `4.4.6` (guided first-run setup wizard) and `4.5.1` (dual Chrome/Beta CDP bridges & per-session tab isolation) into `main` alongside all V4.6 Harness controls and MCP tools (`pg_plan_mode`, `pg_undo_turn`, `pg_ledger`, `pg_folder_adopt`, `pg_secrets`).

## 4.5.1 — dual-browser independent bridges (`chrome` / `chrome_beta`), per-session tab isolation & WebSocket frame safety (unreleased)

- Split personal Chrome CDP multiplexing into two strictly isolated channels (`user-bridge-chrome.json` for daily signed-in Google Chrome via `"target": "chrome"`, and `user-bridge-chrome_beta.json` + legacy compatibility for Chrome Beta via `"target": "chrome_beta"`), with dedicated status rows and one-click menu-bar buttons (`连接日常 Chrome` / `连接 Chrome Beta`) in `PureGemini.app` (`4.5.1`, build `4510`).
- Add optional `"session": "<name>"` on personal Chrome targets (`--session u_<name>`, per-session lock `lock-<target>-u_<name>`) so concurrent tasks bind separate `--pin-tab` tabs inside the same signed-in browser without tab collisions.
- Fix WebSocket `0x81` half-frame stream corruption in `ag_v4_lib/user_chrome_bridge.py` by replacing the 2s post-upgrade socket timeout with a 30s timeout, immediately closing any client socket on failed `sendall`, and routing `sessionId`-tagged CDP events exclusively to their owning client(s).
- Enforce anti-Computer-Use fallback guardrails in `_supervisor/ctl/HANDOFF.md`, `resume-prompt`, and error messages so personal browser unavailability never silently triggers screen-hijacking Computer Use or blank browser windows.

## 4.5.0 — persistent personal Chrome bridge & menu-bar companion controls (unreleased)

- Add a zero-dependency local CDP single-WebSocket multiplexer (`ag_v4_lib/user_chrome_bridge.py`) so personal Chrome / Chrome Beta (`chrome://inspect/#remote-debugging`) prompts for `Allow` only once and stays multiplexed across subsequent `agent-browser` sessions without reconnect dialogs or CLI socket timeouts (`AGENT_BROWSER_IDLE_TIMEOUT_MS=0`).
- Add native macOS menu-bar controls in `PureGemini.app` (`4.5.0`, build `4500`): `个人浏览器` status row, one-click `连接个人浏览器` (`user-browser-connect`, activating the target browser window and completing the handshake), `复制续接口令` (`resume-prompt` for instant cross-window continuation), and automatic menu-bar companion restart on version upgrades.

## 4.4.6 — guided first-run setup (unreleased)

- Add a three-step setup sheet in the existing macOS companion: local service preparation, Gemini folder guidance, and explicit connection self-test with a return path to setup.
- Derive `setup-status` from live service diagnostics and existing connection evidence; refreshing neither replaces a pending challenge nor connects a browser. Show missing, stale and unknown prerequisites without claiming permissions are granted.
- Keep browser and Computer Use permissions optional and user-controlled. Preserve the 4.4.5 personal Chrome attachment and tab selection implementation unchanged.
- Package as build `4461`. Verification and publication status are recorded separately in the first-run validation document.

## 4.4.5 — user Chrome CDP attachment & tab pinning (unreleased)

- Add optional `"target": "user_chrome"` on `"action": "browser"` and `pg_browser` to attach directly via Chrome's `DevToolsActivePort` WebSocket (or loopback port `9222`) to an already-open personal Google Chrome with `chrome://inspect/#remote-debugging` enabled, reusing existing site logins without re-authentication or popups.
- Isolate `user_chrome` under dedicated session `u` (`--pin-tab`, `lock-user`, `--idle-timeout 24h`) while keeping `HOME` sandboxed under `<state-root>/_browser/home`, rejecting `close`, `launch`, and `visible` on `user_chrome` so personal Chrome windows and tabs are never closed or overwritten.
- Add typed tab management steps (`tabs`, `tab_new`, `tab_select`, `tab_close`) and align generated `HANDOFF.md`, `pg_browser` schema, and local browser docs (`4.4.5`, build `4451`).

## 4.4.4 — project entry and measured single-agent workflows (unreleased)

- Add a native “进入项目…” entry using a selected local Git repository. Create an isolated workspace from committed HEAD or reuse its verified binding without replacing work in progress or existing test recipes.
- Copy the confirmed Gemini opening instructions only after successful workspace preparation. Opening a project does not install dependencies or run its test scripts; missing verification configuration stays explicit.
- Add independent, machine-checked acceptance fixtures for logic repair, multi-file migration, iterative repair, bounded task recovery and frontend repair. Backend, CLI and observed Gemini evidence remain separate; unexecuted UI work is not reported as passing.
- This is a local candidate, not a newly published release or a claim of Codex feature/latency parity.

## 4.4.3 — browser session reuse (unreleased)

- Make managed browser `launch` idempotent: an existing page stays open instead of navigating to `about:blank`.
- Keep the visible/headless preference across close and reconnect. Page operations check for an existing session before execution and reject a detected closed session. Explicit `launch`/`open` retain the fixed profile.
- Confirm the driver daemon has exited after an explicit close before allowing a following open. Closing waits stay within the request deadline; an unconfirmed exit stops the batch without retrying browser actions.
- Clarify the Gemini browser route in the generated handoff and project skill. Other browser tools and personal profiles are distinct sessions; failure is not permission to switch routes or repeat sign-in.
- [Runtime and UI evidence](docs/VALIDATION_BROWSER_REUSE.md) for this locally installed fix are recorded separately from the historical 4.4.2 candidate acceptance. No new public release or universal login persistence is implied.

## 4.4.2-rc.1 — native-first candidate (2026-11-25)

- Add a standalone standard-library folder client for Gemini native Shell. It submits atomically, waits with a bound, and resumes by the same request ID without importing the backend or reading private runner state. Immutable public submission intents and `RequestHash` bind results to request content; public evidence does not authorize backend operations.
- Preserve unknown outcomes after caller timeout/read failure, and persist supervisor interruption receipts with private completion evidence before public publication. Recovery does not replay side effects or overwrite a different request's execution evidence.
- Add registered-task `wait` bound to a public `run_id`, separate from private stop authorization. Keep startup acknowledgement distinct from job completion and reject a replaced run's identity.
- Add timestamped task-summary freshness, stale full-verification detection after edits, bounded request timing metadata, and lifecycle-triggered refresh through existing runners/supervisor.
- Integrate native client deployment, repair detection and version/protocol-aware connection probes into the existing AppKit helper. Keep the original file mailbox and trusted CLI/MCP paths; successful probes do not authenticate Gemini or the actual execution path.
- Candidate internal version: 4.4.2, build 4421, macOS arm64. Retain 4.4.1 for rollback and stable/Latest v4.3.0. Private-feed authentication, signing/notarization, clean-machine installation and platform acceptance remain separate limits.
- See [native transport](docs/NATIVE_TRANSPORT.md) and [current validation](docs/VALIDATION_NATIVE_FIRST.md) for measured behavior, exact checks and build/install/publication status; no future release or verification outcome is implied here.

## 4.4.1-rc.1 — private capability candidate (2026-11-25)

- Add a two-step expiring connection challenge and native helper entry. A successful exchange proves the transport roundtrip; host-version compatibility and caller identity remain separate.
- Register foreground prepare/build/dev argv tasks once and start/status/logs/stop by name. POSIX host execution, current-policy checks, private bounded logs, cooperative stop, independent timeout guardian and maintenance admission cover the owned process group. Docker/Windows starts and detached services are not supported.
- Add same-session browser console/errors/network diagnostics, bounded selector/text/load waits and viewport changes.
- Persist serverless slot receipts and expose bounded continuation metadata through `pg_task_status` and `TASK_STATUS.md`, without retrying interrupted side effects.
- Preserve omitted slot isolation when reopening and reject task execution configuration overrides.
- Actual Gemini App 1.147.6.1557 acceptance passed: request/receipt challenge, failing-test repair, registered build, dev server, browser error diagnosis and page repair, 640×480 screenshot, continuation summary and stop. Python 3.9.6/3.14.4 each ran 224 tests (220 passed, 4 skipped). GitHub Actions could not start due to an account-level restriction; the release remains a candidate, with no cross-platform CI claim.

## 4.4.0-rc.1 — private native companion prerelease (2026-11-25)

- Distribute the accepted macOS arm64 candidate bundle as `PureGemini-4.4.0-rc.1-macos-arm64.zip`, with `SHA256SUMS`, through the [private prerelease](https://github.com/SHKAI0/pure-gemini/releases/tag/v4.4.0-rc.1). Internal app version remains 4.4.0, build 4401; stable/Latest remains v4.3.0.
- The package includes Python and agent-browser, requires system Chrome/Chromium for browser features, and has no Developer ID signature or Apple notarization. It is not rebuilt or re-signed for this distribution.
- Gemini Tasks end-to-end acceptance remains incomplete: mailbox Tasks and a no-folder/no-tool control Task failed at session startup. Local MCP/mailbox validation does not establish a Gemini App round trip.
- Repository maintainers retain authenticated access. The in-app updater sends no GitHub credentials and receives HTTP 404 from the private feed; this candidate requires authenticated manual download and is excluded from stable update selection.

- Add a macOS AppKit menu-bar helper, fixed JSON helper commands and a bundled-runtime application builder.
- Add compatible stable-release selection, pinned release asset checks, SHA-256 staging, versioned activation, rollback and interrupted-activation recovery.
- Add cross-process activity admission to reject maintenance during active execution; read-only runtime health remains available during maintenance.
- Add a dedicated-profile `agent-browser` adapter and `pg_browser`/`pg_health` MCP tools. Client metadata is diagnostic self-report, not verified app identity.
- Keep the local web review workbench optional; preserve feedback CAS, stale-evidence checks and bounded file access.
- Public signed/notarized desktop distribution and a verified Gemini support matrix are separate release requirements; this candidate does not invent either.


All notable changes to Pure-Gemini are documented in this file.

## [4.3.0] - 2026-11-25

### Strategic Architecture Upgrade: Tri-Modal MCP + Sync CLI, Container Sandbox, Polyglot AST & Single-Engine Default
- **Zero-Dependency Native `stdio` MCP Server & Lock-Aware Bridge (`pure_gemini_mcp.py`, `ag_v4_lib/mcp_server.py`)**: Adds `pure-gemini-mcp` exposing 19 atomic `pg_*` tools and `pure-gemini://` resources over JSON-RPC 2.0 (auto-detecting both newline-delimited and `Content-Length` framed streams). `HarnessBridge` automatically co-exists with active background `GlobalSupervisor`/`V4Runner` daemons via tamper-proof private receipts or executes on-demand in-process when no daemon is running.
- **One-Shot Synchronous CLI (`pure_gemini_v4.py call`, `pure_gemini_supervisor.py call`)**: Enables terminal-based agents and scripts to invoke any slot or supervisor action in a single command (`--action`, `--payload`, `--json`) without hand-crafting `req_*.json` files.
- **Threat-Model Realignment & Optional Network-Disabled Container Sandbox (`ag_v4_lib/git_ops.py`, `ag_v4_lib/runner_v4.py`, `ag_v4_lib/supervisor.py`, `SECURITY.md`)**: Separates local guardrails (`isolation="host"`) from container execution (`isolation="docker"`), running verification, targeted tests, configured `diag_cmd`, dependency setup, and checkpoint snapshot commands in `docker`/`podman` with `--network none --cap-drop ALL --security-opt no-new-privileges`. Default Docker diagnostics only parse Python AST and do not invoke host linters.
- **Polyglot AST Dependency Graph + `test_impact` Affected-Test Selection (`ag_v4_lib/sqlite_index.py`, `ag_v4_lib/runner_v4.py`)**: Fixes Python subdirectory absolute `from pkg.sub import ...` resolution, adds lexical comment stripping, transitive TypeScript/JS barrel re-export resolution (`export { X } from` / `export * from`), Go `go.mod` package edges, Rust `mod` / `use crate::` edges, optional dynamic `tree_sitter_languages` acceleration, and `action="test_impact"` (`pg_test_impact`) BFS affected-test execution.
- **Single-Engine Default Installers & Repositioned Docs/Skills (`scripts/install_autonomy.sh`, `scripts/install_local.sh`, `scripts/install_windows.ps1`, `skills/pure-gemini-v4/SKILL.md`)**: Freezes V2/V3 as benchmark-only baselines (`V4_ONLY=1` by default across all installers, syncing `pure_gemini_mcp.py`) and repositions documentation around cross-platform deterministic engineering guardrails.

### Release Regression Fixes and Local Validation
- `test_impact` indexes and runs in the requested sub-worktree, exposes MCP `sub_id`, retains every changed input, and executes all selected tests in batches instead of truncating at 50 inputs or 25 tests. Deleted/unindexed inputs, parse errors, or no affected tests fall back to the configured full recipe.
- Go dependency analysis includes same-package edges and runs targeted tests by package; Rust grouped `use` imports expand into dependency edges.
- Docker auto-runner selection honors configured pytest/unittest recipes. Uniquely named containers are force-removed after timeouts.
- Private receipts must match request ID, action, and payload hash. MCP resource reads reject unsafe paths/non-regular files and return at most 1 MiB of file content with a truncation marker.
- Serverless `slot_open` rejects explicit `spawn_daemon=true` with `BACKGROUND_SUPERVISOR_REQUIRED` instead of implying a persistent daemon was started.
- The macOS installer waits a bounded interval for the old launchd job to disappear after `bootout`, preventing immediate `bootstrap` failures. Reinstallation and the independently launched installed runtime passed verification, including MCP version 4.3.0, 19 tools, and the slot-to-checkpoint lifecycle.
- Managed slot shutdown now requests a normal exit through private PID-bound state, waits for database/lock cleanup, and uses forced termination only as a bounded fallback. Restart clears stale signals; real Windows shutdown cases run three additional repetitions in CI.
- Independent read-only review identified 11 substantive issues, addressed with regression coverage. Python 3.9.6 and 3.14.4 each reported `Ran 78 tests`, `OK (skipped=4)`; this includes 13 new release regression cases and two shutdown/fallback regressions. All four opt-in real-Docker cases passed Linux CI. Current 5,000-file V4 benchmark: cold 31.95 ms, warm 13.53 ms, idle kqueue CPU 0.095 ms over 601 ms. See [release notes](./docs/RELEASE_NOTES_v4.3.0.md) for limits and cross-platform evidence.

## [4.2.3] - 2026-11-25

### Real-Device Windows Live E2E Verification Closure
- **Windows Console/Pipe UTF-8 Stdio & UTF-8 BOM Support (`ag_v4_lib/platform_compat.py`, `pure_gemini_v4.py`, `pure_gemini_supervisor.py`, `ag_v4_lib/kqueue_watcher.py`, `ag_v4_lib/git_ops.py`)**: Adds `configure_utf8_stdio()` + `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8` so Chinese/Unicode CLI output (`pure-gemini-v4 check`) never hits `cp1252` `UnicodeEncodeError` on Windows, and switches JSON readers to `utf-8-sig` so UTF-8 BOM payloads from Windows PowerShell 5.1 / Notepad parse cleanly.
- **Beyond-EOF Virtual Lock Offset on Windows (`ag_v4_lib/platform_compat.py`)**: Locks byte `0x40000000` in `lock_file()` on Windows so JSON PID metadata at offset `0` remains readable by external tools/scripts without `ERROR_LOCK_VIOLATION`.
- **Exhaustive Live Windows E2E & Installer CI (`tests/test_v4_windows_live_e2e.py`, `.github/workflows/ci.yml`)**: Verifies live NTFS Directory Junction blocking (`mklink /J`), real Headless Chrome/Edge screenshot + DOM capture, UTF-8/space paths, `reload` self-respawn, `pure_gemini_v4.py check`, and live `scripts\install_windows.ps1` install -> `ping` -> `-Uninstall` on `windows-latest`.

## [4.2.2] - 2026-11-25

### Deep Polish & Real-World Windows Edge-Case Closure (9/9 Closed)
- **Non-Admin PowerShell Installer Fallback (`scripts/install_windows.ps1`)**: Automatically falls back to user-level `HKCU:\Software\Microsoft\Windows\CurrentVersion\Run` + hidden `Start-Process` when run in a standard (non-Administrator) PowerShell session, installs V4-only by default on Windows, and cleans up both Scheduled Task and Registry autostart entries on `-Uninstall`.
- **Pure-Stdlib Pre-Audited `tarfile` Archive Extractor & Process-Tree Kill (`ag_v4_lib/git_ops.py`, `ag_v4_lib/platform_compat.py`)**: Replaces external `tar -xf -` in `extract_git_archive()` with stdlib `tarfile` in-memory pre-audit (checking every member and link target *before* writing to disk, with unprivileged Windows internal-link copy fallback), and uses `taskkill /F /T /PID` via `kill_process_tree()` on Windows timeouts.
- **Quote-Aware Stage Splitting & Mid-Token Quote Unwrapping (`ag_v4_lib/git_ops.py`)**: Preserves quoted `&&` (`-k "foo && bar"`) and unwraps mid-token quotes (`--junitxml="a b.xml"`) on Windows while keeping literal backslashes intact.
- **Auto-`STALE` Detection on Non-`kqueue` Hosts & Windows `reload` Self-Respawn (`ag_v4_lib/kqueue_watcher.py`, `ag_v4_lib/runner_v4.py`, `pure_gemini_supervisor.py`)**: Tracks target `(mtime_ns, size)` deltas in `KqueueWorkspaceWatcher` fallback mode (plus 2s throttled `mark_verify_stale_if_needed()` checks), and respawns a fresh background supervisor after `sup.close()` on Windows `reload`.
- **Full `safe_replace` / `is_symlink_or_junction` Alignment, Per-User Windows Python & Friendly V2/V3 Guard (`ag_v4_lib/supervisor.py`, `ag_v4_lib/runner_v4.py`, `pure_gemini_v3.py`, `pure_gemini_runner.py`)**: Aligns all mailbox `.replace()` and `.is_symlink()` calls in `GlobalSupervisor`, permits per-user Windows `sys.executable.parent` under `%LOCALAPPDATA%\Programs\Python`, and exits cleanly with a helpful V4 hint if legacy POSIX V2/V3 entrypoints are invoked on Windows.

## [4.2.1] - 2026-11-24

### Multi-Agent Windows Security & Runtime Hardening Closure
- **Windows Shell/LOLBins, `.exe` Suffix & Drive-Prefix Containment (`ag_v4_lib/supervisor.py`)**: Adds Windows shells/LOLBins (`cmd`, `powershell`, `pwsh`, `wscript`, `cscript`, `mshta`, `rundll32`, `regsvr32`, `certutil`, `bitsadmin`, `msiexec`, `schtasks`, `reg`, `wmic`, `wsl`, `forfiles`) to `FORBIDDEN_RAW_BINARIES`, strips `.exe`/`.cmd`/`.bat`/`.com`/`.ps1` suffixes via `_normalize_exe_name()` across all policy/allowlist checks, rejects colon drive-prefixed binaries (`C:git.exe`), and protects `%USERPROFILE%\AppData` in `_validate_host_cwd()`.
- **Backslash `..\`, Case-Insensitive `.GIT`, UNC/Drive & NTFS Junction Defenses (`ag_v4_lib/git_ops.py`, `ag_v4_lib/supervisor.py`, `ag_v4_lib/ui_probe.py`, `ag_v4_lib/platform_compat.py`)**: Normalizes backslashes across `check_argv_safety()`, `resolve_safe_repo_path()`, `is_ephemeral_cache_path()`, and `ui_probe._check_relative_asset_no_symlink()`; blocks case-insensitive `.GIT`, Windows drive/UNC paths (`C:\...`, `\\server\share`), and protocol-relative `//attacker/share` SMB leaks on `file://` targets; detects NTFS junctions via `is_symlink_or_junction()`; narrows `C:\ProgramData` prefix to `C:\ProgramData\chocolatey`.
- **Windows Runtime Reliability (`ag_v4_lib/platform_compat.py`, `ag_v4_lib/git_ops.py`, `ag_v4_lib/runner_v4.py`, `ag_v4_lib/kqueue_watcher.py`, `ag_v4_lib/ui_probe.py`)**: Fixes `msvcrt` blocking lock 10s `EDEADLK` cap, removes double-`unquote` in `file_uri_to_path()`, adds `safe_replace()` retry on `WinError 5/32`, `rmtree_robust()` for read-only cleanup & Chrome profile dirs, explicit `encoding="utf-8", errors="replace"` + `CREATE_NO_WINDOW` across subprocesses, `.as_posix()` in `rollback_epoch`, `.venv/Scripts` discovery in `test_target`, and `O_BINARY` + `PermissionError` retry in `read_complete_json_fast()`.
- **Hardened `install_windows.ps1`, Expanded Windows CI & Updated Docs**: Filters out `*\WindowsApps\*` stubs, stops prior `PureGeminiSupervisor` PIDs before reinstall/uninstall, adds `tests/test_v4_hardening_round6.py` to `windows-latest` CI, and documents Windows/Linux Seatbelt differences clearly in `docs/Pure_Gemini_V4_Manual_CN.md`.

## [4.2.0] - 2026-11-24

### Native Windows Support & Cross-Platform Compatibility Layer
- **Cross-Platform OS Compatibility Module (`ag_v4_lib/platform_compat.py`)**: Extracts all POSIX-only primitives (`fcntl.flock`, `pwd.getpwuid`, `os.chmod`, `stat.S_IWOTH`, trusted system directories, Chromium discovery, and `file://` URI decoding) into a zero-dependency cross-platform layer supporting macOS, Linux, and native Windows (`msvcrt.locking`, `USERPROFILE`, `url2pathname` for `file:///C:/...`, `CREATE_NO_WINDOW` hidden child daemons).
- **Windows-Safe Bounded Subprocess & Command Parsing (`ag_v4_lib/git_ops.py`)**: Adds a threaded pipe reader for `_run_single_argv_bounded()` on Windows (avoiding POSIX-only `select.select` on pipes), preserves Windows backslashes in `parse_command_stages()`, supports `.venv/Scripts` and non-symlink fallback in `prepare_hermetic_deps()`.
- **Windows Zero-Popup Scheduled Task Installer (`scripts/install_windows.ps1`)**: One-command PowerShell installer supporting `-Policy standard|turbo`, `-V4Only`, and `-Uninstall`, registering a hidden logon Task Scheduler job (`PureGeminiSupervisor`) via `pythonw.exe`.
- **Cross-OS CI Matrix (`.github/workflows/ci.yml` + `tests/test_v4_windows_compat.py`)**: Adds `test-windows` (`windows-latest`, Python 3.13) with PowerShell parser syntax validation and Windows V4 core/E2E/compat test execution (`47/47` tests passing locally on macOS Python 3.9–3.14).

## [4.1.7] - 2026-11-24

### Round-6 Deep Code-Review Hardening & Performance Closure (2 P1 + 2 P2 + 1 P3)
- **[P1-1] Named-Remote-Only Guard for `host_exec` `git push / fetch / pull` (`ag_v4_lib/supervisor.py`)**: Blocks direct remote URLs (`://`, `git@`, `http:`, `https:`, `ssh:`, `file:`, `ext::`) in `check_argv_safety()` for `git push`, `fetch`, and `pull`, preventing unauthorized exfiltration to arbitrary external repositories and unsafe transport protocols while keeping configured named remotes (e.g. `origin`) working seamlessly.
- **[P1-2] Full DNS Isolation on `file://` Targets & Zero Background Networking in `probe_ui` (`ag_v4_lib/ui_probe.py`)**: Adds `FILE_HOST_RESOLVER_ISOLATION_FLAG` (`--host-resolver-rules=MAP * ~NOTFOUND`) for local `file://` targets so runtime JS cannot probe arbitrary `localhost`/`127.0.0.1` ports (preserving loopback exclusion only for explicit `http://localhost:...` targets), and appends `--disable-background-networking` and `--disable-sync` to Headless Chromium invocations.
- **[P2-1] Extended macOS Seatbelt Credential Read-Containment (`ag_v4_lib/supervisor.py`)**: Expands `_build_macos_seatbelt_profile()` `deny file-read*` rules to cover `~/.kube`, `~/.docker`, `~/.config/gcloud`, `~/.netrc`, `~/.git-credentials`, `~/.npmrc`, `~/.pypirc`, `~/.zsh_history`, and `~/.bash_history`.
- **[P2-2] Configurable `--policy standard|turbo` Installer Flag (`scripts/install_autonomy.sh`)**: Adds `--policy standard|turbo` (and `--policy=...`) validation to the LaunchAgent bootstrapper so operators can deploy in locked-down `standard` preset mode out of the box.
- **[P3-1] Batched SQLite FTS5 `executemany()` Indexing & Updated V4.1.7 Usage Manual (`ag_v4_lib/sqlite_index.py`, `docs/Pure_Gemini_V4_Manual_CN.md`, `README.md`, `SECURITY.md`)**: Replaces per-symbol FTS5 insert loops with `executemany()` batch writes and ships a complete V4.1.7 Chinese usage & troubleshooting manual with `40/40` zero-warning tests (`tests/test_v4_hardening_round6.py`).

## [4.1.6] - 2026-11-24

### Round-5 Zero-Context Re-Audit Closure (2 P1 + 4 P2 + 3 P3)
- **[P1-1] `probe_ui` Root-Relative `/` Block on `file://`, Full Subresource Tag Coverage & Chromium `--host-resolver-rules` (`ag_v4_lib/ui_probe.py`)**: Treats root-relative `/...` asset or `<base href>` references on `file://` targets as `[ASSET_ESCAPE]` in Stage 1 (matching Chromium's `file:///` root resolution), expands `_StaticHTMLInspector` across `iframe` (including recursive `srcdoc`), `embed`, `object`, `video`, `audio`, `source`, `track`, `image`/`feimage`/`use`, `input[type=image]`, `srcset`, `<base href>`, `<meta http-equiv="refresh">`, and all `<link href>` attributes, normalizes `wt_res` in external JS checks, and adds `--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE localhost , EXCLUDE 127.0.0.1 , EXCLUDE ::1` to Headless Chromium.
- **[P1-2] Tier-2 `<slot>/ctl/` & `_supervisor/ctl/` Symlink Write-Through & Request Containment (`ag_v4_lib/git_ops.py`, `ag_v4_lib/kqueue_watcher.py`, `ag_v4_lib/runner_v4.py`, `ag_v4_lib/review_board.py`, `ag_v4_lib/ui_probe.py`, `ag_v4_lib/supervisor.py`)**: Adds `ensure_safe_ctl_path()`, `safe_ctl_write_bytes()`, and `safe_ctl_write_json()`, enforces `O_NOFOLLOW` + symlink rejection on `ctl/requests/req_*.json`, blocks symlinked `REVIEW_FEEDBACK.json` / `REVIEW_DIFF.html` / `UI_DIAGNOSTICS.md` / `artifacts/*.png` / `HANDOFF.md` / `responses/res_*.md`, and hardens `atomic_write_bytes()` against symlink targets or parents across V4, V3, and V2.1.
- **[P2-1] Tracked `vendor/` / `build/` / `target/` / `dist/` Detection in `check` Mode & `active_sub_worktrees` (`pure_gemini_v4.py`, `pure_gemini_v3.py`, `pure_gemini_runner.py`, `ag_v4_lib/runner_v4.py`, `ag_v3_lib/runner_core.py`)**: Updates final delivery `check` mode and sub-worktree dirty counts to preserve Git-tracked edits (`xy != "??" or not is_ignored_ephemeral_path(rel, tracked)`), preventing uncommitted edits to tracked `vendor/` or `build/` files from passing `check`.
- **[P2-2] Non-Short-Circuiting `slot_dispatch` Recipe Validation & Live Daemon Sync (`ag_v4_lib/supervisor.py`)**: Independently validates `override_verify`, `slot_config.json`, `verify_state.json`, and active managed daemon recipes under `standard` mode (terminating stale `turbo` daemons on policy violation) and restarts/syncs managed slot daemons when an explicit `verify` override changes the active recipe.
- **[P2-3] Universal `$HOME/.*` & `<slot>/ctl` CWD Guard + Nested Worktree `.git` Pointer Seatbelt Regex (`ag_v4_lib/supervisor.py`)**: Blocks all `$HOME/.*` hidden dot-directories and `<slot>/ctl` paths in `_validate_host_cwd()`, and appends trailing Seatbelt `deny file-write*` regex rules covering `$HOME/.[^/]+`, `<workspaces_root>/<slot>/ctl`, and nested `<cwd>/.+/(.git|.git.lock)` pointer files.
- **[P2-4] Hunk-Interior `--- ` / `+++ ` Line Preservation in `parse_unified_diff` (`ag_v4_lib/review_board.py`)**: Scopes unified-diff file headers strictly to `curr_hunk is None`, ensuring deleted `-- ...` (`--- ...`) and added `++ ...` (`+++ ...`) lines inside `@@` hunks retain exact line numbers and never overwrite file metadata.
- **[P3-1..3] Strict `REPO_NAME_RE`, `0o600` `audit.log` + Single-Token URL Redaction + `rg --no-config`, & Primary-Key `file_ast_cache` Signature Lookup (`ag_v4_lib/supervisor.py`, `ag_v4_lib/sqlite_index.py`)**: Rejects `.`/`..`/leading-punctuation repo names, opens `audit.log` at `0o600`, redacts `https://token@host` single-token URLs and dotted `glpat-*` tokens, prepends `--no-config` (and strips `RIPGREP_CONFIG_PATH`) on `host_exec` `rg`, and resolves trigram-only symbol signatures via indexed `file_ast_cache` primary-key lookups.

## [4.1.5] - 2026-11-24

### Round-4 Zero-Context Deep Audit Closure (5 P1 + 7 P2 + 4 P3)
- **[P1-1] Seatbelt Runtime Package, `~/.local`/`~/.cargo` & Worktree `.git` Pointer Protection (`ag_v4_lib/supervisor.py`)**: Protects `RUNTIME_PKG_DIR`, `~/.local`, and `~/.cargo` in `_validate_host_cwd()` and trailing Seatbelt `deny file-write*` rules, locks worktree `.git` pointer files as well as `.git/(hooks|info)`, `.git/config*`, and `.git/worktrees/*/(config|commondir|gitdir)`.
- **[P1-2] `probe_ui` Cross-File Isolation, Immediate `[ASSET_ESCAPE]` Abort & Loopback HTTP Guard (`ag_v4_lib/ui_probe.py`)**: Removes `--allow-file-access-from-files` from Headless Chromium flags, aborts Stage 1 immediately before launching Stage 2 if `[ASSET_ESCAPE]` is detected, and restricts HTTP/HTTPS probe targets to `localhost` / `127.0.0.1` / `::1`.
- **[P1-3] Tracked-File Preservation Under `vendor/`/`build/`/`target/`/`dist/` (`ag_v4_lib/git_ops.py`, `ag_v4_lib/runner_v4.py`, `ag_v3_lib/*`)**: Introduces `is_ignored_ephemeral_path(rel, tracked_files)` and tracked-aware status/index handling in `FastTreeHasher`, `list_all_verify_inputs`, `checkpoint`, and `rollback_epoch`, ensuring tracked files inside `vendor/` or `build/` invalidate tree hashes on edit, get backed up in `.tar` archives before rollback, and are never stripped from commits.
- **[P1-4] Normalized `standard` Preset Flags, Stored-Recipe Re-Validation & Expanded `check_argv_safety` (`ag_v4_lib/supervisor.py`)**: Normalizes single/double-dash Go flags (`--exec`, `--toolexec`, `--overlay`, `-C`) and glued pytest short flags (`-c*`, `-o*`, `-p*`), re-validates stored `slot_config.json` / `verify_state.json` recipes in `slot_dispatch` under `standard` mode, and blocks `gh -at` / `-F` / `--body-file` / `--notes-file`, `rg -L` / `--follow`, `git push --exec`, `git --ext-diff`, `git config --file=...`, and `python -m pytest` unsafe flags.
- **[P1-5] In-Repo V2.1 `pure_gemini_runner.py` Hardening**: Rejects leading-hyphen file paths, opens lock files with `"a+"` (truncating only after `flock` succeeds), and passes `--no-config -e <pat> -- .` to `rg`.
- **[P2-1..7] Virtualenv `PATH` Priority, Self-Healing `pre_existing_staged`, Supervisor `inflight` Recovery, Lexical `tsconfig` JSONC Parser, SQLite `busy_timeout`, Safe Review JSON Escaping & `sub_worktree` Detached-`HEAD` Guard**: Appends `standard_tool_paths()` after active `PATH` (preserving virtualenv/CI Python precedence), self-heals `pre_existing_staged` against live staged files with 200-item chunked cache resets, adds `inflight` recovery + `0o600` initial log open + hookless `gh_create_private` push to `GlobalSupervisor`, replaces regex comment stripping with string-preserving `_strip_jsonc()`, sets `PRAGMA busy_timeout = 5000` and non-colliding `(rel_path, symbol_name, signature)` keys in `search_code()`, escapes `<`/`>`/`&` as Unicode sequences in `REVIEW_DIFF.html` with binary diff support, and blocks detached-`HEAD` `sub_worktree` creation while resolving actual sub-worktree branches on `merge`/`remove`.
- **[P3-1..4] Unified `4.1.5` Version Sync, `--v4-only` Installer Flag, Benchmark Cache Assertions & `test_v4_blind_audit_v415.py` Suite**.

## [4.1.4] - 2026-11-24

### Diagnostics & CI Reliability
- **`ping` Keychain Probe `HOME` Injection (`ag_v4_lib/supervisor.py`)**: `_probe_host_capabilities()` now sets `env["HOME"] = str(real_user_home())` (matching `gh_status` and `host_exec`), ensuring `ping` accurately reports `gh_keychain_authenticated: true` and the active GitHub account under macOS LaunchAgent sessions.
- **Zero-Queue-Cancellation Private-Repo macOS CI (`.github/workflows/ci.yml`)**: Consolidates macOS verification (`Python 3.9` baseline + `Python 3.13` + `kqueue` benchmark) into a single `macos-latest` VM job alongside 3 parallel `ubuntu-latest` (`3.10`, `3.11`, `3.13`) jobs and `concurrency` auto-cancellation, eliminating GitHub Free private-repo parallel macOS runner queue timeouts while preserving full version and OS coverage.

## [4.1.3] - 2026-11-23

### Red-Team Blind-Audit Closure (P1 / P2 / P3)
- **[P1] Seatbelt `$HOME`/Runtime Write Protection & Verified `git-common-dir` (`ag_v4_lib/supervisor.py`)**: `_validate_host_cwd()` rejects `cwd="~"`, bare temp roots, `workspaces_root`, `_supervisor`, and runtime library dirs (`~/ag_v4_lib`). `_build_macos_seatbelt_profile()` unlocks `git-common-dir` only when verified against a bound slot's `binding.json["main_repo"]` (blocking forged `cwd/.git`), and places trailing high-priority `deny file-write*` rules on `.git/hooks`, `.git/config`, supervisor scripts, `~/.ssh`, `~/.config`, `~/Library`, and `state_root`.
- **[P1] `git` Subcommand Allowlist, Read-Only `git config` & `-c core.hooksPath=/dev/null` (`ag_v4_lib/supervisor.py`)**: `check_argv_safety()` enforces `ALLOWED_GIT_SUBCOMMANDS` (blocking custom aliases and `git hook`), restricts `git config` strictly to read-only `--get` / `--list` queries, blocks destructive push flags (`-uf`, `:branch`), and prepends `-c core.hooksPath=/dev/null` on all supervisor-executed `git` commands.
- **[P1] Strict `slot` Name & Detached-`HEAD` Validation (`ag_v4_lib/git_ops.py`, `ag_v3_lib/hermetic_git.py`, `ag_v4_lib/supervisor.py`)**: Enforces `SLOT_NAME_SAFE_RE` and blocks reserved `_supervisor` / `..` traversal on non-empty slot names as well as `branch="HEAD"` detached specifiers across V4 and V3.
- **[P1] Tokenized `standard` Preset Validator & `slot_dispatch` Policy Enforcement (`ag_v4_lib/supervisor.py`)**: `_is_standard_preset_recipe()` tokenizes stages via `shlex.split`, blocking `go test -exec`, `cargo test --config`, `pytest --confcutdir`, external `unittest -s` paths, and trailing arguments on `none`; `slot_dispatch` validates `verify` overrides under `allow_dynamic_slot_recipes=false`.
- **[P2] Glued Short-Flag/Symlink Containment, Private Slot Receipts, Nested-Repo Rollback & XSS-Safe Review UI**: Splits glued short flags (`-D/tmp/out`, `-f/etc/hosts`), checks relative symlinks inside `cwd`, reads `slot_dispatch` receipts from private `slot_st/receipts/`, supports `--policy standard` updates, archives untracked nested Git dirs and prunes empty parent dirs on rollback, and hardens `REVIEW_DIFF.html` with `-c core.quotePath=false`, lossless whitespace filenames, and escaped DOM comment rendering.
- **[P3] Child-Daemon `PYTHONWARNINGS=error` CI & Paced `0.6s` Idle Benchmark (`ci.yml`, `bench_v3_vs_v4.py`)**: Propagates `PYTHONWARNINGS=error` to spawned daemons in CI, adds `bash -n scripts/*.sh`, and paces V3 idle polling to `0.2s` ticks bounded to the exact `0.6s` wall-clock window.

## [4.1.2] - 2026-11-23

### Security, Isolation & Engineering Hardening
- **[P1] Anti-Masquerading System Binary Pinning & Universal Seatbelt Write-Sandbox (`ag_v4_lib/supervisor.py`)**: `resolve_trusted_host_binary()` rejects any `argv[0]` containing path separators (`./gh`, `../git`) and resolves tools exclusively against trusted system/Homebrew prefixes (ignoring `cwd`, `/tmp`, and user-writable `$HOME` paths). Native macOS `LaunchAgent` sessions now apply Seatbelt `cwd` write-containment across all `host_exec` invocations, including verified system `gh`.
- **[P1] Lossless `git ls-files -z` Untracked Cleanup & Tracked-Set Guard (`ag_v4_lib/git_ops.py`, `ag_v4_lib/runner_v4.py`, `ag_v3_lib/*`)**: Replaced remaining line-based `.strip()` untracked/staged enumerations with NUL-delimited `list_untracked_files_z()`, `list_tracked_files_z()`, and `list_staged_files_z()`, preventing untracked files with leading/trailing spaces (`" foo.py"`) from unlinking adjacent tracked files (`"foo.py"`) during `rollback_epoch`.
- **[P1] Strict Slot Identity & Branch Verification (`ag_v4_lib/git_ops.py`, `ag_v4_lib/supervisor.py`, `ag_v3_lib/hermetic_git.py`)**: `provision_workspace_slot()` and `slot_open` verify `git-common-dir` repository identity, `binding.json` ownership, and checked-out branch whenever a slot already exists, failing deterministically with `SLOT_REPO_MISMATCH` or `SLOT_BRANCH_MISMATCH` instead of silently reusing another repository's worktree.
- **[P2] Pre-Commit Untracked File Visibility in `REVIEW_DIFF.html` & `DIFF_BUNDLE.md` (`ag_v4_lib/review_board.py`)**: `_synthesize_untracked_diff_blocks()` synthesizes unified `new file` diff hunks for untracked worktree files without mutating `.git/index`, enabling line-level review comments on newly created files prior to `checkpoint`.
- **Two-Tier Trust Model & `standard` Preset Mode (`SECURITY.md`, `ag_v4_lib/supervisor.py`)**: Documented the trust boundary between `_supervisor/ctl` (host autonomy plane) and `<slot>/ctl` (locked task execution plane), adding `allow_dynamic_slot_recipes: false` preset enforcement for `policy_mode: "standard"`.
- **Empirical `getrusage` Idle Benchmark & All-Green Cross-OS CI (`benchmarks/bench_v3_vs_v4.py`, `.github/workflows/ci.yml`)**: Replaced constant `0.0` idle metric with `resource.getrusage` (`RUSAGE_SELF` + `RUSAGE_CHILDREN`) CPU measurements over live `KqueueWorkspaceWatcher` wait windows, and updated Ubuntu/macOS Python CI matrix (`macos-latest` 3.9/3.11/3.13 + `ubuntu-latest` 3.10/3.11/3.13).

## [4.1.1] - 2026-11-23

### Security & Reliability Fixes
- **[P1] Lossless Binary Porcelain Parsing & Verified Rollback Backups**: Fixed `sh_git()` preserving column-0 leading spaces, migrated status parsing to `parse_porcelain_z()`, and enforced pre-reset tarball member verification (`ROLLBACK_BACKUP_FAILED`).
- **[P1] Public-Repo Overwrite Protection in `gh_create_private`**: Verified `isPrivate == true` and `visibility == "PRIVATE"` on existing same-named repositories (`PUBLIC_REPO_CONFLICT_BLOCKED`).
- **[P1] Three-Layer `host_exec` Privilege Hardening**: Scoped default Turbo allowlist (`policy_schema_version: 2`) to `{"git", "gh", "rg"}`, hardened `check_argv_safety()`, and added macOS Seatbelt write-containment.
- **[P1] Hermetic Clean-Archive Symlink Escape Prevention**: Added `audit_archive_symlinks()` rejecting committed symlinks escaping the snapshot directory (`ARCHIVE_SYMLINK_ESCAPE`).
- **[P2] Lock-Aware `slot_dispatch` Routing**: Routed `slot_dispatch` payloads via active slot mailboxes when `runner.lock` is held.

## [4.1.0] - 2026-11-23

### Added
- **Global Zero-Popup Turbo Supervisor (`pure_gemini_supervisor.py`, `ag_v4_lib/supervisor.py`)** and **`scripts/install_autonomy.sh`**.

## [4.0.0] - 2026-11-22

### Added
- **macOS `select.kqueue` Zero-Idle Watcher**, **`FastTreeHasher`**, **SQLite WAL AST + Dual-FTS5 + Persistent Memory**, **`probe_ui`**, **`REVIEW_DIFF.html`**, and **`git merge-tree --write-tree`**.
