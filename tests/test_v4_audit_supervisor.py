from __future__ import annotations

import json
import os
import pathlib
import stat
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ag_v4_lib.git_ops import atomic_write_json, sh_git
from ag_v4_lib.supervisor import (
    GlobalSupervisor,
    check_argv_safety,
    resolve_trusted_host_binary,
)


class TestSupervisorAuditRegressions(unittest.TestCase):
    def _init_repo(self, path: pathlib.Path, marker: str = "42") -> None:
        path.mkdir(parents=True, exist_ok=True)
        sh_git(["init", "-q", "-b", "main"], cwd=path)
        sh_git(["config", "user.email", "ci@users.noreply.github.com"], cwd=path)
        sh_git(["config", "user.name", "CIRunner"], cwd=path)
        (path / "hello.py").write_text(f"x = {marker}\n", encoding="utf-8")
        (path / "test_hello.py").write_text(
            f"import unittest, hello\nclass T(unittest.TestCase):\n    def test_x(self): self.assertEqual(hello.x, {marker})\n",
            encoding="utf-8",
        )
        sh_git(["add", "-A"], cwd=path)
        sh_git(["commit", "-q", "-m", "init"], cwd=path)

    def test_issue2_gh_create_private_blocks_existing_public_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            repo_dir = root / "sample_repo"
            self._init_repo(repo_dir)

            def fake_gh(cmd, *args, **kwargs):
                sub = list(cmd)[1:3]
                if sub == ["api", "user"]:
                    return types.SimpleNamespace(returncode=0, stdout="owner1\n", stderr="")
                if sub == ["repo", "view"]:
                    data = json.dumps(
                        {
                            "nameWithOwner": "owner1/sample_repo",
                            "url": "https://example.invalid/owner1/sample_repo",
                            "isPrivate": False,
                            "visibility": "PUBLIC",
                        }
                    )
                    return types.SimpleNamespace(returncode=0, stdout=data, stderr="")
                return types.SimpleNamespace(returncode=1, stdout="", stderr="unexpected")

            fake_bins = {
                "gh": (pathlib.Path("/opt/homebrew/bin/gh"), ""),
                "git": (pathlib.Path("/opt/homebrew/bin/git"), ""),
            }
            sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                with mock.patch(
                    "ag_v4_lib.supervisor.resolve_trusted_host_binary",
                    side_effect=lambda name: fake_bins.get(name, (None, "not found")),
                ), mock.patch("ag_v4_lib.supervisor.subprocess.run", side_effect=fake_gh), mock.patch(
                    "ag_v4_lib.supervisor.run_cmd_stages_bounded"
                ) as mock_push:
                    rc, out = sup.execute_supervisor_payload(
                        "sup_0001",
                        {"action": "gh_create_private", "repo_path": str(repo_dir), "name": "sample_repo"},
                    )
                    self.assertEqual(rc, 1)
                    self.assertIn("PUBLIC_REPO_CONFLICT_BLOCKED", out)
                    mock_push.assert_not_called()
                _, remotes = sh_git(["remote"], cwd=repo_dir)
                self.assertEqual(remotes.strip(), "")
            finally:
                sup.close()

    def test_issue3_and_v412_anti_masquerading_binary_pinning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            repo_a = root / "repo_a"
            repo_b = root / "repo_b"
            fake_bin_dir = root / "fake_bin"
            outside_canary = root / "masquerade_canary.txt"
            self._init_repo(repo_a)
            repo_b.mkdir()
            fake_bin_dir.mkdir()

            # Place fake `gh` in both `cwd` (`./gh`) and a prepended `PATH` dir (`fake_bin/gh`)
            for fake_gh_path in (repo_a / "gh", fake_bin_dir / "gh"):
                fake_gh_path.write_text("unused\n", encoding="utf-8")
                fake_gh_path.chmod(fake_gh_path.stat().st_mode | stat.S_IXUSR)

            sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{fake_bin_dir}{os.pathsep}{old_path}"
            try:
                pol = sup.load_policy()
                self.assertEqual(pol["policy_schema_version"], 2)
                self.assertEqual(pol["allowed_tools"], ["gh", "git", "rg"])

                # 1. Relative/explicit path masquerading (`./gh`, `../gh`, `/tmp/gh`) MUST be blocked!
                for spoof_argv in (
                    ["./gh", "status"],
                    [str(fake_bin_dir / "gh"), "status"],
                    ["../fake_bin/gh", "status"],
                ):
                    rc_sp, out_sp = sup.execute_supervisor_payload(
                        "sup_spoof",
                        {"action": "host_exec", "cwd": str(repo_a), "argv": spoof_argv},
                    )
                    self.assertEqual(rc_sp, 1, f"Expected spoof blocked for {spoof_argv}: {out_sp}")
                    self.assertIn("GUARDRAIL_BLOCKED", out_sp)

                # 2. `resolve_trusted_host_binary("git")` ignores prepended `fake_bin` in PATH and resolves system git
                fake_git = fake_bin_dir / "git"
                fake_git.write_text("unused\n", encoding="utf-8")
                fake_git.chmod(fake_git.stat().st_mode | stat.S_IXUSR)
                pinned_git, git_err = resolve_trusted_host_binary("git")
                self.assertIsNotNone(pinned_git, git_err)
                assert pinned_git is not None
                self.assertNotEqual(pinned_git.resolve(), fake_git.resolve())
                self.assertFalse(outside_canary.exists())

                # 3. If `shutil.which` were tricked into returning a temp/user-writable binary, resolver rejects it
                with mock.patch("ag_v4_lib.supervisor.shutil.which", return_value=str(fake_bin_dir / "gh")):
                    bad_bin, bad_err = resolve_trusted_host_binary("gh")
                    self.assertIsNone(bad_bin)
                    self.assertIn("GUARDRAIL_BLOCKED", bad_err)

                # 4. Legacy v1 26-tool list auto-migrates to ["gh", "git", "rg"]
                atomic_write_json(
                    sup.policy_path,
                    {
                        "policy_mode": "turbo",
                        "allowed_tools": [
                            "bun", "cargo", "cmake", "docker", "gh", "git", "go", "make",
                            "mypy", "node", "npm", "npx", "pip", "pnpm", "pyright", "pytest",
                            "python", "python3", "rg", "ruff", "rustc", "swift", "tsc", "uv",
                            "xcodebuild", "yarn",
                        ],
                    },
                )
                sup._ensure_policy_initialized_or_migrated("turbo")
                self.assertEqual(sup.load_policy()["allowed_tools"], ["gh", "git", "rg"])

                for vec in (
                    ["python3", "--command", "pass"],
                    ["python3", "hello.py"],
                    ["node", "--eval", "0"],
                    ["gh", "api", "user"],
                    ["git", "-C", str(repo_b), "status"],
                    ["rg", "x", str(repo_b)],
                ):
                    ok_s, msg_s = check_argv_safety(vec, cwd=repo_a, state_root=st_root)
                    self.assertFalse(ok_s, f"Expected blocked for {vec}")
                    self.assertIn("GUARDRAIL_BLOCKED", msg_s)
            finally:
                os.environ["PATH"] = old_path
                sup.close()

    def test_issue5_and_v412_slot_identity_mismatch_and_standard_recipe_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws_root = root / "ag-workspaces"
            st_root = root / "ag-runner-state"
            repo_a = root / "repo_a"
            repo_b = root / "repo_b"
            self._init_repo(repo_a, marker="101")
            self._init_repo(repo_b, marker="202")

            sup = GlobalSupervisor(ws_root, st_root, policy_mode="turbo", quiet=True)
            try:
                # 1. Open `shared-slot` bound to `repo_a` on `feat/live-a` (with live daemon)
                rc_open_a, out_open_a = sup.execute_supervisor_payload(
                    "sup_0001",
                    {
                        "action": "slot_open",
                        "main_repo": str(repo_a),
                        "branch": "feat/live-a",
                        "slot": "shared-slot",
                        "verify": f'"{sys.executable}" -m unittest discover -s . -p "test_*.py" -q',
                    },
                )
                self.assertEqual(rc_open_a, 0, out_open_a)
                self.assertTrue(sup._is_slot_lock_held(st_root / "shared-slot"))

                # 2. Attempting to open SAME `shared-slot` for `repo_b` MUST fail with `SLOT_REPO_MISMATCH`!
                rc_open_b, out_open_b = sup.execute_supervisor_payload(
                    "sup_0002",
                    {
                        "action": "slot_open",
                        "main_repo": str(repo_b),
                        "branch": "feat/live-a",
                        "slot": "shared-slot",
                    },
                )
                self.assertEqual(rc_open_b, 1)
                self.assertIn("SLOT_REPO_MISMATCH", out_open_b)

                # 3. Attempting to open SAME `shared-slot` on `repo_a` with a DIFFERENT branch MUST fail with `SLOT_BRANCH_MISMATCH`!
                rc_open_br, out_open_br = sup.execute_supervisor_payload(
                    "sup_0003",
                    {
                        "action": "slot_open",
                        "main_repo": str(repo_a),
                        "branch": "feat/other-branch",
                        "slot": "shared-slot",
                    },
                )
                self.assertEqual(rc_open_br, 1)
                self.assertIn("SLOT_BRANCH_MISMATCH", out_open_br)

                # 4. Idempotent `slot_open` on same repo + same branch succeeds cleanly
                rc_idem, _ = sup.execute_supervisor_payload(
                    "sup_0004",
                    {
                        "action": "slot_open",
                        "main_repo": str(repo_a),
                        "branch": "feat/live-a",
                        "slot": "shared-slot",
                        "verify": f'"{sys.executable}" -m unittest discover -s . -p "test_*.py" -q',
                    },
                )
                self.assertEqual(rc_idem, 0)

                # 5. Live `slot_dispatch` routes cleanly via mailbox with zero lock collision
                rc_ver, out_ver = sup.execute_supervisor_payload(
                    "sup_0005",
                    {"action": "slot_dispatch", "slot": "shared-slot", "slot_payload": {"action": "verify", "recipe_id": "full"}},
                )
                self.assertEqual(rc_ver, 0, out_ver)
                self.assertIn("status=PASS", out_ver)

                rc_close, _ = sup.execute_supervisor_payload("sup_0006", {"action": "slot_close", "slot": "shared-slot"})
                self.assertEqual(rc_close, 0)
                self.assertFalse(sup._is_slot_lock_held(st_root / "shared-slot"))

                # 6. `standard` policy mode (`allow_dynamic_slot_recipes=false`) restricts custom recipes while allowing presets
                atomic_write_json(
                    sup.policy_path,
                    {
                        "policy_schema_version": 2,
                        "policy_mode": "standard",
                        "allowed_tools": ["gh", "git", "rg"],
                        "allow_dynamic_slot_recipes": False,
                    },
                )
                rc_dyn, out_dyn = sup.execute_supervisor_payload(
                    "sup_0007",
                    {
                        "action": "slot_open",
                        "main_repo": str(repo_b),
                        "branch": "feat/std",
                        "slot": "std-slot",
                        "verify": "custom_runner --arbitrary",
                        "spawn_daemon": False,
                    },
                )
                self.assertEqual(rc_dyn, 1)
                self.assertIn("POLICY_DENIED", out_dyn)

                rc_preset, _ = sup.execute_supervisor_payload(
                    "sup_0008",
                    {
                        "action": "slot_open",
                        "main_repo": str(repo_b),
                        "branch": "feat/std",
                        "slot": "std-slot",
                        "verify": "python3 -m unittest discover -s .",
                        "spawn_daemon": False,
                    },
                )
                self.assertEqual(rc_preset, 0)
            finally:
                sup.close()


if __name__ == "__main__":
    unittest.main()
