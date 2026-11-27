from __future__ import annotations

import json
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ag_v4_lib.desktop_service import DesktopService
from ag_v4_lib.desktop_state import DesktopPaths, record_client_event
from ag_v4_lib.connection_probe import handle_probe


class TestDesktopConnection(unittest.TestCase):
    def prepare_native(self, home):
        paths = DesktopPaths(home)
        installed = paths.support / 'releases/4.4.2/PureGemini.app'
        (installed / 'Contents/Resources/runtime/app').mkdir(parents=True)
        (installed / 'Contents/Info.plist').write_bytes(plistlib.dumps({
            'CFBundleIdentifier': 'local.puregemini.companion', 'CFBundleShortVersionString': '4.4.2'}))
        paths.current.symlink_to(installed, target_is_directory=True)
        source = installed / 'Contents/Resources/runtime/app/pure_gemini_client.py'
        source.write_text("CLIENT_VERSION = '2'\nPROTOCOL_VERSION = 'folder-receipt-v2'\n")
        public = paths.ws_root / '_supervisor/ctl/bin/pure_gemini_client.py'
        public.parent.mkdir(parents=True)
        public.write_bytes(source.read_bytes())
        gemini = home / 'Gemini.app'
        (gemini / 'Contents').mkdir(parents=True)
        (gemini / 'Contents/Info.plist').write_bytes(plistlib.dumps({
            'CFBundleIdentifier': 'com.google.GeminiMacOS', 'CFBundleShortVersionString': '1.5.0'}))
        return DesktopService(paths, gemini_app=gemini), source, public

    def complete_probe(self, service, probe):
        rc, body = handle_probe({'op': 'respond', 'probe_id': probe['probe_id'], 'challenge': probe['challenge']},
                                service.paths.state_root)
        self.assertEqual(rc, 0, body)
        rc, body = handle_probe({'op': 'confirm', 'probe_id': probe['probe_id'],
                                 'response_nonce': json.loads(body)['response_nonce']}, service.paths.state_root)
        self.assertEqual(rc, 0, body)

    def test_missing_client_after_legacy_upgrade_requests_repair_without_writing(self):
        with tempfile.TemporaryDirectory() as temporary:
            service, source, public = self.prepare_native(Path(temporary).resolve())
            public.unlink()
            state = service._connection_state('1.5.0')
            self.assertEqual(state['state'], 'client-version-unknown')
            self.assertFalse(state['identity_authenticated'])
            self.assertFalse(service.connection_test()['ok'])
            self.assertFalse(public.exists())

    def test_native_probe_requires_matching_installed_client_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            service, source, public = self.prepare_native(Path(temporary).resolve())
            result = service.connection_test()
            self.assertTrue(result['ok'])
            self.assertEqual(result['probe']['transport'], 'native-shell')
            self.assertEqual(result['probe']['client_version'], '2')
            self.assertFalse(result['probe']['identity_authenticated'])
            public.write_text("raise RuntimeError('must not import public copy')\n")
            result = service.connection_test()
            self.assertFalse(result['ok'])
            public.unlink(); public.symlink_to(source)
            result = service.connection_test()
            self.assertFalse(result['ok'])

    def test_completed_native_probe_invalidates_on_host_or_installed_client_change(self):
        with tempfile.TemporaryDirectory() as temporary:
            service, source, public = self.prepare_native(Path(temporary).resolve())
            probe = service.connection_test()['probe']
            self.complete_probe(service, probe)
            state = service._connection_state('1.5.0')
            self.assertEqual(state['state'], 'native-roundtrip-passed')
            self.assertFalse(state['identity_authenticated'])
            source.write_bytes(source.read_bytes().replace(b"'2'", b"'3'"))
            public.write_bytes(source.read_bytes())
            self.assertEqual(service._connection_state('1.5.0')['state'], 'client-version-changed')
            self.assertEqual(service._connection_state('1.6.0')['state'], 'host-version-changed')
            public.write_text('changed')
            self.assertEqual(service._connection_state('1.5.0')['state'], 'client-version-unknown')

    def test_completed_mailbox_probe_is_not_upgraded_when_client_becomes_available(self):
        with tempfile.TemporaryDirectory() as temporary:
            service, source, public = self.prepare_native(Path(temporary).resolve())
            original = source.read_bytes()
            source.unlink()  # A genuinely older bundle has no native client.
            probe = service.connection_test()['probe']
            self.assertEqual(probe['transport'], 'mailbox')
            self.complete_probe(service, probe)
            source.write_bytes(original)
            public.write_bytes(source.read_bytes())
            state = service._connection_state('1.5.0')
            self.assertEqual(state['state'], 'roundtrip-passed')
            self.assertEqual(state['transport'], 'mailbox')
            self.assertFalse(state['identity_authenticated'])

    def test_native_evidence_is_rechecked_against_current_client(self):
        with tempfile.TemporaryDirectory() as temporary:
            service, source, public = self.prepare_native(Path(temporary).resolve())
            expected = {'state': 'native-roundtrip-passed', 'identity_authenticated': False}
            with patch('ag_v4_lib.desktop_service.probe_status', return_value=expected.copy()) as status:
                observed = service._connection_state('1.5.0')
                self.assertEqual(observed['state'], 'native-roundtrip-passed')
                self.assertEqual(status.call_args.kwargs['client_version'], '2')
                self.assertEqual(status.call_args.kwargs['client_protocol'], 'folder-receipt-v2')
            public.write_text('changed')
            with patch('ag_v4_lib.desktop_service.probe_status', return_value={'state': 'client-version-unknown'}) as status:
                observed = service._connection_state('1.5.0')
                self.assertEqual(observed['state'], 'client-version-unknown')
                status.assert_not_called()

    def test_connection_test_prepares_pasteable_instructions_and_keeps_legacy_observation(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary).resolve()
            paths = DesktopPaths(home)
            app = home / 'Gemini.app'
            (app / 'Contents').mkdir(parents=True)
            (app / 'Contents/Info.plist').write_bytes(plistlib.dumps({
                'CFBundleIdentifier': 'com.google.GeminiMacOS', 'CFBundleShortVersionString': '1.5.0',
            }))
            service = DesktopService(paths, gemini_app=app)
            record_client_event(paths.state_root, {'name': 'Gemini'}, '2025-06-18', 'pg_health', 0)
            reply = service.dispatch('connection-test')
            self.assertTrue(reply['ok'], reply)
            self.assertIn(reply['probe']['respond_request_path'], reply['details'])
            self.assertIn(reply['probe']['confirm_response_path'], reply['details'])
            self.assertNotIn(str(paths.state_root), reply['details'])
            self.assertEqual(reply['probe']['gemini_version'], '1.5.0')
            with patch.object(service, '_launch_info', return_value={'loaded': False}):
                current = service.status()['connection']
                self.assertFalse(service.doctor()['ok'])
            self.assertEqual(current['state'], 'awaiting-response')
            self.assertEqual(current['client_activity']['state'], 'client-observed')
            self.assertFalse(current['identity_authenticated'])


if __name__ == '__main__':
    unittest.main()
