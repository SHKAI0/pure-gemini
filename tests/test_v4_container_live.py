"""Opt-in real Docker/Podman verification; CI must enable and provision the runtime."""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import tempfile
import time
import unittest

from ag_v4_lib.git_ops import discover_container_runtime, run_cmd_stages_bounded, sh_git
from ag_v4_lib.runner_v4 import V4Runner
from tests.test_v4_v430_architecture import _init_sample_git_repo


@unittest.skipUnless(os.environ.get("PURE_GEMINI_DOCKER_TESTS") == "1", "real container suite is opt-in")
class TestLiveContainer(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.runtime = discover_container_runtime()
        if not cls.runtime:
            raise RuntimeError("PURE_GEMINI_DOCKER_TESTS=1 requires a real Docker/Podman runtime")
        subprocess.run([cls.runtime, "info"], check=True, stdout=subprocess.DEVNULL, timeout=30)

    def test_timed_out_container_cannot_keep_writing_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            (root / "heartbeat.py").write_text(
                "import pathlib, time\nwhile True:\n    pathlib.Path('heartbeat').write_text(str(time.time_ns()))\n    time.sleep(0.05)\n",
                encoding="utf-8",
            )
            rc, output = run_cmd_stages_bounded(
                "python3 heartbeat.py", root, root / "timeout.log", timeout=5,
                isolation="docker", container_image="python:3.12-slim",
            )
            self.assertEqual(rc, 124, output)
            self.assertTrue((root / "heartbeat").is_file(), "container never started the workload")
            heartbeat = (root / "heartbeat").read_text()
            time.sleep(0.3)
            self.assertEqual((root / "heartbeat").read_text(), heartbeat)
            name = re.search(r"--name (pure-gemini-[a-f0-9]+)", output)
            self.assertIsNotNone(name, output)
            remaining = subprocess.run(
                [self.runtime, "ps", "-aq", "--filter", f"name=^{name.group(1)}$"],
                capture_output=True, text=True, check=True, timeout=10,
            )
            self.assertEqual(remaining.stdout.strip(), "")

    def test_auto_runner_executes_pytest_functions_inside_real_container(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo = root / "repo"
            _init_sample_git_repo(repo)
            (repo / "tests" / "test_pytest.py").write_text("def test_false_green():\n    assert False, 'PYTEST_WAS_EXECUTED'\n", encoding="utf-8")
            runner = V4Runner(
                repo, root / "ctl", root / "state", quiet=True,
                verify_cmd="python3 -m pytest -q", isolation="docker", container_image="pure-gemini-ci:pytest",
            )
            try:
                rc, output = runner.execute_payload("pytest-auto", {"action": "test_target", "targets": ["tests/test_pytest.py"]})
                self.assertNotEqual(rc, 0, output)
                self.assertIn("PYTEST_WAS_EXECUTED", output)
            finally:
                runner.close()

    def test_real_container_restricts_network_mounts_and_host_environment(self) -> None:
        # Removing the container wrapper, network restriction, or mount boundary must fail this probe.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            private = root / "private-host-marker"
            private.write_text("host-only", encoding="utf-8")
            probe = (
                "import json, os, pathlib, socket\n"
                "p = pathlib.Path\n"
                "assert p('/.dockerenv').exists() or p('/run/.containerenv').exists()\n"
                "assert p.cwd() == p('/workspace')\n"
                f"assert not p({str(private)!r}).exists()\n"
                "assert 'PURE_GEMINI_HOST_SECRET' not in os.environ\n"
                "assert sorted(x.name for x in p('/sys/class/net').iterdir()) == ['lo']\n"
                "status = dict(line.split(':', 1) for line in p('/proc/self/status').read_text().splitlines())\n"
                "assert int(status['CapEff'].strip(), 16) == 0\n"
                "assert status['NoNewPrivs'].strip() == '1'\n"
                "try:\n"
                "    conn = socket.create_connection(('1.1.1.1', 443), timeout=1)\n"
                "except OSError:\n"
                "    pass\n"
                "else:\n"
                "    conn.close()\n"
                "    raise AssertionError('external network is reachable')\n"
                "p('container-write.txt').write_text('ok')\n"
                "print(json.dumps({'isolated': True}))\n"
            )
            (workspace / "probe.py").write_text(probe, encoding="utf-8")
            env = dict(os.environ, PURE_GEMINI_HOST_SECRET="not-forwarded")
            rc, output = run_cmd_stages_bounded(
                "python3 probe.py", workspace, root / "probe.log", timeout=30,
                env=env, isolation="docker", container_image="python:3.12-slim",
            )
            self.assertEqual(rc, 0, output)
            self.assertTrue(json.loads(output.strip())["isolated"])
            self.assertEqual((workspace / "container-write.txt").read_text(), "ok")
            self.assertEqual(private.read_text(), "host-only")

    def test_real_container_checkpoint_rechecks_clean_archive_and_preserves_failed_edits(self) -> None:
        # Skipping clean-snapshot validation would incorrectly keep the second commit below.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            main = root / "main"
            _init_sample_git_repo(main)
            (main / ".gitignore").write_text("runtime_only.txt\n", encoding="utf-8")
            sh_git(["add", ".gitignore"], cwd=main)
            sh_git(["commit", "-m", "ignore local-only runtime data"], cwd=main)
            worktree = root / "worktree"
            rc, output = sh_git(["worktree", "add", "-b", "container-live", str(worktree), "HEAD"], cwd=main)
            self.assertEqual(rc, 0, output)
            runner = V4Runner(
                worktree, root / "ctl", root / "state", main_repo=main,
                verify_cmd="python3 -m unittest discover -s tests", quiet=True,
                isolation="docker", container_image="python:3.12-slim",
            )
            try:
                core = worktree / "pkg" / "core.py"
                core.write_text(core.read_text() + "\n# container checkpoint\n", encoding="utf-8")
                rc, output = runner.execute_payload("verify-live", {"action": "verify"})
                self.assertEqual(rc, 0, output)
                rc, output = runner.execute_payload("checkpoint-live", {"action": "checkpoint", "msg": "verified in real container"})
                self.assertEqual(rc, 0, output)
                self.assertIn("COMMIT_VERIFIED_AND_SAVED", output)
                _, saved_head = sh_git(["rev-parse", "HEAD"], cwd=worktree)

                test_file = worktree / "tests" / "test_service.py"
                changed = test_file.read_text() + "\nfrom pathlib import Path\nassert Path('runtime_only.txt').read_text() == 'local'\n"
                test_file.write_text(changed, encoding="utf-8")
                (worktree / "runtime_only.txt").write_text("local", encoding="utf-8")
                rc, output = runner.execute_payload("verify-dirty", {"action": "verify"})
                self.assertEqual(rc, 0, output)
                rc, output = runner.execute_payload("reject-dirty", {"action": "checkpoint", "msg": "must be rolled back"})
                self.assertNotEqual(rc, 0, output)
                self.assertEqual(sh_git(["rev-parse", "HEAD"], cwd=worktree)[1], saved_head)
                self.assertEqual(test_file.read_text(), changed)
            finally:
                runner.close()


if __name__ == "__main__":
    unittest.main()
