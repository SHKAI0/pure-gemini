"""
Comprehensive V4.6.0 Harness test suite covering:
1. P0 Kernel-Level Read-Only Discussion Lock (Plan Mode: macOS `UF_IMMUTABLE` / POSIX fallback + supervisor/runner gate).
2. P0 Pre-Unlock Automatic Snapshot & One-Click Lossless Undo (both Git slots and non-Git APFS folders).
3. P1 Non-Git Folder In-Place Adoption (`ops-scripts`), External Clone Import (zero escaping symlinks), and Sync-Back.
4. P1 Per-Project Session Ledger (`SESSION_LEDGER.md`), Per-Project Resume Prompt, and 4000-char `AGENTS.md` loading.
5. P2 Local Secret Vault (`0o600`), Forbidden Key Guard, Subprocess Injection, and Dynamic Exact-Value Redaction.
6. MCP Tools (`pg_plan_mode`, `pg_undo_turn`, `pg_ledger`, `pg_folder_adopt`, `pg_secrets`) & `DesktopService`.
"""
from __future__ import annotations

import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ag_v4_lib.desktop_service import DesktopService
from ag_v4_lib.desktop_state import DesktopPaths
from ag_v4_lib.git_ops import sh_git
from ag_v4_lib.harness_control import (
    adopt_or_import_folder,
    build_project_resume_prompt,
    discover_projects,
    get_plan_mode_status,
    set_plan_mode,
    sync_back_managed_folder,
    undo_last_turn,
    update_ledger_entry,
)
from ag_v4_lib.mcp_server import HarnessBridge, MCPStdioServer
from ag_v4_lib.runner_v4 import V4Runner
from ag_v4_lib.secret_vault import (
    clear_runtime_secrets,
    delete_secret,
    list_secret_keys,
    set_secret,
    set_secrets_from_dotenv,
)
from ag_v4_lib.sqlite_index import load_active_repo_rules
from ag_v4_lib.supervisor import GlobalSupervisor, redact_secrets


def _init_git_repo(repo: pathlib.Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    sh_git(["init", "-b", "main"], cwd=repo)
    sh_git(["config", "user.name", "Tester"], cwd=repo)
    sh_git(["config", "user.email", "tester@example.com"], cwd=repo)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "test_app.py").write_text(
        "import os, unittest\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_val(self):\n"
        "        if 'CUSTOM_API_SECRET' in os.environ:\n"
        "            print('LEAK_CHECK=' + os.environ['CUSTOM_API_SECRET'])\n"
        "        self.assertTrue(True)\n",
        encoding="utf-8",
    )
    sh_git(["add", "-A"], cwd=repo)
    sh_git(["commit", "-m", "init"], cwd=repo)


class TestV460Harness(unittest.TestCase):
    def tearDown(self) -> None:
        clear_runtime_secrets()

    def test_01_plan_mode_kernel_lock_blocks_direct_write_rename_and_runner_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            main_repo = root / "origin_repo"
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            _init_git_repo(main_repo)

            sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                rc, out = sup.execute_supervisor_payload(
                    "r1",
                    {
                        "action": "slot_open",
                        "main_repo": str(main_repo),
                        "slot": "demo-slot",
                        "branch": "feat/plan",
                        "verify": f'"{sys.executable}" -m unittest test_app.py',
                        "spawn_daemon": False,
                    },
                )
                self.assertEqual(rc, 0, out)
                wt = ws_root / "demo-slot" / "worktree"

                # Also create a non-Git dir like `ops-scripts` inside ag-workspaces
                xops = ws_root / "ops-scripts"
                xops.mkdir()
                (xops / "poster.py").write_text("MODE = 'safe'\n", encoding="utf-8")

                # Lock Plan Mode globally
                lock_res = set_plan_mode(ws_root, st_root, True)
                self.assertTrue(lock_res["ok"], lock_res)
                self.assertEqual(get_plan_mode_status(ws_root, st_root)["state"], "locked")

                # 1. Direct write AND atomic rename overwrite must fail with PermissionError!
                with self.assertRaises(PermissionError):
                    (wt / "app.py").write_text("MUTATED = 999\n", encoding="utf-8")
                with self.assertRaises(PermissionError):
                    (wt / "new_file.py").write_text("x = 1\n", encoding="utf-8")
                with self.assertRaises(PermissionError):
                    (xops / "poster.py").write_text("MUTATED\n", encoding="utf-8")
                if sys.platform == "darwin":
                    # Atomic replace from outside into locked worktree must also fail at kernel level!
                    tmp_src = root / "outside.py"
                    tmp_src.write_text("ATOMIC_BYPASS\n", encoding="utf-8")
                    with self.assertRaises(PermissionError):
                        os.replace(tmp_src, wt / "app.py")

                # 2. Supervisor blocks mutating host_exec while allowing read-only plan_status/ledger_read
                rc_he, out_he = sup.execute_supervisor_payload(
                    "r2", {"action": "host_exec", "cwd": str(wt), "argv": ["git", "status"]}
                )
                self.assertEqual(rc_he, 1)
                self.assertIn("PLAN_MODE_READONLY", out_he)

                # 3. Slot runner blocks `verify` / `checkpoint`, while allowing `status` and `ledger_update`
                rc_v, out_v = sup.execute_supervisor_payload(
                    "r3", {"action": "slot_dispatch", "slot": "demo-slot", "slot_payload": {"action": "verify"}}
                )
                self.assertEqual(rc_v, 1)
                self.assertIn("PLAN_MODE_READONLY", out_v)

                rc_st, out_st = sup.execute_supervisor_payload(
                    "r4", {"action": "slot_dispatch", "slot": "demo-slot", "slot_payload": {"action": "status"}}
                )
                self.assertEqual(rc_st, 0, out_st)

                # 4. Unlocking restores writability AND automatically takes pre-unlock snapshots!
                unlock_res = set_plan_mode(ws_root, st_root, False)
                self.assertTrue(unlock_res["ok"], unlock_res)
                snap_projs = {s["project"] for s in unlock_res["snapshots_taken"]}
                self.assertIn("demo-slot", snap_projs)
                self.assertIn("ops-scripts", snap_projs)

                # Now writing works again, and `undo_last_turn` restores BOTH Git slot and non-Git `ops-scripts`!
                (wt / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
                (wt / "unwanted.py").write_text("oops\n", encoding="utf-8")
                (xops / "poster.py").write_text("MODE = 'broken'\n", encoding="utf-8")
                (xops / "extra.txt").write_text("junk\n", encoding="utf-8")

                u1 = undo_last_turn(ws_root, st_root, "demo-slot")
                self.assertTrue(u1["ok"], u1)
                self.assertEqual((wt / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
                self.assertFalse((wt / "unwanted.py").exists())
                self.assertTrue(pathlib.Path(u1["safety_backup"]).is_file())

                u2 = undo_last_turn(ws_root, st_root, "ops-scripts")
                self.assertTrue(u2["ok"], u2)
                self.assertEqual((xops / "poster.py").read_text(encoding="utf-8"), "MODE = 'safe'\n")
                self.assertFalse((xops / "extra.txt").exists())
            finally:
                # Ensure unlocked before temp cleanup
                set_plan_mode(ws_root, st_root, False)
                sup.close()

    def test_02_non_git_external_folder_import_sync_back_and_per_project_ledger_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            ws_root.mkdir()
            st_root.mkdir()

            ext_dir = root / "video-scripts"
            ext_dir.mkdir()
            (ext_dir / "render.py").write_text("STYLE = 'cyber'\n", encoding="utf-8")

            # Adopt external folder -> APFS clone into ag-workspaces (zero symlinks!)
            res = adopt_or_import_folder(ws_root, st_root, ext_dir)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["mode"], "imported_clone")
            proj_name = res["project"]["name"]
            work_dir = pathlib.Path(res["project"]["work_dir"])
            self.assertFalse(work_dir.is_symlink())
            self.assertEqual((work_dir / "render.py").read_text(encoding="utf-8"), "STYLE = 'cyber'\n")

            # Modify clone, verify origin untouched until explicit sync_back
            (work_dir / "render.py").write_text("STYLE = 'cinematic'\n", encoding="utf-8")
            (work_dir / "scene2.txt").write_text("new scene\n", encoding="utf-8")
            self.assertEqual((ext_dir / "render.py").read_text(encoding="utf-8"), "STYLE = 'cyber'\n")

            dry = sync_back_managed_folder(ws_root, st_root, proj_name, dry_run=True)
            self.assertTrue(dry["ok"])
            self.assertEqual(dry["added"], ["scene2.txt"])
            self.assertEqual(dry["modified"], ["render.py"])

            synced = sync_back_managed_folder(ws_root, st_root, proj_name, dry_run=False)
            self.assertTrue(synced["ok"], synced)
            self.assertEqual((ext_dir / "render.py").read_text(encoding="utf-8"), "STYLE = 'cinematic'\n")
            self.assertTrue((ext_dir / "scene2.txt").is_file())

            # Update per-project ledger and verify targeted resume prompt + SESSION_LEDGER.md
            update_ledger_entry(
                ws_root,
                st_root,
                proj_name,
                goal="完成视频风格调优",
                current_step="等待确认电影感色调",
                pending_decisions=["片尾是否加字幕"],
                pitfalls=["不要直接覆盖原始素材"],
                browser_channel="chrome",
                browser_session="flow-video",
            )
            ledger_md = (ws_root / "_supervisor" / "ctl" / "SESSION_LEDGER.md").read_text(encoding="utf-8")
            self.assertIn(proj_name, ledger_md)
            self.assertIn("片尾是否加字幕", ledger_md)

            rp = build_project_resume_prompt(ws_root, st_root, proj_name, chrome_ready=True)
            self.assertTrue(rp["ok"])
            self.assertIn(proj_name, rp["details"])
            self.assertIn("片尾是否加字幕", rp["details"])
            self.assertIn('session="flow-video"', rp["details"])

            # Verify AGENTS.md truncation raised well beyond old 800-char limit
            big_agents = root / "agents_test"
            big_agents.mkdir()
            (big_agents / "AGENTS.md").write_text("A" * 1500 + "END_MARKER", encoding="utf-8")
            rules = load_active_repo_rules(big_agents, [])
            self.assertTrue(any("END_MARKER" in r for r in rules), rules)

    def test_03_local_secret_vault_injection_forbidden_keys_and_exact_value_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            main_repo = root / "sec_repo"
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            _init_git_repo(main_repo)

            # Forbidden OS/linker/Python env keys must be rejected!
            for bad_key in ("DYLD_INSERT_LIBRARIES", "LD_PRELOAD", "PYTHONPATH", "PATH", "GIT_SSH_COMMAND"):
                with self.assertRaises(ValueError):
                    set_secret(st_root, "global", bad_key, "evil_value_123456")

            # Store custom prefix-less secret in 0o600 private vault
            raw_secret = "z9x8c7v6b5n4m3k2j1_custom_key"
            r_set = set_secrets_from_dotenv(st_root, "sec-slot", f"CUSTOM_API_SECRET={raw_secret}\n")
            self.assertEqual(r_set["keys_updated"], ["CUSTOM_API_SECRET"])

            vault_file = st_root / "_secrets" / "sec-slot.env"
            self.assertTrue(vault_file.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(vault_file.stat().st_mode), 0o600)

            # list_secret_keys must NEVER return raw secret values!
            listed = json.dumps(list_secret_keys(st_root, "sec-slot"))
            self.assertIn("CUSTOM_API_SECRET", listed)
            self.assertNotIn(raw_secret, listed)

            # Verify injection into V4Runner `verify` AND exact-value redaction in VERIFY_STATUS.md & receipts!
            sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                rc, out = sup.execute_supervisor_payload(
                    "s1",
                    {
                        "action": "slot_open",
                        "main_repo": str(main_repo),
                        "slot": "sec-slot",
                        "branch": "feat/sec",
                        "verify": f'"{sys.executable}" -m unittest test_app.py -v',
                        "spawn_daemon": False,
                    },
                )
                self.assertEqual(rc, 0, out)
                rc_v, out_v = sup.execute_supervisor_payload(
                    "s2",
                    {"action": "slot_dispatch", "slot": "sec-slot", "slot_payload": {"action": "verify"}},
                )
                self.assertEqual(rc_v, 0, out_v)
                self.assertIn("LEAK_CHECK=[REDACTED_SECRET_VAULT]", out_v)
                self.assertNotIn(raw_secret, out_v)

                vmd = (ws_root / "sec-slot" / "ctl" / "VERIFY_STATUS.md").read_text(encoding="utf-8")
                self.assertNotIn(raw_secret, vmd)
                self.assertIn("[REDACTED_SECRET_VAULT]", vmd)
                self.assertNotIn(raw_secret, redact_secrets(f"token={raw_secret}"))

                del_r = delete_secret(st_root, "sec-slot", "CUSTOM_API_SECRET")
                self.assertTrue(del_r["deleted"])
            finally:
                sup.close()

    def test_04_mcp_v46_tools_and_desktop_service_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp).resolve()
            ws_root = home / "ag-workspaces"
            st_root = home / "ag-runner-state"
            xops = ws_root / "ops-scripts"
            xops.mkdir(parents=True)
            (xops / "job.py").write_text("X = 1\n", encoding="utf-8")

            bridge = HarnessBridge(ws_root, st_root)
            srv = MCPStdioServer(bridge)
            rc1, out1 = srv.execute_tool("pg_folder_adopt", {"op": "adopt", "folder": str(xops)})
            self.assertEqual(rc1, 0, out1)
            rc2, out2 = srv.execute_tool(
                "pg_ledger",
                {"op": "update", "project": "ops-scripts", "current_step": "等待确认第3条文案", "pending_decisions": ["是否发图"]},
            )
            self.assertEqual(rc2, 0, out2)
            rc3, out3 = srv.execute_tool("pg_plan_mode", {"op": "lock", "project": "ops-scripts"})
            self.assertEqual(rc3, 0, out3)

            svc = DesktopService(DesktopPaths(home))
            st = svc.status()
            self.assertEqual(st["plan_mode"]["state"], "locked")
            self.assertTrue(any(p["name"] == "ops-scripts" and p["plan_locked"] for p in st["projects"]), st["projects"])

            rp = svc.resume_prompt(project="ops-scripts")
            self.assertTrue(rp["ok"], rp)
            self.assertIn("只读讨论锁", rp["details"])
            self.assertIn("是否发图", rp["details"])

            # Unlock via DesktopService plan_toggle
            tog = svc.plan_toggle(project="ops-scripts")
            self.assertTrue(tog["ok"], tog)
            self.assertEqual(tog["plan_mode"]["state"], "unlocked")


if __name__ == "__main__":
    unittest.main()
