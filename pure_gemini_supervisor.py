#!/usr/bin/env python3
"""
Pure-Gemini V4.1 Global Turbo Supervisor CLI (`~/pure_gemini_supervisor.py`).
Runs permanently in background via macOS LaunchAgent (`kqueue` 0.0% idle CPU) so desktop AI agents
can provision slots, run tests/headless Chrome, and execute `gh`/`git` operations with ZERO popups.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import signal
import subprocess
import sys

from ag_v4_lib.activity import ActivityError, operation_lease
from ag_v4_lib.git_ops import expand_user_path, real_user_home
from ag_v4_lib.mcp_server import HarnessBridge
from ag_v4_lib.platform_compat import IS_WINDOWS, configure_utf8_stdio, hidden_subprocess_kwargs
from ag_v4_lib.supervisor import GlobalSupervisor


def main() -> None:
    configure_utf8_stdio()
    home = real_user_home()
    ap = argparse.ArgumentParser(description="Pure-Gemini V4.3 Global Deterministic Supervisor")
    ap.add_argument("mode", nargs="?", default="watch", choices=["watch", "once", "call"])
    ap.add_argument("--workspaces-root", default=str(home / "ag-workspaces"))
    ap.add_argument("--state-root", default=str(home / "ag-runner-state"))
    ap.add_argument("--policy", default=None, choices=["turbo", "standard"])
    ap.add_argument("--action", default="", help="Supervisor action name when mode='call' (e.g. ping, slot_open, slot_list, gh_status)")
    ap.add_argument("--slot", default="", help="Target slot name when mode='call' and dispatching a slot action")
    ap.add_argument("--payload", default="{}", help="JSON object string of parameters when mode='call'")
    ap.add_argument("--timeout", type=float, default=240.0, help="Timeout seconds when mode='call'")
    ap.add_argument("--json", action="store_true", dest="json_out", help="Emit JSON envelope when mode='call'")
    ap.add_argument("--max-idle", type=float, default=0.0)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    ws_root = expand_user_path(args.workspaces_root)
    st_root = expand_user_path(args.state_root)
    ws_root.mkdir(parents=True, exist_ok=True)
    st_root.mkdir(parents=True, exist_ok=True)

    if args.mode == "call":
        try:
            parsed_p = json.loads(args.payload or "{}")
        except json.JSONDecodeError as exc:
            print(f"ERROR: Invalid --payload JSON: {exc}", file=sys.stderr)
            sys.exit(2)
        if not isinstance(parsed_p, dict):
            print("ERROR: --payload must be a JSON object.", file=sys.stderr)
            sys.exit(2)
        act = (args.action or str(parsed_p.get("action", ""))).strip()
        if not act:
            print("ERROR: --action (or 'action' inside --payload) is required for `call` mode.", file=sys.stderr)
            sys.exit(2)
        parsed_p["action"] = act
        # Direct local host CLI (e.g. human terminal or Windows Tray) owns private `state_root`
        # and can execute `plan_unlock` directly without the untrusted AI challenge flow.
        if act == "plan_unlock" and not str(parsed_p.get("unlock_code") or "").strip():
            from ag_v4_lib.harness_control import set_plan_mode
            from ag_v4_lib.platform_compat import IS_WINDOWS

            res = set_plan_mode(
                ws_root,
                st_root,
                False,
                project_name=str(parsed_p.get("project") or parsed_p.get("slot") or ""),
                reason=str(parsed_p.get("reason") or ""),
                ttl_minutes=int(parsed_p.get("ttl_minutes") or 0),
            )
            out = json.dumps(res, ensure_ascii=IS_WINDOWS, indent=2)
            rc = 0 if res.get("ok") else 1
            if args.json_out:
                print(json.dumps({"rc": rc, "action": act, "output": out}, ensure_ascii=IS_WINDOWS, indent=2))
            else:
                print(out)
            sys.exit(rc)
        bridge = HarnessBridge(ws_root, st_root, default_slot=args.slot, policy_mode=args.policy)
        if args.slot and act not in {"slot_open", "slot_close", "slot_dispatch", "slot_list", "ping", "reload", "gh_status", "gh_create_private", "gh_push", "gh_pr_create", "host_exec"}:
            rc, out = bridge.call_slot(args.slot, parsed_p, timeout=args.timeout)
        else:
            if args.slot and "slot" not in parsed_p:
                parsed_p["slot"] = args.slot
            rc, out = bridge.call_supervisor(parsed_p, timeout=args.timeout)
        if args.json_out:
            print(json.dumps({"rc": rc, "action": act, "output": out}, ensure_ascii=False, indent=2))
        else:
            print(out)
        sys.exit(rc)

    admission = operation_lease(st_root, "supervisor_once") if args.mode == "once" else contextlib.nullcontext()
    try:
        with admission:
            _run_supervisor(args, ws_root, st_root)
    except ActivityError as exc:
        print(f"MAINTENANCE_BUSY: {exc}", file=sys.stderr)
        sys.exit(75)


def _run_supervisor(args, ws_root, st_root):
    sup = GlobalSupervisor(ws_root, st_root, policy_mode=args.policy, quiet=args.quiet)

    def _handle_sigterm(_signum, _frame):
        sup.close()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        if args.mode == "once":
            sup.poll_once()
            return
        if not args.quiet:
            print(
                f"=== Pure-Gemini V4.1 Global Turbo Supervisor ===\n"
                f"[SUPERVISOR MAILBOX] : {sup.ctl}\n"
                f"[PRIVATE AUDIT/STATE]: {sup.state}\n"
                f"Listening via macOS kqueue (0.0% idle CPU)...",
                flush=True,
            )
        sup.run_forever(max_idle_seconds=args.max_idle)
    except KeyboardInterrupt:
        pass
    finally:
        reload_needed = getattr(sup, "_reload_requested", False)
        sup.close()
        if IS_WINDOWS and reload_needed and args.mode == "watch":
            subprocess.Popen(
                [sys.executable, *sys.argv],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **hidden_subprocess_kwargs(),
            )


if __name__ == "__main__":
    main()
