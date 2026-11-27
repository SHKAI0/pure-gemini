"""
Pure-Gemini V4.7 Code Intelligence, Error Dehydration & Local Blind Review (`ag_v4_lib/code_intelligence.py`):
Zero external dependencies (Python >= 3.9 stdlib only).
1. `detect_project_recipes`: Read-only project stack sniffing (Python/Node/TS/Go/Rust) for verify & quick_verify recipes.
2. `dehydrate_error_output`: High-signal `file:line: error` distiller for failed test/build logs to save context tokens.
3. `build_compact_code_map`: Iterative PageRank + dirty/1-hop boost budgeted map (`CODE_MAP_COMPACT.md`, ~3K tokens).
4. `run_local_blind_review`: Zero-disconnect local read-only diff/hygiene/security/contract reviewer (`BLIND_REVIEW.md` + optional `REVIEW_FEEDBACK.json`).
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import time

from .git_ops import (
    is_ignored_ephemeral_path,
    list_tracked_files_z,
    parse_porcelain_z,
    safe_ctl_write_bytes,
    sh_git,
)
from .platform_compat import hidden_subprocess_kwargs


def detect_project_recipes(repo_root: pathlib.Path) -> dict:
    """
    Safely inspect project manifest files (strictly read-only, zero code execution)
    and suggest `verify_cmd` and `quick_verify_cmd` presets.
    """
    root = repo_root.resolve()
    if not root.is_dir():
        return {
            "stack": "unknown",
            "verify_cmd": "none",
            "quick_verify_cmd": "none",
            "confidence": "low",
            "reason": "directory does not exist",
        }

    # 1. Python
    pyproject = root / "pyproject.toml"
    pytest_ini = root / "pytest.ini"
    setup_cfg = root / "setup.cfg"
    tests_dir = root / "tests"
    has_py_files = any(p.suffix == ".py" for p in root.iterdir() if p.is_file()) or (tests_dir.is_dir())
    if pyproject.is_file() or pytest_ini.is_file() or setup_cfg.is_file() or has_py_files:
        py_text = ""
        for cfg in (pyproject, pytest_ini, setup_cfg):
            if cfg.is_file():
                try:
                    py_text += "\n" + cfg.read_text(encoding="utf-8", errors="ignore")[:16384]
                except OSError:
                    pass
        uses_pytest = (
            pytest_ini.is_file()
            or "pytest" in py_text.lower()
            or (root / "conftest.py").is_file()
            or (tests_dir.is_dir() and (tests_dir / "conftest.py").is_file())
        )
        has_unittest = tests_dir.is_dir() and any(
            p.name.startswith("test_") and p.suffix == ".py" for p in tests_dir.iterdir() if p.is_file()
        )
        if uses_pytest:
            return {
                "stack": "python-pytest",
                "verify_cmd": "pytest -q",
                "quick_verify_cmd": "pytest -q -x",
                "confidence": "high",
                "reason": "detected pytest configuration",
            }
        if has_unittest:
            return {
                "stack": "python-unittest",
                "verify_cmd": "python3 -m unittest discover -s tests -q",
                "quick_verify_cmd": "python3 -m compileall -q .",
                "confidence": "high",
                "reason": "detected tests/test_*.py unittest suite",
            }
        if has_py_files:
            return {
                "stack": "python",
                "verify_cmd": "python3 -m compileall -q .",
                "quick_verify_cmd": "python3 -m compileall -q .",
                "confidence": "medium",
                "reason": "detected Python source files without explicit test runner",
            }

    # 2. Node / TypeScript
    pkg_json = root / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8", errors="ignore")[:65536])
        except Exception:
            pkg = {}
        scripts = pkg.get("scripts") if isinstance(pkg, dict) and isinstance(pkg.get("scripts"), dict) else {}
        test_script = str(scripts.get("test") or "").strip()
        has_real_test = bool(test_script) and "no test specified" not in test_script.lower()
        pm = "pnpm" if (root / "pnpm-lock.yaml").is_file() else ("yarn" if (root / "yarn.lock").is_file() else "npm")
        has_ts = (root / "tsconfig.json").is_file()
        quick = "npx tsc --noEmit" if has_ts else ("npm run lint" if "lint" in scripts else "none")
        if has_real_test:
            return {
                "stack": "typescript-node" if has_ts else "node",
                "verify_cmd": f"{pm} test",
                "quick_verify_cmd": quick,
                "confidence": "high",
                "reason": f"detected package.json scripts.test (`{test_script[:60]}`)",
            }
        if has_ts:
            return {
                "stack": "typescript",
                "verify_cmd": "npx tsc --noEmit",
                "quick_verify_cmd": "npx tsc --noEmit",
                "confidence": "medium",
                "reason": "detected tsconfig.json without package.json test script",
            }

    # 3. Go
    if (root / "go.mod").is_file():
        return {
            "stack": "go",
            "verify_cmd": "go test ./...",
            "quick_verify_cmd": "go vet ./...",
            "confidence": "high",
            "reason": "detected go.mod",
        }

    # 4. Rust
    if (root / "Cargo.toml").is_file():
        return {
            "stack": "rust",
            "verify_cmd": "cargo test",
            "quick_verify_cmd": "cargo check",
            "confidence": "high",
            "reason": "detected Cargo.toml",
        }

    return {
        "stack": "unknown",
        "verify_cmd": "none",
        "quick_verify_cmd": "none",
        "confidence": "low",
        "reason": "no recognized test manifest found",
    }


_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_PY_TB_FILE_RE = re.compile(r'^\s*File "([^"]+)", line (\d+)(?:, in (\S+))?')
_PY_EXC_RE = re.compile(
    r"^\s*((?:[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning))|AssertionError|FAILED|ERROR)\b(.*)$"
)
_PYTEST_FAIL_RE = re.compile(r"^(FAILED|ERROR)\s+([^\s]+)(.*)$")
_UNITTEST_HDR_RE = re.compile(r"^(FAIL|ERROR):\s+(.+)$")
_GENERIC_LOC_ERR_RE = re.compile(
    r"^([A-Za-z0-9_./\\-]+\.(?:py|ts|tsx|js|jsx|go|rs|swift|c|cpp|h|java))[:(](\d+)(?:[:,](\d+))?\)?:\s*(.+)$"
)


def dehydrate_error_output(raw_output: str, max_items: int = 12, max_chars: int = 2400) -> str:
    """
    Distill noisy test/compiler logs into concise `file:line -> error` bullets
    so LLM context isn't flooded with raw stack frames.
    """
    if not raw_output or not raw_output.strip():
        return ""
    clean = _ANSI_RE.sub("", raw_output)
    lines = clean.splitlines()
    findings: list[str] = []
    seen: set[str] = set()

    def _add(item: str) -> None:
        norm = item.strip()
        if norm and norm not in seen and len(findings) < max_items:
            seen.add(norm)
            findings.append(norm[:240])

    last_file_loc = ""
    for i, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line:
            continue
        m_pt = _PYTEST_FAIL_RE.match(line)
        if m_pt:
            _add(f"[{m_pt.group(1)}] {m_pt.group(2)}{m_pt.group(3)}")
            continue
        m_ut = _UNITTEST_HDR_RE.match(line)
        if m_ut:
            _add(f"[{m_ut.group(1)}] {m_ut.group(2)}")
            continue
        m_tb = _PY_TB_FILE_RE.match(raw_line)
        if m_tb:
            fpath, lno, fn = m_tb.group(1), m_tb.group(2), m_tb.group(3) or ""
            # Prefer repo-relative short path
            short_p = "/".join(pathlib.PurePosixPath(fpath.replace("\\", "/")).parts[-3:])
            last_file_loc = f"{short_p}:{lno}" + (f" ({fn})" if fn else "")
            continue
        m_exc = _PY_EXC_RE.match(line)
        if m_exc and not line.startswith(("FAILED ", "ERROR:")):
            prefix = f"{last_file_loc} -> " if last_file_loc else ""
            _add(f"{prefix}{line}")
            last_file_loc = ""
            continue
        m_loc = _GENERIC_LOC_ERR_RE.match(line)
        if m_loc:
            msg = m_loc.group(4).strip()
            if any(kw in msg.lower() for kw in ("error", "fail", "undefined", "cannot", "invalid", "expected", "syntax", "type")):
                _add(f"{m_loc.group(1)}:{m_loc.group(2)} -> {msg}")
                continue
        if re.match(r"^(?:\d+\s+failed|FAILED\s*\(|Ran\s+\d+\s+tests|FAIL\s+\S+)", line):
            _add(line)

    if not findings:
        tail = [ln.strip() for ln in lines if ln.strip()][-6:]
        for t in tail:
            _add(t)

    if not findings:
        return ""
    body = "### Error Summary (Dehydrated)\n" + "\n".join(f"- `{f}`" for f in findings)
    return body[:max_chars]


def build_compact_code_map(
    graph: dict[str, dict],
    dirty_files: list[str] | None = None,
    *,
    budget_chars: int = 12000,
    tree_hash: str = "",
) -> str:
    """
    Build a PageRank + dirty/1-hop-boosted compact repository map (`CODE_MAP_COMPACT.md`)
    bounded strictly to `budget_chars` (~3K tokens) so large repos never blow context.
    """
    nodes = sorted(graph.keys())
    n = len(nodes)
    if n == 0:
        return "# COMPACT REPO MAP (`CODE_MAP_COMPACT.md`)\n- Empty code graph.\n"

    dirty_set = {f.replace("\\", "/") for f in (dirty_files or []) if f}
    one_hop: set[str] = set()
    for df in dirty_set:
        info = graph.get(df)
        if info:
            one_hop.update(info.get("imports") or [])
            one_hop.update(info.get("imported_by") or [])

    # Iterative PageRank over import graph (edges: importer -> imported, plus reverse weight for entrypoints)
    damping = 0.85
    ranks: dict[str, float] = {k: 1.0 / n for k in nodes}
    out_edges: dict[str, list[str]] = {}
    in_edges: dict[str, list[str]] = {k: [] for k in nodes}
    for k in nodes:
        imps = [x for x in (graph[k].get("imports") or []) if x in graph and x != k]
        out_edges[k] = imps
        for tgt in imps:
            in_edges[tgt].append(k)

    for _ in range(15):
        next_r: dict[str, float] = {}
        dangling_sum = sum(ranks[k] for k in nodes if not out_edges[k])
        base = (1.0 - damping) / n + damping * dangling_sum / n
        for k in nodes:
            acc = base
            for src in in_edges[k]:
                deg = len(out_edges[src])
                if deg > 0:
                    acc += damping * (ranks[src] / deg)
            next_r[k] = acc
        ranks = next_r

    scored: list[tuple[float, str]] = []
    for k in nodes:
        info = graph[k]
        sym_bonus = min(len(info.get("symbols") or []), 20) * 0.002
        score = ranks[k] + sym_bonus
        if k in dirty_set:
            score = score * 4.0 + 0.50
        elif k in one_hop:
            score = score * 2.0 + 0.15
        scored.append((score, k))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))

    header_lines = [
        "# COMPACT REPO MAP (`CODE_MAP_COMPACT.md`, PageRank + Dirty Boost)",
        f"- Total Indexed Files: `{n}` | Active Dirty Files: `{len(dirty_set)}` | Budget: `{budget_chars}` chars (~{budget_chars // 4} tokens)"
        + (f" | TreeHash: `{tree_hash}`" if tree_hash else ""),
        "- Use `search_code` for exact FTS5/trigram queries or read `CODE_GRAPH.md` for the full unfiltered dump.\n",
    ]
    out_lines = list(header_lines)
    used_chars = sum(len(x) + 1 for x in out_lines)
    included = 0

    for score, rel in scored:
        info = graph[rel]
        tags: list[str] = []
        if rel in dirty_set:
            tags.append("DIRTY")
        elif rel in one_hop:
            tags.append("1-HOP")
        in_cnt = len(info.get("imported_by") or [])
        out_cnt = len(info.get("imports") or [])
        tag_s = (" [" + ",".join(tags) + "]") if tags else ""
        syms = info.get("symbols") or []
        max_syms = 12 if (rel in dirty_set or rel in one_hop) else 6
        sym_str = " | ".join(f"`{s}`" for s in syms[:max_syms])
        if len(syms) > max_syms:
            sym_str += f" (+{len(syms) - max_syms} more)"

        block_lines = [
            f"## `{rel}`{tag_s} ({info.get('lines', 0)}L | in:{in_cnt} out:{out_cnt} | rank:{score:.3f})"
        ]
        if sym_str:
            block_lines.append(f"- Symbols: {sym_str}")
        if rel in dirty_set and info.get("imported_by"):
            block_lines.append("- ImpactedBy: " + ", ".join(f"`{u}`" for u in info["imported_by"][:8]))
        block_lines.append("")

        block_len = sum(len(x) + 1 for x in block_lines)
        if used_chars + block_len > budget_chars and included >= 3:
            break
        out_lines.extend(block_lines)
        used_chars += block_len
        included += 1

    if included < n:
        out_lines.append(f"_Showing top {included}/{n} ranked files within token budget._\n")
    return "\n".join(out_lines)


_SECRET_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}\b")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----")),
]


def _parse_added_diff_lines(diff_text: str) -> list[tuple[str, int, str]]:
    """Parse unified git diff (`-U0`) into `(rel_path, new_line_no, added_line_text)`."""
    results: list[tuple[str, int, str]] = []
    cur_file = ""
    cur_line = 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ b/"):
            cur_file = raw[6:].strip()
            continue
        if raw.startswith("@@ "):
            m = re.search(r"\+(\d+)", raw)
            if m:
                cur_line = int(m.group(1))
            continue
        if raw.startswith("+") and not raw.startswith("+++"):
            if cur_file:
                results.append((cur_file, cur_line, raw[1:]))
            cur_line += 1
        elif not raw.startswith("-"):
            cur_line += 1
    return results


def run_local_blind_review(
    worktree: pathlib.Path,
    ctl_dir: pathlib.Path,
    state_dir: pathlib.Path,
    base_commit: str,
    tree_hash: str,
    graph: dict[str, dict],
    *,
    approved_files: list[str] | None = None,
    write_feedback: bool = False,
    reviewer_cli: str = "deterministic",
) -> dict:
    """
    Zero-disconnect local read-only blind review (runs strictly in host backend without cloud `invoke_subagent`).
    Performs deterministic security/hygiene/scope-drift/test-coverage checks on changed lines,
    optionally queries a local read-only CLI (`codex` / `claude`) when explicitly requested,
    writes `ctl/BLIND_REVIEW.md`, and optionally publishes findings to `ctl/REVIEW_FEEDBACK.json`.
    """
    wt = worktree.resolve()
    findings: list[dict] = []

    tracked = list_tracked_files_z(wt)
    dirty_files = sorted(
        set(
            rel.rstrip("/")
            for xy, rel, _ in parse_porcelain_z(wt, untracked_all=True)
            if rel and rel.rstrip("/") and (xy != "??" or not is_ignored_ephemeral_path(rel.rstrip("/"), tracked))
        )
    )

    # Collect diff against base_commit (or HEAD) + untracked files
    diff_args = ["diff", "--unified=0", base_commit] if base_commit else ["diff", "--unified=0", "HEAD"]
    rc_d, diff_text = sh_git(diff_args, cwd=wt)
    added_lines = _parse_added_diff_lines(diff_text if rc_d == 0 else "")

    # Also include untracked source files in line scan
    for rel in dirty_files:
        if rel not in tracked:
            fp = wt / rel
            if fp.is_file() and not fp.is_symlink() and fp.stat().st_size < 512 * 1024:
                try:
                    for idx, ln in enumerate(fp.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                        added_lines.append((rel, idx, ln))
                except OSError:
                    pass

    # 1. Diff line-level checks
    seen_issue: set[tuple[str, int, str]] = set()

    def _add_finding(severity: str, fpath: str, line_no: int, rule: str, body: str) -> None:
        key = (fpath, line_no, rule)
        if key in seen_issue or len(findings) >= 40:
            return
        seen_issue.add(key)
        findings.append(
            {
                "severity": severity,
                "file": fpath,
                "line": max(1, int(line_no)),
                "rule": rule,
                "body": body,
            }
        )

    for rel, lno, text in added_lines:
        is_test = ("test" in rel.lower()) or rel.startswith("tests/")
        if re.match(r"^(<{7}|={7}|>{7})\s*", text):
            _add_finding("must_fix", rel, lno, "merge_conflict_marker", "Unresolved Git merge conflict marker detected.")
        for s_name, s_pat in _SECRET_PATTERNS:
            if s_pat.search(text) and not is_test:
                _add_finding("must_fix", rel, lno, f"hardcoded_{s_name}", f"Possible hardcoded secret ({s_name}) in diff; move to Local Secret Vault.")
        if rel.endswith(".py") and not is_test:
            if re.search(r"\b(?:eval|exec)\s*\(", text) and "sandbox-exec" not in text:
                _add_finding("should_fix", rel, lno, "dynamic_exec", "Dynamic `eval`/`exec` added; verify strict trust boundary.")
            if re.search(r"subprocess\.\w+\(.*shell\s*=\s*True", text):
                _add_finding("must_fix", rel, lno, "shell_true", "`subprocess(..., shell=True)` added; prefer argv list (`shell=False`).")
            if re.match(r"^\s*except\s*:\s*(?:#.*)?$", text):
                _add_finding("should_fix", rel, lno, "bare_except", "Bare `except:` catches SystemExit/KeyboardInterrupt; catch `Exception` or specific types.")
            if re.search(r"\b(?:pdb\.set_trace|breakpoint)\s*\(", text):
                _add_finding("must_fix", rel, lno, "debug_breakpoint", "Leftover Python debugger breakpoint detected.")
        if rel.endswith((".js", ".ts", ".tsx", ".jsx")) and not is_test:
            if re.search(r"\bdebugger\s*;?", text):
                _add_finding("must_fix", rel, lno, "js_debugger", "Leftover JS `debugger` statement detected.")

    # 2. Scope drift against approved Grill-Me contract files
    if approved_files:
        import fnmatch

        out_of_scope: list[str] = []
        for rel in dirty_files:
            matched = any(
                rel == pat or rel.startswith(pat.rstrip("/") + "/") or fnmatch.fnmatch(rel, pat)
                for pat in approved_files
                if pat
            )
            if not matched:
                out_of_scope.append(rel)
        for oos in out_of_scope[:10]:
            _add_finding(
                "should_fix",
                oos,
                1,
                "scope_drift",
                f"File `{oos}` was modified outside approved contract scope `{approved_files[:6]}`.",
            )

    # 3. Missing test coverage warning when production code changed without any test change
    changed_files_all = sorted({r for r, _, _ in added_lines} | set(dirty_files))
    prod_changed = [
        f for f in changed_files_all
        if pathlib.PurePosixPath(f).suffix.lower() in {".py", ".ts", ".tsx", ".js", ".go", ".rs", ".swift"}
        and "test" not in f.lower()
    ]
    test_changed = [f for f in changed_files_all if "test" in f.lower()]
    if prod_changed and not test_changed:
        _add_finding(
            "nit",
            prod_changed[0],
            1,
            "no_test_changes",
            f"{len(prod_changed)} source file(s) changed without corresponding test updates; verify coverage.",
        )

    # 4. Optional local read-only CLI reviewer (explicitly opt-in, never touches files)
    cli_notes = ""
    cli_mode = (reviewer_cli or "deterministic").strip().lower()
    if cli_mode in {"codex", "claude"}:
        cli_bin = shutil.which(cli_mode)
        if cli_bin:
            prompt_text = (
                "You are an independent read-only code reviewer. Review ONLY this unified diff for bugs, "
                "regressions, edge cases, and security issues. Output concise bullet points (`file:line - issue`).\n\n"
                + (diff_text[:12000] if diff_text else "(empty diff)")
            )
            cmd = (
                [cli_bin, "exec", "--sandbox", "read-only", prompt_text]
                if cli_mode == "codex"
                else [cli_bin, "-p", prompt_text]
            )
            try:
                p = subprocess.run(
                    cmd,
                    cwd=str(wt),
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    capture_output=True,
                    timeout=60,
                    **hidden_subprocess_kwargs(),
                )
                if p.returncode == 0 and p.stdout.strip():
                    cli_notes = p.stdout.strip()[:4000]
            except Exception as exc:
                cli_notes = f"(local CLI reviewer `{cli_mode}` skipped: {exc})"
        else:
            cli_notes = f"(local CLI `{cli_mode}` not installed on PATH; deterministic audit completed)"

    must_fix_cnt = sum(1 for f in findings if f["severity"] == "must_fix")
    should_fix_cnt = sum(1 for f in findings if f["severity"] == "should_fix")
    verdict = "CHANGES_REQUESTED" if must_fix_cnt > 0 else ("PASS_WITH_WARNINGS" if should_fix_cnt > 0 else "PASS")

    md_lines = [
        f"# INDEPENDENT LOCAL BLIND REVIEW (`BLIND_REVIEW.md`)",
        f"- Updated: `{time.strftime('%Y-%m-%d %H:%M:%S')}` | Mode: `{cli_mode}` | Verdict: **`{verdict}`**",
        f"- TreeHash: `{tree_hash}` | Changed Files: `{len(changed_files_all)}` | Findings: `must_fix={must_fix_cnt}`, `should_fix={should_fix_cnt}`, `total={len(findings)}`\n",
    ]
    if not findings:
        md_lines.append("No blocking hygiene, security, merge-marker, or scope-drift issues detected in the diff.\n")
    else:
        md_lines.append("## Findings")
        for f in findings:
            md_lines.append(f"- `[{f['severity'].upper()}]` `{f['file']}:{f['line']}` (`{f['rule']}`): {f['body']}")
        md_lines.append("")
    if cli_notes:
        md_lines.append(f"## Local CLI Second-Opinion (`{cli_mode}`)\n```\n{cli_notes}\n```\n")

    report_path = ctl_dir / "BLIND_REVIEW.md"
    safe_ctl_write_bytes(ctl_dir, report_path, "\n".join(md_lines).encode("utf-8"), mode=0o644)

    feedback_written = False
    if write_feedback and must_fix_cnt > 0:
        import hashlib
        from .git_ops import FastTreeHasher
        from .review_board import MAX_FEEDBACK_BYTES, _bounded_review_read, _current_review_lines, save_review_feedback

        rc_hc, head_commit = sh_git(["rev-parse", "--verify", "HEAD"], cwd=wt)
        if rc_hc == 0 and head_commit:
            raw_fb = _bounded_review_read(ctl_dir, "REVIEW_FEEDBACK.json", MAX_FEEDBACK_BYTES, missing_ok=True)
            fb_rev = hashlib.sha256(raw_fb if raw_fb is not None else b"").hexdigest()
            existing_comments: list[dict] = []
            if raw_fb:
                try:
                    prev_obj = json.loads(raw_fb.decode("utf-8-sig"))
                    if isinstance(prev_obj, dict) and isinstance(prev_obj.get("comments"), list):
                        existing_comments = list(prev_obj["comments"])
                except Exception:
                    existing_comments = []
            seen_ids = {str(c.get("id", "")) for c in existing_comments if isinstance(c, dict)}
            cand_findings = [f for f in findings if f["severity"] in {"must_fix", "should_fix"}]
            locations = _current_review_lines(wt, base_commit, {f["file"] for f in cand_findings})
            new_comments: list[dict] = []
            for idx, f in enumerate(cand_findings):
                valid_new = sorted(ln for side, ln in locations.get(f["file"], set()) if side == "NEW")
                if not valid_new:
                    continue
                target_ln = int(f["line"]) if int(f["line"]) in valid_new else valid_new[0]
                cid = f"br_{idx + 1}_{re.sub(r'[^A-Za-z0-9_-]+', '_', f['rule'])[:32]}"
                if cid in seen_ids:
                    continue
                seen_ids.add(cid)
                new_comments.append(
                    {
                        "id": cid,
                        "file": f["file"],
                        "line": target_ln,
                        "side": "NEW",
                        "severity": "must_fix" if f["severity"] == "must_fix" else "nit",
                        "status": "open",
                        "body": f"[blind_review:{f['rule']}] {f['body']}",
                    }
                )
            if new_comments:
                rc_fb, _ = save_review_feedback(
                    wt,
                    ctl_dir,
                    base_commit,
                    {
                        "tree_hash": FastTreeHasher().compute(wt),
                        "head_commit": head_commit,
                        "feedback_revision": fb_rev,
                        "decision": "changes_requested",
                        "comments": existing_comments + new_comments,
                    },
                )
                feedback_written = (rc_fb == 0)

    return {
        "ok": must_fix_cnt == 0,
        "verdict": verdict,
        "must_fix": must_fix_cnt,
        "should_fix": should_fix_cnt,
        "findings": findings,
        "report_path": str(report_path),
        "feedback_written": feedback_written,
        "cli_notes": cli_notes,
        "markdown": "\n".join(md_lines),
    }
