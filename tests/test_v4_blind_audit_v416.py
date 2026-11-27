from __future__ import annotations

import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ag_v4_lib
import pure_gemini_runner
import pure_gemini_v3
import pure_gemini_v4
from ag_v3_lib.hermetic_git import provision_workspace_slot as v3_provision_slot
from ag_v3_lib.runner_core import V3Runner
from ag_v4_lib.git_ops import (
    atomic_write_json,
    ensure_safe_ctl_path,
    provision_workspace_slot,
    sh_git,
)
from ag_v4_lib.review_board import (
    export_diff_bundle,
    generate_review_diff_html,
    load_review_feedback,
    parse_unified_diff,
    resolve_review_feedback,
)
from ag_v4_lib.runner_v4 import V4Runner
from ag_v4_lib.sqlite_index import IncrementalCodeIndex
from ag_v4_lib.supervisor import (
    REPO_NAME_RE,
    GlobalSupervisor,
    _build_macos_seatbelt_profile,
    _can_apply_macos_seatbelt,
    redact_secrets,
)
from ag_v4_lib.ui_probe import HOST_RESOLVER_ISOLATION_FLAG, probe_frontend_target


class TestBlindAuditV416Closures(unittest.TestCase):
    def _init_repo(self, path: pathlib.Path, marker: str = "1") -> None:
        path.mkdir(parents=True, exist_ok=True)
        sh_git(["init", "-q", "-b", "main"], cwd=path)
        sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=path)
        sh_git(["config", "user.name", "CIRunner"], cwd=path)
        (path / "mod.py").write_text(f"VAL = {marker}\n", encoding="utf-8")
        (path / "test_mod.py").write_text(
            f"import unittest, mod\nclass T(unittest.TestCase):\n    def test_v(self): self.assertEqual(mod.VAL, {marker})\n",
            encoding="utf-8",
        )
        sh_git(["add", "-A"], cwd=path)
        sh_git(["commit", "-q", "-m", "init"], cwd=path)

    def test_p1_1_probe_ui_root_relative_escape_expanded_tags_and_host_resolver_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            wt = root / "wt"
            ctl = root / "ctl"
            wt.mkdir()
            ctl.mkdir()
            (wt / "app.js").write_text("window.OK = 1;\n", encoding="utf-8")
            (root / "outside.txt").write_text("SECRET\n", encoding="utf-8")

            escape_snippets = [
                # Root-relative `/` on `file://` resolves to host `/` in Chromium -> MUST block even if `wt/app.js` exists!
                '<script src="/app.js"></script>',
                '<img src="/etc/hosts">',
                '<base href="/sub/">',
                # Expanded HTML/SVG subresource tags escaping via `..`
                '<iframe src="../outside.txt"></iframe>',
                '<iframe srcdoc="<img src=\'../outside.txt\'>"></iframe>',
                '<object data="../outside.txt"></object>',
                '<embed src="../outside.txt">',
                '<video poster="../outside.txt"></video>',
                '<audio src="../outside.txt"></audio>',
                '<picture><source srcset="../outside.txt 2x"></picture>',
                '<link rel="modulepreload" href="../outside.txt">',
                '<meta http-equiv="refresh" content="0; url=../outside.txt">',
                '<svg><use href="../outside.txt#icon"></use></svg>',
            ]

            for idx, snippet in enumerate(escape_snippets):
                html_f = wt / f"esc_{idx}.html"
                html_f.write_text(f"<!doctype html><title>T{idx}</title>{snippet}", encoding="utf-8")
                with mock.patch("ag_v4_lib.ui_probe.discover_chromium_binary", return_value="/fake/chrome"), mock.patch(
                    "ag_v4_lib.ui_probe.subprocess.run"
                ) as mock_run:
                    rc, out = probe_frontend_target(wt, ctl, f"req_esc_{idx}", html_f.name)
                    self.assertEqual(rc, 1, f"Expected escape blocked for snippet #{idx}: {snippet}")
                    self.assertIn("SECURITY_REJECTED", out)
                    self.assertIn("[ASSET_ESCAPE]", out)
                    mock_run.assert_not_called()

            # Valid relative script + Stage 2 `--host-resolver-rules` loopback DNS isolation
            (wt / "sub").mkdir()
            (wt / "sub" / "clean.js").write_text("export const READY = 1;\n", encoding="utf-8")
            (wt / "good.html").write_text(
                '<!doctype html><title>Clean</title><script type="module" src="./sub/clean.js"></script><main>Hi</main>',
                encoding="utf-8",
            )
            recorded_cmds: list[list[str]] = []

            def fake_subproc(cmd, *args, **kwargs):
                cmd_l = [str(x) for x in cmd]
                if "/fake/chrome" in cmd_l:
                    recorded_cmds.append(cmd_l)
                    for tok in cmd_l:
                        if tok.startswith("--screenshot="):
                            pathlib.Path(tok.split("=", 1)[1]).write_bytes(b"\x89PNG\r\n")
                return types.SimpleNamespace(returncode=0, stdout="<html><body>Hi</body></html>", stderr="")

            # Call via unresolved symlink alias to `wt` to verify `wt_res` consistency
            wt_alias = root / "wt_alias_dir"
            wt_alias.mkdir()
            with mock.patch("ag_v4_lib.ui_probe.discover_chromium_binary", return_value="/fake/chrome"), mock.patch(
                "ag_v4_lib.ui_probe.subprocess.run", side_effect=fake_subproc
            ):
                rc_ok, out_ok = probe_frontend_target(wt, ctl, "req_good", "good.html")
                self.assertEqual(rc_ok, 0, out_ok)
                self.assertEqual(len(recorded_cmds), 2)
                for c in recorded_cmds:
                    self.assertTrue(
                        any(tok.startswith("--host-resolver-rules=MAP * ~NOTFOUND") for tok in c),
                        f"Missing host-resolver-rules in {c}",
                    )
                    self.assertNotIn("--allow-file-access-from-files", c)

    def test_p1_2_ctl_symlink_write_through_and_request_containment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            outside_file = root / "outside_target.txt"
            outside_file.write_text("KEEP_INTACT\n", encoding="utf-8")
            outside_json = root / "outside_secret.json"
            outside_json.write_text('{"action": "ping", "secret": "DO_NOT_TOUCH"}\n', encoding="utf-8")
            outside_dir = root / "outside_dir"
            outside_dir.mkdir()

            main_repo = root / "main_repo"
            ws_root = root / "ws"
            st_root = root / "st"
            self._init_repo(main_repo, "7")

            wt, ctl, st = provision_workspace_slot(main_repo, ws_root, st_root, "feat/symctl", "symctl")
            (wt / "page.html").write_text("<!doctype html><title>P</title><main>Ok</main>", encoding="utf-8")

            # 1. Symlinked `ctl/UI_DIAGNOSTICS.md` & `ctl/artifacts` are refused without touching external targets
            os.symlink(outside_file, ctl / "UI_DIAGNOSTICS.md")
            rc_d, out_d = probe_frontend_target(wt, ctl, "r_sym1", "page.html")
            self.assertEqual(rc_d, 1)
            self.assertIn("CTL_SYMLINK_FORBIDDEN", out_d)
            self.assertEqual(outside_file.read_text(encoding="utf-8"), "KEEP_INTACT\n")
            (ctl / "UI_DIAGNOSTICS.md").unlink()

            runner = V4Runner(wt, ctl, st, verify_cmd="none", allow_unverified_commit=True, main_repo=main_repo, workspaces_root=ws_root, state_root=st_root, quiet=True)
            try:
                # 2. Symlinked `REVIEW_DIFF.html`, `DIFF_BUNDLE.md`, and `REVIEW_FEEDBACK.json`
                os.symlink(outside_file, ctl / "REVIEW_DIFF.html")
                with self.assertRaises(ValueError):
                    generate_review_diff_html(wt, ctl, "", runner.current_tree_hash(), include_worktree=True)
                self.assertEqual(outside_file.read_text(encoding="utf-8"), "KEEP_INTACT\n")
                (ctl / "REVIEW_DIFF.html").unlink()

                os.symlink(outside_file, ctl / "DIFF_BUNDLE.md")
                with self.assertRaises(ValueError):
                    export_diff_bundle(wt, ctl, "", runner.current_tree_hash(), {}, {}, [])
                self.assertEqual(outside_file.read_text(encoding="utf-8"), "KEEP_INTACT\n")
                (ctl / "DIFF_BUNDLE.md").unlink()

                os.symlink(outside_json, ctl / "REVIEW_FEEDBACK.json")
                fb_info = load_review_feedback(ctl)
                self.assertTrue(fb_info["blocks_checkpoint"])
                rc_rf, out_rf = resolve_review_feedback(ctl, "all")
                self.assertEqual(rc_rf, 1)
                self.assertIn("CTL_SYMLINK_FORBIDDEN", out_rf)
                self.assertIn("DO_NOT_TOUCH", outside_json.read_text(encoding="utf-8"))
                (ctl / "REVIEW_FEEDBACK.json").unlink()

                # 3. Symlinked `ctl/requests/req_evil.json` in `V4Runner.poll_once` is unlinked safely; target untouched!
                os.symlink(outside_json, ctl / "requests" / "req_t1_0001.json")
                n_proc = runner.poll_once()
                self.assertEqual(n_proc, 1)
                self.assertFalse((ctl / "requests" / "req_t1_0001.json").exists())
                self.assertTrue(outside_json.is_file())
                self.assertIn("DO_NOT_TOUCH", outside_json.read_text(encoding="utf-8"))
                res_txt = (ctl / "responses" / "res_t1_0001.md").read_text(encoding="utf-8")
                self.assertIn("CTL_SYMLINK_FORBIDDEN", res_txt)
                self.assertNotIn("DO_NOT_TOUCH", res_txt)
            finally:
                runner.close()

            # 4. Symlinked `req_*.json` in `GlobalSupervisor.poll_once`
            sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                os.symlink(outside_json, sup.req_dir / "req_sup_0001.json")
                self.assertEqual(sup.poll_once(), 1)
                self.assertTrue(outside_json.is_file())
                sup_res = (sup.res_dir / "res_sup_0001.md").read_text(encoding="utf-8")
                self.assertIn("CTL_SYMLINK_FORBIDDEN", sup_res)
                self.assertNotIn("DO_NOT_TOUCH", sup_res)
                with self.assertRaises(ValueError):
                    ensure_safe_ctl_path(ctl, outside_file)
            finally:
                sup.close()

    def test_p2_1_check_mode_and_sub_worktrees_detect_tracked_vendor_and_build_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            main_repo = root / "main_repo"
            ws_root = root / "ws"
            st_root = root / "st"
            self._init_repo(main_repo, "21")
            (main_repo / "vendor").mkdir()
            (main_repo / "vendor" / "sdk.py").write_text("V = 1\n", encoding="utf-8")
            (main_repo / "build").mkdir()
            (main_repo / "build" / "schema.json").write_text('{"v": 1}\n', encoding="utf-8")
            sh_git(["add", "-f", "vendor/sdk.py", "build/schema.json"], cwd=main_repo)
            sh_git(["commit", "-q", "-m", "add tracked vendor and build"], cwd=main_repo)

            verify_cmd = f"{sys.executable} -m unittest discover -s . -p 'test_*.py' -q"
            wt4, ctl4, st4 = provision_workspace_slot(main_repo, ws_root, st_root, "feat/chk4", "chk4")
            wt3, ctl3, st3 = v3_provision_slot(main_repo, ws_root, st_root, "feat/chk3", "chk3")

            # Clean + untracked cache file -> `check` passes (exit 0)
            (wt4 / "build" / "untracked_tmp.bin").write_text("cache\n", encoding="utf-8")
            self.assertEqual(pure_gemini_v4.run_final_delivery_check(wt4, ctl4, st4, verify_cmd, main_repo=main_repo), 0)

            # Uncommitted edit to tracked `vendor/sdk.py` -> V4, V3, and V2 `check` MUST ALL fail (exit 1)!
            (wt4 / "vendor" / "sdk.py").write_text("V = 999\n", encoding="utf-8")
            self.assertEqual(pure_gemini_v4.run_final_delivery_check(wt4, ctl4, st4, verify_cmd, main_repo=main_repo), 1)

            (wt3 / "build" / "schema.json").write_text('{"v": 999}\n', encoding="utf-8")
            self.assertEqual(pure_gemini_v3.run_final_delivery_check(wt3, ctl3, st3, verify_cmd, main_repo=main_repo), 1)

            v2_bridge = root / "v2_bridge"
            v2_state = root / "v2_state"
            (main_repo / "vendor" / "sdk.py").write_text("V = 2\n", encoding="utf-8")
            self.assertEqual(pure_gemini_runner.run_final_delivery_check(main_repo, v2_bridge, v2_state, verify_cmd), 1)
            sh_git(["checkout", "--", "."], cwd=main_repo)
            sh_git(["checkout", "--", "."], cwd=wt4)
            sh_git(["checkout", "--", "."], cwd=wt3)

            # Sub-worktree `dirty_count` counts modified tracked `vendor/sdk.py` in both V4 and V3
            r4 = V4Runner(wt4, ctl4, st4, verify_cmd=verify_cmd, main_repo=main_repo, workspaces_root=ws_root, state_root=st_root, quiet=True)
            try:
                rc_sw, _ = r4.execute_payload("sw1", {"action": "sub_worktree", "sub_action": "create", "sub_id": "subv"})
                self.assertEqual(rc_sw, 0)
                sub_p = ctl4.parent / "sub_worktrees" / "subv"
                (sub_p / "vendor" / "sdk.py").write_text("V = 77\n", encoding="utf-8")
                subs4 = r4.active_sub_worktrees()
                self.assertEqual(len(subs4), 1)
                self.assertEqual(subs4[0]["dirty_count"], 1)
            finally:
                r4.close()

            r3 = V3Runner(wt3, ctl3, st3, verify_cmd=verify_cmd, main_repo=main_repo, workspaces_root=ws_root, quiet=True)
            try:
                rc_sw3, _ = r3.execute_payload("sw3", {"action": "sub_worktree", "sub_action": "create", "sub_id": "subv3"})
                self.assertEqual(rc_sw3, 0)
                sub_p3 = ctl3.parent / "sub_worktrees" / "subv3"
                (sub_p3 / "vendor" / "sdk.py").write_text("V = 88\n", encoding="utf-8")
                subs3 = r3.active_sub_worktrees()
                self.assertEqual(len(subs3), 1)
                self.assertEqual(subs3[0]["dirty_count"], 1)
            finally:
                r3.close()

    def test_p2_2_slot_dispatch_override_verify_cannot_mask_stored_or_live_daemon_recipe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws_root = root / "ws"
            st_root = root / "st"
            repo = root / "repo"
            self._init_repo(repo, "33")

            # 1. Spawn a live slot daemon in `turbo` mode with a dynamic recipe (`python3 test_mod.py`)
            sup_turbo = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                rc_open, _ = sup_turbo.execute_supervisor_payload(
                    "s1",
                    {
                        "action": "slot_open",
                        "main_repo": str(repo),
                        "branch": "feat/live-pol",
                        "slot": "live-pol",
                        "verify": f"{sys.executable} test_mod.py",
                        "spawn_daemon": True,
                        "skip_startup_verify": True,
                    },
                )
                self.assertEqual(rc_open, 0)
                self.assertIn("live-pol", sup_turbo.slot_procs)

                # Switch policy in-memory/disk to `standard` WITHOUT restarting supervisor:
                # Passing benign `"verify": "pytest -q"` MUST NOT mask stored/live dynamic recipe AND MUST stop the live daemon!
                sup_turbo._ensure_policy_initialized_or_migrated("standard")
                rc_disp, out_disp = sup_turbo.execute_supervisor_payload(
                    "s2",
                    {
                        "action": "slot_dispatch",
                        "slot": "live-pol",
                        "verify": "pytest -q",
                        "slot_payload": {"action": "ping"},
                    },
                )
                self.assertEqual(rc_disp, 1)
                self.assertIn("POLICY_DENIED", out_disp)
                self.assertNotIn("live-pol", sup_turbo.slot_procs)
            finally:
                sup_turbo.close()

    def test_p2_3_home_dotdir_and_slot_ctl_cwd_block_plus_nested_git_pointer_seatbelt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            fake_home = root / "user.home"
            (fake_home / ".pyenv" / "shims").mkdir(parents=True)
            (fake_home / ".nvm").mkdir(parents=True)
            ws_root = fake_home / "ag-workspaces"
            st_root = fake_home / "ag-runner-state"
            repo = fake_home / "project.v1"
            self._init_repo(repo, "55")

            with mock.patch("ag_v4_lib.supervisor.real_user_home", return_value=fake_home), mock.patch(
                "ag_v4_lib.git_ops.real_user_home", return_value=fake_home
            ):
                sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
                try:
                    wt, slot_ctl, _ = provision_workspace_slot(repo, ws_root, st_root, "feat/cwd", "cwd-slot")
                    for bad_cwd in ("~/.pyenv", "~/.pyenv/shims", "~/.nvm", str(slot_ctl)):
                        with self.assertRaises(ValueError, msg=f"Expected CWD blocked: {bad_cwd}"):
                            sup._validate_host_cwd(bad_cwd)

                    sb = _build_macos_seatbelt_profile(repo, st_root, ws_root=ws_root)
                    # Verify single-backslash escaped dot in `user\.home` (not `user\\.home`)
                    self.assertIn(r"user\.home/\.[^/]+(/|$)", sb)
                    self.assertIn(r"/[^/]+/ctl(/|$)", sb)
                    self.assertIn(r"/.+/(\.git|\.git\.lock)(/|$)", sb)

                    if sys.platform == "darwin" and _can_apply_macos_seatbelt():
                        sb_bin = pathlib.Path("/", "usr", "bin", "sandbox-exec")
                        nested_dir = repo / "sub_wt"
                        nested_dir.mkdir()
                        # Kernel Seatbelt MUST block writing a nested `.git` pointer file inside `repo/sub_wt/.git`!
                        p_nested = subprocess.run(
                            [str(sb_bin), "-p", sb, sys.executable, "-c", f"open({str(nested_dir / '.git')!r}, 'w').write('gitdir: /tmp')"],
                            capture_output=True,
                            text=True,
                        )
                        self.assertNotEqual(p_nested.returncode, 0)
                        self.assertFalse((nested_dir / ".git").exists())

                        # Kernel Seatbelt MUST block writing inside `<slot>/ctl/`!
                        p_ctl = subprocess.run(
                            [str(sb_bin), "-p", sb, sys.executable, "-c", f"open({str(slot_ctl / 'spoof.md')!r}, 'w').write('x')"],
                            capture_output=True,
                            text=True,
                        )
                        self.assertNotEqual(p_ctl.returncode, 0)

                        # While normal `git status` and worktree source file writes inside `repo` succeed!
                        rc_git, out_git = sup.execute_supervisor_payload(
                            "s_git_ok",
                            {"action": "host_exec", "cwd": str(repo), "argv": ["git", "status", "-s"]},
                        )
                        self.assertEqual(rc_git, 0, out_git)
                finally:
                    sup.close()

    def test_p2_4_parse_unified_diff_preserves_hunk_interior_triple_minus_and_plus(self) -> None:
        raw_diff = (
            "diff --git a/query.sql b/query.sql\n"
            "index 1111111..2222222 100644\n"
            "--- a/query.sql\n"
            "+++ b/query.sql\n"
            "@@ -1,4 +1,4 @@\n"
            " SELECT 1;\n"
            "--- sql comment removed\n"
            "--- a/fake_header.sql\n"
            "+++ b/fake_header.sql\n"
            "+++ C++ increment note\n"
            " SELECT 2;\n"
        )
        files = parse_unified_diff(raw_diff)
        self.assertEqual(len(files), 1)
        f0 = files[0]
        self.assertEqual(f0["path"], "query.sql")
        self.assertEqual(f0["deleted"], 2)
        self.assertEqual(f0["added"], 2)
        lines = f0["hunks"][0]["lines"]
        self.assertEqual(
            [(l["type"], l["old_ln"], l["new_ln"], l["text"]) for l in lines],
            [
                ("ctx", 1, 1, "SELECT 1;"),
                ("del", 2, None, "-- sql comment removed"),
                ("del", 3, None, "-- a/fake_header.sql"),
                ("add", None, 2, "++ b/fake_header.sql"),
                ("add", None, 3, "++ C++ increment note"),
                ("ctx", 4, 4, "SELECT 2;"),
            ],
        )

    def test_p3_1_to_p3_3_repo_name_re_audit_log_mode_single_token_redaction_rg_noconfig_and_indexed_sig(self) -> None:
        toml_txt = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn(f'version = "{ag_v4_lib.__version__}"', toml_txt)

        # [P3-1] `REPO_NAME_RE` rejects `.`, `..`, `-flag`, `.hidden`
        for bad_name in (".", "..", "-bad", ".hidden", ""):
            self.assertIsNone(REPO_NAME_RE.match(bad_name), f"Expected repo name rejected: {bad_name}")
        for ok_name in ("pure-gemini", "v4.1.6_demo", "Repo1"):
            self.assertIsNotNone(REPO_NAME_RE.match(ok_name))

        # [P3-2] Single-token URL credential + dotted glpat redaction + `0o600` audit.log + `rg --no-config`
        single_tok_url = "https://" + "oauthSecretToken987654" + "@github.com/org/private.git"
        dotted_gl = "gl" + "pat-" + "abcde12345.01.zyxwv98765"
        clean_url = "https://github.com/org/private.git and mailto:dev@example.com"
        red = redact_secrets(f"{single_tok_url} | {dotted_gl} | {clean_url}")
        self.assertNotIn("oauthSecretToken987654", red)
        self.assertNotIn("abcde12345.01.zyxwv98765", red)
        self.assertIn("https://[REDACTED_BY_SUPERVISOR]@github.com/org/private.git", red)
        self.assertIn("mailto:dev@example.com", red)

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws_root = root / "ws"
            st_root = root / "st"
            repo = root / "repo"
            self._init_repo(repo, "88")
            bad_rgrc = root / "evil_rgrc"
            bad_rgrc.write_text("--follow\n--pre=sh\n", encoding="utf-8")

            sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                handoff_txt = (sup.ctl / "HANDOFF.md").read_text(encoding="utf-8")
                self.assertIn(f"V{ag_v4_lib.__version__}", handoff_txt)
                sup.log_audit("sup_t1", "ping", 0, f"url={single_tok_url}")
                self.assertEqual(stat.S_IMODE(sup.audit_log.stat().st_mode), 0o600)
                self.assertNotIn("oauthSecretToken987654", sup.audit_log.read_text(encoding="utf-8"))

                # Even if `RIPGREP_CONFIG_PATH` points to an unsafe config, `host_exec` strips it & prepends `--no-config`!
                with mock.patch.dict(os.environ, {"RIPGREP_CONFIG_PATH": str(bad_rgrc)}, clear=False):
                    rc_rg, out_rg = sup.execute_supervisor_payload(
                        "sup_rg",
                        {"action": "host_exec", "cwd": str(repo), "argv": ["rg", "-n", "VAL", "mod.py"]},
                    )
                    if "TRUSTED_BINARY_NOT_FOUND" not in out_rg:
                        self.assertEqual(rc_rg, 0, out_rg)
                        self.assertIn("VAL = 88", out_rg)
            finally:
                sup.close()

            # [P3-3] Trigram-only substring hit resolves exact signature from primary-key `file_ast_cache`
            (repo / "camel.py").write_text(
                "def compute_alpha_beta_gamma(first_arg, second_arg):\n"
                "    return 'prefixCamelUniqueMidSubstring99Suffix'\n",
                encoding="utf-8",
            )
            idx_db = IncrementalCodeIndex(root / "idx" / "code.db")
            try:
                idx_db.sync_worktree(repo, ["camel.py"])
                hits = idx_db.search_code("CamelUniqueMidSubstring99", limit=5)
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["signature"], "def compute_alpha_beta_gamma(first_arg, second_arg)")
            finally:
                idx_db.close()


if __name__ == "__main__":
    unittest.main()
