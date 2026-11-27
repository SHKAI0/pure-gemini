# Browser reuse validation — local 4.4.3 build 4431

Validated on 2026-11-25 on the development Mac. This is an installed local repair, not a new GitHub release or a claim that all Gemini browser workflows pass.

## Findings and changes

The existing adapter already used one managed profile (`<state-root>/_browser/profile`), namespace `pg` and session `m`. Its macOS executable selection used Chrome or Chromium, not Chrome Beta. The screenshot's Beta route was a different tool/session choice; this repair does not add access to personal Chrome profiles.

Repeated `launch` previously navigated the managed page to `about:blank`. It now preserves an existing page. The visible/headless preference survives close or external shutdown. A detected closed browser rejects ordinary page actions instead of implicitly starting a replacement; explicit `launch`/`open` can reuse its profile.

Real integration also reproduced an agent-browser 0.38.1 close/reopen race: a successful close response preceded daemon exit and socket cleanup. The adapter now waits within the existing total deadline for daemon exit before continuing a batch. A failed or timed-out check stops the batch without replaying browser actions.

Generated HANDOFF, MCP descriptions, the project-local skill and browser documentation now describe the same route. Global rules, personal skills, Gemini MCP configuration and personal browser profiles were not changed.

## Verification results

| Check | Observed result |
| --- | --- |
| Browser regression module | 27 passed; new regressions demonstrated failure before their fixes |
| System Python 3.9 browser/mailbox checks | 33 passed |
| Strict Python compilation | Exit 0 |
| Full unittest discovery | 333 run in 94.213 seconds: 329 passed, four optional Docker tests skipped |
| Required 5,000-file benchmark | Exit 0; kqueue idle CPU 0.107 ms, zero spurious wakeups |
| Real Chrome fixture | 13 checks passed; repeat launch preserved URL without another navigation, closed-page requests failed without restarting, immediate explicit reopen reused the profile |
| Synthetic persistence | A fixture-only persistent cookie was observed after reopen; a valid PNG screenshot was produced |
| App build | 4.4.3/build 4431; bundled Python 3.13.9 and agent-browser 0.38.1; all 29 bundled source files matched repository hashes |
| Installation | Exit 0, previous 4.4.2 retained for rollback; installed service passed live health check |
| Existing managed browser | Before/after installation and two real helper open-button clicks: same URL response hash, profile inode, saved mode and live browser/daemon PIDs |
| Final doctor | 4.4.3 running, browser ready, zero active tasks, no maintenance/recovery pending |

The fixture used a temporary profile and a loopback HTTP server, then closed its own browser and server. The existing user browser was checked without navigating, clicking page content, inspecting credentials or sending a post. Its URL was retained only as a hash in validation evidence.

An earlier test run was invalidated by disk exhaustion. After the user approved clearing only npm and Homebrew download caches, a clean rerun exposed an outdated version assertion; that assertion was updated and the complete suite rerun successfully. Failed attempts remain alongside the final evidence rather than being reported as passes.

## Evidence and rollback on this Mac

- Source/configuration backups and raw validation: `~/.codex/backups/pure-gemini-browser-reuse/20261125-174328/`. Original files are under `project/`; the prior public HANDOFF is under `installed/`; final documentation pre-edits are under `final-documentation/`.
- Installer rollback backup: `~/.codex/backups/pure-gemini-native/20261125-175351-2b385233`.
- Final test log: `validation/unittest-final.log` under the first backup root.
- Real fixture: `validation/browser-reuse-integration.json` and `validation/browser_reuse_integration.py`.
- Installed checks: `validation/install.json`, `validation/doctor-after-install.json`, `validation/bundle-source-verification.json` and `validation/live-browser-after-repeated-open.json`.
- Restore source files by copying their backed-up relative paths over the corresponding project files. The native helper's existing “恢复上一版” action uses the installer-maintained previous bundle; no rollback was performed during this repair.

## Remaining limits

- A native helper button and backend execution were verified. No new end-to-end Gemini conversation, tweet publication or authenticated-site session refresh was accepted in this repair.
- Gemini chooses its own tools. Updating the public HANDOFF cannot force an existing conversation to discard old instructions, bypass an approval, or prevent it from selecting another exposed tool. Resume using the current HANDOFF; diagnose host rejection instead of switching channels to evade it.
- Runtime preflight and driver execution are separate operations. External browser termination between them remains a lifecycle race.
- Persistent browser state does not make website logins permanent and does not import a personal Chrome session. Site expiry and user-directed profile changes remain outside this preservation check.
- This build has not been committed to a release tag, pushed, or published. The earlier release's acceptance record remains separate.
