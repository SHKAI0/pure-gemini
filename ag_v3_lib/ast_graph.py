"""AST Symbol & Bidirectional Dependency Graph Analyzer for Pure-Gemini V3."""
from __future__ import annotations

import ast
import hashlib
import pathlib
import re

CODE_MAP_EXTS = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte",
    ".go", ".rs", ".java", ".kt", ".swift", ".c", ".cpp", ".h", ".cs", ".rb",
}
JS_IMPORT_RE = re.compile(
    r"""(?:import|export)\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)"""
)
GENERIC_SYM_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?(?:async\s+)?(?:function|class|interface|type|const|enum)\s+\w+"
    r"|function\s+\w+|async\s+function\s+\w+|func\s+(?:\([^)]+\)\s*)?\w+"
    r"|pub\s+(?:async\s+)?(?:fn|struct|enum|trait)\s+\w+|class\s+\w+)"
)


def short_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


def build_bidirectional_graph(repo_root: pathlib.Path, rel_files: list[str]) -> tuple[dict[str, dict], list[str]]:
    files = [
        rel for rel in rel_files
        if pathlib.PurePosixPath(rel).suffix.lower() in CODE_MAP_EXTS
        and (repo_root / rel).is_file()
        and not (repo_root / rel).is_symlink()
    ]
    py_module_index: dict[str, str] = {}
    all_set = set(files)
    for rel in files:
        p = pathlib.PurePosixPath(rel)
        if p.suffix == ".py":
            no_ext = str(p.with_suffix("")).replace("/", ".")
            py_module_index[no_ext] = rel
            if p.name == "__init__.py" and str(p.parent) != ".":
                py_module_index[str(p.parent).replace("/", ".")] = rel

    graph: dict[str, dict] = {}
    syntax_errors: list[str] = []

    for rel in files:
        fpath = repo_root / rel
        try:
            raw = fpath.read_bytes()
            text = raw.decode("utf-8", errors="replace")
        except OSError:
            continue
        lines = text.splitlines()
        ext = fpath.suffix.lower()
        symbols: list[str] = []
        imports: set[str] = set()

        if ext == ".py":
            try:
                tree = ast.parse(text, filename=rel)
                rel_pkg_parts = list(pathlib.PurePosixPath(rel).parent.parts)
                if rel_pkg_parts == ["."]:
                    rel_pkg_parts = []
                for node in tree.body:
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
                        args_s = ", ".join(a.arg for a in node.args.args[:6])
                        if len(node.args.args) > 6:
                            args_s += ", ..."
                        end_ln = getattr(node, "end_lineno", node.lineno)
                        symbols.append(f"L{node.lineno}-L{end_ln}: {prefix}{node.name}({args_s})")
                    elif isinstance(node, ast.ClassDef):
                        bases = [
                            ast.unparse(b) if hasattr(ast, "unparse") else getattr(b, "id", "")
                            for b in node.bases[:3]
                        ]
                        base_s = f"({', '.join(x for x in bases if x)})" if bases else ""
                        end_ln = getattr(node, "end_lineno", node.lineno)
                        methods = [
                            n.name for n in node.body
                            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("__")
                        ][:6]
                        m_s = f" [{', '.join(methods)}]" if methods else ""
                        symbols.append(f"L{node.lineno}-L{end_ln}: class {node.name}{base_s}{m_s}")
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            cand = alias.name
                            while cand:
                                if cand in py_module_index and py_module_index[cand] != rel:
                                    imports.add(py_module_index[cand])
                                    break
                                cand = cand.rsplit(".", 1)[0] if "." in cand else ""
                    elif isinstance(node, ast.ImportFrom):
                        base_parts = list(rel_pkg_parts)
                        if node.level > 0:
                            up = max(0, len(base_parts) - (node.level - 1))
                            base_parts = base_parts[:up]
                        mod_parts = node.module.split(".") if node.module else []
                        full_mod = ".".join(base_parts + mod_parts) if (base_parts or mod_parts) else ""
                        if full_mod in py_module_index and py_module_index[full_mod] != rel:
                            imports.add(py_module_index[full_mod])
                        for alias in node.names:
                            sub_mod = f"{full_mod}.{alias.name}" if full_mod else alias.name
                            if sub_mod in py_module_index and py_module_index[sub_mod] != rel:
                                imports.add(py_module_index[sub_mod])
            except SyntaxError as exc:
                err_msg = f"{rel}:{exc.lineno or 1}:{exc.offset or 1}: SyntaxError: {exc.msg}"
                syntax_errors.append(err_msg)
                symbols.append(f"SYNTAX_ERROR L{exc.lineno or 1}: {exc.msg}")
        else:
            for idx, ln in enumerate(lines, 1):
                if GENERIC_SYM_RE.match(ln):
                    symbols.append(f"L{idx}: {ln.strip().rstrip('{:')[:76]}")
                    if len(symbols) >= 60:
                        break
            cur_dir = pathlib.PurePosixPath(rel).parent
            for m in JS_IMPORT_RE.finditer(text):
                spec = m.group(1) or m.group(2) or ""
                if spec.startswith("."):
                    norm_parts: list[str] = []
                    for pt in (cur_dir / spec).parts:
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
                        f"{base_rel}.ts", f"{base_rel}.tsx", f"{base_rel}.js", f"{base_rel}.jsx",
                        f"{base_rel}/index.ts", f"{base_rel}/index.tsx", f"{base_rel}/index.js",
                    ):
                        if cand in all_set and cand != rel:
                            imports.add(cand)
                            break

        graph[rel] = {
            "lines": len(lines),
            "hash": short_sha256(raw),
            "symbols": symbols[:80],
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
