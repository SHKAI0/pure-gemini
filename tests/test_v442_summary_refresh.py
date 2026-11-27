from __future__ import annotations

import concurrent.futures
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from ag_v4_lib.activity import maintenance_guard, activity_status
from ag_v4_lib.git_ops import sh_git
from ag_v4_lib.project_tasks import execute_project_task, project_task_status
from ag_v4_lib.runner_v4 import V4Runner
from ag_v4_lib.supervisor import GlobalSupervisor


@unittest.skipIf(os.name == 'nt', 'Real registered POSIX process fixtures')
class SummaryRefreshTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.main = self.root / 'main'; self.main.mkdir()
        for args in (['init', '-q', '-b', 'main'], ['config', 'user.name', 'Test'],
                     ['config', 'user.email', 'test@example.test']):
            self.assertEqual(sh_git(args, cwd=self.main)[0], 0)
        (self.main / 'app.py').write_text('value=1\n')
        self.assertEqual(sh_git(['add', '.'], cwd=self.main)[0], 0)
        self.assertEqual(sh_git(['commit', '-qm', 'initial'], cwd=self.main)[0], 0)
        self.sup = GlobalSupervisor(self.root / 'ws', self.root / 'state', quiet=True)
        self.addCleanup(self.sup.close)
        rc, body = self.sup.execute_supervisor_payload('open', {
            'action': 'slot_open', 'main_repo': str(self.main), 'slot': 'demo',
            'branch': 'feat/demo', 'spawn_daemon': False, 'skip_startup_verify': True,
            'project_tasks': {'build': [sys.executable, '-c', "import time; time.sleep(.1); print('done')"]},
        })
        self.assertEqual(rc, 0, body)
        self.tree = self.root / 'ws/demo/worktree'
        self.ctl = self.root / 'ws/demo/ctl'
        self.state = self.root / 'state/demo'
        self.status = self.ctl / 'TASK_STATUS.md'
        self.status.unlink(missing_ok=True)

    def runner(self):
        runner = V4Runner(self.tree, self.ctl, self.state, 'none', main_repo=self.main,
                          workspaces_root=self.root / 'ws', state_root=self.root / 'state', quiet=True)
        self.addCleanup(runner.close)
        return runner

    def finished_job(self):
        rc, body = execute_project_task({'op': 'start', 'name': 'build'}, worktree=self.tree,
                                       state_dir=self.state, state_root=self.root / 'state')
        self.assertEqual(rc, 0, body)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            value = project_task_status(self.state)['tasks']['build']
            if value['state'] == 'exited' and not activity_status(self.root / 'state')['busy']:
                return value
            time.sleep(.02)
        self.fail('job did not finish')

    def snapshot(self):
        return json.loads(self.status.read_text().split('```json\n', 1)[1].split('\n```', 1)[0])

    def test_temporary_runner_flushes_stale_snapshot_before_releasing_ownership(self):
        from ag_v4_lib.git_ops import FastTreeHasher
        config = json.loads((self.state / 'slot_config.json').read_text())
        (self.state / 'verify_state.json').write_text(json.dumps({
            'status': 'PASS', 'workspace': str(self.tree),
            'tree_hash': FastTreeHasher().compute(self.tree),
            'verify_cmd': config['verify_cmd'], 'run_id': 'verified'}))
        self.sup.poll_once()
        self.assertEqual(self.snapshot()['verify']['status'], 'PASS')
        (self.tree / 'app.py').write_text('value=2\n')
        runner = self.runner()
        rc, body = runner.execute_payload('fresh', {'action': 'task_status'})
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(body)['verify']['status'], 'STALE')
        runner.close()
        self.sup.poll_once()
        self.assertEqual(self.snapshot()['verify']['status'], 'STALE')

    def test_runner_publishes_job_completion_on_existing_idle_poll(self):
        runner = self.runner()
        job = self.finished_job()
        handoff_before = (self.ctl / 'HANDOFF.md').read_bytes()
        self.assertEqual(runner.poll_once(), 0)
        self.assertTrue(self.status.is_file())
        result = self.snapshot()
        self.assertEqual(result['project_tasks']['tasks']['build']['run_id'], job['run_id'])
        self.assertEqual(result['project_tasks']['tasks']['build']['state'], 'exited')
        self.assertEqual((self.ctl / 'HANDOFF.md').read_bytes(), handoff_before)

    def test_supervisor_refreshes_registered_slot_without_reinitializing_runner(self):
        binding = (self.state / 'binding.json').read_bytes()
        job = self.finished_job()
        self.assertEqual(self.sup.poll_once(), 0)
        self.assertTrue(self.status.is_file())
        self.assertEqual(self.snapshot()['project_tasks']['tasks']['build']['run_id'], job['run_id'])
        self.assertEqual((self.state / 'binding.json').read_bytes(), binding)

    def test_active_runner_is_the_only_publisher_and_maintenance_defers_refresh(self):
        runner = self.runner()
        self.finished_job()
        self.sup.poll_once()
        self.assertFalse(self.status.exists(), 'supervisor wrote while a runner owns the slot')
        with maintenance_guard(self.root / 'state'):
            runner.poll_once()
            self.assertFalse(self.status.exists())
        runner.poll_once()
        self.assertTrue(self.status.is_file())

    def test_unbound_mismatched_and_symlinked_slots_are_not_published(self):
        self.finished_job()
        binding_path = self.state / 'binding.json'
        config_path = self.state / 'slot_config.json'
        binding = binding_path.read_bytes(); config = config_path.read_bytes()
        binding_path.unlink()
        self.sup.poll_once()
        self.assertFalse(self.status.exists())
        binding_path.write_bytes(binding)
        altered = json.loads(config); altered['slot'] = 'different'
        config_path.write_text(json.dumps(altered))
        self.sup.poll_once()
        self.assertFalse(self.status.exists())
        config_path.write_bytes(config)
        saved_ctl = self.ctl.with_name('saved-ctl')
        self.ctl.rename(saved_ctl); self.ctl.symlink_to(saved_ctl)
        self.sup.poll_once()
        self.assertFalse((saved_ctl / 'TASK_STATUS.md').exists())
        self.ctl.unlink(); saved_ctl.rename(self.ctl)
        outside = self.root / 'outside.md'; outside.write_text('untouched')
        self.status.symlink_to(outside)
        self.sup.poll_once()
        self.assertEqual(outside.read_text(), 'untouched')

    def test_concurrent_status_queries_return_current_data_and_coalesce_writes(self):
        runner = self.runner()
        self.finished_job()
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda n: runner.execute_payload(str(n), {'action': 'task_status'}), range(2)))
        self.assertEqual([r[0] for r in replies], [0, 0])
        self.assertTrue(self.status.is_file())
        written = self.status.stat().st_mtime_ns
        for rc, body in replies:
            self.assertEqual(json.loads(body)['project_tasks']['tasks']['build']['state'], 'exited')
        runner.execute_payload('next', {'action': 'task_status'})
        self.assertEqual(self.status.stat().st_mtime_ns, written)

    def test_offline_summary_remains_a_timestamped_snapshot(self):
        self.finished_job()
        self.sup.poll_once()
        self.assertTrue(self.status.is_file())
        before = self.status.read_bytes()
        generated = self.snapshot()['generated_at']
        self.sup.close()
        time.sleep(.03)
        self.assertGreater(time.time() - generated, .02)
        self.assertEqual(self.status.read_bytes(), before)
        self.assertFalse(self.snapshot()['automatic_retry'])


if __name__ == '__main__':
    unittest.main()
