# Workflow 1: Brainstorm, Light Grill-Me & Execution Contract

Activate this playbook BEFORE editing any code whenever a request is **L2 (open-ended, architectural, creative/aesthetic, multi-file >= 3 files, or ambiguous requirements)**.

## Hard Gate: Zero Edits During Alignment

- Never edit files, run mutating scripts, or click/fill in browsers before alignment is approved.
- If the project is locked in **Plan Mode** (`UF_IMMUTABLE`), treat any `PermissionError` or `PLAN_MODE_READONLY` as a hard stop — present options in text and wait for the user to unlock execution (e.g., menu bar 「放行 30 分钟」).

## Step 1: Read Context First (Silent Reconnaissance)

Before asking the user a single question, inspect:
1. `_supervisor/ctl/SESSION_LEDGER.md` (existing goals, pending decisions, pitfalls).
2. `<slot>/ctl/CODE_MAP_COMPACT.md` (PageRank + dirty-boosted repo overview; never dump raw giant files unless needed).
3. Targeted `search_code` / file reads for the exact module(s) involved.

Never ask the user facts that are already answered in the codebase!

## Step 2: Light Grill-Me (Max 1 Round, High-Signal Only)

Ask **3 to 5 concise questions** targeting ONLY **irreversible fork decisions** that would cause rework if guessed wrong:
- **Always provide a `(Recommended)` default option** for every question so the user can approve in 5 seconds (e.g., *"All recommended, go"*).
- Cover only real ambiguities: scope boundary, UX/style benchmark, breaking vs backwards-compatible behavior, or done criteria.
- **Anti-pattern**: Never invent filler questions for trivial L1 tasks (single-file deterministic fixes).

## Step 3: Record the 10-Line Execution Contract

Once the user approves, immediately persist the contract via `ledger_update` (or `pg_ledger(op="update")`):
- `approved_goal`: 1-sentence objective.
- `approved_files`: exact file paths or directory globs authorized for modification.
- `non_goals`: explicit things that MUST NOT be touched or broken.
- `done_criteria`: concrete verification checks proving completion.

Pure-Gemini will automatically monitor **Scope Drift** (`⚠️ SCOPE DRIFT`) if edits escape `approved_files`, and automatically captures a pre-unlock snapshot so the user can undo the entire turn in 0.1s via `undo_turn`.
