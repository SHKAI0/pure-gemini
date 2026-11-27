from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ag_v4_lib.git_ops import sh_git
from ag_v4_lib.supervisor import GlobalSupervisor, check_argv_safety, redact_secrets


class TestGlobalSupervisor(unittest.TestCase):
    def test_secret_redaction_scrubs_tokens(self) -> None:
        raw = (
            "token ghp_1234567890abcdefghij1234567890 and "
            "github_pat_11AABBCCDDEEFF00112233445566 and "
            "Authorization: Bearer secret_jwt_value_999"
        )
        scrubbed = redact_secrets(raw)
        self.assertNotIn("ghp_123456", scrubbed)
        self.assertNotIn("github_pat_", scrubbed)
        self.assertNotIn("secret_jwt_value_999", scrubbed)
        self.assertIn("[REDACTED_TOKEN]", scrubbed)

    def test_guardrails_block_destructive_and_exfil_commands(self) -> None:
        blocked_cases = [
            ["gh", "repo", "delete", "owner/repo", "--yes"],
            ["gh", "repo", "create", "demo", "--public"],
            ["gh", "auth", "token"],
            ["security", "find-generic-password", "-s", "gh:github.com"],
            ["git", "push", "--force", "origin", "main"],
            ["python3", "/tmp/read.py", "~/.ssh/id_ed25519"],
            ["bash", "-c", "rm -rf /"],
        ]
        for argv in blocked_cases:
            ok, reason = check_argv_safety(argv)
            self.assertFalse(ok, f"Expected blocked for {argv}")
            self.assertIn("GUARDRAIL_BLOCKED", reason)

        allowed_cases = [
            ["git", "status", "-s"],
            ["gh", "repo", "list", "--limit", "5"],
            ["pytest", "-q", "tests/"],
        ]
        for argv in allowed_cases:
            ok, _ = check_argv_safety(argv)
            self.assertTrue(ok, f"Expected allowed for {argv}")

    def test_supervisor_slot_open_dispatch_and_host_exec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            main_repo = root / "sample_repo"
            main_repo.mkdir()

            sh_git(["init", "-q", "-b", "main"], cwd=main_repo)
            sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=main_repo)
            sh_git(["config", "user.name", "CIRunner"], cwd=main_repo)
            (main_repo / "hello.py").write_text("x = 42\n", encoding="utf-8")
            (main_repo / "test_hello.py").write_text(
                "import unittest, hello\nclass T(unittest.TestCase):\n    def test_x(self): self.assertEqual(hello.x, 42)\n",
                encoding="utf-8",
            )
            sh_git(["add", "-A"], cwd=main_repo)
            sh_git(["commit", "-q", "-m", "init"], cwd=main_repo)

            sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                self.assertTrue((sup.ctl / "HANDOFF.md").is_file())

                # Open slot without background daemon and run verify via slot_dispatch
                rc_open, out_open = sup.execute_supervisor_payload(
                    "sup_0001",
                    {
                        "action": "slot_open",
                        "main_repo": str(main_repo),
                        "branch": "feat/sup-test",
                        "slot": "sup-slot",
                        "verify": f'"{sys.executable}" -m unittest discover -s . -p test_*.py -q',
                        "spawn_daemon": False,
                    },
                )
                self.assertEqual(rc_open, 0)
                self.assertIn("SLOT_READY", out_open)

                rc_disp, out_disp = sup.execute_supervisor_payload(
                    "sup_0002",
                    {
                        "action": "slot_dispatch",
                        "slot": "sup-slot",
                        "verify": f'"{sys.executable}" -m unittest discover -s . -p test_*.py -q',
                        "slot_payload": {"action": "verify", "recipe_id": "full"},
                    },
                )
                self.assertEqual(rc_disp, 0)
                self.assertIn("status=PASS", out_disp)

                # Allowlisted host_exec succeeds while public gh_create_private is blocked
                rc_exec, out_exec = sup.execute_supervisor_payload(
                    "sup_0003",
                    {"action": "host_exec", "cwd": str(main_repo), "argv": ["git", "status", "-s"]},
                )
                self.assertEqual(rc_exec, 0)

                rc_pub, out_pub = sup.execute_supervisor_payload(
                    "sup_0004",
                    {"action": "gh_create_private", "repo_path": str(main_repo), "name": "demo", "public": True},
                )
                self.assertEqual(rc_pub, 1)
                self.assertIn("GUARDRAIL_BLOCKED", out_pub)
            finally:
                sup.close()


if __name__ == "__main__":
    unittest.main()
