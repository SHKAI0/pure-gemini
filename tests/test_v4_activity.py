from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ag_v4_lib.activity import (
    ActivityUnknown, MaintenanceBusy, activity_status, maintenance_guard, operation_lease,
)


class ActivityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def holder(self, kind):
        script = """
import sys
from pathlib import Path
from ag_v4_lib.activity import maintenance_guard, operation_lease
root = Path(sys.argv[1])
with (maintenance_guard(root) if sys.argv[2] == 'maintenance' else operation_lease(root, 'direct')):
    print('ready', flush=True)
    sys.stdin.readline()
"""
        proc = subprocess.Popen([sys.executable, "-c", script, str(self.root), kind],
                                cwd=Path(__file__).resolve().parents[1], text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        def clean():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)
            proc.stdin.close()
            proc.stdout.close()
        self.addCleanup(clean)
        self.assertEqual(proc.stdout.readline().strip(), "ready")
        return proc

    def test_direct_and_daemon_processes_overlap_crash_releases_only_own_work(self):
        first = self.holder("operation")
        second = self.holder("operation")
        self.assertEqual(activity_status(self.root)["active_count"], 2)
        with self.assertRaises(MaintenanceBusy), maintenance_guard(self.root):
            self.fail()
        first.kill()
        first.wait(timeout=5)
        self.assertEqual(activity_status(self.root)["active_count"], 1)
        second.stdin.close()
        second.wait(timeout=5)
        with maintenance_guard(self.root):
            self.assertTrue(activity_status(self.root)["maintenance"])

    def test_live_maintenance_rejects_operations_and_recovers_after_crash(self):
        proc = self.holder("maintenance")
        with self.assertRaises(MaintenanceBusy), operation_lease(self.root, "work"):
            self.fail()
        with self.assertRaises(MaintenanceBusy), maintenance_guard(self.root):
            self.fail()
        proc.kill()
        proc.wait(timeout=5)
        with operation_lease(self.root, "work"):
            self.assertFalse(activity_status(self.root)["maintenance"])

    def test_nested_in_same_thread_is_one_lease_and_no_payload_leaks(self):
        with operation_lease(self.root, "private command, repo, token"):
            with operation_lease(self.root, "subaction"):
                status = activity_status(self.root)
                self.assertEqual(status["active_count"], 1)
                self.assertNotIn("private", str(status))
            self.assertTrue(activity_status(self.root)["busy"])
        self.assertFalse(activity_status(self.root)["busy"])

    @unittest.skipIf(os.name == "nt", "POSIX inherited open file descriptions")
    def test_exec_child_can_retain_outer_lease_after_owner_exits(self):
        with operation_lease(self.root, "monitor") as lease:
            with operation_lease(self.root, "nested") as nested:
                self.assertIsNone(nested)
            self.assertIsNotNone(lease)
            child = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.buffer.read(1)"],
                stdin=subprocess.PIPE, pass_fds=(lease.fileno(),),
            )
        try:
            with self.assertRaises(MaintenanceBusy), maintenance_guard(self.root):
                self.fail()
        finally:
            child.stdin.close()
            child.wait(timeout=5)
        with maintenance_guard(self.root):
            self.assertTrue(activity_status(self.root)["maintenance"])

    def test_unreadable_registry_fails_closed(self):
        (self.root / "activity-v1").write_text("corrupt")
        status = activity_status(self.root)
        self.assertTrue(status["busy"])
        self.assertTrue(status["unknown"])
        for context in (maintenance_guard(self.root), operation_lease(self.root, "work")):
            with self.assertRaises(ActivityUnknown), context:
                self.fail()

    @unittest.skipUnless(hasattr(os, "fork"), "POSIX fork inheritance")
    def test_forked_holder_cannot_release_another_process_lease(self):
        script = """
import os, sys
from pathlib import Path
from ag_v4_lib.activity import operation_lease
root = Path(sys.argv[1])
read_fd, write_fd = os.pipe()
with operation_lease(root, 'work'):
    child = os.fork()
    if child == 0:
        os.close(write_fd)
        os.read(read_fd, 1)
if child:
    print('ready', flush=True)
    sys.stdin.readline()
    os.close(write_fd)
    os.waitpid(child, 0)
"""
        with subprocess.Popen([sys.executable, "-c", script, str(self.root)],
                              cwd=Path(__file__).resolve().parents[1], text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            try:
                self.assertEqual(proc.stdout.readline().strip(), "ready")
                self.assertTrue(activity_status(self.root)["busy"])
            finally:
                proc.stdin.close()
                proc.wait(timeout=5)
        self.assertFalse(activity_status(self.root)["busy"])
