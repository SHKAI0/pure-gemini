from __future__ import annotations

import concurrent.futures
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ag_v4_lib import project_tasks as tasks
from ag_v4_lib.activity import MaintenanceBusy, activity_status, maintenance_guard


class ProjectTaskTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.tree = base / "tree"
        self.state = base / "private" / "slot"
        self.tree.mkdir()
        self.state.mkdir(parents=True)
        self.root = self.state.parent

    def register(self, name, script):
        tasks.configure_tasks(self.state, {name: [sys.executable, "-u", "-c", script]})

    def call(self, op, name=None, **kw):
        body = {"op": op}
        if name is not None:
            body["name"] = name
        rc, result = tasks.execute_project_task(body, state_dir=self.state, state_root=self.root,
                                                 worktree=self.tree, **kw)
        self.assertLessEqual(len(result.encode()), 30000)
        return rc, json.loads(result)

    def until(self, predicate):
        end = time.monotonic() + 8
        while time.monotonic() < end:
            value = predicate()
            if value:
                return value
            time.sleep(.025)
        self.fail("timed out waiting for job transition")

    def state_is(self, name, state):
        return self.call("status", name)[1]["state"] == state

    def wait_for_run(self, name, run_id, seconds):
        rc, body = tasks.execute_project_task(
            {"op": "wait", "name": name, "run_id": run_id, "wait_seconds": seconds},
            worktree=self.tree, state_dir=self.state, state_root=self.root)
        return rc, json.loads(body)

    @unittest.skipIf(os.name == "nt", "POSIX monitored task execution")
    def test_wait_observes_one_run_and_preserves_nonzero_exit(self):
        self.register("build", "import pathlib,time,sys; pathlib.Path('once').open('a').write('x'); "
                               "print('finished-output'); time.sleep(.3); sys.exit(7)")
        rc, started = self.call("start", "build")
        self.assertEqual(rc, 0)
        self.assertIn("run_id", started)
        private = json.loads((self.state / "project-tasks/build.json").read_text())
        self.assertNotEqual(started["run_id"], private["nonce"])
        rc, pending = self.wait_for_run("build", started["run_id"], 0)
        self.assertEqual(rc, 0)
        self.assertEqual(pending["task_state"], "running")
        self.assertFalse(pending["task_completed"])
        rc, result = self.wait_for_run("build", started["run_id"], 2)
        self.assertEqual(rc, 0)
        self.assertTrue(result["task_completed"])
        self.assertEqual((result["task_state"], result["exit_code"]), ("failed", 7))
        self.assertIn("finished-output", result["log"])
        self.assertEqual(result["run_id"], started["run_id"])
        self.assertEqual((self.tree / "once").read_text(), "x")

    @unittest.skipIf(os.name == "nt", "POSIX monitored task execution")
    def test_wait_timeout_does_not_cancel_or_hold_control_lock(self):
        self.register("dev", "import time; time.sleep(5)")
        rc, started = self.call("start", "dev")
        self.assertEqual(rc, 0)
        try:
            began = time.monotonic()
            rc, pending = self.wait_for_run("dev", started.get("run_id", "0" * 32), .05)
            self.assertEqual(rc, 0)
            self.assertLess(time.monotonic() - began, .5)
            self.assertEqual(pending["task_state"], "running")
            self.assertFalse(pending["task_completed"])
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                waiting = pool.submit(self.wait_for_run, "dev", started["run_id"], 2)
                time.sleep(.05)
                self.assertEqual(self.call("stop", "dev")[0], 0)
                rc, stopped = waiting.result(timeout=3)
                self.assertEqual((rc, stopped["task_state"]), (0, "stopped"))
        finally:
            self.call("stop", "dev")
            self.until(lambda: self.state_is("dev", "stopped"))

    @unittest.skipIf(os.name == "nt", "POSIX monitored task execution")
    def test_wait_rejects_replaced_run_without_observing_new_result(self):
        self.register("build", "print('done')")
        rc, first = self.call("start", "build")
        self.assertEqual(rc, 0)
        self.assertIn("run_id", first)
        self.until(lambda: self.state_is("build", "exited"))
        self.until(lambda: not activity_status(self.root)["busy"])
        rc, second = self.call("start", "build")
        if rc != 0:
            time.sleep(0.25)
            rc, second = self.call("start", "build")
        self.assertEqual(rc, 0, second)
        self.assertNotEqual(first["run_id"], second["run_id"])
        rc, reply = self.wait_for_run("build", first["run_id"], 1)
        self.assertNotEqual(rc, 0)
        self.assertEqual(reply["error_code"], "TASK_RUN_CHANGED")
        self.assertEqual(reply["requested_run_id"], first["run_id"])
        self.assertNotIn("exit_code", reply)
        self.until(lambda: self.state_is("build", "exited"))

    def test_wait_rejects_unbounded_or_ambiguous_arguments(self):
        for seconds in (True, -1, 20.01, float("nan"), float("inf"), 10 ** 500, "1"):
            with self.subTest(seconds=seconds):
                self.assertNotEqual(self.wait_for_run("build", "a" * 32, seconds)[0], 0)
        for run_id in (None, "", "../x", "g" * 32):
            self.assertNotEqual(self.wait_for_run("build", run_id, 0)[0], 0)
        self.assertFalse((self.state / "project-tasks").exists())

    def test_wait_control_contention_respects_its_own_deadline(self):
        self.register("build", "print('unused')")
        directory = self.state / "project-tasks"
        with tasks._control(directory):
            began = time.monotonic()
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                result = pool.submit(self.wait_for_run, "build", "a" * 32, .05).result(timeout=.5)
            self.assertNotEqual(result[0], 0)
            self.assertLess(time.monotonic() - began, .5)
        self.assertFalse((directory / "build.json").exists())

    @unittest.skipIf(os.name == "nt", "POSIX monitored task execution")
    def test_lifecycle_change_token_updates_on_finish_without_log_heartbeats(self):
        self.register("build", "from pathlib import Path\nimport time\n"
                      "deadline=time.monotonic()+8\nprint('ready')\n"
                      "while not Path('emit-log').exists() and time.monotonic()<deadline: time.sleep(.02)\n"
                      "print('log-heartbeat')\n"
                      "while not Path('finish-build').exists() and time.monotonic()<deadline: time.sleep(.02)\n"
                      "print('end')")
        self.assertTrue(hasattr(tasks, "project_task_change_token"))
        before = tasks.project_task_change_token(self.state)
        rc, started = self.call("start", "build")
        self.assertEqual(rc, 0)
        try:
            self.until(lambda: "ready" in self.call("logs", "build")[1]["log"])
            running = tasks.project_task_change_token(self.state)
            self.assertNotEqual(before, running)
            (self.tree / 'emit-log').touch()
            self.until(lambda: "log-heartbeat" in self.call("logs", "build")[1]["log"])
            self.assertEqual(running, tasks.project_task_change_token(self.state))
            (self.tree / 'finish-build').touch()
            self.until(lambda: self.state_is("build", "exited"))
            finished = tasks.project_task_change_token(self.state)
            self.assertNotEqual(running, finished)
            final = self.call("status", "build")[1]
            self.assertGreaterEqual(final["updated_at"], started["updated_at"])
            self.assertEqual(finished, tasks.project_task_change_token(self.state))
        finally:
            (self.tree / 'emit-log').touch()
            (self.tree / 'finish-build').touch()
            self.call('stop', 'build')
            self.until(lambda: self.call('status', 'build')[1]['state'] not in ('starting', 'running'))

    def test_private_configuration_validation_and_fixed_schema(self):
        for bad in [[], {"xx": ["ls"]}, {"dev": "ls"}, {"dev": []}, {"dev": [""]},
                    {"dev": ["a\0b"]}, {"dev": ["é" * 2049]}, {"dev": ["a"] * 65}]:
            with self.subTest(bad_type=type(bad)), self.assertRaises(ValueError):
                tasks.validate_definitions(bad)
        self.register("build", "print('private-recipe')")
        self.assertEqual(self.call("status")[1]["registered"], ["build"])
        self.assertNotIn("private-recipe", str(self.call("status")))
        for body in [{"op": "start", "name": "build", "argv": ["x"]}, {"op": "logs"},
                     {"op": "start", "name": []}, {"op": [], "name": "dev"},
                     {"op": "logs", "name": None}, {"op": "status", "name": False}]:
            rc, _ = tasks.execute_project_task(body, worktree=self.tree, state_dir=self.state,
                                                state_root=self.root)
            self.assertNotEqual(rc, 0)
        self.assertNotEqual(self.call("start", "prepare")[0], 0)
        for path in (self.state / "project-tasks").glob("*.json"):
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o077, 0)

    def test_control_heavy_log_reply_survives_receipt_truncation(self):
        from ag_v4_lib.runner_v4 import MAX_RECEIPT_CHARS

        original = "x\x00\x01\x02" * 4000 + "末尾"
        reply = tasks._reply({"name": "build", "state": "exited", "log": original})
        self.assertLessEqual(len(reply.encode("utf-8")), 30000)
        delivered = json.loads(reply[:MAX_RECEIPT_CHARS])
        self.assertTrue(original.endswith(delivered["log"]))
        self.assertTrue(delivered["log"].endswith("末尾"))
        self.assertGreater(len(delivered["log"]), 4000)

    def test_symlink_boundaries(self):
        if os.name == "nt":
            self.skipTest("fixture requires symlinks")
        link = self.tree.parent / "alias"
        link.symlink_to(self.state)
        with self.assertRaises(ValueError):
            tasks.configure_tasks(link, {})
        (self.state / "project-tasks").symlink_to(self.tree)
        with self.assertRaises(ValueError):
            tasks.configure_tasks(self.state, {})
        self.assertEqual(list(self.tree.iterdir()), [])

    @unittest.skipIf(os.name == "nt", "POSIX monitored task execution")
    def test_actual_exit_worktree_and_bounded_logs(self):
        self.register("prepare", "import os,sys; print(chr(0) * 80000); print(os.getcwd()); sys.exit(7)")
        self.assertEqual(self.call("start", "prepare")[0], 0)
        self.until(lambda: self.state_is("prepare", "failed"))
        rc, reply = self.call("logs", "prepare")
        self.assertEqual((rc, reply["exit_code"]), (0, 7))
        self.assertLessEqual(len(reply["log"].encode()), 16384)
        self.assertIn(str(self.tree), reply["log"])
        self.assertLessEqual((self.state / "project-tasks" / "prepare.log").stat().st_size, 16384)
        self.assertEqual(self.call("status")[1]["tasks"]["prepare"]["exit_code"], 7)

    @unittest.skipIf(os.name == "nt", "POSIX monitored task execution")
    def test_parallel_start_stop_and_maintenance(self):
        self.register("dev", "import time; print('ready'); time.sleep(8)")
        with maintenance_guard(self.root):
            self.assertNotEqual(self.call("start", "dev")[0], 0)
        self.assertNotEqual(self.call("start", "dev", isolation="docker")[0], 0)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda _: self.call("start", "dev"), range(2)))
        self.assertEqual(sorted(rc == 0 for rc, _ in replies), [False, True])
        with self.assertRaises(MaintenanceBusy), maintenance_guard(self.root):
            self.fail()
        self.until(lambda: "ready" in self.call("logs", "dev")[1]["log"])
        self.assertEqual(self.call("stop", "dev")[0], 0)
        self.until(lambda: self.state_is("dev", "stopped"))
        self.until(lambda: not activity_status(self.root)["busy"])

    @unittest.skipIf(os.name == "nt", "POSIX monitored task execution")
    def test_real_child_times_out_and_stale_pid_is_never_signalled(self):
        self.register("build", "import time; time.sleep(8)")
        with patch.dict(tasks._TIMEOUTS, build=0.3):
            self.assertEqual(self.call("start", "build")[0], 0)
        self.until(lambda: self.state_is("build", "timed_out"))
        path = self.state / "project-tasks" / "build.json"
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              stdin=subprocess.PIPE) as unrelated:
            try:
                record = json.loads(path.read_text())
                record.update(state="running", pid=unrelated.pid, monitor_pid=unrelated.pid)
                path.write_text(json.dumps(record))
                self.assertTrue(self.state_is("build", "interrupted"))
                self.call("stop", "build")
                self.assertIsNone(unrelated.poll())
            finally:
                unrelated.stdin.close()

    @unittest.skipIf(os.name == "nt", "POSIX process groups")
    def test_direct_child_leaving_group_is_still_stopped_on_timeout(self):
        self.register("build", "import os,time,pathlib; os.setsid(); time.sleep(1); "
                               "pathlib.Path('leaked').touch()")
        with patch.dict(tasks._TIMEOUTS, build=0.2):
            self.assertEqual(self.call("start", "build")[0], 0)
        self.until(lambda: self.state_is("build", "timed_out"))
        self.assertFalse((self.tree / "leaked").exists())

    def test_malformed_private_status_record_is_reported(self):
        self.register("build", "print(1)")
        path = self.state / "project-tasks" / "build.json"
        path.write_text('{"name":"build","state":[]}')
        self.assertNotEqual(self.call("status", "build")[0], 0)

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_guardian_enforces_deadline_while_monitor_suspended(self):
        self.register("dev", "import time,os,pathlib; "
                      "pathlib.Path('monitor').write_text(str(os.getppid())); "
                      "time.sleep(1.5); pathlib.Path('leaked').touch()")
        with patch.dict(tasks._TIMEOUTS, dev=.3):
            self.assertEqual(self.call("start", "dev")[0], 0)
        self.until(lambda: (self.tree / "monitor").exists() and (self.tree / "monitor").read_text().isdigit())
        monitor_pid = int((self.tree / "monitor").read_text())
        os.kill(monitor_pid, signal.SIGSTOP)
        try:
            time.sleep(1.6)
            self.assertFalse((self.tree / "leaked").exists())
        finally:
            os.kill(monitor_pid, signal.SIGCONT)
            self.until(lambda: self.state_is("dev", "timed_out"))

    @unittest.skipIf(os.name == "nt", "POSIX monitored task execution")
    def test_policy_comparison_and_live_redefinition(self):
        self.register("dev", "import time; time.sleep(5)")
        definitions = tasks.load_definitions(self.state)
        self.assertNotEqual(self.call("start", "dev", approved_argv=["unapproved"])[0], 0)
        self.assertEqual(self.call("start", "dev", approved_argv=definitions["dev"])[0], 0)
        try:
            for changed in ({}, {"dev": ["other"]}):
                with self.assertRaises(ValueError):
                    tasks.configure_tasks(self.state, changed)
            tasks.configure_tasks(self.state, dict(definitions, build=["other"]))
            self.assertEqual(tasks.load_definitions(self.state)["dev"], definitions["dev"])
        finally:
            self.call("stop", "dev")
            self.until(lambda: self.state_is("dev", "stopped"))
        tasks.configure_tasks(self.state, {})
        self.assertEqual(tasks.load_definitions(self.state), {})

    @unittest.skipIf(os.name == "nt", "POSIX directory descriptor")
    def test_renamed_worktree_does_not_redirect_launch(self):
        self.register("build", "from pathlib import Path; Path('finished').touch()")
        moved = self.tree.with_name("original")
        other = self.tree.with_name("other")
        other.mkdir()
        real_spawn = subprocess.Popen

        def substitute(*args, **kwargs):
            self.tree.rename(moved)
            self.tree.symlink_to(other)
            return real_spawn(*args, **kwargs)

        with patch.object(tasks.subprocess, "Popen", side_effect=substitute):
            self.assertEqual(self.call("start", "build")[0], 0)
        self.until(lambda: self.state_is("build", "exited"))
        self.assertTrue((moved / "finished").exists())
        self.assertFalse((other / "finished").exists())

    @unittest.skipIf(os.name == "nt", "POSIX monitored task execution")
    def test_ephemeral_caller_exits_before_dev_job_is_stopped(self):
        self.register("dev", "import time; print('connected'); time.sleep(10)")
        code = """
import sys
from pathlib import Path
from ag_v4_lib.project_tasks import execute_project_task
tree, state = map(Path, sys.argv[1:])
rc, body = execute_project_task({"op":"start","name":"dev"}, worktree=tree,
                                state_dir=state, state_root=state.parent)
print(body)
sys.exit(rc)
"""
        caller = subprocess.run([sys.executable, "-c", code, str(self.tree), str(self.state)],
                                capture_output=True, text=True, timeout=5,
                                cwd=Path(__file__).resolve().parents[1])
        self.assertEqual(caller.returncode, 0, caller.stdout + caller.stderr)
        self.assertEqual(json.loads(caller.stdout)["state"], "running")
        self.until(lambda: "connected" in self.call("logs", "dev")[1]["log"])
        with self.assertRaises(MaintenanceBusy), maintenance_guard(self.root):
            self.fail()
        self.assertEqual(self.call("stop", "dev")[0], 0)
        self.until(lambda: self.state_is("dev", "stopped"))

    @unittest.skipIf(os.name == "nt", "POSIX process groups")
    def test_monitor_loss_cleans_its_group(self):
        script = ("import os,time,pathlib; pathlib.Path('child').write_text(str(os.getppid())); "
                  "time.sleep(1.0); pathlib.Path('leaked').touch()")
        self.register("dev", script)
        self.assertEqual(self.call("start", "dev")[0], 0)
        self.until(lambda: (self.tree / "child").exists() and (self.tree / "child").read_text().isdigit())
        monitor_pid = int((self.tree / "child").read_text())
        os.kill(monitor_pid, signal.SIGKILL)
        self.until(lambda: self.state_is("dev", "interrupted"))
        current = self.call("status", "dev")[1]
        rc, result = self.wait_for_run("dev", current["run_id"], 1)
        self.assertEqual((rc, result["task_state"]), (0, "interrupted"))
        self.assertTrue(result["task_completed"])
        self.assertNotEqual(result.get("exit_code"), 0)
        self.until(lambda: not activity_status(self.root)["busy"])
        time.sleep(1.05)
        self.assertFalse((self.tree / "leaked").exists())
