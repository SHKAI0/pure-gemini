from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

import ag_v4_lib
from ag_v4_lib.dashboard import DashboardApp
from ag_v4_lib.desktop_service import DesktopService
from ag_v4_lib.desktop_state import DesktopPaths
from ag_v4_lib.gemini_health import (
    get_auto_heal_config,
    inspect_gemini_health,
    maybe_auto_heal_gemini,
    set_auto_heal_enabled,
)
from ag_v4_lib.git_ops import provision_workspace_slot, sh_git
from ag_v4_lib.harness_control import update_ledger_entry
from ag_v4_lib.runner_v4 import V4Runner
from ag_v4_lib.session_handoff import (
    prepare_compact_handoff,
    read_session_fatigue,
    record_session_turn,
)


class TestV4100Upgrade(unittest.TestCase):
    def test_01_gemini_health_detects_wedged_ignores_punctual_200_and_detects_lag(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = pathlib.Path(tmp)
            now = dt.datetime(2026, 11, 28, 7, 15, 10)
            wedged_lines = [
                "20261128-071400.100 [main] Failed to request chat messages: domain=com.google.iRPC.Error code=4",
                "20261128-071410.100 [main] Error fetching quota: domain=com.google.iRPC.Error code=4",
                "20261128-071420.100 [main] Failed to list notebooks: domain=com.google.iRPC.Error code=4",
                "20261128-071430.100 [main] Failed to fetch user status: domain=com.google.iRPC.Error code=4",
                "20261128-071440.100 [main] Failed to report presence: domain=com.google.iRPC.Error code=4",
                "20261128-071450.100 [main] Failed to request chat messages: domain=com.google.iRPC.Error code=4",
                # Punctual HttpStatus(200) uses separate HTTP socket and must NOT mask wedged iRPC
                "20261128-071500.315 [punctual-client] ChatStore: Punctual status changed. Code: 200, OK: true, Detail: HttpStatus(200)",
            ]
            (log_dir / "diagnostic20261128-070000-TEST.log").write_text("\n".join(wedged_lines) + "\n", encoding="utf-8")
            rep = inspect_gemini_health(log_dir=log_dir, now=now)
            self.assertEqual(rep["state"], "wedged")
            self.assertTrue(rep["wedged"])
            self.assertEqual(rep["rpc_code4_count"], 6)

            # Genuine iRPC completion after the errors clears wedged state, while slow turn flags lagging
            recovered_lines = wedged_lines + [
                '20261128-071505.000 [coop] [FieldMaskRobinRpcUnaryInterceptor.swift rpcDidFinish(_:serviceParams:result:):106] [FieldMask] method=NoPII<String>(value: "ListConversationTurns") masked=NoPII<Bool>(value: false) latencyMs=NoPII<String>(value: "4265.31")',
                "20261128-071506.000 [main] [ChatContentView.swift] [ScrollPerf] hitchRatio=917.030881ms/s hitchRate=55.1/s",
            ]
            (log_dir / "diagnostic20261128-070000-TEST.log").write_text("\n".join(recovered_lines) + "\n", encoding="utf-8")
            rep2 = inspect_gemini_health(log_dir=log_dir, now=now)
            self.assertFalse(rep2["wedged"])
            self.assertEqual(rep2["state"], "lagging")
            self.assertGreaterEqual(rep2["max_turn_latency_ms"], 4265.0)
            self.assertGreaterEqual(rep2["max_hitch_ratio_ms"], 917.0)

    def test_02_auto_heal_default_off_respects_offline_probe_and_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            st_root = root / "state"
            log_dir = root / "logs"
            st_root.mkdir()
            log_dir.mkdir()
            now = dt.datetime(2026, 11, 28, 7, 15, 10)
            lines = [
                f"20261128-0714{i:02d}.100 [main] Error: domain=com.google.iRPC.Error code=4"
                for i in range(10, 18)
            ]
            (log_dir / "diagnostic20261128-070000-AUTO.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

            restarts: list[bool] = []
            # 1. Default OFF must never restart
            self.assertFalse(get_auto_heal_config(st_root)["enabled"])
            r_off = maybe_auto_heal_gemini(
                st_root, log_dir=log_dir, now=now, now_ts=1000.0,
                running_fn=lambda: True, network_probe=lambda: True,
                restart_fn=lambda: (restarts.append(True) or {"ok": True}),
            )
            self.assertFalse(r_off["triggered"])
            self.assertEqual(r_off["reason"], "disabled")
            self.assertEqual(len(restarts), 0)

            # 2. Enabled, but fresh network probe fails (offline) -> must NOT restart
            set_auto_heal_enabled(st_root, True)
            r_offline = maybe_auto_heal_gemini(
                st_root, log_dir=log_dir, now=now, now_ts=1000.0,
                running_fn=lambda: True, network_probe=lambda: False,
                restart_fn=lambda: (restarts.append(True) or {"ok": True}),
            )
            self.assertFalse(r_offline["triggered"])
            self.assertEqual(r_offline["reason"], "network_offline")
            self.assertEqual(len(restarts), 0)

            # 3. Enabled + online + wedged -> restarts once
            r_ok = maybe_auto_heal_gemini(
                st_root, log_dir=log_dir, now=now, now_ts=1000.0,
                running_fn=lambda: True, network_probe=lambda: True,
                restart_fn=lambda: (restarts.append(True) or {"ok": True}),
            )
            self.assertTrue(r_ok["triggered"])
            self.assertEqual(len(restarts), 1)

            # 4. Immediate retry within 180s cooldown -> skipped
            r_cool = maybe_auto_heal_gemini(
                st_root, log_dir=log_dir, now=now, now_ts=1060.0,
                running_fn=lambda: True, network_probe=lambda: True,
                restart_fn=lambda: (restarts.append(True) or {"ok": True}),
            )
            self.assertFalse(r_cool["triggered"])
            self.assertEqual(r_cool["reason"], "cooldown")
            self.assertEqual(len(restarts), 1)

    def test_03_session_fatigue_throttled_reminder_and_compact_handoff_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()
            sh_git(["init", "-b", "main"], cwd=repo)
            sh_git(["config", "user.name", "Test"], cwd=repo)
            sh_git(["config", "user.email", "test@example.invalid"], cwd=repo)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            sh_git(["add", "."], cwd=repo)
            sh_git(["commit", "-m", "init"], cwd=repo)

            ws, st = root / "ws", root / "state"
            wt, ctl, slot_st = provision_workspace_slot(repo, ws, st, "pure-gemini/demo", "demo")
            (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
            update_ledger_entry(
                ws, st, "demo",
                goal="Ship compact handoff",
                current_step="Verify fatigue reset",
                pitfalls=["Never skip SHA256 check"],
            )

            empty_logs = root / "empty_logs"
            empty_logs.mkdir()
            reminded_turns = []
            for i in range(1, 9):
                rec = record_session_turn(
                    slot_st, action="verify", receipt_bytes=500,
                    log_dir=empty_logs, turn_threshold=3, bytes_threshold=999999,
                )
                if rec["should_remind"]:
                    reminded_turns.append(i)
            # First reminder at threshold (3), then throttled +5 -> turn 8
            self.assertEqual(reminded_turns, [3, 8])
            self.assertTrue(read_session_fatigue(slot_st, turn_threshold=3)["recommended"])

            # Compact handoff snapshots, writes NEXT_CHAT_PROMPT.md, and resets counter to 0
            ho = prepare_compact_handoff(ws, st, "demo", chrome_ready=True, beta_ready=False)
            self.assertTrue(ho["ok"])
            self.assertEqual(ho["previous_turns"], 8)
            self.assertIn("Compact Handoff", ho["details"])
            self.assertIn("Ship compact handoff", ho["details"])
            self.assertIn("Never skip SHA256 check", ho["details"])
            self.assertIn("app.py", ho["details"])
            self.assertTrue((ctl / "NEXT_CHAT_PROMPT.md").is_file())
            after = read_session_fatigue(slot_st, turn_threshold=3)
            self.assertEqual(after["turn_count"], 0)
            self.assertFalse(after["recommended"])

    def test_04_runner_injects_handoff_text_and_json_and_dashboard_exposes_telemetry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()
            sh_git(["init", "-b", "main"], cwd=repo)
            sh_git(["config", "user.name", "Test"], cwd=repo)
            sh_git(["config", "user.email", "test@example.invalid"], cwd=repo)
            (repo / "m.py").write_text("v = 1\n", encoding="utf-8")
            sh_git(["add", "."], cwd=repo)
            sh_git(["commit", "-m", "init"], cwd=repo)

            ws, st = root / "ws", root / "state"
            wt, ctl, slot_st = provision_workspace_slot(repo, ws, st, "pure-gemini/work", "work")
            runner = V4Runner(wt, ctl, slot_st, verify_cmd=f'"{sys.executable}" -c "print(\'ok\')"', workspaces_root=ws)
            try:
                with patch.dict(os.environ, {"PURE_GEMINI_HANDOFF_TURNS": "2"}):
                    rc1, out1 = runner.execute_payload("r1", {"action": "verify"})
                    self.assertEqual(rc1, 0)
                    self.assertNotIn("[HANDOFF_RECOMMENDED]", out1)
                    rc2, out2 = runner.execute_payload("r2", {"action": "verify"})
                    self.assertEqual(rc2, 0)
                    self.assertIn("[HANDOFF_RECOMMENDED]", out2)

                    # JSON-returning actions must stay valid JSON even when handoff_recommended fires
                    rc_s, out_s = runner.execute_payload("r3", {"action": "test_impact", "dry_run": True})
                    self.assertEqual(rc_s, 0)
                    parsed_s = json.loads(out_s)
                    self.assertIsInstance(parsed_s, dict)

                    # Dashboard overview exposes gemini_health + session_fatigue read-only
                    app = DashboardApp(ws, st)
                    try:
                        ov = app.overview()
                        self.assertEqual(ov["version"], "4.10.1")
                        self.assertIsInstance(ov["gemini_health"], dict)
                        row = next(r for r in ov["slots"] if r["slot"] == "work")
                        self.assertIsInstance(row["session_fatigue"], dict)
                        self.assertEqual(row["session_fatigue"]["turn_count"], 3)
                        self.assertTrue(row["session_fatigue"]["recommended"])
                    finally:
                        app.close()
            finally:
                runner.close()

    def test_05_desktop_service_actions_and_version_4_10_1(self):
        self.assertEqual(ag_v4_lib.__version__, "4.10.1")
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp).resolve()
            (home / "ag-workspaces").mkdir()
            (home / "ag-runner-state").mkdir()
            svc = DesktopService(DesktopPaths(home))
            t1 = svc.dispatch("gemini-auto-heal-toggle")
            self.assertTrue(t1["ok"])
            self.assertTrue(t1["auto_heal"]["enabled"])
            t2 = svc.dispatch("gemini-auto-heal-toggle")
            self.assertTrue(t2["ok"])
            self.assertFalse(t2["auto_heal"]["enabled"])
            ho = svc.dispatch("compact-handoff")
            self.assertTrue(ho["ok"])
            self.assertIn("Compact Handoff", ho["details"])

    def test_06_supervisor_host_exec_tracks_managed_dir_session_fatigue(self):
        from ag_v4_lib.harness_control import adopt_or_import_folder, resolve_project
        from ag_v4_lib.supervisor import GlobalSupervisor

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws = root / "ws"
            st = root / "state"
            ws.mkdir()
            st.mkdir()
            managed = ws / "ops-demo"
            managed.mkdir()
            (managed / "worker.py").write_text("print('hi')\n", encoding="utf-8")
            adopted = adopt_or_import_folder(ws, st, managed)
            self.assertTrue(adopted["ok"])

            sup = GlobalSupervisor(ws, st, policy_mode="turbo")
            try:
                with patch.dict(os.environ, {"PURE_GEMINI_HANDOFF_TURNS": "2"}):
                    _, out1 = sup.execute_supervisor_payload(
                        "s1", {"action": "host_exec", "cwd": str(managed), "argv": ["git", "status", "-s"]}
                    )
                    self.assertNotIn("GUARDRAIL_BLOCKED", out1)
                    self.assertNotIn("[HANDOFF_RECOMMENDED]", out1)
                    _, out2 = sup.execute_supervisor_payload(
                        "s2", {"action": "host_exec", "cwd": str(managed), "argv": ["git", "status", "-s"]}
                    )
                    self.assertNotIn("GUARDRAIL_BLOCKED", out2)
                    self.assertIn("[HANDOFF_RECOMMENDED]", out2)
            finally:
                sup.close()

            proj_meta = resolve_project(ws, st, "ops-demo")
            self.assertIsNotNone(proj_meta)
            fat = read_session_fatigue(pathlib.Path(proj_meta["state_dir"]), turn_threshold=2)
            self.assertEqual(fat["turn_count"], 2)
            self.assertTrue(fat["recommended"])


if __name__ == "__main__":
    unittest.main()
