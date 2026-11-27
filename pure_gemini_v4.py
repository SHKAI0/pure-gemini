#!/usr/bin/env python3
"""
Pure-Gemini V4.0 CLI Entrypoint (`~/pure_gemini_v4.py`).
macOS kqueue Zero-Idle Watcher, FastTreeHasher, SQLite WAL (Incremental AST + FTS5 BM25/Trigram + Persistent Memory),
Headless Chromium UI Probe, Interactive REVIEW_DIFF.html Line-Comment Gate & git merge-tree Preflight.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import pathlib
import sys
import uuid

from ag_v4_lib.activity import ActivityError, operation_lease
from ag_v4_lib.git_ops import (
    expand_user_path,
    is_ignored_ephemeral_path,
    list_tracked_files_z,
    load_json_dict,
    normalize_isolation_config,
    parse_porcelain_z,
    provision_workspace_slot,
    real_user_home,
    validate_layout_dirs,
    verify_committed_head_snapshot,
)
from ag_v4_lib.mcp_server import HarnessBridge
from ag_v4_lib.platform_compat import configure_utf8_stdio
from ag_v4_lib.review_board import generate_review_diff_html, load_review_feedback
from ag_v4_lib.runner_v4 import V4Runner
from ag_v4_lib.supervisor import GlobalSupervisor


def find_recorded_base_head(state: pathlib.Path, task_id: str) -> str:
    sd = load_json_dict(state / f"seq_{task_id}.json", {})
    if sd.get("base_head"):
        return str(sd["base_head"])
    for p in sorted(state.glob("seq_*.json")):
        d = load_json_dict(p, {})
        if d.get("base_head"):
            return str(d["base_head"])
    return ""


def run_final_delivery_check(
    worktree: pathlib.Path,
    ctl: pathlib.Path,
    state: pathlib.Path,
    verify_cmd: str,
    deps_cmd: str = "",
    main_repo: pathlib.Path | None = None,
    task_id: str = "t1",
    base_commit: str = "",
    timeout: float = 240.0,
    isolation: str = "host",
    container_image: str = "",
) -> int:
    worktree, ctl, state = worktree.resolve(), ctl.resolve(), state.resolve()
    validate_layout_dirs(worktree, ctl, state, main_repo.resolve() if main_repo else None)
    (state / "logs").mkdir(parents=True, exist_ok=True)
    tracked = list_tracked_files_z(worktree)
    dirty = [
        f"{xy} {rel}" for xy, rel, _ in parse_porcelain_z(worktree, untracked_all=True)
        if rel and (xy != "??" or not is_ignored_ephemeral_path(rel, tracked))
    ]
    fb = load_review_feedback(ctl)
    ok_snap, head_sha, env_mode, detail = verify_committed_head_snapshot(
        worktree,
        state,
        verify_cmd,
        deps_cmd=deps_cmd,
        main_repo=main_repo,
        timeout=timeout,
        isolation=isolation,
        container_image=container_image,
    )
    base_sha = base_commit.strip() or find_recorded_base_head(state, task_id)
    diff_hint = (
        f"open {ctl / 'REVIEW_DIFF.html'} && git -C {worktree} diff {base_sha[:12]}..HEAD"
        if base_sha else f"git -C {worktree} show --stat HEAD"
    )
    print(
        f"- 候选提交 (HEAD): {head_sha}\n"
        f"- 基线提交 (BASE): {base_sha or '(未记录，可用 --base 指定)'}\n"
        f"- 检查配方: {verify_cmd} | 隔离模式: {env_mode}\n"
        f"- 干净导出快照结果: {'成功 (exit 0)' if ok_snap else '未通过'}\n"
        f"- 行级批注门禁 (REVIEW_FEEDBACK.json): {'阻断 (' + str(len(fb['open_comments'])) + ' 条待修)' if fb['blocks_checkpoint'] else '通过'}\n"
        f"- 未纳入 HEAD 的工作区变更: {'无' if not dirty else len(dirty)}"
    )
    for dl in dirty[:20]:
        print(f"    {dl}")
    if ok_snap and not dirty and not fb["blocks_checkpoint"]:
        print(
            f"\n[验收结论: 候选提交已通过全部门禁] 配方 `{verify_cmd}` 已在无工作树软链的独立导出快照 `{head_sha[:12]}` [{env_mode}] 上执行成功；"
            f"合并前可执行 `{diff_hint}` 或查阅 `{ctl / 'WALKTHROUGH.md'}` 审阅变更。"
        )
        return 0
    reason = detail if not ok_snap else ("存在未解决行级代码批注" if fb["blocks_checkpoint"] else "工作区存在未纳入 HEAD 的修改")
    print(f"\n[验收结论: 未通过门禁]\n{reason}")
    return 1


def resolve_cli_paths(args: argparse.Namespace) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path | None, pathlib.Path, pathlib.Path]:
    ws_root = expand_user_path(args.workspaces_root)
    st_root = expand_user_path(args.state_root)
    ws_root.mkdir(parents=True, exist_ok=True)
    st_root.mkdir(parents=True, exist_ok=True)

    if args.main_repo:
        main_r = expand_user_path(args.main_repo)
        wt, ctl, st = provision_workspace_slot(main_r, ws_root, st_root, args.branch, args.slot)
        return wt, ctl, st, main_r, ws_root, st_root

    if args.slot and not args.repo:
        slot_dir = ws_root / args.slot.strip()
        wt = (slot_dir / "worktree").resolve()
        ctl = (expand_user_path(args.ctl) if args.ctl else (slot_dir / "ctl").resolve())
        st = (expand_user_path(args.state) if args.state else (st_root / args.slot.strip()).resolve())
        prev_b = load_json_dict(st / "binding.json", {})
        main_r = pathlib.Path(prev_b["main_repo"]).resolve() if prev_b.get("main_repo") else None
        return wt, ctl, st, main_r, ws_root, st_root

    wt = expand_user_path(args.repo or ".")
    slot_key = args.slot.strip() if args.slot else wt.name
    if args.ctl:
        ctl = expand_user_path(args.ctl)
    elif wt.parent.parent == ws_root and wt.name == "worktree":
        ctl = (wt.parent / "ctl").resolve()
        slot_key = wt.parent.name
    else:
        ctl = (wt.parent / f"{wt.name}-ctl").resolve()
    st = expand_user_path(args.state) if args.state else (st_root / slot_key).resolve()
    prev_b = load_json_dict(st / "binding.json", {})
    main_r = pathlib.Path(prev_b["main_repo"]).resolve() if prev_b.get("main_repo") else None
    return wt, ctl, st, main_r, ws_root, st_root


def main() -> None:
    configure_utf8_stdio()
    home = real_user_home()
    ap = argparse.ArgumentParser(description="Pure-Gemini V4.3 - Deterministic Agentic Harness (MCP + CLI + Mailbox)")
    ap.add_argument("mode", nargs="?", default="start", choices=["start", "watch", "once", "check", "call"])
    ap.add_argument("--main-repo", default="", help="Main Git repository outside ~/ag-workspaces to auto-provision an isolated worktree from")
    ap.add_argument("--branch", default="feat/ag-v4", help="Target branch when auto-provisioning from --main-repo")
    ap.add_argument("--slot", default="", help="Workspace slot name under ~/ag-workspaces")
    ap.add_argument("--repo", default="", help="Existing isolated Git worktree path")
    ap.add_argument("--ctl", "--bridge", dest="ctl", default="", help="Control mailbox directory")
    ap.add_argument("--state", default="", help="Explicit private runner state folder")
    ap.add_argument("--workspaces-root", default=str(home / "ag-workspaces"), help="Permanent Connected Folder root (default: ~/ag-workspaces)")
    ap.add_argument("--state-root", default=str(home / "ag-runner-state"), help="Private state root outside Connected Folders (default: ~/ag-runner-state)")
    ap.add_argument("--verify", default="", help="Full verification command (default: slot_config or 'none')")
    ap.add_argument("--quick-verify", default="none", help="Optional quick verification command")
    ap.add_argument("--deps-cmd", default="", help="Optional hermetic dependency install command for snapshot checks")
    ap.add_argument("--diag-cmd", default="", help="Optional custom static diagnostics command")
    ap.add_argument("--dev-cmd", default="", help="Optional UI target path or URL hint for probe_ui (e.g. web/index.html or http://localhost:3000)")
    ap.add_argument("--chrome-bin", default="", help="Optional explicit Chromium/Chrome executable path for probe_ui")
    ap.add_argument("--isolation", default="", choices=["", "host", "docker"], help="Test execution isolation ('host' or network-disabled 'docker')")
    ap.add_argument("--container-image", default="", help="Container image when --isolation=docker (default: python:3.12-slim)")
    ap.add_argument("--action", default="", help="Slot action name when mode='call' (e.g. status, verify, test_impact, search_code, checkpoint)")
    ap.add_argument("--payload", default="{}", help="JSON object string of action parameters when mode='call'")
    ap.add_argument("--json", action="store_true", dest="json_out", help="Emit JSON envelope when mode='call'")
    ap.add_argument("--task-id", default="t1", help="Task ID prefix")
    ap.add_argument("--base", default="", help="Explicit baseline commit SHA for delivery diff")
    ap.add_argument("--timeout", type=float, default=240.0, help="Command timeout seconds")
    ap.add_argument("--max-idle", type=float, default=0.0, help="Optional idle auto-exit timeout in seconds for watch/start mode")
    ap.add_argument("--skip-startup-verify", action="store_true", help="Skip initial full verification on startup")
    ap.add_argument("--allow-unverified-commit", action="store_true")
    ap.add_argument("--force-rebind", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    try:
        with contextlib.ExitStack() as startup:
            startup.enter_context(operation_lease(expand_user_path(args.state_root), args.mode))
            _run_cli(args, startup)
    except ActivityError as exc:
        message = f"MAINTENANCE_BUSY: {exc}"
        if args.mode == "call" and args.json_out:
            print(json.dumps({"rc": 75, "action": args.action, "output": message}))
        else:
            print(message, file=sys.stderr)
        sys.exit(75)


def _run_cli(args: argparse.Namespace, startup: contextlib.ExitStack) -> None:
    if args.mode == "call" and not args.repo and not args.ctl and not args.state and not args.main_repo:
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
        ws_root = expand_user_path(args.workspaces_root)
        st_root = expand_user_path(args.state_root)
        bridge = HarnessBridge(ws_root, st_root, default_slot=args.slot)
        rc, out = bridge.call_slot(
            args.slot,
            parsed_p,
            timeout=args.timeout,
            verify_override=args.verify.strip(),
            isolation_override=args.isolation.strip(),
            container_image_override=args.container_image.strip(),
        )
        if args.json_out:
            print(json.dumps({"rc": rc, "action": act, "output": out}, ensure_ascii=False, indent=2))
        else:
            print(out)
        sys.exit(rc)

    wt, ctl, st, main_r, ws_root, st_root = resolve_cli_paths(args)
    slot_cfg = load_json_dict(st / "slot_config.json", {})
    eff_verify = args.verify.strip() or str(slot_cfg.get("verify_cmd") or "").strip() or "none"
    eff_quick = args.quick_verify if args.quick_verify != "none" else str(slot_cfg.get("quick_verify_cmd") or "none")
    eff_deps = args.deps_cmd.strip() or str(slot_cfg.get("deps_cmd") or "").strip()
    eff_dev = args.dev_cmd.strip() or str(slot_cfg.get("dev_cmd") or "").strip()
    eff_iso, eff_img = normalize_isolation_config(
        args.isolation.strip() or str(slot_cfg.get("isolation") or "host"),
        args.container_image.strip() or str(slot_cfg.get("container_image") or ""),
    )

    if args.mode == "check":
        sys.exit(
            run_final_delivery_check(
                wt,
                ctl,
                st,
                eff_verify,
                deps_cmd=eff_deps,
                main_repo=main_r,
                task_id=args.task_id,
                base_commit=args.base,
                timeout=args.timeout,
                isolation=eff_iso,
                container_image=eff_img,
            )
        )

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
        if GlobalSupervisor._is_slot_lock_held(st):
            sup_helper = object.__new__(GlobalSupervisor)
            routed = GlobalSupervisor._dispatch_via_slot_mailbox(
                sup_helper, wt.name, ctl, st, f"clicall_{uuid.uuid4().hex[:8]}", parsed_p, timeout=args.timeout
            )
            if routed is not None:
                rc, out = routed
                if args.json_out:
                    print(json.dumps({"rc": rc, "action": act, "output": out}, ensure_ascii=False, indent=2))
                else:
                    print(out)
                sys.exit(rc)
        runner_c = V4Runner(
            wt, ctl, st, eff_verify, eff_quick,
            deps_cmd=eff_deps, diag_cmd=args.diag_cmd, dev_cmd=eff_dev,
            chrome_bin=args.chrome_bin, main_repo=main_r, workspaces_root=ws_root,
            state_root=st_root, task_id=args.task_id,
            allow_unverified_commit=args.allow_unverified_commit,
            cmd_timeout=args.timeout, force_rebind=args.force_rebind, quiet=True,
            isolation=eff_iso, container_image=eff_img,
        )
        try:
            rc, out = runner_c.execute_payload(f"cli_{uuid.uuid4().hex[:8]}", parsed_p)
            runner_c.write_handoff_card()
        finally:
            runner_c.close()
        if args.json_out:
            print(json.dumps({"rc": rc, "action": act, "output": out}, ensure_ascii=False, indent=2))
        else:
            print(out)
        sys.exit(rc)

    runner = V4Runner(
        wt, ctl, st, eff_verify, eff_quick,
        deps_cmd=eff_deps, diag_cmd=args.diag_cmd, dev_cmd=eff_dev,
        chrome_bin=args.chrome_bin, main_repo=main_r, workspaces_root=ws_root,
        state_root=st_root, task_id=args.task_id,
        allow_unverified_commit=args.allow_unverified_commit,
        cmd_timeout=args.timeout, force_rebind=args.force_rebind, quiet=args.quiet,
        isolation=eff_iso, container_image=eff_img,
    )
    try:
        graph, _, stats = runner.build_code_graph()
        if args.skip_startup_verify:
            runner.write_handoff_card()
            st0_status = load_json_dict(runner.vstate_path, {}).get("status", "UNVERIFIED")
        else:
            st0 = runner.run_recipe_verify("full", "startup")
            st0_status = st0["status"]

        generate_review_diff_html(
            runner.repo,
            runner.ctl,
            runner.ensure_base_head_recorded(),
            runner.current_tree_hash(),
            graph=graph,
            include_worktree=True,
        )

        if args.mode == "once":
            runner.poll_once()
            return

        base_h = runner.ensure_base_head_recorded()
        print(
            f"=== Pure-Gemini V4.3 Deterministic Agentic Harness ===\n"
            f"[MOUNT ONCE IN AGENT]   : {ws_root}\n"
            f"[DIRECT EDIT WORKTREE]  : {wt} (BASE={base_h[:12]})\n"
            f"[CONTROL MAILBOX (ctl)] : {ctl}\n"
            f"[REVIEW WORKBENCH HTML] : {ctl / 'REVIEW_DIFF.html'}\n"
            f"[PRIVATE RUNNER STATE]  : {st} (AST cache={stats['total_files']} files in {stats['elapsed_ms']}ms)\n"
            f"Initial Verify: {st0_status} | Full Recipe: `{eff_verify}` | Isolation: `{eff_iso}` | UI Target: `{eff_dev or 'on-demand'}`",
            flush=True,
        )
        startup.close()  # Idle watchers admit each mailbox batch separately.
        try:
            runner.run_daemon_loop(max_idle_seconds=args.max_idle)
        except KeyboardInterrupt:
            print("\nStopped V4 Runner cleanly.")
    finally:
        runner.close()


if __name__ == "__main__":
    main()
