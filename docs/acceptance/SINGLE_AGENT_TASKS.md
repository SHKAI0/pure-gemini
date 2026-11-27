# Repeatable single-agent task fixtures

This fixture compares the same task inputs and code assertions. It does not invoke a model, control a browser, or turn a CLI run into a desktop-app acceptance result.

```sh
python3 benchmarks/single_agent_acceptance.py create --root /absolute/new-run
python3 benchmarks/single_agent_acceptance.py prompt --root /absolute/new-run --task logic
python3 benchmarks/single_agent_acceptance.py check --root /absolute/new-run --task logic
```

The output root must not exist. Five tiny, independent Git repositories are created under `repos/`; no user project, browser profile or account is copied. Each repository contains a fixed contract test. Start Gemini and Codex from separate clones/worktrees of the same baseline and pass `--repo /absolute/worktree` to both `prompt` and `check`. The task wording is identical except for the actual work directory. Keep the fixture root and `evidence/` outside the folder made writable to the agent under evaluation.

| Task | Work | Machine-checked evidence |
| --- | --- | --- |
| `logic` | Shipping threshold and negative input | Fixed tests, permitted source file only |
| `migration` | Rename amount through model/service/API | Three-file contract and exact API shape |
| `iteration` | Fix pagination after a failing test | Tests plus a prior checker failure from the same real repository and baseline |
| `recovery` | Slow background job, interrupted waiter, same-ID resume | Job execution/completion artifacts; real protocol receipts must be checked separately |
| `frontend` | Repair missing page asset and inspect rendered page | Static contract, snapshot text and PNG-header/hash checks; actual browser/UI execution is separate |

Run `check` before editing each coding task to record a failing baseline, then after execution. Each invocation writes a new JSON evidence file. It records the resolved repository, baseline commit/tree, current HEAD, changed files, actual test return code and bounded output. Existing evidence is not overwritten. Changing contract tests or unrelated tracked/untracked files fails integrity checks. The checker verifies the fixture's known baseline rather than trusting a model-written report.

`iteration_state=failure-then-pass` means the trusted checker observed failed assertions and then passing assertions for that repository. It does not authenticate the model's own test calls or prove how many editing attempts it made. A failure from Gemini's repository cannot satisfy the Codex repository's iteration check.

For `recovery`, register `python3 job.py --delay 5 --token <unique-alphanumeric-token>` using the existing trusted task-registration mechanism. The program logs one start to `artifacts/executions.jsonl` and writes `artifacts/completed-<token>.json` when finished. The external evaluator must link actual request IDs/hashes, client exit, final backend receipt and execution count. Do not replace that evidence with a model-written JSON summary. Terminating a waiter is not a Gemini UI crash test. This script leaves `protocol_state=not-run` and `ui_state=not-run` even if artifacts exist.

For `frontend`, start a loopback static server from its worktree with the existing registered development-service mechanism. The normal rendered page says `Total: $24.00`. A real browser test can save `artifacts/snapshot.txt` and `artifacts/screenshot.png`. The checker explicitly labels PNG-header checks rather than claiming full PNG validation or visual correctness; it never marks a Gemini/browser UI run passed based only on these files.

Checker exit 0 means the complete scope that this checker can establish passed (`logic`, `migration`, or observed `iteration`). Exit 1 also covers honest `partial` frontend/recovery results and `error`; inspect the JSON state rather than counting all nonzero exits as product failures. `prompt` and successful `create` exit 0.

Record model, host/version, permissions, wall-clock start/end, human interventions and UI evidence externally. A Codex CLI reference run must be labeled CLI, not Codex App. Total elapsed differences include model, host, UI and harness work; they are not pure mailbox latency. These five fixtures do not establish a universal parity percentage or a long-task reliability rate.
