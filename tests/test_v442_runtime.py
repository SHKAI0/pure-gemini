from __future__ import annotations

import json
import hashlib
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from ag_v4_lib.git_ops import sh_git
from ag_v4_lib.mcp_server import MCPStdioServer
from ag_v4_lib.runner_v4 import V4Runner
from ag_v4_lib.task_summary import TaskSummaryPublisher


class NativeFirstRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        sh_git(['init', '-q'], cwd=self.repo)
        sh_git(['-c', 'user.name=T', '-c', 'user.email=t@example.invalid',
                'commit', '--allow-empty', '-qm', 'initial'], cwd=self.repo)

    def runner(self):
        runner = V4Runner(self.repo, self.root / 'ctl', self.root / 'private' / 'slot', 'none', quiet=True)
        self.addCleanup(runner.close)
        return runner

    def test_mcp_wait_preserves_run_identity(self):
        bridge = Mock()
        bridge.call_slot.return_value = (0, '{"task_state":"running"}')
        rc, body = MCPStdioServer(bridge).execute_tool('pg_project_task',
            {'slot': 'demo', 'op': 'wait', 'name': 'build', 'run_id': 'a' * 32, 'wait_seconds': 0.1})
        self.assertEqual(rc, 0, body)
        self.assertEqual(bridge.call_slot.call_args.args,
            ('demo', {'action': 'project_task', 'op': 'wait', 'name': 'build',
                      'run_id': 'a' * 32, 'wait_seconds': 0.1}))

    def test_throttled_stale_snapshot_is_published_on_next_idle_poll(self):
        ctl = self.root / 'ctl'; ctl.mkdir()
        publisher = TaskSummaryPublisher(ctl)
        with patch('ag_v4_lib.task_summary.time.monotonic', return_value=100):
            self.assertTrue(publisher.publish({'verify': {'status': 'PASS'}}, 'same-task-token'))
            self.assertFalse(publisher.publish({'verify': {'status': 'STALE'}}, 'same-task-token'))
        future = time.time() + 2
        with patch('ag_v4_lib.task_summary.time.monotonic', return_value=102), patch('ag_v4_lib.task_summary.time.time', return_value=future):
            if publisher.needs_refresh('same-task-token'):
                publisher.publish({'verify': {'status': 'STALE'}}, 'same-task-token')
        self.assertIn('STALE', (ctl / 'TASK_STATUS.md').read_text())

    def test_real_mailbox_records_execution_boundaries_once(self):
        runner = self.runner()
        payload = {'request_id': 'measured', 'action': 'status'}
        request = runner.req_dir / 'req_measured.json'
        request.write_text(json.dumps(payload))
        self.assertEqual(runner.poll_once(), 1)
        self.assertIn('EXIT: `0`', (runner.res_dir / 'res_measured.md').read_text())
        from ag_v4_lib import request_metrics
        if not request_metrics._SUPPORTED:
            return  # Diagnostics intentionally degrade without affecting execution.
        log = runner.state / 'metrics' / 'requests.jsonl'
        self.assertTrue(log.is_file(), 'execution must have diagnostic timings')
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        events = [r['event'] for r in rows if r['request_id'] == 'measured']
        self.assertEqual(events, ['pickup', 'execution_start', 'execution_end', 'receipt_publish'])
        request.write_text(json.dumps(payload))
        runner.poll_once()
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(sum(r['event'] == 'execution_start' for r in rows), 1)

    def test_public_receipt_binds_exact_payload_and_collision(self):
        runner = self.runner()
        request = runner.req_dir / 'req_bound.json'
        payload = {'request_id': 'bound', 'action': 'status'}
        request.write_text(json.dumps(payload))
        runner.poll_once()
        digest = hashlib.sha256(b'{"action":"status","request_id":"bound"}').hexdigest()[:32]
        self.assertIn('RequestHash: `' + digest + '`', (runner.res_dir / 'res_bound.md').read_text())
        changed = dict(payload, extra='different')
        request.write_text(json.dumps(changed))
        runner.poll_once()
        digest = hashlib.sha256(b'{"action":"status","extra":"different","request_id":"bound"}').hexdigest()[:32]
        text = (runner.res_dir / 'res_bound.md').read_text()
        self.assertIn('RequestHash: `' + digest + '`', text)
        self.assertIn('ID_COLLISION', text)


if __name__ == '__main__':
    unittest.main()
