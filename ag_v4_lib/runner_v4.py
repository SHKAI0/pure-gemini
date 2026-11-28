"""Core V4Runner orchestrating kqueue zero-idle loop, FastTreeHasher, SQLite AST+FTS5+Memory, UI Probe, Review Board & merge-tree preflight."""
from __future__ import annotations

import ast
import hashlib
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

from .activity import ActivityError, operation_lease

from .platform_compat import IS_WINDOWS, hidden_subprocess_kwargs, is_symlink_or_junction, lock_file, safe_replace, unlock_file

from .git_ops import (
    EPHEMERAL_CACHE_DIRS,
    FastTreeHasher,
    atomic_write_json,
    bytes_hash,
    canonical_payload_hash,
    ensure_safe_ctl_path,
    host_breakout_env,
    is_ephemeral_cache_path,
    is_ignored_ephemeral_path,
    list_all_verify_inputs,
    list_staged_files_z,
    list_tracked_files_z,
    list_untracked_files_z,
    load_json_dict,
    normalize_isolation_config,
    parse_porcelain_z,
    preflight_merge_tree,
    resolve_safe_repo_path,
    run_cmd_stages_bounded,
    safe_ctl_write_bytes,
    sh_git,
    validate_layout_dirs,
    verify_committed_head_snapshot,
)
from .kqueue_watcher import KqueueWorkspaceWatcher, read_complete_json_fast
from .review_board import (
    export_diff_bundle,
    generate_review_diff_html,
    load_review_feedback,
    resolve_review_feedback,
    save_review_feedback,
)
from .sqlite_index import (
    CODE_MAP_EXTS,
    IncrementalCodeIndex,
    PersistentRepoMemory,
    load_active_repo_rules,
)
from .ui_probe import probe_frontend_target
from .task_summary import TaskSummaryPublisher, build_task_summary, render_task_summary
from .project_tasks import project_task_change_token
from .request_metrics import record_request_event

REQ_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
SUB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
K_FILTER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.* ()\[\]/-]{0,79}$")
MAX_RECEIPT_CHARS = 32000


def extract_clean_req_id(fname: str, parsed: dict | None = None) -> str:
    stem = fname[:-5] if fname.endswith(".json") else fname
    stem = stem[4:] if stem.startswith("req_") else stem
    raw_id = str((parsed or {}).get("request_id") or stem).strip()
    return raw_id if REQ_ID_RE.match(raw_id) else (re.sub(r"[^A-Za-z0-9_.-]", "_", raw_id)[:64] or f"r_{uuid.uuid4().hex[:8]}")


class V4Runner:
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
        chrome_bin: str = "",
        main_repo: pathlib.Path | None = None,
        workspaces_root: pathlib.Path | None = None,
        state_root: pathlib.Path | None = None,
        task_id: str = "t1",
        allow_unverified_commit: bool = False,
        cmd_timeout: float = 240.0,
        force_rebind: bool = False,
        quiet: bool = False,
        isolation: str = "host",
        container_image: str = "",
    ):
        if is_symlink_or_junction(ctl_dir):
            raise ValueError(f"CTL_SYMLINK_FORBIDDEN: `--ctl` ({ctl_dir}) must not be a symlink.")
        self.isolation, self.container_image = normalize_isolation_config(isolation, container_image)
        self.repo = worktree.resolve()
        self.ctl = ctl_dir.resolve()
        self.state = state_dir.resolve()
        self.main_repo = main_repo.resolve() if main_repo else None
        self.workspaces_root = workspaces_root.resolve() if workspaces_root else None
        self.state_root = state_root.resolve() if state_root else self.state.parent.resolve()
        validate_layout_dirs(self.repo, self.ctl, self.state, self.main_repo, self.workspaces_root)

        rc_gd, git_dir_raw = sh_git(["rev-parse", "--git-dir"], cwd=self.repo)
        if rc_gd != 0 or not git_dir_raw:
            raise ValueError(f"`--repo` ({self.repo}) is not a valid Git worktree: {git_dir_raw}")
        self.git_dir = (self.repo / git_dir_raw).resolve()

        rc_cd, common_dir_raw = sh_git(["rev-parse", "--git-common-dir"], cwd=self.repo)
        self.git_common_dir = (self.repo / common_dir_raw).resolve() if (rc_cd == 0 and common_dir_raw) else self.git_dir
        self.repo_identity = str(self.main_repo) if self.main_repo else str(self.git_common_dir)

        self.sub_root = self.ctl.parent / "sub_worktrees"
        self.recipes = {
            "full": verify_cmd.strip() or "none",
            "quick": (quick_verify_cmd.strip() if quick_verify_cmd.strip() != "none" else verify_cmd.strip()) or "none",
        }
        self.deps_cmd = deps_cmd.strip()
        self.diag_cmd = diag_cmd.strip()
        self.dev_hint = dev_cmd.strip()
        self.chrome_bin = chrome_bin.strip()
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

        for ctl_sub in (self.req_dir, self.res_dir, self.art_dir):
            ensure_safe_ctl_path(self.ctl, ctl_sub)
        for d in (
            self.req_dir, self.res_dir, self.art_dir, self.sub_root,
            self.inflight_dir, self.done_dir, self.dead_dir, self.bak_dir,
            self.log_dir, self.priv_res_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        self._lock_fhs: list = []
        self.code_index: IncrementalCodeIndex | None = None
        self.repo_memory: PersistentRepoMemory | None = None
        self.tree_hasher = FastTreeHasher()
        self._last_graph: dict[str, dict] = {}
        self._task_summary_publisher = TaskSummaryPublisher(self.ctl)

        ctl_lock = pathlib.Path(tempfile.gettempdir()) / f"agv4_ctl_{bytes_hash(str(self.ctl).encode('utf-8'))[:16]}.lock"
        lock_targets = [
            (self.state / "runner.lock", f"state directory {self.state}"),
            (self.git_dir / "pure_gemini_v4.lock", f"repo worktree {self.repo}"),
            (ctl_lock, f"ctl directory {self.ctl}"),
        ]
        try:
            for lpath, label in lock_targets:
                lpath.parent.mkdir(parents=True, exist_ok=True)
                fh = lpath.open("a+", encoding="utf-8")
                try:
                    lock_file(fh, blocking=False)
                except BlockingIOError:
                    fh.close()
                    raise RuntimeError(f"Another V4 runner already holds lock on {label} ({lpath})!")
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
                    "repo_identity": self.repo_identity,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                },
            )
            self.code_index = IncrementalCodeIndex(self.state / "code_index.db")
            self.repo_memory = PersistentRepoMemory(self.state_root, self.repo_identity)
        except Exception:
            self.close()
            raise

        sh_git(["config", "core.untrackedCache", "true"], cwd=self.repo)
        self.ensure_base_head_recorded()
        self.ensure_epoch_initialized()
        self.partial_watch: dict[str, tuple[int, float]] = {}
        self.recover_interrupted_inflight()

    def close(self) -> None:
        publisher = getattr(self, '_task_summary_publisher', None)
        locks = getattr(self, '_lock_fhs', [])
        if publisher is not None and locks and all(not handle.closed for handle in locks):
            try:
                if publisher.pending:
                    with operation_lease(self.state_root, 'flush_task_summary'):
                        publisher.flush()
            except (ActivityError, OSError, ValueError, RuntimeError):
                pass  # A dated snapshot cannot prevent releasing ownership.
        if getattr(self, "code_index", None) is not None:
            self.code_index.close()
            self.code_index = None
        if getattr(self, "repo_memory", None) is not None:
            self.repo_memory.close()
            self.repo_memory = None
        for fh in reversed(getattr(self, "_lock_fhs", [])):
            if not fh.closed:
                unlock_file(fh)
                fh.close()
        self._lock_fhs = []

    def log_event(self, msg: str) -> None:
        if not self.quiet:
            print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    def current_tree_hash(self, cwd: pathlib.Path | None = None) -> str:
        target = (cwd or self.repo).resolve()
        if target == self.repo:
            return self.tree_hasher.compute(self.repo, self.git_dir)
        return FastTreeHasher().compute(target, None)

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

    def current_dirty_files(self, cwd: pathlib.Path | None = None) -> list[str]:
        cwd = cwd or self.repo
        tracked = list_tracked_files_z(cwd)
        rels: list[str] = []
        for xy, rel_p, _ in parse_porcelain_z(cwd, untracked_all=True):
            if rel_p and (xy != "??" or not is_ignored_ephemeral_path(rel_p, tracked)):
                rels.append(rel_p)
        return sorted(set(rels))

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
                d.relative_to(self.repo).as_posix()
                for d in self.repo.rglob("*")
                if d.is_dir() and not d.is_symlink() and not is_ephemeral_cache_path(d.relative_to(self.repo).as_posix())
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

    def save_private_receipt(self, req_id: str, p_hash: str, action: str, rc: int, full_out: str,
                             *, supervisor_only: bool = False) -> dict:
        body = full_out[:MAX_RECEIPT_CHARS]
        rec = {
            "req_id": req_id,
            "payload_hash": p_hash,
            "action": action,
            "rc": rc,
            "body": body,
            "completed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if supervisor_only:
            rec["supervisor_only"] = True
        atomic_write_json(self.priv_res_dir / f"{req_id}.json", rec)
        self._index_receipt(rec)
        return rec

    def _index_receipt(self, rec: dict) -> None:
        idx = self.load_index()
        entry = {k: rec[k] for k in ("payload_hash", "action", "rc", "completed_at")}
        entry["receipt_file"] = f"{rec['req_id']}.json"
        if rec.get("supervisor_only"):
            entry["supervisor_only"] = True
        idx["requests"][rec["req_id"]] = entry
        self.save_index(idx)

    def _completed_result(self, req_id: str, p_hash: str, action: str) -> tuple[int, str] | None:
        prior = self.load_index()["requests"].get(req_id)
        path = self.priv_res_dir / f"{req_id}.json"
        if prior is None and not path.exists() and not path.is_symlink():
            return None
        if prior is not None and prior.get("payload_hash") != p_hash:
            return 1, "ID_COLLISION_REJECTED: use a fresh request_id."
        rec = load_json_dict(path, {})
        if rec.get("req_id") == req_id and rec.get("payload_hash") != p_hash:
            return 1, "ID_COLLISION_REJECTED: use a fresh request_id."
        if (rec.get("req_id") != req_id or rec.get("payload_hash") != p_hash
                or rec.get("action") != action or type(rec.get("rc")) is not int
                or not isinstance(rec.get("body"), str) or not isinstance(rec.get("completed_at"), str)):
            return 1, "RECEIPT_MISMATCH: could not verify the saved slot result."
        if prior is None:
            self._index_receipt(rec)
        return rec["rc"], rec["body"]

    def restore_public_receipt_from_private(self, req_id: str, idx_entry: dict) -> bool:
        rfile = self.priv_res_dir / str(idx_entry.get("receipt_file") or f"{req_id}.json")
        priv = load_json_dict(rfile, {})
        if idx_entry.get("supervisor_only") or priv.get("supervisor_only"):
            self.write_receipt(req_id, "retry", 1, "PRIVATE_RECEIPT: retry through the supervisor.")
            return True
        if ("body" in priv and priv.get("req_id") == req_id
                and priv.get("payload_hash") == idx_entry.get("payload_hash")):
            self.write_receipt(req_id, str(priv.get("action", idx_entry.get("action", "retry"))), int(priv.get("rc", idx_entry.get("rc", 0))), str(priv["body"]))
            return True
        return False

    def recover_interrupted_inflight(self) -> None:
        seq_data = load_json_dict(self.seq_path, {"seq": 1, "base_head": None, "active_nonce": None, "interrupted": []})
        interrupted = list(seq_data.get("interrupted", []))
        changed = False
        # Origin is encoded by the private directory, never a mailbox payload field.
        for directory, supervisor_only in ((self.inflight_dir, False),
                                           (self.inflight_dir / "supervisor", True)):
            for inf in sorted(directory.glob("*.json")):
                journal = load_json_dict(inf, {})
                parsed = journal.get("request", {}) if supervisor_only else journal
                if not isinstance(parsed, dict):
                    parsed = {}
                req_id = inf.stem if supervisor_only else extract_clean_req_id(inf.name, parsed)
                if supervisor_only and not REQ_ID_RE.fullmatch(req_id):
                    continue
                act = str(parsed.get("action", "unknown"))
                p_hash = canonical_payload_hash(parsed)
                if supervisor_only and (journal.get("payload_hash") != p_hash
                                        or parsed.get("request_id") != req_id):
                    # Leave the private claim in place; malformed evidence must not authorize a retry.
                    continue
                result = self._completed_result(req_id, p_hash, act)
                if result is None:
                    body = (f"INTERRUPTED_ON_RESTART: `{req_id}` ({act}) stopped before completion. "
                            "Check `git status` in worktree before retrying with a fresh `request_id`.")
                    self.save_private_receipt(req_id, p_hash, act, 1, body, supervisor_only=supervisor_only)
                    interrupted.append(f"{req_id}({act})")
                    dest = self.dead_dir / f"interrupted_{req_id}_{uuid.uuid4().hex[:6]}.json"
                else:
                    dest = self.done_dir / f"recovered_{req_id}_{uuid.uuid4().hex[:6]}.json"
                if not supervisor_only:
                    prior = self.load_index()["requests"].get(req_id, {})
                    if prior.get("payload_hash") == p_hash:
                        self.restore_public_receipt_from_private(req_id, prior)
                    elif result is not None:
                        self.write_receipt(req_id, act, *result)
                safe_replace(inf, dest)
                changed = True
        if changed:
            seq_data["interrupted"] = interrupted[-20:]
            atomic_write_json(self.seq_path, seq_data)
            self.write_handoff_card()

    def build_code_graph(self) -> tuple[dict[str, dict], list[str], dict[str, int]]:
        assert self.code_index is not None
        rel_files = list_all_verify_inputs(self.repo)
        graph, syn_errors, stats = self.code_index.sync_worktree(self.repo, rel_files)
        self._last_graph = graph
        curr_th = self.current_tree_hash()
        lines = [
            "# INCREMENTAL AST & BIDIRECTIONAL DEPENDENCY GRAPH (`CODE_GRAPH.md`)",
            f"- Worktree: `{self.repo}`",
            f"- TreeHash: `{curr_th}` | Updated: `{time.strftime('%Y-%m-%d %H:%M:%S')}`",
            f"- SQLite WAL Incremental Stats: `files={stats['total_files']}`, `cache_hits={stats['cache_hits']}`, `reparsed={stats['reparsed']}`, `elapsed={stats['elapsed_ms']}ms`",
            f"- Syntax Errors: `{len(syn_errors)}`\n",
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
        safe_ctl_write_bytes(self.ctl, self.ctl / "CODE_GRAPH.md", "\n".join(lines).encode("utf-8"), mode=0o644)
        try:
            from .code_intelligence import build_compact_code_map

            compact_md = build_compact_code_map(graph, self.current_dirty_files(), tree_hash=curr_th)
            safe_ctl_write_bytes(self.ctl, self.ctl / "CODE_MAP_COMPACT.md", compact_md.encode("utf-8"), mode=0o644)
        except Exception:
            pass
        return graph, syn_errors, stats

    def active_rules_and_memory_snippets(self) -> list[str]:
        dirty = self.current_dirty_files()
        rules = load_active_repo_rules(self.repo, dirty)
        if self.repo_memory is not None:
            recalled = self.repo_memory.recall("", active_files=dirty, limit=6)
            for item in recalled:
                rules.append(f"[Memory:{item['key_id']} (globs:{item['globs']})] {item['title']}: {item['rule']}")
        return rules

    def force_mark_verify_stale(self, reason: str) -> None:
        vst = load_json_dict(self.vstate_path, {})
        curr_hash = self.current_tree_hash()
        vst["status"] = "STALE"
        vst["stale_reason"] = reason
        vst["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        atomic_write_json(self.vstate_path, vst)
        _, diff_s = sh_git(["status", "-s"], cwd=self.repo)
        safe_ctl_write_bytes(
            self.ctl,
            self.ctl / "VERIFY_STATUS.md",
            (
                f"# VERIFY STATUS: STALE\n"
                f"- Reason: {reason}\n"
                f"- Current TreeHash: `{curr_hash}`\n\n"
                f"## Worktree Status\n```\n{diff_s or '(clean)'}\n```\n"
            ).encode("utf-8"),
            mode=0o644,
        )

    def mark_verify_stale_if_needed(self) -> bool:
        vst = load_json_dict(self.vstate_path, {})
        if vst.get("status") != "PASS":
            return False
        curr_hash = self.current_tree_hash()
        if vst.get("tree_hash") != curr_hash:
            self.force_mark_verify_stale(f"Previous PASS Run ID `{vst.get('run_id', 'N/A')}` invalidated by worktree/branch changes.")
            return True
        return False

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

    def write_task_summary(self) -> dict:
        """Return fresh metadata and coalesce its public file; caller owns slot locks."""
        if not self._lock_fhs or any(handle.closed for handle in self._lock_fhs):
            raise RuntimeError('Task summary requires an active slot-lock owner')
        ensure_safe_ctl_path(self.workspaces_root or self.ctl, self.ctl / 'TASK_STATUS.md')
        token = project_task_change_token(self.state)
        summary = build_task_summary(self.repo, self.ctl, self.state, self.state_root,
                                     current_tree_hash=self.current_tree_hash(), verify_recipe=self.recipes['full'])
        self._task_summary_publisher.publish(summary, token)
        return summary

    def refresh_task_summary_if_changed(self) -> bool:
        """Called by the existing idle poll, with no extra timer or worker."""
        try:
            if not self._lock_fhs or any(handle.closed for handle in self._lock_fhs):
                return False
            token = project_task_change_token(self.state)
            if not self._task_summary_publisher.needs_refresh(token):
                return False
            before = self._task_summary_publisher.last_write
            with operation_lease(self.state_root, 'refresh_task_summary'):
                self.write_task_summary()
            return self._task_summary_publisher.last_write != before
        except (ActivityError, OSError, ValueError):
            # Preserve the last dated snapshot when refresh cannot be admitted.
            return False

    def write_handoff_card(self) -> None:
        self.mark_verify_stale_if_needed()
        self.write_task_summary()
        seq_data = load_json_dict(self.seq_path, {"seq": 1, "base_head": None, "active_nonce": None, "interrupted": []})
        seq_num, next_id = self.next_seq_info(bump=False)
        base_head = self.ensure_base_head_recorded()
        _, branch = sh_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo)
        _, head_info = sh_git(["log", "-1", "--oneline"], cwd=self.repo)
        _, status_s = sh_git(["status", "-s"], cwd=self.repo)
        vstate = load_json_dict(self.vstate_path, {})
        subs = self.active_sub_worktrees()
        fb = load_review_feedback(self.ctl)
        rules_mem = self.active_rules_and_memory_snippets()
        interrupted = seq_data.get("interrupted") or []

        md = [
            "# V4.0 SESSION HANDOFF & WORKSPACE STATUS",
            f"- Direct Edit Worktree (`--repo`): `{self.repo}`",
            f"- Control Mailbox (`--ctl`): `{self.ctl}`",
            f"- Next Available `request_id`: `{next_id}` (then `{self.task_id}_{seq_num + 1:04d}`, ... NEVER reuse old IDs!)",
            f"- Branch: `{branch}` | Current HEAD: `{head_info}`",
            f"- Baseline Commit (`BASE_COMMIT`): `{base_head[:12] if base_head else 'N/A'}` (Interactive Diff: `ctl/REVIEW_DIFF.html`)",
            f"- Configured `full` Recipe: `{self.recipes['full']}` | Quick Recipe: `{self.recipes['quick']}` | Deps Recipe: `{self.deps_cmd or 'none (pure archive)'}`",
            f"- Execution Isolation: `{self.isolation}`" + (f" (`{self.container_image}`, `--network none`)" if self.isolation == "docker" else " (local user)"),
            f"- Latest Verify Status: `{vstate.get('status', 'UNVERIFIED')}` (run_id=`{vstate.get('run_id', 'N/A')}`)",
            f"- Line-Level Review Gate (`REVIEW_FEEDBACK.json`): `{'BLOCKED (' + str(len(fb['open_comments'])) + ' open)' if fb['blocks_checkpoint'] else 'CLEAR'}`",
            f"- UI / Dev Target Hint: `{self.dev_hint or 'none'}`",
            '- Task continuation snapshot: `TASK_STATUS.md` (refresh with `task_status`; never automatically retries commands)',
            f"- Active Subagent Worktrees: `{[s['sub_id'] for s in subs] or 'none'}`",
        ]
        if interrupted:
            md.append(f"- WARNING Interrupted Requests: `{interrupted}`")
        if fb["open_comments"]:
            md.append("\n## Open Line-Level Review Comments (`ctl/REVIEW_FEEDBACK.json`)")
            for c in fb["open_comments"][:15]:
                md.append(f"- `[{str(c.get('severity', 'must_fix')).upper()}]` (`{c.get('id', 'N/A')}`) `{c.get('file')}:{c.get('line')}` -> {c.get('body')}")
        if rules_mem:
            md.append("\n## Active Repo Rules (`.agents/rules`) & Recalled Persistent Memory")
            for rm in rules_mem[:10]:
                md.append(f"- {rm}")
        md.append(f"\n## Worktree Status\n```\n{status_s or '(clean)'}\n```\n")
        safe_ctl_write_bytes(self.ctl, self.ctl / "HANDOFF.md", "\n".join(md).encode("utf-8"), mode=0o644)

    def write_walkthrough_artifact(self, head_sha: str, env_mode: str) -> None:
        base_head = self.ensure_base_head_recorded()
        _, branch = sh_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo)
        has_range = bool(base_head and base_head != head_sha)
        _, log_out = sh_git(["log", "--oneline", f"{base_head}..{head_sha}"] if has_range else ["log", "-1", "--oneline"], cwd=self.repo)
        _, stat_out = sh_git(["diff", "--stat", base_head, head_sha] if has_range else ["show", "--stat", "--oneline", head_sha], cwd=self.repo)
        vst = load_json_dict(self.vstate_path, {})
        artifacts = sorted(p.name for p in self.art_dir.iterdir() if not p.is_symlink() and p.is_file()) if (not self.art_dir.is_symlink() and self.art_dir.is_dir()) else []

        lines = [
            "# VERIFIABLE DELIVERY WALKTHROUGH (`WALKTHROUGH.md`)",
            f"- Updated: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"- Branch: `{branch}` | Candidate HEAD: `{head_sha[:12]}` | Baseline: `{base_head[:12] if base_head else 'N/A'}`",
            f"- Hermetic Clean-Archive Gate: **PASSED** (`{env_mode}` via `{self.recipes['full']}`)",
            f"- Interactive Diff Workbench: `ctl/REVIEW_DIFF.html`",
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
            lines.append("## Human Merge & Line-Review Commands")
            lines.append(f"```bash\nopen {self.ctl / 'REVIEW_DIFF.html'}\ngit -C {self.repo} diff {base_head[:12]}..HEAD\n```\n")
        safe_ctl_write_bytes(self.ctl, self.ctl / "WALKTHROUGH.md", "\n".join(lines).encode("utf-8"), mode=0o644)

    def run_recipe_verify(self, recipe_id: str, trigger: str, target_cwd: pathlib.Path | None = None) -> dict:
        with operation_lease(self.state_root, 'recipe_verify'):
            return self._run_recipe_verify(recipe_id, trigger, target_cwd)

    def _run_recipe_verify(self, recipe_id: str, trigger: str, target_cwd: pathlib.Path | None = None) -> dict:
        recipe_id = recipe_id if recipe_id in self.recipes else "full"
        norm_cmd = self.recipes[recipe_id]
        cwd = (target_cwd or self.repo).resolve()
        is_main_wt = (cwd == self.repo)
        run_id = f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        pre_hash = self.current_tree_hash(cwd)
        vmd = self.ctl / "VERIFY_STATUS.md"

        if norm_cmd.lower() in {"", "none", "skip"}:
            st = {
                "run_id": run_id, "workspace": str(cwd), "recipe_id": recipe_id,
                "verify_cmd": "none", "tree_hash": pre_hash, "status": "UNVERIFIED",
                "exit_code": None, "trigger": trigger, "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            if is_main_wt:
                atomic_write_json(self.vstate_path, st)
                safe_ctl_write_bytes(self.ctl, vmd, f"# VERIFY STATUS: UNVERIFIED\n- Run ID: `{run_id}` | Tree: `{pre_hash}`\n".encode("utf-8"), mode=0o644)
                self.write_handoff_card()
            return st

        if is_main_wt:
            run_st = {
                "run_id": run_id, "workspace": str(cwd), "recipe_id": recipe_id,
                "verify_cmd": norm_cmd, "tree_hash": pre_hash, "status": "RUNNING",
                "exit_code": None, "trigger": trigger, "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            atomic_write_json(self.vstate_path, run_st)
            safe_ctl_write_bytes(self.ctl, vmd, f"# VERIFY STATUS: RUNNING (run_id=`{run_id}`)\n".encode("utf-8"), mode=0o644)

        log_path = self.log_dir / f"verify_{run_id}.log"
        request_match = (re.fullmatch(r'(?:verify_req|quick_req):([A-Za-z0-9_.-]{1,64})', trigger)
                         if isinstance(trigger, str) else None)
        metric_id = request_match[1] if request_match else f'verify_{run_id}'
        stage_started = time.monotonic_ns()
        from .secret_vault import load_project_secret_env, scrub_exact_secrets

        verify_env = host_breakout_env()
        vault_secrets = load_project_secret_env(self.state_root, self.state.name)
        if vault_secrets and self.isolation != "docker":
            verify_env.update(vault_secrets)
        try:
            rc, excerpt = run_cmd_stages_bounded(
                norm_cmd,
                cwd,
                log_path,
                timeout=self.cmd_timeout,
                env=verify_env,
                isolation=self.isolation,
                container_image=self.container_image,
            )
            excerpt = scrub_exact_secrets(excerpt)
            if rc != 0:
                from .code_intelligence import dehydrate_error_output

                summary_err = dehydrate_error_output(excerpt)
                if summary_err:
                    excerpt = summary_err + "\n\n---\n" + excerpt
        finally:
            record_request_event(self.state, metric_id, 'stage_end',
                                 duration_ns=time.monotonic_ns() - stage_started, stage=recipe_id)
        post_hash = self.current_tree_hash(cwd)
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
            safe_ctl_write_bytes(
                self.ctl,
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
            return False, f"Status is `{st.get('status', 'NOT_RUN')}`, not `PASS` ({st.get('stale_reason', '')})."
        if st.get("workspace") != str(self.repo) or st.get("verify_cmd") != full_cmd:
            return False, "Workspace or recipe mismatch."
        curr = self.current_tree_hash()
        return (True, f"PASS (run_id={st.get('run_id')})") if st.get("tree_hash") == curr else (False, "STALE: code changed since last `full` verify.")

    def write_receipt(self, req_id: str, action: str, rc: int, body: str, *, request_hash: str = "") -> None:
        from .secret_vault import scrub_exact_secrets

        body = scrub_exact_secrets(body)
        _, next_id = self.next_seq_info(bump=False)
        if not request_hash:
            saved = load_json_dict(self.priv_res_dir / f'{req_id}.json', {})
            if saved.get('req_id') == req_id and saved.get('action') == action:
                request_hash = saved.get('payload_hash', '')
        hash_line = f'- RequestHash: `{request_hash}`\n' if isinstance(request_hash, str) and re.fullmatch(r'[0-9a-f]{32}', request_hash) else ''
        st = load_json_dict(self.vstate_path, {})
        v_st = st.get("status", "UNVERIFIED")
        if v_st == "PASS" and (st.get("tree_hash") != self.current_tree_hash() or st.get("verify_cmd") != self.recipes["full"]):
            v_st = "STALE"
        txt = (
            f"# RECEIPT: `{req_id}` | ACTION: `{action}` | EXIT: `{rc}`\n"
            f"- FullVerifyStatus: `{v_st}` | NextRequestId: `{next_id}`\n{hash_line}\n"
            f"```\n{body[:MAX_RECEIPT_CHARS]}\n```\n"
        )
        safe_ctl_write_bytes(self.ctl, self.res_dir / f"res_{req_id}.md", txt.encode("utf-8"), mode=0o644)
        record_request_event(self.state, req_id, 'receipt_publish')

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

    @staticmethod
    def _resolve_sub_worktree_branch(sub_dir: pathlib.Path, fallback_branch: str) -> str:
        if sub_dir.is_dir() and (sub_dir / ".git").exists():
            rc_b, br_raw = sh_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=sub_dir)
            br = br_raw.strip()
            if rc_b == 0 and br and br != "HEAD":
                return br
        return fallback_branch

    def _auto_commit_sub_worktree_if_dirty(self, sub_id: str, sub_dir: pathlib.Path) -> tuple[bool, str]:
        tracked_sub = list_tracked_files_z(sub_dir)
        sub_dirty = [
            rel for xy, rel, _ in parse_porcelain_z(sub_dir, untracked_all=True)
            if rel and (xy != "??" or not is_ignored_ephemeral_path(rel, tracked_sub))
        ]
        if not sub_dirty:
            return True, ""
        sh_git(["add", "-A"], cwd=sub_dir)
        ephem_sub = [p for p in list_staged_files_z(sub_dir) if p not in tracked_sub and is_ephemeral_cache_path(p)]
        for idx_c in range(0, len(ephem_sub), 200):
            sh_git(["reset", "HEAD", "--"] + ephem_sub[idx_c:idx_c + 200], cwd=sub_dir)
        if not list_staged_files_z(sub_dir):
            return True, ""
        rc_sc, out_sc = sh_git(["commit", "-m", f"chore(sub:{sub_id}): auto-commit subagent changes"], cwd=sub_dir)
        if rc_sc != 0:
            return False, f"Failed committing sub-worktree `{sub_id}` changes:\n{out_sc}"
        return True, out_sc

    @staticmethod
    def _is_test_file_path(rel_path: str) -> bool:
        p = pathlib.PurePosixPath(rel_path.replace("\\", "/"))
        nm = p.name.lower()
        return (
            (nm.startswith("test_") and nm.endswith(".py"))
            or nm.endswith("_test.py")
            or nm.endswith("_test.go")
            or any(nm.endswith(sfx) for sfx in (".test.ts", ".test.tsx", ".test.js", ".test.jsx", ".test.mjs", ".spec.ts", ".spec.tsx", ".spec.js", ".spec.jsx", ".spec.mjs"))
        )

    _LOOP_GUARD_ACTIONS = frozenset({
        "verify",
        "quick_verify",
        "test_impact",
        "project_task",
        "ui_probe",
        "checkpoint",
    })

    def _worktree_file_snapshot(self) -> dict[str, str]:
        """Snapshot non-ephemeral dirty/untracked files + HEAD for change-landing delta tracking."""
        snap: dict[str, str] = {}
        try:
            rc_h, head_out = sh_git(["rev-parse", "HEAD"], cwd=self.repo, timeout=5)
            if rc_h == 0 and head_out.strip():
                snap["__HEAD__"] = head_out.strip()
            rc, out = sh_git(["status", "--porcelain=v1", "-uall"], cwd=self.repo, timeout=10)
            if rc == 0:
                for line in out.splitlines()[:300]:
                    rel = line[3:].strip()
                    if " -> " in rel:
                        rel = rel.split(" -> ", 1)[1].strip()
                    if not rel or is_ephemeral_cache_path(rel):
                        continue
                    p = self.repo / rel
                    try:
                        st = p.lstat()
                        snap[rel] = f"{line[:2]}:{st.st_size}:{st.st_mtime_ns}"
                    except OSError:
                        snap[rel] = f"{line[:2]}:missing"
                return snap
        except Exception:
            pass
        try:
            for item in sorted(self.repo.iterdir(), key=lambda x: x.name)[:200]:
                if item.name == ".git" or is_ephemeral_cache_path(item.name):
                    continue
                try:
                    st = item.lstat()
                    snap[item.name] = f"{st.st_size}:{st.st_mtime_ns}"
                except OSError:
                    continue
        except OSError:
            pass
        return snap

    def _worktree_change_fingerprint(self) -> str:
        """Compute a fast fingerprint of current worktree edits for no-change retry detection."""
        snap = self._worktree_file_snapshot()
        return hashlib.sha256(json.dumps(snap, sort_keys=True).encode("utf-8")).hexdigest()[:24]

    def _record_change_delta(self, payload: dict, rc: int, body: str) -> tuple[int, str]:
        """Record and report which files actually changed on disk since the previous run."""
        action = str(payload.get("action", "")).strip()
        if action not in self._LOOP_GUARD_ACTIONS:
            return rc, body
        if action == "project_task" and str(payload.get("op", "")).strip().lower() in {"logs", "list", "status"}:
            return rc, body
        delta_path = self.state / "change_delta_state.json"
        prev_data = load_json_dict(delta_path, {})
        prev_snap = prev_data.get("snapshot") if isinstance(prev_data.get("snapshot"), dict) else None
        cur_snap = self._worktree_file_snapshot()
        changed_files: list[str] = []
        if prev_snap is not None:
            all_keys = sorted((set(prev_snap) | set(cur_snap)) - {"__HEAD__"})
            for k in all_keys:
                if prev_snap.get(k) != cur_snap.get(k):
                    changed_files.append(k)
            if not changed_files and prev_snap.get("__HEAD__") != cur_snap.get("__HEAD__"):
                changed_files.append("(HEAD commit changed)")
        delta_summary = {
            "has_baseline": prev_snap is not None,
            "changed_count": len(changed_files),
            "changed_files": changed_files[:20],
            "zero_edits": (prev_snap is not None and len(changed_files) == 0),
            "action": action,
            "updated_at": time.time(),
        }
        try:
            atomic_write_json(delta_path, {"snapshot": cur_snap, "last_delta": delta_summary})
        except OSError:
            pass
        if prev_snap is None:
            return rc, body
        # Attach cleanly: structured JSON field for ANY JSON dict reply, never corrupt JSON with trailing text
        stripped = body.lstrip() if isinstance(body, str) else ""
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    parsed["change_delta"] = {
                        "changed_count": len(changed_files),
                        "changed_files": changed_files[:20],
                        "zero_edits": len(changed_files) == 0,
                    }
                    return rc, json.dumps(parsed, ensure_ascii=False)
                return rc, body
            except ValueError:
                pass
        if changed_files:
            preview = ", ".join(changed_files[:6]) + (f" (+{len(changed_files) - 6} more)" if len(changed_files) > 6 else "")
            line = f"[CHANGE_DELTA] Since last run: {len(changed_files)} file(s) changed ({preview})"
        else:
            line = "[CHANGE_DELTA] Since last run: 0 file(s) changed on disk (no edits landed since last run)"
        if isinstance(body, str) and "[CHANGE_DELTA]" not in body:
            body = (body.rstrip() + "\n" + line) if body.strip() else line
        return rc, body

    def _apply_no_change_loop_guard(self, payload: dict, rc: int, body: str) -> tuple[int, str]:
        action = str(payload.get("action", "")).strip()
        if action not in self._LOOP_GUARD_ACTIONS:
            return rc, body
        op = str(payload.get("op", "")).strip().lower() if action == "project_task" else ""
        if action == "project_task" and op in {"logs", "list"}:
            return rc, body

        is_failure = rc != 0
        parsed_task: dict | None = None
        if action == "project_task":
            try:
                maybe = json.loads(body) if isinstance(body, str) and body.lstrip().startswith("{") else None
                if isinstance(maybe, dict):
                    parsed_task = maybe
            except ValueError:
                parsed_task = None
            if parsed_task is not None:
                t_state = str(parsed_task.get("task_state") or parsed_task.get("state") or "").lower()
                t_exit = parsed_task.get("exit_code")
                if t_state in {"failed", "error", "timed_out"} or (isinstance(t_exit, int) and t_exit != 0):
                    is_failure = True
                elif t_state in {"running", "starting", "queued"} and not is_failure:
                    # Do not reset or increment streak while a task is merely still running
                    return rc, body
                elif op in {"status", "wait"} and t_state not in {"failed", "error", "timed_out"} and not is_failure:
                    is_failure = False

        guard_path = self.state / "retry_loop_guard.json"
        if not is_failure:
            try:
                guard_path.unlink(missing_ok=True)
            except OSError:
                pass
            return rc, body

        sig_obj = {
            k: v for k, v in payload.items()
            if k not in {"request_id", "wait", "wait_seconds", "timeout", "run_id"}
        }
        if action == "project_task":
            # Normalize start/wait/status on the same failing task name into one loop signature
            sig_obj["op"] = "task_run"
        sig = hashlib.sha256(json.dumps(sig_obj, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:24]
        tree_fp = self._worktree_change_fingerprint()
        prev = load_json_dict(guard_path, {})
        if prev.get("sig") == sig and prev.get("tree_fp") == tree_fp:
            streak = int(prev.get("streak", 1)) + 1
        else:
            streak = 1
        try:
            atomic_write_json(guard_path, {"action": action, "sig": sig, "tree_fp": tree_fp, "streak": streak, "updated_at": time.time()})
        except OSError:
            pass
        if streak >= 3:
            warning = (
                f"[NO_CHANGE_LOOP_DETECTED] Action `{action}` has failed {streak} consecutive times "
                f"with ZERO file changes in the worktree (fingerprint `{tree_fp}`).\n"
                "STOP retrying blindly: verify your edits actually saved to the intended worktree path "
                "and inspect the root cause before invoking this action again (ignore only if diagnosing a known external flake).\n\n"
            )
            if parsed_task is not None and rc == 0:
                parsed_task["no_change_loop_detected"] = True
                parsed_task["no_change_loop_streak"] = streak
                parsed_task["no_change_loop_warning"] = warning.strip()
                body = json.dumps(parsed_task, ensure_ascii=False)
            elif not body.startswith("[NO_CHANGE_LOOP_DETECTED]"):
                body = warning + body
        return rc, body

    def _apply_session_fatigue_guard(self, payload: dict, rc: int, body: str) -> tuple[int, str]:
        action = str(payload.get("action", "")).strip()
        if action in {"ping", "desktop_health", "ledger_read", "ledger_update", "status", "task_summary", ""}:
            return rc, body
        if action == "project_task" and str(payload.get("op", "")).strip().lower() in {"logs", "list"}:
            return rc, body
        try:
            from .session_handoff import record_session_turn
            rec = record_session_turn(
                self.state,
                action=action,
                receipt_bytes=len(body.encode("utf-8", "ignore")) if isinstance(body, str) else 0,
            )
        except Exception:
            return rc, body
        if not rec.get("should_remind") or not rec.get("footer"):
            return rc, body
        stripped = body.lstrip() if isinstance(body, str) else ""
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    parsed["handoff_recommended"] = {
                        "turn_count": rec["turn_count"],
                        "receipt_bytes": rec["receipt_bytes"],
                        "reasons": rec["reasons"],
                        "message": rec["footer"],
                    }
                    return rc, json.dumps(parsed, ensure_ascii=False)
                return rc, body
            except ValueError:
                pass
        if isinstance(body, str) and "[HANDOFF_RECOMMENDED]" not in body:
            body = (body.rstrip() + "\n" + rec["footer"]) if body.strip() else rec["footer"]
        return rc, body

    def execute_payload(self, req_id: str, payload: dict) -> tuple[int, str]:
        try:
            with operation_lease(self.state_root, str(payload.get('action', 'unknown'))):
                rc, body = self._execute_payload(req_id, payload)
                rc, body = self._record_change_delta(payload, rc, body)
                rc, body = self._apply_no_change_loop_guard(payload, rc, body)
                return self._apply_session_fatigue_guard(payload, rc, body)
        except ActivityError as exc:
            return 75, f"MAINTENANCE_BUSY: {exc}"

    def _execute_payload(self, req_id: str, payload: dict) -> tuple[int, str]:
        action = str(payload.get("action", "")).strip()

        from .harness_control import (
            PLAN_MODE_READONLY_SLOT_ACTIONS,
            is_plan_mode_blocked,
            render_session_ledger,
            update_ledger_entry,
        )

        # Enforce Plan Mode (Read-Only Discussion Lock) before mutating or executing scripts
        is_readonly_task_op = (
            action == "project_task"
            and str(payload.get("op", "")).strip().lower() in {"status", "logs"}
        )
        is_readonly_sub_op = (
            action == "sub_worktree"
            and str(payload.get("sub_action", "list")).strip().lower() == "list"
        )
        if action not in PLAN_MODE_READONLY_SLOT_ACTIONS and not is_readonly_task_op and not is_readonly_sub_op:
            blocked_pm, pm_msg = is_plan_mode_blocked(self.state_root, self.state.name)
            if blocked_pm:
                return 1, pm_msg

        if action == "ledger_read":
            ws_r = self.workspaces_root or self.ctl.parent.parent
            md_p = render_session_ledger(ws_r, self.state_root)
            return 0, md_p.read_text(encoding="utf-8", errors="replace")

        if action == "ledger_update":
            ws_r = self.workspaces_root or self.ctl.parent.parent
            res_l = update_ledger_entry(
                ws_r,
                self.state_root,
                str(payload.get("project") or self.state.name),
                goal=payload.get("goal"),
                current_step=payload.get("current_step"),
                completed=payload.get("completed"),
                pending_decisions=payload.get("pending_decisions"),
                pitfalls=payload.get("pitfalls"),
                browser_channel=payload.get("browser_channel"),
                browser_session=payload.get("browser_session"),
                last_action=payload.get("last_action"),
                approved_goal=payload.get("approved_goal"),
                approved_files=payload.get("approved_files"),
                non_goals=payload.get("non_goals"),
                done_criteria=payload.get("done_criteria"),
            )
            return 0, json.dumps(res_l, ensure_ascii=False, indent=2)

        if action == "blind_review":
            from .code_intelligence import run_local_blind_review
            from .harness_control import resolve_project

            graph, _, _ = self.build_code_graph()
            ws_r = self.workspaces_root or self.ctl.parent.parent
            proj_meta = resolve_project(ws_r, self.state_root, self.state.name) or {}
            approved_files = ((proj_meta.get("ledger") or {}).get("approved_files")) or None
            rev = run_local_blind_review(
                worktree=self.repo,
                ctl_dir=self.ctl,
                state_dir=self.state,
                base_commit=self.ensure_base_head_recorded(),
                tree_hash=self.current_tree_hash(),
                graph=graph,
                approved_files=approved_files,
                write_feedback=bool(payload.get("write_feedback", False)),
                reviewer_cli=str(payload.get("reviewer_cli") or "deterministic"),
            )
            self.write_handoff_card()
            return (0 if rev["ok"] else 1), rev["markdown"]

        if action == 'project_task':
            from .project_tasks import execute_project_task, load_definitions
            from .task_policy import check_task_definitions, current_task_policy
            request = {k: v for k, v in payload.items() if k not in {'action', 'request_id'}}
            approved = None
            if request.get('op') == 'start':
                try:
                    from .review_board import _bounded_review_read
                    raw_config = _bounded_review_read(self.state, 'slot_config.json', 256 * 1024, missing_ok=True)
                    private_config = json.loads(raw_config) if raw_config else {}
                    if not isinstance(private_config, dict):
                        return 1, 'INVALID_SLOT_CONFIG'
                    if private_config.get('isolation', self.isolation) != self.isolation:
                        return 1, 'POLICY_DENIED: registered slot isolation differs from this runner.'
                    definitions = load_definitions(self.state)
                    name = request.get('name')
                    if not isinstance(name, str) or name not in definitions:
                        return 1, 'UNREGISTERED_TASK: register prepare/build/dev through slot_open first.'
                    check_task_definitions({name: definitions[name]}, current_task_policy(self.state_root))
                    approved = definitions[name]
                except (OSError, ValueError) as exc:
                    return 1, str(exc)
            return execute_project_task(request, worktree=self.repo, state_dir=self.state,
                                        state_root=self.state_root, isolation=self.isolation, approved_argv=approved)

        if action == 'task_status':
            if set(payload) - {'action', 'request_id'}:
                return 1, 'INVALID_ARGUMENTS: task_status accepts no additional fields.'
            self.mark_verify_stale_if_needed()
            summary = self.write_task_summary()
            return 0, json.dumps(summary, ensure_ascii=False)

        if action in {"status", "handoff"}:
            self.write_handoff_card()
            vstate = load_json_dict(self.vstate_path, {})
            fb = load_review_feedback(self.ctl)
            _, branch = sh_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo)
            _, head_sha = sh_git(["rev-parse", "HEAD"], cwd=self.repo)
            handoff_txt = (self.ctl / "HANDOFF.md").read_text(encoding="utf-8", errors="replace") if (self.ctl / "HANDOFF.md").is_file() else ""
            summary = {
                "worktree": str(self.repo),
                "ctl": str(self.ctl),
                "branch": branch,
                "head": head_sha,
                "base_head": self.ensure_base_head_recorded(),
                "isolation": self.isolation,
                "container_image": self.container_image,
                "recipes": self.recipes,
                "verify_status": vstate.get("status", "UNVERIFIED"),
                "dirty_files": self.current_dirty_files(),
                "sub_worktrees": self.active_sub_worktrees(),
                "review_blocked": bool(fb["blocks_checkpoint"]),
                "open_review_comments": fb["open_comments"],
                "handoff_markdown": handoff_txt,
            }
            return 0, json.dumps(summary, ensure_ascii=False, indent=2)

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
            graph, syn_errors, stats = self.build_code_graph()
            self.write_handoff_card()
            focus = payload.get("focus_files")
            out_lines = [
                f"Updated `ctl/CODE_GRAPH.md` ({stats['total_files']} files, "
                f"cache_hits={stats['cache_hits']}, reparsed={stats['reparsed']}, elapsed={stats['elapsed_ms']}ms, "
                f"{len(syn_errors)} syntax errors)."
            ]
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

        if action == "search_code":
            assert self.code_index is not None
            query = str(payload.get("query", "")).strip()
            if not query:
                return 1, "REJECTED: `query` is required for `search_code`."
            limit = max(1, min(int(payload.get("limit", 10)), 30))
            if bool(payload.get("sync_first", True)):
                self.code_index.sync_worktree(self.repo, list_all_verify_inputs(self.repo))
            t0 = time.perf_counter()
            hits = self.code_index.search_code(query, limit=limit)
            dt_ms = round((time.perf_counter() - t0) * 1000, 3)
            return 0, json.dumps({"query": query, "elapsed_ms": dt_ms, "hit_count": len(hits), "hits": hits}, ensure_ascii=False, indent=2)

        if action == "remember":
            assert self.repo_memory is not None
            key_id = str(payload.get("key_id") or payload.get("key") or "").strip()
            title = str(payload.get("title") or key_id or "Repo Rule").strip()
            rule_text = str(payload.get("rule_text") or payload.get("rule") or "").strip()
            file_globs = str(payload.get("file_globs") or payload.get("globs") or "*").strip()
            if not rule_text:
                return 1, "REJECTED: `rule_text` is required for `remember`."
            rec = self.repo_memory.remember(key_id, title, rule_text, file_globs=file_globs)
            self.write_handoff_card()
            return 0, f"PERSISTENT_MEMORY_SAVED (`{self.repo_memory.db_path.name}`):\n" + json.dumps(rec, ensure_ascii=False, indent=2)

        if action == "recall":
            assert self.repo_memory is not None
            query = str(payload.get("query", "")).strip()
            active_f = payload.get("active_files")
            af_list = [str(x) for x in active_f] if isinstance(active_f, list) else self.current_dirty_files()
            limit = max(1, min(int(payload.get("limit", 8)), 25))
            items = self.repo_memory.recall(query=query, active_files=af_list, limit=limit)
            repo_rules = load_active_repo_rules(self.repo, af_list)
            return 0, json.dumps({"persistent_learnings": items, "repo_rules": repo_rules}, ensure_ascii=False, indent=2)

        if action == "probe_ui":
            cwd = self.resolve_execution_cwd(str(payload.get("sub_id", "")))
            target = str(payload.get("target") or self.dev_hint or "").strip()
            width = int(payload.get("width", 1280))
            height = int(payload.get("height", 800))
            wait_ms = int(payload.get("wait_ms", 1800))
            return probe_frontend_target(
                worktree=cwd,
                ctl_dir=self.ctl,
                req_id=req_id,
                target=target,
                width=width,
                height=height,
                wait_ms=wait_ms,
                chrome_bin_override=self.chrome_bin,
            )

        if action == "render_review":
            graph, _, _ = self.build_code_graph()
            inc_wt = bool(payload.get("include_worktree", True))
            out_html = generate_review_diff_html(
                self.repo,
                self.ctl,
                self.ensure_base_head_recorded(),
                self.current_tree_hash(),
                graph=graph,
                include_worktree=inc_wt,
            )
            return 0, f"REVIEW_WORKBENCH_READY: `{out_html}` (`{out_html.as_uri()}`)"

        if action == "save_review_feedback":
            return save_review_feedback(self.repo, self.ctl, self.ensure_base_head_recorded(), payload)

        if action == "resolve_feedback":
            cids = payload.get("comment_ids", "all")
            note = str(payload.get("note", "")).strip()
            rc_f, msg_f = resolve_review_feedback(self.ctl, cids, note=note)
            self.write_handoff_card()
            return rc_f, msg_f

        if action == "export_review_bundle":
            graph, _, _ = self.build_code_graph()
            inc_uncommitted = bool(payload.get("include_uncommitted", True))
            out_b = export_diff_bundle(
                worktree=self.repo,
                ctl_dir=self.ctl,
                base_commit=self.ensure_base_head_recorded(),
                tree_hash=self.current_tree_hash(),
                vstate=load_json_dict(self.vstate_path, {}),
                graph=graph,
                active_rules=self.active_rules_and_memory_snippets(),
                include_uncommitted=inc_uncommitted,
            )
            return 0, f"BLIND_REVIEW_BUNDLE_EXPORTED: `{out_b}` ({out_b.stat().st_size} bytes)"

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
                rc_d, out_d = run_cmd_stages_bounded(
                    self.diag_cmd,
                    cwd,
                    dlog,
                    timeout=90.0,
                    env=env,
                    isolation=self.isolation,
                    container_image=self.container_image,
                )
                ran_tools.append(f"custom({self.diag_cmd})")
                if rc_d != 0:
                    findings.append(f"[DIAG_CMD exit {rc_d}]\n{out_d}")
            elif self.isolation == "docker":
                ran_tools.append("external linters skipped; configure diag_cmd for tools installed in the container image")
            else:
                ruff_bin = shutil.which("ruff", path=env.get("PATH"))
                if ruff_bin and py_targets:
                    ran_tools.append("ruff")
                    p = subprocess.run(
                        [ruff_bin, "check", "--output-format", "concise", "--"] + py_targets,
                        cwd=str(cwd), env=env, text=True, encoding="utf-8", errors="replace",
                        capture_output=True, timeout=60, **hidden_subprocess_kwargs(),
                    )
                    if p.returncode != 0:
                        findings.append(f"[ruff]\n{(p.stdout + p.stderr).strip()[:4000]}")
                pyright_bin = shutil.which("pyright", path=env.get("PATH"))
                if pyright_bin and py_targets:
                    ran_tools.append("pyright")
                    p = subprocess.run(
                        [pyright_bin, "--"] + py_targets,
                        cwd=str(cwd), env=env, text=True, encoding="utf-8", errors="replace",
                        capture_output=True, timeout=90, **hidden_subprocess_kwargs(),
                    )
                    if p.returncode != 0:
                        findings.append(f"[pyright]\n{(p.stdout + p.stderr).strip()[:4000]}")
                tsc_bin = shutil.which("tsc", path=env.get("PATH"))
                if tsc_bin and (cwd / "tsconfig.json").is_file():
                    ran_tools.append("tsc")
                    p = subprocess.run(
                        [tsc_bin, "--noEmit"],
                        cwd=str(cwd), env=env, text=True, encoding="utf-8", errors="replace",
                        capture_output=True, timeout=90, **hidden_subprocess_kwargs(),
                    )
                    if p.returncode != 0:
                        findings.append(f"[tsc]\n{(p.stdout + p.stderr).strip()[:4000]}")

            status_lbl = "CLEAN" if not findings else f"ISSUES_FOUND ({len(findings)})"
            body = (
                f"# STATIC DIAGNOSTICS: {status_lbl}\n"
                f"- Tools Executed: `{', '.join(ran_tools)}` | Targets Checked: `{len(rel_targets)}`\n\n"
                + ("No syntax or static analysis issues detected.\n" if not findings else "```\n" + "\n\n".join(findings) + "\n```\n")
            )
            safe_ctl_write_bytes(self.ctl, self.ctl / "DIAGNOSTICS.md", body.encode("utf-8"), mode=0o644)
            return (0 if not findings else 1), body

        if action == "test_impact":
            sub_id = str(payload.get("sub_id", ""))
            cwd = self.resolve_execution_cwd(sub_id)
            raw_changed = payload.get("changed_files")
            if isinstance(raw_changed, list) and raw_changed:
                seed_files: list[str] = []
                for f in raw_changed:
                    rp = resolve_safe_repo_path(cwd, str(f), must_exist=False)
                    seed_files.append(rp.relative_to(cwd).as_posix())
            else:
                seed_files = [p.replace("\\", "/") for p in self.current_dirty_files(cwd)]
                # Renames remove the old import target just like deletions do.
                seed_files.extend(old.replace("\\", "/") for _, _, old in parse_porcelain_z(cwd, untracked_all=False) if old)

            if not seed_files:
                return 0, json.dumps({"status": "NO_CHANGED_FILES", "changed_files": [], "affected_tests": []}, ensure_ascii=False, indent=2)

            if cwd == self.repo:
                graph, syntax_errors, _ = self.build_code_graph()
            else:
                sub_index = IncrementalCodeIndex(self.state / f"code_index_sub_{sub_id}.db")
                try:
                    graph, syntax_errors, _ = sub_index.sync_worktree(cwd, list_all_verify_inputs(cwd))
                finally:
                    sub_index.close()

            unknown_inputs = [p for p in seed_files if p not in graph or not (cwd / p).is_file()]
            visited: set[str] = set()
            queue_bfs: list[str] = list(seed_files)
            affected_tests: set[str] = set()
            while queue_bfs:
                cur = queue_bfs.pop(0)
                if cur in visited:
                    continue
                visited.add(cur)
                if self._is_test_file_path(cur) and (cwd / cur).is_file():
                    affected_tests.add(cur)
                node_info = graph.get(cur)
                if node_info:
                    for downstream in node_info.get("imported_by") or []:
                        if downstream not in visited:
                            queue_bfs.append(downstream)

            sorted_tests = sorted(affected_tests)
            needs_full = bool(unknown_inputs or syntax_errors or not sorted_tests)
            if bool(payload.get("dry_run", False)):
                return 0, json.dumps(
                    {
                        "status": "FULL_VERIFY_REQUIRED" if needs_full else "DRY_RUN",
                        "changed_files": seed_files,
                        "visited_modules": len(visited),
                        "affected_tests": sorted_tests,
                        "unresolved_inputs": unknown_inputs,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            if needs_full:
                rc_full, out_full = self.execute_payload(req_id, {"action": "verify", "recipe_id": "full", "sub_id": sub_id})
                return rc_full, "IMPACT_FULL_VERIFY: dependency coverage is incomplete; running the configured full recipe.\n" + out_full

            batch_results: list[str] = []
            rc_ti = 0
            for start in range(0, len(sorted_tests), 25):
                batch_rc, batch_out = self.execute_payload(
                    f"{req_id}_batch{start // 25}",
                    {"action": "test_target", "targets": sorted_tests[start:start + 25],
                     "runner": payload.get("runner", "auto"), "k_filter": payload.get("k_filter", ""), "sub_id": sub_id},
                )
                rc_ti = rc_ti or batch_rc
                batch_results.append(batch_out)
            header = f"Impact-Selected Tests ({len(sorted_tests)} affected from {len(seed_files)} changed files: {sorted_tests}):\n"
            return rc_ti, header + "\n".join(batch_results)

        if action == "test_target":
            cwd = self.resolve_execution_cwd(str(payload.get("sub_id", "")))
            runner_kind = str(payload.get("runner", "auto")).strip().lower()
            raw_targets = payload.get("targets") or []
            if not isinstance(raw_targets, list):
                return 1, "REJECTED: `targets` must be a list of relative file/directory paths."
            if len(raw_targets) > 25:
                return 1, "REJECTED: at most 25 targets per call; use test_impact for automatic batching."
            safe_targets: list[str] = []
            for t in raw_targets[:25]:
                rp = resolve_safe_repo_path(cwd, str(t), must_exist=True)
                safe_targets.append(rp.relative_to(cwd).as_posix() if self.isolation == "docker" else str(rp.relative_to(cwd)))

            k_filter = str(payload.get("k_filter", "")).strip()
            if k_filter and not K_FILTER_RE.match(k_filter):
                return 1, f"REJECTED: unsafe `k_filter` characters: `{k_filter}`"

            env = host_breakout_env([
                cwd / ".venv" / "bin",
                cwd / ".venv" / "Scripts",
                cwd / "venv" / "bin",
                cwd / "venv" / "Scripts",
                cwd / "node_modules" / ".bin",
            ])
            from .secret_vault import load_project_secret_env, register_runtime_secrets, scrub_exact_secrets
            vault_env = load_project_secret_env(self.state_root, self.state.name)
            if vault_env:
                register_runtime_secrets(vault_env.values())
                env.update(vault_env)
            in_container = (self.isolation == "docker")
            if in_container:
                py_bin = "python3"
                pytest_bin = "pytest" if runner_kind == "pytest" else None
                uv_bin = "uv"
            elif IS_WINDOWS:
                venv_py = next(
                    (str(p) for p in (cwd / ".venv" / "Scripts" / "python.exe", cwd / "venv" / "Scripts" / "python.exe") if p.is_file()),
                    "",
                )
                py_bin = venv_py or sys.executable
                pytest_bin = shutil.which("pytest", path=env.get("PATH"))
                uv_bin = shutil.which("uv", path=env.get("PATH"))
            else:
                py_bin = shutil.which("python3", path=env.get("PATH")) or sys.executable
                pytest_bin = shutil.which("pytest", path=env.get("PATH"))
                uv_bin = shutil.which("uv", path=env.get("PATH"))

            if runner_kind == "auto":
                recipe = self.recipes["full"]
                if safe_targets and all(t.endswith(".go") for t in safe_targets):
                    runner_kind = "go_test"
                elif "pytest" in recipe:
                    runner_kind = "uv_pytest" if re.search(r"\buv\s+run\s+pytest\b", recipe) else "pytest"
                elif "unittest" in recipe and all(t.endswith(".py") for t in safe_targets):
                    runner_kind = "unittest"
                elif any(t.endswith((".ts", ".tsx", ".jsx")) for t in safe_targets):
                    return 1, "RUNNER_REQUIRED: specify npm_test or a configured full verification recipe for TypeScript/JSX tests."
                elif any(t.endswith((".js", ".mjs", ".cjs")) for t in safe_targets):
                    runner_kind = "node_test"
                elif in_container:
                    return 1, "RUNNER_REQUIRED: set an explicit test runner or a pytest/unittest full recipe for container tests."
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
                node_bin = "node" if in_container else shutil.which("node", path=env.get("PATH"))
                if not node_bin:
                    return 1, "node is not installed on host PATH."
                cmd_list = [node_bin, "--test"] + (["--"] + safe_targets if safe_targets else [])
            elif runner_kind == "npm_test":
                npm_bin = "npm" if in_container else shutil.which("npm", path=env.get("PATH"))
                if not npm_bin:
                    return 1, "npm is not installed on host PATH."
                cmd_list = [npm_bin, "test"] + (["--"] + safe_targets if safe_targets else [])
            elif runner_kind == "go_test":
                go_bin = "go" if in_container else shutil.which("go", path=env.get("PATH"))
                if not go_bin:
                    return 1, "go is not installed on host PATH."
                packages = sorted({
                    "./" + (pathlib.PurePosixPath(t.replace("\\", "/")).parent.as_posix() if t.endswith(".go") else t.replace("\\", "/")).removeprefix("./")
                    for t in safe_targets
                })
                cmd_list = [go_bin, "test"] + (["-run", k_filter] if k_filter else []) + (packages or ["./..."])
            elif runner_kind == "cargo_test":
                cargo_bin = "cargo" if in_container else shutil.which("cargo", path=env.get("PATH"))
                if not cargo_bin:
                    return 1, "cargo is not installed on host PATH."
                cmd_list = [cargo_bin, "test"] + (["--", k_filter] if k_filter else [])
            else:
                return 1, f"Unsupported `runner`: `{runner_kind}`."

            tlog = self.log_dir / f"test_target_{req_id}.log"
            rc_t, out_t = run_cmd_stages_bounded(
                cmd_list,
                cwd,
                tlog,
                timeout=self.cmd_timeout,
                env=env,
                isolation=self.isolation,
                container_image=self.container_image,
            )
            out_t = scrub_exact_secrets(out_t)
            if rc_t != 0:
                from .code_intelligence import dehydrate_error_output

                err_sum = dehydrate_error_output(out_t)
                if err_sum:
                    out_t = err_sum + "\n\n---\n" + out_t
            mode_tag = f"Docker(`{self.container_image}`, `--network none`)" if in_container else "Host-Breakout"
            return rc_t, f"{mode_tag} Targeted Test (`{' '.join(cmd_list)}`) -> exit {rc_t}:\n{out_t}"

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
            default_sub_branch = f"{(parent_branch if parent_branch and parent_branch != 'HEAD' else 'sub')}--sub-{sub_id}"
            sub_branch = self._resolve_sub_worktree_branch(sub_dir, default_sub_branch)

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
                sh_git(["config", "core.untrackedCache", "true"], cwd=sub_dir)
                self.write_handoff_card()
                return 0, (
                    f"SUB_WORKTREE_CREATED: `{sub_id}`\n"
                    f"- Path: `{sub_dir}`\n"
                    f"- Branch: `{sub_branch}`\n"
                    f"Edit isolated module files under `{sub_dir}` and run `sub_action='preflight'` before merging."
                )

            if sub == "preflight":
                if not parent_branch or parent_branch == "HEAD":
                    return 1, "SUB_WORKTREE_DETACHED_HEAD: Parent worktree is on detached `HEAD`; check out an explicit branch first."
                if not sub_dir.is_dir() or not (sub_dir / ".git").exists():
                    return 1, f"Sub-worktree `{sub_id}` not found at `{sub_dir}`."
                ok_c, err_c = self._auto_commit_sub_worktree_if_dirty(sub_id, sub_dir)
                if not ok_c:
                    return 1, err_c
                ok_pf, detail_pf, conflicts = preflight_merge_tree(self.repo, parent_branch, sub_branch)
                if ok_pf:
                    return 0, (
                        f"MERGE_TREE_PREFLIGHT_CLEAN: `{sub_branch}` -> `{parent_branch}` has ZERO conflicts "
                        f"(predicted tree OID `{detail_pf[:16]}`, main worktree untouched)."
                    )
                return 1, (
                    f"MERGE_TREE_PREFLIGHT_CONFLICT: `{sub_branch}` conflicts with `{parent_branch}` "
                    f"(zero files touched in main worktree!):\n"
                    + "\n".join(f"- {c}" for c in (conflicts or [detail_pf]))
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

                ok_c, err_c = self._auto_commit_sub_worktree_if_dirty(sub_id, sub_dir)
                if not ok_c:
                    return 1, err_c

                # Zero-pollution 3-way preflight BEFORE touching main worktree or Git index!
                ok_pf, detail_pf, conflicts = preflight_merge_tree(self.repo, parent_branch, sub_branch)
                if not ok_pf:
                    return 1, (
                        f"MERGE_PREFLIGHT_CONFLICT_REJECTED (main worktree & index 100% untouched!):\n"
                        + "\n".join(f"- {c}" for c in (conflicts or [detail_pf]))
                    )

                msg = re.sub(r"[\r\n\0]+", " ", str(payload.get("msg", f"merge sub-worktree {sub_id}"))).strip()[:80]
                rc_m, out_m = sh_git(["merge", "--no-ff", "-m", f"chore({self.task_id}): {msg}", sub_branch], cwd=self.repo)
                if rc_m != 0:
                    sh_git(["merge", "--abort"], cwd=self.repo)
                    return 1, f"MERGE_CONFLICT_ABORTED (main worktree restored cleanly):\n{out_m}"

                if bool(payload.get("cleanup", True)):
                    sh_git(["worktree", "remove", "--force", str(sub_dir)], cwd=self.repo)
                    sh_git(["branch", "-d", sub_branch], cwd=self.repo)

                self.ensure_epoch_initialized(reset_epoch=True)
                self.force_mark_verify_stale(f"POST_SUB_MERGE_REVERIFY_REQUIRED after merging `{sub_id}` (`{sub_branch}`).")
                self.build_code_graph()
                self.write_handoff_card()
                return 0, (
                    f"SUB_WORKTREE_MERGED: `{sub_id}` (`{sub_branch}`) merged cleanly into `{parent_branch}` "
                    f"(VerifyStatus marked `STALE` -> run integration `verify` next).\n{out_m}"
                )

            if sub == "remove":
                actual_br = self._resolve_sub_worktree_branch(sub_dir, default_sub_branch)
                rc_r, out_r = sh_git(["worktree", "remove", "--force", str(sub_dir)], cwd=self.repo)
                sh_git(["branch", "-D", actual_br], cwd=self.repo)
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
                    return 1, f"ROLLBACK_BACKUP_FAILED: Could not create verified backup archive `{bak_tar.name}` ({exc}); worktree left untouched."
                missing_in_tar = sorted(set(archivable_rels) - archived_names)
                if saved_in_tar != len(archivable_rels) or missing_in_tar:
                    return 1, (
                        f"ROLLBACK_BACKUP_FAILED: Expected {len(archivable_rels)} dirty entries in `{bak_tar.name}`, "
                        f"got {saved_in_tar} (missing={missing_in_tar}); worktree left untouched."
                    )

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
                if not rel or is_ignored_ephemeral_path(rel, tracked_set) or rel in pre_untracked or rel in tracked_set:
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
                    rel_dir = cur.relative_to(self.repo).as_posix()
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
                graph, _, _ = self.build_code_graph()
                generate_review_diff_html(
                    self.repo,
                    self.ctl,
                    self.ensure_base_head_recorded(),
                    self.current_tree_hash(),
                    graph=graph,
                    include_worktree=True,
                )
            drift_note = ""
            if cwd == self.repo:
                from .harness_control import resolve_project

                ws_r = self.workspaces_root or self.ctl.parent.parent
                p_info = resolve_project(ws_r, self.state_root, self.state.name) or {}
                oos = (p_info.get("scope_drift") or {}).get("out_of_scope") or []
                if oos:
                    drift_note = f"\n⚠️ SCOPE_DRIFT: Files modified outside approved contract scope: `{oos[:8]}`\n"
            return (0 if st["status"] == "PASS" else 1), (
                f"Verify ({rid}) on `{cwd.name}`: status={st['status']}, run_id={st['run_id']}, tree={st['tree_hash']}{drift_note}\n\n"
                f"{st.get('excerpt', '')}"
            )

        if action == "checkpoint":
            fb = load_review_feedback(self.ctl)
            if fb["blocks_checkpoint"]:
                lines = [
                    "REVIEW_CHANGES_REQUESTED: Checkpoint blocked by unresolved line-level review feedback in `ctl/REVIEW_FEEDBACK.json`!",
                    "Fix the reported lines, re-run `verify`, then send `action='resolve_feedback'`:",
                ]
                for c in fb["open_comments"][:15]:
                    lines.append(f"- [{str(c.get('severity', 'must_fix')).upper()}] ({c.get('id')}) `{c.get('file')}:{c.get('line')}` -> {c.get('body')}")
                return 1, "\n".join(lines)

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
                    isolation=self.isolation,
                    container_image=self.container_image,
                )
                if not snap_ok:
                    sh_git(["reset", "--soft", pre_head], cwd=self.repo)
                    sh_git(["reset", "HEAD"], cwd=self.repo)
                    return 1, (
                        f"COMMIT_SNAPSHOT_VERIFY_FAILED (rolled back to `{pre_head[:12]}`!): "
                        f"Hermetic exported commit `{new_head[:12]}` [{env_mode}] failed `{self.recipes['full']}` "
                        f"(missing uncommitted or gitignored dependency?).\n\n{snap_detail}"
                    )
                vst_post = load_json_dict(self.vstate_path, {})
                vst_post["status"] = "PASS"
                vst_post["tree_hash"] = self.current_tree_hash()
                vst_post.pop("stale_reason", None)
                atomic_write_json(self.vstate_path, vst_post)

            self.ensure_epoch_initialized(reset_epoch=True)
            graph, _, _ = self.build_code_graph()
            self.write_walkthrough_artifact(new_head, env_mode)
            generate_review_diff_html(
                self.repo,
                self.ctl,
                self.ensure_base_head_recorded(),
                self.current_tree_hash(),
                graph=graph,
                include_worktree=False,
            )
            self.write_handoff_card()
            if is_unverified_recipe:
                return 0, f"COMMIT_SAVED_UNVERIFIED (WARNING: `--verify` is none; WALKTHROUGH.md & REVIEW_DIFF.html updated):\n{out_c}"
            return 0, f"COMMIT_VERIFIED_AND_SAVED [{env_mode}] (WALKTHROUGH.md & REVIEW_DIFF.html updated):\n{out_c}"

        return 1, f"Unsupported V4 action: `{action}`"

    def dispatch_private(self, request: dict) -> tuple[int, str]:
        """Dispatch one in-memory supervisor request under this runner's exclusive slot lock."""
        req_id = request.get("request_id")
        if not isinstance(req_id, str) or not REQ_ID_RE.fullmatch(req_id):
            return 1, "INVALID_REQUEST_ID: expected a safe slot request ID."
        action = str(request.get("action", "unknown"))
        p_hash = canonical_payload_hash(request)
        journal = self.inflight_dir / "supervisor" / f"{req_id}.json"
        try:
            with operation_lease(self.state_root, "slot_direct_dispatch"):
                if journal.exists():
                    self.recover_interrupted_inflight()
                result = self._completed_result(req_id, p_hash, action)
                if result is not None:
                    return result
                if journal.exists():
                    return 1, "INTERRUPTED_ON_RESTART: unverifiable prior request; use a fresh request_id."
                journal.parent.mkdir(mode=0o700, exist_ok=True)
                atomic_write_json(journal, {"request": request, "payload_hash": p_hash})
                rec = self._execute_and_save(req_id, p_hash, action, request, supervisor_only=True)
                safe_replace(journal, self.done_dir / f"{req_id}_{uuid.uuid4().hex[:6]}.json")
                return rec["rc"], rec["body"]
        except ActivityError as exc:
            return 75, f"MAINTENANCE_BUSY: {exc}"

    def _execute_and_save(self, req_id, p_hash, action, request, *, supervisor_only=False):
        self.next_seq_info(bump=True, used_req_id=req_id)
        started = time.monotonic_ns()
        record_request_event(self.state, req_id, 'execution_start')
        try:
            rc, out = self.execute_payload(req_id, request)
        except Exception as exc:
            rc, out = 1, f"Unhandled error: {exc}"
        finally:
            record_request_event(self.state, req_id, 'execution_end', duration_ns=time.monotonic_ns() - started)
        if supervisor_only:
            return self.save_private_receipt(req_id, p_hash, action, rc, out, supervisor_only=True)
        return self.save_private_receipt(req_id, p_hash, action, rc, out)

    def poll_once(self) -> int:
        if is_symlink_or_junction(self.ctl) or is_symlink_or_junction(self.req_dir) or is_symlink_or_junction(self.res_dir):
            return 0
        self.refresh_task_summary_if_changed()
        requests = sorted(self.req_dir.glob("*.json"))
        if not requests:
            return 0
        try:
            with operation_lease(self.state_root, "slot_mailbox"):
                return self._poll_requests(requests)
        except ActivityError:
            return 0

    def _poll_requests(self, requests) -> int:
        processed = 0
        for req_file in requests:
            fname = req_file.name
            t_start = time.monotonic()
            if is_symlink_or_junction(req_file):
                req_id = extract_clean_req_id(fname, None)
                req_file.unlink(missing_ok=True)
                self.next_seq_info(bump=True, used_req_id=req_id)
                self.write_receipt(req_id, "symlink_rejected", 1, f"SECURITY_REJECTED: CTL_SYMLINK_FORBIDDEN on `{fname}`.")
                self.write_handoff_card()
                self.log_event(f"req={req_id} action=symlink_rejected rc=1 | Symlink request refused")
                processed += 1
                continue
            ok_read, parsed, err_read = read_complete_json_fast(req_file, max_wait_s=0.40)
            if not ok_read:
                try:
                    st = req_file.stat()
                except OSError:
                    continue
                prev_sz, t0 = self.partial_watch.get(fname, (st.st_size, time.monotonic()))
                if st.st_size != prev_sz:
                    self.partial_watch[fname] = (st.st_size, time.monotonic())
                    continue
                self.partial_watch[fname] = (st.st_size, t0)
                if time.monotonic() - t0 < 1.8:
                    continue
                self.partial_watch.pop(fname, None)
                req_id = extract_clean_req_id(fname, None)
                safe_replace(req_file, self.dead_dir / f"{req_id}_{uuid.uuid4().hex[:6]}.bad")
                self.next_seq_info(bump=True, used_req_id=req_id)
                self.write_receipt(req_id, "parse_error", 1, f"Malformed JSON: {err_read}")
                self.write_handoff_card()
                self.log_event(f"req={req_id} action=parse_error rc=1 | Malformed JSON")
                processed += 1
                continue

            self.partial_watch.pop(fname, None)
            if not isinstance(parsed, dict):
                req_id = extract_clean_req_id(fname, None)
                safe_replace(req_file, self.dead_dir / f"{req_id}_{uuid.uuid4().hex[:6]}.notdict")
                self.next_seq_info(bump=True, used_req_id=req_id)
                self.write_receipt(req_id, "schema_error", 1, "Request root must be a JSON object {...}.")
                self.write_handoff_card()
                processed += 1
                continue

            req_id = extract_clean_req_id(fname, parsed)
            record_request_event(self.state, req_id, 'pickup')
            if (self.inflight_dir / "supervisor" / f"{req_id}.json").exists():
                # An interrupted private write still owns this ID, even if the
                # current runner has not yet reopened and recovered its journal.
                safe_replace(req_file, self.done_dir / f"dup_{req_id}_{uuid.uuid4().hex[:6]}.json")
                self.write_receipt(req_id, "retry", 1, "PRIVATE_RECEIPT: retry through the supervisor.")
                processed += 1
                continue
            p_hash = canonical_payload_hash(parsed)
            idx = self.load_index()
            prior = idx["requests"].get(req_id)
            receipt_path = self.priv_res_dir / f"{req_id}.json"
            if prior is None and (receipt_path.exists() or receipt_path.is_symlink()):
                saved = self._completed_result(req_id, p_hash, str(parsed.get("action", "unknown")))
                prior = self.load_index()["requests"].get(req_id)
                if prior is None:
                    # A different or unverifiable private result already owns this
                    # ID; do not overwrite it with a new public execution.
                    safe_replace(req_file, self.done_dir / f"dup_{req_id}_{uuid.uuid4().hex[:6]}.json")
                    self.write_receipt(req_id, "retry", *(saved or (1, "RECEIPT_MISMATCH")))
                    processed += 1
                    continue
            if prior is not None:
                safe_replace(req_file, self.done_dir / f"dup_{req_id}_{uuid.uuid4().hex[:6]}.json")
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
                        request_hash=p_hash,
                    )
                    self.write_handoff_card()
                    self.log_event(f"req={req_id} action={col_act} rc=1 | ID_COLLISION_REJECTED -> suggest {suggested}")
                processed += 1
                continue

            inflight_path = self.inflight_dir / f"{req_id}.json"
            try:
                safe_replace(req_file, inflight_path)
            except PermissionError:
                continue
            act_name = str(parsed.get("action", "unknown"))
            rec = self._execute_and_save(req_id, p_hash, act_name, parsed)
            rc, out = rec["rc"], rec["body"]
            self.write_receipt(req_id, act_name, rc, out)
            safe_replace(inflight_path, self.done_dir / f"{req_id}_{uuid.uuid4().hex[:6]}.json")
            self.write_handoff_card()
            elapsed_ms = round((time.monotonic() - t_start) * 1000, 1)
            first_ln = (out.splitlines()[0] if out else "")[:90]
            self.log_event(f"req={req_id} action={act_name} rc={rc} ({elapsed_ms}ms) | {first_ln}")
            processed += 1
        return processed

    def run_daemon_loop(self, max_idle_seconds: float = 0.0) -> None:
        from .project_tasks import project_task_status

        watcher = KqueueWorkspaceWatcher(self.req_dir, self.ctl, self.git_dir, self.repo)
        idle_deadline = (time.monotonic() + max_idle_seconds) if max_idle_seconds > 0 else None
        last_stale_check = 0.0
        stop_path = self.state / "daemon_stop.json"

        def stop_requested() -> bool:
            return load_json_dict(stop_path, {}).get("pid") == os.getpid()

        def has_active_project_task() -> bool:
            try:
                tasks = (project_task_status(self.state) or {}).get("tasks") or {}
                return any(isinstance(t, dict) and t.get("state") in {"running", "starting"} for t in tasks.values())
            except Exception:
                return False

        try:
            if stop_requested():
                return
            self.poll_once()
            while not stop_requested():
                wait_t = 5.0
                if idle_deadline is not None:
                    rem = idle_deadline - time.monotonic()
                    if rem <= 0:
                        if has_active_project_task():
                            idle_deadline = time.monotonic() + max_idle_seconds
                            rem = max_idle_seconds
                        else:
                            self.log_event("Idle timeout reached; shutting down cleanly.")
                            break
                    wait_t = min(wait_t, max(0.05, rem))

                events = watcher.wait_events(timeout=wait_t)
                if stop_requested():
                    break
                n_proc = self.poll_once()
                now_m = time.monotonic()
                if n_proc > 0 and max_idle_seconds > 0:
                    idle_deadline = now_m + max_idle_seconds
                elif (
                    (events & {"git_index", "git_head", "worktree_root"} and (now_m - last_stale_check) >= 1.5)
                    or ("fallback_tick" in events and (now_m - last_stale_check) >= 2.0)
                ):
                    last_stale_check = now_m
                    # Only acquire an activity lease & hash the tree if there is an active PASS to invalidate!
                    if load_json_dict(self.vstate_path, {}).get("status") == "PASS":
                        try:
                            with operation_lease(self.state_root, "refresh_verify_state"):
                                if self.mark_verify_stale_if_needed():
                                    self.write_handoff_card()
                        except ActivityError:
                            continue
        finally:
            watcher.close()
