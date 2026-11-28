"""Local-only dashboard. The HTTP layer exposes fixed workflows, never a shell."""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import hmac
import json
import os
import pathlib
import re
import secrets
import signal
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .git_ops import FastTreeHasher, ensure_safe_ctl_path, real_user_home, sh_git
from .mcp_server import HarnessBridge
from .platform_compat import configure_utf8_stdio
from .review_board import _bounded_review_read
from .supervisor import GlobalSupervisor, redact_secrets

MAX_BODY = 256 * 1024
MAX_FILE = 2 * 1024 * 1024
SLOT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z")
SLOT_ACTIONS = {"verify", "test_impact", "render_review"}


def read_bounded(root: pathlib.Path, path: pathlib.Path, limit: int = MAX_FILE) -> bytes:
    """Read only regular contained files, rejecting links and oversized content."""
    relative = path.relative_to(root).as_posix()
    return _bounded_review_read(root, relative, limit)


def read_json(root: pathlib.Path, path: pathlib.Path) -> dict:
    try:
        data = read_bounded(root, path)
    except FileNotFoundError:
        return {}
    try:
        result = json.loads(data)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("INVALID_STATE: stored JSON cannot be read") from exc
    if not isinstance(result, dict):
        raise ValueError("INVALID_STATE: stored JSON must be an object")
    return result


def _git(worktree: pathlib.Path, args: list[str]) -> str:
    rc, out = sh_git(args, cwd=worktree)
    if rc:
        raise ValueError("GIT_ERROR: " + redact_secrets(out[:1000]))
    return out.strip()


class DashboardApp:
    def __init__(self, workspaces_root: pathlib.Path, state_root: pathlib.Path) -> None:
        ws, st = workspaces_root.resolve(), state_root.resolve()
        if ws == st or ws in st.parents or st in ws.parents:
            raise ValueError("INVALID_ROOTS: workspace and private state must be disjoint")
        self.bridge = HarnessBridge(workspaces_root, state_root)
        self.ws_root, self.st_root = self.bridge.ws_root, self.bridge.st_root
        self.token = secrets.token_urlsafe(32)
        self.nonce = secrets.token_urlsafe(24)
        self._lock = threading.RLock()
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="pg-dashboard")
        self._jobs: list[dict] = []
        self._closed = False

    def close(self) -> None:
        self._closed = True
        self._executor.shutdown(wait=True)

    def _paths(self, slot: str) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
        if not isinstance(slot, str) or not SLOT_RE.fullmatch(slot) or slot in {".", ".."}:
            raise ValueError("INVALID_SLOT: invalid slot name")
        base = ensure_safe_ctl_path(self.ws_root, self.ws_root / slot)
        worktree = ensure_safe_ctl_path(self.ws_root, base / "worktree")
        ctl = ensure_safe_ctl_path(self.ws_root, base / "ctl")
        state = ensure_safe_ctl_path(self.st_root, self.st_root / slot)
        if not worktree.is_dir() or not ctl.is_dir() or not state.is_dir():
            raise ValueError("SLOT_NOT_FOUND: workspace slot is not provisioned")
        return worktree, ctl, state

    def _feedback(self, ctl: pathlib.Path) -> dict:
        path = ctl / "REVIEW_FEEDBACK.json"
        try:
            raw = read_bounded(self.ws_root, path, MAX_BODY)
        except FileNotFoundError:
            raw = b""
            missing = True
        else:
            missing = False
        try:
            obj = {"decision": "approved", "comments": []} if missing else json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise ValueError("INVALID_FEEDBACK: existing feedback is malformed") from exc
        if not isinstance(obj, dict) or not isinstance(obj.get("comments", []), list):
            raise ValueError("INVALID_FEEDBACK: existing feedback is malformed")
        comments = obj.get("comments", [])
        if any(not isinstance(c, dict) for c in comments):
            raise ValueError("INVALID_FEEDBACK: malformed comment")
        open_comments = [c for c in comments if c.get("status", "open") != "resolved"]
        blocked = any(c.get("severity", "must_fix") == "must_fix" for c in open_comments)
        blocked = blocked or (obj.get("decision") == "changes_requested" and bool(open_comments))
        return {"exists": bool(raw), "decision": obj.get("decision", "approved"), "comments": comments,
                "blocked": blocked, "feedback_revision": hashlib.sha256(raw).hexdigest()}

    def jobs(self) -> list[dict]:
        with self._lock:
            return [dict(job) for job in reversed(self._jobs)]

    def _slot_control_tower(self, name: str, state: pathlib.Path) -> dict:
        """Read-only supervisor telemetry for a slot: Plan lock, loop streak, change delta, active task progress."""
        plan_locked = False
        try:
            from .harness_control import is_plan_mode_blocked
            plan_locked = bool(is_plan_mode_blocked(self.st_root, name)[0])
        except Exception:
            plan_locked = False
        loop_guard = read_json(self.st_root, state / "retry_loop_guard.json")
        loop_streak = int(loop_guard.get("streak") or 0) if isinstance(loop_guard, dict) else 0
        delta_doc = read_json(self.st_root, state / "change_delta_state.json")
        last_delta = delta_doc.get("last_delta") if isinstance(delta_doc.get("last_delta"), dict) else None
        active_tasks: list[dict] = []
        try:
            from .project_tasks import project_task_status
            pt = project_task_status(state)
            for tname, tinfo in (pt.get("tasks") or {}).items():
                if not isinstance(tinfo, dict):
                    continue
                tstate = str(tinfo.get("state") or "idle")
                if tstate != "idle":
                    item = {"name": tname, "state": tstate}
                    if isinstance(tinfo.get("progress"), dict):
                        item["progress"] = tinfo["progress"]
                    if tinfo.get("exit_code") is not None:
                        item["exit_code"] = tinfo["exit_code"]
                    active_tasks.append(item)
        except Exception:
            pass
        session_fatigue = None
        try:
            from .session_handoff import read_session_fatigue
            session_fatigue = read_session_fatigue(state)
        except Exception:
            session_fatigue = None
        return {
            "plan_locked": plan_locked,
            "retry_loop_streak": loop_streak,
            "last_change_delta": last_delta,
            "active_tasks": active_tasks,
            "session_fatigue": session_fatigue,
        }

    def overview(self) -> dict:
        rows, warnings = [], []
        for name in sorted(p.name for p in self.ws_root.iterdir() if p.name != "_supervisor")[:200]:
            try:
                wt, ctl, state = self._paths(name)
                cfg = read_json(self.st_root, state / "slot_config.json")
                vs = read_json(self.st_root, state / "verify_state.json")
                ensure_safe_ctl_path(self.st_root, state / "runner.lock")
                tower = self._slot_control_tower(name, state)
                rows.append({"slot": name, "branch": cfg.get("branch", ""), "worktree": str(wt),
                             "isolation": cfg.get("isolation", "host"),
                             "daemon_running": GlobalSupervisor._is_slot_lock_held(state),
                             "verify_status": "RECORDED_PASS" if vs.get("status") == "PASS" else vs.get("status", "UNVERIFIED"),
                             "verify_current": None,
                             **tower})
            except (OSError, ValueError) as exc:
                warnings.append({"slot": name, "error": str(exc)[:400]})
        policy = read_json(self.st_root, self.st_root / "_supervisor" / "host_policy.json")
        ensure_safe_ctl_path(self.st_root, self.st_root / "_supervisor" / "supervisor.lock")
        gemini_health = None
        try:
            from .gemini_health import inspect_gemini_health
            gemini_health = inspect_gemini_health(self.st_root)
        except Exception:
            gemini_health = None
        return {"version": __version__, "supervisor_running": GlobalSupervisor.is_supervisor_lock_held(self.st_root),
                "policy": policy.get("policy_mode", "unknown"), "workspaces_root": str(self.ws_root),
                "slots": rows, "jobs": self.jobs(), "warnings": warnings,
                "gemini_health": gemini_health,
                "client_activity": "not_observed", "browser_integration": "not_configured"}

    def slot_detail(self, slot: str) -> dict:
        wt, ctl, state = self._paths(slot)
        cfg = read_json(self.st_root, state / "slot_config.json")
        verification = read_json(self.st_root, state / "verify_state.json")
        tree_hash = FastTreeHasher().compute(wt)
        full_recipe = cfg.get("verify_cmd", "none")
        current = (verification.get("tree_hash") == tree_hash and verification.get("workspace") == str(wt)
                   and verification.get("verify_cmd") == full_recipe and verification.get("recipe_id") == "full"
                   and str(full_recipe).lower() not in {"", "none", "skip"})
        verification = dict(verification)
        verification["current"] = current
        verification["raw_status"] = verification.get("status", "UNVERIFIED")
        verification["status"] = verification["raw_status"]
        if verification["status"] == "PASS" and not current:
            verification["status"] = "STALE"
        try:
            evidence = read_bounded(self.ws_root, ctl / "VERIFY_STATUS.md", 128 * 1024).decode("utf-8", "replace")
        except FileNotFoundError:
            evidence = ""
        verification["evidence"] = redact_secrets(evidence[:16000])
        sub_root = wt.parent / "sub_worktrees"
        ensure_safe_ctl_path(self.ws_root, sub_root)
        subs = sorted(p.name for p in sub_root.iterdir() if p.is_dir())[:100] if sub_root.is_dir() else []
        return {"slot": slot, "worktree": str(wt), "branch": _git(wt, ["branch", "--show-current"]),
                "head": _git(wt, ["rev-parse", "HEAD"]), "tree_hash": tree_hash,
                "dirty_files": _git(wt, ["status", "--short", "--untracked-files=normal"]).splitlines(),
                "isolation": cfg.get("isolation", "host"),
                "recipes": {"full": full_recipe, "quick": cfg.get("quick_verify_cmd", "none")},
                "verification": verification, "review": self._feedback(ctl), "sub_worktrees": subs}

    def review(self, slot: str) -> dict:
        wt, ctl, _ = self._paths(slot)
        feedback = self._feedback(ctl)
        try:
            raw = read_bounded(self.ws_root, ctl / "REVIEW_DIFF.html").decode("utf-8")
        except FileNotFoundError:
            return {"ready": False, **feedback}
        match = re.search(r'<script\s+id="reviewPayload"\s+type="application/json">(.*?)</script>', raw, re.DOTALL)
        if not match:
            raise ValueError("INVALID_REVIEW: review snapshot has no data payload")
        data = json.loads(match.group(1))
        if not isinstance(data, dict) or not isinstance(data.get("files"), list):
            raise ValueError("INVALID_REVIEW: malformed review snapshot")
        head = _git(wt, ["rev-parse", "HEAD"])
        snapshot_head = data.get("head_commit_full") or data.get("head_commit", "")
        # Legacy offline snapshots used a 12-character SHA; only expand a matching current HEAD.
        if isinstance(snapshot_head, str) and len(snapshot_head) >= 12 and head.startswith(snapshot_head):
            snapshot_head = head
        tree_hash = FastTreeHasher().compute(wt)
        return {"ready": True, "current": data.get("tree_hash") == tree_hash and snapshot_head == head,
                "tree_hash": data.get("tree_hash"), "head_commit": snapshot_head,
                "base_commit": data.get("base_commit"), "generated_at": data.get("generated_at"),
                "files": data["files"], **feedback}

    def submit(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("INVALID_REQUEST: expected a JSON object")
        action = payload.get("action")
        if not isinstance(action, str):
            raise ValueError("INVALID_ACTION: action must be a string")
        slot = payload.get("slot", "")
        if action in SLOT_ACTIONS:
            if set(payload) - {"action", "slot"}:
                raise ValueError("INVALID_REQUEST: extra action parameters are not accepted")
            self._paths(slot)
            request = {"action": action}
            if action == "verify":
                request["recipe_id"] = "full"
            elif action == "render_review":
                request["include_worktree"] = True
            run = lambda: self.bridge.call_slot(slot, request, timeout=300)
        elif action == "save_review_feedback":
            self._paths(slot)
            request = {k: v for k, v in payload.items() if k != "slot"}
            if set(request) - {"action", "tree_hash", "head_commit", "feedback_revision", "decision", "comments"}:
                raise ValueError("INVALID_REQUEST: unknown feedback field")
            run = lambda: self.bridge.call_slot(slot, request, timeout=60)
        elif action == "slot_open":
            if set(payload) - {"action", "slot", "main_repo", "branch", "verify_recipe"}:
                raise ValueError("INVALID_REQUEST: extra provisioning parameters are not accepted")
            if not isinstance(slot, str) or not SLOT_RE.fullmatch(slot):
                raise ValueError("INVALID_SLOT: invalid slot name")
            repo, branch = payload.get("main_repo"), payload.get("branch")
            if not isinstance(repo, str) or not pathlib.Path(repo).expanduser().is_absolute():
                raise ValueError("INVALID_REPOSITORY: enter an absolute local repository path")
            if not isinstance(branch, str) or not branch or len(branch) > 160 or any(c in branch for c in "\n\r\0"):
                raise ValueError("INVALID_BRANCH: enter a Git branch name")
            presets = {"none": "none", "unittest": '"' + sys.executable + '" -m unittest discover -s . -p test_*.py',
                       "pytest": '"' + sys.executable + '" -m pytest -q', "npm": "npm test",
                       "go": "go test ./...", "cargo": "cargo test"}
            preset = payload.get("verify_recipe", "none")
            if not isinstance(preset, str) or preset not in presets:
                raise ValueError("INVALID_RECIPE: unknown verification preset")
            request = {"action": "slot_open", "slot": slot, "main_repo": str(pathlib.Path(repo).expanduser()),
                       "branch": branch, "verify": presets[preset], "skip_startup_verify": True,
                       "spawn_daemon": GlobalSupervisor.is_supervisor_lock_held(self.st_root)}
            run = lambda: self.bridge.call_supervisor(request, timeout=90)
        else:
            raise ValueError("INVALID_ACTION: action is not exposed by this dashboard")
        with self._lock:
            if self._closed:
                raise ValueError("SHUTTING_DOWN: dashboard is stopping")
            if any(j["status"] in {"queued", "running"} for j in self._jobs):
                raise ValueError("BUSY: another dashboard action is still running")
            job = {"id": secrets.token_hex(8), "action": action, "slot": slot, "status": "queued",
                   "created_at": time.strftime("%Y-%m-%d %H:%M:%S"), "finished_at": None, "rc": None, "output": ""}
            self._jobs.append(job)
            self._jobs = self._jobs[-24:]
            self._executor.submit(self._execute, job, run)
            return dict(job)

    def _execute(self, job: dict, run) -> None:
        with self._lock:
            job["status"] = "running"
        try:
            rc, output = run()
        except Exception as exc:
            rc, output = 1, type(exc).__name__ + ": " + str(exc)
        with self._lock:
            job.update(rc=rc, output=redact_secrets(str(output)[:16000]),
                       status="succeeded" if rc == 0 else "failed", finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], app: DashboardApp):
        if address[0] != "127.0.0.1":
            raise ValueError("Dashboard only binds to 127.0.0.1")
        self.app = app
        super().__init__(address, DashboardHandler)


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "PureGeminiDashboard"
    sys_version = ""

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, format: str, *args) -> None:
        # Request bodies, tokens and repository content never enter access logs.
        return

    @property
    def app(self) -> DashboardApp:
        return self.server.app

    def _send(self, status: int, data, content_type: str = "application/json; charset=utf-8") -> None:
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'nonce-" + self.app.nonce +
                         "'; style-src 'nonce-" + self.app.nonce + "'; connect-src 'self'; img-src 'self' data:; "
                         "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def _error(self, status: int, message: str) -> None:
        self._send(status, {"error": redact_secrets(message[:1000]), "code": message.split(":", 1)[0]})

    def _authorized(self, api: bool) -> bool:
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host") not in hosts:
            self._error(403, "INVALID_HOST: dashboard only accepts its local hostname")
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in {"http://" + host for host in hosts}:
            self._error(403, "INVALID_ORIGIN: cross-origin access is not accepted")
            return False
        supplied = self.headers.get("X-PG-Token", "")
        if api and (self.headers.get("Sec-Fetch-Site") == "cross-site" or not supplied.isascii() or
                    not hmac.compare_digest(supplied, self.app.token)):
            self._error(403, "AUTH_REQUIRED: open the local dashboard before calling its API")
            return False
        return True

    def do_GET(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if not self._authorized(path.startswith("/api/")):
            return
        try:
            if path in {"/", "/index.html"}:
                from .dashboard_ui import DASHBOARD_HTML
                html = DASHBOARD_HTML.replace("__CSRF_TOKEN__", self.app.token).replace("__CSP_NONCE__", self.app.nonce)
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/health":
                from .dashboard_ui import DASHBOARD_HTML
                healthy = bool(DASHBOARD_HTML) and self.app.ws_root.is_dir() and self.app.st_root.is_dir()
                self._send(200 if healthy else 503, {"ok": healthy,
                                 "service": "pure-gemini-dashboard", "version": __version__})
            elif path == "/api/overview":
                self._send(200, self.app.overview())
            elif path.startswith("/api/slots/"):
                parts = path.split("/")
                slot = urllib.parse.unquote(parts[3])
                if len(parts) == 4:
                    self._send(200, self.app.slot_detail(slot))
                elif len(parts) == 5 and parts[4] == "review":
                    self._send(200, self.app.review(slot))
                else:
                    self._error(404, "NOT_FOUND: no such dashboard endpoint")
            else:
                self._error(404, "NOT_FOUND: no such dashboard endpoint")
        except (OSError, ValueError) as exc:
            self._error(400, str(exc))

    def do_POST(self) -> None:
        if not self._authorized(True):
            return
        path = urllib.parse.urlsplit(self.path).path
        try:
            if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
                self._error(415, "INVALID_CONTENT_TYPE: send application/json with Content-Length")
                return
            length = int(self.headers.get("Content-Length", "-1"))
            if length < 0 or length > MAX_BODY:
                self._error(413, "REQUEST_TOO_LARGE: request body must be at most 256 KiB")
                return
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("INVALID_REQUEST: expected a JSON object")
            if path == "/api/actions":
                # Feedback has a separate route, and must not be smuggled into generic actions.
                if not isinstance(payload.get("action"), str) or payload.get("action") not in SLOT_ACTIONS | {"slot_open"}:
                    raise ValueError("INVALID_ACTION: action is not exposed by this dashboard")
            else:
                parts = path.split("/")
                if len(parts) != 5 or parts[:3] != ["", "api", "slots"] or parts[4] != "feedback":
                    self._error(404, "NOT_FOUND: no such dashboard endpoint")
                    return
                if "action" in payload or "slot" in payload:
                    raise ValueError("INVALID_REQUEST: feedback route sets action and slot")
                payload.update(action="save_review_feedback", slot=urllib.parse.unquote(parts[3]))
            self._send(202, {"job": self.app.submit(payload)})
        except (ValueError, OSError) as exc:
            self._error(409 if str(exc).startswith("BUSY:") else 400, str(exc))

    def do_OPTIONS(self) -> None:
        self._error(405, "METHOD_NOT_ALLOWED: cross-origin API access is not supported")


def main() -> None:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Pure-Gemini local dashboard")
    parser.add_argument("--port", type=int, default=18443)
    parser.add_argument("--workspaces-root", type=pathlib.Path, default=real_user_home() / "ag-workspaces")
    parser.add_argument("--state-root", type=pathlib.Path, default=real_user_home() / "ag-runner-state")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    app = DashboardApp(args.workspaces_root.expanduser(), args.state_root.expanduser())
    try:
        server = DashboardServer(("127.0.0.1", args.port), app)
    except OSError as exc:
        app.close()
        parser.exit(1, f"Dashboard could not bind 127.0.0.1:{args.port}: {exc}\n")

    def stop(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    print(f"Pure-Gemini dashboard: http://127.0.0.1:{args.port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.close()


if __name__ == "__main__":
    main()
