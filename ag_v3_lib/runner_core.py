"""Core V3Runner orchestrating direct-worktree safety, breakout tests, sub-worktrees & hermetic commits."""
from __future__ import annotations

import ast
import fcntl
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

from .ast_graph import CODE_MAP_EXTS, build_bidirectional_graph
from .hermetic_git import (
    EPHEMERAL_CACHE_DIRS,
    atomic_write_bytes,
    atomic_write_json,
    bytes_hash,
    canonical_payload_hash,
    compute_verify_tree_hash,
    host_breakout_env,
    is_ephemeral_cache_path,
    is_ignored_ephemeral_path,
    list_all_verify_inputs,
    list_staged_files_z,
    list_tracked_files_z,
    list_untracked_files_z,
    load_json_dict,
    parse_porcelain_z,
    resolve_safe_repo_path,
    run_cmd_stages_bounded,
    sh_git,
    validate_layout_dirs,
    verify_committed_head_snapshot,
)

REQ_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
SUB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
K_FILTER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.* ()\[\]/-]{0,79}$")
MAX_RECEIPT_CHARS = 32000


def extract_clean_req_id(fname: str, parsed: dict | None = None) -> str:
    stem = fname[:-5] if fname.endswith(".json") else fname
    stem = stem[4:] if stem.startswith("req_") else stem
    raw_id = str((parsed or {}).get("request_id") or stem).strip()
    return raw_id if REQ_ID_RE.match(raw_id) else (re.sub(r"[^A-Za-z0-9_.-]", "_", raw_id)[:64] or f"r_{uuid.uuid4().hex[:8]}")


class V3Runner:
    def __init__(
        self,
        worktree: pathlib.Path,
        ctl_dir: pathlib.Path,
        state_dir: pathlib.Path,
        verify_cmd: str,
        quick_verify_cmd: str = "none",
        deps_cmd: str = "",
        diag_cmd: str = "",
        dev_cmd: str = "",
        main_repo: pathlib.Path | None = None,
        workspaces_root: pathlib.Path | None = None,
        task_id: str = "t1",
        allow_unverified_commit: bool = False,
        cmd_timeout: float = 240.0,
        force_rebind: bool = False,
        quiet: bool = False,
    ):
        self.repo = worktree.resolve()
        self.ctl = ctl_dir.resolve()
        self.state = state_dir.resolve()
        self.main_repo = main_repo.resolve() if main_repo else None
        self.workspaces_root = workspaces_root.resolve() if workspaces_root else None
        validate_layout_dirs(self.repo, self.ctl, self.state, self.main_repo, self.workspaces_root)

        rc_gd, git_dir_raw = sh_git(["rev-parse", "--git-dir"], cwd=self.repo)
        if rc_gd != 0 or not git_dir_raw:
            raise ValueError(f"`--repo` ({self.repo}) is not a valid Git worktree: {git_dir_raw}")
        self.git_dir = (self.repo / git_dir_raw).resolve()

        self.sub_root = self.ctl.parent / "sub_worktrees"
        self.recipes = {
            "full": verify_cmd.strip() or "none",
            "quick": (quick_verify_cmd.strip() if quick_verify_cmd.strip() != "none" else verify_cmd.strip()) or "none",
        }
        self.deps_cmd = deps_cmd.strip()
        self.diag_cmd = diag_cmd.strip()
        self.dev_hint = dev_cmd.strip()
        self.task_id = re.sub(r"[^A-Za-z0-9_.-]", "_", task_id)[:32] or "t1"
        self.allow_unverified_commit = allow_unverified_commit
        self.cmd_timeout = cmd_timeout
        self.quiet = quiet

        self.req_dir = self.ctl / "requests"
        self.res_dir = self.ctl / "responses"
        self.art_dir = self.ctl / "artifacts"
        self.inflight_dir = self.state / "inflight"
        self.done_dir = self.state / "done"
        self.dead_dir = self.state / "dead"
        self.bak_dir = self.state / "backups"
        self.log_dir = self.state / "logs"
        self.priv_res_dir = self.state / "receipts"

        self.binding_path = self.state / "binding.json"
        self.index_path = self.state / f"completed_index_{self.task_id}.json"
        self.epoch_path = self.state / f"epoch_{self.task_id}.json"
        self.vstate_path = self.state / "verify_state.json"
        self.seq_path = self.state / f"seq_{self.task_id}.json"

        for d in (
            self.req_dir, self.res_dir, self.art_dir, self.sub_root,
            self.inflight_dir, self.done_dir, self.dead_dir, self.bak_dir,
            self.log_dir, self.priv_res_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        self._lock_fhs: list = []
        ctl_lock = pathlib.Path(tempfile.gettempdir()) / f"agv3_ctl_{bytes_hash(str(self.ctl).encode('utf-8'))[:16]}.lock"
        lock_targets = [
            (self.state / "runner.lock", f"state directory {self.state}"),
            (self.git_dir / "pure_gemini_v3.lock", f"repo worktree {self.repo}"),
            (ctl_lock, f"ctl directory {self.ctl}"),
        ]
        try:
            for lpath, label in lock_targets:
                lpath.parent.mkdir(parents=True, exist_ok=True)
                fh = lpath.open("a+", encoding="utf-8")
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    fh.close()
                    raise RuntimeError(f"Another V3 runner already holds lock on {label} ({lpath})!")
                fh.seek(0)
                fh.truncate()
                fh.write(json.dumps({"pid": os.getpid(), "repo": str(self.repo), "ctl": str(self.ctl), "state": str(self.state)}) + "\n")
                fh.flush()
                self._lock_fhs.append(fh)

            if self.binding_path.is_file() and not force_rebind:
                prev_b = load_json_dict(self.binding_path, {})
                if (prev_b.get("repo") and prev_b.get("repo") != str(self.repo)) or (prev_b.get("ctl") and prev_b.get("ctl") != str(self.ctl)):
                    raise ValueError(
                        f"STATE_BINDING_MISMATCH: {self.state} is bound to repo={prev_b.get('repo')} / ctl={prev_b.get('ctl')}. "
                        "Use a separate `--state` or pass `--force-rebind`."
                    )
            atomic_write_json(
                self.binding_path,
                {
                    "repo": str(self.repo),
                    "ctl": str(self.ctl),
                    "main_repo": str(self.main_repo) if self.main_repo else "",
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                },
            )
        except Exception:
            self.close()
            raise

        self.ensure_base_head_recorded()
        self.ensure_epoch_initialized()
        self.partial_watch: dict[str, tuple[int, float]] = {}
        self.recover_interrupted_inflight()

    def close(self) -> None:
        for fh in reversed(getattr(self, "_lock_fhs", [])):
            if not fh.closed:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                fh.close()
        self._lock_fhs = []

    def log_event(self, msg: str) -> None:
        if not self.quiet:
            print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    def ensure_base_head_recorded(self) -> str:
        sd = load_json_dict(self.seq_path, {"seq": 1, "base_head": None, "active_nonce": None, "interrupted": []})
        if not sd.get("base_head"):
            rc, head_sha = sh_git(["rev-parse", "HEAD"], cwd=self.repo)
            if rc == 0 and head_sha:
                sd["base_head"] = head_sha
                atomic_write_json(self.seq_path, sd)
        return str(sd.get("base_head") or "")

    def current_staged_files(self) -> list[str]:
        return list_staged_files_z(self.repo)

    def _active_pre_existing_staged(self, ep: dict) -> list[str]:
        recorded_pre = set(ep.get("pre_existing_staged") or [])
        if not recorded_pre:
            return []
        curr_staged_set = set(self.current_staged_files())
        still_staged = sorted(recorded_pre & curr_staged_set)
        if len(still_staged) != len(recorded_pre):
            ep["pre_existing_staged"] = still_staged
            atomic_write_json(self.epoch_path, ep)
        return still_staged

    def partial_staged_files(self) -> list[str]:
        partial: list[str] = []
        for xy, rel, _ in parse_porcelain_z(self.repo, untracked_all=False):
            if xy[0] in {"M", "A"} and xy[1] in {"M", "D"}:
                partial.append(rel)
        return sorted(partial)

    def ensure_epoch_initialized(self, reset_epoch: bool = False) -> dict:
        ep = load_json_dict(self.epoch_path, {})
        if not ep.get("epoch_head") or reset_epoch:
            _, head_sha = sh_git(["rev-parse", "HEAD"], cwd=self.repo)
            pre_untracked = sorted(
                rel for rel in list_untracked_files_z(self.repo)
                if rel and not is_ephemeral_cache_path(rel)
            )
            pre_dirs = sorted(
                str(d.relative_to(self.repo))
                for d in self.repo.rglob("*")
                if d.is_dir() and not d.is_symlink() and not is_ephemeral_cache_path(str(d.relative_to(self.repo)))
            )
            ep = {
                "epoch_head": head_sha,
                "pre_existing_staged": self.current_staged_files(),
                "pre_existing_untracked": pre_untracked,
                "pre_existing_dirs": pre_dirs,
                "marked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            atomic_write_json(self.epoch_path, ep)
        return ep

    def next_seq_info(self, bump: bool = False, used_req_id: str = "") -> tuple[int, str]:
        data = load_json_dict(self.seq_path, {"seq": 1, "base_head": None, "active_nonce": None, "interrupted": []})
        seq = int(data.get("seq", 1))
        if bump:
            m = re.match(rf"^{re.escape(self.task_id)}_(\d+)$", used_req_id)
            seq = max(seq + 1, int(m.group(1)) + 1) if m else (seq + 1)
            data["seq"] = seq
            atomic_write_json(self.seq_path, data)
        return seq, f"{self.task_id}_{seq:04d}"

    def load_index(self) -> dict:
        return load_json_dict(self.index_path, {"requests": {}})

    def save_index(self, idx: dict) -> None:
        atomic_write_json(self.index_path, idx)

    def save_private_receipt(self, req_id: str, p_hash: str, action: str, rc: int, full_out: str) -> dict:
        body = full_out[:MAX_RECEIPT_CHARS]
        rec = {
            "req_id": req_id,
            "payload_hash": p_hash,
            "action": action,
            "rc": rc,
            "body": body,
            "completed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        atomic_write_json(self.priv_res_dir / f"{req_id}.json", rec)
        idx = self.load_index()
        idx["requests"][req_id] = {
            "payload_hash": p_hash,
            "action": action,
            "rc": rc,
            "receipt_file": f"{req_id}.json",
            "completed_at": rec["completed_at"],
        }
        self.save_index(idx)
        return rec

    def restore_public_receipt_from_private(self, req_id: str, idx_entry: dict) -> bool:
        rfile = self.priv_res_dir / str(idx_entry.get("receipt_file") or f"{req_id}.json")
        priv = load_json_dict(rfile, {})
        if "body" in priv:
            self.write_receipt(req_id, str(priv.get("action", idx_entry.get("action", "retry"))), int(priv.get("rc", idx_entry.get("rc", 0))), str(priv["body"]))
            return True
        return False

    def recover_interrupted_inflight(self) -> None:
        seq_data = load_json_dict(self.seq_path, {"seq": 1, "base_head": None, "active_nonce": None, "interrupted": []})
        interrupted = list(seq_data.get("interrupted", []))
        idx = self.load_index()
        changed = False
        for inf in sorted(self.inflight_dir.glob("*.json")):
            parsed = load_json_dict(inf, {})
            req_id = extract_clean_req_id(inf.name, parsed)
            prior = idx["requests"].get(req_id)
            if prior is not None:
                p_hash = canonical_payload_hash(parsed) if parsed else ""
                if not p_hash or prior.get("payload_hash") == p_hash:
                    self.restore_public_receipt_from_private(req_id, prior)
                    inf.replace(self.done_dir / f"recovered_{req_id}_{uuid.uuid4().hex[:6]}.json")
                    changed = True
                    continue
            act = str(parsed.get("action", "unknown"))
            self.write_receipt(
                req_id, act, 1,
                f"INTERRUPTED_ON_RESTART: `{req_id}` ({act}) stopped before completion. "
                "Check `git status` in worktree before retrying with a fresh `request_id`.",
            )
            inf.replace(self.dead_dir / f"interrupted_{req_id}_{uuid.uuid4().hex[:6]}.json")
            interrupted.append(f"{req_id}({act})")
            changed = True
        if changed:
            seq_data["interrupted"] = interrupted[-20:]
            atomic_write_json(self.seq_path, seq_data)
            self.write_handoff_card()

    def build_code_graph(self) -> tuple[dict[str, dict], list[str]]:
        rel_files = list_all_verify_inputs(self.repo)
        graph, syn_errors = build_bidirectional_graph(self.repo, rel_files)
        lines = [
            "# AST SYMBOL & BIDIRECTIONAL DEPENDENCY GRAPH (`CODE_GRAPH.md`)",
            f"- Worktree: `{self.repo}`",
            f"- TreeHash: `{compute_verify_tree_hash(self.repo)}` | Updated: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"- Indexed Source Files: `{len(graph)}` | Syntax Errors: `{len(syn_errors)}`\n",
        ]
        if syn_errors:
            lines.append("## Syntax Errors Detected")
            for se in syn_errors:
                lines.append(f"- `{se}`")
            lines.append("")
        for rel, info in graph.items():
            lines.append(f"## `{rel}` ({info['lines']} lines | hash: `{info['hash']}`)")
            if info["imports"]:
                lines.append("- Imports: " + ", ".join(f"`{d}`" for d in info["imports"]))
            if info["imported_by"]:
                lines.append("- ImportedBy (Impact Blast Radius): " + ", ".join(f"`{u}`" for u in info["imported_by"]))
            if info["symbols"]:
                lines.append("- Symbols: " + " | ".join(f"`{s}`" for s in info["symbols"]))
            lines.append("")
        atomic_write_bytes(self.ctl / "CODE_GRAPH.md", "\n".join(lines).encode("utf-8"), mode=0o644)
        return graph, syn_errors

    def mark_verify_stale_if_needed(self) -> None:
        vst = load_json_dict(self.vstate_path, {})
        curr_hash = compute_verify_tree_hash(self.repo)
        if vst.get("status") == "PASS" and vst.get("tree_hash") != curr_hash:
            vst["status"] = "STALE"
            atomic_write_json(self.vstate_path, vst)
            _, diff_s = sh_git(["status", "-s"], cwd=self.repo)
            atomic_write_bytes(
                self.ctl / "VERIFY_STATUS.md",
                (
                    f"# VERIFY STATUS: STALE\n"
                    f"- Previous PASS Run ID: `{vst.get('run_id', 'N/A')}` invalidated by worktree changes.\n"
                    f"- Current TreeHash: `{curr_hash}`\n\n"
                    f"## Worktree Status\n```\n{diff_s or '(clean)'}\n```\n"
                ).encode("utf-8"),
                mode=0o644,
            )

    def active_sub_worktrees(self) -> list[dict]:
        items: list[dict] = []
        if not self.sub_root.is_dir():
            return items
        for d in sorted(self.sub_root.iterdir()):
            if d.is_dir() and (d / ".git").exists():
                _, br = sh_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=d)
                _, hd = sh_git(["log", "-1", "--oneline"], cwd=d)
                tracked_d = list_tracked_files_z(d)
                dirty = [
                    rel for xy, rel, _ in parse_porcelain_z(d, untracked_all=False)
                    if rel and (xy != "??" or not is_ignored_ephemeral_path(rel, tracked_d))
                ]
                items.append({"sub_id": d.name, "path": str(d), "branch": br, "head": hd, "dirty_count": len(dirty)})
        return items

    def write_handoff_card(self) -> None:
        self.mark_verify_stale_if_needed()
        seq_data = load_json_dict(self.seq_path, {"seq": 1, "base_head": None, "active_nonce": None, "interrupted": []})
        seq_num, next_id = self.next_seq_info(bump=False)
        base_head = self.ensure_base_head_recorded()
        _, branch = sh_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo)
        _, head_info = sh_git(["log", "-1", "--oneline"], cwd=self.repo)
        _, status_s = sh_git(["status", "-s"], cwd=self.repo)
        vstate = load_json_dict(self.vstate_path, {})
        subs = self.active_sub_worktrees()
        interrupted = seq_data.get("interrupted") or []

        md = [
            "# V3.0 SESSION HANDOFF & WORKSPACE STATUS",
            f"- Direct Edit Worktree (`--repo`): `{self.repo}`",
            f"- Control Mailbox (`--ctl`): `{self.ctl}`",
            f"- Next Available `request_id`: `{next_id}` (then `{self.task_id}_{seq_num + 1:04d}`, ... NEVER reuse old IDs!)",
            f"- Branch: `{branch}` | Current HEAD: `{head_info}`",
            f"- Baseline Commit (`BASE_COMMIT`): `{base_head[:12] if base_head else 'N/A'}` (Review diff: `git diff {base_head[:12]}..HEAD`)",
            f"- Configured `full` Recipe: `{self.recipes['full']}` | Quick Recipe: `{self.recipes['quick']}` | Deps Recipe: `{self.deps_cmd or 'none (pure archive)'}`",
            f"- Latest Verify Status: `{vstate.get('status', 'UNVERIFIED')}` (run_id=`{vstate.get('run_id', 'N/A')}`)",
            f"- UI / Dev Target Hint: `{self.dev_hint or 'none'}`",
            f"- Active Subagent Worktrees: `{[s['sub_id'] for s in subs] or 'none'}`",
        ]
        if interrupted:
            md.append(f"- WARNING Interrupted Requests: `{interrupted}`")
        md.append(f"\n## Worktree Status\n```\n{status_s or '(clean)'}\n```\n")
        atomic_write_bytes(self.ctl / "HANDOFF.md", "\n".join(md).encode("utf-8"), mode=0o644)

    def write_walkthrough_artifact(self, head_sha: str, env_mode: str) -> None:
        base_head = self.ensure_base_head_recorded()
        _, branch = sh_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo)
        has_range = bool(base_head and base_head != head_sha)
        _, log_out = sh_git(["log", "--oneline", f"{base_head}..{head_sha}"] if has_range else ["log", "-1", "--oneline"], cwd=self.repo)
        _, stat_out = sh_git(["diff", "--stat", base_head, head_sha] if has_range else ["show", "--stat", "--oneline", head_sha], cwd=self.repo)
        vst = load_json_dict(self.vstate_path, {})
        artifacts = sorted(p.name for p in self.art_dir.iterdir() if p.is_file()) if self.art_dir.is_dir() else []

        lines = [
            "# VERIFIABLE DELIVERY WALKTHROUGH (`WALKTHROUGH.md`)",
            f"- Updated: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"- Branch: `{branch}` | Candidate HEAD: `{head_sha[:12]}` | Baseline: `{base_head[:12] if base_head else 'N/A'}`",
            f"- Hermetic Clean-Archive Gate: **PASSED** (`{env_mode}` via `{self.recipes['full']}`)",
            f"- Latest Full Verify Run: `{vst.get('run_id', 'N/A')}` (`{vst.get('status', 'PASS')}`)\n",
            "## Commits in Scope",
            f"```\n{log_out or '(no new commits)'}\n```\n",
            "## File Diff Summary",
            f"```\n{stat_out or '(no diff)'}\n```\n",
        ]
        if artifacts:
            lines.append("## Captured Visual / Proof Artifacts")
            for a in artifacts:
                lines.append(f"- `ctl/artifacts/{a}`")
            lines.append("")
        if base_head:
            lines.append("## Human Merge Review Commands")
            lines.append(f"```bash\ngit -C {self.repo} diff {base_head[:12]}..HEAD\ngit -C {self.repo} log --oneline {base_head[:12]}..HEAD\n```\n")
        atomic_write_bytes(self.ctl / "WALKTHROUGH.md", "\n".join(lines).encode("utf-8"), mode=0o644)

    def run_recipe_verify(self, recipe_id: str, trigger: str, target_cwd: pathlib.Path | None = None) -> dict:
        recipe_id = recipe_id if recipe_id in self.recipes else "full"
        norm_cmd = self.recipes[recipe_id]
        cwd = (target_cwd or self.repo).resolve()
        is_main_wt = (cwd == self.repo)
        run_id = f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        pre_hash = compute_verify_tree_hash(cwd)
        vmd = self.ctl / "VERIFY_STATUS.md"

        if norm_cmd.lower() in {"", "none", "skip"}:
            st = {
                "run_id": run_id, "workspace": str(cwd), "recipe_id": recipe_id,
                "verify_cmd": "none", "tree_hash": pre_hash, "status": "UNVERIFIED",
                "exit_code": None, "trigger": trigger, "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            if is_main_wt:
                atomic_write_json(self.vstate_path, st)
                atomic_write_bytes(vmd, f"# VERIFY STATUS: UNVERIFIED\n- Run ID: `{run_id}` | Tree: `{pre_hash}`\n".encode("utf-8"), mode=0o644)
                self.write_handoff_card()
            return st

        if is_main_wt:
            run_st = {
                "run_id": run_id, "workspace": str(cwd), "recipe_id": recipe_id,
                "verify_cmd": norm_cmd, "tree_hash": pre_hash, "status": "RUNNING",
                "exit_code": None, "trigger": trigger, "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            atomic_write_json(self.vstate_path, run_st)
            atomic_write_bytes(vmd, f"# VERIFY STATUS: RUNNING (run_id=`{run_id}`)\n".encode("utf-8"), mode=0o644)

        log_path = self.log_dir / f"verify_{run_id}.log"
        rc, excerpt = run_cmd_stages_bounded(norm_cmd, cwd, log_path, timeout=self.cmd_timeout, env=host_breakout_env())
        post_hash = compute_verify_tree_hash(cwd)
        if post_hash != pre_hash:
            status, excerpt = "STALE", "WARNING: Files changed during verification; result invalidated.\n\n" + excerpt
        else:
            status = "PASS" if rc == 0 else (f"BLOCKED (exit {rc})" if rc in {124, 126, 127} else f"FAIL (exit {rc})")

        _, diff_s = sh_git(["status", "-s"], cwd=cwd)
        fin = {
            "run_id": run_id, "workspace": str(cwd), "recipe_id": recipe_id,
            "verify_cmd": norm_cmd, "tree_hash": post_hash, "status": status,
            "exit_code": rc, "trigger": trigger, "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "log_name": log_path.name, "excerpt": excerpt,
        }
        if is_main_wt:
            save_fin = dict(fin)
            save_fin.pop("excerpt", None)
            atomic_write_json(self.vstate_path, save_fin)
            atomic_write_bytes(
                vmd,
                (
                    f"# VERIFY STATUS: {status}\n"
                    f"- Run ID: `{run_id}` | Recipe: `{recipe_id}` (`{norm_cmd}`)\n"
                    f"- Tree: `{post_hash}`\n\n"
                    f"## Worktree Status\n```\n{diff_s or '(clean)'}\n```\n\n"
                    f"## Output Excerpt\n```\n{excerpt}\n```\n"
                ).encode("utf-8"),
                mode=0o644,
            )
            self.write_handoff_card()
        return fin

    def is_fresh_full_pass(self) -> tuple[bool, str]:
        full_cmd = self.recipes["full"]
        if full_cmd.lower() in {"", "none", "skip"}:
            return False, "UNVERIFIED: `--verify` is `none`."
        st = load_json_dict(self.vstate_path, {})
        if st.get("status") != "PASS":
            return False, f"Status is `{st.get('status', 'NOT_RUN')}`, not `PASS`."
        if st.get("workspace") != str(self.repo) or st.get("verify_cmd") != full_cmd:
            return False, "Workspace or recipe mismatch."
        curr = compute_verify_tree_hash(self.repo)
        return (True, f"PASS (run_id={st.get('run_id')})") if st.get("tree_hash") == curr else (False, "STALE: code changed since last `full` verify.")

    def write_receipt(self, req_id: str, action: str, rc: int, body: str) -> None:
        _, next_id = self.next_seq_info(bump=False)
        st = load_json_dict(self.vstate_path, {})
        v_st = st.get("status", "UNVERIFIED")
        if v_st == "PASS" and (st.get("tree_hash") != compute_verify_tree_hash(self.repo) or st.get("verify_cmd") != self.recipes["full"]):
            v_st = "STALE"
        txt = (
            f"# RECEIPT: `{req_id}` | ACTION: `{action}` | EXIT: `{rc}`\n"
            f"- FullVerifyStatus: `{v_st}` | NextRequestId: `{next_id}`\n\n"
            f"```\n{body[:MAX_RECEIPT_CHARS]}\n```\n"
        )
        atomic_write_bytes(self.res_dir / f"res_{req_id}.md", txt.encode("utf-8"), mode=0o644)

    def resolve_execution_cwd(self, sub_id_raw: str) -> pathlib.Path:
        sub_id = sub_id_raw.strip()
        if not sub_id:
            return self.repo
        if not SUB_ID_RE.match(sub_id):
            raise ValueError(f"Invalid sub_id `{sub_id}`")
        sub_path = (self.sub_root / sub_id).resolve()
        if not sub_path.is_dir() or not (sub_path / ".git").exists():
            raise ValueError(f"Sub-worktree `{sub_id}` does not exist at {sub_path}")
        return sub_path

    def execute_payload(self, req_id: str, payload: dict) -> tuple[int, str]:
        action = str(payload.get("action", "")).strip()

        if action == "ping":
            nonce = f"NONCE-{uuid.uuid4().hex[:12]}"
            sd = load_json_dict(self.seq_path, {"seq": 1, "base_head": None, "active_nonce": None, "interrupted": []})
            sd["active_nonce"] = nonce
            atomic_write_json(self.seq_path, sd)
            return 0, f"PONG_CHALLENGE: {nonce}\nEcho back in `echo_nonce` with action=`pong`."

        if action == "pong":
            exp_n = load_json_dict(self.seq_path, {}).get("active_nonce")
            got_n = str(payload.get("echo_nonce", "")).strip()
            return (0, f"SMOKE_TEST_VERIFIED: `{got_n}` matched!") if (exp_n and got_n == exp_n) else (1, f"NONCE_MISMATCH: expected `{exp_n}`, got `{got_n}`.")

        if action in {"graph", "refresh_map"}:
            graph, syn_errors = self.build_code_graph()
            self.write_handoff_card()
            focus = payload.get("focus_files")
            out_lines = [f"Updated `ctl/CODE_GRAPH.md` ({len(graph)} files indexed, {len(syn_errors)} syntax errors)."]
            if syn_errors:
                out_lines.append("Syntax errors:\n  " + "\n  ".join(syn_errors[:15]))
            if isinstance(focus, list) and focus:
                out_lines.append("\nFocused Impact Blast Radius:")
                for f in focus[:10]:
                    rel = str(f).strip()
                    info = graph.get(rel)
                    if info:
                        out_lines.append(
                            f"- `{rel}` (hash={info['hash'][:12]}): "
                            f"imports={info['imports'] or 'none'} | imported_by={info['imported_by'] or 'none'}"
                        )
                    else:
                        out_lines.append(f"- `{rel}`: (not in code graph)")
            return (1 if syn_errors else 0), "\n".join(out_lines)

        if action == "diagnose":
            cwd = self.resolve_execution_cwd(str(payload.get("sub_id", "")))
            targets_raw = payload.get("targets")
            rel_targets: list[str] = []
            if isinstance(targets_raw, list) and targets_raw:
                for t in targets_raw[:30]:
                    rp = resolve_safe_repo_path(cwd, str(t), must_exist=True)
                    rel_targets.append(str(rp.relative_to(cwd)))
            else:
                rel_targets = [r for r in list_all_verify_inputs(cwd) if pathlib.PurePosixPath(r).suffix.lower() in CODE_MAP_EXTS]

            findings: list[str] = []
            env = host_breakout_env()
            py_targets = [r for r in rel_targets if r.endswith(".py") and (cwd / r).is_file()]
            for pt in py_targets:
                src = (cwd / pt).read_text(encoding="utf-8", errors="replace")
                try:
                    ast.parse(src, filename=pt)
                except SyntaxError as exc:
                    findings.append(f"[AST] {pt}:{exc.lineno or 1}:{exc.offset or 1}: SyntaxError: {exc.msg}")

            ran_tools: list[str] = ["python_ast"]
            if self.diag_cmd:
                dlog = self.log_dir / f"diag_{req_id}.log"
                rc_d, out_d = run_cmd_stages_bounded(self.diag_cmd, cwd, dlog, timeout=90.0, env=env)
                ran_tools.append(f"custom({self.diag_cmd})")
                if rc_d != 0:
                    findings.append(f"[DIAG_CMD exit {rc_d}]\n{out_d}")
            else:
                ruff_bin = shutil.which("ruff", path=env.get("PATH"))
                if ruff_bin and py_targets:
                    ran_tools.append("ruff")
                    p = subprocess.run([ruff_bin, "check", "--output-format", "concise", "--"] + py_targets, cwd=str(cwd), env=env, text=True, capture_output=True, timeout=60)
                    if p.returncode != 0:
                        findings.append(f"[ruff]\n{(p.stdout + p.stderr).strip()[:4000]}")
                pyright_bin = shutil.which("pyright", path=env.get("PATH"))
                if pyright_bin and py_targets:
                    ran_tools.append("pyright")
                    p = subprocess.run([pyright_bin, "--"] + py_targets, cwd=str(cwd), env=env, text=True, capture_output=True, timeout=90)
                    if p.returncode != 0:
                        findings.append(f"[pyright]\n{(p.stdout + p.stderr).strip()[:4000]}")
                tsc_bin = shutil.which("tsc", path=env.get("PATH"))
                if tsc_bin and (cwd / "tsconfig.json").is_file():
                    ran_tools.append("tsc")
                    p = subprocess.run([tsc_bin, "--noEmit"], cwd=str(cwd), env=env, text=True, capture_output=True, timeout=90)
                    if p.returncode != 0:
                        findings.append(f"[tsc]\n{(p.stdout + p.stderr).strip()[:4000]}")

            status_lbl = "CLEAN" if not findings else f"ISSUES_FOUND ({len(findings)})"
            body = (
                f"# STATIC DIAGNOSTICS: {status_lbl}\n"
                f"- Tools Executed: `{', '.join(ran_tools)}` | Targets Checked: `{len(rel_targets)}`\n\n"
                + ("No syntax or static analysis issues detected.\n" if not findings else "```\n" + "\n\n".join(findings) + "\n```\n")
            )
            atomic_write_bytes(self.ctl / "DIAGNOSTICS.md", body.encode("utf-8"), mode=0o644)
            return (0 if not findings else 1), body

        if action == "test_target":
            cwd = self.resolve_execution_cwd(str(payload.get("sub_id", "")))
            runner_kind = str(payload.get("runner", "auto")).strip().lower()
            raw_targets = payload.get("targets") or []
            if not isinstance(raw_targets, list):
                return 1, "REJECTED: `targets` must be a list of relative file/directory paths."
            safe_targets: list[str] = []
            for t in raw_targets[:25]:
                rp = resolve_safe_repo_path(cwd, str(t), must_exist=True)
                safe_targets.append(str(rp.relative_to(cwd)))

            k_filter = str(payload.get("k_filter", "")).strip()
            if k_filter and not K_FILTER_RE.match(k_filter):
                return 1, f"REJECTED: unsafe `k_filter` characters: `{k_filter}`"

            env = host_breakout_env([
                cwd / ".venv" / "bin",
                cwd / "venv" / "bin",
                cwd / "node_modules" / ".bin",
            ])
            py_bin = shutil.which("python3", path=env.get("PATH")) or sys.executable
            pytest_bin = shutil.which("pytest", path=env.get("PATH"))
            uv_bin = shutil.which("uv", path=env.get("PATH"))

            if runner_kind == "auto":
                if any(t.endswith((".js", ".mjs", ".cjs")) for t in safe_targets):
                    runner_kind = "node_test"
                elif pytest_bin:
                    runner_kind = "pytest"
                else:
                    runner_kind = "unittest"

            cmd_list: list[str]
            if runner_kind == "pytest":
                cmd_list = [py_bin, "-m", "pytest", "-q"]
                if k_filter:
                    cmd_list += ["-k", k_filter]
                cmd_list += (["--"] + safe_targets) if safe_targets else []
            elif runner_kind == "uv_pytest":
                if not uv_bin:
                    return 1, "uv is not installed on host PATH."
                cmd_list = [uv_bin, "run", "pytest", "-q"]
                if k_filter:
                    cmd_list += ["-k", k_filter]
                cmd_list += (["--"] + safe_targets) if safe_targets else []
            elif runner_kind == "unittest":
                if safe_targets:
                    cmd_list = [py_bin, "-m", "unittest", "-v"]
                    if k_filter:
                        cmd_list += ["-k", k_filter]
                    cmd_list += safe_targets
                else:
                    cmd_list = [py_bin, "-m", "unittest", "discover", "-s", ".", "-v"]
                    if k_filter:
                        cmd_list += ["-k", k_filter]
            elif runner_kind == "node_test":
                node_bin = shutil.which("node", path=env.get("PATH"))
                if not node_bin:
                    return 1, "node is not installed on host PATH."
                cmd_list = [node_bin, "--test"] + (["--"] + safe_targets if safe_targets else [])
            elif runner_kind == "npm_test":
                npm_bin = shutil.which("npm", path=env.get("PATH"))
                if not npm_bin:
                    return 1, "npm is not installed on host PATH."
                cmd_list = [npm_bin, "test"] + (["--"] + safe_targets if safe_targets else [])
            elif runner_kind == "go_test":
                go_bin = shutil.which("go", path=env.get("PATH"))
                if not go_bin:
                    return 1, "go is not installed on host PATH."
                cmd_list = [go_bin, "test"] + (["-run", k_filter] if k_filter else []) + (safe_targets or ["./..."])
            elif runner_kind == "cargo_test":
                cargo_bin = shutil.which("cargo", path=env.get("PATH"))
                if not cargo_bin:
                    return 1, "cargo is not installed on host PATH."
                cmd_list = [cargo_bin, "test"] + (["--", k_filter] if k_filter else [])
            else:
                return 1, f"Unsupported `runner`: `{runner_kind}`."

            tlog = self.log_dir / f"test_target_{req_id}.log"
            rc_t, out_t = run_cmd_stages_bounded(cmd_list, cwd, tlog, timeout=self.cmd_timeout, env=env)
            return rc_t, f"Host-Breakout Targeted Test (`{' '.join(cmd_list)}`) -> exit {rc_t}:\n{out_t}"

        if action == "quick_verify":
            cwd = self.resolve_execution_cwd(str(payload.get("sub_id", "")))
            st = self.run_recipe_verify("quick", f"quick_req:{req_id}", target_cwd=cwd)
            return (0 if st["status"] == "PASS" else 1), f"QuickVerify on `{cwd.name}`: status={st['status']}\n\n{st.get('excerpt', '')}"

        if action == "sub_worktree":
            sub = str(payload.get("sub_action", "list")).strip().lower()
            if sub == "list":
                subs = self.active_sub_worktrees()
                return 0, json.dumps({"sub_worktrees": subs}, ensure_ascii=False, indent=2)

            sub_id = str(payload.get("sub_id", "")).strip()
            if not SUB_ID_RE.match(sub_id):
                return 1, f"REJECTED: `sub_id` must match `{SUB_ID_RE.pattern}`."
            sub_dir = (self.sub_root / sub_id).resolve()
            rc_pb, parent_branch_raw = sh_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo)
            parent_branch = parent_branch_raw.strip() if rc_pb == 0 else ""
            sub_branch = f"{(parent_branch if parent_branch and parent_branch != 'HEAD' else 'sub')}--sub-{sub_id}"
            if sub_dir.is_dir() and (sub_dir / ".git").exists():
                rc_sb, sb_raw = sh_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=sub_dir)
                if rc_sb == 0 and sb_raw.strip() and sb_raw.strip() != "HEAD":
                    sub_branch = sb_raw.strip()

            if sub == "create":
                if not parent_branch or parent_branch == "HEAD":
                    return 1, "SUB_WORKTREE_DETACHED_HEAD: Parent worktree is on detached `HEAD`; check out an explicit branch first."
                if sub_dir.exists():
                    return 1, f"Sub-worktree `{sub_id}` already exists at `{sub_dir}`."
                sub_branch = f"{parent_branch}--sub-{sub_id}"
                sh_git(["branch", "-D", sub_branch], cwd=self.repo)
                rc_w, out_w = sh_git(["worktree", "add", "-b", sub_branch, str(sub_dir), "HEAD"], cwd=self.repo)
                if rc_w != 0:
                    return 1, f"Failed creating sub-worktree `{sub_id}`:\n{out_w}"
                self.write_handoff_card()
                return 0, (
                    f"SUB_WORKTREE_CREATED: `{sub_id}`\n"
                    f"- Path: `{sub_dir}`\n"
                    f"- Branch: `{sub_branch}`\n"
                    f"Dispatch a dedicated subagent scoped strictly to `{sub_dir}`."
                )

            if sub == "merge":
                if not parent_branch or parent_branch == "HEAD":
                    return 1, "SUB_WORKTREE_DETACHED_HEAD: Parent worktree is on detached `HEAD`; check out an explicit branch first."
                if not sub_dir.is_dir() or not (sub_dir / ".git").exists():
                    return 1, f"Sub-worktree `{sub_id}` not found at `{sub_dir}`."
                tracked_main = list_tracked_files_z(self.repo)
                main_dirty = [
                    f"{xy} {rel}" for xy, rel, _ in parse_porcelain_z(self.repo, untracked_all=False)
                    if rel and (xy != "??" or not is_ignored_ephemeral_path(rel, tracked_main))
                ]
                if main_dirty:
                    return 1, "MERGE_REFUSED: Main worktree has uncommitted changes; commit or clean them first:\n" + "\n".join(main_dirty[:15])

                tracked_sub = list_tracked_files_z(sub_dir)
                sub_dirty = [
                    rel for xy, rel, _ in parse_porcelain_z(sub_dir, untracked_all=True)
                    if rel and (xy != "??" or not is_ignored_ephemeral_path(rel, tracked_sub))
                ]
                if sub_dirty:
                    sh_git(["add", "-A"], cwd=sub_dir)
                    ephem_sub = [p for p in list_staged_files_z(sub_dir) if p not in tracked_sub and is_ephemeral_cache_path(p)]
                    for idx_c in range(0, len(ephem_sub), 200):
                        sh_git(["reset", "HEAD", "--"] + ephem_sub[idx_c:idx_c + 200], cwd=sub_dir)
                    if list_staged_files_z(sub_dir):
                        rc_sc, out_sc = sh_git(["commit", "-m", f"chore(sub:{sub_id}): auto-commit subagent changes"], cwd=sub_dir)
                        if rc_sc != 0:
                            return 1, f"Failed committing sub-worktree `{sub_id}` changes:\n{out_sc}"

                msg = re.sub(r"[\r\n\0]+", " ", str(payload.get("msg", f"merge sub-worktree {sub_id}"))).strip()[:80]
                rc_m, out_m = sh_git(["merge", "--no-ff", "-m", f"chore({self.task_id}): {msg}", sub_branch], cwd=self.repo)
                if rc_m != 0:
                    sh_git(["merge", "--abort"], cwd=self.repo)
                    return 1, f"MERGE_CONFLICT_ABORTED (main worktree restored cleanly):\n{out_m}"

                if bool(payload.get("cleanup", True)):
                    sh_git(["worktree", "remove", "--force", str(sub_dir)], cwd=self.repo)
                    sh_git(["branch", "-d", sub_branch], cwd=self.repo)

                self.build_code_graph()
                self.write_handoff_card()
                return 0, f"SUB_WORKTREE_MERGED: `{sub_id}` (`{sub_branch}`) merged cleanly into `{parent_branch}`.\n{out_m}"

            if sub == "remove":
                rc_r, out_r = sh_git(["worktree", "remove", "--force", str(sub_dir)], cwd=self.repo)
                sh_git(["branch", "-D", sub_branch], cwd=self.repo)
                self.write_handoff_card()
                return rc_r, f"Removed sub-worktree `{sub_id}`: {out_r or 'OK'}"

            return 1, f"Unknown sub_worktree `sub_action`: `{sub}`"

        if action == "mark_epoch":
            ep = self.ensure_epoch_initialized(reset_epoch=True)
            return 0, f"EPOCH_MARKED at HEAD `{ep['epoch_head'][:12]}` (pre_staged={ep['pre_existing_staged']})."

        if action in {"rollback_epoch", "safe_rollback"}:
            ep = self.ensure_epoch_initialized(reset_epoch=False)
            partial = self.partial_staged_files()
            if partial:
                return 1, f"STAGED_CONFLICT: Partial staged files `{partial}` detected; rollback aborted to preserve manual `git add -p` hunks."
            active_pre_staged = self._active_pre_existing_staged(ep)
            curr_staged = set(self.current_staged_files())
            if active_pre_staged:
                return 1, f"STAGED_CONFLICT: Pre-existing manual staged files `{active_pre_staged}` present; rollback aborted."

            tracked_pre_rb = list_tracked_files_z(self.repo)
            dirty_rels = sorted(
                set(
                    rel.rstrip("/") for xy, rel, _ in parse_porcelain_z(self.repo, untracked_all=True)
                    if rel and rel.rstrip("/") and (xy != "??" or not is_ignored_ephemeral_path(rel.rstrip("/"), tracked_pre_rb))
                )
            )
            archivable_rels = [
                rel for rel in dirty_rels
                if (self.repo / rel).exists() or (self.repo / rel).is_symlink()
            ]

            bak_tar = self.bak_dir / f"epoch_rollback_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}.tar"
            saved_in_tar = 0
            if archivable_rels:
                try:
                    with tarfile.open(bak_tar, "w") as tf:
                        for rel in archivable_rels:
                            fp = self.repo / rel
                            is_real_dir = fp.is_dir() and not fp.is_symlink()
                            tf.add(str(fp), arcname=rel, recursive=is_real_dir)
                            saved_in_tar += 1
                    with tarfile.open(bak_tar, "r") as tf_verify:
                        archived_names = {n.rstrip("/") for n in tf_verify.getnames()}
                except Exception as exc:
                    return 1, f"ROLLBACK_BACKUP_FAILED: Could not create verified backup `{bak_tar.name}` ({exc}); worktree left untouched."
                if saved_in_tar != len(archivable_rels) or (set(archivable_rels) - archived_names):
                    return 1, f"ROLLBACK_BACKUP_FAILED: Backup count mismatch for `{bak_tar.name}`; worktree left untouched."

            if curr_staged:
                sh_git(["reset", "HEAD"], cwd=self.repo)
            sh_git(["checkout", "--", "."], cwd=self.repo)

            pre_untracked = set(ep.get("pre_existing_untracked") or [])
            pre_dirs = set(ep.get("pre_existing_dirs") or [])
            tracked_set = list_tracked_files_z(self.repo)
            protected_prefixes = tuple(f"{p}/" for p in (tracked_set | pre_untracked))
            removed_untracked: list[str] = []
            candidate_parents: set[pathlib.Path] = set()

            post_untracked = set(list_untracked_files_z(self.repo))
            for xy, rel_p, _ in parse_porcelain_z(self.repo, untracked_all=True):
                if xy == "??" and rel_p:
                    post_untracked.add(rel_p.rstrip("/"))

            for rel in sorted(post_untracked):
                if not rel or is_ephemeral_cache_path(rel) or rel in pre_untracked or rel in tracked_set:
                    continue
                fp = self.repo / rel
                if fp.is_file() or fp.is_symlink():
                    fp.unlink(missing_ok=True)
                    removed_untracked.append(rel)
                    candidate_parents.add(fp.parent)
                elif fp.is_dir() and not fp.is_symlink():
                    if rel not in pre_dirs and not any(tp.startswith(f"{rel}/") for tp in (tracked_set | pre_untracked)):
                        shutil.rmtree(fp, ignore_errors=True)
                        removed_untracked.append(rel + "/")
                        candidate_parents.add(fp.parent)

            visited_dirs: set[pathlib.Path] = set()
            for pdir in sorted(candidate_parents, key=lambda x: len(x.parts), reverse=True):
                cur = pdir
                while cur != self.repo and self.repo in cur.parents and cur not in visited_dirs:
                    visited_dirs.add(cur)
                    rel_dir = str(cur.relative_to(self.repo))
                    if rel_dir in pre_dirs or any(pfx.startswith(f"{rel_dir}/") for pfx in protected_prefixes):
                        break
                    try:
                        cur.rmdir()
                    except OSError:
                        break
                    cur = cur.parent

            self.build_code_graph()
            self.write_handoff_card()
            return 0, (
                f"EPOCH_ROLLED_BACK cleanly (backup saved: `{bak_tar.name}`, {saved_in_tar} files archived).\n"
                f"Removed newly created untracked files: {removed_untracked or 'none'}"
            )

        if action == "verify":
            if "verify_cmd" in payload:
                return 1, "SECURITY_REJECTED: Custom `verify_cmd` forbidden. Use `recipe_id`: `full` or `quick`, or `action='test_target'`."
            rid = str(payload.get("recipe_id", "full")).strip() or "full"
            if rid not in self.recipes:
                return 1, f"Unknown recipe_id `{rid}`."
            cwd = self.resolve_execution_cwd(str(payload.get("sub_id", "")))
            st = self.run_recipe_verify(rid, f"verify_req:{req_id}", target_cwd=cwd)
            if cwd == self.repo:
                self.build_code_graph()
            return (0 if st["status"] == "PASS" else 1), (
                f"Verify ({rid}) on `{cwd.name}`: status={st['status']}, run_id={st['run_id']}, tree={st['tree_hash']}\n\n"
                f"{st.get('excerpt', '')}"
            )

        if action == "checkpoint":
            ep = self.ensure_epoch_initialized(reset_epoch=False)
            partial = self.partial_staged_files()
            if partial:
                return 1, (
                    f"STAGED_CONFLICT: Files `{partial}` have both staged and unstaged hunks (`git add -p`). "
                    "Commit or unstage manual partial index hunks first."
                )
            active_pre_staged = self._active_pre_existing_staged(ep)
            if active_pre_staged:
                return 1, (
                    f"STAGED_CONFLICT: Pre-existing manually staged files `{active_pre_staged}` detected from before this batch. "
                    "Handle manual staged changes first."
                )
            subs = self.active_sub_worktrees()
            if subs:
                return 1, f"CHECKPOINT_REFUSED: Active unmerged sub_worktrees `{[s['sub_id'] for s in subs]}` exist. Merge or remove them first."

            tracked_before_cp = list_tracked_files_z(self.repo)
            dirty = [
                rel for xy, rel, _ in parse_porcelain_z(self.repo, untracked_all=True)
                if rel and (xy != "??" or not is_ignored_ephemeral_path(rel, tracked_before_cp))
            ]
            if not dirty:
                return 1, "CHECKPOINT_REFUSED: Worktree is clean; no edits to commit."

            is_unverified_recipe = self.recipes["full"].lower() in {"", "none", "skip"}
            ok_wt, wt_msg = self.is_fresh_full_pass()
            if not ok_wt and not (self.allow_unverified_commit and is_unverified_recipe):
                return 1, f"CHECKPOINT_REFUSED: {wt_msg}"

            rc_pre, pre_head = sh_git(["rev-parse", "HEAD"], cwd=self.repo)
            if rc_pre != 0:
                return 1, f"Cannot read HEAD: {pre_head}"

            raw_msg = re.sub(r"[\r\n\0]+", " ", str(payload.get("msg", "batch update"))).strip()
            msg = raw_msg[:80] or "batch update"

            rc_a, out_a = sh_git(["add", "-A"], cwd=self.repo)
            if rc_a != 0:
                return rc_a, f"git add -A failed: {out_a}"
            ephem_staged = [
                p for p in self.current_staged_files()
                if p not in tracked_before_cp and is_ephemeral_cache_path(p)
            ]
            for idx_c in range(0, len(ephem_staged), 200):
                sh_git(["reset", "HEAD", "--"] + ephem_staged[idx_c:idx_c + 200], cwd=self.repo)

            rc_c, out_c = sh_git(["commit", "-m", f"chore({self.task_id}): {msg}"], cwd=self.repo)
            if rc_c != 0:
                sh_git(["reset", "HEAD"], cwd=self.repo)
                return rc_c, f"git commit failed: {out_c}"

            _, new_head = sh_git(["rev-parse", "HEAD"], cwd=self.repo)
            env_mode = "UNVERIFIED"
            if not is_unverified_recipe:
                snap_ok, new_head, env_mode, snap_detail = verify_committed_head_snapshot(
                    self.repo,
                    self.state,
                    self.recipes["full"],
                    deps_cmd=self.deps_cmd,
                    main_repo=self.main_repo,
                    timeout=self.cmd_timeout,
                )
                if not snap_ok:
                    sh_git(["reset", "--soft", pre_head], cwd=self.repo)
                    sh_git(["reset", "HEAD"], cwd=self.repo)
                    return 1, (
                        f"COMMIT_SNAPSHOT_VERIFY_FAILED (rolled back to `{pre_head[:12]}`!): "
                        f"Hermetic exported commit `{new_head[:12]}` [{env_mode}] failed `{self.recipes['full']}` "
                        f"(missing uncommitted or gitignored dependency?).\n\n{snap_detail}"
                    )

            self.ensure_epoch_initialized(reset_epoch=True)
            self.build_code_graph()
            self.write_walkthrough_artifact(new_head, env_mode)
            self.write_handoff_card()
            if is_unverified_recipe:
                return 0, f"COMMIT_SAVED_UNVERIFIED (WARNING: `--verify` is none):\n{out_c}"
            return 0, f"COMMIT_VERIFIED_AND_SAVED [{env_mode}] (WALKTHROUGH.md updated):\n{out_c}"

        return 1, f"Unsupported V3 action: `{action}`"

    def poll_once(self) -> int:
        processed = 0
        if self.ctl.is_symlink() or self.req_dir.is_symlink() or self.res_dir.is_symlink():
            return 0
        for req_file in sorted(self.req_dir.glob("*.json")):
            fname = req_file.name
            if req_file.is_symlink():
                req_id = extract_clean_req_id(fname, None)
                req_file.unlink(missing_ok=True)
                self.next_seq_info(bump=True, used_req_id=req_id)
                self.write_receipt(req_id, "symlink_rejected", 1, f"SECURITY_REJECTED: CTL_SYMLINK_FORBIDDEN on `{fname}`.")
                self.write_handoff_card()
                processed += 1
                continue
            try:
                st = req_file.stat()
            except OSError:
                continue
            if time.time() - st.st_mtime < 0.12:
                continue
            t_start = time.monotonic()
            try:
                parsed = json.loads(req_file.read_text(encoding="utf-8"))
            except Exception as exc:
                prev_sz, t0 = self.partial_watch.get(fname, (st.st_size, time.monotonic()))
                if st.st_size != prev_sz:
                    self.partial_watch[fname] = (st.st_size, time.monotonic())
                    continue
                self.partial_watch[fname] = (st.st_size, t0)
                if time.monotonic() - t0 < 2.0:
                    continue
                self.partial_watch.pop(fname, None)
                req_id = extract_clean_req_id(fname, None)
                req_file.replace(self.dead_dir / f"{req_id}_{uuid.uuid4().hex[:6]}.bad")
                self.next_seq_info(bump=True, used_req_id=req_id)
                self.write_receipt(req_id, "parse_error", 1, f"Malformed JSON: {exc}")
                self.write_handoff_card()
                self.log_event(f"req={req_id} action=parse_error rc=1 | Malformed JSON")
                processed += 1
                continue

            self.partial_watch.pop(fname, None)
            if not isinstance(parsed, dict):
                req_id = extract_clean_req_id(fname, None)
                req_file.replace(self.dead_dir / f"{req_id}_{uuid.uuid4().hex[:6]}.notdict")
                self.next_seq_info(bump=True, used_req_id=req_id)
                self.write_receipt(req_id, "schema_error", 1, "Request root must be a JSON object {...}.")
                self.write_handoff_card()
                processed += 1
                continue

            req_id = extract_clean_req_id(fname, parsed)
            p_hash = canonical_payload_hash(parsed)
            idx = self.load_index()
            prior = idx["requests"].get(req_id)
            if prior is not None:
                req_file.replace(self.done_dir / f"dup_{req_id}_{uuid.uuid4().hex[:6]}.json")
                if prior.get("payload_hash") == p_hash:
                    self.restore_public_receipt_from_private(req_id, prior)
                    self.log_event(f"req={req_id} action={prior.get('action')} rc={prior.get('rc')} (idempotent replay restored)")
                else:
                    _, suggested = self.next_seq_info(bump=False)
                    col_act = str(parsed.get("action", "collision"))
                    self.write_receipt(
                        req_id, col_act, 1,
                        f"ID_COLLISION_REJECTED: `{req_id}` already belongs to completed `{prior.get('action')}` (EXIT `{prior.get('rc')}`). "
                        f"Send this new `{col_act}` request with fresh `request_id`: `{suggested}`.",
                    )
                    self.write_handoff_card()
                    self.log_event(f"req={req_id} action={col_act} rc=1 | ID_COLLISION_REJECTED -> suggest {suggested}")
                processed += 1
                continue

            inflight_path = self.inflight_dir / f"{req_id}.json"
            req_file.replace(inflight_path)
            self.next_seq_info(bump=True, used_req_id=req_id)
            act_name = str(parsed.get("action", "unknown"))
            try:
                rc, out = self.execute_payload(req_id, parsed)
            except Exception as exc:
                rc, out = 1, f"Unhandled error: {exc}"
            self.save_private_receipt(req_id, p_hash, act_name, rc, out)
            self.write_receipt(req_id, act_name, rc, out)
            inflight_path.replace(self.done_dir / f"{req_id}_{uuid.uuid4().hex[:6]}.json")
            self.write_handoff_card()
            elapsed_ms = int((time.monotonic() - t_start) * 1000)
            first_ln = (out.splitlines()[0] if out else "")[:90]
            self.log_event(f"req={req_id} action={act_name} rc={rc} ({elapsed_ms}ms) | {first_ln}")
            processed += 1
        return processed
