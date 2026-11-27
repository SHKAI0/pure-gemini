"""Bounded continuation metadata; reading it never replays a task."""
from __future__ import annotations

import heapq
import json
import os
import threading
import time
from pathlib import Path

from .git_ops import FastTreeHasher, ensure_safe_ctl_path, parse_porcelain_z, safe_ctl_write_bytes, sh_git
from .project_tasks import project_task_status
from .review_board import _bounded_review_read


class TaskSummaryPublisher:
    """Coalesce snapshot writes; this is not an execution or recovery ledger."""

    def __init__(self, ctl_dir: Path):
        self.ctl = ctl_dir
        self.token = None
        # Python 3.9 on macOS can start its monotonic clock near zero.
        self.last_write = float('-inf')
        self.pending = False
        self._pending_snapshot = None
        self._lock = threading.RLock()

    def needs_refresh(self, token: str) -> bool:
        with self._lock:
            path = ensure_safe_ctl_path(self.ctl, self.ctl / 'TASK_STATUS.md')
            return self.pending or token != self.token or not path.is_file()

    def publish(self, summary: dict, token: str, *, wait: bool = False) -> bool:
        with self._lock:
            path = ensure_safe_ctl_path(self.ctl, self.ctl / 'TASK_STATUS.md')
            now = time.monotonic()
            remaining = max(0.0, 1 - (now - self.last_write))
            # Also coalesce a recent write by the previous slot-lock owner.
            # A future timestamp is not trusted to suppress publication forever.
            try:
                age = time.time() - path.stat().st_mtime
            except FileNotFoundError:
                age = 2.0
            if 0 <= age < 1:
                remaining = max(remaining, 1 - age)
            if remaining and not wait:
                self.pending = True
                self._pending_snapshot = (summary, token)
                return False
            if remaining:
                # Ownership is still held. Wait once, bounded independently of
                # future timestamps or wall-clock changes, then publish.
                time.sleep(min(1.0, remaining))
            safe_ctl_write_bytes(self.ctl, path, render_task_summary(summary), mode=0o644)
            self.last_write = time.monotonic()
            self.token = token
            self.pending = False
            self._pending_snapshot = None
            return True

    def flush(self) -> bool:
        """Publish the last coalesced snapshot before releasing slot ownership."""
        with self._lock:
            if self._pending_snapshot is None:
                return False
            summary, token = self._pending_snapshot
            return self.publish(summary, token, wait=True)


def build_task_summary(worktree: Path, ctl_dir: Path, state_dir: Path, state_root: Path, *,
                       current_tree_hash: str | None = None, verify_recipe: str | None = None) -> dict:
    warnings = []
    unknown = []

    def read(root, relative, limit=256 * 1024):
        try:
            raw = _bounded_review_read(root, relative, limit, missing_ok=True)
            value = json.loads(raw) if raw else {}
            if not isinstance(value, dict):
                raise ValueError('Expected object')
            return value
        except (OSError, ValueError, RecursionError):
            warnings.append('Unavailable or invalid metadata: ' + relative[:100])
            return {}

    def text(value, limit=200):
        return value.encode('utf-8', errors='replace')[:limit].decode('utf-8', errors='ignore') if isinstance(value, str) else ''

    verify = read(state_dir, 'verify_state.json')
    source_times = {'verification': {'observed_at': time.time(),
                                     'recorded_at': text(verify.get('timestamp'), 64) or None}}
    if 'status' in verify and not isinstance(verify['status'], str):
        warnings.append('Invalid verification status metadata')
    recent = []
    receipt_dir = state_dir / 'receipts'
    if receipt_dir.is_dir() and not receipt_dir.is_symlink():
        try:
            with os.scandir(receipt_dir) as entries:
                newest = heapq.nlargest(20, (
                    (entry.stat(follow_symlinks=False).st_mtime_ns, entry.name)
                    for entry in entries if entry.name.endswith('.json') and entry.is_file(follow_symlinks=False)
                ))
            for _, name in newest:
                record = read(state_dir, 'receipts/' + name)
                if record:
                    recent.append({
                        'request_id': text(record.get('req_id'), 64),
                        'action': text(record.get('action'), 64),
                        'rc': record.get('rc') if type(record.get('rc')) is int else None,
                        'completed_at': text(record.get('completed_at'), 64),
                    })
        except OSError:
            warnings.append('Receipt metadata unavailable')
    interrupted = []
    for sequence in sorted(state_dir.glob('seq_*.json'))[:32]:
        values = read(state_dir, sequence.name).get('interrupted', [])
        if isinstance(values, list):
            interrupted.extend(text(v, 64) for v in values[-20:] if isinstance(v, str))
    feedback = read(ctl_dir, 'REVIEW_FEEDBACK.json')
    comments = feedback.get('comments', [])
    comments = comments if isinstance(comments, list) else []
    open_comments = [c for c in comments if isinstance(c, dict) and str(c.get('status', 'open')).lower() != 'resolved']
    blocked = any(str(c.get('severity', 'must_fix')).lower() == 'must_fix' for c in open_comments)
    blocked = blocked or bool(open_comments and str(feedback.get('decision')).lower() == 'changes_requested')
    try:
        jobs = project_task_status(state_dir)
    except (OSError, ValueError, RecursionError):
        jobs = {'registered': [], 'tasks': {}, 'unavailable': True}
        warnings.append('Engineering job state unavailable')
        unknown.append('project_tasks')
    job_times = [value.get('updated_at') for value in jobs.get('tasks', {}).values() if isinstance(value, dict)]
    job_times = [value for value in job_times if type(value) in (int, float) and value >= 0]
    source_times['project_tasks'] = {'observed_at': time.time(), 'recorded_at': max(job_times, default=None)}
    dirty = [text(path) for _, path, _ in parse_porcelain_z(worktree, untracked_all=False) if path]
    branch_rc, branch = sh_git(['rev-parse', '--abbrev-ref', 'HEAD'], cwd=worktree)
    head_rc, head = sh_git(['rev-parse', 'HEAD'], cwd=worktree)
    source_times['worktree'] = {'observed_at': time.time(), 'recorded_at': None}
    if branch_rc or head_rc:
        unknown.append('worktree_head')
    status = text(verify.get('status'), 64) or 'UNKNOWN'
    freshness, reason = 'not_pass', ''
    if status == 'PASS':
        if not isinstance(verify.get('tree_hash'), str) or not verify['tree_hash'] or not verify.get('workspace'):
            status, freshness, reason = 'UNKNOWN', 'unknown', 'Verification identity is incomplete.'
        elif verify.get('workspace') != str(worktree):
            status, freshness, reason = 'STALE', 'stale', 'Verification belongs to a different workspace.'
        else:
            try:
                observed_hash = current_tree_hash if current_tree_hash is not None else FastTreeHasher().compute(worktree)
            except (OSError, ValueError):
                observed_hash = None
            if not isinstance(observed_hash, str) or not observed_hash:
                status, freshness, reason = 'UNKNOWN', 'unknown', 'Current tree could not be checked.'
            elif observed_hash != verify['tree_hash']:
                status, freshness, reason = 'STALE', 'stale', 'Files changed since verification.'
            elif not isinstance(verify_recipe, str) or not verify_recipe.strip():
                status, freshness, reason = 'UNKNOWN', 'unknown', 'Current full verification recipe is unknown.'
            elif verify.get('verify_cmd') != verify_recipe:
                status, freshness, reason = 'STALE', 'stale', 'Verification recipe changed.'
            else:
                freshness = 'current'
    elif status == 'UNKNOWN':
        freshness = 'unknown'
    elif status == 'STALE':
        freshness = 'stale'
    if freshness == 'unknown':
        unknown.append('verification')
    verification = {key: text(verify.get(key), 64) for key in ('run_id', 'timestamp')}
    verification.update(status=status, freshness=freshness)
    if reason:
        verification['reason'] = reason
    return {
        'generated_at': time.time(), 'source_times': source_times,
        'unknown_sources': sorted(set(unknown)), 'snapshot': True,
        'worktree': str(worktree), 'branch': text(branch), 'head': text(head, 64),
        'verify': verification,
        'dirty_files': dirty[:64], 'dirty_file_count': len(dirty),
        'recent_receipts': recent, 'interrupted_requests': list(dict.fromkeys(interrupted))[-20:],
        'review': {'blocked': blocked or any('REVIEW_FEEDBACK' in w for w in warnings), 'open_count': len(open_comments),
                   'open_comments': [{k: text(c.get(k)) for k in ('id', 'file', 'severity')} | {'line': c.get('line') if type(c.get('line')) is int else None} for c in open_comments[:20]]},
        'project_tasks': jobs, 'automatic_retry': False,
        'next_step': 'Inspect interrupted/failed receipts and current files before choosing the next action. No command has been retried.',
        'warnings': warnings[:20],
    }


def render_task_summary(summary: dict) -> bytes:
    return ('# Task continuation status\n\nThis is a snapshot, not a live service indicator. '
            'Compare generated_at with the current time before relying on it; an offline publisher cannot refresh it. '
            'Reading it does not retry commands.\n\n```json\n'
            + json.dumps(summary, ensure_ascii=False, indent=2) + '\n```\n').encode('utf-8')
