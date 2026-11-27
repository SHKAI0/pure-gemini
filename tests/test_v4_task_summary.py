from __future__ import annotations

import json
import os
import pathlib
import tempfile
import time
import unittest

from ag_v4_lib.git_ops import FastTreeHasher, sh_git
from ag_v4_lib.task_summary import build_task_summary


class TaskSummaryTests(unittest.TestCase):
    def test_native_edits_invalidate_pass_without_rewriting_private_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo, ctl, state = (root / n for n in ('repo', 'ctl', 'state'))
            for p in (repo, ctl, state): p.mkdir()
            sh_git(['init', '-q'], cwd=repo)
            (repo / 'app.py').write_text('value=1\n')
            stored = {'status': 'PASS', 'workspace': str(repo), 'tree_hash': FastTreeHasher().compute(repo),
                      'verify_cmd': 'python3 -m unittest', 'run_id': 'v1', 'timestamp': '2026-11-25 10:00:00'}
            record = state / 'verify_state.json'
            record.write_text(json.dumps(stored))
            before = record.read_bytes()
            summary = build_task_summary(repo, ctl, state, root, verify_recipe='python3 -m unittest')
            self.assertEqual(summary['verify']['status'], 'PASS')
            self.assertEqual(summary['verify']['freshness'], 'current')
            (repo / 'app.py').write_text('value=2\n')
            summary = build_task_summary(repo, ctl, state, root, verify_recipe='python3 -m unittest')
            self.assertEqual(summary['verify']['status'], 'STALE')
            self.assertEqual(summary['verify']['freshness'], 'stale')
            self.assertEqual(record.read_bytes(), before)
            self.assertFalse(summary['automatic_retry'])

    def test_pass_requires_known_matching_recipe_and_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo, ctl, state = (root / n for n in ('repo', 'ctl', 'state'))
            for p in (repo, ctl, state): p.mkdir()
            sh_git(['init', '-q'], cwd=repo)
            record = state / 'verify_state.json'
            value = {'status': 'PASS', 'workspace': str(repo), 'tree_hash': 'same', 'verify_cmd': 'pytest'}
            record.write_text(json.dumps(value))
            result = build_task_summary(repo, ctl, state, root, current_tree_hash='same')
            self.assertEqual(result['verify']['status'], 'UNKNOWN')
            self.assertIn('verification', result['unknown_sources'])
            result = build_task_summary(repo, ctl, state, root, current_tree_hash='same', verify_recipe='other')
            self.assertEqual(result['verify']['status'], 'STALE')
            value['workspace'] = str(root / 'other')
            record.write_text(json.dumps(value))
            result = build_task_summary(repo, ctl, state, root, current_tree_hash='same', verify_recipe='pytest')
            self.assertEqual(result['verify']['status'], 'STALE')

    def test_summary_records_observation_times_and_missing_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo, ctl, state = (root / n for n in ('repo', 'ctl', 'state'))
            for p in (repo, ctl, state): p.mkdir()
            sh_git(['init', '-q'], cwd=repo)
            begin = time.time()
            summary = build_task_summary(repo, ctl, state, root)
            self.assertGreaterEqual(summary['generated_at'], begin)
            self.assertLessEqual(summary['generated_at'], time.time())
            self.assertEqual(summary['verify']['status'], 'UNKNOWN')
            self.assertIn('verification', summary['unknown_sources'])
            self.assertIsNone(summary['source_times']['verification']['recorded_at'])
            self.assertGreaterEqual(summary['source_times']['worktree']['observed_at'], begin)
            self.assertFalse(summary['automatic_retry'])

    @unittest.skipIf(os.name == 'nt', 'POSIX filesystem byte names')
    def test_deep_metadata_and_non_utf8_paths_do_not_break_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo, ctl, state = (root / n for n in ('repo','ctl','state'))
            for p in (repo, ctl, state): p.mkdir()
            sh_git(['init','-q'], cwd=repo)
            (state / 'verify_state.json').write_text('{"status":' + '[' * 2000 + '0' + ']' * 2000 + '}')
            try:
                with open(os.fsencode(repo) + b'/bad-\xff.txt', 'wb') as f: f.write(b'x')
            except OSError:
                pass  # APFS may reject non-UTF8 names; the JSON path remains tested.
            summary = build_task_summary(repo, ctl, state, root)
            json.dumps(summary, ensure_ascii=False).encode('utf-8')
            self.assertTrue(summary['warnings'])

    def test_summary_preserves_interruption_and_only_exposes_receipt_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo, ctl, state = (root / n for n in ('repo', 'ctl', 'state'))
            for p in (repo, ctl, state, state / 'receipts'):
                p.mkdir()
            sh_git(['init', '-q'], cwd=repo)
            (repo / 'changed.py').write_text('x=1\n')
            (state / 'verify_state.json').write_text(json.dumps({'status':'FAIL', 'run_id':'v1', 'verify_cmd':'SECRET'}))
            (state / 'seq_t1.json').write_text(json.dumps({'interrupted':['t1_0002']}))
            (state / 'receipts' / 't1_0001.json').write_text(json.dumps({'req_id':'t1_0001','action':'verify','rc':1,'completed_at':'2026-11-25','body':'PRIVATE BODY'}))
            (ctl / 'REVIEW_FEEDBACK.json').write_text(json.dumps({'comments':[{'id':'r1','file':'changed.py','line':1,'severity':'must_fix','body':'PRIVATE COMMENT'}]}))
            summary = build_task_summary(repo, ctl, state, root)
            self.assertEqual(summary['verify']['status'], 'FAIL')
            self.assertEqual(summary['interrupted_requests'], ['t1_0002'])
            self.assertEqual(summary['recent_receipts'][0]['rc'], 1)
            self.assertIn('changed.py', summary['dirty_files'])
            self.assertTrue(summary['review']['blocked'])
            text = json.dumps(summary)
            for secret in ('PRIVATE BODY', 'PRIVATE COMMENT', 'SECRET'):
                self.assertNotIn(secret, text)
            self.assertFalse(summary['automatic_retry'])
            (ctl / 'REVIEW_FEEDBACK.json').write_text(json.dumps({'comments':[{'id':'r1','status':'RESOLVED','severity':'MUST_FIX'}]}))
            self.assertFalse(build_task_summary(repo, ctl, state, root)['review']['blocked'])

    def test_unsafe_or_oversized_records_are_reported_without_reading_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo, ctl, state = (root / n for n in ('repo','ctl','state'))
            for p in (repo, ctl, state): p.mkdir()
            sh_git(['init','-q'], cwd=repo)
            target = root / 'secret.json'
            target.write_text('{"status":"SENSITIVE"}')
            (state / 'verify_state.json').symlink_to(target)
            summary = build_task_summary(repo, ctl, state, root)
            self.assertEqual(summary['verify']['status'], 'UNKNOWN')
            self.assertTrue(summary['warnings'])
            self.assertNotIn('SENSITIVE', json.dumps(summary))


if __name__ == '__main__': unittest.main()
