# Contributing to Pure-Gemini

Contributions from both human engineers and AI coding agents are welcome!

## Core Engineering Standards

1. **Zero Mandatory External Dependencies**: Keep the core runtime (`pure_gemini_v4.py` and `ag_v4_lib/`) 100% compatible with the Python standard library (`>= 3.9`) plus standard developer CLI tools (`git >= 2.38`). Optional accelerators must degrade gracefully when absent.
2. **Python 3.9 – 3.14 Compatibility**: Always include `from __future__ import annotations` at the top of every Python module so PEP 604 union types (`str | None`) work cleanly on macOS Command Line Tools Python 3.9.6.
3. **Strict Subprocess Hygiene**: Never use `shell=True`. Bound all subprocess stdout/stderr streams and timeouts via `run_cmd_stages_bounded`.
4. **No Personal Paths or Ephemeral Artifacts**: Never hardcode `/Users/<name>` or commit `.db`, `.pyc`, or temporary workspace state.

## Pre-PR Verification Checklist

```bash
python3 -W error -m py_compile pure_gemini_v4.py pure_gemini_v3.py pure_gemini_runner.py ag_v4_lib/*.py ag_v3_lib/*.py tests/*.py benchmarks/*.py
python3 -m unittest discover -s tests -v
python3 benchmarks/bench_v3_vs_v4.py --files 5000
```
