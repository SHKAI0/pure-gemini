"""
Zero-Dependency MCP (`stdio` JSON-RPC 2.0) Server & Lock-Aware Synchronous Harness Bridge (`ag_v4_lib/mcp_server.py`).

Unifies three interaction modalities over a single deterministic state & policy engine:
1. Native MCP Tool Calls (`pure_gemini_mcp.py` / `pure-gemini-mcp`) for Claude Code, Cursor, Antigravity, Windsurf, Codex.
2. One-Shot Synchronous CLI (`pure_gemini_v4.py call` / `pure_gemini_supervisor.py call`) for terminal agents.
3. File-System Mailbox (`ctl/requests/req_*.json` -> `ctl/responses/res_*.md`) for Connected-Folder sandboxes.
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import pathlib
import stat
import sys
import time
import typing
import uuid

from . import __version__
from .activity import ActivityError, operation_lease
from .git_ops import (
    ensure_safe_ctl_path,
    load_json_dict,
    receipt_matches_request,
    safe_ctl_write_json,
)
from .browser_artifacts import read_browser_screenshot
from .supervisor import GlobalSupervisor, redact_secrets

SUPPORTED_MCP_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_MCP_VERSION = "2024-11-05"


class HarnessBridge:
    """
    Lock-aware synchronous dispatcher for Supervisor and Slot operations.
    - If a background `GlobalSupervisor` daemon holds `supervisor.lock`, dispatches via `_supervisor/ctl/requests/`
      and reads the authoritative tamper-proof receipt from `state_root/_supervisor/receipts/`.
    - If no background daemon is running (serverless MCP / one-shot CLI mode), executes in-process under `supervisor.lock`
      while enforcing the exact same `host_policy.json` (`standard` vs `turbo`) and slot lock invariants.
    """

    def __init__(
        self,
        workspaces_root: pathlib.Path,
        state_root: pathlib.Path,
        default_slot: str = "",
        policy_mode: str | None = None,
    ) -> None:
        self.ws_root = workspaces_root.resolve()
        self.st_root = state_root.resolve()
        self.default_slot = default_slot.strip()
        self.policy_mode = policy_mode
        self.ws_root.mkdir(parents=True, exist_ok=True)
        self.st_root.mkdir(parents=True, exist_ok=True)

    def list_provisioned_slots(self) -> list[str]:
        if not self.ws_root.is_dir():
            return []
        return sorted(
            d.name
            for d in self.ws_root.iterdir()
            if d.is_dir() and d.name != "_supervisor" and (d / "worktree").exists()
        )

    def resolve_target_slot(self, explicit_slot: str = "") -> tuple[str, str]:
        chosen = (explicit_slot or self.default_slot).strip()
        if chosen:
            return chosen, ""
        slots = self.list_provisioned_slots()
        if len(slots) == 1:
            return slots[0], ""
        if not slots:
            return "", "NO_PROVISIONED_SLOTS: No workspace slot is open yet. Call `pg_slot_open` (or `slot_open`) first."
        return "", f"AMBIGUOUS_SLOT: Multiple workspace slots exist ({slots}); pass explicit `slot` name."

    def _dispatch_to_live_supervisor(self, payload: dict, timeout: float) -> tuple[int, str] | None:
        sup_ctl = self.ws_root / "_supervisor" / "ctl"
        req_dir = sup_ctl / "requests"
        health = payload == {"action": "desktop_health"}
        priv_rec_dir = self.st_root / "_supervisor" / ("health_receipts" if health else "receipts")
        ensure_safe_ctl_path(sup_ctl, req_dir)
        req_dir.mkdir(parents=True, exist_ok=True)
        priv_rec_dir.mkdir(parents=True, exist_ok=True)

        req_id = f"health_{uuid.uuid4().hex}" if health else f"bridge_{uuid.uuid4().hex[:12]}"
        req_obj = dict(payload)
        req_obj["request_id"] = req_id
        req_file = req_dir / (f"{req_id}.json" if health else f"req_{req_id}.json")
        priv_rec_file = priv_rec_dir / f"{req_id}.json"
        if health:
            safe_ctl_write_json(self.st_root, priv_rec_file, {"pending": True})
        try:
            safe_ctl_write_json(sup_ctl, req_file, req_obj, mode=0o644)
            return self._wait_for_live_receipt(req_obj, req_file, priv_rec_file, timeout)
        finally:
            if health:
                priv_rec_file.unlink(missing_ok=True)

    def _wait_for_live_receipt(self, req_obj, req_file, priv_rec_file, timeout):
        req_id = req_obj["request_id"]
        deadline = time.monotonic() + timeout
        t0 = time.monotonic()
        while time.monotonic() < deadline:
            if priv_rec_file.is_file():
                rec = load_json_dict(priv_rec_file, {})
                if "rc" in rec and "body" in rec:
                    if not receipt_matches_request(rec, req_obj):
                        return 1, f"RECEIPT_MISMATCH: Supervisor receipt does not match request `{req_id}`."
                    return int(rec["rc"]), redact_secrets(str(rec["body"]))
            if not GlobalSupervisor.is_supervisor_lock_held(self.st_root):
                time.sleep(0.04)
                if priv_rec_file.is_file():
                    rec = load_json_dict(priv_rec_file, {})
                    if "rc" in rec and "body" in rec:
                        if not receipt_matches_request(rec, req_obj):
                            return 1, f"RECEIPT_MISMATCH: Supervisor receipt does not match request `{req_id}`."
                        return int(rec["rc"]), redact_secrets(str(rec["body"]))
                if req_file.is_file():
                    req_file.unlink(missing_ok=True)
                    return None
                return 1, f"SUPERVISOR_EXITED: Background supervisor exited while processing `{req_id}`."
            time.sleep(0.015 if (time.monotonic() - t0) < 0.5 else 0.04)

        req_file.unlink(missing_ok=True)
        return 124, f"SUPERVISOR_DISPATCH_TIMEOUT: Timed out after {timeout}s waiting for background supervisor (`{req_id}`)."

    def call_supervisor(self, payload: dict, timeout: float = 240.0) -> tuple[int, str]:
        if payload.get("action") == "desktop_health":
            if payload != {"action": "desktop_health"}:
                return 1, "INVALID_ARGUMENTS: desktop_health accepts no arguments."
            if GlobalSupervisor.is_supervisor_lock_held(self.st_root):
                result = self._dispatch_to_live_supervisor(payload, timeout)
                if result is not None:
                    return result
            return 1, "SUPERVISOR_STOPPED: No running supervisor answered the health probe."
        try:
            with operation_lease(self.st_root, str(payload.get("action", "unknown"))):
                return self._call_admitted(payload, timeout)
        except ActivityError as exc:
            return 75, f"MAINTENANCE_BUSY: {exc}"

    def _call_admitted(self, payload: dict, timeout: float) -> tuple[int, str]:
        if GlobalSupervisor.is_supervisor_lock_held(self.st_root):
            routed = self._dispatch_to_live_supervisor(payload, timeout=timeout)
            if routed is not None:
                return routed

        eff_payload = dict(payload)
        if eff_payload.get("action") == "slot_open":
            if eff_payload.get("spawn_daemon"):
                return 1, "BACKGROUND_SUPERVISOR_REQUIRED: Start `pure-gemini-supervisor watch` before requesting a persistent slot daemon, or use spawn_daemon=false."
            eff_payload["spawn_daemon"] = False

        req_id = f"inproc_{uuid.uuid4().hex[:10]}"
        with contextlib.redirect_stdout(sys.stderr):
            try:
                sup = GlobalSupervisor(self.ws_root, self.st_root, policy_mode=self.policy_mode, quiet=True)
            except RuntimeError as exc:
                if "already running" in str(exc):
                    routed = self._dispatch_to_live_supervisor(payload, timeout=timeout)
                    if routed is not None:
                        return routed
                return 1, f"Supervisor lock error: {exc}"
            try:
                rc, out = sup.execute_supervisor_payload(req_id, eff_payload)
                sup.write_supervisor_handoff()
                return rc, redact_secrets(out)
            finally:
                sup.close()

    def call_slot(
        self,
        slot: str,
        slot_payload: dict,
        timeout: float = 240.0,
        verify_override: str = "",
        isolation_override: str = "",
        container_image_override: str = "",
    ) -> tuple[int, str]:
        slot_name, err = self.resolve_target_slot(slot)
        if err:
            return 1, err
        sup_req: dict[str, typing.Any] = {
            "action": "slot_dispatch",
            "slot": slot_name,
            "slot_payload": slot_payload,
            "timeout": timeout,
        }
        if verify_override:
            sup_req["verify"] = verify_override
        if isolation_override:
            sup_req["isolation"] = isolation_override
        if container_image_override:
            sup_req["container_image"] = container_image_override
        return self.call_supervisor(sup_req, timeout=timeout + 5.0)


def _slot_prop(desc: str = "Workspace slot name (optional if only one slot is open or `--slot` default is set).") -> dict:
    return {"type": "string", "description": desc}


MCP_TOOLS_SCHEMA: list[dict[str, typing.Any]] = [
    {
        'name': 'pg_health',
        'description': 'Check the actual runtime version and process with a bounded local round trip.',
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
    {
        'name': 'pg_browser',
        'description': 'Operate the persistent Pure-Gemini browser (default target="managed") or attach to an already-open personal browser with remote debugging enabled: target="chrome" for daily Google Chrome, target="chrome_beta" for Google Chrome Beta, or target="user_chrome" (auto). Pass optional session (e.g. "flow") to isolate concurrent tasks into separate --pin-tab tabs; close is forbidden on personal targets.',
        'inputSchema': {'type': 'object', 'properties': {
            'target': {'type': 'string', 'enum': ['managed', 'user_chrome', 'chrome', 'chrome_beta'], 'description': 'Browser target: "chrome" (daily Google Chrome), "chrome_beta" (Google Chrome Beta), "user_chrome" (auto), or "managed" (sandboxed profile).'},
            'session': {'type': 'string', 'pattern': r'^[A-Za-z0-9][A-Za-z0-9_-]{0,24}$', 'description': 'Optional isolated pinned-tab session name for personal Chrome targets (e.g. "flow", "docs").'},
            'visible': {'type': 'boolean', 'description': 'Request visible or headless mode (managed target only). Omit to retain the saved mode across restarts. A conflict preserves the running session and returns an error; never close it automatically.'},
            'steps': {'type': 'array', 'minItems': 1, 'maxItems': 8, 'items': {
                'type': 'object', 'properties': {
                    'action': {'type': 'string', 'enum': ['launch','open','snapshot','click','fill','press','scroll','back','forward','reload','title','url','screenshot','close','console','errors','network','wait','viewport','tabs','tab_new','tab_select','tab_close']},
                    'url': {'type': 'string'}, 'ref': {'type': 'string'}, 'text': {'type': 'string'},
                    'tab': {'type': 'string'},
                    'key': {'type': 'string'}, 'direction': {'type': 'string'}, 'pixels': {'type': 'integer'},
                    'selector': {'type': 'string', 'pattern': r'^(?:[A-Za-z][A-Za-z0-9-]{0,63}|[.#][A-Za-z_][A-Za-z0-9_-]{0,63})$'},
                    'load': {'type': 'string', 'enum': ['load','domcontentloaded','networkidle']},
                    'width': {'type': 'integer', 'minimum': 1, 'maximum': 4096},
                    'height': {'type': 'integer', 'minimum': 1, 'maximum': 4096},
                }, 'required': ['action'], 'additionalProperties': False,
            }},
        }, 'required': ['steps'], 'additionalProperties': False},
    },
    {
        "name": "pg_supervisor_ping",
        "description": "Check Pure-Gemini host capabilities (GitHub CLI auth, Headless Chrome, Docker/Podman container runtime, macOS Seatbelt).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "pg_slot_open",
        "description": "Provision or attach an isolated Git worktree slot under ~/ag-workspaces/<slot>/ without touching the user's main repo.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "main_repo": {"type": "string", "description": "Absolute or ~ path to the main Git repository."},
                "branch": {"type": "string", "description": "Feature branch name for the isolated worktree (default: feat/ag-v4)."},
                "slot": {"type": "string", "description": "Slot identifier (e.g. auth-refactor)."},
                "verify": {"type": "string", "description": "Full verification command (e.g. 'pytest -q' or 'npm test')."},
                "quick_verify": {"type": "string", "description": "Optional fast smoke test command."},
                "deps_cmd": {"type": "string", "description": "Optional hermetic dependency install command for clean-archive checkpoints."},
                "dev_cmd": {"type": "string", "description": "Optional default HTML path or localhost URL for UI probing."},
                "project_tasks": {"type": "object", "description": "Register prepare/build/dev argv once; execution later only accepts the task name. Subject to current dynamic recipe policy.", "properties": {k: {"type": "array", "minItems": 1, "maxItems": 64, "items": {"type": "string", "maxLength": 4096}} for k in ("prepare", "build", "dev")}, "additionalProperties": False},
                "isolation": {"type": "string", "enum": ["host", "docker"], "description": "Test execution isolation ('host' or network-disabled 'docker')."},
                "container_image": {"type": "string", "description": "Container image when isolation='docker' (default: python:3.12-slim)."},
                "skip_startup_verify": {"type": "boolean", "description": "Skip running initial full verification on slot creation."},
                "spawn_daemon": {"type": "boolean", "description": "Whether to spawn a persistent slot watcher daemon."},
            },
            "required": ["main_repo"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_slot_list",
        "description": "List all provisioned workspace slots and active background slot daemons.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "pg_slot_close",
        "description": "Stop a managed background watcher daemon for a workspace slot (worktree files are preserved).",
        "inputSchema": {
            "type": "object",
            "properties": {"slot": {"type": "string", "description": "Slot name to stop."}},
            "required": ["slot"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_slot_status",
        "description": "Read structured workspace slot status, verify state, dirty files, active rules/memory, and open review comments.",
        "inputSchema": {
            "type": "object",
            "properties": {"slot": _slot_prop()},
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_verify",
        "description": "Run the slot's registered deterministic verification recipe ('full' or 'quick') and refresh CODE_GRAPH.md + REVIEW_DIFF.html.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot": _slot_prop(),
                "recipe_id": {"type": "string", "enum": ["full", "quick"], "description": "Verification recipe tier (default: full)."},
                "sub_id": {"type": "string", "description": "Optional sub-worktree ID to verify instead of main slot worktree."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_test_target",
        "description": "Run targeted unit tests on specific relative files/directories with optional test-name filter.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot": _slot_prop(),
                "targets": {"type": "array", "items": {"type": "string"}, "description": "Relative test file or directory paths."},
                "runner": {"type": "string", "enum": ["auto", "pytest", "uv_pytest", "unittest", "node_test", "npm_test", "go_test", "cargo_test"]},
                "k_filter": {"type": "string", "description": "Optional test name pattern filter (-k / -run)."},
                "sub_id": {"type": "string", "description": "Optional sub-worktree ID."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_test_impact",
        "description": "Trace affected tests and run them in batches; fall back to the full recipe when dependency coverage is incomplete.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot": _slot_prop(),
                "changed_files": {"type": "array", "items": {"type": "string"}, "description": "Optional explicit changed relative paths (defaults to current git dirty files)."},
                "runner": {"type": "string", "enum": ["auto", "pytest", "uv_pytest", "unittest", "node_test", "npm_test", "go_test"]},
                "k_filter": {"type": "string", "description": "Optional test filter."},
                "dry_run": {"type": "boolean", "description": "If true, only list affected test files without executing them."},
                "sub_id": {"type": "string", "description": "Optional sub-worktree ID for both selection and execution."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_search_code",
        "description": "Hybrid SQLite FTS5 (BM25 symbol + trigram substring RRF) code search across Python, TS/JS, Go, Rust, etc.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot": _slot_prop(),
                "query": {"type": "string", "description": "Symbol name, camelCase/snake_case substring, or code query."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "description": "Max hits to return (default: 10)."},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_code_graph",
        "description": "Rebuild incremental AST & bidirectional import/blast-radius dependency graph (Python, TS/JS barrel re-exports, Go, Rust).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot": _slot_prop(),
                "focus_files": {"type": "array", "items": {"type": "string"}, "description": "Optional relative paths to inspect Imports & ImportedBy blast radius."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_diagnose",
        "description": "Run static syntax/type/lint diagnostics (Python AST, ruff, pyright, tsc, or custom diag_cmd).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot": _slot_prop(),
                "targets": {"type": "array", "items": {"type": "string"}, "description": "Optional relative file paths to check."},
                "sub_id": {"type": "string", "description": "Optional sub-worktree ID."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_probe_ui",
        "description": "Two-stage frontend verifier: static HTML/JS asset check + Headless Chromium viewport PNG screenshot & post-JS DOM/console capture.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot": _slot_prop(),
                "target": {"type": "string", "description": "Relative HTML file path or http://localhost:PORT URL."},
                "width": {"type": "integer", "description": "Viewport width in px (default: 1280)."},
                "height": {"type": "integer", "description": "Viewport height in px (default: 800)."},
                "wait_ms": {"type": "integer", "description": "Virtual time budget in ms (default: 1800)."},
                "sub_id": {"type": "string", "description": "Optional sub-worktree ID."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_memory",
        "description": "Persist or recall cross-slot repository engineering rules & pitfalls (stored in knowledge.db + .agents/rules).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot": _slot_prop(),
                "op": {"type": "string", "enum": ["remember", "recall"], "description": "'remember' saves a rule; 'recall' queries matching rules."},
                "key_id": {"type": "string", "description": "Stable identifier when op='remember'."},
                "title": {"type": "string", "description": "Short rule title when op='remember'."},
                "rule_text": {"type": "string", "description": "Engineering rule/pitfall details when op='remember'."},
                "file_globs": {"type": "string", "description": "Comma-separated file globs (e.g. 'src/auth/*.py', default '*')."},
                "query": {"type": "string", "description": "Search query when op='recall'."},
            },
            "required": ["op"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_sub_worktree",
        "description": "Manage isolated module sub-worktrees with in-memory `git merge-tree --write-tree` 3-way conflict preflight.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot": _slot_prop(),
                "sub_action": {"type": "string", "enum": ["list", "create", "preflight", "merge", "remove"]},
                "sub_id": {"type": "string", "description": "Sub-worktree identifier (required except for 'list')."},
                "msg": {"type": "string", "description": "Merge commit message when sub_action='merge'."},
                "cleanup": {"type": "boolean", "description": "Remove sub-worktree after clean merge (default: true)."},
            },
            "required": ["sub_action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_review",
        "description": "Manage interactive line-level code review workbench (REVIEW_DIFF.html), cloud blind-review DIFF_BUNDLE.md, or resolve must_fix comments.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot": _slot_prop(),
                "op": {"type": "string", "enum": ["render", "export_bundle", "resolve"]},
                "comment_ids": {
                    "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
                    "description": "Comment IDs to mark resolved (or 'all') when op='resolve'.",
                },
                "note": {"type": "string", "description": "Resolution note when op='resolve'."},
                "include_worktree": {"type": "boolean", "description": "Include uncommitted edits when rendering diff (default: true)."},
            },
            "required": ["op"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_epoch",
        "description": "Mark a safe working-tree epoch or rollback uncommitted edits with automatic .tar backup.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot": _slot_prop(),
                "op": {"type": "string", "enum": ["mark", "rollback"]},
            },
            "required": ["op"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_checkpoint",
        "description": "Deterministic commit gatekeeper: blocks on open must_fix review comments, strips cache files, commits, re-verifies a clean symlink-free `git archive` snapshot, and auto-rolls back HEAD if clean verification fails.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot": _slot_prop(),
                "msg": {"type": "string", "description": "Concise commit summary message."},
            },
            "required": ["msg"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_github",
        "description": "Execute guardrail-protected GitHub operations (auth status, private-only repo creation, hookless push, draft PR) using host credentials.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["status", "create_private", "push", "pr_create"]},
                "repo_path": {"type": "string", "description": "Local repository/worktree path (required except for 'status')."},
                "name": {"type": "string", "description": "Repository name for create_private."},
                "description": {"type": "string", "description": "Repository description for create_private."},
                "remote": {"type": "string", "description": "Named Git remote for push (default: origin)."},
                "branch": {"type": "string", "description": "Branch name for push (default: HEAD)."},
                "tags": {"type": "boolean", "description": "Push tags alongside branch."},
                "title": {"type": "string", "description": "PR title for pr_create."},
                "body": {"type": "string", "description": "PR body for pr_create."},
                "base": {"type": "string", "description": "Base branch for pr_create."},
                "draft": {"type": "boolean", "description": "Create PR as draft (default: true)."},
            },
            "required": ["op"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pg_host_exec",
        "description": "Execute a pinned system developer binary (`shell=False`, guardrail-checked against destructive flags/paths) inside a project directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {"type": "string", "description": "Working directory inside user workspace."},
                "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1, "description": "Command argv list (e.g. ['git', 'status', '-s'])."},
                "timeout": {"type": "number", "description": "Timeout in seconds (default: 120)."},
            },
            "required": ["cwd", "argv"],
            "additionalProperties": False,
        },
    },
]

MCP_TOOLS_SCHEMA.extend([
    {'name': 'pg_project_task', 'description': 'Start, inspect, read bounded logs or stop a registered prepare/build/dev task in its slot worktree. Start currently requires POSIX host isolation.',
     'inputSchema': {'type': 'object', 'properties': {'slot': _slot_prop(), 'op': {'type': 'string', 'enum': ['start','status','logs','stop','wait']}, 'name': {'type': 'string', 'enum': ['prepare','build','dev']}, 'run_id': {'type': 'string', 'description': 'Exact run identity returned by start/status; required for wait.'}, 'wait_seconds': {'type': 'number', 'minimum': 0, 'maximum': 20}}, 'required': ['op'], 'additionalProperties': False}},
    {'name': 'pg_task_status', 'description': 'Read continuation state, interruptions, verification and receipt metadata. Does not retry commands.',
     'inputSchema': {'type': 'object', 'properties': {'slot': _slot_prop()}, 'additionalProperties': False}},
    {'name': 'pg_connection_probe', 'description': 'Respond to or confirm the one-time connection test created by the local helper. Success proves a transport roundtrip, not caller identity.',
     'inputSchema': {'type': 'object', 'properties': {'op': {'type': 'string', 'enum': ['respond','confirm']}, 'probe_id': {'type': 'string'}, 'challenge': {'type': 'string'}, 'response_nonce': {'type': 'string'}}, 'required': ['op','probe_id'], 'additionalProperties': False}},
    {'name': 'pg_plan_mode', 'description': 'Inspect or toggle kernel-level Read-Only Discussion Lock (Plan Mode: macOS chflags uchg, browser write gate, daemon exemption, pre-unlock snapshot, optional timed unlock ttl_minutes). Unlocking from AI/MCP requires human confirmation via one-time desktop notification unlock_code.',
     'inputSchema': {'type': 'object', 'properties': {'op': {'type': 'string', 'enum': ['status', 'lock', 'unlock']}, 'project': {'type': 'string'}, 'reason': {'type': 'string'}, 'ttl_minutes': {'type': 'integer', 'minimum': 0, 'maximum': 480}, 'include_daemons': {'type': 'boolean'}, 'unlock_code': {'type': 'string', 'description': 'One-time 6-digit confirmation code (PG-XXXXXX) provided by the human from macOS notification.'}}, 'required': ['op'], 'additionalProperties': False}},
    {'name': 'pg_undo_turn', 'description': 'Create a manual pre-edit snapshot, preview or restore a Git slot or non-Git folder back to its pre-unlock/baseline snapshot, or run compact handoff.',
     'inputSchema': {'type': 'object', 'properties': {'op': {'type': 'string', 'enum': ['snapshot', 'preview', 'undo', 'handoff']}, 'project': {'type': 'string'}, 'preview': {'type': 'boolean', 'description': 'If true with op=undo, returns read-only list of affected files without reverting.'}}, 'required': ['op'], 'additionalProperties': False}},
    {'name': 'pg_ledger', 'description': 'Read or update the cross-window per-project task blackboard (SESSION_LEDGER.md) with progress, Grill-Me execution contract (approved_goal/approved_files/non_goals), pending decisions, pitfalls, and browser session bindings.',
     'inputSchema': {'type': 'object', 'properties': {'op': {'type': 'string', 'enum': ['read', 'update', 'list_projects']}, 'project': {'type': 'string'}, 'goal': {'type': 'string'}, 'current_step': {'type': 'string'}, 'completed': {'type': 'array', 'items': {'type': 'string'}}, 'pending_decisions': {'type': 'array', 'items': {'type': 'string'}}, 'pitfalls': {'type': 'array', 'items': {'type': 'string'}}, 'browser_channel': {'type': 'string'}, 'browser_session': {'type': 'string'}, 'last_action': {'type': 'string'}, 'approved_goal': {'type': 'string'}, 'approved_files': {'type': 'array', 'items': {'type': 'string'}}, 'non_goals': {'type': 'array', 'items': {'type': 'string'}}, 'done_criteria': {'type': 'array', 'items': {'type': 'string'}}}, 'required': ['op'], 'additionalProperties': False}},
    {'name': 'pg_folder_adopt', 'description': 'Adopt a non-Git folder inside ~/ag-workspaces in-place, APFS-clone an external folder into ~/ag-workspaces, or sync an imported clone back to its origin.',
     'inputSchema': {'type': 'object', 'properties': {'op': {'type': 'string', 'enum': ['adopt', 'sync_back']}, 'folder': {'type': 'string'}, 'project': {'type': 'string'}, 'dry_run': {'type': 'boolean'}}, 'required': ['op'], 'additionalProperties': False}},
    {'name': 'pg_secrets', 'description': 'List key names (never plaintext values) or delete keys in the local 0o600 Secret Vault.',
     'inputSchema': {'type': 'object', 'properties': {'op': {'type': 'string', 'enum': ['list', 'delete']}, 'scope': {'type': 'string'}, 'key': {'type': 'string'}}, 'required': ['op'], 'additionalProperties': False}},
    {'name': 'pg_blind_review', 'description': 'Run zero-disconnect independent local read-only blind review on a slot diff (security/hygiene/scope-drift + optional read-only CLI), writing ctl/BLIND_REVIEW.md and optionally ctl/REVIEW_FEEDBACK.json.',
     'inputSchema': {'type': 'object', 'properties': {'slot': _slot_prop(), 'write_feedback': {'type': 'boolean'}, 'reviewer_cli': {'type': 'string', 'enum': ['deterministic', 'codex', 'claude']}}, 'additionalProperties': False}},
    {'name': 'pg_detect_recipes', 'description': 'Safely inspect a local repository manifest (read-only) to detect suggested verify and quick_verify recipes.',
     'inputSchema': {'type': 'object', 'properties': {'repo_path': {'type': 'string'}}, 'required': ['repo_path'], 'additionalProperties': False}},
    {'name': 'pg_read_relay', 'description': 'Controlled read-only relay for explicitly human-allowlisted directories (default OFF). Supports status, list, redacted read_text (<=256KiB), and one-way safe-extension stage (.zip/.md/.txt/.png/.jpg/.webp/.pdf/.csv) into ~/ag-workspaces/_shared/. Always blocks state_root, .db/.sqlite/.plist, and credential files.',
     'inputSchema': {'type': 'object', 'properties': {'op': {'type': 'string', 'enum': ['status', 'list', 'read_text', 'stage']}, 'path': {'type': 'string'}, 'offset_bytes': {'type': 'integer', 'minimum': 0}, 'tail_lines': {'type': 'integer', 'minimum': 0, 'maximum': 2000}}, 'required': ['op'], 'additionalProperties': False}},
])


class MCPStdioServer:
    """
    Pure-Python stdlib Model Context Protocol (MCP) JSON-RPC 2.0 server over `stdio`.
    Auto-detects both newline-delimited JSON-RPC (MCP 2024-11-05 / 2025-03-26+) and `Content-Length` framed streams.
    """

    def __init__(self, bridge: HarnessBridge) -> None:
        self.bridge = bridge
        self.client_info: dict = {}
        self.protocol_version = DEFAULT_MCP_VERSION

    def _browser_request(self, args, action):
        if set(args) - {"steps", "visible", "target", "session"}:
            return 1, "INVALID_ARGUMENTS: unknown browser parameter."
        return self.bridge.call_supervisor({"action": action, **args}, timeout=180)

    def _browser_content(self, args):
        rc, raw = self._browser_request(args, "browser_mcp")
        try:
            result = json.loads(raw)
            if (not isinstance(result, dict) or not isinstance(result.get("text"), str)
                    or not isinstance(result.get("screenshots"), list)):
                raise ValueError
        except (ValueError, RecursionError):
            return rc or 1, [{"type": "text", "text": raw if rc else "Invalid browser response."}]
        content = [{"type": "text", "text": result["text"]}]
        try:
            if len(result["screenshots"]) > 8:
                raise ValueError
            # Reserve room for the text and envelope; count actual base64 output.
            budget = (10 << 20) - (128 << 10)
            for name in result["screenshots"]:
                data = read_browser_screenshot(self.bridge.st_root, name, budget // 4 * 3)
                image = base64.b64encode(data).decode("ascii")
                content.append({"type": "image", "mimeType": "image/png", "data": image})
                budget -= len(image)
        except (ValueError, OSError, RuntimeError):
            content[0]["text"] += "\nScreenshot delivery failed its PNG, private-file or size checks."
            return rc or 1, content[:1]
        return rc, content

    def execute_tool(self, name: str, args: dict[str, typing.Any]) -> tuple[int, str]:
        slot = str(args.get("slot", "")).strip()

        if name == 'pg_health':
            if args:
                return 1, 'INVALID_ARGUMENTS: pg_health accepts no arguments.'
            return self.bridge.call_supervisor({'action': 'desktop_health'}, timeout=10)

        if name == 'pg_browser':
            return self._browser_request(args, "browser")

        if name == 'pg_connection_probe':
            if set(args) - {'op', 'probe_id', 'challenge', 'response_nonce'}:
                return 1, 'INVALID_ARGUMENTS: unknown connection probe field.'
            return self.bridge.call_supervisor({'action': 'connection_probe', **args}, timeout=30)

        if name == 'pg_project_task':
            if set(args) - {'slot', 'op', 'name', 'run_id', 'wait_seconds'}:
                return 1, 'INVALID_ARGUMENTS: project tasks accept only a registered name and operation.'
            return self.bridge.call_slot(slot, {'action': 'project_task', **{k: v for k, v in args.items() if k != 'slot'}}, timeout=30)

        if name == 'pg_task_status':
            if set(args) - {'slot'}:
                return 1, 'INVALID_ARGUMENTS: task status accepts only slot.'
            return self.bridge.call_slot(slot, {'action': 'task_status'}, timeout=30)

        if name == "pg_supervisor_ping":
            return self.bridge.call_supervisor({"action": "ping"}, timeout=30.0)

        if name == "pg_slot_open":
            sup_p: dict[str, typing.Any] = {"action": "slot_open"}
            for k in (
                "main_repo", "branch", "slot", "verify", "quick_verify",
                "deps_cmd", "dev_cmd", "isolation", "container_image",
                "skip_startup_verify", "spawn_daemon", "project_tasks",
            ):
                if k in args and args[k] is not None:
                    sup_p[k] = args[k]
            return self.bridge.call_supervisor(sup_p, timeout=300.0)

        if name == "pg_slot_list":
            return self.bridge.call_supervisor({"action": "slot_list"}, timeout=30.0)

        if name == "pg_slot_close":
            return self.bridge.call_supervisor({"action": "slot_close", "slot": slot}, timeout=30.0)

        if name == "pg_slot_status":
            return self.bridge.call_slot(slot, {"action": "status"}, timeout=60.0)

        if name == "pg_verify":
            rid = str(args.get("recipe_id", "full")).strip() or "full"
            return self.bridge.call_slot(
                slot,
                {"action": "verify", "recipe_id": rid, "sub_id": str(args.get("sub_id", ""))},
                timeout=300.0,
            )

        if name == "pg_test_target":
            return self.bridge.call_slot(
                slot,
                {
                    "action": "test_target",
                    "targets": args.get("targets") or [],
                    "runner": args.get("runner", "auto"),
                    "k_filter": args.get("k_filter", ""),
                    "sub_id": args.get("sub_id", ""),
                },
                timeout=300.0,
            )

        if name == "pg_test_impact":
            return self.bridge.call_slot(
                slot,
                {
                    "action": "test_impact",
                    "changed_files": args.get("changed_files") or [],
                    "runner": args.get("runner", "auto"),
                    "k_filter": args.get("k_filter", ""),
                    "dry_run": bool(args.get("dry_run", False)),
                    "sub_id": args.get("sub_id", ""),
                },
                timeout=300.0,
            )

        if name == "pg_search_code":
            return self.bridge.call_slot(
                slot,
                {
                    "action": "search_code",
                    "query": str(args.get("query", "")),
                    "limit": int(args.get("limit", 10)),
                },
                timeout=60.0,
            )

        if name == "pg_code_graph":
            return self.bridge.call_slot(
                slot,
                {"action": "graph", "focus_files": args.get("focus_files") or []},
                timeout=90.0,
            )

        if name == "pg_diagnose":
            return self.bridge.call_slot(
                slot,
                {
                    "action": "diagnose",
                    "targets": args.get("targets") or [],
                    "sub_id": str(args.get("sub_id", "")),
                },
                timeout=120.0,
            )

        if name == "pg_probe_ui":
            sp: dict[str, typing.Any] = {"action": "probe_ui"}
            for k in ("target", "width", "height", "wait_ms", "sub_id"):
                if k in args and args[k] is not None:
                    sp[k] = args[k]
            return self.bridge.call_slot(slot, sp, timeout=90.0)

        if name == "pg_memory":
            op = str(args.get("op", "")).strip()
            if op == "remember":
                return self.bridge.call_slot(
                    slot,
                    {
                        "action": "remember",
                        "key_id": args.get("key_id", ""),
                        "title": args.get("title", ""),
                        "rule_text": args.get("rule_text", ""),
                        "file_globs": args.get("file_globs", "*"),
                    },
                    timeout=30.0,
                )
            if op == "recall":
                return self.bridge.call_slot(
                    slot,
                    {"action": "recall", "query": args.get("query", "")},
                    timeout=30.0,
                )
            return 1, f"Unsupported `pg_memory` op `{op}` (expected 'remember' or 'recall')."

        if name == "pg_sub_worktree":
            return self.bridge.call_slot(
                slot,
                {
                    "action": "sub_worktree",
                    "sub_action": args.get("sub_action", "list"),
                    "sub_id": args.get("sub_id", ""),
                    "msg": args.get("msg", ""),
                    "cleanup": args.get("cleanup", True),
                },
                timeout=120.0,
            )

        if name == "pg_review":
            op = str(args.get("op", "")).strip()
            if op == "render":
                return self.bridge.call_slot(
                    slot,
                    {"action": "render_review", "include_worktree": args.get("include_worktree", True)},
                    timeout=60.0,
                )
            if op == "export_bundle":
                return self.bridge.call_slot(
                    slot,
                    {"action": "export_review_bundle", "include_uncommitted": args.get("include_worktree", True)},
                    timeout=60.0,
                )
            if op == "resolve":
                return self.bridge.call_slot(
                    slot,
                    {
                        "action": "resolve_feedback",
                        "comment_ids": args.get("comment_ids", "all"),
                        "note": args.get("note", ""),
                    },
                    timeout=30.0,
                )
            return 1, f"Unsupported `pg_review` op `{op}`."

        if name == "pg_epoch":
            op = str(args.get("op", "")).strip()
            act = "mark_epoch" if op == "mark" else ("rollback_epoch" if op == "rollback" else "")
            if not act:
                return 1, f"Unsupported `pg_epoch` op `{op}`."
            return self.bridge.call_slot(slot, {"action": act}, timeout=90.0)

        if name == "pg_checkpoint":
            return self.bridge.call_slot(
                slot,
                {"action": "checkpoint", "msg": str(args.get("msg", "batch update"))},
                timeout=360.0,
            )

        if name == "pg_github":
            op = str(args.get("op", "")).strip()
            if op == "status":
                return self.bridge.call_supervisor({"action": "gh_status"}, timeout=30.0)
            if op == "create_private":
                return self.bridge.call_supervisor(
                    {
                        "action": "gh_create_private",
                        "repo_path": args.get("repo_path", ""),
                        "name": args.get("name", ""),
                        "description": args.get("description", ""),
                        "push_tags": bool(args.get("tags", True)),
                    },
                    timeout=120.0,
                )
            if op == "push":
                return self.bridge.call_supervisor(
                    {
                        "action": "gh_push",
                        "repo_path": args.get("repo_path", ""),
                        "remote": args.get("remote", "origin"),
                        "branch": args.get("branch", "HEAD"),
                        "tags": bool(args.get("tags", False)),
                    },
                    timeout=120.0,
                )
            if op == "pr_create":
                return self.bridge.call_supervisor(
                    {
                        "action": "gh_pr_create",
                        "repo_path": args.get("repo_path", ""),
                        "title": args.get("title", ""),
                        "body": args.get("body", ""),
                        "base": args.get("base", ""),
                        "draft": bool(args.get("draft", True)),
                    },
                    timeout=90.0,
                )
            return 1, f"Unsupported `pg_github` op `{op}`."

        if name == "pg_host_exec":
            return self.bridge.call_supervisor(
                {
                    "action": "host_exec",
                    "cwd": args.get("cwd", ""),
                    "argv": args.get("argv") or [],
                    "timeout": float(args.get("timeout") or 120.0),
                },
                timeout=float(args.get("timeout") or 120.0) + 10.0,
            )

        if name == "pg_plan_mode":
            op = str(args.get("op", "status")).strip()
            act_map = {"status": "plan_status", "lock": "plan_lock", "unlock": "plan_unlock"}
            sup_act = act_map.get(op)
            if not sup_act:
                return 1, f"Unsupported `pg_plan_mode` op `{op}`."
            return self.bridge.call_supervisor(
                {
                    "action": sup_act,
                    "project": str(args.get("project") or ""),
                    "reason": str(args.get("reason") or ""),
                    "ttl_minutes": int(args.get("ttl_minutes") or 0),
                    "include_daemons": bool(args.get("include_daemons", False)),
                    "unlock_code": str(args.get("unlock_code") or ""),
                },
                timeout=60.0,
            )

        if name == "pg_undo_turn":
            op = str(args.get("op", "")).strip()
            if op == "handoff":
                return self.bridge.call_supervisor(
                    {"action": "compact_handoff", "project": str(args.get("project") or "")},
                    timeout=90.0,
                )
            sup_act = "snapshot_create" if op == "snapshot" else ("undo_turn" if op in {"undo", "preview"} else "")
            if not sup_act:
                return 1, f"Unsupported `pg_undo_turn` op `{op}`."
            return self.bridge.call_supervisor(
                {
                    "action": sup_act,
                    "project": str(args.get("project") or ""),
                    "preview": bool(args.get("preview", op == "preview")),
                },
                timeout=90.0,
            )

        if name == "pg_ledger":
            op = str(args.get("op", "read")).strip()
            if op == "read":
                return self.bridge.call_supervisor({"action": "ledger_read"}, timeout=30.0)
            if op == "list_projects":
                return self.bridge.call_supervisor({"action": "project_list"}, timeout=30.0)
            if op == "update":
                sup_p: dict[str, typing.Any] = {"action": "ledger_update"}
                for k in (
                    "project", "goal", "current_step", "completed", "pending_decisions",
                    "pitfalls", "browser_channel", "browser_session", "last_action",
                    "approved_goal", "approved_files", "non_goals", "done_criteria",
                ):
                    if k in args and args[k] is not None:
                        sup_p[k] = args[k]
                return self.bridge.call_supervisor(sup_p, timeout=30.0)
            return 1, f"Unsupported `pg_ledger` op `{op}`."

        if name == "pg_read_relay":
            op = str(args.get("op") or "status").strip().lower()
            sup_p: dict[str, typing.Any] = {
                "action": "read_relay",
                "op": op,
                "path": str(args.get("path") or ""),
            }
            if "offset_bytes" in args and args["offset_bytes"] is not None:
                sup_p["offset_bytes"] = int(args["offset_bytes"])
            if "tail_lines" in args and args["tail_lines"] is not None:
                sup_p["tail_lines"] = int(args["tail_lines"])
            return self.bridge.call_supervisor(sup_p, timeout=60.0)

        if name == "pg_blind_review":
            return self.bridge.call_slot(
                slot,
                {
                    "action": "blind_review",
                    "write_feedback": bool(args.get("write_feedback", False)),
                    "reviewer_cli": str(args.get("reviewer_cli") or "deterministic"),
                },
                timeout=120.0,
            )

        if name == "pg_detect_recipes":
            return self.bridge.call_supervisor(
                {"action": "detect_recipes", "repo_path": str(args.get("repo_path") or "")},
                timeout=30.0,
            )

        if name == "pg_folder_adopt":
            op = str(args.get("op", "")).strip()
            if op == "adopt":
                return self.bridge.call_supervisor({"action": "folder_adopt", "folder": str(args.get("folder") or "")}, timeout=90.0)
            if op == "sync_back":
                return self.bridge.call_supervisor(
                    {"action": "folder_sync_back", "project": str(args.get("project") or ""), "dry_run": bool(args.get("dry_run", False))},
                    timeout=90.0,
                )
            return 1, f"Unsupported `pg_folder_adopt` op `{op}`."

        if name == "pg_secrets":
            op = str(args.get("op", "list")).strip()
            if op == "list":
                return self.bridge.call_supervisor({"action": "secret_list", "scope": str(args.get("scope") or "")}, timeout=30.0)
            if op == "delete":
                return self.bridge.call_supervisor(
                    {"action": "secret_delete", "scope": str(args.get("scope") or "global"), "key": str(args.get("key") or "")},
                    timeout=30.0,
                )
            return 1, f"Unsupported `pg_secrets` op `{op}`."

        raise KeyError(f"Unknown tool `{name}`")

    def list_resources(self) -> list[dict[str, str]]:
        res: list[dict[str, str]] = []
        sup_handoff = self.bridge.ws_root / "_supervisor" / "ctl" / "HANDOFF.md"
        if sup_handoff.is_file():
            res.append(
                {
                    "uri": "pure-gemini://supervisor/handoff",
                    "name": "Supervisor Handoff & Capabilities",
                    "mimeType": "text/markdown",
                }
            )
        sup_ledger = self.bridge.ws_root / "_supervisor" / "ctl" / "SESSION_LEDGER.md"
        if sup_ledger.is_file():
            res.append(
                {
                    "uri": "pure-gemini://supervisor/ledger",
                    "name": "Multi-Window Per-Project Session Ledger",
                    "mimeType": "text/markdown",
                }
            )
        for s in self.bridge.list_provisioned_slots():
            ctl_d = self.bridge.ws_root / s / "ctl"
            for doc_key, fname, title in (
                ("handoff", "HANDOFF.md", f"[{s}] Session Handoff"),
                ("code_graph", "CODE_GRAPH.md", f"[{s}] AST & Dependency Blast Graph"),
                ("verify_status", "VERIFY_STATUS.md", f"[{s}] Latest Verification Status"),
                ("walkthrough", "WALKTHROUGH.md", f"[{s}] Delivery Walkthrough"),
            ):
                if (ctl_d / fname).is_file():
                    res.append(
                        {
                            "uri": f"pure-gemini://slot/{s}/{doc_key}",
                            "name": title,
                            "mimeType": "text/markdown",
                        }
                    )
        return res

    def _read_resource_file(self, path: pathlib.Path) -> str:
        safe_path = ensure_safe_ctl_path(self.bridge.ws_root, path)
        fd = os.open(safe_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Resource is not a regular file.")
            ensure_safe_ctl_path(self.bridge.ws_root, path)
            limit = 1024 * 1024
            data = stream.read(limit + 1)
        suffix = "\n[Resource truncated at 1 MiB]\n" if len(data) > limit else ""
        return data[:limit].decode("utf-8", errors="replace") + suffix

    def read_resource(self, uri: str) -> str:
        if uri == "pure-gemini://supervisor/handoff":
            p = self.bridge.ws_root / "_supervisor" / "ctl" / "HANDOFF.md"
            if p.is_file():
                return self._read_resource_file(p)
            raise FileNotFoundError(uri)
        if uri == "pure-gemini://supervisor/ledger":
            p = self.bridge.ws_root / "_supervisor" / "ctl" / "SESSION_LEDGER.md"
            if p.is_file():
                return self._read_resource_file(p)
            raise FileNotFoundError(uri)

        prefix = "pure-gemini://slot/"
        if uri.startswith(prefix):
            rest = uri[len(prefix):]
            parts = rest.split("/", 1)
            if len(parts) == 2:
                slot_name, doc_key = parts
                if slot_name in self.bridge.list_provisioned_slots():
                    fmap = {
                        "handoff": "HANDOFF.md",
                        "code_graph": "CODE_GRAPH.md",
                        "verify_status": "VERIFY_STATUS.md",
                        "walkthrough": "WALKTHROUGH.md",
                    }
                    fname = fmap.get(doc_key)
                    if fname:
                        fp = self.bridge.ws_root / slot_name / "ctl" / fname
                        if fp.is_file():
                            return self._read_resource_file(fp)
        raise FileNotFoundError(uri)

    def handle_rpc_object(self, req: dict[str, typing.Any]) -> dict[str, typing.Any] | None:
        if not isinstance(req, dict) or req.get("jsonrpc") != "2.0":
            return {
                "jsonrpc": "2.0",
                "id": req.get("id") if isinstance(req, dict) else None,
                "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request."},
            }

        is_notification = "id" not in req
        req_id = req.get("id")
        method = str(req.get("method", ""))
        params = req.get("params") if isinstance(req.get("params"), dict) else {}

        if is_notification:
            return None

        if method == "initialize":
            client_ver = str(params.get("protocolVersion", ""))
            negotiated = client_ver if client_ver in SUPPORTED_MCP_VERSIONS else DEFAULT_MCP_VERSION
            client = params.get("clientInfo")
            self.client_info = {key: redact_secrets(client[key][:256])[:80] for key in ("name", "version")
                                if isinstance(client, dict) and isinstance(client.get(key), str)}
            self.protocol_version = negotiated
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {
                        "name": "pure-gemini",
                        "version": __version__,
                    },
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS_SCHEMA}}

        if method == "tools/call":
            t_name = str(params.get("name", "")).strip()
            t_args = params.get("arguments")
            if t_args is None:
                t_args = {}
            if not t_name or not isinstance(t_args, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "`tools/call` requires `name` and object `arguments`."},
                }
            try:
                if t_name == "pg_browser":
                    rc, content = self._browser_content(t_args)
                else:
                    rc, text_out = self.execute_tool(t_name, t_args)
                    content = [{"type": "text", "text": text_out}]
                if self.client_info:
                    from .desktop_state import record_client_event
                    try:
                        record_client_event(self.bridge.st_root, self.client_info, self.protocol_version, t_name, rc)
                    except (OSError, ValueError):
                        pass  # A diagnostic record must not turn a completed action into a retry.
            except KeyError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": str(exc)},
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"INTERNAL_TOOL_ERROR: {exc}"}],
                        "isError": True,
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": content,
                    "isError": (rc != 0),
                },
            }

        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": self.list_resources()}}

        if method == "resources/read":
            uri = str(params.get("uri", "")).strip()
            try:
                txt = self.read_resource(uri)
            except (OSError, ValueError):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Resource unavailable or unsafe: `{uri}`"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "contents": [{"uri": uri, "mimeType": "text/markdown", "text": txt}],
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: `{method}`"},
        }

    @staticmethod
    def read_wire_message(in_stream: typing.BinaryIO) -> tuple[typing.Any, str] | None:
        while True:
            first_line = in_stream.readline()
            if not first_line:
                return None
            stripped = first_line.strip()
            if not stripped:
                continue
            if stripped.lower().startswith(b"content-length:"):
                content_len = int(stripped.split(b":", 1)[1].strip())
                while True:
                    hdr = in_stream.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                body = b""
                while len(body) < content_len:
                    chunk = in_stream.read(content_len - len(body))
                    if not chunk:
                        break
                    body += chunk
                return json.loads(body.decode("utf-8-sig")), "content-length"

            return json.loads(stripped.decode("utf-8-sig")), "line"

    @staticmethod
    def write_wire_message(out_stream: typing.BinaryIO, payload: typing.Any, framing: str) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if framing == "content-length":
            out_stream.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
        else:
            out_stream.write(raw + b"\n")
        out_stream.flush()

    def serve_stdio(
        self,
        in_stream: typing.BinaryIO | None = None,
        out_stream: typing.BinaryIO | None = None,
    ) -> None:
        inp = in_stream if in_stream is not None else sys.stdin.buffer
        out = out_stream if out_stream is not None else sys.stdout.buffer
        framing = "line"
        while True:
            try:
                read_res = self.read_wire_message(inp)
            except (json.JSONDecodeError, ValueError) as exc:
                self.write_wire_message(
                    out,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                    framing,
                )
                continue
            if read_res is None:
                break
            msg, framing = read_res
            if isinstance(msg, list):
                batch_out = []
                for item in msg:
                    resp = self.handle_rpc_object(item)
                    if resp is not None:
                        batch_out.append(resp)
                if batch_out:
                    self.write_wire_message(out, batch_out, framing)
            else:
                resp = self.handle_rpc_object(msg)
                if resp is not None:
                    self.write_wire_message(out, resp, framing)
