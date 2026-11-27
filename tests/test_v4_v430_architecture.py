"""
Comprehensive verification suite for Pure-Gemini V4.3.0 architectural upgrades:
1. Native `stdio` MCP Server (`pure_gemini_mcp.py` & `MCPStdioServer`) — both newline-delimited & Content-Length framing.
2. Lock-aware `HarnessBridge` & One-Shot Synchronous CLI (`pure_gemini_v4.py call` & `pure_gemini_supervisor.py call`)
   co-existing seamlessly with active background Supervisor/Slot daemons AND serverless mode.
3. Optional Docker/Podman `--network none` container sandbox (`isolation="docker"`).
4. Polyglot AST & dependency graph (multi-line TS barrel re-exports, Go `go.mod` packages, Rust `mod`/`use crate::`, comment stripping)
   + `test_impact` transitive affected-test selection.
5. Single-engine default installers (`V4_ONLY=1` default + `pure_gemini_mcp.py` sync).
"""
from __future__ import annotations

import io
import json
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ag_v4_lib import git_ops
from ag_v4_lib.git_ops import (
    build_container_stage_argv,
    normalize_isolation_config,
    run_cmd_stages_bounded,
    sh_git,
)
from ag_v4_lib.mcp_server import HarnessBridge, MCPStdioServer
from ag_v4_lib.runner_v4 import V4Runner
from ag_v4_lib.sqlite_index import IncrementalCodeIndex
from ag_v4_lib.supervisor import GlobalSupervisor


def _init_sample_git_repo(repo_dir: pathlib.Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    sh_git(["init", "-b", "main"], cwd=repo_dir)
    sh_git(["config", "user.name", "Test Bot"], cwd=repo_dir)
    sh_git(["config", "user.email", "bot@example.com"], cwd=repo_dir)
    pkg = repo_dir / "pkg"
    tests_d = repo_dir / "tests"
    pkg.mkdir()
    tests_d.mkdir()
    (pkg / "__init__.py").write_text("from .core import add_nums\n", encoding="utf-8")
    (pkg / "core.py").write_text("def add_nums(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (pkg / "service.py").write_text(
        "from pkg import add_nums\n\ndef compute_total(x: int) -> int:\n    return add_nums(x, 10)\n",
        encoding="utf-8",
    )
    (tests_d / "__init__.py").write_text("", encoding="utf-8")
    (tests_d / "test_service.py").write_text(
        "import unittest\nfrom pkg.service import compute_total\n\n"
        "class TestService(unittest.TestCase):\n"
        "    def test_compute(self):\n"
        "        self.assertEqual(compute_total(5), 15)\n",
        encoding="utf-8",
    )
    (tests_d / "test_unrelated.py").write_text(
        "import unittest\n\nclass TestUnrelated(unittest.TestCase):\n"
        "    def test_ok(self):\n"
        "        self.assertTrue(True)\n",
        encoding="utf-8",
    )
    sh_git(["add", "-A"], cwd=repo_dir)
    sh_git(["commit", "-m", "initial commit"], cwd=repo_dir)


class TestV430Architecture(unittest.TestCase):
    def test_01_mcp_stdio_server_line_and_content_length_plus_full_gate_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            main_repo = root / "origin_repo"
            ws_root = root / "ws"
            st_root = root / "st"
            _init_sample_git_repo(main_repo)

            # 1. Verify Content-Length framing in-memory (including notification silence & batch support)
            bridge = HarnessBridge(ws_root, st_root)
            srv = MCPStdioServer(bridge)
            in_buf = io.BytesIO()
            out_buf = io.BytesIO()
            MCPStdioServer.write_wire_message(
                in_buf,
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                "content-length",
            )
            MCPStdioServer.write_wire_message(
                in_buf,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                "content-length",
            )
            MCPStdioServer.write_wire_message(
                in_buf,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                "content-length",
            )
            in_buf.seek(0)
            srv.serve_stdio(in_stream=in_buf, out_stream=out_buf)
            out_buf.seek(0)
            msg1 = MCPStdioServer.read_wire_message(out_buf)
            msg2 = MCPStdioServer.read_wire_message(out_buf)
            msg3 = MCPStdioServer.read_wire_message(out_buf)
            self.assertIsNotNone(msg1)
            self.assertIsNotNone(msg2)
            self.assertIsNone(msg3)  # Notification produced zero extra frame!
            assert msg1 is not None and msg2 is not None
            self.assertEqual(msg1[1], "content-length")
            self.assertEqual(msg1[0]["result"]["protocolVersion"], "2025-03-26")
            tool_names = {t["name"] for t in msg2[0]["result"]["tools"]}
            self.assertIn("pg_slot_open", tool_names)
            self.assertIn("pg_test_impact", tool_names)
            self.assertIn("pg_checkpoint", tool_names)

            # 2. Spawn real `pure_gemini_mcp.py` child process over newline-delimited stdio and run full dev lifecycle!
            proc = subprocess.Popen(
                [sys.executable, str(REPO_ROOT / "pure_gemini_mcp.py"), "--workspaces-root", str(ws_root), "--state-root", str(st_root)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert proc.stdin is not None and proc.stdout is not None
            try:
                def rpc_call(req_id: int, method: str, params: dict | None = None) -> dict:
                    MCPStdioServer.write_wire_message(
                        proc.stdin,  # type: ignore[arg-type]
                        {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
                        "line",
                    )
                    res = MCPStdioServer.read_wire_message(proc.stdout)  # type: ignore[arg-type]
                    self.assertIsNotNone(res)
                    assert res is not None
                    return res[0]

                init_r = rpc_call(10, "initialize", {"protocolVersion": "2024-11-05"})
                self.assertEqual(init_r["result"]["serverInfo"]["name"], "pure-gemini")

                open_r = rpc_call(
                    11,
                    "tools/call",
                    {
                        "name": "pg_slot_open",
                        "arguments": {
                            "main_repo": str(main_repo),
                            "branch": "feat/mcp-e2e",
                            "slot": "mcp-slot",
                            "verify": f'"{sys.executable}" -m unittest discover -s tests',
                            "spawn_daemon": False,
                        },
                    },
                )
                self.assertFalse(open_r["result"]["isError"], open_r)
                open_data = json.loads(open_r["result"]["content"][0]["text"])
                wt = pathlib.Path(open_data["worktree"])

                # Modify pkg/core.py and run pg_test_impact (should select ONLY tests/test_service.py, NOT test_unrelated.py!)
                (wt / "pkg" / "core.py").write_text(
                    "def add_nums(a: int, b: int) -> int:\n    return a + b\n\n"
                    "def mul_nums(a: int, b: int) -> int:\n    return a * b\n",
                    encoding="utf-8",
                )
                imp_dry = rpc_call(
                    12,
                    "tools/call",
                    {"name": "pg_test_impact", "arguments": {"dry_run": True}},
                )
                self.assertFalse(imp_dry["result"]["isError"], imp_dry)
                imp_info = json.loads(imp_dry["result"]["content"][0]["text"])
                self.assertEqual(imp_info["affected_tests"], ["tests/test_service.py"])

                imp_run = rpc_call(13, "tools/call", {"name": "pg_test_impact", "arguments": {}})
                self.assertFalse(imp_run["result"]["isError"], imp_run)
                self.assertIn("test_service.py", imp_run["result"]["content"][0]["text"])

                # Run full pg_verify -> PASS
                ver_r = rpc_call(14, "tools/call", {"name": "pg_verify", "arguments": {"recipe_id": "full"}})
                self.assertFalse(ver_r["result"]["isError"], ver_r)

                # Simulate an open must_fix review comment blocking pg_checkpoint
                ctl_dir = pathlib.Path(open_data["ctl"])
                (ctl_dir / "REVIEW_FEEDBACK.json").write_text(
                    json.dumps(
                        {
                            "decision": "changes_requested",
                            "comments": [
                                {"id": "c_1", "file": "pkg/core.py", "line": 4, "severity": "must_fix", "body": "Add docstring", "resolved": False}
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                cp_blocked = rpc_call(15, "tools/call", {"name": "pg_checkpoint", "arguments": {"msg": "add mul_nums"}})
                self.assertTrue(cp_blocked["result"]["isError"])
                self.assertIn("REVIEW_CHANGES_REQUESTED", cp_blocked["result"]["content"][0]["text"])

                # Resolve review comment via pg_review and commit via pg_checkpoint
                res_fb = rpc_call(
                    16,
                    "tools/call",
                    {"name": "pg_review", "arguments": {"op": "resolve", "comment_ids": ["c_1"], "note": "addressed"}},
                )
                self.assertFalse(res_fb["result"]["isError"], res_fb)

                cp_ok = rpc_call(17, "tools/call", {"name": "pg_checkpoint", "arguments": {"msg": "add mul_nums"}})
                self.assertFalse(cp_ok["result"]["isError"], cp_ok)
                self.assertIn("COMMIT_VERIFIED_AND_SAVED", cp_ok["result"]["content"][0]["text"])

                # Check MCP resources/list and resources/read
                res_list = rpc_call(18, "resources/list")
                uris = {r["uri"] for r in res_list["result"]["resources"]}
                self.assertIn("pure-gemini://slot/mcp-slot/handoff", uris)
                self.assertIn("pure-gemini://slot/mcp-slot/walkthrough", uris)
                res_read = rpc_call(19, "resources/read", {"uri": "pure-gemini://slot/mcp-slot/walkthrough"})
                self.assertIn("HERMETIC_PURE_ARCHIVE", res_read["result"]["contents"][0]["text"])
            finally:
                proc.stdin.close()
                proc.wait(timeout=10)
                if proc.stderr:
                    proc.stderr.close()
                if proc.stdout:
                    proc.stdout.close()

    def test_02_sync_cli_call_coexists_with_live_background_supervisor_and_slot_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            main_repo = root / "repo"
            ws_root = root / "ws"
            st_root = root / "st"
            _init_sample_git_repo(main_repo)

            sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            stop_evt = threading.Event()

            def _pump_sup() -> None:
                while not stop_evt.is_set():
                    sup.poll_once()
                    time.sleep(0.02)

            t = threading.Thread(target=_pump_sup, daemon=True)
            t.start()
            try:
                # 1. Call `pure_gemini_supervisor.py call --action slot_open` WHILE `sup` holds supervisor.lock!
                p_open = subprocess.run(
                    [
                        sys.executable,
                        str(REPO_ROOT / "pure_gemini_supervisor.py"),
                        "call",
                        "--workspaces-root",
                        str(ws_root),
                        "--state-root",
                        str(st_root),
                        "--action",
                        "slot_open",
                        "--payload",
                        json.dumps(
                            {
                                "main_repo": str(main_repo),
                                "slot": "live-slot",
                                "branch": "feat/live-cli",
                                "verify": f'"{sys.executable}" -m unittest discover -s tests',
                                "spawn_daemon": True,
                            }
                        ),
                        "--json",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(p_open.returncode, 0, p_open.stderr + p_open.stdout)
                open_env = json.loads(p_open.stdout)
                self.assertEqual(open_env["rc"], 0)

                # 2. Call `pure_gemini_v4.py call --slot live-slot --action search_code` WHILE both daemons hold locks!
                p_search = subprocess.run(
                    [
                        sys.executable,
                        str(REPO_ROOT / "pure_gemini_v4.py"),
                        "call",
                        "--workspaces-root",
                        str(ws_root),
                        "--state-root",
                        str(st_root),
                        "--slot",
                        "live-slot",
                        "--action",
                        "search_code",
                        "--payload",
                        json.dumps({"query": "compute_total"}),
                        "--json",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(p_search.returncode, 0, p_search.stderr + p_search.stdout)
                s_env = json.loads(p_search.stdout)
                hits = json.loads(s_env["output"])["hits"]
                self.assertTrue(any(h["symbol"] == "compute_total" for h in hits), hits)
            finally:
                stop_evt.set()
                t.join(timeout=2.0)
                sup.close()

    def test_02b_managed_slot_closes_normally_and_reopens_after_stale_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo = root / "repo"
            _init_sample_git_repo(repo)
            sup = GlobalSupervisor(root / "ws", root / "st", policy_mode="turbo", quiet=True)
            slot_state = root / "st" / "graceful-slot"
            try:
                for generation in range(2):
                    rc, out = sup.execute_supervisor_payload(
                        f"open_{generation}",
                        {"action": "slot_open", "main_repo": str(repo), "slot": "graceful-slot",
                         "branch": "feat/graceful", "verify": "none", "skip_startup_verify": True},
                    )
                    self.assertEqual(rc, 0, out)
                    proc = sup.slot_procs["graceful-slot"][0]
                    self.assertTrue(sup._is_slot_lock_held(slot_state))
                    self.assertFalse((slot_state / "daemon_stop.json").exists())
                    rc, out = sup.execute_supervisor_payload(
                        f"close_{generation}", {"action": "slot_close", "slot": "graceful-slot"})
                    self.assertEqual(rc, 0, out)
                    self.assertEqual(proc.returncode, 0, "Managed daemon must run normal resource cleanup")
                    self.assertFalse(sup._is_slot_lock_held(slot_state))
                    # A stale stop from the old generation must not stop the next daemon.
                    (slot_state / "daemon_stop.json").write_text(json.dumps({"pid": proc.pid}), encoding="utf-8")
            finally:
                sup.close()

    def test_02c_failed_stop_signal_still_reaps_owned_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            sup = GlobalSupervisor(root / "ws", root / "st", policy_mode="turbo", quiet=True)
            try:
                for write_error in (OSError("disk write failed"), ValueError("unsafe stop path")):
                    with self.subTest(write_error=type(write_error).__name__):
                        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
                        sup.slot_procs["failed-stop"] = (proc, {})
                        try:
                            with mock.patch("ag_v4_lib.supervisor.atomic_write_json", side_effect=write_error):
                                self.assertTrue(sup._stop_managed_slot("failed-stop"))
                            self.assertIsNotNone(proc.returncode)
                            self.assertNotIn("failed-stop", sup.slot_procs)
                        finally:
                            if proc.poll() is None:
                                proc.kill()
                                proc.wait(timeout=5)
                            sup.slot_procs.pop("failed-stop", None)
            finally:
                sup.close()

    def test_03_container_isolation_config_argv_and_runner_execution(self) -> None:
        self.assertEqual(normalize_isolation_config("host", ""), ("host", ""))
        self.assertEqual(normalize_isolation_config("docker", ""), ("docker", "python:3.12-slim"))
        self.assertEqual(normalize_isolation_config("podman", "node:22-alpine"), ("docker", "node:22-alpine"))

        for bad_iso, bad_img in (("vm", ""), ("docker", "-v=/:/host"), ("docker", "../evil"), ("docker", "img with space")):
            with self.assertRaises(ValueError):
                normalize_isolation_config(bad_iso, bad_img)

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            argv = build_container_stage_argv(["pytest", "-q"], root, "/usr/bin/docker", "python:3.12-slim")
            self.assertEqual(argv[:5], ["/usr/bin/docker", "run", "--rm", "--network", "none"])
            self.assertIn("--cap-drop", argv)
            self.assertIn("ALL", argv)
            self.assertIn("--security-opt", argv)
            self.assertIn("no-new-privileges", argv)
            self.assertIn(f"{root}:/workspace:rw", argv)
            self.assertEqual(argv[-3:], ["python:3.12-slim", "pytest", "-q"])

            # Graceful exit 127 when no container runtime is installed
            with mock.patch.object(git_ops, "discover_container_runtime", return_value=""):
                rc_no, out_no = run_cmd_stages_bounded(
                    "pytest -q", root, root / "no_docker.log", isolation="docker", container_image="python:3.12-slim"
                )
                self.assertEqual(rc_no, 127)
                self.assertIn("CONTAINER_RUNTIME_UNAVAILABLE", out_no)

            # End-to-end V4Runner `verify` + `checkpoint` with mocked container wrapper executing via sys.executable
            main_repo = root / "c_repo"
            _init_sample_git_repo(main_repo)
            wt = root / "c_wt"
            ctl = root / "c_ctl"
            st = root / "c_st"
            sh_git(["worktree", "add", "-b", "feat/docker", str(wt), "HEAD"], cwd=main_repo)

            captured_container_cmds: list[list[str]] = []
            orig_single = git_ops._run_single_argv_bounded

            def _fake_container_single(exec_argv, cwd, log_fh, timeout, env):
                captured_container_cmds.append(list(exec_argv))
                # Strip the docker wrapper prefix up to the image name and run locally via sys.executable for test proof
                img_idx = exec_argv.index("python:3.12-slim")
                inner = list(exec_argv[img_idx + 1:])
                if inner and inner[0] in {"python3", "python"}:
                    inner[0] = sys.executable
                return orig_single(inner, cwd, log_fh, timeout, env)

            with (
                mock.patch.object(git_ops, "discover_container_runtime", return_value="/usr/local/bin/docker"),
                mock.patch.object(git_ops, "_run_single_argv_bounded", side_effect=_fake_container_single),
            ):
                runner = V4Runner(
                    wt,
                    ctl,
                    st,
                    verify_cmd="python3 -m unittest discover -s tests",
                    main_repo=main_repo,
                    isolation="docker",
                    container_image="python:3.12-slim",
                    quiet=True,
                )
                try:
                    (wt / "pkg" / "core.py").write_text(
                        "def add_nums(a: int, b: int) -> int:\n    return a + b  # isolated\n",
                        encoding="utf-8",
                    )
                    rc_v, _ = runner.execute_payload("r1", {"action": "verify", "recipe_id": "full"})
                    self.assertEqual(rc_v, 0)
                    rc_cp, out_cp = runner.execute_payload("r2", {"action": "checkpoint", "msg": "docker verified commit"})
                    self.assertEqual(rc_cp, 0, out_cp)
                    self.assertIn("DOCKER_NETWORK_NONE(python:3.12-slim)+HERMETIC_PURE_ARCHIVE", out_cp)
                    self.assertGreaterEqual(len(captured_container_cmds), 2)
                    for cmd_seen in captured_container_cmds:
                        self.assertIn("--network", cmd_seen)
                        self.assertIn("none", cmd_seen)
                finally:
                    runner.close()

    def test_04_polyglot_ast_ts_barrels_go_rust_and_comment_stripping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp).resolve() / "poly"
            repo.mkdir()
            (repo / "tsconfig.json").write_text(
                '{\n  // JSONC comment\n  "compilerOptions": { "baseUrl": ".", "paths": { "@/*": ["src/*"] } }\n}\n',
                encoding="utf-8",
            )
            (repo / "src" / "ui").mkdir(parents=True)
            (repo / "src" / "ui" / "Button.tsx").write_text(
                "export const Button = (label: string) => label;\n",
                encoding="utf-8",
            )
            (repo / "src" / "ui" / "index.ts").write_text(
                "// import './nonexistent'\n"
                "export {\n  Button,\n} from './Button';\n",
                encoding="utf-8",
            )
            (repo / "src" / "App.tsx").write_text(
                "/* import './fake' */\n"
                "import {\n  Button,\n} from '@/ui';\n"
                "export function renderApp() { return Button('ok'); }\n",
                encoding="utf-8",
            )

            # Go module + internal package import
            (repo / "go.mod").write_text("module github.com/acme/demo\n\ngo 1.22\n", encoding="utf-8")
            (repo / "internal" / "token").mkdir(parents=True)
            (repo / "internal" / "token" / "jwt.go").write_text(
                "package token\n\ntype Verifier struct {}\nfunc VerifyToken(tok string) bool { return true }\n",
                encoding="utf-8",
            )
            (repo / "main.go").write_text(
                'package main\n\nimport (\n\t"fmt"\n\t"github.com/acme/demo/internal/token"\n)\n\nfunc main() { _ = fmt.Sprintf("%v", token.VerifyToken("x")) }\n',
                encoding="utf-8",
            )

            # Rust crate modules
            (repo / "src" / "lib.rs").write_text("pub mod crypto;\npub mod api;\n", encoding="utf-8")
            (repo / "src" / "crypto.rs").write_text("pub fn hash_bytes(data: &[u8]) -> usize { data.len() }\n", encoding="utf-8")
            (repo / "src" / "api.rs").write_text("use crate::crypto::hash_bytes;\npub fn handle() -> usize { hash_bytes(b\"hi\") }\n", encoding="utf-8")

            rels = [
                "src/ui/Button.tsx",
                "src/ui/index.ts",
                "src/App.tsx",
                "internal/token/jwt.go",
                "main.go",
                "src/lib.rs",
                "src/crypto.rs",
                "src/api.rs",
            ]
            idx = IncrementalCodeIndex(pathlib.Path(tmp) / "poly.db")
            try:
                graph, errs, _ = idx.sync_worktree(repo, rels)
                self.assertEqual(errs, [])
                # TS barrel re-export resolved transitively: App.tsx -> src/ui/index.ts AND src/ui/Button.tsx!
                self.assertIn("src/ui/index.ts", graph["src/App.tsx"]["imports"])
                self.assertIn("src/ui/Button.tsx", graph["src/App.tsx"]["imports"])
                self.assertIn("src/App.tsx", graph["src/ui/Button.tsx"]["imported_by"])
                # Go package resolved: main.go -> internal/token/jwt.go
                self.assertIn("internal/token/jwt.go", graph["main.go"]["imports"])
                # Rust mod & use crate:: resolved: src/lib.rs -> src/crypto.rs, src/api.rs -> src/crypto.rs
                self.assertIn("src/crypto.rs", graph["src/lib.rs"]["imports"])
                self.assertIn("src/crypto.rs", graph["src/api.rs"]["imports"])
            finally:
                idx.close()

    def test_05_installers_default_to_single_engine_and_sync_mcp(self) -> None:
        sh_auto = (REPO_ROOT / "scripts" / "install_autonomy.sh").read_text(encoding="utf-8")
        sh_local = (REPO_ROOT / "scripts" / "install_local.sh").read_text(encoding="utf-8")
        ps_win = (REPO_ROOT / "scripts" / "install_windows.ps1").read_text(encoding="utf-8")
        self.assertIn("V4_ONLY=1", sh_auto)
        self.assertIn("pure_gemini_mcp.py", sh_auto)
        self.assertIn("V4_ONLY=1", sh_local)
        self.assertIn("pure_gemini_mcp.py", sh_local)
        self.assertIn("pure_gemini_mcp.py", ps_win)


if __name__ == "__main__":
    unittest.main()
