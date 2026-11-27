"""SQLite WAL 3-in-1 Engine: Incremental AST Cache, FTS5 (BM25 + Trigram) Code Search, & Persistent Repo Memory + .agents/rules."""
from __future__ import annotations

import ast
import fnmatch
import hashlib
import importlib.util
import json
import pathlib
import re
import sqlite3
import time

from .git_ops import stream_file_hash

CODE_MAP_EXTS = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte",
    ".go", ".rs", ".java", ".kt", ".swift", ".c", ".cpp", ".h", ".cs", ".rb",
}
JS_EXTS = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte"}
JS_FROM_IMPORT_RE = re.compile(
    r"""\b(import|export)\s+(?:type\s+)?([\s\S]*?)\s+from\s*['"]([^'"]+)['"]""",
)
JS_BARE_IMPORT_RE = re.compile(
    r"""\bimport\s*['"]([^'"]+)['"]|(?:\brequire|\bimport)\s*\(\s*['"]([^'"]+)['"]\s*\)""",
)
GO_BLOCK_IMPORT_RE = re.compile(r"\bimport\s*\(([\s\S]*?)\)")
GO_SINGLE_IMPORT_RE = re.compile(r'^\s*import\s+(?:[A-Za-z0-9_.]+\s+)?"([^"]+)"', re.M)
GO_SPEC_STR_RE = re.compile(r'"([^"]+)"')
RUST_MOD_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;", re.M)
RUST_USE_RE = re.compile(r"\buse\s+((?:crate|super|self)(?:::[A-Za-z0-9_{}*,\s]+)+)\s*;")
GENERIC_SYM_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?(?:async\s+)?(?:function|class|interface|type|const|let|enum)\s+(\w+)"
    r"|(?:const|let)\s+(\w+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_]\w*)\s*=>"
    r"|(?:async\s+)?function\s+(\w+)"
    r"|func\s+(?:\([^)]+\)\s*)?(\w+)"
    r"|type\s+(\w+)\s+(?:struct|interface)\b"
    r"|(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait)\s+(\w+)"
    r"|impl(?:<[^>]*>)?\s+(?:[A-Za-z0-9_:<>]+\s+for\s+)?([A-Za-z_]\w*)"
    r"|class\s+(\w+))"
)

_C_COMMENT_OR_STR_RE = re.compile(
    r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|//[^\r\n]*|/\*[\s\S]*?\*/"""
)
_HAS_TREESITTER_LANGS = importlib.util.find_spec("tree_sitter_languages") is not None
_TS_EXT_LANG_MAP = {
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".go": "go",
    ".rs": "rust",
}


def _strip_c_comments_keep_lines(text: str) -> str:
    """Strip `//` and `/* ... */` comments while preserving string literals and exact newline counts."""
    def _repl(m: re.Match[str]) -> str:
        if m.group(1) is not None:
            return m.group(1)
        matched = m.group(0)
        nl_count = matched.count("\n")
        return ("\n" * nl_count) if nl_count else " "

    return _C_COMMENT_OR_STR_RE.sub(_repl, text)


def _expand_rust_use(path: str) -> list[str]:
    """Expand grouped use paths before module resolution (including nested groups)."""
    path = re.sub(r"\s+as\s+\w+", "", path.strip())
    path = re.sub(r"\s+", "", path)
    if "{" not in path:
        return [path]
    prefix, body = path.split("{", 1)
    body = body.rsplit("}", 1)[0]
    depth, start = 0, 0
    parts: list[str] = []
    for i, char in enumerate(body + ","):
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        elif char == "," and depth == 0:
            part = body[start:i]
            if part:
                parts.extend(_expand_rust_use(prefix + part))
            start = i + 1
    return parts


def _try_treesitter_symbols(ext: str, text: str, lines: list[str]) -> list[dict] | None:
    """Optional zero-mandatory-dependency `tree_sitter_languages` symbol extractor when installed on host."""
    if not _HAS_TREESITTER_LANGS or ext not in _TS_EXT_LANG_MAP:
        return None
    try:
        import tree_sitter_languages  # type: ignore[import-not-found]

        parser = tree_sitter_languages.get_parser(_TS_EXT_LANG_MAP[ext])
        tree = parser.parse(text.encode("utf-8"))
    except Exception:
        return None

    target_types = {
        "function_declaration", "method_definition", "class_declaration",
        "interface_declaration", "type_alias_declaration", "enum_declaration",
        "method_declaration", "type_declaration", "function_item",
        "struct_item", "enum_item", "trait_item", "impl_item",
    }
    out: list[dict] = []
    stack = [tree.root_node]
    while stack and len(out) < 100:
        node = stack.pop()
        if node.type in target_types:
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                sym_name = name_node.text.decode("utf-8", errors="replace").strip()
                s_ln = node.start_point[0] + 1
                e_ln = max(s_ln, node.end_point[0] + 1)
                sig = lines[s_ln - 1].strip().rstrip("{:")[:80] if s_ln <= len(lines) else sym_name
                snippet = "\n".join(lines[s_ln - 1:min(e_ln, s_ln + 15)])
                out.append({"name": sym_name, "span": f"L{s_ln}-L{e_ln}", "sig": sig, "body": snippet})
        for ch in reversed(node.children):
            stack.append(ch)
    return out or None


def _load_go_module_prefix(repo_root: pathlib.Path) -> str:
    go_mod = repo_root / "go.mod"
    if go_mod.is_file():
        try:
            for ln in go_mod.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = ln.strip()
                if s.startswith("module "):
                    return s.split()[1].strip().strip('"')
        except Exception:
            pass
    return ""


def _parse_js_clause_names(clause: str) -> list[str]:
    names: list[str] = []
    if "*" in clause and "{" not in clause:
        return ["*"]
    m_brace = re.search(r"\{([\s\S]*?)\}", clause)
    if m_brace:
        for part in m_brace.group(1).split(","):
            tok = re.sub(r"^\s*type\s+", "", part.strip())
            if not tok:
                continue
            exported = tok.split(" as ")[-1].strip()
            if re.match(r"^[A-Za-z_$][A-Za-z0-9_$]*$", exported):
                names.append(exported)
    return names


_JSONC_TOKEN_RE = re.compile(r'("(?:\\.|[^"\\])*")|//[^\r\n]*|/\*.*?\*/', re.S)
_JSONC_TRAILING_COMMA_RE = re.compile(r'("(?:\\.|[^"\\])*")|,(\s*[}\]])', re.S)


def _strip_jsonc(text: str) -> str:
    """Lexical string-preserving JSONC comment & trailing-comma stripper (preserves `//` inside URLs and `/*` globs)."""
    no_comments = _JSONC_TOKEN_RE.sub(lambda m: m.group(1) if m.group(1) is not None else "", text)
    return _JSONC_TRAILING_COMMA_RE.sub(
        lambda m: m.group(1) if m.group(1) is not None else m.group(2),
        no_comments,
    )


def _load_tsconfig_aliases(repo_root: pathlib.Path) -> tuple[str, dict[str, list[str]]]:
    for fname in ("tsconfig.json", "jsconfig.json"):
        cfg_p = repo_root / fname
        if cfg_p.is_file():
            try:
                raw = _strip_jsonc(cfg_p.read_text(encoding="utf-8", errors="ignore"))
                data = json.loads(raw)
                co = data.get("compilerOptions") or {}
                base_url = str(co.get("baseUrl") or ".").strip()
                paths = co.get("paths") or {}
                clean_paths = {str(k): [str(v) for v in vals] for k, vals in paths.items() if isinstance(vals, list)}
                return base_url, clean_paths
            except Exception:
                pass
    return ".", {}


def _resolve_js_spec(
    spec: str,
    cur_dir: pathlib.PurePosixPath,
    all_set: set[str],
    base_url: str,
    ts_paths: dict[str, list[str]],
) -> str | None:
    candidates_raw: list[pathlib.PurePosixPath] = []
    if spec.startswith("."):
        candidates_raw.append(cur_dir / spec)
    else:
        for pat, targets in ts_paths.items():
            if pat.endswith("/*") and spec.startswith(pat[:-1]):
                tail = spec[len(pat) - 1:]
                for tgt in targets:
                    mapped = tgt[:-1] + tail if tgt.endswith("/*") else tgt
                    candidates_raw.append(pathlib.PurePosixPath(base_url) / mapped)
            elif pat == spec:
                for tgt in targets:
                    candidates_raw.append(pathlib.PurePosixPath(base_url) / tgt)

    for raw_c in candidates_raw:
        norm_parts: list[str] = []
        for pt in raw_c.parts:
            if pt in {"", "."}:
                continue
            if pt == "..":
                if norm_parts:
                    norm_parts.pop()
            else:
                norm_parts.append(pt)
        base_rel = "/".join(norm_parts)
        for cand in (
            base_rel,
            f"{base_rel}.ts", f"{base_rel}.tsx", f"{base_rel}.js", f"{base_rel}.jsx", f"{base_rel}.mjs",
            f"{base_rel}/index.ts", f"{base_rel}/index.tsx", f"{base_rel}/index.js",
        ):
            if cand in all_set:
                return cand
    return None


class IncrementalCodeIndex:
    """
    Per-slot SQLite WAL code intelligence database (`state_dir/code_index.db`):
    1) `(mtime_ns, size_bytes)` incremental AST & method/barrel-reexport cache
    2) Dual FTS5 (`unicode61` BM25 + `trigram` exact substring) sub-millisecond code search
    """
    def __init__(self, db_path: pathlib.Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path), timeout=5.0)
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA synchronous = NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        cur_ver_row = self.conn.execute("PRAGMA user_version").fetchone()
        cur_ver = int(cur_ver_row[0]) if cur_ver_row else 0
        with self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS file_ast_cache (
                    rel_path     TEXT PRIMARY KEY,
                    mtime_ns     INTEGER NOT NULL,
                    size_bytes   INTEGER NOT NULL,
                    sha256       TEXT NOT NULL,
                    line_count   INTEGER NOT NULL,
                    syntax_err   TEXT NOT NULL,
                    symbols_json TEXT NOT NULL,
                    raw_imp_json TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS code_fts_sym USING fts5(
                    rel_path, symbol_name, signature, body_excerpt,
                    tokenize = "unicode61 tokenchars '_'"
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS code_fts_tri USING fts5(
                    rel_path, symbol_name, body_excerpt,
                    tokenize = 'trigram'
                );
                """
            )
            if cur_ver < 2:
                self.conn.execute("DELETE FROM file_ast_cache")
                self.conn.execute("DELETE FROM code_fts_sym")
                self.conn.execute("DELETE FROM code_fts_tri")
                self.conn.execute("PRAGMA user_version = 2")

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def sync_worktree(self, repo_root: pathlib.Path, rel_files: list[str]) -> tuple[dict[str, dict], list[str], dict[str, int]]:
        t0 = time.perf_counter()
        code_files = [
            rel for rel in rel_files
            if pathlib.PurePosixPath(rel).suffix.lower() in CODE_MAP_EXTS
            and (repo_root / rel).is_file()
            and not (repo_root / rel).is_symlink()
        ]
        code_set = set(code_files)
        cached_rows = {
            r[0]: (r[1], r[2], r[3], r[4], r[5], r[6], r[7])
            for r in self.conn.execute(
                "SELECT rel_path, mtime_ns, size_bytes, sha256, line_count, syntax_err, symbols_json, raw_imp_json FROM file_ast_cache"
            ).fetchall()
        }

        removed = set(cached_rows.keys()) - code_set
        reparsed = 0
        cache_hits = 0

        with self.conn:
            for rem in removed:
                self.conn.execute("DELETE FROM file_ast_cache WHERE rel_path = ?", (rem,))
                self.conn.execute("DELETE FROM code_fts_sym WHERE rel_path = ?", (rem,))
                self.conn.execute("DELETE FROM code_fts_tri WHERE rel_path = ?", (rem,))
                cached_rows.pop(rem, None)

            for rel in code_files:
                fp = repo_root / rel
                try:
                    st = fp.stat()
                except OSError:
                    continue
                prev = cached_rows.get(rel)
                if prev and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
                    cache_hits += 1
                    continue

                reparsed += 1
                f_hash = stream_file_hash(fp)
                text = fp.read_text(encoding="utf-8", errors="replace")
                lines = text.splitlines()
                ext = fp.suffix.lower()
                symbols_meta: list[dict] = []
                raw_imps: list[dict] = []
                syn_err = ""

                if ext == ".py":
                    try:
                        tree = ast.parse(text, filename=rel)
                        for node in tree.body:
                            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                pfx = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
                                args_s = ", ".join(a.arg for a in node.args.args[:6])
                                end_l = getattr(node, "end_lineno", node.lineno)
                                sig = f"{pfx}{node.name}({args_s})"
                                snippet = "\n".join(lines[node.lineno - 1:min(end_l, node.lineno + 18)])
                                symbols_meta.append({"name": node.name, "span": f"L{node.lineno}-L{end_l}", "sig": sig, "body": snippet})
                            elif isinstance(node, ast.ClassDef):
                                bases = [ast.unparse(b) if hasattr(ast, "unparse") else getattr(b, "id", "") for b in node.bases[:3]]
                                base_s = f"({', '.join(x for x in bases if x)})" if bases else ""
                                end_l = getattr(node, "end_lineno", node.lineno)
                                methods: list[str] = []
                                for sub_n in node.body:
                                    if isinstance(sub_n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                        methods.append(sub_n.name)
                                        m_end = getattr(sub_n, "end_lineno", sub_n.lineno)
                                        m_args = ", ".join(a.arg for a in sub_n.args.args[:5])
                                        m_sig = f"class {node.name}.{sub_n.name}({m_args})"
                                        m_snip = "\n".join(lines[sub_n.lineno - 1:min(m_end, sub_n.lineno + 14)])
                                        symbols_meta.append({"name": f"{node.name}.{sub_n.name}", "span": f"L{sub_n.lineno}-L{m_end}", "sig": m_sig, "body": m_snip})
                                m_s = f" [{', '.join(methods[:8])}]" if methods else ""
                                c_sig = f"class {node.name}{base_s}{m_s}"
                                c_snip = "\n".join(lines[node.lineno - 1:min(end_l, node.lineno + 16)])
                                symbols_meta.append({"name": node.name, "span": f"L{node.lineno}-L{end_l}", "sig": c_sig, "body": c_snip, "top": True})
                        for node in ast.walk(tree):
                            if isinstance(node, ast.Import):
                                for alias in node.names:
                                    raw_imps.append({"kind": "py_imp", "mod": alias.name, "names": []})
                            elif isinstance(node, ast.ImportFrom):
                                raw_imps.append({
                                    "kind": "py_from",
                                    "level": node.level,
                                    "mod": node.module or "",
                                    "names": [a.name for a in node.names],
                                })
                    except SyntaxError as exc:
                        syn_err = f"{rel}:{exc.lineno or 1}:{exc.offset or 1}: SyntaxError: {exc.msg}"
                else:
                    clean_text = _strip_c_comments_keep_lines(text)
                    clean_lines = clean_text.splitlines()
                    ts_syms = _try_treesitter_symbols(ext, text, lines)
                    if ts_syms is not None:
                        symbols_meta.extend(ts_syms)
                    else:
                        for idx, cln in enumerate(clean_lines, 1):
                            m = GENERIC_SYM_RE.match(cln)
                            if m:
                                sym_name = next((g for g in m.groups() if g), "symbol")
                                orig_ln = lines[idx - 1] if idx <= len(lines) else cln
                                sig = orig_ln.strip().rstrip("{:")[:80]
                                snippet = "\n".join(lines[idx - 1:min(len(lines), idx + 15)])
                                symbols_meta.append({"name": sym_name, "span": f"L{idx}", "sig": sig, "body": snippet})

                    if ext in JS_EXTS:
                        seen_js: set[tuple[str, str, tuple[str, ...]]] = set()
                        for m in JS_FROM_IMPORT_RE.finditer(clean_text):
                            kw = m.group(1)
                            clause = m.group(2) or ""
                            spec = (m.group(3) or "").strip()
                            if not spec:
                                continue
                            names_t = tuple(_parse_js_clause_names(clause))
                            kind = "js_reexport" if kw == "export" else "js"
                            key_js = (kind, spec, names_t)
                            if key_js not in seen_js:
                                seen_js.add(key_js)
                                raw_imps.append({"kind": kind, "spec": spec, "names": list(names_t)})
                        for m in JS_BARE_IMPORT_RE.finditer(clean_text):
                            spec = (m.group(1) or m.group(2) or "").strip()
                            key_js = ("js", spec, ())
                            if spec and key_js not in seen_js:
                                seen_js.add(key_js)
                                raw_imps.append({"kind": "js", "spec": spec, "names": []})
                    elif ext == ".go":
                        go_specs: set[str] = set()
                        for m_blk in GO_BLOCK_IMPORT_RE.finditer(clean_text):
                            for m_sp in GO_SPEC_STR_RE.finditer(m_blk.group(1)):
                                go_specs.add(m_sp.group(1).strip())
                        for m_sg in GO_SINGLE_IMPORT_RE.finditer(clean_text):
                            go_specs.add(m_sg.group(1).strip())
                        for gs in sorted(go_specs):
                            if gs:
                                raw_imps.append({"kind": "go", "spec": gs})
                    elif ext == ".rs":
                        for m_mod in RUST_MOD_RE.finditer(clean_text):
                            raw_imps.append({"kind": "rs_mod", "mod": m_mod.group(1)})
                        for m_use in RUST_USE_RE.finditer(clean_text):
                            raw_imps.append({"kind": "rs_use", "path": re.sub(r"\s+", "", m_use.group(1))})

                if not symbols_meta and lines:
                    symbols_meta.append({"name": pathlib.PurePosixPath(rel).stem, "span": f"L1-L{min(20, len(lines))}", "sig": f"module {rel}", "body": "\n".join(lines[:20])})

                sym_json = json.dumps(symbols_meta[:100], ensure_ascii=False)
                imp_json = json.dumps(raw_imps[:120], ensure_ascii=False)

                self.conn.execute(
                    "INSERT OR REPLACE INTO file_ast_cache VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (rel, st.st_mtime_ns, st.st_size, f_hash, len(lines), syn_err, sym_json, imp_json),
                )
                self.conn.execute("DELETE FROM code_fts_sym WHERE rel_path = ?", (rel,))
                self.conn.execute("DELETE FROM code_fts_tri WHERE rel_path = ?", (rel,))
                top_syms = symbols_meta[:80]
                if top_syms:
                    self.conn.executemany(
                        "INSERT INTO code_fts_sym VALUES (?, ?, ?, ?)",
                        [(rel, sm["name"], sm["sig"], sm["body"]) for sm in top_syms],
                    )
                    self.conn.executemany(
                        "INSERT INTO code_fts_tri VALUES (?, ?, ?)",
                        [(rel, sm["name"], sm["body"]) for sm in top_syms],
                    )
                cached_rows[rel] = (st.st_mtime_ns, st.st_size, f_hash, len(lines), syn_err, sym_json, imp_json)

        graph, syn_errors = self._assemble_graph(repo_root, code_set, cached_rows)
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        stats = {"total_files": len(code_files), "cache_hits": cache_hits, "reparsed": reparsed, "elapsed_ms": elapsed_ms}
        return graph, syn_errors, stats

    def _assemble_graph(self, repo_root: pathlib.Path, code_set: set[str], cached_rows: dict) -> tuple[dict[str, dict], list[str]]:
        py_mod_index: dict[str, str] = {}
        barrel_reexports: dict[tuple[str, str], str] = {}
        for rel in code_set:
            p = pathlib.PurePosixPath(rel)
            if p.suffix == ".py":
                parts = list(p.with_suffix("").parts)
                if parts and parts[0] == "src":
                    py_mod_index[".".join(parts[1:])] = rel
                py_mod_index[".".join(parts)] = rel
                if p.name == "__init__.py" and len(parts) > 1:
                    pkg_key = ".".join(parts[:-1])
                    py_mod_index[pkg_key] = rel
                    if parts[0] == "src" and len(parts) > 2:
                        py_mod_index[".".join(parts[1:-1])] = rel

        # First pass: resolve barrel __init__.py re-exports
        for rel, row in cached_rows.items():
            if not rel.endswith("__init__.py"):
                continue
            pkg_parts = list(pathlib.PurePosixPath(rel).parent.parts)
            if pkg_parts == ["."]:
                pkg_parts = []
            for imp in json.loads(row[6]):
                if imp.get("kind") == "py_from":
                    lvl = int(imp.get("level") or 0)
                    base_p = pkg_parts[:max(0, len(pkg_parts) - (lvl - 1))] if lvl > 0 else []
                    mod_p = imp["mod"].split(".") if imp["mod"] else []
                    full_m = ".".join(base_p + mod_p)
                    target_rel = py_mod_index.get(full_m)
                    if not target_rel and lvl == 0 and pkg_parts:
                        target_rel = py_mod_index.get(".".join(pkg_parts + mod_p))
                    if target_rel and target_rel != rel:
                        for nm in imp.get("names", []):
                            barrel_reexports[(rel, nm)] = target_rel

        base_url, ts_paths = _load_tsconfig_aliases(repo_root)
        go_mod_prefix = _load_go_module_prefix(repo_root)
        go_dir_files: dict[str, list[str]] = {}
        for rel in code_set:
            if rel.endswith(".go") and not rel.endswith("_test.go"):
                d_key = pathlib.PurePosixPath(rel).parent.as_posix()
                go_dir_files.setdefault(d_key, []).append(rel)

        js_barrel_named: dict[tuple[str, str], str] = {}
        js_barrel_star: dict[str, set[str]] = {}
        for rel, row in cached_rows.items():
            if pathlib.PurePosixPath(rel).suffix.lower() not in JS_EXTS:
                continue
            cur_dir = pathlib.PurePosixPath(rel).parent
            for imp in json.loads(row[6]):
                if imp.get("kind") == "js_reexport":
                    tgt_js = _resolve_js_spec(str(imp.get("spec") or ""), cur_dir, code_set, base_url, ts_paths)
                    if tgt_js and tgt_js != rel:
                        names_js = imp.get("names") or []
                        if "*" in names_js:
                            js_barrel_star.setdefault(rel, set()).add(tgt_js)
                        for nm in names_js:
                            if nm != "*":
                                js_barrel_named[(rel, nm)] = tgt_js

        graph: dict[str, dict] = {}
        syntax_errors: list[str] = []

        for rel in sorted(code_set):
            row = cached_rows.get(rel)
            if not row:
                continue
            _, _, f_hash, line_cnt, syn_err, sym_json, imp_json = row
            if syn_err:
                syntax_errors.append(syn_err)
            syms_raw = json.loads(sym_json)
            disp_syms = [
                f"{s['span']}: {s['sig']}"
                for s in syms_raw
                if "." not in s["name"] or s.get("top")
            ][:60]
            if syn_err:
                disp_syms.insert(0, f"SYNTAX_ERROR: {syn_err}")

            imports: set[str] = set()
            p_posix = pathlib.PurePosixPath(rel)
            if rel.endswith(".go"):
                # A package is the Go compilation unit; references within it need no import.
                imports.update(gf for gf in go_dir_files.get(p_posix.parent.as_posix(), []) if gf != rel)
            rel_pkg = list(p_posix.parent.parts)
            if rel_pkg == ["."]:
                rel_pkg = []

            resolved_imps: list[dict] = []
            for imp in json.loads(imp_json):
                if imp.get("kind") == "rs_use":
                    resolved_imps.extend(dict(imp, path=path) for path in _expand_rust_use(str(imp.get("path") or "")))
                else:
                    resolved_imps.append(imp)
            for imp in resolved_imps:
                kind = imp.get("kind")
                if kind == "py_imp":
                    cand = str(imp.get("mod") or "")
                    while cand:
                        if cand in py_mod_index and py_mod_index[cand] != rel:
                            imports.add(py_mod_index[cand])
                            break
                        cand = cand.rsplit(".", 1)[0] if "." in cand else ""
                elif kind == "py_from":
                    lvl = int(imp.get("level") or 0)
                    base_p = rel_pkg[:max(0, len(rel_pkg) - (lvl - 1))] if lvl > 0 else []
                    mod_p = imp["mod"].split(".") if imp["mod"] else []
                    full_m = ".".join(base_p + mod_p) if (base_p or mod_p) else ""
                    if full_m not in py_mod_index and lvl == 0 and rel_pkg and mod_p:
                        alt_m = ".".join(rel_pkg + mod_p)
                        if alt_m in py_mod_index:
                            full_m = alt_m
                    if full_m in py_mod_index and py_mod_index[full_m] != rel:
                        tgt = py_mod_index[full_m]
                        imports.add(tgt)
                        for nm in imp.get("names", []):
                            if (tgt, nm) in barrel_reexports:
                                imports.add(barrel_reexports[(tgt, nm)])
                    for nm in imp.get("names", []):
                        sub_m = f"{full_m}.{nm}" if full_m else nm
                        if sub_m in py_mod_index and py_mod_index[sub_m] != rel:
                            imports.add(py_mod_index[sub_m])
                elif kind in {"js", "js_reexport"}:
                    resolved = _resolve_js_spec(
                        str(imp.get("spec") or ""),
                        p_posix.parent,
                        code_set,
                        base_url,
                        ts_paths,
                    )
                    if resolved and resolved != rel:
                        imports.add(resolved)
                        if kind == "js":
                            for nm in imp.get("names") or []:
                                b_tgt = js_barrel_named.get((resolved, nm))
                                if b_tgt and b_tgt != rel:
                                    imports.add(b_tgt)
                            for s_tgt in js_barrel_star.get(resolved, ()):
                                if s_tgt != rel:
                                    imports.add(s_tgt)
                elif kind == "go":
                    spec_go = str(imp.get("spec") or "")
                    sub_dir = ""
                    if go_mod_prefix and (spec_go == go_mod_prefix or spec_go.startswith(go_mod_prefix + "/")):
                        sub_dir = spec_go[len(go_mod_prefix):].lstrip("/") or "."
                    elif not go_mod_prefix and spec_go in go_dir_files:
                        sub_dir = spec_go
                    if sub_dir and sub_dir in go_dir_files:
                        for gf in go_dir_files[sub_dir]:
                            if gf != rel:
                                imports.add(gf)
                elif kind == "rs_mod":
                    mname = str(imp.get("mod") or "")
                    if mname:
                        sub_base = p_posix.parent if p_posix.name in {"lib.rs", "main.rs", "mod.rs"} else (p_posix.parent / p_posix.stem)
                        for rcand in (sub_base / f"{mname}.rs", sub_base / mname / "mod.rs"):
                            rc_s = rcand.as_posix().lstrip("./")
                            if rc_s in code_set and rc_s != rel:
                                imports.add(rc_s)
                                break
                elif kind == "rs_use":
                    upath = str(imp.get("path") or "")
                    uparts = [pt for pt in upath.split("::") if pt and pt != "*"]
                    if len(uparts) >= 2:
                        if uparts[0] == "crate":
                            rs_roots = [pathlib.PurePosixPath("src"), pathlib.PurePosixPath(".")]
                            tail_pts = uparts[1:]
                        elif uparts[0] == "super":
                            mod_dir = p_posix.parent.parent if p_posix.name == "mod.rs" else p_posix.parent
                            rs_roots = [mod_dir]
                            tail_pts = uparts[1:]
                        else:
                            rs_roots = [p_posix.parent]
                            tail_pts = uparts[1:]
                        matched_rs = False
                        for r_root in rs_roots:
                            for end_i in range(len(tail_pts), 0, -1):
                                seg = r_root.joinpath(*tail_pts[:end_i])
                                for rcand in (pathlib.PurePosixPath(f"{seg.as_posix()}.rs"), seg / "mod.rs"):
                                    rc_s = rcand.as_posix().lstrip("./")
                                    if rc_s in code_set and rc_s != rel:
                                        imports.add(rc_s)
                                        matched_rs = True
                                        break
                                if matched_rs:
                                    break
                            if matched_rs:
                                break

            graph[rel] = {
                "lines": line_cnt,
                "hash": f_hash,
                "symbols": disp_syms,
                "imports": sorted(imports),
                "imported_by": [],
            }

        for rel, info in graph.items():
            for dep in info["imports"]:
                if dep in graph:
                    graph[dep]["imported_by"].append(rel)
        for info in graph.values():
            info["imported_by"].sort()

        return graph, syntax_errors

    def search_code(self, query: str, limit: int = 12) -> list[dict]:
        q = query.strip()
        if not q:
            return []
        rrf_scores: dict[tuple[str, str, str], float] = {}
        meta_map: dict[tuple[str, str, str], dict] = {}
        body_to_key: dict[tuple[str, str, str], tuple[str, str, str]] = {}

        # 1. Tokenized BM25 query on code_fts_sym (keyed by `(rel_path, symbol_name, signature)` so same-name methods never collide)
        safe_tokens = [t for t in re.findall(r"[A-Za-z0-9_]+", q) if t]
        if safe_tokens:
            fts_q = " OR ".join(f'"{t}"' for t in safe_tokens[:8])
            try:
                rows = self.conn.execute(
                    """
                    SELECT rel_path, symbol_name, signature, body_excerpt, bm25(code_fts_sym, 2.0, 6.0, 4.0, 1.0) AS score
                    FROM code_fts_sym WHERE code_fts_sym MATCH ? ORDER BY score LIMIT ?
                    """,
                    (fts_q, limit * 2),
                ).fetchall()
                for rank, (rp, sn, sig, body, _) in enumerate(rows, 1):
                    key = (rp, sn, sig)
                    rrf_scores[key] = rrf_scores.get(key, 0.0) + 1.0 / (20 + rank)
                    meta_map[key] = {"file": rp, "symbol": sn, "signature": sig, "excerpt": body[:450]}
                    body_to_key[(rp, sn, body[:160])] = key
            except sqlite3.OperationalError:
                pass

        # 2. Exact >=3-char substring query via trigram FTS5
        if len(q) >= 3:
            tri_q = '"' + q.replace('"', '""') + '"'
            ast_sym_cache: dict[str, list[dict]] = {}
            try:
                rows_t = self.conn.execute(
                    "SELECT rel_path, symbol_name, body_excerpt FROM code_fts_tri WHERE code_fts_tri MATCH ? LIMIT ?",
                    (tri_q, limit * 2),
                ).fetchall()
                for rank, (rp, sn, body) in enumerate(rows_t, 1):
                    matched_key = body_to_key.get((rp, sn, body[:160]))
                    if matched_key is None:
                        if rp not in ast_sym_cache:
                            row_ast = self.conn.execute(
                                "SELECT symbols_json FROM file_ast_cache WHERE rel_path = ?",
                                (rp,),
                            ).fetchone()
                            try:
                                ast_sym_cache[rp] = json.loads(row_ast[0]) if (row_ast and row_ast[0]) else []
                            except Exception:
                                ast_sym_cache[rp] = []
                        sig_fallback = ""
                        for sm in ast_sym_cache[rp]:
                            if sm.get("name") == sn and sm.get("body") == body and sm.get("sig"):
                                sig_fallback = str(sm["sig"])
                                break
                        if not sig_fallback:
                            for sm in ast_sym_cache[rp]:
                                if sm.get("name") == sn and sm.get("sig"):
                                    sig_fallback = str(sm["sig"])
                                    break
                        if not sig_fallback:
                            sig_fallback = f"{sn}#{hashlib.sha256(body[:160].encode('utf-8', 'ignore')).hexdigest()[:6]}"
                        matched_key = (rp, sn, sig_fallback)
                    rrf_scores[matched_key] = rrf_scores.get(matched_key, 0.0) + 1.2 / (15 + rank)
                    if matched_key not in meta_map:
                        meta_map[matched_key] = {
                            "file": rp,
                            "symbol": sn,
                            "signature": matched_key[2].split("#", 1)[0],
                            "excerpt": body[:450],
                        }
            except sqlite3.OperationalError:
                pass

        ranked = sorted(rrf_scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]
        results = []
        for key, sc in ranked:
            item = dict(meta_map[key])
            item["rrf_score"] = round(sc, 4)
            results.append(item)
        return results


class PersistentRepoMemory:
    """
    Cross-slot persistent engineering knowledge base (`state_root/repo_memory/<repo_uid>/knowledge.db`)
    PLUS Antigravity-compatible `.agents/rules/*.md` (`always_on` & `glob`) loader!
    """
    def __init__(self, state_root: pathlib.Path, repo_identity: str) -> None:
        uid = hashlib.sha256(repo_identity.encode("utf-8")).hexdigest()[:16]
        mem_dir = state_root / "repo_memory" / uid
        mem_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = mem_dir / "knowledge.db"
        self.conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.execute("PRAGMA journal_mode = WAL")
        with self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS learnings (
                    key_id     TEXT PRIMARY KEY,
                    title      TEXT NOT NULL,
                    rule_text  TEXT NOT NULL,
                    file_globs TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS learnings_fts USING fts5(
                    key_id UNINDEXED, title, rule_text, file_globs,
                    tokenize = "unicode61 tokenchars '_.-/'"
                );
                """
            )

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def remember(self, key_id: str, title: str, rule_text: str, file_globs: str = "*") -> dict:
        kid = re.sub(r"[^A-Za-z0-9_.-]", "_", key_id.strip())[:64] or f"k_{int(time.time())}"
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO learnings VALUES (?, ?, ?, ?, ?)",
                (kid, title.strip(), rule_text.strip(), file_globs.strip() or "*", now),
            )
            self.conn.execute("DELETE FROM learnings_fts WHERE key_id = ?", (kid,))
            self.conn.execute(
                "INSERT INTO learnings_fts VALUES (?, ?, ?, ?)",
                (kid, title.strip(), rule_text.strip(), file_globs.strip() or "*"),
            )
        return {"key_id": kid, "title": title.strip(), "file_globs": file_globs.strip() or "*", "updated_at": now}

    def recall(self, query: str = "", active_files: list[str] | None = None, limit: int = 6) -> list[dict]:
        out: list[dict] = []
        seen: set[str] = set()
        if query.strip():
            toks = [t for t in re.findall(r"[A-Za-z0-9_.-]+", query) if t]
            if toks:
                fq = " OR ".join(f'"{t}"' for t in toks[:8])
                try:
                    for kid, title, rtxt, globs in self.conn.execute(
                        "SELECT key_id, title, rule_text, file_globs FROM learnings_fts WHERE learnings_fts MATCH ? LIMIT ?",
                        (fq, limit),
                    ).fetchall():
                        seen.add(kid)
                        out.append({"key_id": kid, "title": title, "rule": rtxt, "globs": globs})
                except sqlite3.OperationalError:
                    pass

        all_rows = self.conn.execute(
            "SELECT key_id, title, rule_text, file_globs FROM learnings ORDER BY updated_at DESC LIMIT 30"
        ).fetchall()
        for kid, title, rtxt, globs in all_rows:
            if kid in seen:
                continue
            if globs == "*" or not active_files:
                out.append({"key_id": kid, "title": title, "rule": rtxt, "globs": globs})
            else:
                pats = [p.strip() for p in globs.split(",") if p.strip()]
                if any(fnmatch.fnmatch(af, pat) or fnmatch.fnmatch(pathlib.PurePosixPath(af).name, pat) for af in active_files for pat in pats):
                    out.append({"key_id": kid, "title": title, "rule": rtxt, "globs": globs})
            if len(out) >= limit:
                break
        return out[:limit]


def load_active_repo_rules(worktree: pathlib.Path, active_files: list[str]) -> list[str]:
    """Load `AGENTS.md` and `.agents/rules/*.md` (`always_on` or matching `glob` frontmatter)."""
    snippets: list[str] = []
    agents_md = worktree / "AGENTS.md"
    if agents_md.is_file():
        snippets.append(f"[AGENTS.md] {agents_md.read_text(encoding='utf-8', errors='ignore').strip()[:4000]}")

    for rdir in (worktree / ".agents" / "rules", worktree / ".agent" / "rules"):
        if not rdir.is_dir():
            continue
        for md_f in sorted(rdir.glob("*.md"))[:15]:
            raw = md_f.read_text(encoding="utf-8", errors="ignore").strip()
            trigger = "always_on"
            globs_s = "*"
            body = raw
            if raw.startswith("---"):
                parts = raw.split("---", 2)
                if len(parts) == 3:
                    fm, body = parts[1], parts[2].strip()
                    for ln in fm.splitlines():
                        if ln.strip().startswith("trigger:"):
                            trigger = ln.split(":", 1)[1].strip().strip("'\"")
                        elif ln.strip().startswith("globs:"):
                            globs_s = ln.split(":", 1)[1].strip().strip("'\"")
            if trigger == "always_on":
                snippets.append(f"[Rule:{md_f.name} (always_on)] {body[:1500]}")
            elif trigger == "glob" and active_files:
                pats = [p.strip() for p in globs_s.split(",") if p.strip()]
                if any(fnmatch.fnmatch(af, pat) or fnmatch.fnmatch(pathlib.PurePosixPath(af).name, pat) for af in active_files for pat in pats):
                    snippets.append(f"[Rule:{md_f.name} (glob:{globs_s})] {body[:1500]}")
    return snippets[:10]
