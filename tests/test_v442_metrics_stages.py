from __future__ import annotations

import json
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ag_v4_lib import project_tasks, request_metrics
from ag_v4_lib.git_ops import sh_git
from ag_v4_lib.runner_v4 import V4Runner
from ag_v4_lib.supervisor import GlobalSupervisor


class StageMetricsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        sh_git(['init', '-q'], cwd=self.repo)
        (self.repo / 'probe.py').write_text(
            'import sys,time\ntime.sleep(.04)\nprint("stage-ran")\nsys.exit(int(sys.argv[1]))\n')
        sh_git(['add', 'probe.py'], cwd=self.repo)
        rc, out = sh_git(['-c', 'user.name=T', '-c', 'user.email=t@example.invalid',
                          'commit', '-qm', 'stage fixture'], cwd=self.repo)
        self.assertEqual(rc, 0, out)
        self.state = self.base / 'private' / 'slot'

    def runner(self):
        command = shlex.quote(sys.executable) + ' -I -B probe.py '
        runner = V4Runner(self.repo, self.base / 'ctl', self.state,
                          command + '0', quick_verify_cmd=command + '7', quiet=True)
        self.addCleanup(runner.close)
        return runner

    def records(self, state=None):
        path = (state or self.state) / 'metrics' / 'requests.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_real_full_and_quick_verify_record_matching_request_stages(self):
        runner = self.runner()
        for recipe, trigger, expected_exit in (
            ('full', 'verify_req:full_request', 0),
            ('quick', 'quick_req:quick_request', 7),
        ):
            result = runner.run_recipe_verify(recipe, trigger)
            self.assertEqual(result['exit_code'], expected_exit)
            self.assertIn('stage-ran', result['excerpt'])
        if not request_metrics._SUPPORTED:
            self.assertEqual(self.records(), [])
            return
        stages = [r for r in self.records() if r['event'] == 'stage_end']
        self.assertEqual([(r['request_id'], r['stage']) for r in stages],
                         [('full_request', 'full'), ('quick_request', 'quick')])
        self.assertTrue(all(r['duration_ns'] >= 30_000_000 for r in stages))
        self.assertTrue(all(r['pid'] == os.getpid() for r in stages))

    def test_manual_verify_has_run_correlatable_identity(self):
        runner = self.runner()
        result = runner.run_recipe_verify('full', 'manual')
        self.assertEqual(result['exit_code'], 0)
        if request_metrics._SUPPORTED:
            stages = [r for r in self.records() if r['event'] == 'stage_end']
            self.assertEqual(len(stages), 1)
            self.assertEqual(stages[0]['request_id'], 'verify_' + result['run_id'])

    def test_failed_metric_store_does_not_change_verify_outcome(self):
        runner = self.runner()
        (self.state / 'metrics').write_text('unavailable')
        result = runner.run_recipe_verify('full', 'verify_req:diagnostic_failure')
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(result['status'], 'PASS')
        self.assertEqual((self.state / 'metrics').read_text(), 'unavailable')

    def test_unsupported_metrics_leave_real_verify_working(self):
        runner = self.runner()
        with patch.object(request_metrics, '_SUPPORTED', False):
            result = runner.run_recipe_verify('quick', 'quick_req:unsupported')
        self.assertEqual(result['exit_code'], 7)
        self.assertEqual(self.records(), [])

    def test_browser_validation_failure_still_records_browser_stage(self):
        supervisor = GlobalSupervisor(self.base / 'workspaces', self.base / 'state', quiet=True)
        self.addCleanup(supervisor.close)
        rc, body = supervisor.execute_supervisor_payload(
            'bad_browser', {'action': 'browser', 'steps': [{'action': 'invalid-step'}]})
        self.assertNotEqual(rc, 0)
        self.assertIn('step', body.lower())
        if request_metrics._SUPPORTED:
            stages = [r for r in self.records(supervisor.state) if r['event'] == 'stage_end']
            self.assertEqual([(r['request_id'], r['stage']) for r in stages],
                             [('bad_browser', 'browser')])
            self.assertGreaterEqual(stages[0]['duration_ns'], 0)

    @unittest.skipIf(os.name == 'nt', 'Registered task monitors require POSIX')
    def test_real_registered_tasks_record_monitor_runtime_and_failures(self):
        self.state.mkdir(parents=True)
        project_tasks.configure_tasks(self.state, {
            'prepare': [sys.executable, '-I', '-B', 'probe.py', '0'],
            'build': [sys.executable, '-I', '-B', 'probe.py', '7'],
            'dev': [sys.executable, '-I', '-B', 'probe.py', '0'],
        })
        runs = []
        for name, expected in (('prepare', 0), ('build', 7), ('dev', 0)):
            rc, raw = project_tasks.execute_project_task(
                {'op': 'start', 'name': name}, worktree=self.repo,
                state_dir=self.state, state_root=self.state.parent)
            self.assertEqual(rc, 0, raw)
            run_id = json.loads(raw)['run_id']
            rc, raw = project_tasks.execute_project_task(
                {'op': 'wait', 'name': name, 'run_id': run_id, 'wait_seconds': 3},
                worktree=self.repo, state_dir=self.state, state_root=self.state.parent)
            self.assertEqual(rc, 0, raw)
            final = json.loads(raw)
            self.assertTrue(final['task_completed'])
            self.assertEqual(final['exit_code'], expected)
            runs.append(('task_' + run_id, name))
        if request_metrics._SUPPORTED:
            stages = [r for r in self.records() if r['event'] == 'stage_end']
            self.assertEqual([(r['request_id'], r['stage']) for r in stages], runs)
            self.assertTrue(all(r['pid'] != os.getpid() for r in stages))
            self.assertTrue(all(r['duration_ns'] >= 30_000_000 for r in stages))


if __name__ == '__main__':
    unittest.main()
