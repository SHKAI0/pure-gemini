# CLAUDE.md

Read `AGENTS.md` and `ARCHITECTURE.md` first before modifying any code in this repository.

## Essential Commands

- Bytecode & syntax check (zero warnings allowed across Python 3.9+):
  `python3 -W error -m py_compile pure_gemini_v4.py pure_gemini_v3.py pure_gemini_runner.py ag_v4_lib/*.py ag_v3_lib/*.py tests/*.py benchmarks/*.py`
- Run full unit and end-to-end test suite:
  `python3 -m unittest discover -s tests -v`
- Run V3 vs V4 performance benchmark:
  `python3 benchmarks/bench_v3_vs_v4.py --files 5000`

## Critical Rules

1. Keep zero mandatory third-party PyPI dependencies (`dependencies = []` in `pyproject.toml`) and maintain Python >= 3.9 compatibility (`from __future__ import annotations` in every file).
2. Never introduce `shell=True` or allow arbitrary command strings from `ctl/requests/*.json`.
3. Never weaken `resolve_safe_repo_path()`, `validate_layout_dirs()`, symlink-free `verify_committed_head_snapshot()`, `REVIEW_FEEDBACK.json` checkpoint gating, or `git merge-tree --write-tree` conflict preflight.
4. Do not commit personal filesystem paths (`/Users/<username>`), tokens, or binary build/SQLite artifacts.
