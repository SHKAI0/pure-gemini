from __future__ import annotations

import json
import os
import stat
import sys
import time
import unittest

from ag_v4_lib.project_tasks import project_task_change_token, project_task_status
from tests import test_v442_summary_refresh as fixtures


@unittest.skipIf(os.name == 'nt', 'Real registered POSIX process fixtures')
class CorruptNotificationMarkerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.SummaryRefreshTests('test_runner_publishes_job_completion_on_existing_idle_poll')
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.marker = self.fixture.state / 'project-tasks/changes.json'

    def test_queued_status_survives_invalid_marker_and_commits_success_receipt(self):
        runner = self.fixture.runner()
        self.marker.write_text('{')
        request_id = 'corrupt_marker_status'
        request = runner.req_dir / ('req_' + request_id + '.json')
        request.write_text(json.dumps({'request_id': request_id, 'action': 'status'}))
        self.assertEqual(runner.poll_once(), 1)
        record = json.loads((runner.priv_res_dir / (request_id + '.json')).read_text())
        self.assertEqual(record['rc'], 0)
        self.assertTrue(self.fixture.status.is_file())
        self.assertFalse(request.exists())
        self.assertEqual(runner.poll_once(), 0)

    def test_supervisor_refreshes_from_real_task_state_when_marker_is_invalid(self):
        completed = self.fixture.finished_job()
        self.marker.write_text('{')
        self.fixture.sup.poll_once()
        self.assertTrue(self.fixture.status.is_file())
        snapshot = self.fixture.snapshot()
        self.assertEqual(snapshot['project_tasks']['tasks']['build']['run_id'], completed['run_id'])
        self.assertEqual(snapshot['project_tasks']['tasks']['build']['state'], 'exited')

    def test_unwritable_marker_does_not_change_task_outcome_and_fallback_tracks_changes(self):
        self.marker.mkdir()
        before = project_task_change_token(self.fixture.state)
        completed = self.fixture.finished_job()
        self.assertEqual(completed['state'], 'exited')
        self.assertEqual(completed['exit_code'], 0)
        after = project_task_change_token(self.fixture.state)
        self.assertNotEqual(before, after)
        self.fixture.sup.poll_once()
        self.assertTrue(self.fixture.status.is_file())

    def test_malformed_task_record_still_fails_validation(self):
        self.marker.write_text('{')
        (self.fixture.state / 'project-tasks/build.json').write_text('{"name":"build","state":[]}')
        with self.assertRaises(ValueError):
            project_task_status(self.fixture.state)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS immutable-file notification failure')
    def test_valid_stale_marker_cannot_hide_the_next_real_run(self):
        first = self.fixture.finished_job()
        self.fixture.sup.poll_once()
        self.assertEqual(self.fixture.snapshot()['project_tasks']['tasks']['build']['run_id'], first['run_id'])
        original = self.marker.read_bytes()
        flags = self.marker.stat().st_flags
        os.chflags(self.marker, flags | stat.UF_IMMUTABLE)
        try:
            second = self.fixture.finished_job()
            self.assertNotEqual(first['run_id'], second['run_id'])
            self.assertEqual(self.marker.read_bytes(), original, 'notification write should have failed')
            time.sleep(1.01)  # Allow the intentional snapshot-write coalescing window.
            self.fixture.sup.poll_once()
            current = self.fixture.snapshot()['project_tasks']['tasks']['build']
            self.assertEqual(current['run_id'], second['run_id'])
            self.assertEqual((current['state'], current['exit_code']), ('exited', 0))
        finally:
            os.chflags(self.marker, flags)


if __name__ == '__main__':
    unittest.main()
