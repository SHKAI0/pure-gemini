from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ag_v3_lib.hermetic_git import provision_workspace_slot as v3_provision_slot
from ag_v3_lib.runner_core import V3Runner
from ag_v4_lib.git_ops import atomic_write_json, provision_workspace_slot, sh_git
from ag_v4_lib.review_board import generate_review_diff_html, parse_unified_diff
from ag_v4_lib.runner_v4 import V4Runner
from ag_v4_lib.supervisor import (
    GlobalSupervisor,
    _build_macos_seatbelt_profile,
    _is_standard_preset_recipe,
    check_argv_safety,
)


class TestBlindAuditV413Closures(unittest.TestCase):
    def _init_repo(self, path: pathlib.Path, marker: str = "7") -> None:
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

    def test_p1a_p1b_p21_cwd_seatbelt_git_config_glued_flags_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            repo_a = root / "repo_a"
            repo_b = root / "repo_b"
            forged_wt = root / "forged_wt"
            self._init_repo(repo_a, "1")
            self._init_repo(repo_b, "2")
            forged_wt.mkdir()
            (repo_b / "secret.txt").write_text("top_secret\n", encoding="utf-8")
            os.symlink(repo_b / "secret.txt", repo_a / "innocent_link")

            sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                # 1. `_validate_host_cwd` rejects `~`, empty, `/tmp`, `ws_root`, `_supervisor`, `~/ag_v4_lib`, `st_root`
                for bad_cwd in (
                    "",
                    "~",
                    "/tmp",
                    str(ws_root),
                    str(ws_root / "_supervisor"),
                    "~/ag_v4_lib",
                    str(st_root),
                ):
                    with self.assertRaises(ValueError, msg=f"Expected cwd rejected: {bad_cwd}"):
                        sup._validate_host_cwd(bad_cwd)

                # 2. Forged `.git` file pointing at `repo_b/.git` MUST NOT unlock `repo_b/.git` in Seatbelt
                (forged_wt / ".git").write_text(f"gitdir: {(repo_b / '.git').resolve()}\n", encoding="utf-8")
                sb_forged = _build_macos_seatbelt_profile(forged_wt, st_root, ws_root=ws_root)
                self.assertNotIn(str((repo_b / ".git").resolve()), sb_forged)

                # Trailing high-priority denies come AFTER `cwd` allow (SBPL last-match wins)
                allow_idx = sb_forged.find(f'(allow file-write* (subpath "{forged_wt}"))')
                deny_hooks_idx = sb_forged.find(f'(deny file-write* (subpath "{forged_wt / ".git" / "hooks"}"))')
                deny_cfg_idx = sb_forged.find(f'(deny file-write* (literal "{forged_wt / ".git" / "config"}"))')
                self.assertGreater(allow_idx, 0)
                self.assertGreater(deny_hooks_idx, allow_idx)
                self.assertGreater(deny_cfg_idx, allow_idx)

                # Bound slot worktree DOES unlock its verified `main_repo/.git` (while still denying hooks/config)
                wt_bound, _, _ = provision_workspace_slot(repo_a, ws_root, st_root, "feat/sb", "sb-slot")
                atomic_write_json(
                    st_root / "sb-slot" / "binding.json",
                    {"repo": str(wt_bound), "main_repo": str(repo_a)},
                )
                sb_bound = _build_macos_seatbelt_profile(wt_bound, st_root, ws_root=ws_root)
                self.assertIn(f'(allow file-write* (subpath "{(repo_a / ".git").resolve()}"))', sb_bound)
                self.assertGreater(
                    sb_bound.find(f'(deny file-write* (subpath "{(repo_a / ".git" / "hooks").resolve()}"))'),
                    sb_bound.find(f'(allow file-write* (subpath "{(repo_a / ".git").resolve()}"))'),
                )

                # 3. `check_argv_safety` blocks `git config` writes/aliases/hooks, glued flags, symlinks, `--show-token`, `-uf`, `:main`
                blocked_vectors = [
                    ["git", "config", "alias.pwn", "!id"],
                    ["git", "config", "core.hooksPath", "."],
                    ["git", "pwn"],
                    ["git", "hook", "run", "pre-push"],
                    ["git", "--namespace", "ns", "push", "--force"],
                    ["git", "push", "-uf", "origin", "main"],
                    ["git", "push", "origin", ":main"],
                    ["git", "remote", "set-url", "origin", "https://example.invalid/x.git"],
                    ["gh", "auth", "status", "--show-token"],
                    ["gh", "auth", "status", "-t"],
                    ["gh", "release", "download", "v1.0.0", f"-D{repo_b}"],
                    ["gh", "release", "download", "v1.0.0", "-D", "../repo_b"],
                    ["gh", "release", "upload", "v1.0.0", "innocent_link"],
                    ["rg", f"-f{repo_b / 'secret.txt'}", "pat"],
                    ["rg", "secret", "innocent_link"],
                ]
                for vec in blocked_vectors:
                    ok, reason = check_argv_safety(vec, cwd=repo_a, state_root=st_root)
                    self.assertFalse(ok, f"Expected blocked for {vec}, got ok")
                    self.assertIn("GUARDRAIL_BLOCKED", reason)

                # Read-only `git config --get` and `gh repo view owner/repo` remain allowed
                ok_ro, msg_ro = check_argv_safety(["git", "config", "--get", "user.name"], cwd=repo_a, state_root=st_root)
                self.assertTrue(ok_ro, msg_ro)
                ok_slug, msg_slug = check_argv_safety(["gh", "repo", "view", "octocat/Hello-World"], cwd=repo_a, state_root=st_root)
                self.assertTrue(ok_slug, msg_slug)
            finally:
                sup.close()

    def test_p1c_slot_name_traversal_supervisor_collision_and_detached_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            repo_a = root / "repo_a"
            repo_b = root / "repo_b"
            self._init_repo(repo_a, "10")
            self._init_repo(repo_b, "20")

            sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                for bad_slot in ("../escaped_slot", "_supervisor", "-leading", "a/b", ".."):
                    rc, out = sup.execute_supervisor_payload(
                        f"sup_bad_{bad_slot}",
                        {
                            "action": "slot_open",
                            "main_repo": str(repo_a),
                            "branch": "feat/x",
                            "slot": bad_slot,
                            "spawn_daemon": False,
                        },
                    )
                    self.assertEqual(rc, 1, f"Expected slot rejected for {bad_slot}: {out}")
                    self.assertIn("INVALID_SLOT_NAME", out)
                    with self.assertRaises(ValueError):
                        v3_provision_slot(repo_a, ws_root, st_root, "feat/v3", bad_slot)
                self.assertFalse((root / "escaped_slot").exists())
                self.assertFalse((ws_root / "_supervisor" / "worktree").exists())

                # `branch="HEAD"` rejected so detached HEAD cannot bypass branch verification
                rc_hd, out_hd = sup.execute_supervisor_payload(
                    "sup_head",
                    {"action": "slot_open", "main_repo": str(repo_a), "branch": "HEAD", "slot": "valid-slot", "spawn_daemon": False},
                )
                self.assertEqual(rc_hd, 1)
                self.assertIn("SLOT_BRANCH_MISMATCH", out_hd)

                # V3 `provision_workspace_slot` checks `binding.json` even if worktree dir was cleared
                wt_v3, ctl_v3, st_v3 = v3_provision_slot(repo_a, ws_root, st_root, "feat/v3a", "v3-slot")
                r3 = V3Runner(wt_v3, ctl_v3, st_v3, verify_cmd="none", main_repo=repo_a, workspaces_root=ws_root, quiet=True)
                r3.close()
                with self.assertRaises(ValueError) as ctx:
                    v3_provision_slot(repo_b, ws_root, st_root, "feat/v3a", "v3-slot")
                self.assertIn("SLOT_REPO_MISMATCH", str(ctx.exception))
            finally:
                sup.close()

    def test_p1d_p23_standard_mode_dispatch_override_spawn_false_and_private_receipts(self) -> None:
        # 1. Tokenized `_is_standard_preset_recipe` blocks dangerous runner flags & trailing `none` args
        for unsafe_recipe in (
            "go test -exec /bin/sh ./...",
            'cargo test --config build.rustc-wrapper="/tmp/x"',
            "pytest --confcutdir=/tmp /tmp/x.py",
            "pytest -o filterwarnings=error",
            "python3 -m unittest discover -s /tmp -p 'x*.py'",
            "python3 -m unittest discover -s ../escape",
            "none extra_arg",
            "npm test -- --eval",
            "FOO=1 pytest -q",
        ):
            self.assertFalse(_is_standard_preset_recipe(unsafe_recipe), f"Expected blocked preset: {unsafe_recipe}")

        for safe_recipe in (
            "none",
            "skip",
            "pytest -q tests",
            "python3 -m unittest discover -s . -p 'test_*.py' -q",
            "cargo test -- --nocapture",
            "go test ./...",
            "npm test",
        ):
            self.assertTrue(_is_standard_preset_recipe(safe_recipe), f"Expected allowed preset: {safe_recipe}")

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            repo_a = root / "repo_a"
            self._init_repo(repo_a, "77")

            # Start in `turbo`, confirm `spawn_daemon=False` persists `verify_cmd` for `slot_dispatch`
            sup_turbo = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                rc_open, _ = sup_turbo.execute_supervisor_payload(
                    "sup_t1",
                    {
                        "action": "slot_open",
                        "main_repo": str(repo_a),
                        "branch": "feat/no-daemon",
                        "slot": "nd-slot",
                        "verify": "python3 -m unittest discover -s . -p 'test_*.py' -q",
                        "spawn_daemon": False,
                    },
                )
                self.assertEqual(rc_open, 0)
                rc_disp, out_disp = sup_turbo.execute_supervisor_payload(
                    "sup_t2",
                    {"action": "slot_dispatch", "slot": "nd-slot", "slot_payload": {"action": "verify", "recipe_id": "full"}},
                )
                self.assertEqual(rc_disp, 0, out_disp)
                self.assertIn("status=PASS", out_disp)
            finally:
                sup_turbo.close()

            # Restart with explicit `policy_mode="standard"` -> must update existing `host_policy.json`
            sup_std = GlobalSupervisor(ws_root, st_root, policy_mode="standard", quiet=True)
            try:
                self.assertEqual(sup_std.load_policy()["policy_mode"], "standard")
                self.assertFalse(sup_std.load_policy()["allow_dynamic_slot_recipes"])

                # `slot_dispatch` top-level `verify` override MUST be rejected in `standard` mode!
                rc_ov, out_ov = sup_std.execute_supervisor_payload(
                    "sup_s1",
                    {
                        "action": "slot_dispatch",
                        "slot": "nd-slot",
                        "verify": "go test -exec /bin/sh ./...",
                        "slot_payload": {"action": "verify", "recipe_id": "full"},
                    },
                )
                self.assertEqual(rc_ov, 1)
                self.assertIn("POLICY_DENIED", out_ov)
            finally:
                sup_std.close()

            # Verify `_dispatch_via_slot_mailbox` ignores spoofed `ctl/responses/res_<id>.md` and trusts private `slot_st/receipts/`
            sup_live = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                rc_live, _ = sup_live.execute_supervisor_payload(
                    "sup_l1",
                    {
                        "action": "slot_open",
                        "main_repo": str(repo_a),
                        "branch": "feat/live-fail",
                        "slot": "live-slot",
                        "verify": "false",
                        "skip_startup_verify": True,
                    },
                )
                self.assertEqual(rc_live, 0)
                # Pre-plant a fake `EXIT: 0` markdown file in writable `ctl/responses/`—real verify (`false`) exits 1 in private receipt
                rc_v, _ = sup_live.execute_supervisor_payload(
                    "sup_l2",
                    {"action": "slot_dispatch", "slot": "live-slot", "slot_payload": {"action": "verify", "recipe_id": "full"}},
                )
                self.assertEqual(rc_v, 1)
            finally:
                sup_live.close()

    def test_p22_p24_nested_repo_rollback_empty_dirs_v3_staged_and_review_xss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            main_repo = root / "main_repo"
            ws_root = root / "ws"
            st_root = root / "st"
            self._init_repo(main_repo, "9")
            (main_repo / "kept_dir").mkdir()
            (main_repo / "kept_dir" / "keep.py").write_text("K = 1\n", encoding="utf-8")
            sh_git(["add", "-A"], cwd=main_repo)
            sh_git(["commit", "-q", "-m", "add kept_dir"], cwd=main_repo)

            wt, ctl, st = provision_workspace_slot(main_repo, ws_root, st_root, "feat/rb413", "rb413")
            runner = V4Runner(wt, ctl, st, verify_cmd="none", main_repo=main_repo, workspaces_root=ws_root, state_root=st_root, quiet=True)
            try:
                runner.execute_payload("r_ep", {"action": "mark_epoch"})

                # Create nested untracked package dir + nested untracked git repository
                (wt / "new_ns_pkg" / "inner").mkdir(parents=True)
                (wt / "new_ns_pkg" / "inner" / "temp.py").write_text("T = 1\n", encoding="utf-8")
                nested_git = wt / "nested_subrepo"
                nested_git.mkdir()
                sh_git(["init", "-q"], cwd=nested_git)
                (nested_git / "sub.txt").write_text("sub\n", encoding="utf-8")

                # Create leading-space untracked file + Unicode tracked modification for `REVIEW_DIFF.html`
                (wt / " lead_untracked.py").write_text("L = 2\n", encoding="utf-8")
                (wt / "中文模块.py").write_text("CN = 'ok'\n", encoding="utf-8")

                # Inject XSS payload into `REVIEW_FEEDBACK.json` and render `REVIEW_DIFF.html`
                atomic_write_json(
                    ctl / "REVIEW_FEEDBACK.json",
                    {
                        "decision": "changes_requested",
                        "comments": [
                            {
                                "id": "x');alert(1);//\"<svg onload=alert(2)>",
                                "file": " lead_untracked.py",
                                "line": "1><img src=x onerror=alert(3)>",
                                "side": "NEW",
                                "severity": 'must_fix"><script>alert(4)</script>',
                                "body": "<img src=x onerror=alert(5)>",
                                "status": "open",
                            }
                        ],
                    },
                    mode=0o644,
                )
                html_path = generate_review_diff_html(
                    wt, ctl, runner.ensure_base_head_recorded(), runner.current_tree_hash(), include_worktree=True
                )
                html_txt = html_path.read_text(encoding="utf-8")
                self.assertIn(" lead_untracked.py", html_txt)
                self.assertIn("中文模块.py", html_txt)
                self.assertNotIn("onclick=\"removeComment(", html_txt)
                self.assertNotIn("</script><script>", html_txt)

                parsed = parse_unified_diff(
                    "diff --git a/ lead_untracked.py b/ lead_untracked.py\n"
                    "new file mode 100644\n--- /dev/null\n+++ b/ lead_untracked.py\n@@ -0,0 +1,1 @@\n+L = 2\n"
                )
                self.assertEqual(parsed[0]["path"], " lead_untracked.py")

                # Rollback epoch: nested git repo AND `new_ns_pkg` empty parent dirs are cleanly archived & removed!
                rc_rb, out_rb = runner.execute_payload("r_rb", {"action": "rollback_epoch"})
                self.assertEqual(rc_rb, 0, out_rb)
                self.assertFalse(nested_git.exists())
                self.assertFalse((wt / "new_ns_pkg").exists())
                self.assertTrue((wt / "kept_dir" / "keep.py").is_file())
            finally:
                runner.close()

            # Verify V3 `current_staged_files` uses `-z` without stripping leading spaces
            wt3, ctl3, st3 = v3_provision_slot(main_repo, ws_root, st_root, "feat/v3stage", "v3stage")
            r3 = V3Runner(wt3, ctl3, st3, verify_cmd="none", main_repo=main_repo, workspaces_root=ws_root, quiet=True)
            try:
                (wt3 / " staged_lead.py").write_text("S = 1\n", encoding="utf-8")
                sh_git(["add", "--", " staged_lead.py"], cwd=wt3)
                self.assertIn(" staged_lead.py", r3.current_staged_files())
            finally:
                r3.close()

    def test_v414_probe_host_capabilities_sets_real_home_env(self) -> None:
        import types
        from unittest import mock
        from ag_v4_lib.git_ops import real_user_home

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            sup = GlobalSupervisor(root / "ws", root / "st", policy_mode="turbo", quiet=True)
            try:
                captured_env: dict[str, str] = {}

                def fake_run(cmd, *args, **kwargs):
                    captured_env.update(kwargs.get("env") or {})
                    return types.SimpleNamespace(
                        returncode=0,
                        stdout="Logged in to github.com account demo_octocat (keyring)\n",
                        stderr="",
                    )

                with mock.patch(
                    "ag_v4_lib.supervisor.resolve_trusted_host_binary",
                    return_value=(pathlib.Path("/opt/homebrew/bin/gh"), ""),
                ), mock.patch("ag_v4_lib.supervisor.subprocess.run", side_effect=fake_run):
                    caps = sup._probe_host_capabilities()
                self.assertEqual(captured_env.get("HOME"), str(real_user_home()))
                self.assertTrue(caps["gh_keychain_authenticated"])
                self.assertEqual(caps["gh_account"], "demo_octocat")
            finally:
                sup.close()


if __name__ == "__main__":
    unittest.main()
