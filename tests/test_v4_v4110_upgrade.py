from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import ag_v4_lib
from ag_v4_lib.desktop_service import DesktopService
from ag_v4_lib.desktop_state import DesktopPaths
from ag_v4_lib.git_ops import provision_workspace_slot, sh_git
from ag_v4_lib.harness_control import (
    SKILL_PROTOCOL_VERSION,
    adopt_or_import_folder,
    create_turn_snapshot,
    is_plan_mode_blocked,
    resolve_project,
)
from ag_v4_lib.mcp_server import HarnessBridge, MCPStdioServer
from ag_v4_lib.supervisor import GlobalSupervisor

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


class TestV4110Upgrade(unittest.TestCase):
    def test_01_plan_unlock_requires_private_onetime_challenge_for_ai_while_host_unlocks_directly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws = root / "ag-workspaces"
            st = root / "ag-runner-state"
            ws.mkdir()
            st.mkdir()
            demo = ws / "demo"
            demo.mkdir()
            (demo / "main.py").write_text("print('v1')\n", encoding="utf-8")
            self.assertTrue(adopt_or_import_folder(ws, st, demo)["ok"])

            bridge = HarnessBridge(ws, st, policy_mode="standard")
            mcp = MCPStdioServer(bridge)
            with patch.dict(os.environ, {"PURE_GEMINI_NO_NOTIFY": "1"}):
                # 1. Lock & test challenge via GlobalSupervisor (then release lock before MCP in-process calls)
                sup = GlobalSupervisor(ws, st, policy_mode="standard")
                try:
                    rc_lock, out_lock = sup.execute_supervisor_payload(
                        "req_lock", {"action": "plan_lock", "project": "demo", "reason": "discussion"}
                    )
                    self.assertEqual(rc_lock, 0, out_lock)
                    self.assertIn("[PLAN_LOCKED]", out_lock)
                    self.assertTrue(is_plan_mode_blocked(st, "demo")[0])

                    # 2. Untrusted AI/Supervisor plan_unlock without unlock_code MUST fail & never leak code
                    rc_un1, out_un1 = sup.execute_supervisor_payload(
                        "req_un1", {"action": "plan_unlock", "project": "demo"}
                    )
                    self.assertEqual(rc_un1, 1, out_un1)
                    parsed_un1 = json.loads(out_un1)
                    self.assertFalse(parsed_un1["ok"])
                    self.assertEqual(parsed_un1["code"], "UNLOCK_CONFIRMATION_REQUIRED")
                    self.assertIn("[UNLOCK_CONFIRMATION_REQUIRED]", parsed_un1["message"])
                    self.assertTrue(is_plan_mode_blocked(st, "demo")[0])
                finally:
                    sup.close()

                chal_file = st / "_desktop" / "unlock_challenge.json"
                self.assertTrue(chal_file.is_file())
                chal_data = json.loads(chal_file.read_text(encoding="utf-8"))
                secret_code = chal_data["code"]
                self.assertRegex(secret_code, r"^PG-\d{6}$")
                # Plaintext code must NEVER appear in tool receipt
                self.assertNotIn(secret_code, out_un1)
                self.assertNotIn(secret_code.split("-")[1], out_un1)

                # 3. Wrong code via MCP must fail and leave project locked
                rc_bad, out_bad = mcp.execute_tool(
                    "pg_plan_mode", {"op": "unlock", "project": "demo", "unlock_code": "PG-000000"}
                )
                self.assertEqual(rc_bad, 1, out_bad)
                self.assertIn("INVALID_UNLOCK_CODE", out_bad)
                self.assertTrue(is_plan_mode_blocked(st, "demo")[0])

                # 4. Correct human-supplied code via MCP unlocks once & consumes challenge
                rc_ok, out_ok = mcp.execute_tool(
                    "pg_plan_mode", {"op": "unlock", "project": "demo", "unlock_code": secret_code}
                )
                self.assertEqual(rc_ok, 0, out_ok)
                self.assertIn("[PLAN_UNLOCKED]", out_ok)
                self.assertFalse(is_plan_mode_blocked(st, "demo")[0])
                self.assertFalse(chal_file.exists())

                # 5. Replaying consumed code must fail after re-lock
                rc_relock, _ = mcp.execute_tool("pg_plan_mode", {"op": "lock", "project": "demo"})
                self.assertEqual(rc_relock, 0)
                self.assertTrue(is_plan_mode_blocked(st, "demo")[0])
                rc_rep, out_rep = mcp.execute_tool(
                    "pg_plan_mode", {"op": "unlock", "project": "demo", "unlock_code": secret_code}
                )
                self.assertEqual(rc_rep, 1, out_rep)
                self.assertIn("UNLOCK_CHALLENGE_MISSING", out_rep)
                self.assertTrue(is_plan_mode_blocked(st, "demo")[0])

                # 6. Direct host CLI (`pure_gemini_supervisor.py call --action plan_unlock`, e.g. Windows Tray) unlocks directly
                cli_env = dict(os.environ)
                cli_env["PYTHONUTF8"] = "1"
                cli_env["PYTHONIOENCODING"] = "utf-8"
                cli_proc = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(REPO_ROOT / "pure_gemini_supervisor.py"),
                        "call",
                        "--workspaces-root",
                        str(ws),
                        "--state-root",
                        str(st),
                        "--action",
                        "plan_unlock",
                        "--payload",
                        json.dumps({"project": "demo", "ttl_minutes": 30}),
                        "--json",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=cli_env,
                    timeout=30,
                )
                self.assertEqual(cli_proc.returncode, 0, (cli_proc.stdout or "") + (cli_proc.stderr or ""))
                self.assertFalse(is_plan_mode_blocked(st, "demo")[0])

                # 7. Direct macOS DesktopService unlocks directly without challenge
                rc_relock2, _ = mcp.execute_tool("pg_plan_mode", {"op": "lock", "project": "demo"})
                self.assertEqual(rc_relock2, 0)
                self.assertTrue(is_plan_mode_blocked(st, "demo")[0])
                svc = DesktopService(DesktopPaths(root))
                ds_res = svc.plan_unlock(project="demo")
                self.assertTrue(ds_res["ok"], ds_res)
                self.assertFalse(is_plan_mode_blocked(st, "demo")[0])

    def test_02_compact_handoff_and_undo_preview_via_supervisor_and_mcp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()
            sh_git(["init", "-b", "main"], cwd=repo)
            sh_git(["config", "user.name", "Test"], cwd=repo)
            sh_git(["config", "user.email", "test@example.invalid"], cwd=repo)
            (repo / "app.py").write_text("value = 1\n", encoding="utf-8")
            sh_git(["add", "."], cwd=repo)
            sh_git(["commit", "-m", "init"], cwd=repo)

            ws, st = root / "ws", root / "state"
            wt, _ctl, _slot_st = provision_workspace_slot(repo, ws, st, "pure-gemini/demo", "demo")
            proj = resolve_project(ws, st, "demo")
            assert proj is not None
            create_turn_snapshot(proj, trigger="test_base")

            (wt / "app.py").write_text("value = 999\n", encoding="utf-8")
            (wt / "extra.txt").write_text("new file\n", encoding="utf-8")

            # 1. Preview via Supervisor must be strictly read-only
            sup = GlobalSupervisor(ws, st, policy_mode="standard")
            try:
                rc_prev, out_prev = sup.execute_supervisor_payload(
                    "u_prev", {"action": "undo_turn", "project": "demo", "preview": True}
                )
                self.assertEqual(rc_prev, 0, out_prev)
                prev_data = json.loads(out_prev)
                self.assertTrue(prev_data["ok"])
                self.assertTrue(prev_data["preview"])
                self.assertIn("[UNDO_PREVIEW]", prev_data["message"])
                self.assertIn("app.py", prev_data["affected_files"])
                self.assertIn("extra.txt", prev_data["affected_files"])
                # Disk untouched after preview
                self.assertEqual((wt / "app.py").read_text(encoding="utf-8"), "value = 999\n")
                self.assertTrue((wt / "extra.txt").exists())
            finally:
                sup.close()

            bridge = HarnessBridge(ws, st, policy_mode="standard")
            mcp = MCPStdioServer(bridge)

            # 2. Preview via MCP op="preview" also read-only
            rc_mprev, out_mprev = mcp.execute_tool("pg_undo_turn", {"op": "preview", "project": "demo"})
            self.assertEqual(rc_mprev, 0, out_mprev)
            self.assertIn("[UNDO_PREVIEW]", out_mprev)
            self.assertEqual((wt / "app.py").read_text(encoding="utf-8"), "value = 999\n")

            # 3. Execute real undo via MCP restores baseline snapshot cleanly
            rc_undo, out_undo = mcp.execute_tool("pg_undo_turn", {"op": "undo", "project": "demo", "preview": False})
            self.assertEqual(rc_undo, 0, out_undo)
            self.assertIn("[UNDO_APPLIED]", out_undo)
            self.assertEqual((wt / "app.py").read_text(encoding="utf-8"), "value = 1\n")
            self.assertFalse((wt / "extra.txt").exists())

            # 4. Compact handoff via Supervisor & MCP
            sup2 = GlobalSupervisor(ws, st, policy_mode="standard")
            try:
                rc_ho, out_ho = sup2.execute_supervisor_payload(
                    "ho_1", {"action": "compact_handoff", "project": "demo"}
                )
                self.assertEqual(rc_ho, 0, out_ho)
                ho_data = json.loads(out_ho)
                self.assertTrue(ho_data["ok"])
                self.assertEqual(ho_data.get("badge"), "[COMPACT_HANDOFF_READY]")
                self.assertIn("Compact Handoff", ho_data.get("details", ""))
            finally:
                sup2.close()

            rc_mho, out_mho = mcp.execute_tool("pg_undo_turn", {"op": "handoff", "project": "demo"})
            self.assertEqual(rc_mho, 0, out_mho)
            self.assertIn("[COMPACT_HANDOFF_READY]", out_mho)

    def test_03_skill_version_freshness_warning_and_skill_md_slash_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws, st = root / "ws", root / "state"
            ws.mkdir()
            st.mkdir()
            sup = GlobalSupervisor(ws, st, policy_mode="standard")
            try:
                rc1, out1 = sup.execute_supervisor_payload("v_old", {"action": "ping", "skill_version": "4.7"})
                self.assertEqual(rc1, 0)
                self.assertIn("[SKILL_UPDATE_AVAILABLE]", out1)

                # JSON-returning action stays valid JSON when skill_update_available is injected
                rc2, out2 = sup.execute_supervisor_payload("v_old_json", {"action": "project_list", "skill_version": "4.7"})
                self.assertEqual(rc2, 0)
                parsed = json.loads(out2)
                self.assertIn("skill_update_available", parsed)
                self.assertIn("[SKILL_UPDATE_AVAILABLE]", parsed["skill_update_available"])

                rc3, out3 = sup.execute_supervisor_payload(
                    "v_cur", {"action": "ping", "skill_version": SKILL_PROTOCOL_VERSION}
                )
                self.assertEqual(rc3, 0)
                self.assertNotIn("[SKILL_UPDATE_AVAILABLE]", out3)
            finally:
                sup.close()

        skill_md = (REPO_ROOT / "skills" / "pure-gemini-v4" / "SKILL.md").read_text(encoding="utf-8")
        for token in ("/plan", "/go", "/handoff", "/undo", "/snap", "[UNLOCK_CONFIRMATION_REQUIRED]", "[UNDO_PREVIEW]", SKILL_PROTOCOL_VERSION):
            self.assertIn(token, skill_md)

    def test_04_unified_inspect_and_open_any_folder_git_dirty_and_plain_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp).resolve()
            ws = home / "ag-workspaces"
            st = home / "ag-runner-state"
            ws.mkdir()
            st.mkdir()
            svc = DesktopService(DesktopPaths(home))

            # Dirty Git repo inspection
            repo = home / "dirty_repo"
            repo.mkdir()
            sh_git(["init", "-b", "main"], cwd=repo)
            sh_git(["config", "user.name", "Test"], cwd=repo)
            sh_git(["config", "user.email", "test@example.invalid"], cwd=repo)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            sh_git(["add", "."], cwd=repo)
            sh_git(["commit", "-m", "init"], cwd=repo)
            (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
            (repo / "untracked.txt").write_text("draft\n", encoding="utf-8")

            insp_git = svc.dispatch("inspect-any-folder", folder=repo)
            self.assertTrue(insp_git["ok"], insp_git)
            fi_git = insp_git["folder_info"]
            self.assertEqual(fi_git["kind"], "git_slot")
            self.assertTrue(fi_git["dirty"])
            self.assertGreaterEqual(fi_git["dirty_count"], 2)
            self.assertFalse(fi_git["exists"])

            # Plain non-Git folder inspection & unified open
            notes = ws / "notes"
            notes.mkdir()
            (notes / "todo.md").write_text("# Notes\n", encoding="utf-8")

            insp_plain = svc.dispatch("inspect-any-folder", folder=notes)
            self.assertTrue(insp_plain["ok"], insp_plain)
            fi_plain = insp_plain["folder_info"]
            self.assertEqual(fi_plain["kind"], "managed_dir")
            self.assertFalse(fi_plain["dirty"])

            opened_plain = svc.dispatch("open-any-folder", folder=notes)
            self.assertTrue(opened_plain["ok"], opened_plain)
            self.assertTrue(opened_plain.get("details"))

    def test_05_version_is_4_11_0_and_swift_ui_guards(self):
        self.assertEqual(ag_v4_lib.__version__, "4.12.0")
        swift_src = (REPO_ROOT / "desktop" / "macos" / "PureGemini.swift").read_text(encoding="utf-8")
        for marker in (
            'autosaveName = "PureGeminiStatusItem"',
            'inspect-any-folder',
            'open-any-folder',
            '🛠️ 工具与安全',
            '⚙️ 设置与高级',
        ):
            self.assertIn(marker, swift_src)


if __name__ == "__main__":
    unittest.main()
