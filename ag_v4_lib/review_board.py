"""Interactive Line-Level Diff Review Workbench (REVIEW_DIFF.html -> REVIEW_FEEDBACK.json) + Blind-Review Bundle Exporter."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import stat
import time

from .git_ops import (
    FastTreeHasher,
    ensure_safe_ctl_path,
    is_ignored_ephemeral_path,
    list_tracked_files_z,
    list_untracked_files_z,
    load_json_dict,
    safe_ctl_write_bytes,
    safe_ctl_write_json,
    sh_git,
)

HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
MAX_FEEDBACK_BYTES = 256 * 1024
FEEDBACK_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,80}\Z")
FEEDBACK_META_LIMITS = {"code_excerpt": 2000, "created_at": 64, "resolved_at": 64, "resolution_note": 4000}


def _verify_opened_windows_path(fd: int, expected: pathlib.Path) -> None:
    """Validate the actual opened handle, not a pathname that can be swapped."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_path = kernel.GetFinalPathNameByHandleW
    get_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    get_path.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    length = get_path(msvcrt.get_osfhandle(fd), buffer, len(buffer), 0)
    if not length or length >= len(buffer):
        raise OSError(ctypes.get_last_error(), "Cannot validate opened review resource")
    actual = buffer.value
    if actual.startswith("\\\\?\\UNC\\"):
        actual = "\\\\" + actual[8:]
    elif actual.startswith("\\\\?\\"):
        actual = actual[4:]
    if os.path.normcase(os.path.normpath(actual)) != os.path.normcase(os.path.abspath(expected)):
        raise ValueError("Opened review resource escaped its expected path.")


def _bounded_review_read(root: pathlib.Path, relative: str, limit: int, missing_ok: bool = False) -> bytes | None:
    """Read regular files only, without following a leaf or directory symlink."""
    path = ensure_safe_ctl_path(root, root / relative)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    dirs: list[int] = []
    fd = None
    try:
        if os.open in os.supports_dir_fd:
            parent = os.open(root, flags | getattr(os, "O_DIRECTORY", 0))
            dirs.append(parent)
            parts = pathlib.PurePosixPath(relative).parts
            for part in parts[:-1]:
                parent = os.open(part, flags | getattr(os, "O_DIRECTORY", 0), dir_fd=parent)
                dirs.append(parent)
            fd = os.open(parts[-1], flags, dir_fd=parent)
        elif os.name == "nt":
            fd = os.open(path, flags)
            _verify_opened_windows_path(fd, path)
        else:
            raise ValueError("Safe descriptor-relative reads are unavailable on this platform.")
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("Review data must be a bounded regular file.")
        with os.fdopen(fd, "rb") as stream:
            fd = None
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("Review data exceeds its size limit.")
        return raw
    except FileNotFoundError:
        if missing_ok:
            return None
        raise
    finally:
        if fd is not None:
            os.close(fd)
        for directory in reversed(dirs):
            os.close(directory)


def _feedback_string(value: object, limit: int, label: str, nonempty: bool = False) -> str:
    if not isinstance(value, str) or len(value.encode("utf-8")) > limit or (nonempty and not value.strip()):
        raise ValueError(f"Invalid {label}.")
    return value


def _feedback_comments(raw: object, worktree: pathlib.Path, existing: dict | None = None) -> list[dict]:
    if not isinstance(raw, list) or len(raw) > 100:
        raise ValueError("comments must be a list with at most 100 entries.")
    clean: list[dict] = []
    ids: set[str] = set()
    for c in raw:
        if not isinstance(c, dict):
            raise ValueError("Each comment must be an object.")
        cid = _feedback_string(c.get("id"), 80, "comment id")
        if not FEEDBACK_ID_RE.fullmatch(cid) or cid in ids:
            raise ValueError("Comment ids must be unique and use safe characters.")
        ids.add(cid)
        path = _feedback_string(c.get("file"), 4096, "comment file", nonempty=True)
        parts = path.split("/")
        if (path.startswith(("/", "-")) or "\\" in path or re.match(r"^[A-Za-z]:", path)
                or any(part in {"", ".", ".."} or part.lower() == ".git" for part in parts)
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in path)):
            raise ValueError("Comment file must be a safe relative repository path.")
        ensure_safe_ctl_path(worktree, worktree / path)
        line = c.get("line")
        if type(line) is not int or not 1 <= line <= 2 ** 31 - 1:
            raise ValueError("Comment line must be a positive integer.")
        side = c.get("side", "NEW")
        severity = c.get("severity")
        status = c.get("status")
        if side not in ("NEW", "OLD") or severity not in ("must_fix", "nit", "question") or status not in ("open", "resolved"):
            raise ValueError("Invalid comment side, severity or status.")
        body = _feedback_string(c.get("body"), 4000, "comment body", nonempty=True)
        item = {"id": cid, "file": path, "line": line, "side": side,
                "severity": severity, "body": body, "status": status}
        prior = (existing or {}).get(cid, {})
        for key, limit in FEEDBACK_META_LIMITS.items():
            if key in c or key in prior:
                item[key] = _feedback_string(c[key] if key in c else prior[key], limit, key)
        clean.append(item)
    return clean


def _feedback_json_object(pairs: list[tuple]) -> dict:
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate feedback JSON keys are not allowed.")
        value[key] = item
    return value


def _current_review_lines(worktree: pathlib.Path, base_commit: str, paths: set[str]) -> dict[str, set[tuple[str, int]]]:
    rc, diff = sh_git(["-c", "core.quotePath=false", "diff", "--no-ext-diff", "--no-textconv", "--unified=4", base_commit, "--"], cwd=worktree)
    if rc:
        raise ValueError("Unable to read the current review diff.")
    locations: dict[str, set[tuple[str, int]]] = {}
    for file in parse_unified_diff(diff):
        if file["path"] not in paths:
            continue
        lines = locations.setdefault(file["path"], set())
        for hunk in file["hunks"]:
            for line in hunk["lines"]:
                for side, key in (("OLD", "old_ln"), ("NEW", "new_ln")):
                    if type(line[key]) is int and line[key] > 0:
                        lines.add((side, line[key]))
    tracked = list_tracked_files_z(worktree)
    for path in paths.intersection(list_untracked_files_z(worktree)):
        if is_ignored_ephemeral_path(path, tracked):
            continue
        # Only inspect requested untracked files, and never read an unbounded file.
        raw = _bounded_review_read(worktree, path, MAX_FEEDBACK_BYTES)
        if raw is not None and b"\0" not in raw[:8192]:
            locations[path] = {("NEW", n) for n in range(1, len(raw.decode("utf-8", errors="replace").splitlines()) + 1)}
    return locations


def save_review_feedback(worktree: pathlib.Path, ctl_dir: pathlib.Path, base_commit: str, payload: dict) -> tuple[int, str]:
    """Called under the runner lock; stale clients cannot overwrite reviewer/agent updates."""
    try:
        if len(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")) > MAX_FEEDBACK_BYTES:
            raise ValueError("Feedback exceeds 256 KiB.")
        for key, pattern in (("tree_hash", r"[0-9a-f]{32}"), ("head_commit", r"(?:[0-9a-f]{40}|[0-9a-f]{64})"),
                             ("feedback_revision", r"[0-9a-f]{64}")):
            if not isinstance(payload.get(key), str) or not re.fullmatch(pattern, payload[key]):
                raise ValueError(f"Invalid {key}; use the complete review identity.")
        decision = payload.get("decision")
        if decision not in ("approved", "changes_requested"):
            raise ValueError("Invalid review decision.")
        rc, head = sh_git(["rev-parse", "--verify", "HEAD"], cwd=worktree)
        # A fresh hasher avoids trusting the runner's mtime/size memoization.
        if rc or head != payload["head_commit"] or FastTreeHasher().compute(worktree) != payload["tree_hash"]:
            return 1, "STALE_REVIEW: Worktree or HEAD changed; reload the review."
        raw = _bounded_review_read(ctl_dir, "REVIEW_FEEDBACK.json", MAX_FEEDBACK_BYTES, missing_ok=True)
        if hashlib.sha256(raw if raw is not None else b"").hexdigest() != payload["feedback_revision"]:
            return 1, "FEEDBACK_CONFLICT: Feedback changed; reload before saving."
        prior: dict = {}
        if raw is not None:
            prior = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_feedback_json_object)
            if not isinstance(prior, dict) or prior.get("decision") not in ("approved", "changes_requested"):
                raise ValueError("Existing feedback is malformed; it cannot be replaced silently.")
        previous = _feedback_comments(prior.get("comments", []) if raw is None else prior.get("comments"), worktree)
        previous_by_id = {c["id"]: c for c in previous}
        comments = _feedback_comments(payload.get("comments"), worktree, previous_by_id)
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base_commit):
            raise ValueError("Review base is unavailable.")
        locations = _current_review_lines(worktree, base_commit, {c["file"] for c in comments})
        for c in comments:
            old = previous_by_id.get(c["id"])
            retained = old is not None and all(c[key] == old[key] for key in ("file", "line", "side"))
            if not retained and (c["side"], c["line"]) not in locations.get(c["file"], set()):
                raise ValueError("Comment coordinates are outside the current review diff.")
        saved = {"schema": "pure_gemini_v4_review_feedback", "slot_key": worktree.parent.name,
                 "base_commit": base_commit, "head_commit": head, "tree_hash": payload["tree_hash"],
                 "decision": decision, "comments": comments, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        encoded = (json.dumps(saved, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(encoded) > MAX_FEEDBACK_BYTES:
            raise ValueError("Saved feedback exceeds 256 KiB.")
        rc, latest_head = sh_git(["rev-parse", "--verify", "HEAD"], cwd=worktree)
        if rc or latest_head != head or FastTreeHasher().compute(worktree) != payload["tree_hash"]:
            return 1, "STALE_REVIEW: Worktree or HEAD changed while saving; reload the review."
        latest = _bounded_review_read(ctl_dir, "REVIEW_FEEDBACK.json", MAX_FEEDBACK_BYTES, missing_ok=True)
        if latest != raw:
            return 1, "FEEDBACK_CONFLICT: Feedback changed while saving; reload before saving."
        safe_ctl_write_json(ctl_dir, ctl_dir / "REVIEW_FEEDBACK.json", saved, mode=0o644)
        return 0, json.dumps({"feedback_revision": hashlib.sha256(encoded).hexdigest(), "decision": decision,
                              "comment_count": len(comments)}, ensure_ascii=False)
    except (OSError, ValueError, TypeError, RecursionError, OverflowError) as exc:
        return 1, f"INVALID_FEEDBACK: {str(exc)[:300]}"


def _apply_graph_meta(curr_file: dict, rel_path: str, graph: dict[str, dict] | None) -> None:
    curr_file["path"] = rel_path
    g_info = (graph or {}).get(rel_path, {})
    curr_file["imports"] = g_info.get("imports", [])[:12]
    curr_file["imported_by"] = g_info.get("imported_by", [])[:12]
    curr_file["symbols"] = g_info.get("symbols", [])[:12]


def parse_unified_diff(diff_text: str, graph: dict[str, dict] | None = None) -> list[dict]:
    files: list[dict] = []
    curr_file: dict | None = None
    curr_hunk: dict | None = None
    old_ln = 0
    new_ln = 0

    for raw_ln in diff_text.splitlines():
        if raw_ln.startswith("diff --git "):
            curr_hunk = None
            parts = raw_ln.split(" b/", 1)
            # Never call .strip() on filenames so leading/trailing spaces (' foo.py') remain intact.
            rel_path = parts[1] if len(parts) == 2 else raw_ln[11:]
            curr_file = {
                "path": rel_path,
                "added": 0,
                "deleted": 0,
                "imports": [],
                "imported_by": [],
                "symbols": [],
                "hunks": [],
            }
            _apply_graph_meta(curr_file, rel_path, graph)
            files.append(curr_file)
            continue

        if curr_file is None:
            continue

        if curr_hunk is None:
            if raw_ln.startswith("--- a/"):
                _apply_graph_meta(curr_file, raw_ln[6:], graph)
                continue
            if raw_ln.startswith("+++ b/"):
                _apply_graph_meta(curr_file, raw_ln[6:], graph)
                continue
            if raw_ln.startswith("rename to "):
                _apply_graph_meta(curr_file, raw_ln[10:], graph)
                continue

            if raw_ln.startswith(("Binary files ", "GIT binary patch")):
                if raw_ln.startswith("Binary files ") and " and b/" in raw_ln and raw_ln.endswith(" differ"):
                    bin_rel = raw_ln.split(" and b/", 1)[1][:-7]
                    if bin_rel:
                        _apply_graph_meta(curr_file, bin_rel, graph)
                if not curr_file["hunks"]:
                    curr_file["hunks"].append({
                        "header": "@@ binary file changed @@",
                        "lines": [{"type": "meta", "old_ln": None, "new_ln": None, "text": f"\\ {raw_ln}"}],
                    })
                continue

            if raw_ln.startswith(("index ", "--- ", "+++ ", "new file mode", "deleted file mode", "similarity index", "rename from")):
                continue

        m = HUNK_HEADER_RE.match(raw_ln)
        if m:
            old_ln = int(m.group(1))
            new_ln = int(m.group(3))
            curr_hunk = {"header": raw_ln, "lines": []}
            curr_file["hunks"].append(curr_hunk)
            continue

        if curr_hunk is None:
            continue

        if raw_ln.startswith("+"):
            curr_hunk["lines"].append({"type": "add", "old_ln": None, "new_ln": new_ln, "text": raw_ln[1:]})
            curr_file["added"] += 1
            new_ln += 1
        elif raw_ln.startswith("-"):
            curr_hunk["lines"].append({"type": "del", "old_ln": old_ln, "new_ln": None, "text": raw_ln[1:]})
            curr_file["deleted"] += 1
            old_ln += 1
        elif raw_ln.startswith(" "):
            curr_hunk["lines"].append({"type": "ctx", "old_ln": old_ln, "new_ln": new_ln, "text": raw_ln[1:]})
            old_ln += 1
            new_ln += 1
        elif raw_ln.startswith("\\"):
            curr_hunk["lines"].append({"type": "meta", "old_ln": None, "new_ln": None, "text": raw_ln})

    return files


REVIEW_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Pure-Gemini V4.0 Code Review Workbench</title>
<style>
  :root {
    --bg: #0d1117; --panel: #161b22; --border: #30363d; --text: #e6edf3; --muted: #8b949e;
    --add-bg: rgba(46, 160, 67, 0.16); --add-ln: rgba(46, 160, 67, 0.30); --add-txt: #7ee787;
    --del-bg: rgba(248, 81, 73, 0.16); --del-ln: rgba(248, 81, 73, 0.30); --del-txt: #ffa198;
    --accent: #58a6ff; --warn: #d29922; --danger: #f85149; --ok: #3fb950;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", sans-serif; background: var(--bg); color: var(--text); }
  header { position: sticky; top: 0; z-index: 20; background: rgba(22,27,34,0.95); backdrop-filter: blur(8px); border-bottom: 1px solid var(--border); padding: 12px 20px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
  .title-wrap h1 { margin: 0; font-size: 16px; font-weight: 600; }
  .meta-sub { font-size: 12px; color: var(--muted); margin-top: 3px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  .toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  button, select { background: #21262d; color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 6px 12px; font-size: 12px; cursor: pointer; font-weight: 500; }
  button:hover { border-color: var(--accent); }
  button.primary { background: #238636; border-color: rgba(240,246,252,0.1); color: #fff; }
  button.danger { background: rgba(248,81,73,0.18); border-color: var(--danger); color: #ffa198; }
  .layout { display: grid; grid-template-columns: 290px 1fr; min-height: calc(100vh - 62px); }
  aside { border-right: 1px solid var(--border); background: var(--panel); padding: 14px; overflow-y: auto; }
  aside h2 { font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); margin: 0 0 10px 0; }
  .file-item { padding: 8px 10px; border-radius: 6px; cursor: pointer; font-size: 12px; display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; font-family: ui-monospace, SFMono-Regular, monospace; word-break: break-all; }
  .file-item:hover { background: #21262d; }
  .stat-pill { font-size: 11px; white-space: nowrap; margin-left: 8px; }
  .stat-add { color: var(--add-txt); }
  .stat-del { color: var(--del-txt); margin-left: 4px; }
  main { padding: 18px 24px 80px; overflow-x: auto; }
  .file-card { border: 1px solid var(--border); border-radius: 8px; margin-bottom: 22px; overflow: hidden; background: var(--panel); }
  .file-hdr { padding: 10px 14px; border-bottom: 1px solid var(--border); display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; background: #1c2128; }
  .file-path { font-family: ui-monospace, SFMono-Regular, monospace; font-size: 13px; font-weight: 600; color: var(--accent); }
  .blast { font-size: 11px; color: var(--muted); }
  .hunk-hdr { background: rgba(56,139,253,0.12); color: #79c0ff; padding: 4px 12px; font-family: ui-monospace, SFMono-Regular, monospace; font-size: 11px; border-top: 1px solid var(--border); border-bottom: 1px solid var(--border); }
  table.diff-tbl { width: 100%; border-collapse: collapse; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; line-height: 1.5; }
  tr.diff-row { cursor: pointer; }
  tr.diff-row:hover td.code-cell { filter: brightness(1.18); }
  tr.row-add { background: var(--add-bg); }
  tr.row-del { background: var(--del-bg); }
  td.ln { width: 46px; min-width: 46px; text-align: right; padding: 0 8px; color: var(--muted); user-select: none; border-right: 1px solid var(--border); font-size: 11px; }
  tr.row-add td.ln { background: var(--add-ln); color: var(--text); }
  tr.row-del td.ln { background: var(--del-ln); color: var(--text); }
  td.code-cell { padding: 0 12px; white-space: pre-wrap; word-break: break-word; position: relative; }
  .add-btn { opacity: 0; display: inline-block; width: 18px; height: 18px; line-height: 16px; text-align: center; border-radius: 4px; background: var(--accent); color: #000; font-weight: 700; margin-right: 6px; font-size: 12px; }
  tr.diff-row:hover .add-btn { opacity: 1; }
  .comment-box { background: #1c2128; border-top: 1px solid var(--border); border-bottom: 1px solid var(--border); padding: 10px 14px; }
  .comment-card { border-left: 3px solid var(--accent); background: #0d1117; padding: 8px 12px; border-radius: 4px; margin-bottom: 8px; }
  .comment-card.sev-must_fix { border-left-color: var(--danger); }
  .comment-card.sev-nit { border-left-color: var(--warn); }
  .comment-meta { font-size: 11px; color: var(--muted); display: flex; justify-content: space-between; margin-bottom: 4px; }
  textarea { width: 100%; min-height: 68px; background: #0d1117; color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 8px; font-size: 12px; font-family: inherit; margin-top: 6px; }
  .toast { position: fixed; bottom: 20px; right: 20px; background: #238636; color: #fff; padding: 10px 16px; border-radius: 8px; font-size: 13px; display: none; z-index: 50; box-shadow: 0 6px 20px rgba(0,0,0,0.4); }
</style>
</head>
<body>
<header>
  <div class="title-wrap">
    <h1>Pure-Gemini V4.0 Line-Level Diff Review</h1>
    <div class="meta-sub" id="metaSub"></div>
  </div>
  <div class="toolbar">
    <select id="overallDecision">
      <option value="changes_requested">Decision: Changes Requested (blocks checkpoint)</option>
      <option value="approved">Decision: Approved</option>
    </select>
    <button class="primary" onclick="saveFeedbackFile()">Save ctl/REVIEW_FEEDBACK.json</button>
    <button onclick="downloadFeedbackFallback()">Download JSON</button>
    <button onclick="copyAgentPrompt()">Copy @pure-gemini-v4 Prompt</button>
    <button class="danger" onclick="clearAllDrafts()">Clear Comments</button>
  </div>
</header>
<div class="layout">
  <aside>
    <h2>Changed Files (<span id="fileCount">0</span>) | Comments (<span id="commentCount">0</span>)</h2>
    <div id="fileList"></div>
  </aside>
  <main id="diffMain"></main>
</div>
<div class="toast" id="toast"></div>

<script id="reviewPayload" type="application/json">__DIFF_PAYLOAD_JSON__</script>
<script>
const DATA = JSON.parse(document.getElementById('reviewPayload').textContent);
const STORAGE_KEY = 'ag_v4_review_' + DATA.slot_key + '_' + DATA.base_commit;
let comments = [];
try {
  const saved = localStorage.getItem(STORAGE_KEY);
  comments = saved ? JSON.parse(saved) : (DATA.existing_comments || []);
} catch (e) { comments = DATA.existing_comments || []; }

let activeEditor = null;

function showToast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.style.display = 'block';
  setTimeout(() => { t.style.display = 'none'; }, 2800);
}

function persistLocal() {
  try { localStorage.setItem(STORAGE_KEY, JSON.stringify(comments)); } catch (e) {}
  document.getElementById('commentCount').textContent = comments.filter(c => c.status !== 'resolved').length;
}

function escHtml(s) {
  return String(s == null ? '' : s)
    .replace(/&/g,'&amp;')
    .replace(/</g,'&lt;')
    .replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;')
    .replace(/'/g,'&#39;');
}

function renderAll() {
  document.getElementById('metaSub').textContent =
    `Branch: ${DATA.branch} | Scope: ${DATA.scope_label} | TreeHash: ${DATA.tree_hash.slice(0,12)} | Generated: ${DATA.generated_at}`;
  document.getElementById('fileCount').textContent = DATA.files.length;
  persistLocal();

  const fl = document.getElementById('fileList');
  fl.innerHTML = '';
  DATA.files.forEach((f, idx) => {
    const div = document.createElement('div');
    div.className = 'file-item';
    div.onclick = () => document.getElementById('file-' + idx).scrollIntoView({behavior: 'smooth'});
    div.innerHTML = `<span>${escHtml(f.path)}</span><span class="stat-pill"><span class="stat-add">+${f.added}</span><span class="stat-del">-${f.deleted}</span></span>`;
    fl.appendChild(div);
  });

  const main = document.getElementById('diffMain');
  if (!DATA.files.length) {
    main.innerHTML = '<div class="file-card"><div class="file-hdr">No diff lines between baseline and current target.</div></div>';
    return;
  }
  main.innerHTML = '';
  DATA.files.forEach((f, fIdx) => {
    const card = document.createElement('div');
    card.className = 'file-card';
    card.id = 'file-' + fIdx;
    const blast = (f.imported_by && f.imported_by.length)
      ? `ImportedBy Blast Radius: ${f.imported_by.join(', ')}`
      : 'ImportedBy: (leaf module)';
    card.innerHTML = `<div class="file-hdr"><span class="file-path">${escHtml(f.path)}</span><span class="blast">${escHtml(blast)}</span></div>`;

    f.hunks.forEach((h) => {
      const hDiv = document.createElement('div');
      hDiv.className = 'hunk-hdr';
      hDiv.textContent = h.header;
      card.appendChild(hDiv);

      const tbl = document.createElement('table');
      tbl.className = 'diff-tbl';
      const tbody = document.createElement('tbody');

      h.lines.forEach((lnObj) => {
        const tr = document.createElement('tr');
        const rowClass = lnObj.type === 'add' ? 'row-add' : (lnObj.type === 'del' ? 'row-del' : '');
        tr.className = 'diff-row ' + rowClass;
        const lineKey = lnObj.new_ln || lnObj.old_ln || 1;
        const side = lnObj.new_ln ? 'NEW' : 'OLD';
        const prefix = lnObj.type === 'add' ? '+' : (lnObj.type === 'del' ? '-' : ' ');
        tr.innerHTML =
          `<td class="ln">${lnObj.old_ln || ''}</td>` +
          `<td class="ln">${lnObj.new_ln || ''}</td>` +
          `<td class="code-cell"><span class="add-btn">+</span>${prefix}${escHtml(lnObj.text)}</td>`;

        tr.onclick = () => openCommentComposer(f.path, lineKey, side, lnObj.text, tr, tbody);
        tbody.appendChild(tr);

        const matching = comments.filter(c => c.file === f.path && c.line === lineKey && c.side === side && c.status !== 'resolved');
        matching.forEach(c => {
          tbody.appendChild(renderCommentRow(c));
        });
      });
      tbl.appendChild(tbody);
      card.appendChild(tbl);
    });
    main.appendChild(card);
  });
}

function renderCommentRow(c) {
  const tr = document.createElement('tr');
  const td = document.createElement('td');
  td.colSpan = 3;
  td.className = 'comment-box';
  const rawSev = String(c && c.severity ? c.severity : 'question').toLowerCase();
  const safeSev = (rawSev === 'must_fix' || rawSev === 'nit' || rawSev === 'question') ? rawSev : 'question';
  const safeLine = Number.isFinite(Number(c && c.line)) ? Number(c.line) : 0;
  const safeId = String(c && c.id ? c.id : '');
  const card = document.createElement('div');
  card.className = 'comment-card sev-' + safeSev;
  const meta = document.createElement('div');
  meta.className = 'comment-meta';
  const span = document.createElement('span');
  span.innerHTML = `<strong>[${escHtml(safeSev.toUpperCase())}]</strong> ${escHtml(c && c.file)}:${safeLine} (${escHtml(safeId)})`;
  const delBtn = document.createElement('button');
  delBtn.textContent = 'Delete';
  delBtn.onclick = (ev) => { ev.stopPropagation(); removeComment(safeId); };
  meta.appendChild(span);
  meta.appendChild(delBtn);
  const bodyDiv = document.createElement('div');
  bodyDiv.textContent = String(c && c.body ? c.body : '');
  card.appendChild(meta);
  card.appendChild(bodyDiv);
  td.appendChild(card);
  tr.appendChild(td);
  return tr;
}

function removeComment(cid) {
  comments = comments.filter(c => c.id !== cid);
  persistLocal();
  renderAll();
}

function openCommentComposer(filePath, lineNum, side, codeSnippet, anchorTr, tbody) {
  if (activeEditor) { activeEditor.remove(); activeEditor = null; }
  const editorTr = document.createElement('tr');
  editorTr.innerHTML = `<td colspan="3" class="comment-box">` +
    `<div style="font-size:12px;margin-bottom:6px;color:#79c0ff;">Add comment on <code>${escHtml(filePath)}:${lineNum}</code> (${side})</div>` +
    `<select id="newSev"><option value="must_fix">must_fix (Blocks Checkpoint)</option><option value="nit">nit (Non-blocking)</option><option value="question">question</option></select>` +
    `<textarea id="newBody" placeholder="Describe the exact issue or requested change..."></textarea>` +
    `<div style="margin-top:8px;display:flex;gap:8px;">` +
    `<button class="primary" id="saveCmtBtn">Add Comment</button>` +
    `<button id="cancelCmtBtn">Cancel</button></div></td>`;
  anchorTr.insertAdjacentElement('afterend', editorTr);
  activeEditor = editorTr;
  const ta = editorTr.querySelector('#newBody');
  ta.focus();
  editorTr.querySelector('#cancelCmtBtn').onclick = (e) => { e.stopPropagation(); editorTr.remove(); activeEditor = null; };
  editorTr.querySelector('#saveCmtBtn').onclick = (e) => {
    e.stopPropagation();
    const body = ta.value.trim();
    if (!body) return;
    const sev = editorTr.querySelector('#newSev').value;
    const cid = 'c_' + Math.random().toString(36).slice(2, 9);
    comments.push({
      id: cid, file: filePath, line: lineNum, side: side,
      severity: sev, body: body, code_excerpt: String(codeSnippet).slice(0, 160),
      status: 'open', created_at: new Date().toISOString()
    });
    activeEditor = null;
    persistLocal();
    renderAll();
  };
}

function buildFeedbackPayload() {
  return {
    schema: 'pure_gemini_v4_review_feedback',
    slot_key: DATA.slot_key,
    base_commit: DATA.base_commit,
    head_commit: DATA.head_commit,
    decision: document.getElementById('overallDecision').value,
    exported_at: new Date().toISOString(),
    comments: comments
  };
}

async function saveFeedbackFile() {
  const jsonStr = JSON.stringify(buildFeedbackPayload(), null, 2) + '\\n';
  if (window.showSaveFilePicker) {
    try {
      const handle = await window.showSaveFilePicker({
        suggestedName: 'REVIEW_FEEDBACK.json',
        types: [{ description: 'JSON Review Feedback', accept: { 'application/json': ['.json'] } }]
      });
      const writable = await handle.createWritable();
      await writable.write(jsonStr);
      await writable.close();
      showToast('Saved REVIEW_FEEDBACK.json! Ask @pure-gemini-v4 to read ctl/REVIEW_FEEDBACK.json.');
      return;
    } catch (err) {
      if (err && err.name === 'AbortError') return;
    }
  }
  downloadFeedbackFallback();
}

function downloadFeedbackFallback() {
  const jsonStr = JSON.stringify(buildFeedbackPayload(), null, 2) + '\\n';
  const blob = new Blob([jsonStr], { type: 'application/json' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'REVIEW_FEEDBACK.json';
  a.click();
  showToast('Downloaded REVIEW_FEEDBACK.json (place in ctl/REVIEW_FEEDBACK.json or click Copy Prompt).');
}

async function copyAgentPrompt() {
  const openCmts = comments.filter(c => c.status !== 'resolved');
  const lines = [
    `@pure-gemini-v4 请读取工作槽位 ${DATA.ctl_dir}/HANDOFF.md，并按以下行级代码批注逐条修复工作树代码、运行 test_target 与 verify，修复后调用 resolve_feedback 解除门禁：`
  ];
  openCmts.forEach((c, i) => {
    lines.push(`${i+1}. [${c.severity.toUpperCase()}] (${c.id}) \\`${c.file}:${c.line}\\` -> ${c.body}`);
  });
  if (!openCmts.length) {
    lines.push('(当前无未解决行级批注，可直接执行 checkpoint)');
  }
  await navigator.clipboard.writeText(lines.join('\\n'));
  showToast('Copied structured @pure-gemini-v4 revision prompt to clipboard!');
}

function clearAllDrafts() {
  comments = [];
  persistLocal();
  renderAll();
  showToast('Cleared local draft comments.');
}

renderAll();
</script>
</body>
</html>
"""


def load_review_feedback(ctl_dir: pathlib.Path) -> dict:
    fb_path = ctl_dir / "REVIEW_FEEDBACK.json"
    try:
        ensure_safe_ctl_path(ctl_dir, fb_path)
    except ValueError as exc:
        sec_cmt = {
            "id": "ctl_symlink_blocked",
            "file": "ctl/REVIEW_FEEDBACK.json",
            "line": 1,
            "severity": "must_fix",
            "status": "open",
            "body": str(exc),
        }
        return {
            "exists": True,
            "decision": "changes_requested",
            "all_comments": [sec_cmt],
            "open_comments": [sec_cmt],
            "must_fix_comments": [sec_cmt],
            "blocks_checkpoint": True,
        }
    data = load_json_dict(fb_path, {"decision": "approved", "comments": []})
    raw_cmts = data.get("comments")
    cmts = raw_cmts if isinstance(raw_cmts, list) else []
    open_cmts = [c for c in cmts if isinstance(c, dict) and str(c.get("status", "open")).lower() != "resolved"]
    must_fix = [c for c in open_cmts if str(c.get("severity", "must_fix")).lower() == "must_fix"]
    decision = str(data.get("decision", "approved")).lower()
    blocks_checkpoint = bool(must_fix) or (decision == "changes_requested" and bool(open_cmts))
    return {
        "exists": fb_path.is_file(),
        "decision": decision,
        "all_comments": cmts,
        "open_comments": open_cmts,
        "must_fix_comments": must_fix,
        "blocks_checkpoint": blocks_checkpoint,
    }


def resolve_review_feedback(ctl_dir: pathlib.Path, comment_ids: list[str] | str, note: str = "") -> tuple[int, str]:
    fb_path = ctl_dir / "REVIEW_FEEDBACK.json"
    try:
        ensure_safe_ctl_path(ctl_dir, fb_path)
    except ValueError as exc:
        return 1, f"SECURITY_REJECTED: {exc}"
    if not fb_path.is_file():
        return 0, "No `ctl/REVIEW_FEEDBACK.json` file present; nothing to resolve."

    data = load_json_dict(fb_path, {"decision": "approved", "comments": []})
    cmts = data.get("comments")
    if not isinstance(cmts, list):
        cmts = []

    resolve_all = (comment_ids == "all") or (isinstance(comment_ids, list) and "all" in comment_ids)
    target_set = set() if resolve_all else {str(x).strip() for x in (comment_ids if isinstance(comment_ids, list) else [comment_ids]) if str(x).strip()}
    if not resolve_all and not target_set:
        return 1, "REJECTED: Specify `comment_ids` (list of IDs or `'all'`)."

    resolved_now: list[str] = []
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
    for c in cmts:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id", ""))
        if c.get("status") != "resolved" and (resolve_all or cid in target_set):
            c["status"] = "resolved"
            c["resolved_at"] = now_iso
            if note.strip():
                c["resolution_note"] = note.strip()[:300]
            resolved_now.append(cid or "unnamed")

    rem_open = [c for c in cmts if isinstance(c, dict) and c.get("status") != "resolved"]
    if not rem_open:
        data["decision"] = "approved"
    data["comments"] = cmts
    data["updated_at"] = now_iso
    safe_ctl_write_json(ctl_dir, fb_path, data, mode=0o644)
    return 0, (
        f"FEEDBACK_RESOLVED: Marked {len(resolved_now)} comment(s) resolved (`{resolved_now}`). "
        f"Remaining open comments: {len(rem_open)}."
    )


def _synthesize_untracked_diff_blocks(worktree: pathlib.Path, max_file_bytes: int = 262144) -> tuple[list[str], list[str], str]:
    """
    Synthesizes unified `new file` diff blocks for untracked non-ephemeral worktree files
    WITHOUT touching `.git/index` (closing the pre-checkpoint review blind spot).
    """
    tracked = list_tracked_files_z(worktree)
    untracked = sorted(rel for rel in list_untracked_files_z(worktree) if rel and not is_ignored_ephemeral_path(rel, tracked))
    names: list[str] = []
    stats: list[str] = []
    blocks: list[str] = []
    for rel in untracked:
        fp = worktree / rel
        if fp.is_symlink():
            target = os.readlink(fp)
            names.append(rel)
            stats.append(f" {rel} | 1 + (new symlink)")
            blocks.append(
                f"diff --git a/{rel} b/{rel}\n"
                f"new file mode 120000\n"
                f"--- /dev/null\n"
                f"+++ b/{rel}\n"
                f"@@ -0,0 +1,1 @@\n"
                f"+{target}"
            )
            continue
        if not fp.is_file():
            continue
        try:
            raw = fp.read_bytes()
        except OSError:
            continue
        names.append(rel)
        if b"\0" in raw[:8192]:
            stats.append(f" {rel} | Bin 0 -> {len(raw)} bytes (untracked)")
            blocks.append(
                f"diff --git a/{rel} b/{rel}\n"
                f"new file mode 100644\n"
                f"--- /dev/null\n"
                f"+++ b/{rel}\n"
                f"@@ -0,0 +1,1 @@\n"
                f"\\ Binary untracked file ({len(raw)} bytes)"
            )
            continue
        clipped = raw[:max_file_bytes].decode("utf-8", errors="replace")
        src_lines = clipped.splitlines()
        if len(raw) > max_file_bytes:
            src_lines.append(f"... [truncated untracked file at {max_file_bytes} bytes]")
        stats.append(f" {rel} | {len(src_lines)} + (untracked)")
        if not src_lines:
            blocks.append(
                f"diff --git a/{rel} b/{rel}\n"
                f"new file mode 100644\n"
                f"--- /dev/null\n"
                f"+++ b/{rel}\n"
                f"@@ -0,0 +0,0 @@\n"
                f"\\ (empty untracked new file)"
            )
        else:
            added_body = "\n".join("+" + ln for ln in src_lines)
            blocks.append(
                f"diff --git a/{rel} b/{rel}\n"
                f"new file mode 100644\n"
                f"--- /dev/null\n"
                f"+++ b/{rel}\n"
                f"@@ -0,0 +1,{len(src_lines)} @@\n"
                f"{added_body}"
            )
    return names, stats, "\n".join(blocks)


def generate_review_diff_html(
    worktree: pathlib.Path,
    ctl_dir: pathlib.Path,
    base_commit: str,
    tree_hash: str,
    graph: dict[str, dict] | None = None,
    include_worktree: bool = True,
) -> pathlib.Path:
    _, branch = sh_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=worktree)
    _, head_sha = sh_git(["rev-parse", "HEAD"], cwd=worktree)
    eff_base = base_commit or head_sha

    if include_worktree and eff_base:
        _, diff_txt = sh_git(["-c", "core.quotePath=false", "diff", "--unified=4", eff_base], cwd=worktree)
        _, _, untracked_diff = _synthesize_untracked_diff_blocks(worktree)
        if untracked_diff:
            diff_txt = (diff_txt + "\n" + untracked_diff).strip("\r\n") if diff_txt else untracked_diff
        scope_lbl = f"{eff_base[:12]}..WORKTREE"
    elif base_commit and base_commit != head_sha:
        _, diff_txt = sh_git(["-c", "core.quotePath=false", "diff", "--unified=4", base_commit, head_sha], cwd=worktree)
        scope_lbl = f"{base_commit[:12]}..{head_sha[:12]}"
    else:
        _, diff_txt = sh_git(["-c", "core.quotePath=false", "show", "--unified=4", "--format=", head_sha], cwd=worktree)
        scope_lbl = f"HEAD({head_sha[:12]})"

    parsed_files = parse_unified_diff(diff_txt, graph)
    fb_info = load_review_feedback(ctl_dir)

    payload = {
        "slot_key": worktree.parent.name,
        "ctl_dir": str(ctl_dir),
        "branch": branch,
        "base_commit": base_commit[:12] if base_commit else (head_sha[:12] if head_sha else "HEAD"),
        "head_commit": head_sha[:12] if head_sha else "HEAD",
        "head_commit_full": head_sha,
        "scope_label": scope_lbl,
        "tree_hash": tree_hash,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "files": parsed_files,
        "existing_comments": fb_info["open_comments"],
    }
    safe_json = (
        json.dumps(payload, ensure_ascii=False)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    html_out = REVIEW_HTML_TEMPLATE.replace("__DIFF_PAYLOAD_JSON__", safe_json)
    out_path = ctl_dir / "REVIEW_DIFF.html"
    safe_ctl_write_bytes(ctl_dir, out_path, html_out.encode("utf-8"), mode=0o644)
    return out_path


def export_diff_bundle(
    worktree: pathlib.Path,
    ctl_dir: pathlib.Path,
    base_commit: str,
    tree_hash: str,
    vstate: dict,
    graph: dict[str, dict],
    active_rules: list[str],
    include_uncommitted: bool = True,
) -> pathlib.Path:
    """
    Generate self-contained `ctl/DIFF_BUNDLE.md` for cloud `invoke_subagent` blind code review
    (since remote subagents do not mount local Mac Connected Folders directly).
    """
    _, branch = sh_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=worktree)
    _, head_sha = sh_git(["rev-parse", "HEAD"], cwd=worktree)
    eff_base = base_commit or head_sha
    untracked_names: list[str] = []
    if include_uncommitted and eff_base:
        _, stat_txt = sh_git(["-c", "core.quotePath=false", "diff", "--stat", eff_base], cwd=worktree)
        _, name_txt = sh_git(["diff", "--name-only", "-z", eff_base], cwd=worktree)
        _, diff_txt = sh_git(["-c", "core.quotePath=false", "diff", "--unified=5", eff_base], cwd=worktree)
        untracked_names, untracked_stats, untracked_diff = _synthesize_untracked_diff_blocks(worktree)
        if untracked_stats:
            stat_txt = (stat_txt + "\n" + "\n".join(untracked_stats)).strip("\r\n") if stat_txt else "\n".join(untracked_stats)
        if untracked_diff:
            diff_txt = (diff_txt + "\n" + untracked_diff).strip("\r\n") if diff_txt else untracked_diff
        scope = f"{eff_base[:12]}..WORKTREE"
    elif base_commit and base_commit != head_sha:
        _, stat_txt = sh_git(["-c", "core.quotePath=false", "diff", "--stat", base_commit, head_sha], cwd=worktree)
        _, name_txt = sh_git(["diff", "--name-only", "-z", base_commit, head_sha], cwd=worktree)
        _, diff_txt = sh_git(["-c", "core.quotePath=false", "diff", "--unified=5", base_commit, head_sha], cwd=worktree)
        scope = f"{base_commit[:12]}..{head_sha[:12]}"
    else:
        _, stat_txt = sh_git(["-c", "core.quotePath=false", "show", "--stat", "--format=", head_sha], cwd=worktree)
        _, name_txt = sh_git(["show", "--name-only", "-z", "--format=", head_sha], cwd=worktree)
        _, diff_txt = sh_git(["-c", "core.quotePath=false", "show", "--unified=5", "--format=", head_sha], cwd=worktree)
        scope = f"HEAD({head_sha[:12]})"

    tracked_changed = [p for p in name_txt.split("\0") if p]
    changed_files = sorted(set(tracked_changed + untracked_names))
    lines = [
        "# CLOUD SUBAGENT BLIND-REVIEW PACKET (`DIFF_BUNDLE.md`)",
        f"- Branch: `{branch}` | Scope: `{scope}` | TreeHash: `{tree_hash}`",
        f"- Latest Verify Status: `{vstate.get('status', 'UNVERIFIED')}` (run_id=`{vstate.get('run_id', 'N/A')}`)",
        f"- Changed Files Count: `{len(changed_files)}` | Generated: `{time.strftime('%Y-%m-%d %H:%M:%S')}`\n",
        "## Blind-Review Audit Instructions for Cloud Subagent",
        "1. Audit every changed hunk for logic regressions, unhandled edge cases, race conditions, security flaws, and broken caller contracts.",
        "2. Cross-check changed function/class signatures against the **AST Impact Blast Radius (`ImportedBy`)** listed below.",
        "3. Return structured findings classified strictly as `[MUST_FIX]`, `[NIT]`, or `[QUESTION]` with exact `file:line` coordinates.\n",
    ]

    if active_rules:
        lines.append("## Active Repo Rules & Persistent Learnings")
        for r in active_rules:
            lines.append(f"- {r}")
        lines.append("")

    lines.append("## AST Impact Blast Radius of Changed Files")
    if changed_files:
        for cf in changed_files[:40]:
            info = graph.get(cf)
            if info:
                lines.append(
                    f"- `{cf}` ({info['lines']} lines): "
                    f"Imports={info['imports'] or 'none'} | ImportedBy={info['imported_by'] or 'none'} | "
                    f"Symbols={' ; '.join(info['symbols'][:8])}"
                )
                for caller in info["imported_by"][:5]:
                    c_info = graph.get(caller)
                    if c_info:
                        lines.append(f"  - Caller `{caller}` symbols: {' ; '.join(c_info['symbols'][:5])}")
            else:
                lines.append(f"- `{cf}` (non-code or deleted asset)")
    else:
        lines.append("- (no changed files)")
    lines.append("")

    lines.append("## Diff Stat")
    lines.append(f"```\n{stat_txt or '(empty)'}\n```\n")
    lines.append("## Unified Diff (`--unified=5`)")
    lines.append(f"```diff\n{diff_txt[:90000]}\n```\n")

    out_path = ctl_dir / "DIFF_BUNDLE.md"
    safe_ctl_write_bytes(ctl_dir, out_path, "\n".join(lines).encode("utf-8"), mode=0o644)
    return out_path
