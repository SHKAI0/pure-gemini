from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
import zipfile

import ag_v4_lib
from ag_v4_lib.desktop_service import DesktopService
from ag_v4_lib.desktop_state import DesktopPaths
from ag_v4_lib.harness_control import adopt_or_import_folder, set_plan_mode
from ag_v4_lib.mcp_server import HarnessBridge, MCPStdioServer
from ag_v4_lib.read_relay import SHARED_BATCH_RE, prune_expired_shared
from ag_v4_lib.secret_vault import clear_runtime_secrets, set_secret

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


class TestV4120Upgrade(unittest.TestCase):
    def tearDown(self) -> None:
        clear_runtime_secrets()

    def test_01_track1_human_share_batch_isolation_24h_prune_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp).resolve()
            ws = home / "ag-workspaces"
            st = home / "ag-runner-state"
            ws.mkdir()
            st.mkdir()
            svc = DesktopService(DesktopPaths(home))

            # 1. Share a clean zip file (Track 1)
            src_zip = home / "novel_drama_workflow_v5.4.zip"
            with zipfile.ZipFile(src_zip, "w") as zf:
                zf.writestr("README.md", "# Workflow\n")
            r1 = svc.dispatch("share-file", path=src_zip)
            self.assertTrue(r1["ok"], r1)
            item1 = r1["shared_item"]
            self.assertRegex(item1["batch"], SHARED_BATCH_RE)
            staged1 = pathlib.Path(item1["staged_path"])
            self.assertTrue(staged1.is_file())
            self.assertIn("_shared/", r1["details"])

            # 2. Share a directory containing both normal file and nested `.env` -> `.env` skipped!
            bundle_dir = home / "docs_bundle"
            bundle_dir.mkdir()
            (bundle_dir / "guide.md").write_text("# Guide\n", encoding="utf-8")
            (bundle_dir / ".env").write_text("SECRET=should_not_copy\n", encoding="utf-8")
            r2 = svc.dispatch("share-file", path=bundle_dir)
            self.assertTrue(r2["ok"], r2)
            staged2_dir = pathlib.Path(r2["shared_item"]["staged_path"])
            self.assertTrue((staged2_dir / "guide.md").is_file())
            self.assertFalse((staged2_dir / ".env").exists())
            self.assertTrue(r2["shared_item"]["skipped_sensitive"])

            # 3. Attempting to share state_root or ~/.ssh is unconditionally blocked
            (st / "_desktop").mkdir(parents=True, exist_ok=True)
            chal = st / "_desktop" / "unlock_challenge.json"
            chal.write_text('{"code":"PG-123456"}', encoding="utf-8")
            r_bad_st = svc.dispatch("share-file", path=chal)
            self.assertFalse(r_bad_st["ok"])

            ssh_dir = home / ".ssh"
            ssh_dir.mkdir()
            (ssh_dir / "id_rsa").write_text("PRIVATE", encoding="utf-8")
            r_bad_ssh = svc.dispatch("share-file", path=ssh_dir / "id_rsa")
            self.assertFalse(r_bad_ssh["ok"])

            # 4. 24-hour expiration prunes old batch while keeping fresh batch
            old_batch = staged1.parent
            old_ts = time.time() - (25 * 3600)
            os.utime(old_batch, (old_ts, old_ts))
            pruned = prune_expired_shared(ws)
            self.assertEqual(pruned["pruned_count"], 1)
            self.assertFalse(old_batch.exists())
            self.assertTrue(staged2_dir.parent.exists())

            # 5. Manual 1-click clear removes remaining batches
            clr = svc.dispatch("clear-shared")
            self.assertTrue(clr["ok"], clr)
            self.assertEqual(clr["shared_clear"]["removed_count"], 1)
            self.assertFalse(staged2_dir.parent.exists())

    def test_02_track2_allowlist_default_off_broad_dir_rejection_and_text_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp).resolve()
            ws = home / "ag-workspaces"
            st = home / "ag-runner-state"
            ws.mkdir()
            st.mkdir()
            (home / "Library" / "Application Support").mkdir(parents=True)
            (home / ".ssh").mkdir()
            ag_dir = home / ".gemini" / "antigravity"
            ag_dir.mkdir(parents=True)

            svc = DesktopService(DesktopPaths(home))
            mcp = MCPStdioServer(HarnessBridge(ws, st, policy_mode="standard"))

            # 1. Default OFF: MCP read_relay list/read_text must fail
            rc_st, out_st = mcp.execute_tool("pg_read_relay", {"op": "status"})
            self.assertEqual(rc_st, 0, out_st)
            self.assertFalse(json.loads(out_st)["enabled"])

            rc_off, out_off = mcp.execute_tool("pg_read_relay", {"op": "list", "path": str(ag_dir)})
            self.assertEqual(rc_off, 1, out_off)
            self.assertIn("READ_RELAY_DISABLED", out_off)

            # 2. Overly broad / forbidden dirs cannot be added to allowlist
            for forbidden_dir in (home, home / "Library", home / "Library" / "Application Support", st, home / ".ssh"):
                res = svc.dispatch("relay-add-dir", path=forbidden_dir)
                self.assertFalse(res["ok"], f"Should reject {forbidden_dir}: {res}")

            # 3. Human explicitly adds ~/.gemini/antigravity and toggles ON
            add_res = svc.dispatch("relay-add-dir", path=ag_dir)
            self.assertTrue(add_res["ok"], add_res)
            tog_res = svc.dispatch("relay-toggle")
            self.assertTrue(tog_res["ok"], tog_res)
            self.assertTrue(tog_res["read_relay"]["enabled"])

            # Populate normal file + forbidden credential/db/plist files
            vault_secret = "CUSTOM_VAULT_SECRET_TOKEN_99887766"
            set_secret(st, "global", "MY_RELAY_TEST_KEY", vault_secret)
            fake_ghp = "ghp_" + "A" * 36
            (ag_dir / "workflow.log").write_text(
                f"line1 ok\nleak1={fake_ghp}\nleak2={vault_secret}\nline4 done\n",
                encoding="utf-8",
            )
            forbidden_files = [
                "oauth_creds.json",
                "auth.json",
                "credentials.json",
                "mcp_config.json",
                "state.sqlite",
                "cache.db",
                "settings.plist",
                ".env",
            ]
            for fn in forbidden_files:
                (ag_dir / fn).write_text("sensitive=1\n", encoding="utf-8")

            # 4. List filters out all forbidden files
            rc_ls, out_ls = mcp.execute_tool("pg_read_relay", {"op": "list", "path": str(ag_dir)})
            self.assertEqual(rc_ls, 0, out_ls)
            ls_data = json.loads(out_ls)
            names = [e["name"] for e in ls_data["entries"]]
            self.assertIn("workflow.log", names)
            for fn in forbidden_files:
                self.assertNotIn(fn, names)
            self.assertGreaterEqual(ls_data["skipped_protected"], len(forbidden_files))

            # 5. Read text redacts BOTH pattern tokens and Secret Vault exact values
            rc_rd, out_rd = mcp.execute_tool("pg_read_relay", {"op": "read_text", "path": str(ag_dir / "workflow.log")})
            self.assertEqual(rc_rd, 0, out_rd)
            rd_data = json.loads(out_rd)
            self.assertEqual(rd_data["badge"], "[READ_RELAY_OK]")
            self.assertNotIn(fake_ghp, rd_data["content"])
            self.assertNotIn(vault_secret, rd_data["content"])
            self.assertIn("[REDACTED_SECRET_VAULT]", rd_data["content"])
            self.assertIn("line4 done", rd_data["content"])

            # 6. Direct read_text on every forbidden file & state_root is blocked
            for fn in forbidden_files:
                rc_f, out_f = mcp.execute_tool("pg_read_relay", {"op": "read_text", "path": str(ag_dir / fn)})
                self.assertEqual(rc_f, 1, f"{fn} should be blocked: {out_f}")
                self.assertIn("READ_RELAY_BLOCKED", out_f)

            # 7. Removing directory revokes access immediately
            rm_res = svc.dispatch("relay-remove-dir", path=ag_dir)
            self.assertTrue(rm_res["ok"], rm_res)
            rc_after, out_after = mcp.execute_tool("pg_read_relay", {"op": "list", "path": str(ag_dir)})
            self.assertEqual(rc_after, 1, out_after)

    def test_03_track2_safe_extension_staging_zip_audit_symlink_defense_and_plan_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp).resolve()
            ws = home / "ag-workspaces"
            st = home / "ag-runner-state"
            ws.mkdir()
            st.mkdir()
            ag_dir = home / ".gemini" / "antigravity"
            ag_dir.mkdir(parents=True)

            # Also create a locked project to prove read_relay works cleanly while Plan Mode is locked
            proj_dir = ws / "locked_proj"
            proj_dir.mkdir()
            (proj_dir / "a.txt").write_text("hi\n", encoding="utf-8")
            self.assertTrue(adopt_or_import_folder(ws, st, proj_dir)["ok"])
            self.assertTrue(set_plan_mode(ws, st, True, reason="lock test")["ok"])

            svc = DesktopService(DesktopPaths(home))
            self.assertTrue(svc.dispatch("relay-add-dir", path=ag_dir)["ok"])
            self.assertTrue(svc.dispatch("relay-toggle")["ok"])

            mcp = MCPStdioServer(HarnessBridge(ws, st, policy_mode="standard"))

            # 1. Clean .zip, .png, and .md stage cleanly into _shared/<batch>/
            clean_zip = ag_dir / "novel_drama_workflow_v5.4.zip"
            with zipfile.ZipFile(clean_zip, "w") as zf:
                zf.writestr("skill/SKILL.md", "# Novel Skill\n")
            rc_z, out_z = mcp.execute_tool("pg_read_relay", {"op": "stage", "path": str(clean_zip)})
            self.assertEqual(rc_z, 0, out_z)
            z_data = json.loads(out_z)
            self.assertEqual(z_data["badge"], "[RELAY_STAGED]")
            self.assertTrue(pathlib.Path(z_data["staged_path"]).is_file())
            self.assertTrue(z_data["rel_path"].startswith("_shared/"))

            sample_png = ag_dir / "preview.png"
            sample_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            rc_p, out_p = mcp.execute_tool("pg_read_relay", {"op": "stage", "path": str(sample_png)})
            self.assertEqual(rc_p, 0, out_p)

            secret_val = "VAULT_MD_STAGE_SECRET_55443322"
            set_secret(st, "global", "STAGE_MD_KEY", secret_val)
            sample_md = ag_dir / "notes.md"
            sample_md.write_text(f"# Notes\ntoken={secret_val}\n", encoding="utf-8")
            rc_m, out_m = mcp.execute_tool("pg_read_relay", {"op": "stage", "path": str(sample_md)})
            self.assertEqual(rc_m, 0, out_m)
            staged_md_txt = pathlib.Path(json.loads(out_m)["staged_path"]).read_text(encoding="utf-8")
            self.assertNotIn(secret_val, staged_md_txt)
            self.assertIn("[REDACTED_SECRET_VAULT]", staged_md_txt)

            # 2. Unsafe extensions (.py / .sqlite / .plist) rejected on stage
            (ag_dir / "script.py").write_text("print(1)\n", encoding="utf-8")
            rc_py, out_py = mcp.execute_tool("pg_read_relay", {"op": "stage", "path": str(ag_dir / "script.py")})
            self.assertEqual(rc_py, 1, out_py)
            self.assertIn("RELAY_STAGE_EXT_BLOCKED", out_py)

            # 3. Poisoned .zip (credential file or traversal) rejected by zip audit
            bad_zip_cred = ag_dir / "bundle_poisoned.zip"
            with zipfile.ZipFile(bad_zip_cred, "w") as zf:
                zf.writestr("sub/.env", "API_KEY=123\n")
            rc_bc, out_bc = mcp.execute_tool("pg_read_relay", {"op": "stage", "path": str(bad_zip_cred)})
            self.assertEqual(rc_bc, 1, out_bc)
            self.assertIn("ZIP_CREDENTIAL_BLOCKED", out_bc)

            bad_zip_trav = ag_dir / "bad_trav.zip"
            with zipfile.ZipFile(bad_zip_trav, "w") as zf:
                zf.writestr("../escape.txt", "boom\n")
            rc_bt, out_bt = mcp.execute_tool("pg_read_relay", {"op": "stage", "path": str(bad_zip_trav)})
            self.assertEqual(rc_bt, 1, out_bt)
            self.assertIn("ZIP_TRAVERSAL_BLOCKED", out_bt)

            # 4. Symlink escape inside allowlisted dir is blocked (POSIX)
            if os.name != "nt":
                outside = home / "outside_secret.txt"
                outside.write_text("TOP_SECRET\n", encoding="utf-8")
                link_p = ag_dir / "escape.md"
                link_p.symlink_to(outside)
                rc_sym, out_sym = mcp.execute_tool("pg_read_relay", {"op": "read_text", "path": str(link_p)})
                self.assertEqual(rc_sym, 1, out_sym)
                self.assertIn("SYMLINK_BLOCKED", out_sym)

            # Unlock project before temp dir cleanup (macOS chflags uchg)
            self.assertTrue(set_plan_mode(ws, st, False)["ok"])

    def test_04_version_4_12_0_skill_md_and_swift_ui_guards(self):
        self.assertEqual(ag_v4_lib.__version__, "4.12.0")
        skill_md = (REPO_ROOT / "skills" / "pure-gemini-v4" / "SKILL.md").read_text(encoding="utf-8")
        for token in ("V4.12", "read_relay", "pg_read_relay", "_shared/"):
            self.assertIn(token, skill_md)

        swift_src = (REPO_ROOT / "desktop" / "macos" / "PureGemini.swift").read_text(encoding="utf-8")
        for marker in (
            'share-file',
            'clear-shared',
            'relay-toggle',
            'relay-add-dir',
            'relay-remove-dir',
            'showsHiddenFiles = true',
            '📎 临时共享与白名单中转',
        ):
            self.assertIn(marker, swift_src)


if __name__ == "__main__":
    unittest.main()
