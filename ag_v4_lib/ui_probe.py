"""Headless Chromium Frontend Probe + Static HTML/Node JS Syntax & Asset Verifier."""
from __future__ import annotations

import html.parser
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse

from .git_ops import (
    ensure_safe_ctl_path,
    host_breakout_env,
    real_user_home,
    resolve_safe_repo_path,
    safe_ctl_write_bytes,
)
from .platform_compat import (
    IS_WINDOWS,
    file_uri_to_path,
    hidden_subprocess_kwargs,
    is_symlink_or_junction,
    rmtree_robust,
    windows_chromium_candidates,
)

CONSOLE_ERR_RE = re.compile(
    r"\[[^\]]*CONSOLE\(([0-9]+)\)\]\s*\"(.*?)\",\s*source:\s*(.*?)\s*\(([0-9]+)\)"
)
UNCAUGHT_RE = re.compile(r"(Uncaught\s+[A-Za-z0-9_]*Error:.*|SyntaxError:.*|ReferenceError:.*|TypeError:.*)")
META_REFRESH_URL_RE = re.compile(r"(?i)\burl\s*=\s*(?:'([^']+)'|\"([^\"]+)\"|([^\s;]+))")
LOADABLE_LINK_RELS = {
    "stylesheet", "icon", "shortcut", "apple-touch-icon",
    "preload", "modulepreload", "prefetch", "manifest",
}
HOST_RESOLVER_ISOLATION_FLAG = (
    "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE localhost , EXCLUDE 127.0.0.1 , EXCLUDE ::1"
)
FILE_HOST_RESOLVER_ISOLATION_FLAG = "--host-resolver-rules=MAP * ~NOTFOUND"


def _parse_srcset_urls(raw_srcset: str) -> list[str]:
    urls: list[str] = []
    if not raw_srcset or not raw_srcset.strip():
        return urls
    for chunk in raw_srcset.split(","):
        s = chunk.strip()
        if not s or s.lower().startswith("data:"):
            continue
        tok = s.split()[0].strip()
        if tok and not tok.lower().startswith("data:"):
            urls.append(tok)
    return urls


def _parse_meta_refresh_url(content_val: str) -> str:
    m = META_REFRESH_URL_RE.search(content_val or "")
    if not m:
        return ""
    return (m.group(1) or m.group(2) or m.group(3) or "").strip()


class _StaticHTMLInspector(html.parser.HTMLParser):
    def __init__(self, depth: int = 0) -> None:
        super().__init__()
        self._depth = depth
        self.title: str = ""
        self._in_title = False
        self._in_script = False
        self._script_start_line = 1
        self._script_buf: list[str] = []
        self.inline_scripts: list[tuple[int, str]] = []
        self.external_scripts: list[tuple[int, str]] = []
        # `(tag_kind, line_no, raw_ref, check_missing_file)`
        self.asset_refs: list[tuple[str, int, str, bool]] = []
        self.base_href: tuple[int, str] | None = None
        self.landmarks: list[str] = []
        self.controls: list[str] = []
        self.text_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_d = {k.lower(): (v or "") for k, v in attrs}
        ln, _ = self.getpos()
        t = tag.lower()
        if t == "title":
            self._in_title = True
        elif t in {"header", "nav", "main", "section", "footer", "form", "dialog"}:
            ident = attr_d.get("id") or attr_d.get("aria-label") or attr_d.get("class", "").split(" ")[0]
            self.landmarks.append(f"<{t}{('#' + ident) if ident else ''}>")
        elif t in {"button", "input", "select", "textarea", "a"}:
            lbl = attr_d.get("id") or attr_d.get("name") or attr_d.get("aria-label") or attr_d.get("type") or t
            self.controls.append(f"<{t}:{lbl[:32]}>")

        if t == "script":
            src = attr_d.get("src", "").strip()
            stype = attr_d.get("type", "").strip().lower()
            if src:
                self.external_scripts.append((ln, src))
                self.asset_refs.append(("script", ln, src, True))
            elif stype in {"", "text/javascript", "application/javascript", "module"}:
                self._in_script = True
                self._script_start_line = ln
                self._script_buf = []
        elif t == "link":
            href = attr_d.get("href", "").strip()
            rel_tokens = set(attr_d.get("rel", "").lower().split())
            if href:
                must_exist = (not rel_tokens) or bool(rel_tokens & LOADABLE_LINK_RELS)
                self.asset_refs.append(("link", ln, href, must_exist))
        elif t == "img":
            src = attr_d.get("src", "").strip()
            if src:
                self.asset_refs.append(("img", ln, src, True))
            for u in _parse_srcset_urls(attr_d.get("srcset", "")):
                self.asset_refs.append(("img[srcset]", ln, u, True))
        elif t == "iframe":
            src = attr_d.get("src", "").strip()
            if src:
                self.asset_refs.append(("iframe", ln, src, True))
            srcdoc = attr_d.get("srcdoc", "")
            if srcdoc.strip() and self._depth < 3:
                sub = _StaticHTMLInspector(depth=self._depth + 1)
                try:
                    sub.feed(srcdoc)
                    self.asset_refs.extend(sub.asset_refs)
                    self.inline_scripts.extend(sub.inline_scripts)
                    self.external_scripts.extend(sub.external_scripts)
                except Exception:
                    pass
        elif t == "embed":
            src = attr_d.get("src", "").strip()
            if src:
                self.asset_refs.append(("embed", ln, src, True))
        elif t == "object":
            data_u = attr_d.get("data", "").strip()
            if data_u:
                self.asset_refs.append(("object", ln, data_u, True))
        elif t == "video":
            for attr_name in ("src", "poster"):
                u = attr_d.get(attr_name, "").strip()
                if u:
                    self.asset_refs.append((f"video[{attr_name}]", ln, u, True))
        elif t == "audio":
            src = attr_d.get("src", "").strip()
            if src:
                self.asset_refs.append(("audio", ln, src, True))
        elif t == "source":
            src = attr_d.get("src", "").strip()
            if src:
                self.asset_refs.append(("source", ln, src, True))
            for u in _parse_srcset_urls(attr_d.get("srcset", "")):
                self.asset_refs.append(("source[srcset]", ln, u, True))
        elif t == "track":
            src = attr_d.get("src", "").strip()
            if src:
                self.asset_refs.append(("track", ln, src, True))
        elif t in {"image", "feimage", "use"}:
            href = (attr_d.get("href") or attr_d.get("xlink:href") or "").strip()
            if href:
                self.asset_refs.append((t, ln, href, True))
        elif t == "input":
            if attr_d.get("type", "").strip().lower() == "image":
                src = attr_d.get("src", "").strip()
                if src:
                    self.asset_refs.append(("input[image]", ln, src, True))
        elif t == "base":
            href = attr_d.get("href", "").strip()
            if href:
                if self.base_href is None:
                    self.base_href = (ln, href)
                self.asset_refs.append(("base", ln, href, False))
        elif t == "meta":
            if attr_d.get("http-equiv", "").strip().lower() == "refresh":
                ref_u = _parse_meta_refresh_url(attr_d.get("content", ""))
                if ref_u:
                    self.asset_refs.append(("meta[refresh]", ln, ref_u, True))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t == "script" and self._in_script:
            self._in_script = False
            code = "".join(self._script_buf)
            if code.strip():
                self.inline_scripts.append((self._script_start_line, code))
            self._script_buf = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data.strip()
        elif self._in_script:
            self._script_buf.append(data)
        else:
            s = data.strip()
            if s:
                self.text_chunks.append(s)


def discover_chromium_binary(explicit_bin: str = "") -> str | None:
    if explicit_bin.strip():
        p = pathlib.Path(explicit_bin.strip()).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    env_bin = os.environ.get("AG_CHROME_BIN", "").strip()
    if env_bin:
        p = pathlib.Path(env_bin).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)

    home = real_user_home()
    if IS_WINDOWS:
        bundle_cands = windows_chromium_candidates()
    else:
        bundle_cands = [
            pathlib.Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            pathlib.Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
            pathlib.Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
            pathlib.Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            home / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            home / "Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    for cand in bundle_cands:
        try:
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        except OSError:
            continue

    env_path = host_breakout_env().get("PATH")
    bin_names = ("chrome", "msedge", "chromium", "brave") if IS_WINDOWS else ("google-chrome", "chromium", "chromium-browser", "brave-browser")
    for name in bin_names:
        found = shutil.which(name, path=env_path)
        if found:
            return found
    return None


def _check_js_syntax_with_node(node_bin: str, js_code: str, label: str, env: dict[str, str]) -> list[str]:
    issues: list[str] = []
    with tempfile.NamedTemporaryFile(prefix="agv4_js_", suffix=".mjs", mode="w", encoding="utf-8", delete=False) as tf:
        tf.write(js_code)
        tmp_js = pathlib.Path(tf.name)
    try:
        p = subprocess.run(
            [node_bin, "--check", str(tmp_js)],
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=15,
            **hidden_subprocess_kwargs(),
        )
        if p.returncode != 0:
            err_txt = (p.stderr or p.stdout).strip().replace(str(tmp_js), label)
            issues.append(f"[JS_SYNTAX_ERROR] {label}:\n{err_txt[:800]}")
    except Exception as exc:
        issues.append(f"[JS_CHECK_ERROR] {label}: {exc}")
    finally:
        tmp_js.unlink(missing_ok=True)
    return issues


def _is_remote_or_data_ref(ref: str) -> bool:
    low = ref.lower()
    return low.startswith(("http://", "https://", "data:", "blob:", "mailto:", "javascript:", "#"))


def _is_win_drive_or_unc_ref(ref: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:", ref)) or ref.startswith(("//", "\\\\", "\\"))


def _check_relative_asset_no_symlink(base_dir: pathlib.Path, clean_ref: str) -> tuple[bool, pathlib.Path, str]:
    """Walks relative path segments from `base_dir` to catch intermediate or leaf symlinks/junctions."""
    curr = base_dir
    for part in pathlib.PurePosixPath(clean_ref.replace("\\", "/")).parts:
        if part in {"", "."}:
            continue
        curr = curr / part
        if is_symlink_or_junction(curr):
            return False, curr, f"symlink component `{curr.name}`"
    return True, curr, ""


def probe_frontend_target(
    worktree: pathlib.Path,
    ctl_dir: pathlib.Path,
    req_id: str,
    target: str,
    width: int = 1280,
    height: int = 800,
    wait_ms: int = 1800,
    chrome_bin_override: str = "",
) -> tuple[int, str]:
    """
    Two-stage Frontend UI & JS Diagnostics Probe:
    Stage 1: Deterministic HTML structure + Node `--check` inline/external JS syntax + relative asset containment.
    Stage 2: Headless Chromium (`--headless=new`) loopback-isolated viewport PNG screenshot (`ctl/artifacts/ui_probe_<req_id>.png`),
             rendered post-JS DOM dump, and stderr `CONSOLE` / uncaught runtime error capture.
    """
    raw_t = target.strip()
    if not raw_t:
        return 1, "REJECTED: `target` is required (e.g. `web/index.html`, `file:///...`, or `http://localhost:3000`)."

    try:
        diag_md_path = ensure_safe_ctl_path(ctl_dir, ctl_dir / "UI_DIAGNOSTICS.md")
    except ValueError as exc:
        return 1, f"SECURITY_REJECTED: {exc}"

    env = host_breakout_env()
    local_html: pathlib.Path | None = None
    target_url: str

    wt_res = worktree.resolve()
    if raw_t.startswith(("http://", "https://")):
        parsed_http = urllib.parse.urlparse(raw_t)
        host_low = (parsed_http.hostname or "").strip().lower()
        if host_low not in {"localhost", "127.0.0.1", "::1"}:
            return (
                1,
                f"SECURITY_REJECTED: `probe_ui` HTTP target `{raw_t}` must target localhost/loopback (`127.0.0.1`, `localhost`, `::1`).",
            )
        target_url = raw_t
    elif raw_t.startswith("file://"):
        parsed_u = urllib.parse.urlparse(raw_t)
        if parsed_u.netloc and parsed_u.netloc.lower() not in {"", "localhost"}:
            return 1, f"SECURITY_REJECTED: Remote/UNC `file://` host `{parsed_u.netloc}` is forbidden."
        cand_raw = file_uri_to_path(raw_t)
        if is_symlink_or_junction(cand_raw):
            return 1, f"SECURITY_REJECTED: Symlink `file://` target `{cand_raw}` is forbidden."
        cand_p = cand_raw.resolve()
        if cand_p == wt_res or wt_res not in cand_p.parents:
            return 1, f"SECURITY_REJECTED: `file://` path `{cand_p}` is outside worktree `{wt_res}`."
        try:
            cand_p = resolve_safe_repo_path(wt_res, cand_p.relative_to(wt_res).as_posix(), must_exist=True)
        except ValueError as exc:
            return 1, f"SECURITY_REJECTED: {exc}"
        if not cand_p.is_file():
            return 1, f"FILE_NOT_FOUND: `{cand_p}` does not exist."
        local_html = cand_p
        target_url = cand_p.as_uri()
    else:
        try:
            cand_p = resolve_safe_repo_path(wt_res, raw_t, must_exist=True)
        except ValueError as exc:
            return 1, f"SECURITY_REJECTED: {exc}"
        if cand_p.is_dir():
            cand_p = cand_p / "index.html"
            if cand_p.is_symlink() or not cand_p.is_file():
                return 1, f"FILE_NOT_FOUND: Directory `{raw_t}` does not contain a regular `index.html`."
        local_html = cand_p
        target_url = cand_p.as_uri()

    issues: list[str] = []
    stages_run: list[str] = []
    inspector = _StaticHTMLInspector()
    node_bin = shutil.which("node", path=env.get("PATH"))

    # Stage 1: Static HTML + Asset Integrity + Node JS Syntax Check
    if local_html is not None and local_html.suffix.lower() in {".html", ".htm"}:
        stages_run.append("html_ast_inspector")
        html_src = local_html.read_text(encoding="utf-8", errors="replace")
        try:
            inspector.feed(html_src)
        except Exception as exc:
            issues.append(f"[HTML_PARSE_ERROR] {local_html.name}: {exc}")

        effective_base_dir = local_html.parent
        if inspector.base_href is not None:
            b_ln, raw_base = inspector.base_href
            clean_base = urllib.parse.unquote(raw_base.split("?", 1)[0].split("#", 1)[0].strip())
            if clean_base.lower().startswith("file:"):
                issues.append(f"[ASSET_ESCAPE] {local_html.name}:L{b_ln} explicit `file:` <base href> `{raw_base}` is forbidden.")
            elif _is_win_drive_or_unc_ref(clean_base) or clean_base.startswith("/"):
                issues.append(
                    f"[ASSET_ESCAPE] {local_html.name}:L{b_ln} root-relative/UNC/drive <base href> `{raw_base}` escapes worktree under `file://`."
                )
            elif clean_base and not _is_remote_or_data_ref(clean_base):
                ok_ns, base_cand, sym_reason = _check_relative_asset_no_symlink(local_html.parent, clean_base)
                if not ok_ns:
                    issues.append(f"[ASSET_ESCAPE] {local_html.name}:L{b_ln} <base href> `{raw_base}` uses {sym_reason}.")
                else:
                    res_base = base_cand.resolve(strict=False)
                    if res_base != wt_res and wt_res not in res_base.parents:
                        issues.append(f"[ASSET_ESCAPE] {local_html.name}:L{b_ln} <base href> `{raw_base}` escapes worktree.")
                    else:
                        effective_base_dir = res_base if (res_base.is_dir() or raw_base.endswith("/")) else res_base.parent

        for kind, ln, ref, check_exists in inspector.asset_refs:
            if kind == "base":
                continue
            clean_ref = urllib.parse.unquote(ref.split("?", 1)[0].split("#", 1)[0].strip())
            if not clean_ref:
                continue
            if clean_ref.lower().startswith("file:"):
                issues.append(f"[ASSET_ESCAPE] {local_html.name}:L{ln} explicit `file:` reference `{ref}` is forbidden.")
                continue
            if _is_win_drive_or_unc_ref(clean_ref) or clean_ref.startswith("/"):
                issues.append(
                    f"[ASSET_ESCAPE] {local_html.name}:L{ln} root-relative/UNC/drive <{kind}> reference `{ref}` escapes worktree under `file://`; "
                    "use a relative path (`./...`) or probe via `http://localhost:<port>`."
                )
                continue
            if _is_remote_or_data_ref(clean_ref):
                continue
            try:
                ok_ns, asset_p, sym_reason = _check_relative_asset_no_symlink(effective_base_dir, clean_ref)
                if not ok_ns:
                    issues.append(f"[ASSET_ESCAPE] {local_html.name}:L{ln} symlink asset `{ref}` ({sym_reason}) is forbidden.")
                    continue
                resolved_asset = asset_p.resolve(strict=False)
                if wt_res == resolved_asset or wt_res not in resolved_asset.parents:
                    issues.append(f"[ASSET_ESCAPE] {local_html.name}:L{ln} `{ref}` escapes worktree.")
                elif check_exists and not resolved_asset.is_file():
                    issues.append(f"[MISSING_ASSET] {local_html.name}:L{ln} broken <{kind}> reference `{ref}` (expected `{resolved_asset.relative_to(wt_res)}`).")
            except OSError as exc:
                issues.append(f"[ASSET_ERROR] {local_html.name}:L{ln} `{ref}`: {exc}")

        if any(i.startswith("[ASSET_ESCAPE]") for i in issues):
            report = (
                "# FRONTEND UI PROBE DIAGNOSTICS: SECURITY_REJECTED\n"
                f"- Target: `{raw_t}`\n"
                f"- Probe Stages Executed: `{', '.join(stages_run)}`\n\n"
                "## Blocked Worktree Escape Issues\n```\n"
                + "\n".join(issues[:25])
                + "\n```\n"
            )
            safe_ctl_write_bytes(ctl_dir, diag_md_path, report.encode("utf-8"), mode=0o644)
            return 1, report

        if node_bin:
            stages_run.append("node_js_syntax_check")
            for idx, (s_ln, js_body) in enumerate(inspector.inline_scripts, 1):
                issues.extend(_check_js_syntax_with_node(node_bin, js_body, f"{local_html.name}:inline_script#{idx}(L{s_ln})", env))
            for s_ln, src_ref in inspector.external_scripts:
                clean_ref = urllib.parse.unquote(src_ref.split("?", 1)[0].split("#", 1)[0].strip())
                if not clean_ref or clean_ref.startswith("/") or _is_remote_or_data_ref(clean_ref):
                    continue
                ok_ns, raw_js, _ = _check_relative_asset_no_symlink(effective_base_dir, clean_ref)
                if not ok_ns:
                    continue
                js_path = raw_js.resolve(strict=False)
                if js_path.is_file() and js_path != wt_res and wt_res in js_path.parents:
                    js_code = js_path.read_text(encoding="utf-8", errors="replace")
                    issues.extend(_check_js_syntax_with_node(node_bin, js_code, str(js_path.relative_to(wt_res)), env))

    # Stage 2: Headless Chromium Real Render + Screenshot + Console / Runtime Error Capture
    chrome_bin = discover_chromium_binary(chrome_bin_override)
    screenshot_rel = ""
    dom_excerpt = ""
    w = max(320, min(int(width), 2560))
    h = max(240, min(int(height), 2160))
    budget = max(200, min(int(wait_ms), 15000))

    if chrome_bin:
        stages_run.append(f"headless_chromium({pathlib.Path(chrome_bin).name})")
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", req_id)[:40]
        try:
            art_dir = ensure_safe_ctl_path(ctl_dir, ctl_dir / "artifacts")
            art_dir.mkdir(parents=True, exist_ok=True)
            png_path = ensure_safe_ctl_path(ctl_dir, art_dir / f"ui_probe_{safe_id}.png")
        except ValueError as exc:
            return 1, f"SECURITY_REJECTED: {exc}"
        if png_path.exists():
            png_path.unlink()

        resolver_flag = (
            FILE_HOST_RESOLVER_ISOLATION_FLAG
            if target_url.startswith("file://")
            else HOST_RESOLVER_ISOLATION_FLAG
        )

        prof_dir = pathlib.Path(tempfile.mkdtemp(prefix="agv4_chrome_prof_"))
        try:
            common_flags = [
                chrome_bin,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-background-networking",
                "--disable-sync",
                resolver_flag,
                f"--user-data-dir={prof_dir}",
                f"--window-size={w},{h}",
                f"--virtual-time-budget={budget}",
            ]
            chrome_timeout = 55 if os.name == "nt" else 35
            try:
                p_shot = subprocess.run(
                    common_flags + [f"--screenshot={png_path}", target_url],
                    env=env,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    capture_output=True,
                    timeout=chrome_timeout,
                    **hidden_subprocess_kwargs(),
                )
                if is_symlink_or_junction(png_path):
                    png_path.unlink(missing_ok=True)
                    return 1, "SECURITY_REJECTED: CTL_SYMLINK_FORBIDDEN on screenshot output path."
                if png_path.is_file() and png_path.stat().st_size > 0:
                    screenshot_rel = f"ctl/artifacts/{png_path.name}"
                elif p_shot.returncode != 0:
                    issues.append(f"[CHROMIUM_SCREENSHOT_WARN] exit={p_shot.returncode}: {(p_shot.stderr or '')[:500]}")
            except subprocess.TimeoutExpired:
                issues.append(f"[CHROMIUM_TIMEOUT] Headless screenshot timed out after {chrome_timeout}s.")
        finally:
            try:
                rmtree_robust(prof_dir)
            except OSError:
                pass

        prof_dir2 = pathlib.Path(tempfile.mkdtemp(prefix="agv4_chrome_dom_"))
        try:
            dom_flags = [
                chrome_bin,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-background-networking",
                "--disable-sync",
                resolver_flag,
                "--enable-logging=stderr",
                "--v=0",
                f"--user-data-dir={prof_dir2}",
                f"--window-size={w},{h}",
                f"--virtual-time-budget={budget}",
                "--dump-dom",
                target_url,
            ]
            try:
                p_dom = subprocess.run(
                    dom_flags,
                    env=env,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    capture_output=True,
                    timeout=chrome_timeout,
                    **hidden_subprocess_kwargs(),
                )
                if p_dom.stdout:
                    dom_excerpt = p_dom.stdout.strip()[:2500]
                stderr_txt = p_dom.stderr or ""
                for m in CONSOLE_ERR_RE.finditer(stderr_txt):
                    msg_body, src_u, src_ln = m.group(2), m.group(3), m.group(4)
                    low_m = msg_body.lower()
                    if any(k in low_m for k in ("error", "uncaught", "exception", "failed", "invalid")) or UNCAUGHT_RE.search(msg_body):
                        issues.append(f"[BROWSER_CONSOLE] {src_u}:{src_ln} -> {msg_body}")
                for ln in stderr_txt.splitlines():
                    if UNCAUGHT_RE.search(ln) and not any(ln.strip() in x for x in issues):
                        issues.append(f"[BROWSER_RUNTIME] {ln.strip()[:400]}")
            except subprocess.TimeoutExpired:
                issues.append(f"[CHROMIUM_DOM_TIMEOUT] Headless DOM/Console capture timed out after {chrome_timeout}s.")
        finally:
            try:
                rmtree_robust(prof_dir2)
            except OSError:
                pass
    else:
        if target_url.startswith(("http://", "https://")):
            issues.append(
                "[BROWSER_UNAVAILABLE] Chromium/Chrome binary not accessible in current environment; "
                "run `pure_gemini_v4.py` directly in your macOS Terminal (or pass `--chrome-bin`) to probe live HTTP URLs."
            )

    status = "CLEAN" if not issues else f"ISSUES_FOUND ({len(issues)})"
    md_lines = [
        f"# FRONTEND UI PROBE DIAGNOSTICS: {status}",
        f"- Target: `{raw_t}` (`{target_url}`)",
        f"- Probe Stages Executed: `{', '.join(stages_run) or 'none'}`",
        f"- Viewport: `{w}x{h}` | Virtual Time Budget: `{budget}ms` | Checked At: `{time.strftime('%Y-%m-%d %H:%M:%S')}`",
        f"- Screenshot Artifact: `{screenshot_rel or 'not_captured (static fallback mode)'}`",
    ]
    if inspector.title:
        md_lines.append(f"- Page Title: `{inspector.title[:120]}`")
    if inspector.landmarks:
        md_lines.append(f"- Semantic Landmarks: `{', '.join(inspector.landmarks[:15])}`")
    if inspector.controls:
        md_lines.append(f"- Interactive Controls: `{', '.join(inspector.controls[:20])}`")
    md_lines.append("")

    if issues:
        md_lines.append("## Detected Frontend / JS / Asset Issues")
        md_lines.append("```")
        md_lines.extend(issues[:25])
        md_lines.append("```\n")
    else:
        md_lines.append("## Result\nZero JS syntax errors, broken relative assets, or browser console exceptions detected.\n")

    if dom_excerpt:
        md_lines.append("## Post-JS Rendered DOM Excerpt")
        md_lines.append("```html")
        md_lines.append(dom_excerpt)
        md_lines.append("```\n")
    elif inspector.text_chunks:
        md_lines.append("## Static Visible Text Summary")
        md_lines.append("```text")
        md_lines.append(" | ".join(inspector.text_chunks[:30])[:1200])
        md_lines.append("```\n")

    report = "\n".join(md_lines)
    try:
        safe_ctl_write_bytes(ctl_dir, diag_md_path, report.encode("utf-8"), mode=0o644)
    except ValueError as exc:
        return 1, f"SECURITY_REJECTED: {exc}"
    return (0 if not issues else 1), report
