#!/usr/bin/env python3
"""
Pure-Gemini V3.0 CLI Entrypoint (`~/pure_gemini_v3.py`).
Direct-Worktree + Host Sandbox-Breakout, AST Graph, Parallel Sub-Worktree & Hermetic Gatekeeper.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import sys
import time

if os.name == "nt":
    sys.stderr.write(
        "Pure-Gemini V3 legacy runner requires POSIX (macOS/Linux/WSL). "
        "On native Windows, please use `pure-gemini-v4` (`pure_gemini_v4.py`).\n"
    )
    raise SystemExit(2)

from ag_v3_lib.hermetic_git import (
    compute_metadata_fingerprint,
    expand_user_path,
    is_ignored_ephemeral_path,
    list_tracked_files_z,
    load_json_dict,
    parse_porcelain_z,
    provision_workspace_slot,
    real_user_home,
    validate_layout_dirs,
    verify_committed_head_snapshot,
)
from ag_v3_lib.runner_core import V3Runner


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
) -> int:
    worktree, ctl, state = worktree.resolve(), ctl.resolve(), state.resolve()
    validate_layout_dirs(worktree, ctl, state, main_repo.resolve() if main_repo else None)
    (state / "logs").mkdir(parents=True, exist_ok=True)
    tracked = list_tracked_files_z(worktree)
    dirty = [
        f"{xy} {rel}" for xy, rel, _ in parse_porcelain_z(worktree, untracked_all=True)
        if rel and (xy != "??" or not is_ignored_ephemeral_path(rel, tracked))
    ]
    ok_snap, head_sha, env_mode, detail = verify_committed_head_snapshot(
        worktree, state, verify_cmd, deps_cmd=deps_cmd, main_repo=main_repo, timeout=timeout
    )
    base_sha = base_commit.strip() or find_recorded_base_head(state, task_id)
    diff_hint = (
        f"git -C {worktree} diff {base_sha[:12]}..HEAD && git -C {worktree} log --oneline {base_sha[:12]}..HEAD"
        if base_sha else f"git -C {worktree} show --stat HEAD"
    )
    print(
        f"- 候选提交 (HEAD): {head_sha}\n"
        f"- 基线提交 (BASE): {base_sha or '(未记录，可用 --base 指定)'}\n"
        f"- 检查配方: {verify_cmd} | 隔离模式: {env_mode}\n"
        f"- 干净导出快照结果: {'成功 (exit 0)' if ok_snap else '未通过'}\n"
        f"- 未纳入 HEAD 的工作区变更: {'无' if not dirty else len(dirty)}"
    )
    for dl in dirty[:20]:
        print(f"    {dl}")
    if ok_snap and not dirty:
        print(
            f"\n[验收结论: 候选提交已通过所配检查] 配方 `{verify_cmd}` 已在无工作树软链的独立导出快照 `{head_sha[:12]}` [{env_mode}] 上执行成功；"
            f"合并前请执行 `{diff_hint}` 或查阅 `{ctl / 'WALKTHROUGH.md'}` 审阅业务变更。"
        )
        return 0
    print(f"\n[验收结论: 未通过或存在未提交变更]\n{detail if not ok_snap else '工作区存在未纳入 HEAD 的修改，请先处理后再复检。'}")
    return 1


def resolve_cli_paths(args: argparse.Namespace) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path | None, pathlib.Path]:
    ws_root = expand_user_path(args.workspaces_root)
    st_root = expand_user_path(args.state_root)
    ws_root.mkdir(parents=True, exist_ok=True)
    st_root.mkdir(parents=True, exist_ok=True)

    if args.main_repo:
        main_r = expand_user_path(args.main_repo)
        wt, ctl, st = provision_workspace_slot(main_r, ws_root, st_root, args.branch, args.slot)
        return wt, ctl, st, main_r, ws_root

    if args.slot and not args.repo:
        slot_dir = ws_root / args.slot.strip()
        wt = (slot_dir / "worktree").resolve()
        ctl = (expand_user_path(args.ctl) if args.ctl else (slot_dir / "ctl").resolve())
        st = (expand_user_path(args.state) if args.state else (st_root / args.slot.strip()).resolve())
        prev_b = load_json_dict(st / "binding.json", {})
        main_r = pathlib.Path(prev_b["main_repo"]).resolve() if prev_b.get("main_repo") else None
        return wt, ctl, st, main_r, ws_root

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
    return wt, ctl, st, main_r, ws_root


def main() -> None:
    home = real_user_home()
    ap = argparse.ArgumentParser(description="Pure-Gemini V3.0 - Direct-Worktree + Host Breakout & Hermetic Gatekeeper")
    ap.add_argument("mode", nargs="?", default="start", choices=["start", "watch", "once", "check"])
    ap.add_argument("--main-repo", default="", help="Main Git repository outside ~/ag-workspaces to auto-provision an isolated worktree from")
    ap.add_argument("--branch", default="feat/ag-v3", help="Target branch when auto-provisioning from --main-repo")
    ap.add_argument("--slot", default="", help="Workspace slot name under ~/ag-workspaces")
    ap.add_argument("--repo", default="", help="Existing isolated Git worktree path")
    ap.add_argument("--ctl", "--bridge", dest="ctl", default="", help="Control mailbox directory")
    ap.add_argument("--state", default="", help="Explicit private runner state folder")
    ap.add_argument("--workspaces-root", default=str(home / "ag-workspaces"), help="Permanent Connected Folder root (default: ~/ag-workspaces)")
    ap.add_argument("--state-root", default=str(home / "ag-runner-state"), help="Private state root outside Connected Folders (default: ~/ag-runner-state)")
    ap.add_argument("--verify", default="none", help="Full verification command")
    ap.add_argument("--quick-verify", default="none", help="Optional quick verification command")
    ap.add_argument("--deps-cmd", default="", help="Optional hermetic dependency install command for snapshot checks")
    ap.add_argument("--diag-cmd", default="", help="Optional custom static diagnostics command")
    ap.add_argument("--dev-cmd", default="", help="Optional managed DevServer command (supports {port} and {host})")
    ap.add_argument("--task-id", default="t1", help="Task ID prefix")
    ap.add_argument("--base", default="", help="Explicit baseline commit SHA for delivery diff")
    ap.add_argument("--timeout", type=float, default=240.0, help="Command timeout seconds")
    ap.add_argument("--skip-startup-verify", action="store_true", help="Skip initial full verification on startup")
    ap.add_argument("--allow-unverified-commit", action="store_true")
    ap.add_argument("--force-rebind", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    wt, ctl, st, main_r, ws_root = resolve_cli_paths(args)
    if args.mode == "check":
        sys.exit(
            run_final_delivery_check(
                wt, ctl, st, args.verify, deps_cmd=args.deps_cmd, main_repo=main_r,
                task_id=args.task_id, base_commit=args.base, timeout=args.timeout,
            )
        )

    runner = V3Runner(
        wt, ctl, st, args.verify, args.quick_verify,
        deps_cmd=args.deps_cmd, diag_cmd=args.diag_cmd, dev_cmd=args.dev_cmd,
        main_repo=main_r, workspaces_root=ws_root, task_id=args.task_id,
        allow_unverified_commit=args.allow_unverified_commit,
        cmd_timeout=args.timeout, force_rebind=args.force_rebind, quiet=args.quiet,
    )
    try:
        runner.build_code_graph()
        if args.skip_startup_verify:
            runner.write_handoff_card()
            st0_status = load_json_dict(runner.vstate_path, {}).get("status", "UNVERIFIED")
        else:
            st0 = runner.run_recipe_verify("full", "startup")
            st0_status = st0["status"]

        if args.mode == "once":
            runner.poll_once()
            return

        base_h = runner.ensure_base_head_recorded()
        print(
            f"=== Pure-Gemini V3.0 Host Breakout & Hermetic Gatekeeper ===\n"
            f"[MOUNT ONCE IN GEMINI]  : {ws_root}\n"
            f"[DIRECT EDIT WORKTREE]  : {wt} (BASE={base_h[:12]})\n"
            f"[CONTROL MAILBOX (ctl)] : {ctl}\n"
            f"[PRIVATE RUNNER STATE]  : {st}\n"
            f"Initial Verify: {st0_status} | Full Recipe: `{args.verify}` | DevCmd: `{args.dev_cmd or 'preset-only'}`",
            flush=True,
        )
        prev_meta = compute_metadata_fingerprint(wt)
        while True:
            try:
                if runner.poll_once() == 0:
                    curr_meta = compute_metadata_fingerprint(wt)
                    if curr_meta != prev_meta:
                        prev_meta = curr_meta
                        runner.mark_verify_stale_if_needed()
                        runner.build_code_graph()
                        runner.write_handoff_card()
            except KeyboardInterrupt:
                print("\nStopped V3 Runner cleanly.")
                break
            except Exception as exc:
                sys.stderr.write(f"[v3-loop-guard] {exc}\n")
            time.sleep(0.2)
    finally:
        runner.close()


if __name__ == "__main__":
    main()
