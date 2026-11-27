from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from ag_v4_lib import request_metrics as metrics
from ag_v4_lib.platform_compat import lock_file


@unittest.skipUnless(os.name == 'posix' and os.open in os.supports_dir_fd,
                     'Diagnostic store requires pinned POSIX directory operations')
class RequestMetricsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name).resolve() / 'state'
        self.state.mkdir(mode=0o700)
        self.directory = self.state / 'metrics'

    def records(self):
        result = []
        for name in ('requests.jsonl.2', 'requests.jsonl.1', 'requests.jsonl'):
            path = self.directory / name
            if path.exists():
                result.extend(json.loads(line) for line in path.read_text().splitlines())
        return result

    def test_records_ordered_events_with_process_and_clock_identity(self):
        for event in ('pickup', 'execution_start', 'execution_end', 'receipt_publish'):
            metrics.record_request_event(self.state, 'req_1', event)
        records = self.records()
        self.assertEqual([r['event'] for r in records],
                         ['pickup', 'execution_start', 'execution_end', 'receipt_publish'])
        self.assertEqual({r['request_id'] for r in records}, {'req_1'})
        self.assertEqual({r['pid'] for r in records}, {os.getpid()})
        self.assertEqual(len({r['session_id'] for r in records}), 1)
        self.assertTrue(records[0]['session_id'])
        self.assertEqual([r['monotonic_ns'] for r in records],
                         sorted(r['monotonic_ns'] for r in records))
        self.assertTrue(all(r['wall_time_ns'] > 0 for r in records))
        self.assertTrue(all(set(r) == {'request_id', 'event', 'wall_time_ns',
                                     'monotonic_ns', 'pid', 'session_id'} for r in records))

    def test_stage_duration_is_explicit_nonnegative_metadata(self):
        metrics.record_request_event(self.state, 'req_2', 'stage_end',
                                     duration_ns=123456, stage='verify')
        self.assertEqual(self.records()[0]['duration_ns'], 123456)
        self.assertEqual(self.records()[0]['stage'], 'verify')
        for invalid in (-1, True, float('nan'), '123', 10 ** 100):
            metrics.record_request_event(self.state, 'invalid', 'stage_end',
                                         duration_ns=invalid, stage='verify')
        self.assertEqual(len(self.records()), 1)

    def test_unapproved_metadata_is_dropped_without_creating_logs(self):
        for request, event, stage in (
            ('req', 'authorization=private', ''),
            ('req', 'stage_end', 'npm build --token=private'),
            ('../secret', 'pickup', ''),
            ('req\nsecret', 'pickup', ''),
            ('x' * 65, 'pickup', ''),
        ):
            metrics.record_request_event(self.state, request, event, stage=stage)
        self.assertFalse(self.directory.exists())

    def test_rotates_before_limit_and_keeps_three_valid_logs(self):
        with mock.patch.object(metrics, '_MAX_BYTES', 1024):
            for i in range(100):
                metrics.record_request_event(self.state, f'req_{i}', 'pickup')
        files = list(self.directory.glob('requests.jsonl*'))
        self.assertEqual(len(files), 3)
        self.assertTrue(all(p.stat().st_size <= 1024 for p in files))
        records = self.records()
        self.assertLess(len(records), 100)
        self.assertEqual(records[-1]['request_id'], 'req_99')
        self.assertEqual(len({r['request_id'] for r in records}), len(records))

    def test_threads_do_not_lose_or_interleave_records(self):
        def write(worker):
            for i in range(20):
                metrics.record_request_event(self.state, f't{worker}_{i}', 'pickup')
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(write, range(4)))
        self.assertEqual(len(self.records()), 80)
        self.assertEqual(len({r['request_id'] for r in self.records()}), 80)

    def test_processes_serialize_complete_json_lines(self):
        script = '''
import sys
from pathlib import Path
from ag_v4_lib.request_metrics import record_request_event
for i in range(20):
    record_request_event(Path(sys.argv[1]), 'p' + sys.argv[2] + '_' + str(i), 'pickup')
'''
        processes = [subprocess.Popen([sys.executable, '-c', script, str(self.state), str(i)],
                                      cwd=Path(__file__).resolve().parents[1],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                     for i in range(3)]
        try:
            for proc in processes:
                out, err = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 0, err.decode())
                self.assertEqual(out, b'')
                self.assertEqual(err, b'')
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        records = self.records()
        self.assertEqual(len(records), 60)
        self.assertEqual(len({r['request_id'] for r in records}), 60)
        self.assertEqual(len({r['session_id'] for r in records}), 3)

    def test_busy_diagnostic_lock_does_not_block_the_task(self):
        metrics.record_request_event(self.state, 'before', 'pickup')
        with (self.directory / 'events.lock').open('r+b') as fh:
            lock_file(fh, blocking=False)
            started = time.monotonic()
            self.assertIsNone(metrics.record_request_event(self.state, 'blocked', 'pickup'))
            self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual([r['request_id'] for r in self.records()], ['before'])

    def test_write_failure_is_silent_and_does_not_escape(self):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            with mock.patch.object(metrics.os, 'write', side_effect=OSError('private detail')):
                self.assertIsNone(metrics.record_request_event(self.state, 'failed', 'pickup'))
        self.assertEqual(output.getvalue(), '')
        self.assertEqual(errors.getvalue(), '')
        self.assertEqual(self.records(), [])

    def test_partial_write_failure_does_not_leave_a_broken_json_record(self):
        original = os.write
        attempts = []

        def short_write(fd, data):
            attempts.append(1)
            if len(attempts) == 1:
                return original(fd, data[:20])
            raise OSError('disk full')

        with mock.patch.object(metrics.os, 'write', side_effect=short_write):
            metrics.record_request_event(self.state, 'failed', 'pickup')
        metrics.record_request_event(self.state, 'recovered', 'pickup')
        self.assertEqual([r['request_id'] for r in self.records()], ['recovered'])

    def test_missing_or_non_directory_state_is_not_created(self):
        for path in (self.state / 'missing', self.state / 'file'):
            if path.name == 'file':
                path.write_text('unchanged')
            self.assertIsNone(metrics.record_request_event(path, 'req', 'pickup'))
            self.assertFalse((path / 'metrics').exists())
        self.assertEqual((self.state / 'file').read_text(), 'unchanged')

    @unittest.skipIf(os.name == 'nt', 'POSIX link and mode boundaries')
    def test_symlinked_state_or_metrics_directory_never_writes_outside(self):
        outside = Path(self.temp.name).resolve() / 'outside'
        outside.mkdir(mode=0o700)
        linked = Path(self.temp.name).resolve() / 'linked'
        linked.symlink_to(outside, target_is_directory=True)
        metrics.record_request_event(linked, 'linked', 'pickup')
        self.directory.symlink_to(outside, target_is_directory=True)
        metrics.record_request_event(self.state, 'metrics', 'pickup')
        self.assertEqual(list(outside.iterdir()), [])

    @unittest.skipIf(os.name == 'nt', 'POSIX link and mode boundaries')
    def test_symlinked_log_or_lock_is_not_followed(self):
        outside = Path(self.temp.name).resolve() / 'outside.txt'
        outside.write_text('unchanged')
        self.directory.mkdir(mode=0o700)
        for name in ('requests.jsonl', 'requests.jsonl.1', 'events.lock'):
            with self.subTest(name=name):
                target = self.directory / name
                if target.exists():
                    target.unlink()
                target.symlink_to(outside)
                metrics.record_request_event(self.state, 'escape', 'pickup')
                self.assertEqual(outside.read_text(), 'unchanged')
                target.unlink()

    @unittest.skipIf(os.name == 'nt', 'POSIX hardlink boundary')
    def test_hardlinked_log_is_not_modified(self):
        outside = Path(self.temp.name).resolve() / 'outside.txt'
        outside.write_text('unchanged')
        outside.chmod(0o600)
        self.directory.mkdir(mode=0o700)
        os.link(outside, self.directory / 'requests.jsonl')
        metrics.record_request_event(self.state, 'escape', 'pickup')
        self.assertEqual(outside.read_text(), 'unchanged')

    @unittest.skipIf(os.name == 'nt', 'POSIX privacy permissions')
    def test_insecure_metrics_directory_is_not_used(self):
        self.directory.mkdir(mode=0o777)
        self.directory.chmod(0o777)
        metrics.record_request_event(self.state, 'req', 'pickup')
        self.assertEqual(list(self.directory.iterdir()), [])

    @unittest.skipIf(os.name == 'nt', 'POSIX private permissions')
    def test_new_logs_are_private(self):
        metrics.record_request_event(self.state, 'req', 'pickup')
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
        for path in self.directory.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class UnsupportedMetricsTests(unittest.TestCase):
    def test_unsupported_filesystem_operations_leave_state_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(metrics, '_SUPPORTED', False):
                self.assertIsNone(metrics.record_request_event(Path(tmp), 'req', 'pickup'))
            self.assertEqual(list(Path(tmp).iterdir()), [])


if __name__ == '__main__':
    unittest.main()
