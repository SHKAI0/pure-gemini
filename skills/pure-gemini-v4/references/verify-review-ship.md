# Workflow 3: Verification-Before-Completion, Blind Review & Clean Ship

Activate this playbook BEFORE claiming any task is finished, fixed, or ready to merge/deliver.

## Iron Law: No Completion Claims Without Fresh Execution Evidence

Saying *"this should work"* or citing an earlier `PASS` before your latest edit is strictly forbidden. Every edit invalidates prior verification (`STALE`).

### Step 1: Fast Local Signal (`diagnose` + `test_impact`)
1. Run `diagnose` to catch syntax/AST/lint/type errors immediately.
2. Run `test_impact` to execute all unit tests reachable from your changed files in the dependency graph.

### Step 2: Full Registered Verification (`verify`)
- Run `verify` (`recipe_id="full"`). If a new repository has `verify="none"`, suggest or confirm a real recipe via `detect_recipes` (`pg_detect_recipes`) rather than pretending `none` is a pass.
- Confirm:
  - Exit code `0` (`status=PASS`);
  - Fresh `tree_hash` matches the current worktree;
  - Zero unexpected **`⚠️ SCOPE DRIFT`** warnings against your `SESSION_LEDGER` contract (`approved_files`).

### Step 3: Zero-Disconnect Local Independent Blind Review (`blind_review`)
- Run `slot_dispatch` with `action="blind_review"` (or MCP `pg_blind_review`) — runs strictly on the local host without Gemini cloud `invoke_subagent` disconnects.
- Inspect `ctl/BLIND_REVIEW.md` for:
  - Hardcoded secrets / tokens;
  - Merge conflict markers or leftover debug breakpoints;
  - Unsafe `shell=True` / dynamic `eval`/`exec` / bare `except:`;
  - Out-of-scope file edits or missing test coverage.
- Fix all `must_fix` findings and resolve any open `ctl/REVIEW_FEEDBACK.json` comments (`resolve_feedback`) before committing.

### Step 4: Hermetic Clean-Archive Checkpoint (`checkpoint`)
- Call `checkpoint` with a concise commit message. Pure-Gemini automatically exports a symlink-free clean snapshot of `HEAD` and re-runs the full verification recipe before accepting the commit, then generates `ctl/WALKTHROUGH.md` and updates `ctl/REVIEW_DIFF.html`.
- Update `SESSION_LEDGER.md` via `ledger_update` (`completed`, `current_step`, `pending_decisions=[]`).
- Report ONLY verified facts: exact commands run, pass counts, commit SHA, and any remaining caveats.
