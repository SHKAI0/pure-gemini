from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ag_v4_lib.git_ops import sh_git
from ag_v4_lib.runner_v4 import V4Runner


class TestDashboardFeedback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name).resolve()
        self.repo = self.root / "worktree"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "feedback@example.test")
        self.git("config", "user.name", "Feedback Test")
        (self.repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.repo / "stable.py").write_text("STABLE = 1\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "initial")
        self.ctl = self.root / "ctl"
        self.runner = V4Runner(self.repo, self.ctl, self.root / "state", "none",
                               quiet=True, allow_unverified_commit=True)
        self.addCleanup(self.runner.close)
        self.fb = self.ctl / "REVIEW_FEEDBACK.json"
        (self.repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    def git(self, *args: str) -> str:
        rc, out = sh_git(list(args), cwd=self.repo)
        self.assertEqual(rc, 0, out)
        return out

    def comment(self, **updates) -> dict:
        value = {"id": "c_1", "file": "app.py", "line": 1, "side": "NEW",
                 "severity": "must_fix", "body": "Please check this value.", "status": "open"}
        value.update(updates)
        return value

    def payload(self, **updates) -> dict:
        raw = self.fb.read_bytes() if self.fb.is_file() else b""
        value = {"action": "save_review_feedback", "tree_hash": self.runner.current_tree_hash(),
                 "head_commit": self.git("rev-parse", "HEAD"),
                 "feedback_revision": hashlib.sha256(raw).hexdigest(),
                 "decision": "approved", "comments": [self.comment()]}
        value.update(updates)
        return value

    def save(self, payload: dict) -> tuple[int, str]:
        return self.runner.execute_payload("dashboard_feedback", payload)

    def assert_rejected(self, payload: dict, code: str) -> None:
        before = self.fb.read_bytes() if self.fb.is_file() else None
        rc, out = self.save(payload)
        self.assertEqual(rc, 1, out)
        self.assertEqual(out.split(":", 1)[0], code, out)
        self.assertEqual(self.fb.read_bytes() if self.fb.is_file() else None, before)

    def test_success_persists_metadata_and_must_fix_blocks_real_checkpoint(self) -> None:
        c = self.comment(code_excerpt="VALUE = 2", created_at="2026-11-25T12:00:00Z")
        rc, out = self.save(self.payload(comments=[c]))
        self.assertEqual(rc, 0, out)
        saved = json.loads(self.fb.read_text(encoding="utf-8"))
        self.assertEqual(saved["comments"], [c])
        self.assertEqual(saved["decision"], "approved")
        self.assertEqual(saved["head_commit"], self.git("rev-parse", "HEAD"))
        self.assertEqual(json.loads(out)["feedback_revision"], hashlib.sha256(self.fb.read_bytes()).hexdigest())
        old_head = self.git("rev-parse", "HEAD")
        rc, out = self.runner.execute_payload("blocked", {"action": "checkpoint", "msg": "blocked"})
        self.assertEqual(rc, 1, out)
        self.assertIn("REVIEW_CHANGES_REQUESTED", out)
        self.assertEqual(self.git("rev-parse", "HEAD"), old_head)
        rc, out = self.runner.execute_payload("resolve", {"action": "resolve_feedback", "comment_ids": ["c_1"]})
        self.assertEqual(rc, 0, out)
        rc, out = self.runner.execute_payload("commit", {"action": "checkpoint", "msg": "accepted"})
        self.assertEqual(rc, 0, out)
        self.assertNotEqual(self.git("rev-parse", "HEAD"), old_head)

    def test_actual_tree_change_rejects_even_when_cached_review_is_unchanged(self) -> None:
        rc, out = self.runner.execute_payload("render", {"action": "render_review"})
        self.assertEqual(rc, 0, out)
        request = self.payload()
        file = self.repo / "app.py"
        original_stat = file.stat()
        file.write_text("VALUE = 3\n", encoding="utf-8")
        os.utime(file, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        self.assert_rejected(request, "STALE_REVIEW")

    def test_render_review_exposes_full_head_without_changing_legacy_short_head(self) -> None:
        rc, out = self.runner.execute_payload("render", {"action": "render_review"})
        self.assertEqual(rc, 0, out)
        text = (self.ctl / "REVIEW_DIFF.html").read_text(encoding="utf-8")
        payload = json.loads(text.split('<script id="reviewPayload" type="application/json">', 1)[1].split('</script>', 1)[0])
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(payload.get("head_commit_full"), head)
        self.assertEqual(payload["head_commit"], head[:12])

    def test_moved_head_rejects_even_when_worktree_content_is_unchanged(self) -> None:
        request = self.payload()
        self.git("commit", "--allow-empty", "-q", "-m", "moved head")
        self.assertEqual(request["tree_hash"], self.runner.current_tree_hash())
        self.assert_rejected(request, "STALE_REVIEW")

    def test_cas_compares_exact_bytes_and_preserves_concurrent_feedback(self) -> None:
        self.fb.write_text('{"decision":"approved","comments":[]}', encoding="utf-8")
        request = self.payload()
        self.fb.write_text('{ "decision": "approved", "comments": [] }\n', encoding="utf-8")
        self.assert_rejected(request, "FEEDBACK_CONFLICT")

    def test_resolve_feedback_invalidates_an_open_review(self) -> None:
        self.fb.write_text(json.dumps({"decision": "changes_requested", "comments": [self.comment()]}), encoding="utf-8")
        request = self.payload()
        rc, out = self.runner.execute_payload("resolve", {"action": "resolve_feedback", "comment_ids": "all", "note": "Fixed"})
        self.assertEqual(rc, 0, out)
        self.assert_rejected(request, "FEEDBACK_CONFLICT")

    def test_retained_comments_keep_known_resolution_metadata(self) -> None:
        existing = self.comment(file="removed.py", line=200, status="resolved", resolved_at="2026-11-25T12:00:00Z", resolution_note="Fixed")
        self.fb.write_text(json.dumps({"decision": "approved", "comments": [existing]}), encoding="utf-8")
        incoming = {key: value for key, value in existing.items() if key not in {"resolved_at", "resolution_note"}}
        rc, out = self.save(self.payload(comments=[incoming]))
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(self.fb.read_text())["comments"], [existing])
        self.assert_rejected(self.payload(comments=[self.comment(file="removed.py", line=201)]), "INVALID_FEEDBACK")

    def test_new_untracked_file_comments_use_real_lines_without_staging(self) -> None:
        (self.repo / "new.py").write_text("ONE = 1\nTWO = 2\n", encoding="utf-8")
        rc, out = self.save(self.payload(comments=[self.comment(file="new.py", line=2)]))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assert_rejected(self.payload(comments=[self.comment(file="new.py", line=3)]), "INVALID_FEEDBACK")

    def test_invalid_schema_coordinates_and_utf8_limits_do_not_write(self) -> None:
        bad_requests = [
            {"decision": "maybe"}, {"decision": True}, {"comments": {}},
            {"head_commit": self.git("rev-parse", "HEAD")[:12]}, {"feedback_revision": "bad"},
            {"tree_hash": []}, {"comments": [self.comment()] * 2},
            {"comments": [self.comment(id=f"c_{n}") for n in range(101)]},
            {"comments": [self.comment(id=f"c_{n}", body="x" * 3999) for n in range(70)]},
        ]
        for changes in ({"line": True}, {"line": 0}, {"line": -1}, {"line": 10000}, {"line": "1"},
                        {"body": "汉" * 1334}, {"body": {}}, {"severity": "critical"}, {"status": "closed"},
                        {"id": "../bad"}, {"id": "c" * 81}, {"side": "BOTH"},
                        {"created_at": {}}, {"code_excerpt": "x" * 2001}, {"file": "stable.py"},
                        {"file": "../outside"}, {"file": "/etc/passwd"}, {"file": ".git/config"},
                        {"file": "-app.py"}, {"file": "a/../../outside"}, {"file": "app.py\u0000"}):
            bad_requests.append({"comments": [self.comment(**changes)]})
        for changes in bad_requests:
            with self.subTest(changes=str(changes)[:100]):
                self.assert_rejected(self.payload(**changes), "INVALID_FEEDBACK")

    def test_feedback_symlink_is_rejected_without_touching_target(self) -> None:
        target = self.root / "outside.json"
        target.write_text('{"decision":"approved","comments":[]}', encoding="utf-8")
        self.fb.symlink_to(target)
        self.assert_rejected(self.payload(), "INVALID_FEEDBACK")
        self.assertTrue(self.fb.is_symlink())

    def test_symlink_comment_paths_are_rejected_even_when_present_in_diff(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret.py").write_text("secret\n", encoding="utf-8")
        (self.repo / "link.py").symlink_to(outside / "secret.py")
        (self.repo / "linked").symlink_to(outside, target_is_directory=True)
        for name in ("link.py", "linked/secret.py"):
            with self.subTest(name=name):
                self.assert_rejected(self.payload(comments=[self.comment(file=name)]), "INVALID_FEEDBACK")

    def test_malformed_or_oversized_existing_feedback_cannot_be_replaced_by_approval(self) -> None:
        for raw in (b"{", b"[]", b"", b'{"decision":"approved","comments":{}}',
                    b'{"decision":"approved","comments":[false]}', b" " * (256 * 1024 + 1)):
            with self.subTest(raw=raw[:80]):
                self.fb.write_bytes(raw)
                self.assert_rejected(self.payload(comments=[]), "INVALID_FEEDBACK")


if __name__ == "__main__":
    unittest.main()
