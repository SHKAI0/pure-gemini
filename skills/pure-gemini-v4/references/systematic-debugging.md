# Workflow 2: Systematic Root-Cause Debugging

Activate this playbook on **any bug report, test failure, runtime exception, regression, or unexpected behavior**.

## Iron Law: No Fixes Without Root Cause Investigation First

Random trial-and-error edits destroy signal and corrupt working trees. Follow these 4 steps strictly:

### 1. Reproduce & Read the Dehydrated Error First
- Trigger the failing test or minimal reproduction via `test_target`, `verify`, or `diagnose`.
- Read the top **`### Error Summary (Dehydrated)`** block first (`file:line -> error`) before scrolling raw logs.
- Check recent diffs and `SESSION_LEDGER.md` pitfalls to see what changed most recently.

### 2. Trace Data Flow Using Code Intelligence
- Read `ctl/CODE_MAP_COMPACT.md` to see the blast radius (`in:` / `out:` / `[DIRTY]` / `[1-HOP]`).
- Use `search_code` (SQLite FTS5 + trigram exact search) to locate all callers and definitions across files.
- Trace backward from the failing line to the **origin of the bad state**, not just the symptom site.

### 3. Form One Explicit Hypothesis & Make the Smallest Fix
- State in 1–2 sentences: *root cause* + *why this minimal edit fixes it* + *what could regress*.
- Before attempting a risky refactor, ensure a snapshot exists (`snapshot_create` / menu bar 「立即保存快照」). If an attempt goes sideways, immediately restore cleanly via `undo_turn` instead of stacking hacks.
- **3-Strike Rule**: If 2 consecutive fix attempts fail to resolve the root cause, STOP editing, report the evidence, and re-examine architectural assumptions with the user.

### 4. Lock In a Regression Test
- Add or update a focused regression test that **fails without the fix and passes with it**.
- Run `test_impact` to verify all downstream modules imported by the edited file(s).
- Record any non-obvious trap in `SESSION_LEDGER.md` (`pitfalls`) via `ledger_update` so future sessions never repeat it.
