# Pure-Gemini V4.3.0 release notes

V4.3 adds 19 native MCP tools, synchronous `call` commands, optional network-disabled Docker/Podman execution, and V4-only default installation. File mailboxes remain supported; V2/V3 stay in the repository as historical benchmark baselines.

## Changes

- Affected-test selection uses the requested sub-worktree for both indexing and execution, with MCP `sub_id` support. It analyzes all changed inputs and batches all selected tests. Deleted/unindexed inputs, parse errors, or no affected tests fall back to the configured full verification recipe.
- Go gains same-package dependency edges and package-level test execution. Rust grouped `use` imports expand into dependency edges.
- Docker automatic runner selection honors configured pytest/unittest recipes. Default diagnostics perform Python AST checks without host linters; explicit `diag_cmd` runs inside the container. Container stages use unique names and are force-removed after timeouts.
- Private receipts are accepted only when request ID, action, and payload hash match. Resource reads validate containment, reject unsafe links/non-regular files, use no-follow opens where available, and return at most 1 MiB of file content with a truncation marker.
- On-demand `slot_open` defaults to no persistent daemon. Explicit `spawn_daemon=true` requires an active Supervisor or returns `BACKGROUND_SUPERVISOR_REQUIRED`.
- Managed slots receive a private PID-bound stop request, close database/lock resources normally, and exit before shutdown returns. Forced termination is a bounded fallback. Reopening clears stale stop signals; Windows CI repeats shutdown/lock-release checks three times.
- The macOS installer waits for the old launchd job to disappear after `bootout` before calling `bootstrap`, with a bounded timeout.

## Validation evidence

- Independent read-only review found 11 substantive issues; fixes have regression coverage, including 13 cases in `tests/test_v4_release_regressions.py`.
- Local Python **3.9.6** and **3.14.4** each reported **78 tests**, `OK (skipped=4)`. The four skipped tests are opt-in real-container cases in `tests/test_v4_container_live.py`, gated to Linux CI because this Mac has no Docker/Podman runtime.
- Current 5,000-file macOS sample: V4 tree hash **31.95 ms cold / 13.53 ms warm**; kqueue idle CPU **0.095 ms over 601 ms**. These are local observations and vary with hardware and load.
- The updated macOS installer exited 0 and its independent launchd service ran successfully. Installed stdio MCP reported version **4.3.0**, **19 tools**, and a successful supervisor ping. An installed subprocess lifecycle test passed slot creation, affected tests, full verification, review blocking/resolution, checkpoint, and resource reads.

Remote CI passed all three Linux Python jobs and all four real Docker tests (including timeout cleanup and pytest dispatch). Intel macOS Python 3.9/3.13 each passed 76 tests with four container skips after CI pinned Chrome for Testing and verified a real screenshot plus JavaScript-rendered DOM. Windows installer checks now parse multiline JSON explicitly; repeated runs exposed a slot shutdown/lock-release race that is tracked alongside final cross-platform results and publication in [PR #1](https://github.com/SHKAI0/pure-gemini/pull/1).

## Limitations

- Dependency analysis is static and cannot prove complete runtime dependency coverage. Full clean-archive verification remains the checkpoint gate.
- Prepare container images and dependencies before network-disabled execution. Isolation scope and remaining host operations are documented in [SECURITY.md](../SECURITY.md).
- Malformed-ID and empty-batch protocol corner cases are deferred. Supported transport/tool-flow tests do not constitute full MCP/JSON-RPC standards certification.

See the [Chinese manual](./Pure_Gemini_V4_Manual_CN.md) for usage and the [changelog](../CHANGELOG.md) for version history.
