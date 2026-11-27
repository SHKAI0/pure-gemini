from __future__ import annotations

import json
import os
import pathlib
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ag_v4_lib.activity import activation_journal, maintenance_guard, operation_lease
from ag_v4_lib.desktop_service import DesktopService
from ag_v4_lib.desktop_state import DesktopPaths, record_client_event
from ag_v4_lib.platform_compat import lock_file


class TestDesktopStatus(unittest.TestCase):
    def test_status_does_not_create_files_or_claim_gemini_connected(self):
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td).resolve()
            service = DesktopService(DesktopPaths(home), gemini_app=home / 'Gemini.app')
            before = list(home.rglob('*'))
            with mock.patch.object(service, '_launch_info', return_value={'loaded': False, 'pid': None}):
                result = service.status()
            self.assertEqual(list(home.rglob('*')), before)
            self.assertEqual(result['gemini']['state'], 'missing')
            self.assertEqual(result['connection']['state'], 'not-verified')
            self.assertEqual(result['service']['state'], 'not-installed')

    def test_installed_gemini_version_is_not_connection_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td).resolve()
            app = home / 'Gemini.app'
            (app / 'Contents').mkdir(parents=True)
            (app / 'Contents/Info.plist').write_bytes(plistlib.dumps({
                'CFBundleIdentifier': 'com.google.GeminiMacOS',
                'CFBundleShortVersionString': '1.147.6.1557',
            }))
            service = DesktopService(DesktopPaths(home), gemini_app=app)
            with mock.patch.object(service, '_launch_info', return_value={'loaded': False, 'pid': None}):
                result = service.status()
            self.assertEqual(result['gemini']['version'], '1.147.6.1557')
            self.assertEqual(result['connection']['state'], 'not-verified')

    def test_client_activity_keeps_metadata_only_and_remains_self_reported(self):
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td).resolve()
            paths = DesktopPaths(home)
            record_client_event(paths.state_root, {'name': 'Gemini', 'version': '1.2', 'private': 'NEVER_RECORD'},
                                '2025-06-18', 'pg_slot_list', 0)
            raw = (paths.state_root / '_desktop/client_activity.json').read_text()
            self.assertNotIn('NEVER_RECORD', raw)
            data = json.loads(raw)
            self.assertEqual(data['client_name'], 'Gemini')
            service = DesktopService(paths, gemini_app=home / 'missing.app')
            with mock.patch.object(service, '_launch_info', return_value={'loaded': False, 'pid': None}):
                self.assertEqual(service.status()['connection']['state'], 'client-observed')

    def test_missing_update_feed_is_explicit_not_up_to_date(self):
        with tempfile.TemporaryDirectory() as td:
            service = DesktopService(DesktopPaths(pathlib.Path(td).resolve()))
            with mock.patch('ag_v4_lib.desktop_service.fetch_release_candidates', side_effect=OSError('private feed unavailable')):
                result = service.check_updates()
            self.assertFalse(result['ok'])
            self.assertEqual(result['update']['state'], 'unavailable')

    def test_unknown_operation_cannot_execute_shell(self):
        with tempfile.TemporaryDirectory() as td:
            service = DesktopService(DesktopPaths(pathlib.Path(td).resolve()))
            result = service.dispatch('host_exec')
            self.assertFalse(result['ok'])
            self.assertIn('UNKNOWN_OPERATION', result['message'])

    def test_cached_update_is_invalidated_when_gemini_changes(self):
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td).resolve()
            app = home / 'Gemini.app'
            (app / 'Contents').mkdir(parents=True)
            info = app / 'Contents/Info.plist'
            data = {'CFBundleIdentifier': 'com.google.GeminiMacOS', 'CFBundleShortVersionString': '1.1.1'}
            info.write_bytes(plistlib.dumps(data))
            service = DesktopService(DesktopPaths(home), gemini_app=app)
            with mock.patch('ag_v4_lib.desktop_service.fetch_release_candidates', return_value=[]):
                self.assertEqual(service.check_updates()['update']['state'], 'no_compatible_release')
            info.write_bytes(plistlib.dumps(dict(data, CFBundleShortVersionString='1.2.0')))
            with mock.patch.object(service, '_launch_info', return_value={'loaded': False, 'pid': None}):
                self.assertEqual(service.status()['update']['state'], 'unknown')

    def test_plist_uses_managed_absolute_runtime_and_preserves_policy(self):
        with tempfile.TemporaryDirectory() as td:
            paths = DesktopPaths(pathlib.Path(td).resolve())
            service = DesktopService(paths)
            plist = service.supervisor_plist()
            self.assertEqual(plist['Label'], 'com.puregemini.supervisor')
            self.assertTrue(pathlib.Path(plist['ProgramArguments'][0]).is_absolute())
            self.assertIn('/current/Contents/Resources/', pathlib.Path(plist['ProgramArguments'][0]).as_posix())
            self.assertNotIn('--policy', plist['ProgramArguments'])
            self.assertTrue(plist['KeepAlive'])


@unittest.skipUnless(sys.platform == 'darwin', 'macOS LaunchAgent lifecycle')
class TestDesktopLifecycle(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = pathlib.Path(directory.name).resolve()
        self.paths = DesktopPaths(home)
        self.app = home / 'fixture/PureGemini.app'
        self.bundle(self.app, '4.4.0')
        self.service = DesktopService(self.paths, source_app=self.app)
        self.jobs = {}
        self.commands = []
        self.process_version = None
        self.hold = None
        self.legacy_bootout_pid = None
        self.addCleanup(self.stop_hold)
        for name, replacement in (('_launch_info', self.launch_info), ('_lock', self.lock),
                                  ('_launchctl', self.launchctl), ('_call_live', self.call_live)):
            patcher = mock.patch.object(self.service, name, side_effect=replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def bundle(self, path, version):
        contents = path / 'Contents'
        contents.mkdir(parents=True)
        (contents / 'Info.plist').write_bytes(plistlib.dumps({
            'CFBundleIdentifier': 'local.puregemini.companion', 'CFBundleShortVersionString': version,
        }))
        files = ['MacOS/PureGemini', 'Resources/runtime/python/bin/python3']
        files.extend('Resources/runtime/app/' + name for name in ('pure_gemini_desktop.py', 'pure_gemini_v4.py',
                                                                  'pure_gemini_supervisor.py', 'pure_gemini_mcp.py'))
        for relative in files:
            item = contents / relative
            item.parent.mkdir(parents=True, exist_ok=True)
            item.write_text('fixture\n', encoding='utf-8')
            item.chmod(0o755)

    def launch_info(self, label='com.puregemini.supervisor'):
        return self.jobs.get(label, dict(loaded=False, pid=None))

    def lock(self):
        pid = self.launch_info().get('pid')
        if pid is None or self.process_version is None:
            return None
        return {'pid': pid, 'version': self.process_version, 'maintenance_protocol': 1 if self.process_version != '4.3.0' else None}

    def launchctl(self, action, target, *extra, timeout=3):
        self.commands.append((action, target, *extra))
        if action == 'bootstrap':
            path = pathlib.Path(extra[0])
            metadata = plistlib.loads(path.read_bytes())
            label = metadata['Label']
            argv = metadata['ProgramArguments']
            self.jobs[label] = dict(loaded=True, pid=1234, path=str(path), arguments=argv, program=argv[0])
            if label == 'com.puregemini.supervisor':
                self.process_version = (plistlib.loads((self.paths.current / 'Contents/Info.plist').read_bytes())
                                        ['CFBundleShortVersionString']) if self.paths.current.is_symlink() else '4.3.0'
        elif action == 'bootout':
            label = target.rsplit('/', 1)[1]
            if label == 'com.puregemini.supervisor' and self.hold is not None:
                self.legacy_bootout_pid = self.launch_info().get('pid')
                self.assertEqual(self.legacy_bootout_pid, self.hold.pid)
                self.stop_hold()
            self.jobs.pop(label, None)
        return 0, ''

    def stop_hold(self):
        if self.hold is not None:
            if self.hold.poll() is None:
                self.hold.terminate()
                self.hold.wait(timeout=2)
            self.hold = None

    def legacy_job(self):
        entrypoint = self.paths.home / 'pure_gemini_supervisor.py'
        entrypoint.write_text('# Legacy supervisor fixture\n', encoding='utf-8')
        argv = ['/old/python', str(entrypoint), 'watch']
        self.paths.plist.parent.mkdir(parents=True)
        original = plistlib.dumps({'Label': 'com.puregemini.supervisor', 'ProgramArguments': argv})
        self.paths.plist.write_bytes(original)
        self.jobs['com.puregemini.supervisor'] = dict(loaded=True, pid=1234, path=str(self.paths.plist),
                                                     program=argv[0], arguments=argv)
        self.process_version = '4.3.0'
        return original

    def call_live(self, action, timeout):
        if action == 'slot_list':
            return 0, '{"active_daemons": []}'
        if action == 'reload':
            old = self.launch_info()
            self.hold = subprocess.Popen([sys.executable, *old['arguments'][1:]],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.jobs['com.puregemini.supervisor'] = dict(old, pid=self.hold.pid)
            self.process_version = None
            return 0, 'SUPERVISOR_RELOADING'
        return 0, json.dumps(self.lock())

    def test_install_pause_resume_and_uninstall_keep_data(self):
        data = self.paths.state_root / 'keep.json'
        data.parent.mkdir()
        data.write_text('local', encoding='utf-8')
        installed = self.service.dispatch('install')
        self.assertTrue(installed['ok'], installed)
        self.assertTrue(self.paths.current.is_symlink())
        self.assertTrue(self.service.app_link.is_symlink())
        self.assertIn('runpy.run_path', (self.paths.home / 'pure_gemini_v4.py').read_text(encoding='utf-8'))
        self.assertTrue(self.service.dispatch('pause')['ok'])
        self.assertTrue(self.service.dispatch('resume')['ok'])
        uninstalled = self.service.dispatch('uninstall')
        self.assertTrue(uninstalled['ok'], uninstalled)
        self.assertFalse(self.paths.plist.exists())
        self.assertFalse(self.paths.companion_plist.exists())
        saved = pathlib.Path(uninstalled['backup_path']) / self.paths.plist.relative_to(self.paths.home)
        self.assertTrue(saved.is_file())
        self.assertTrue(self.paths.current.is_symlink())
        self.assertEqual(data.read_text(encoding='utf-8'), 'local')

    def test_installed_folder_client_is_backed_up_and_old_bundle_rollback_disables_it(self):
        self.assertTrue(self.service.dispatch('install')['ok'])
        public = self.paths.ws_root / '_supervisor/ctl/bin/pure_gemini_client.py'
        self.assertTrue(public.is_file(), 'old bundle must install a non-submitting stub')
        old_stub = public.read_bytes()
        candidate = self.paths.home / 'native-release/PureGemini.app'
        self.bundle(candidate, '4.4.2')
        client = candidate / 'Contents/Resources/runtime/app/pure_gemini_client.py'
        client.write_text("CLIENT_VERSION = '2'\nPROTOCOL_VERSION = 'folder-receipt-v2'\n")
        result = self.service._activate(candidate)
        self.assertTrue(result['ok'], result)
        self.assertEqual(public.read_bytes(), client.read_bytes())
        saved = pathlib.Path(result['backup_path']) / public.relative_to(self.paths.home)
        self.assertEqual(saved.read_bytes(), old_stub)
        self.assertTrue(self.service.dispatch('rollback')['ok'])
        self.assertEqual(public.read_bytes(), old_stub)
        completed = subprocess.run([sys.executable, '-I', '-B', str(public), 'call'],
                                   input='{"request_id":"must_not_submit","action":"slot_open"}',
                                   text=True, capture_output=True, timeout=2)
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(json.loads(completed.stdout)['state'], 'client_unavailable')
        self.assertFalse((public.parent.parent / 'requests/req_must_not_submit.json').exists())

    def test_failed_first_install_restores_existing_folder_client(self):
        public = self.paths.ws_root / '_supervisor/ctl/bin/pure_gemini_client.py'
        public.parent.mkdir(parents=True)
        public.write_text('# original user file\n')
        bundled = self.app / 'Contents/Resources/runtime/app/pure_gemini_client.py'
        bundled.write_text("CLIENT_VERSION = '2'\nPROTOCOL_VERSION = 'folder-receipt-v2'\n")
        with mock.patch.object(self.service, '_ensure_live', return_value=False):
            result = self.service.dispatch('install')
        self.assertFalse(result['ok'])
        self.assertTrue(result['activation']['rolled_back'], result)
        self.assertEqual(public.read_text(), '# original user file\n')

    def test_recover_managed_update_restores_old_client_before_bootstrap(self):
        class Interrupted(BaseException):
            pass
        self.assertTrue(self.service.dispatch('install')['ok'])
        public = self.paths.ws_root / '_supervisor/ctl/bin/pure_gemini_client.py'
        self.assertTrue(public.is_file())
        original = public.read_bytes()
        candidate = self.paths.home / 'native-interrupted/PureGemini.app'
        self.bundle(candidate, '4.4.2')
        client = candidate / 'Contents/Resources/runtime/app/pure_gemini_client.py'
        client.write_text("CLIENT_VERSION = '2'\nPROTOCOL_VERSION = 'folder-receipt-v2'\n")
        with mock.patch.object(self.service, '_ensure_live', side_effect=Interrupted):
            with self.assertRaises(Interrupted):
                self.service._activate(candidate)
        self.assertEqual(public.read_bytes(), client.read_bytes())
        result = self.service.dispatch('repair')
        self.assertTrue(result['ok'], result)
        self.assertEqual(public.read_bytes(), original)

    def test_first_install_crash_recovers_original_public_client(self):
        class Interrupted(BaseException):
            pass
        public = self.paths.ws_root / '_supervisor/ctl/bin/pure_gemini_client.py'
        public.parent.mkdir(parents=True)
        public.write_text('# original\n')
        client = self.app / 'Contents/Resources/runtime/app/pure_gemini_client.py'
        client.write_text("CLIENT_VERSION = '2'\nPROTOCOL_VERSION = 'folder-receipt-v2'\n")
        with mock.patch.object(self.service, '_ensure_live', side_effect=Interrupted):
            with self.assertRaises(Interrupted):
                self.service.dispatch('install')
        self.assertEqual(public.read_bytes(), client.read_bytes())
        with maintenance_guard(self.paths.state_root):
            self.service._recover_pending()
        self.assertEqual(public.read_text(), '# original\n')
        self.assertFalse(self.paths.current.exists())

    def test_failed_first_activation_restores_legacy_job_and_files(self):
        original = self.legacy_job()
        wrapper = self.paths.home / 'pure_gemini_mcp.py'
        wrapper.write_text('legacy shim', encoding='utf-8')
        with mock.patch.object(self.service, '_ensure_live', return_value=False):
            result = self.service.dispatch('install')
        self.assertFalse(result['ok'])
        self.assertTrue(result['activation']['rolled_back'])
        self.assertTrue(self.launch_info()['loaded'])
        self.assertEqual(self.process_version, '4.3.0')
        self.assertEqual(self.paths.plist.read_bytes(), original)
        self.assertEqual(wrapper.read_text(encoding='utf-8'), 'legacy shim')
        self.assertEqual((self.paths.home / 'pure_gemini_supervisor.py').read_text(encoding='utf-8'), '# Legacy supervisor fixture\n')
        self.assertNotEqual(self.legacy_bootout_pid, 1234)
        self.assertIsNotNone(self.legacy_bootout_pid)
        self.assertFalse(os.path.lexists(self.paths.current))
        self.assertFalse(os.path.lexists(self.service.app_link))

    def test_legacy_reload_failure_restores_entrypoint_without_stopping_original_process(self):
        self.legacy_job()
        entrypoint = self.paths.home / 'pure_gemini_supervisor.py'
        original = entrypoint.read_bytes()

        def refuse_reload(action, timeout):
            return (1, 'Reload did not complete') if action == 'reload' else self.call_live(action, timeout)

        with mock.patch.object(self.service, '_call_live', side_effect=refuse_reload):
            result = self.service.dispatch('install')
        self.assertFalse(result['ok'])
        self.assertEqual(entrypoint.read_bytes(), original)
        self.assertEqual(self.launch_info()['pid'], 1234)
        self.assertNotIn('bootout', [command[0] for command in self.commands])

    def test_crash_recovery_restores_original_files_even_with_late_queue(self):
        class Interrupted(BaseException):
            pass

        original = self.legacy_job()
        wrapper = self.paths.home / 'pure_gemini_mcp.py'
        wrapper.write_text('legacy shim', encoding='utf-8')
        with mock.patch.object(self.service, '_ensure_live', side_effect=Interrupted):
            with self.assertRaises(Interrupted):
                self.service.dispatch('install')
        self.assertTrue(self.paths.current.is_symlink())
        self.assertNotEqual(self.paths.plist.read_bytes(), original)
        queue = self.paths.ws_root / '_supervisor/ctl/requests'
        queue.mkdir(parents=True)
        (queue / 'req_late.json').write_text('{}', encoding='utf-8')
        blocked = self.service.dispatch('repair')
        self.assertFalse(blocked['ok'])
        self.assertIn('待处理', blocked['message'])
        self.assertTrue((queue / 'req_late.json').is_file())
        self.assertTrue(self.launch_info()['loaded'])
        self.assertEqual(self.process_version, '4.3.0')
        self.assertEqual(self.paths.plist.read_bytes(), original)
        self.assertEqual(wrapper.read_text(encoding='utf-8'), 'legacy shim')
        self.assertFalse(os.path.lexists(self.paths.current))
        self.assertFalse((self.paths.support / 'desktop-first-install-v1.json').exists())

    def test_repair_recovers_interrupted_managed_update_before_expecting_idle_queue(self):
        class Interrupted(BaseException):
            pass

        self.assertTrue(self.service.dispatch('install')['ok'])
        candidate = self.paths.home / 'next-release/PureGemini.app'
        self.bundle(candidate, '4.5.0')
        with mock.patch.object(self.service, '_ensure_live', side_effect=Interrupted):
            with self.assertRaises(Interrupted):
                self.service._activate(candidate)
        self.assertEqual(self.process_version, '4.5.0')
        journal = activation_journal(self.paths.state_root)
        self.assertTrue(journal.exists())
        queue = self.paths.ws_root / '_supervisor/ctl/requests'
        queue.mkdir(parents=True)
        late_request = queue / 'req_late.json'
        late_request.write_text('{}', encoding='utf-8')
        result = self.service.dispatch('repair')
        self.assertFalse(result['ok'])
        self.assertIn('待处理', result['message'])
        self.assertEqual(self.paths.current.resolve().parent.name, '4.4.0')
        self.assertEqual(self.process_version, '4.4.0')
        self.assertTrue(late_request.is_file())
        self.assertFalse(journal.exists())

    def test_busy_admission_prevents_lifecycle_commands(self):
        with operation_lease(self.paths.state_root, 'fixture-work'):
            result = self.service.dispatch('install')
        self.assertFalse(result['ok'])
        self.assertEqual(self.commands, [])

    def test_mismatched_process_cannot_be_stopped(self):
        self.jobs['com.puregemini.supervisor'] = dict(loaded=True, pid=1234, path=str(self.paths.plist))
        with mock.patch.object(self.service, '_lock', return_value={'pid': 4321, 'maintenance_protocol': 1}):
            result = self.service.dispatch('pause')
        self.assertFalse(result['ok'])
        self.assertNotIn('bootout', [command[0] for command in self.commands])

    def test_slot_queue_prevents_installation(self):
        slot = self.paths.ws_root / 'queued-slot'
        (slot / 'worktree').mkdir(parents=True)
        queue = slot / 'ctl/requests'
        queue.mkdir(parents=True)
        (queue / 'req_pending.json').write_text('{}', encoding='utf-8')
        result = self.service.dispatch('install')
        self.assertFalse(result['ok'])
        self.assertEqual(self.commands, [])

    @unittest.skipIf(os.name == 'nt', 'POSIX lock ownership fixture')
    def test_independent_legacy_runner_lock_prevents_migration(self):
        state = self.paths.state_root / 'independent-slot'
        state.mkdir(parents=True)
        self.jobs['com.puregemini.supervisor'] = dict(loaded=True, pid=1234, path=str(self.paths.plist))
        self.process_version = '4.3.0'
        with (state / 'runner.lock').open('w+', encoding='utf-8') as handle:
            json.dump({'pid': os.getpid()}, handle)
            handle.flush()
            lock_file(handle)
            result = self.service.dispatch('install')
        self.assertFalse(result['ok'])
        self.assertEqual(self.commands, [])


if __name__ == '__main__':
    unittest.main()
