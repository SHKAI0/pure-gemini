"""Exhaustive real-device E2E verification across every V4 subsystem (especially Windows NTFS, Chrome/Edge, Supervisor reload & CLI)."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ag_v4_lib.git_ops import atomic_write_json, resolve_safe_repo_path, sh_git
from ag_v4_lib.platform_compat import IS_WINDOWS, hidden_subprocess_kwargs, is_symlink_or_junction
from ag_v4_lib.supervisor import GlobalSupervisor
from ag_v4_lib.ui_probe import discover_chromium_binary


class TestV4LiveFullDetailsE2E(unittest.TestCase):
    def _wait_file(self, path: pathlib.Path, timeout_s: float = 15.0) -> str:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if path.is_file() and path.stat().st_size > 0:
                try:
                    return path.read_text(encoding="utf-8")
                except OSError:
                    pass
            time.sleep(0.08)
        self.fail(f"Timed out after {timeout_s}s waiting for `{path}`")
        return ""

    def test_01_live_ntfs_junction_defense_and_utf8_space_filenames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            wt = root / "worktree"
            outside = root / "outside_secret_dir"
            wt.mkdir()
            outside.mkdir()
            (outside / "secret.txt").write_text("TOP_SECRET\n", encoding="utf-8")
            (wt / "中文 模块").mkdir()
            (wt / "中文 模块" / "spaced file.py").write_text("VAL = '你好'\n", encoding="utf-8")

            resolved_utf8 = resolve_safe_repo_path(wt, "中文 模块/spaced file.py", must_exist=True)
            self.assertEqual(resolved_utf8.read_text(encoding="utf-8"), "VAL = '你好'\n")

            if IS_WINDOWS:
                # Create a real NTFS directory junction (`mklink /J`) without needing symlink privileges!
                junc_path = wt / "junc_escape"
                p_mk = subprocess.run(
                    ["cmd.exe", "/c", "mklink", "/J", str(junc_path), str(outside)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                    **hidden_subprocess_kwargs(),
                )
                self.assertEqual(p_mk.returncode, 0, p_mk.stderr or p_mk.stdout)
                self.assertTrue(is_symlink_or_junction(junc_path), "NTFS Junction must be detected by is_symlink_or_junction!")
                with self.assertRaises(ValueError):
                    resolve_safe_repo_path(wt, "junc_escape/secret.txt", must_exist=True)
                with self.assertRaises(ValueError):
                    resolve_safe_repo_path(wt, r"junc_escape\secret.txt", must_exist=True)

    def test_02_live_full_stack_supervisor_slot_chrome_review_rollback_checkpoint_and_cli_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            main_repo = root / "main_app"
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            main_repo.mkdir()

            sh_git(["init", "-q", "-b", "main"], cwd=main_repo)
            sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=main_repo)
            sh_git(["config", "user.name", "CIRunner"], cwd=main_repo)

            (main_repo / "billing.py").write_text(
                "def computeFinalSubtotal(price: int, qty: int) -> int:\n    return price * qty\n",
                encoding="utf-8",
            )
            (main_repo / "test_billing.py").write_text(
                "import unittest, billing\n"
                "class TBilling(unittest.TestCase):\n"
                "    def test_subtotal(self):\n"
                "        self.assertEqual(billing.computeFinalSubtotal(6, 7), 42)\n",
                encoding="utf-8",
            )
            (main_repo / "web").mkdir()
            (main_repo / "web" / "app.js").write_text(
                "document.addEventListener('DOMContentLoaded', () => {\n"
                "  const el = document.getElementById('status');\n"
                "  if (el) el.textContent = 'RENDERED_BY_JS_42';\n"
                "});\n",
                encoding="utf-8",
            )
            (main_repo / "web" / "index.html").write_text(
                "<!doctype html><html><head><meta charset='utf-8'><title>Billing UI</title>"
                "<script src='./app.js'></script></head>"
                "<body><main><h1 id='status'>LOADING</h1><button id='pay'>Pay</button></main></body></html>",
                encoding="utf-8",
            )
            sh_git(["add", "-A"], cwd=main_repo)
            sh_git(["commit", "-q", "-m", "initial commit 中文说明"], cwd=main_repo)

            verify_recipe = f'"{sys.executable}" -m unittest discover -s . -p "test_*.py" -q'

            sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                # 1. `ping` supervisor
                rc_ping, out_ping = sup.execute_supervisor_payload("sup_01", {"action": "ping"})
                self.assertEqual(rc_ping, 0, out_ping)
                self.assertIn("SUPERVISOR_ONLINE", out_ping)

                # 2. `slot_open` with live background V4 daemon
                rc_open, out_open = sup.execute_supervisor_payload(
                    "sup_02",
                    {
                        "action": "slot_open",
                        "main_repo": str(main_repo),
                        "branch": "feat/win-live",
                        "slot": "live-slot",
                        "verify": verify_recipe,
                        "dev_cmd": "web/index.html",
                    },
                )
                self.assertEqual(rc_open, 0, out_open)
                wt = ws_root / "live-slot" / "worktree"
                ctl = ws_root / "live-slot" / "ctl"
                self.assertTrue((ctl / "HANDOFF.md").is_file())

                # 3. `search_code` (BM25 + trigram) & `remember` / `recall`
                rc_sc, out_sc = sup.execute_supervisor_payload(
                    "sup_03",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "search_code", "query": "FinalSubtotal", "limit": 5}},
                )
                self.assertEqual(rc_sc, 0, out_sc)
                self.assertIn("computeFinalSubtotal", out_sc)

                rc_rem, _ = sup.execute_supervisor_payload(
                    "sup_04",
                    {
                        "action": "slot_dispatch",
                        "slot": "live-slot",
                        "slot_payload": {
                            "action": "remember",
                            "key_id": "currency-int",
                            "title": "Use integer cents",
                            "rule_text": "Always compute money in integer cents.",
                        },
                    },
                )
                self.assertEqual(rc_rem, 0)

                # 4. Real Headless Chrome/Edge `probe_ui` check (verifies real PNG screenshot + post-JS DOM on Windows/macOS!)
                chrome_bin = discover_chromium_binary()
                rc_ui, out_ui = sup.execute_supervisor_payload(
                    "sup_05",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "probe_ui", "target": "web/index.html"}},
                )
                self.assertEqual(rc_ui, 0, out_ui)
                if chrome_bin:
                    self.assertIn("RENDERED_BY_JS_42", out_ui)
                    pngs = list((ctl / "artifacts").glob("ui_probe_*.png"))
                    self.assertTrue(pngs and pngs[0].stat().st_size > 100, f"Expected non-empty PNG screenshot in {ctl / 'artifacts'}")

                # 5. `mark_epoch` + dirty UTF-8 & leading-space files + `rollback_epoch`
                sup.execute_supervisor_payload(
                    "sup_06",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "mark_epoch"}},
                )
                (wt / " leading_untracked.txt").write_text("temp\n", encoding="utf-8")
                (wt / "中文临时.txt").write_text("临时内容\n", encoding="utf-8")
                (wt / "billing.py").write_text("BROKEN = (\n", encoding="utf-8")

                rc_diag_bad, out_diag_bad = sup.execute_supervisor_payload(
                    "sup_07",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "diagnose", "targets": ["billing.py"]}},
                )
                self.assertEqual(rc_diag_bad, 1)
                self.assertIn("ISSUES_FOUND", out_diag_bad)

                rc_rb, out_rb = sup.execute_supervisor_payload(
                    "sup_08",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "rollback_epoch"}},
                )
                self.assertEqual(rc_rb, 0, out_rb)
                self.assertFalse((wt / " leading_untracked.txt").exists())
                self.assertFalse((wt / "中文临时.txt").exists())
                self.assertIn("computeFinalSubtotal", (wt / "billing.py").read_text(encoding="utf-8"))

                # 6. `sub_worktree` create -> edit -> preflight -> merge (flips PASS -> STALE) -> `test_target` -> `verify`
                rc_sub_c, _ = sup.execute_supervisor_payload(
                    "sup_09",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "sub_worktree", "sub_action": "create", "sub_id": "sub-tax"}},
                )
                self.assertEqual(rc_sub_c, 0)
                sub_wt = ws_root / "live-slot" / "sub_worktrees" / "sub-tax"
                sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=sub_wt)
                sh_git(["config", "user.name", "CIRunner"], cwd=sub_wt)
                (sub_wt / "tax.py").write_text("def add_tax(v: int) -> int:\n    return v + 3\n", encoding="utf-8")
                (sub_wt / "test_billing.py").write_text(
                    "import unittest, billing, tax\n"
                    "class TBilling(unittest.TestCase):\n"
                    "    def test_subtotal(self):\n"
                    "        self.assertEqual(tax.add_tax(billing.computeFinalSubtotal(6, 7)), 45)\n",
                    encoding="utf-8",
                )

                rc_pre, out_pre = sup.execute_supervisor_payload(
                    "sup_10",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "sub_worktree", "sub_action": "preflight", "sub_id": "sub-tax"}},
                )
                self.assertEqual(rc_pre, 0, out_pre)

                rc_mrg, out_mrg = sup.execute_supervisor_payload(
                    "sup_11",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "sub_worktree", "sub_action": "merge", "sub_id": "sub-tax"}},
                )
                self.assertEqual(rc_mrg, 0, out_mrg)
                sup.execute_supervisor_payload(
                    "sup_11b",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "sub_worktree", "sub_action": "remove", "sub_id": "sub-tax"}},
                )

                # 7. `test_target` & `verify`
                rc_tt, out_tt = sup.execute_supervisor_payload(
                    "sup_12",
                    {
                        "action": "slot_dispatch",
                        "slot": "live-slot",
                        "slot_payload": {"action": "test_target", "runner": "unittest", "targets": ["test_billing.py"]},
                    },
                )
                self.assertEqual(rc_tt, 0, out_tt)

                rc_ver, out_ver = sup.execute_supervisor_payload(
                    "sup_13",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "verify", "recipe_id": "full"}},
                )
                self.assertEqual(rc_ver, 0, out_ver)

                # 8. Edit `tax.py` in worktree -> `REVIEW_FEEDBACK.json` `must_fix` hard-gate -> `resolve_feedback` -> `checkpoint`
                (wt / "tax.py").write_text(
                    '"""Tax calculation module."""\ndef add_tax(v: int) -> int:\n    return v + 3\n',
                    encoding="utf-8",
                )
                atomic_write_json(
                    ctl / "REVIEW_FEEDBACK.json",
                    {
                        "decision": "changes_requested",
                        "comments": [
                            {"id": "c1", "file": "tax.py", "line": 1, "severity": "must_fix", "status": "open", "body": "Add docstring"}
                        ],
                    },
                )
                rc_cp_blk, out_cp_blk = sup.execute_supervisor_payload(
                    "sup_14",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "checkpoint", "msg": "feat: add tax"}},
                )
                self.assertEqual(rc_cp_blk, 1)
                self.assertIn("REVIEW_CHANGES_REQUESTED", out_cp_blk)

                rc_res, _ = sup.execute_supervisor_payload(
                    "sup_15",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "resolve_feedback", "comment_ids": ["c1"], "note": "verified"}},
                )
                self.assertEqual(rc_res, 0)

                # Re-verify if needed and checkpoint (exercises pure-stdlib `tarfile` clean snapshot gate!)
                sup.execute_supervisor_payload(
                    "sup_16",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "verify", "recipe_id": "full"}},
                )
                rc_cp_ok, out_cp_ok = sup.execute_supervisor_payload(
                    "sup_17",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "checkpoint", "msg": "feat: add tax module"}},
                )
                self.assertEqual(rc_cp_ok, 0, out_cp_ok)
                self.assertIn("COMMIT_VERIFIED_AND_SAVED", out_cp_ok)
                self.assertTrue((ctl / "REVIEW_DIFF.html").is_file())
                self.assertTrue((ctl / "WALKTHROUGH.md").is_file())

                # 9. `host_exec` `git status` (and `rg` if installed)
                rc_he, out_he = sup.execute_supervisor_payload(
                    "sup_18",
                    {"action": "host_exec", "cwd": str(wt), "argv": ["git", "status", "-sb"]},
                )
                self.assertEqual(rc_he, 0, out_he)

                # Close slot daemon before running standalone `pure_gemini_v4.py check` CLI
                sup.execute_supervisor_payload("sup_19", {"action": "slot_close", "slot": "live-slot"})
            finally:
                sup.close()

            # 10. Standalone `pure_gemini_v4.py check` CLI subprocess verification
            p_chk = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "pure_gemini_v4.py"),
                    "check",
                    "--slot",
                    "live-slot",
                    "--workspaces-root",
                    str(ws_root),
                    "--state-root",
                    str(st_root),
                    "--verify",
                    verify_recipe,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                **hidden_subprocess_kwargs(),
            )
            self.assertEqual(p_chk.returncode, 0, p_chk.stdout + "\n" + p_chk.stderr)
            self.assertIn("候选提交已通过全部门禁", p_chk.stdout)

    def test_03_live_supervisor_daemon_reload_self_respawn(self) -> None:
        """Spawns `pure_gemini_supervisor.py watch` as a real child process and verifies `reload` behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws_root = root / "ws"
            st_root = root / "st"
            sup_cmd = [
                sys.executable,
                str(REPO_ROOT / "pure_gemini_supervisor.py"),
                "watch",
                "--workspaces-root",
                str(ws_root),
                "--state-root",
                str(st_root),
                "--max-idle",
                "12",
                "--quiet",
            ]
            proc = subprocess.Popen(
                sup_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **hidden_subprocess_kwargs(),
            )
            try:
                handoff = ws_root / "_supervisor" / "ctl" / "HANDOFF.md"
                self._wait_file(handoff, timeout_s=10.0)
                req_dir = ws_root / "_supervisor" / "ctl" / "requests"
                res_dir = ws_root / "_supervisor" / "ctl" / "responses"

                # Verify UTF-8 BOM request files (default in Windows PowerShell 5.1 / Notepad) parse cleanly!
                (req_dir / "req_bom1.json").write_bytes(b"\xef\xbb\xbf" + b'{"request_id": "bom1", "action": "ping"}\n')
                res_bom = self._wait_file(res_dir / "res_bom1.md", timeout_s=10.0)
                self.assertIn("SUPERVISOR_ONLINE", res_bom)

                atomic_write_json(req_dir / "req_r1.json", {"request_id": "r1", "action": "reload"})
                res1 = self._wait_file(res_dir / "res_r1.md", timeout_s=10.0)
                self.assertIn("SUPERVISOR_RELOADING", res1)
                proc.wait(timeout=10.0)

                if IS_WINDOWS:
                    # On Windows, `pure_gemini_supervisor.py` self-respawns a fresh daemon after `sup.close()`!
                    atomic_write_json(req_dir / "req_r2.json", {"request_id": "r2", "action": "ping"})
                    res2 = self._wait_file(res_dir / "res_r2.md", timeout_s=12.0)
                    self.assertIn("SUPERVISOR_ONLINE", res2)
                    lock_f = st_root / "_supervisor" / "supervisor.lock"
                    self.assertTrue(lock_f.is_file())
                    # Because `lock_file` locks virtual offset 0x40000000, reading offset 0 succeeds without ERROR_LOCK_VIOLATION!
                    pid2 = int(json.loads(lock_f.read_text(encoding="utf-8").strip())["pid"])
                    self.assertNotEqual(pid2, proc.pid)
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid2)], capture_output=True, timeout=5, **hidden_subprocess_kwargs())
                    for _ in range(30):
                        try:
                            lock_f.unlink()
                            break
                        except PermissionError:
                            time.sleep(0.1)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

    def test_04_legacy_v2_v3_entrypoints_exit_cleanly_on_windows(self) -> None:
        if not IS_WINDOWS:
            return
        for script_name in ("pure_gemini_v3.py", "pure_gemini_runner.py"):
            p = subprocess.run(
                [sys.executable, str(REPO_ROOT / script_name)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                **hidden_subprocess_kwargs(),
            )
            self.assertEqual(p.returncode, 2)
            self.assertIn("pure-gemini-v4", p.stderr)
            self.assertNotIn("Traceback", p.stderr)


if __name__ == "__main__":
    unittest.main()
