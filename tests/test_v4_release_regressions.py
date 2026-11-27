"""Release-blocking V4.3 regression cases found by independent review."""
from __future__ import annotations

import contextlib
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ag_v4_lib import git_ops, mcp_server, supervisor
from ag_v4_lib.git_ops import sh_git
from ag_v4_lib.mcp_server import HarnessBridge, MCPStdioServer
from ag_v4_lib.runner_v4 import V4Runner
from ag_v4_lib.sqlite_index import IncrementalCodeIndex
from ag_v4_lib.supervisor import GlobalSupervisor
from tests.test_v4_v430_architecture import _init_sample_git_repo


@contextlib.contextmanager
def sample_runner():
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp).resolve()
        repo = root / "repo"
        _init_sample_git_repo(repo)
        runner = V4Runner(repo, root / "ctl", root / "state", quiet=True,
                          verify_cmd=f'"{sys.executable}" -m unittest discover -s tests')
        try:
            yield root, runner
        finally:
            runner.close()


class TestReleaseRegressions(unittest.TestCase):
    def test_impact_runs_tests_after_the_first_25(self) -> None:
        with sample_runner() as (_, runner):
            for i in range(30):
                (runner.repo / "tests" / f"test_fanout_{i:02d}.py").write_text(
                    "import unittest\nfrom pkg.core import add_nums\n"
                    "class TestFanout(unittest.TestCase):\n"
                    "    def test_value(self):\n"
                    + ("        self.fail('AFTER_BATCH_LIMIT')\n" if i == 29 else "        self.assertEqual(add_nums(1, 1), 2)\n"),
                    encoding="utf-8",
                )
            rc, output = runner.execute_payload("dry", {"action": "test_impact", "changed_files": ["pkg/core.py"], "dry_run": True})
            self.assertEqual(rc, 0, output)
            self.assertEqual(len(json.loads(output)["affected_tests"]), 31)
            rc, output = runner.execute_payload("run", {"action": "test_impact", "changed_files": ["pkg/core.py"], "runner": "unittest"})
            self.assertNotEqual(rc, 0, output)
            self.assertIn("AFTER_BATCH_LIMIT", output)

    def test_impact_does_not_discard_changed_inputs_after_50(self) -> None:
        with sample_runner() as (_, runner):
            paths = []
            for i in range(50):
                rel = f"pkg/unrelated_{i:02d}.py"
                (runner.repo / rel).write_text("VALUE = 1\n", encoding="utf-8")
                paths.append(rel)
            paths.append("pkg/core.py")
            rc, output = runner.execute_payload("many", {"action": "test_impact", "changed_files": paths, "dry_run": True})
            self.assertEqual(rc, 0, output)
            self.assertIn("tests/test_service.py", json.loads(output)["affected_tests"])

    def test_deleted_input_falls_back_to_full_verification(self) -> None:
        with sample_runner() as (_, runner):
            runner.build_code_graph()
            (runner.repo / "pkg" / "core.py").unlink()
            rc, output = runner.execute_payload("deleted-dry", {"action": "test_impact", "dry_run": True})
            self.assertEqual(rc, 0, output)
            self.assertEqual(json.loads(output)["status"], "FULL_VERIFY_REQUIRED")
            rc, output = runner.execute_payload("deleted-run", {"action": "test_impact"})
            self.assertNotEqual(rc, 0, output)

    def test_sub_worktree_impact_uses_sub_worktree_changes(self) -> None:
        with sample_runner() as (_, runner):
            rc, output = runner.execute_payload("create", {"action": "sub_worktree", "sub_action": "create", "sub_id": "child"})
            self.assertEqual(rc, 0, output)
            sub = runner.resolve_execution_cwd("child")
            (sub / "pkg" / "core.py").write_text("def add_nums(a, b):\n    return a - b\n", encoding="utf-8")
            rc, output = runner.execute_payload("sub-dry", {"action": "test_impact", "sub_id": "child", "dry_run": True})
            self.assertEqual(rc, 0, output)
            self.assertEqual(json.loads(output)["affected_tests"], ["tests/test_service.py"])
            rc, output = runner.execute_payload("sub-run", {"action": "test_impact", "sub_id": "child", "runner": "unittest"})
            self.assertNotEqual(rc, 0, output)
            self.assertEqual(runner.current_dirty_files(), [])

    def test_mcp_impact_forwards_sub_worktree_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bridge = HarnessBridge(root / "ws", root / "st", default_slot="demo")
            received = []
            with mock.patch.object(bridge, "call_slot", side_effect=lambda slot, payload, **kw: (received.append(payload) or (0, "ok"))):
                MCPStdioServer(bridge).execute_tool("pg_test_impact", {"sub_id": "child"})
            self.assertEqual(received[0].get("sub_id"), "child")

    def test_mcp_resource_rejects_symlink_without_crashing_rpc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            bridge = HarnessBridge(root / "ws", root / "st")
            ctl = bridge.ws_root / "_supervisor" / "ctl"
            ctl.mkdir(parents=True)
            secret = root / "private-marker"
            secret.write_text("RESOURCE_MUST_NOT_ESCAPE", encoding="utf-8")
            link = ctl / "HANDOFF.md"
            try:
                link.symlink_to(secret)
            except OSError:
                self.skipTest("symlink creation is unavailable on this host")
            server = MCPStdioServer(bridge)
            response = server.handle_rpc_object({"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "pure-gemini://supervisor/handoff"}})
            self.assertIn("error", response)
            self.assertNotIn("RESOURCE_MUST_NOT_ESCAPE", json.dumps(response))

    def test_bridge_rejects_receipt_for_replaced_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            with mock.patch.object(GlobalSupervisor, "_probe_host_capabilities", return_value={}):
                sup = GlobalSupervisor(root / "ws", root / "st", quiet=True)
            try:
                bridge = HarnessBridge(root / "ws", root / "st")
                original_write = mcp_server.safe_ctl_write_json

                def replace_request(ctl, path, payload, mode=0o644):
                    replaced = dict(payload, action="ping")
                    result = original_write(ctl, path, replaced, mode=mode)
                    sup.poll_once()
                    return result

                with mock.patch.object(mcp_server, "safe_ctl_write_json", side_effect=replace_request):
                    rc, output = bridge._dispatch_to_live_supervisor({"action": "slot_list"}, timeout=2)
                self.assertNotEqual(rc, 0, output)
                self.assertIn("RECEIPT_MISMATCH", output)
            finally:
                sup.close()

    def test_slot_dispatch_rejects_receipt_for_replaced_request(self) -> None:
        with sample_runner() as (root, runner):
            with mock.patch.object(GlobalSupervisor, "_probe_host_capabilities", return_value={}):
                sup = GlobalSupervisor(root / "ws", root / "sup-state", quiet=True)
            try:
                original_write = supervisor.safe_ctl_write_json

                def replace_request(ctl, path, payload, mode=0o644):
                    result = original_write(ctl, path, dict(payload, action="ping"), mode=mode)
                    runner.poll_once()
                    return result

                with mock.patch.object(supervisor, "safe_ctl_write_json", side_effect=replace_request):
                    rc, output = sup._dispatch_via_slot_mailbox("demo", runner.ctl, runner.state, "test", {"action": "status"}, timeout=2)
                self.assertNotEqual(rc, 0, output)
                self.assertIn("RECEIPT_MISMATCH", output)
            finally:
                sup.close()

    def test_container_diagnostics_do_not_execute_host_linters(self) -> None:
        with sample_runner() as (_, runner):
            runner.isolation, runner.container_image = "docker", "python:3.12-slim"
            with mock.patch("ag_v4_lib.runner_v4.shutil.which", return_value="/host/bin/ruff"), mock.patch(
                "ag_v4_lib.runner_v4.subprocess.run", side_effect=AssertionError("host linter executed")
            ):
                rc, output = runner.execute_payload("diag", {"action": "diagnose", "targets": ["pkg/core.py"]})
            self.assertEqual(rc, 0, output)
            self.assertIn("python_ast", output)
            self.assertIn("diag_cmd", output)

    def test_container_auto_runner_honors_pytest_recipe(self) -> None:
        with sample_runner() as (_, runner):
            runner.isolation, runner.container_image = "docker", "python:3.12-slim"
            runner.recipes["full"] = "python3 -m pytest -q"
            commands = []

            def execute(cmd, *args, **kwargs):
                commands.append(cmd)
                return 1, "pytest assertion failure"

            with mock.patch("ag_v4_lib.runner_v4.run_cmd_stages_bounded", side_effect=execute):
                runner.execute_payload("auto", {"action": "test_target", "targets": ["tests/test_service.py"]})
            self.assertEqual(commands[0][:3], ["python3", "-m", "pytest"])

    def test_container_timeout_cleans_up_its_named_container(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            active = set()

            def timed_out(argv, *args):
                name = argv[argv.index("--name") + 1] if "--name" in argv else "unidentified-container"
                active.add(name)
                return 124, [], [], 0

            def container_cli(argv, **kwargs):
                if argv[1:3] == ["rm", "--force"]:
                    active.discard(argv[3])
                return subprocess.CompletedProcess(argv, 0)

            with mock.patch.object(git_ops, "discover_container_runtime", return_value="docker"), mock.patch.object(
                git_ops, "_run_single_argv_bounded", side_effect=timed_out
            ), mock.patch.object(git_ops.subprocess, "run", side_effect=container_cli):
                rc, _ = git_ops.run_cmd_stages_bounded("python3 long_test.py", root, root / "timeout.log", isolation="docker")
            self.assertEqual(rc, 124)
            self.assertEqual(active, set(), "timed-out container is still running")

    def test_serverless_bridge_does_not_claim_a_durable_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo = root / "repo"
            _init_sample_git_repo(repo)
            bridge = HarnessBridge(root / "ws", root / "st")
            rc, output = bridge.call_supervisor({"action": "slot_open", "slot": "daemon", "main_repo": str(repo), "spawn_daemon": True, "skip_startup_verify": True})
            self.assertNotEqual(rc, 0, output)
            self.assertIn("BACKGROUND_SUPERVISOR_REQUIRED", output)

    def test_go_same_package_tests_and_rust_grouped_use_are_in_graph(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo = root / "repo"
            (repo / "src").mkdir(parents=True)
            fixture = {
                "go.mod": "module example.test/demo\n",
                "core.go": "package demo\nfunc Add(a, b int) int { return a+b }\n",
                "core_test.go": 'package demo\nimport "testing"\nfunc TestAdd(t *testing.T) { if Add(1,1) != 2 { t.Fatal("bad") } }\n',
                "src/core.rs": "pub fn value() -> i32 { 1 }\n",
                "src/other.rs": "use crate::{core::value};\npub fn call() -> i32 { value() }\n",
            }
            for rel, content in fixture.items():
                (repo / rel).write_text(content, encoding="utf-8")
            idx = IncrementalCodeIndex(root / "index.db")
            try:
                graph, errors, _ = idx.sync_worktree(repo, list(fixture))
                self.assertEqual(errors, [])
                with self.subTest(language="go"):
                    self.assertIn("core_test.go", graph["core.go"]["imported_by"])
                with self.subTest(language="rust"):
                    self.assertIn("src/core.rs", graph["src/other.rs"]["imports"])
            finally:
                idx.close()


if __name__ == "__main__":
    unittest.main()
