from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from ag_v4_lib.activity import maintenance_guard
from ag_v4_lib.desktop_state import DesktopPaths
from ag_v4_lib.mcp_server import HarnessBridge
from ag_v4_lib.supervisor import GlobalSupervisor


class TestProjectEntry(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('ag_v4_lib.project_entry'),
                             'The project-entry backend is not implemented')
        from ag_v4_lib.project_entry import ProjectEntry
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.paths = DesktopPaths(self.root / 'home')
        self.repo = self.root / '项目 with spaces'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('config', 'user.name', 'Fixture')
        (self.repo / 'hello.txt').write_text('committed\n')
        self.git('add', 'hello.txt')
        self.git('commit', '-q', '-m', 'initial')
        self.entry = ProjectEntry(self.paths)
        self._live_stops = {}

    def git(self, *args, repo=None):
        result = subprocess.run(['git', *args], cwd=repo or self.repo,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr[-1500:])
        return result.stdout.strip()

    def live(self):
        supervisor = GlobalSupervisor(self.paths.ws_root, self.paths.state_root, quiet=True)
        stop = threading.Event()
        def poll():
            while not stop.is_set():
                supervisor.poll_once()
                stop.wait(.01)
        thread = threading.Thread(target=poll, daemon=True)
        thread.start()
        closed = False
        def cleanup():
            nonlocal closed
            if closed:
                return
            stop.set()
            thread.join(10)
            self.assertFalse(thread.is_alive(), 'The supervisor fixture must stop polling before closing')
            supervisor.close()
            closed = True
        self._live_stops[supervisor] = cleanup
        self.addCleanup(cleanup)
        return supervisor

    def stop_live(self, supervisor):
        self._live_stops[supervisor]()
        self.assertFalse(supervisor.slot_procs)
        self.assertFalse(GlobalSupervisor.is_supervisor_lock_held(self.paths.state_root))

    def test_inspect_is_read_only_and_reports_committed_head_and_dirty(self):
        (self.repo / 'hello.txt').write_text('uncommitted\n')
        result = self.entry.inspect(self.repo)
        self.assertTrue(result['ok'], result)
        project = result['project']
        self.assertEqual(project['base_commit'], self.git('rev-parse', 'HEAD'))
        self.assertEqual(project['base_branch'], 'main')
        self.assertTrue(project['dirty'])
        self.assertFalse(project['exists'])
        self.assertFalse(self.paths.home.exists())
        self.assertEqual(self.entry.inspect(self.repo)['project']['slot'], project['slot'])

    def test_invalid_relative_nested_unborn_and_symlink_repositories_rejected(self):
        nested = self.repo / 'nested'
        nested.mkdir()
        unborn = self.root / 'unborn'
        unborn.mkdir()
        self.git('init', '-q', repo=unborn)
        link = self.root / 'linked'
        link.symlink_to(self.repo, target_is_directory=True)
        for candidate in [Path('relative'), nested, unborn, link, self.root / 'missing']:
            with self.subTest(candidate=str(candidate)):
                self.assertFalse(self.entry.inspect(candidate)['ok'])
        self.assertFalse(self.paths.home.exists())

    def test_open_offline_does_not_create_slot_or_branch(self):
        project = self.entry.inspect(self.repo)['project']
        result = self.entry.open(self.repo)
        self.assertFalse(result['ok'])
        self.assertIn('后台', result['message'])
        self.assertFalse(Path(project['worktree']).exists())
        self.assertEqual(self.git('branch', '--format=%(refname:short)'), 'main')

    def test_live_create_from_head_and_reuse_preserves_dirty_tree_and_configuration(self):
        self.live()
        (self.repo / 'hello.txt').write_text('source uncommitted\n')
        result = self.entry.open(self.repo)
        self.assertTrue(result['ok'], result)
        self.assertFalse(result['reused'])
        self.assertFalse(result['verification_configured'])
        project = result['project']
        tree = Path(project['worktree'])
        self.assertEqual((tree / 'hello.txt').read_text(), 'committed\n')
        self.assertEqual((self.repo / 'hello.txt').read_text(), 'source uncommitted\n')
        self.assertEqual(self.git('rev-parse', 'HEAD', repo=tree), project['base_commit'])
        self.assertNotEqual(self.git('branch', '--show-current', repo=tree), 'main')
        (tree / 'hello.txt').write_text('work in progress\n')
        config_path = self.paths.state_root / project['slot'] / 'slot_config.json'
        config = json.loads(config_path.read_text())
        config['verify_cmd'] = 'python3 -m unittest'
        config_path.write_text(json.dumps(config))
        original = config_path.read_bytes()
        again = self.entry.open(self.repo)
        self.assertTrue(again['ok'], again)
        self.assertTrue(again['reused'])
        self.assertTrue(again['verification_configured'])
        self.assertEqual(config_path.read_bytes(), original)
        self.assertEqual((tree / 'hello.txt').read_text(), 'work in progress\n')
        self.assertIn(str(tree), again['details'])
        self.assertIn(str(tree.parent / 'ctl/HANDOFF.md'), again['details'])

    def test_preexisting_independent_branch_is_not_adopted(self):
        self.live()
        project = self.entry.inspect(self.repo)['project']
        self.git('branch', 'pure-gemini/' + project['slot'])
        result = self.entry.open(self.repo)
        self.assertFalse(result['ok'], result)
        self.assertFalse(Path(project['worktree']).exists())

    def test_slot_collision_and_external_links_do_not_modify_target(self):
        self.live()
        project = self.entry.inspect(self.repo)['project']
        state = self.paths.state_root / project['slot']
        state.mkdir()
        binding = state / 'binding.json'
        binding.write_text(json.dumps({'main_repo': str(self.root / 'other')}))
        before = binding.read_bytes()
        self.assertFalse(self.entry.open(self.repo)['ok'])
        self.assertEqual(binding.read_bytes(), before)
        binding.unlink()
        state.rmdir()
        destination = self.root / 'external'
        destination.mkdir()
        (self.paths.ws_root / project['slot']).symlink_to(destination, target_is_directory=True)
        self.assertFalse(self.entry.open(self.repo)['ok'])
        self.assertEqual(list(destination.iterdir()), [])

    def test_timeout_does_not_resubmit_when_creation_cannot_be_verified(self):
        self.live()
        real = HarnessBridge.call_supervisor
        calls = []
        def timeout(bridge, payload, timeout=240):
            calls.append(payload['action'])
            if payload['action'] == 'slot_open':
                return 124, 'SUPERVISOR_DISPATCH_TIMEOUT'
            return real(bridge, payload, timeout)
        with mock.patch.object(HarnessBridge, 'call_supervisor', timeout):
            first = self.entry.open(self.repo)
            second = self.entry.open(self.repo)
        self.assertFalse(first['ok'])
        self.assertFalse(second['ok'])
        self.assertEqual(calls.count('slot_open'), 1)
        self.assertIn('未确认', second['message'])

    def test_ref_lock_failure_keeps_root_cause_and_record_when_reopened(self):
        self.live()
        project = self.entry.inspect(self.repo)['project']
        lock = self.repo / '.git/refs/heads/pure-gemini' / (project['slot'] + '.lock')
        lock.parent.mkdir()
        lock.write_text('held by fixture\n')
        original = (self.repo / 'hello.txt').read_bytes()
        first = self.entry.open(self.repo)
        self.assertFalse(first['ok'])
        self.assertEqual(lock.read_text(), 'held by fixture\n')
        diagnostic = self.paths.state_root / '_desktop/project-entry' / (project['slot'] + '.bridge.json')
        for expected in ('.lock', 'File exists', str(diagnostic)):
            self.assertIn(expected, first['message'])
        saved = json.loads(diagnostic.read_text())
        saved_bytes = diagnostic.read_bytes()
        self.assertNotEqual(saved['rc'], 0)
        self.assertIn('File exists', saved['body'])
        self.assertTrue(Path(saved['intent_path']).is_file())
        lock.unlink()  # Only the fixture removes its own artificial lock.
        second = self.entry.open(self.repo)
        inspected = self.entry.inspect(self.repo)
        for result in (second, inspected):
            self.assertFalse(result['ok'])
            for expected in ('.lock', 'File exists', str(diagnostic), '人工'):
                self.assertIn(expected, result['message'])
        self.assertEqual(diagnostic.read_bytes(), saved_bytes)
        self.assertEqual(self.git('rev-parse', 'HEAD'), project['base_commit'])
        self.assertEqual(self.git('branch', '--show-current'), 'main')
        self.assertEqual((self.repo / 'hello.txt').read_bytes(), original)
        self.assertFalse(Path(project['worktree']).exists())

    def test_uncertain_bridge_diagnostic_is_bounded_redacted_and_correlated(self):
        self.live()
        secret = 'ghp_1234567890abcdefghij1234567890'
        real = HarnessBridge.call_supervisor
        def timeout(bridge, payload, timeout=240):
            if payload['action'] == 'slot_open':
                return 124, 'SUPERVISOR_DISPATCH_TIMEOUT bridge_123456abcdef ' + secret + ' ' + 'x' * 40000
            return real(bridge, payload, timeout)
        with mock.patch.object(HarnessBridge, 'call_supervisor', timeout):
            result = self.entry.open(self.repo)
        diagnostic = Path(result['diagnostic_path'])
        saved = json.loads(diagnostic.read_text())
        self.assertEqual(saved['request_id'], 'bridge_123456abcdef')
        self.assertEqual(saved['rc'], 124)
        self.assertLessEqual(len(saved['body'].encode()), 8192)
        self.assertNotIn(secret, diagnostic.read_text())
        self.assertNotIn(secret, result['message'])
        self.assertLess(len(json.dumps(result).encode()), 32 * 1024)

    def test_late_success_is_verified_and_reused_without_resetting_configuration(self):
        self.live()
        real = HarnessBridge.call_supervisor
        def lost_receipt(bridge, payload, timeout=240):
            result = real(bridge, payload, timeout)
            return (124, 'SUPERVISOR_DISPATCH_TIMEOUT') if payload['action'] == 'slot_open' else result
        with mock.patch.object(HarnessBridge, 'call_supervisor', lost_receipt):
            first = self.entry.open(self.repo)
        self.assertFalse(first['ok'])
        second = self.entry.open(self.repo)
        self.assertTrue(second['ok'], second)
        self.assertTrue(second['reused'])

    def test_unconfirmed_creation_with_different_head_is_not_claimed_success(self):
        supervisor = self.live()
        real = HarnessBridge.call_supervisor
        def lost_receipt(bridge, payload, timeout=240):
            result = real(bridge, payload, timeout)
            return (124, 'SUPERVISOR_DISPATCH_TIMEOUT') if payload['action'] == 'slot_open' else result
        with mock.patch.object(HarnessBridge, 'call_supervisor', lost_receipt):
            first = self.entry.open(self.repo)
        tree = Path(first['project']['worktree'])
        # An idle supervisor also refreshes task summaries with git status.
        # Stopping only the slot daemon leaves that second Git index writer.
        # Quiesce the entire fixture before simulating an external commit, then
        # restart it to validate the still-unconfirmed persisted creation.
        self.stop_live(supervisor)
        index_lock = Path(self.git('rev-parse', '--git-path', 'index.lock', repo=tree))
        self.assertFalse((tree / index_lock).exists(), 'Fixture shutdown left a Git index lock')
        (tree / 'hello.txt').write_text('different unconfirmed commit\n')
        self.git('add', 'hello.txt', repo=tree)
        self.git('commit', '-q', '-m', 'different', repo=tree)
        self.live()
        second = self.entry.open(self.repo)
        self.assertFalse(second['ok'], second)
        self.assertIn('未确认', second['message'])

    def test_existing_verified_slot_can_be_reused_after_hook_and_include_added(self):
        self.live()
        first = self.entry.open(self.repo)
        self.assertTrue(first['ok'], first)
        hook = self.repo / '.git/hooks/post-checkout'
        marker = self.root / 'hook-ran'
        hook.write_text('#!/bin/sh\ntouch "' + str(marker) + '"\n')
        hook.chmod(0o755)
        self.git('config', 'includeIf.onbranch:pure-gemini/**.path', str(self.root / 'optional.conf'))
        again = self.entry.open(self.repo)
        self.assertTrue(again['ok'], again)
        self.assertTrue(again['reused'])
        self.assertFalse(marker.exists())

    def test_maintenance_blocks_creation(self):
        self.live()
        project = self.entry.inspect(self.repo)['project']
        with maintenance_guard(self.paths.state_root):
            result = self.entry.open(self.repo)
        self.assertFalse(result['ok'])
        self.assertFalse(Path(project['worktree']).exists())

    def test_repository_checkout_hook_is_never_run(self):
        self.live()
        marker = self.root / 'hook-ran'
        hook = self.repo / '.git/hooks/post-checkout'
        hook.write_text('#!/bin/sh\ntouch "' + str(marker) + '"\n')
        hook.chmod(0o755)
        result = self.entry.open(self.repo)
        self.assertFalse(result['ok'])
        self.assertFalse(marker.exists())

    def test_repository_post_index_change_hook_is_never_run(self):
        self.live()
        marker = self.root / 'index-hook-ran'
        hook = self.repo / '.git/hooks/post-index-change'
        hook.write_text('#!/bin/sh\ntouch "' + str(marker) + '"\n')
        hook.chmod(0o755)
        result = self.entry.open(self.repo)
        self.assertFalse(marker.exists(), 'Creating the worktree must not run index hooks')
        self.assertFalse(result['ok'])

    def test_repository_reference_transaction_hook_is_never_run(self):
        self.live()
        marker = self.root / 'reference-hook-ran'
        hook = self.repo / '.git/hooks/reference-transaction'
        hook.write_text('#!/bin/sh\ntouch "' + str(marker) + '"\n')
        hook.chmod(0o755)
        result = self.entry.open(self.repo)
        self.assertFalse(marker.exists())
        self.assertFalse(result['ok'])

    def test_unrelated_pre_commit_hook_does_not_block_project_entry(self):
        self.live()
        marker = self.root / 'commit-hook-ran'
        hook = self.repo / '.git/hooks/pre-commit'
        hook.write_text('#!/bin/sh\ntouch "' + str(marker) + '"\n')
        hook.chmod(0o755)
        result = self.entry.open(self.repo)
        self.assertTrue(result['ok'], result)
        self.assertFalse(marker.exists())

    def test_repository_checkout_filter_is_never_run(self):
        self.live()
        marker = self.root / 'filter-ran'
        self.git('config', 'filter.fixture.smudge', 'touch "' + str(marker) + '"')
        result = self.entry.open(self.repo)
        self.assertFalse(result['ok'])
        self.assertFalse(marker.exists())

    def test_target_branch_conditional_filter_is_never_executed(self):
        self.live()
        (self.repo / '.gitattributes').write_text('hello.txt filter=fixture\n')
        self.git('add', '.gitattributes')
        self.git('commit', '-q', '-m', 'attributes')
        marker = self.root / 'conditional-filter-ran'
        config = self.root / 'branch-filter.conf'
        self.git('config', '--file', str(config), 'filter.fixture.smudge',
                 'touch ' + shlex.quote(str(marker)) + '; cat')
        self.git('config', 'includeIf.onbranch:pure-gemini/**.path', str(config))
        result = self.entry.open(self.repo)
        self.assertFalse(marker.exists(), 'The target branch conditional config must not execute')
        self.assertFalse(result['ok'])
        self.assertIn('includeIf', result['message'])

    def test_inspect_never_executes_a_clean_filter(self):
        (self.repo / '.gitattributes').write_text('hello.txt filter=fixture\n')
        self.git('add', '.gitattributes')
        self.git('commit', '-q', '-m', 'attributes')
        marker = self.root / 'filter-ran'
        self.git('config', 'filter.fixture.clean', 'touch "' + str(marker) + '"; cat')
        (self.repo / 'hello.txt').write_text('different\n')
        result = self.entry.inspect(self.repo)
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['project']['dirty'])
        self.assertFalse(marker.exists(), 'Read-only inspection must not execute repository filters')


class TestProjectEntryCLI(unittest.TestCase):
    def test_repo_argument_is_only_accepted_for_project_operations(self):
        import pure_gemini_desktop
        with mock.patch('pure_gemini_desktop.DesktopService') as service:
            with mock.patch('builtins.print'):
                try:
                    rc = pure_gemini_desktop.main(['status', '--repo', '/tmp/repo', '--json'])
                except SystemExit:
                    self.fail('The fixed repo argument contract is not implemented')
            self.assertEqual(rc, 1)
            service.assert_not_called()
