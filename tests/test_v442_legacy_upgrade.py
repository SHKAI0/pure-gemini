"""Exercise the actual 4.4.1 updater before handing off to the new helper."""
from __future__ import annotations

import plistlib
from pathlib import Path
import subprocess
import unittest
from unittest import mock

from ag_v4_lib.desktop_service import DesktopService
from tests import test_v4_desktop as fixtures


_ROOT = Path(__file__).resolve().parents[1]
_BASE = '7e67ff493c8da915c53436879676f28716705755'


class LegacyUpdaterMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        result = subprocess.run(['git', 'show', _BASE + ':ag_v4_lib/desktop_service.py'],
                                cwd=_ROOT, capture_output=True, text=True, timeout=10)
        if result.returncode:
            raise unittest.SkipTest('Historical 4.4.1 source object is unavailable in this checkout')
        namespace = {'__name__': 'ag_v4_lib._legacy_upgrade_fixture', '__package__': 'ag_v4_lib',
                     '__file__': str(_ROOT / 'ag_v4_lib/desktop_service.py')}
        exec(compile(result.stdout, '<4.4.1 DesktopService from ' + _BASE + '>', 'exec'), namespace)
        cls.legacy_service_type = namespace['DesktopService']

    def bind_launch_fixture(self, service, fixture):
        for name, replacement in (('_launch_info', fixture.launch_info), ('_lock', fixture.lock),
                                  ('_launchctl', fixture.launchctl), ('_call_live', fixture.call_live)):
            patcher = mock.patch.object(service, name, side_effect=replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def exercise_upgrade(self, previous_public: bytes | None):
        fixture = fixtures.TestDesktopLifecycle('test_install_pause_resume_and_uninstall_keep_data')
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        metadata_path = fixture.app / 'Contents/Info.plist'
        metadata = plistlib.loads(metadata_path.read_bytes())
        metadata['CFBundleShortVersionString'] = '4.4.1'
        metadata_path.write_bytes(plistlib.dumps(metadata))

        old = self.legacy_service_type(fixture.paths, source_app=fixture.app)
        self.bind_launch_fixture(old, fixture)
        installed = old.dispatch('install')
        self.assertTrue(installed['ok'], installed)
        self.assertEqual(fixture.paths.current.resolve().parent.name, '4.4.1')
        public = fixture.paths.ws_root / '_supervisor/ctl/bin/pure_gemini_client.py'
        self.assertFalse(public.exists(), 'the historical installer did not know this new entry point')
        if previous_public is not None:
            public.parent.mkdir(parents=True)
            public.write_bytes(previous_public)

        candidate = fixture.paths.home / 'candidate/PureGemini.app'
        fixture.bundle(candidate, '4.4.2')
        source = candidate / 'Contents/Resources/runtime/app/pure_gemini_client.py'
        source.write_bytes((_ROOT / 'pure_gemini_client.py').read_bytes())
        upgraded = old._activate(candidate)
        self.assertTrue(upgraded['ok'], upgraded)
        self.assertEqual(fixture.paths.current.resolve().parent.name, '4.4.2')
        self.assertEqual(public.read_bytes() if public.exists() else None, previous_public)

        # The new UI/helper starts only after the old updater has switched bundles.
        new = DesktopService(fixture.paths)
        self.bind_launch_fixture(new, fixture)
        observed = new.status()['connection']
        self.assertEqual(observed['state'], 'client-version-unknown')
        self.assertFalse(observed['identity_authenticated'])
        self.assertIn('修复', observed['message'])
        probe_dir = fixture.paths.state_root / 'connection-probe-v1'
        self.assertFalse(probe_dir.exists())
        refused = new.dispatch('connection-test')
        self.assertFalse(refused['ok'])
        self.assertIn('修复', refused['message'])
        self.assertEqual(public.read_bytes() if public.exists() else None, previous_public)
        self.assertFalse(probe_dir.exists(), 'status/self-test refusal must not create a misleading probe')

        repaired = new.dispatch('repair')
        self.assertTrue(repaired['ok'], repaired)
        self.assertEqual(public.read_bytes(), source.read_bytes())
        if previous_public is not None:
            saved = Path(repaired['backup_path']) / public.relative_to(fixture.paths.home)
            self.assertEqual(saved.read_bytes(), previous_public)
        probe = new.dispatch('connection-test')
        self.assertTrue(probe['ok'], probe)
        self.assertEqual(probe['probe']['transport'], 'native-shell')
        self.assertEqual(probe['probe']['client_version'], '2')
        self.assertEqual(probe['probe']['client_protocol'], 'folder-receipt-v2')
        self.assertFalse(probe['probe']['identity_authenticated'])

    def test_old_updater_missing_public_client_requires_explicit_repair(self):
        self.exercise_upgrade(None)

    def test_old_updater_different_public_client_is_preserved_until_repair(self):
        self.exercise_upgrade(b'# previous local client remains intact until repair\n')


if __name__ == '__main__':
    unittest.main()
