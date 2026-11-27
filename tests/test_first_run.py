from __future__ import annotations

import json
import plistlib
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ag_v4_lib.connection_probe import handle_probe
from ag_v4_lib.desktop_service import DesktopService
from ag_v4_lib.desktop_state import DesktopPaths, record_client_event


class TestFirstRun(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = DesktopPaths(Path(temporary.name).resolve())
        installed = self.paths.support / 'releases/4.4.5/PureGemini.app'
        (installed / 'Contents/Resources/runtime/app').mkdir(parents=True)
        (installed / 'Contents/Info.plist').write_bytes(plistlib.dumps({
            'CFBundleIdentifier': 'local.puregemini.companion', 'CFBundleShortVersionString': '4.4.5'}))
        self.paths.current.symlink_to(installed, target_is_directory=True)
        self.source = installed / 'Contents/Resources/runtime/app/pure_gemini_client.py'
        self.source.write_text("CLIENT_VERSION = '2'\nPROTOCOL_VERSION = 'folder-receipt-v2'\n")
        self.public = self.paths.ws_root / '_supervisor/ctl/bin/pure_gemini_client.py'
        self.public.parent.mkdir(parents=True)
        self.public.write_bytes(self.source.read_bytes())
        self.paths.plist.parent.mkdir(parents=True)
        self.paths.plist.write_bytes(plistlib.dumps({'Label': 'com.puregemini.supervisor'}))
        self.app = self.paths.home / 'Gemini.app'
        (self.app / 'Contents').mkdir(parents=True)
        self.write_gemini_version('1.5.0')
        self.service = DesktopService(self.paths, gemini_app=self.app)
        lock = {'pid': 34567, 'version': '4.4.5', 'maintenance_protocol': 1}
        self.launch = self.start_patch(patch.object(self.service, '_launch_info', return_value={
            'loaded': True, 'pid': 34567, 'path': str(self.paths.plist)}))
        self.start_patch(patch.object(self.service, '_lock', return_value=lock))
        self.live = self.start_patch(patch.object(self.service, '_call_live', return_value=(0, json.dumps(lock))))
        self.start_patch(patch('ag_v4_lib.desktop_service.browser_status', return_value={
            'state': 'ready', 'message': 'Managed session ready'}))

    def start_patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def write_gemini_version(self, version):
        (self.app / 'Contents/Info.plist').write_bytes(plistlib.dumps({
            'CFBundleIdentifier': 'com.google.GeminiMacOS', 'CFBundleShortVersionString': version}))

    def setup_result(self):
        reply = self.service.dispatch('setup-status')
        self.assertTrue(reply['ok'], reply)
        setup = reply['setup']
        self.assertEqual(setup['schema_version'], 1)
        self.assertEqual(setup['workspace_path'], str(self.paths.ws_root))
        self.assertEqual(setup['connection']['scope'], 'configured-roundtrip')
        self.assertIn(setup['local']['action'], (None, 'install', 'repair', 'resume', 'doctor'))
        return setup

    def complete_probe(self):
        probe = self.service.connection_test()['probe']
        rc, body = handle_probe({'op': 'respond', 'probe_id': probe['probe_id'], 'challenge': probe['challenge']},
                                self.paths.state_root)
        self.assertEqual(rc, 0, body)
        rc, body = handle_probe({'op': 'confirm', 'probe_id': probe['probe_id'],
                                'response_nonce': json.loads(body)['response_nonce']}, self.paths.state_root)
        self.assertEqual(rc, 0, body)
        return probe

    def test_installed_service_requires_live_health_response(self):
        self.live.return_value = None
        setup = self.setup_result()
        self.assertEqual(setup['stage'], 'local')
        self.assertEqual(setup['local']['state'], 'needs-repair')
        self.assertEqual(setup['local']['action'], 'repair')
        self.assertFalse(setup['can_probe'])

    def test_ready_installation_can_probe_without_claiming_account_or_folder_permission(self):
        setup = self.setup_result()
        self.assertEqual(setup['stage'], 'verify')
        self.assertEqual(setup['local']['state'], 'ready')
        self.assertEqual(setup['gemini']['state'], 'installed')
        self.assertEqual(setup['connection']['state'], 'not-verified')
        self.assertIsNone(setup['connection']['completed_at'])
        self.assertTrue(setup['can_probe'])
        self.assertIn(str(self.paths.ws_root), setup['gemini']['detail'])
        self.assertIn('无法', setup['gemini']['detail'])
        self.assertNotIn('已拒绝', setup['gemini']['detail'])

    def test_uninstalled_and_legacy_services_offer_install(self):
        self.paths.current.unlink()
        setup = self.setup_result()
        self.assertEqual(setup['local']['state'], 'needs-install')
        self.assertEqual(setup['local']['action'], 'install')
        self.assertFalse(setup['can_probe'])
        self.paths.plist.unlink()
        self.launch.return_value = {'loaded': False, 'pid': None}
        setup = self.setup_result()
        self.assertEqual(setup['local']['state'], 'needs-install')
        self.assertEqual(setup['local']['action'], 'install')

    def test_stopped_service_offers_resume_and_unknown_service_offers_doctor(self):
        self.launch.return_value = {'loaded': False, 'pid': None}
        setup = self.setup_result()
        self.assertEqual(setup['local']['state'], 'stopped')
        self.assertEqual(setup['local']['action'], 'resume')
        self.assertFalse(setup['can_probe'])
        self.launch.return_value = {'loaded': None, 'pid': None}
        setup = self.setup_result()
        self.assertEqual(setup['local']['state'], 'unknown')
        self.assertEqual(setup['local']['action'], 'doctor')
        self.assertFalse(setup['can_probe'])

    def test_missing_and_unknown_gemini_do_not_mean_denied_permission(self):
        (self.app / 'Contents/Info.plist').unlink()
        setup = self.setup_result()
        self.assertEqual(setup['stage'], 'connect')
        self.assertEqual(setup['gemini']['state'], 'unknown')
        self.assertFalse(setup['can_probe'])
        (self.app / 'Contents').rmdir()
        self.app.rmdir()
        setup = self.setup_result()
        self.assertEqual(setup['gemini']['state'], 'missing')
        self.assertFalse(setup['can_probe'])
        self.assertNotIn('已拒绝', setup['gemini']['detail'])

    def test_missing_or_modified_folder_client_requires_repair(self):
        self.public.unlink()
        setup = self.setup_result()
        self.assertEqual(setup['local']['state'], 'needs-repair')
        self.assertEqual(setup['local']['action'], 'repair')
        self.assertEqual(setup['connection']['state'], 'client-version-unknown')
        self.assertFalse(setup['can_probe'])
        self.public.write_text('tampered')
        self.assertFalse(self.setup_result()['can_probe'])

    def test_completed_probe_shows_historical_time_and_limited_evidence(self):
        before = time.time()
        self.complete_probe()
        setup = self.setup_result()
        self.assertEqual(setup['stage'], 'verified')
        connection = setup['connection']
        self.assertEqual(connection['state'], 'native-roundtrip-passed')
        self.assertGreaterEqual(connection['completed_at'], before)
        self.assertIn(str(time.localtime(connection['completed_at']).tm_year), connection['detail'])
        self.assertIn('新会话', connection['detail'])
        self.assertIn('网站', connection['detail'])
        self.assertIn('屏幕操作', connection['detail'])

    def test_pending_and_expired_probe_do_not_complete_setup(self):
        probe = self.service.connection_test()['probe']
        setup = self.setup_result()
        self.assertEqual(setup['stage'], 'verify')
        self.assertEqual(setup['connection']['state'], 'awaiting-response')
        rc, body = handle_probe({'op': 'respond', 'probe_id': probe['probe_id'], 'challenge': probe['challenge']},
                                self.paths.state_root)
        self.assertEqual(rc, 0, body)
        self.assertEqual(self.setup_result()['connection']['state'], 'awaiting-confirmation')
        with patch('ag_v4_lib.connection_probe.time.time', return_value=time.time() + 901):
            setup = self.setup_result()
        self.assertEqual(setup['stage'], 'verify')
        self.assertEqual(setup['connection']['state'], 'expired')
        self.assertIsNone(setup['connection']['completed_at'])

    def test_completed_probe_is_retested_after_gemini_version_changes(self):
        self.complete_probe()
        self.write_gemini_version('1.6.0')
        setup = self.setup_result()
        self.assertEqual(setup['stage'], 'verify')
        self.assertEqual(setup['connection']['state'], 'host-version-changed')
        self.assertIsNotNone(setup['connection']['completed_at'])

    def test_completed_probe_is_retested_after_client_version_changes(self):
        self.complete_probe()
        self.source.write_bytes(self.source.read_bytes().replace(b"'2'", b"'3'"))
        self.public.write_bytes(self.source.read_bytes())
        setup = self.setup_result()
        self.assertEqual(setup['stage'], 'verify')
        self.assertEqual(setup['connection']['state'], 'client-version-changed')

    def test_self_report_cannot_complete_setup(self):
        record_client_event(self.paths.state_root, {'name': 'Gemini'}, '2025-06-18', 'pg_health', 0)
        setup = self.setup_result()
        self.assertEqual(setup['stage'], 'verify')
        self.assertEqual(setup['connection']['state'], 'client-observed')
        self.assertIsNone(setup['connection']['completed_at'])

    def test_old_mailbox_pass_is_not_promoted_to_current_native_instructions(self):
        original = self.source.read_bytes()
        self.source.unlink()
        self.complete_probe()
        self.source.write_bytes(original)
        setup = self.setup_result()
        self.assertEqual(setup['stage'], 'verify')
        self.assertEqual(setup['connection']['state'], 'roundtrip-passed')
        self.assertIn('原生命令', setup['connection']['detail'])

    def test_refresh_preserves_probe_nonce_and_does_not_invoke_browser(self):
        self.service.connection_test()
        record = self.paths.state_root / 'connection-probe-v1/current.json'
        before = (record.read_bytes(), record.stat().st_mtime_ns)
        with patch('ag_v4_lib.desktop_service.begin_probe', side_effect=AssertionError('refresh created probe')), \
                patch('ag_v4_lib.desktop_service.execute_browser', side_effect=AssertionError('refresh opened browser')):
            self.setup_result()
            self.setup_result()
        self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns), before)

    def test_refresh_without_probe_does_not_create_challenge(self):
        self.setup_result()
        self.assertFalse((self.paths.state_root / 'connection-probe-v1/current.json').exists())

    def test_managed_browser_ready_is_not_personal_browser_authorization(self):
        setup = self.setup_result()
        self.assertNotIn('browser', setup)
        self.assertIn('Chrome', setup['optional_help'])
        self.assertIn('远程调试', setup['optional_help'])
        self.assertIn('授权', setup['optional_help'])
        self.assertIn('Computer Use', setup['optional_help'])
        self.assertNotIn('已连接你的', setup['optional_help'])


if __name__ == '__main__':
    unittest.main()
