# Security Model & Threat Boundaries (V4.4 candidate)

## Native companion and browser boundary

The macOS companion is a per-user local application. It does not patch Gemini, suppress host consent, or register a connector through undocumented private configuration. Detected host versions and self-reported MCP client names are not authentication evidence.

The browser adapter uses a dedicated profile and session. Personal Chrome debugging endpoints and existing personal cookies are not auto-discovered. Browser content is untrusted input, and a webpage must not authorize new local operations. The dedicated browser profile may contain login sessions and is private state, not a shareable project artifact.

Update downloads are pinned to this project's GitHub release assets and verified against a same-release manifest hash. This protects integrity relative to the release account; it does not protect against compromise of that account. Archive paths and links are validated before activation. Stable compatibility constraints must be backed by actual host tests. Development candidate bundles are not a claim of Apple notarization or public distribution readiness.

Maintenance uses process-held leases and a recoverable activation journal. Failed startup checks trigger restoration of the previous runtime. Unknown or active execution state must not be treated as idle. Backups, workspaces and browser profiles are kept outside application versions so replacement does not silently erase user state.

Pure-Gemini separates **anti-hallucination engineering guardrails** (preventing well-intentioned AI agents from accidentally breaking git history, leaking private repos, or committing dirty artifacts) from **untrusted code sandboxing** (isolating untrusted test suites inside network-disabled containers).

---

## 1. Clear Threat-Model Separation: Guardrails vs. Container Sandboxing

### Layer A — Local Anti-Hallucination & Accident Guardrails (`isolation: "host"`, default)
- **What it protects against**: AI coding hallucinations and operational accidents—such as accidental `git push --force`, turning a private repository `--public`, modifying the developer's main checkout directly, committing `__pycache__` / `node_modules` / untracked files, or committing past unresolved human `must_fix` review comments.
- **Explicit boundary**: In `isolation: "host"` mode, running project test suites (`verify`, `quick_verify`, `test_target`) executes your repository's test code (`pytest`, `unittest`, `npm test`, `cargo test`, `go test`) as your local user account. Because an AI coding agent has write access to `worktree/` source and test files, **command-line argument allowlists (`check_argv_safety`) are accident-prevention guardrails, NOT an OS kernel boundary against malicious code execution inside untrusted repositories.**

### Layer B — Untrusted Repository Container Sandbox (`isolation: "docker"`)
- **When to use**: Whenever opening or verifying an untrusted external repository, third-party PR, or prompt-injection-exposed codebase.
- **How it works**: Pass `"isolation": "docker"` (with optional `"container_image": "python:3.12-slim"` or `"node:22-slim"`) in `pg_slot_open` / `slot_open` or `--isolation docker` on the CLI.
- **Enforced container flags (`build_container_stage_argv`, `shell=False`)**:
  - `--network none`: **No external or host network access** inside `verify`, `quick_verify`, `test_target`, custom `diagnose`, `deps_cmd`, and `checkpoint` clean-archive verification. Container-local loopback remains available. Images and dependencies must be prepared before offline execution.
  - `--cap-drop ALL` & `--security-opt no-new-privileges`: Drops all Linux capabilities and blocks setuid privilege escalation.
  - `-v <worktree_or_clean_archive>:/workspace:rw -w /workspace -e HOME=/tmp`: Exposes **only** the isolated slot worktree (or exported `git archive` temp directory)—zero access to `$HOME`, `~/.ssh`, `~/.aws`, `~/ag-runner-state`, or host Keychain credentials.
  - Non-root `--user <uid>:<gid>` mapping on POSIX hosts.
  - Each execution uses a unique container name and bounded `rm --force` cleanup, including timeout paths. Containers can write their mounted workspace; this mode does not prevent repository-file destruction or provide CPU/memory quotas.
  - Without a configured `diag_cmd`, Docker-mode diagnostics perform Python AST checks only; they do not discover or execute host linters. Configure `diag_cmd` for linters installed in the image.

---

## 2. Two-Tier Control Plane Architecture (MCP + Sync CLI + File Mailbox)

All three access paths—`pure_gemini_mcp.py` (`stdio` JSON-RPC 2.0), `pure-gemini-v4 call` / `pure-gemini-supervisor call`, and Connected-Folder file mailboxes (`ctl/requests/req_*.json`)—route through the same policy & receipt engine:

1. **Tier 1 — Host Orchestration Plane (`GlobalSupervisor` / `_supervisor/ctl/`)**:
   - Supports two policy modes in `~/ag-runner-state/_supervisor/host_policy.json`:
     - **`turbo` (default for personal local workstations)**: Allows opening slots with custom verification recipes and running pinned developer tools (`git`, `gh`, `rg` by default) via `host_exec`.
     - **`standard` (`--policy standard`)**: Disables `host_exec` and restricts `slot_open` / `slot_dispatch` strictly to tokenized preset test runners (`pytest`, `python3 -m unittest`, `npm test`, `cargo test`, `go test`, `none`) with dangerous config/plugin/exec flags blocked.
   - **Private Receipts**: Authoritative exit codes and outputs are written to `~/ag-runner-state/<slot>/receipts/<id>.json` (`0o600`, outside `~/ag-workspaces`). Both dispatch hops validate the original request ID, action and canonical payload hash before accepting a result. This prevents accepting a receipt for a replaced mailbox request; it is not a sandbox against another process running as the same host user.
   - **MCP Resources**: Resource paths reject symlinks/junctions and escapes from the workspace, use no-follow reads where supported, and limit each read to 1 MiB.

2. **Tier 2 — Task Slot Execution Plane (`V4Runner` / `<slot>/ctl/`)**:
   - **Immutable Recipes (`SECURITY_REJECTED`)**: Tier-2 requests can invoke registered slot actions (`verify`, `test_target`, `test_impact`, `probe_ui`, `sub_worktree`, `checkpoint`, etc.) only—arbitrary `verify_cmd` strings in Tier-2 payloads are unconditionally rejected.
   - **Symlink & NTFS Junction Defense**: Enforces `ensure_safe_ctl_path()`, `is_symlink_or_junction()`, `O_NOFOLLOW`, and `audit_archive_symlinks()` across macOS, Windows, and Linux.
   - **Isolated Frontend Probe (`probe_ui`)**: Launches Headless Chromium/Edge without `--allow-file-access-from-files`, with `--disable-background-networking`, `--disable-sync`, and full `MAP * ~NOTFOUND` DNS isolation on `file://` targets.
   - **Private Repository Publication Guard (`PUBLIC_REPO_CONFLICT_BLOCKED`)**: Verifies both `isPrivate == true` and `visibility == "PRIVATE"` before setting `origin` or pushing in `gh_create_private`.

---

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories on this repository before opening a public issue.
