from __future__ import annotations

import concurrent.futures
import json
import os
import shlex
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ag_v4_lib.connection_probe import begin_probe, handle_probe, probe_status


class TestConnectionProbe(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspaces = self.root / 'workspace root'
        self.state = self.root / 'private'
        self.version = '1.147.6.1557'
        self.private = self.state / 'connection-probe-v1'

    def begin(self, version=None):
        return begin_probe(self.workspaces, self.state, version or self.version)

    def begin_native(self, **options):
        arguments = dict(transport='native-shell', client_version='2', client_protocol='folder-receipt-v2')
        arguments.update(options)
        return begin_probe(self.workspaces, self.state, self.version, **arguments)

    def native_status(self, **options):
        arguments = dict(client_version='2', client_protocol='folder-receipt-v2')
        arguments.update(options)
        return probe_status(self.state, self.version, **arguments)

    def respond(self, probe):
        return handle_probe(dict(op='respond', probe_id=probe['probe_id'], challenge=probe['challenge']), self.state)

    def confirm(self, probe, nonce):
        return handle_probe(dict(op='confirm', probe_id=probe['probe_id'], response_nonce=nonce), self.state)

    def response_nonce(self, probe):
        code, receipt = self.respond(probe)
        self.assertEqual(code, 0, receipt)
        result = json.loads(receipt)
        self.assertEqual(result['state'], 'awaiting-confirmation')
        self.assertEqual(result['probe_id'], probe['probe_id'])
        return result['response_nonce']

    def test_exact_mailbox_instructions_leave_workspace_untouched(self):
        result = self.begin()
        ctl = self.workspaces / '_supervisor/ctl'
        for phase in ('respond', 'confirm'):
            payload = result[phase + '_payload']
            request_id = payload['request_id']
            request = str(ctl / 'requests' / f'req_{request_id}.json')
            response = str(ctl / 'responses' / f'res_{request_id}.md')
            self.assertEqual(result[phase + '_request_path'], request)
            self.assertEqual(result[phase + '_response_path'], response)
            self.assertIn(request, result['instructions'])
            self.assertIn(response, result['instructions'])
            self.assertIn(json.dumps(payload, ensure_ascii=False), result['instructions'])
            self.assertEqual(payload['action'], 'connection_probe')
            self.assertEqual(payload['op'], phase)
        self.assertNotEqual(result['respond_payload']['request_id'], result['confirm_payload']['request_id'])
        self.assertFalse(self.workspaces.exists())

    def test_requires_returned_nonce_and_consumes_both_steps_once(self):
        probe = self.begin()
        self.assertEqual(probe_status(self.state, self.version)['state'], 'awaiting-response')
        self.assertNotEqual(self.confirm(probe, probe['challenge'])[0], 0)
        nonce = self.response_nonce(probe)
        self.assertNotEqual(nonce, probe['challenge'])
        self.assertNotEqual(self.respond(probe)[0], 0)
        self.assertNotEqual(self.confirm(probe, probe['challenge'])[0], 0)
        self.assertEqual(probe_status(self.state, self.version)['state'], 'awaiting-confirmation')
        code, receipt = self.confirm(probe, nonce)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(json.loads(receipt)['state'], 'roundtrip-passed')
        self.assertNotEqual(self.confirm(probe, nonce)[0], 0)
        status = probe_status(self.state, self.version)
        self.assertEqual(status['state'], 'roundtrip-passed')
        self.assertEqual(status['channel'], 'supervisor')
        self.assertEqual(status['gemini_version'], self.version)
        self.assertFalse(status['identity_authenticated'])
        self.assertIsInstance(status['completed_at'], (int, float))

    def test_new_probe_rejects_previous_id_and_challenge(self):
        old = self.begin()
        current = self.begin()
        self.assertNotEqual(old['probe_id'], current['probe_id'])
        self.assertNotEqual(old['challenge'], current['challenge'])
        self.assertNotEqual(self.respond(old)[0], 0)
        self.assertNotEqual(self.respond(dict(current, challenge=old['challenge']))[0], 0)
        self.response_nonce(current)

    def test_fifteen_minutes_covers_both_stages(self):
        with patch('ag_v4_lib.connection_probe.time.time', return_value=1000):
            probe = self.begin()
        with patch('ag_v4_lib.connection_probe.time.time', return_value=1899):
            nonce = self.response_nonce(probe)
        with patch('ag_v4_lib.connection_probe.time.time', return_value=1900):
            self.assertNotEqual(self.confirm(probe, nonce)[0], 0)
            self.assertEqual(probe_status(self.state, self.version)['state'], 'expired')

    def test_expired_challenge_cannot_get_a_nonce(self):
        with patch('ag_v4_lib.connection_probe.time.time', return_value=1000):
            probe = self.begin()
        with patch('ag_v4_lib.connection_probe.time.time', return_value=1900):
            code, receipt = self.respond(probe)
        self.assertNotEqual(code, 0)
        self.assertNotIn('response_nonce', receipt)

    def test_expiry_preserves_the_full_fifteen_minutes(self):
        with patch('ag_v4_lib.connection_probe.time.time', return_value=1000.9):
            probe = self.begin()
        with patch('ag_v4_lib.connection_probe.time.time', return_value=1900.8):
            self.response_nonce(probe)

    def test_passed_roundtrip_does_not_supply_evidence_for_a_different_or_unknown_version(self):
        probe = self.begin()
        self.assertEqual(self.confirm(probe, self.response_nonce(probe))[0], 0)
        self.assertEqual(probe_status(self.state, '2.0')['state'], 'host-version-changed')
        self.assertEqual(probe_status(self.state, None)['state'], 'host-version-unknown')
        with patch('ag_v4_lib.connection_probe.time.time', return_value=probe['expires_at'] + 10):
            self.assertEqual(probe_status(self.state, self.version)['state'], 'roundtrip-passed')

    def test_probe_started_without_a_version_cannot_supply_compatibility_evidence(self):
        probe = begin_probe(self.workspaces, self.state, None)
        self.assertEqual(self.confirm(probe, self.response_nonce(probe))[0], 0)
        self.assertEqual(probe_status(self.state, self.version)['state'], 'host-version-unknown')

    def test_malformed_or_oversized_values_do_not_advance_the_probe(self):
        probe = self.begin()
        valid = dict(op='respond', probe_id=probe['probe_id'], challenge=probe['challenge'])
        for payload in ([], {}, dict(valid, op='start'), dict(valid, op=['respond']),
                        dict(valid, challenge='x' * 100000), dict(valid, challenge=True),
                        dict(valid, probe_id='../private'), dict(valid, client_name='Gemini'),
                        dict(valid, response_nonce='0' * 64), dict(valid, channel='gemini')):
            with self.subTest(payload_type=type(payload).__name__):
                result, receipt = handle_probe(payload, self.state)
                self.assertNotEqual(result, 0)
                self.assertLess(len(receipt), 256)
        self.response_nonce(probe)

    def test_private_metadata_stays_bounded_without_raw_challenge_or_nonce(self):
        probe = self.begin()
        nonce = self.response_nonce(probe)
        self.assertLessEqual(len(list(self.private.iterdir())), 2)
        for item in self.private.iterdir():
            raw = item.read_bytes()
            self.assertLess(len(raw), 4096)
            self.assertNotIn(probe['challenge'].encode(), raw)
            self.assertNotIn(nonce.encode(), raw)
            if os.name == 'posix':
                self.assertEqual(stat.S_IMODE(item.stat().st_mode), 0o600)
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(self.private.stat().st_mode), 0o700)

    def test_bounded_read_rejects_oversized_private_record(self):
        probe = self.begin()
        (self.private / 'current.json').write_bytes(b'x' * 10000)
        self.assertNotEqual(self.respond(probe)[0], 0)
        self.assertEqual(probe_status(self.state, self.version)['state'], 'unavailable')

    def test_incomplete_private_record_cannot_supply_compatibility_evidence(self):
        probe = self.begin()
        self.assertEqual(self.confirm(probe, self.response_nonce(probe))[0], 0)
        path = self.private / 'current.json'
        record = json.loads(path.read_text(encoding='utf-8'))
        record.pop('gemini_version')
        path.write_text(json.dumps(record), encoding='utf-8')
        self.assertEqual(probe_status(self.state, self.version)['state'], 'unavailable')

    def test_existing_links_are_rejected_without_touching_their_target(self):
        outside = self.root / 'outside'
        outside.mkdir()
        target = outside / 'sentinel'
        target.write_text('original', encoding='utf-8')
        self.state.mkdir()
        self.private.symlink_to(outside)
        with self.assertRaises(ValueError):
            self.begin()
        self.assertEqual(probe_status(self.state, self.version)['state'], 'unavailable')
        self.assertEqual(list(outside.iterdir()), [target])
        self.private.unlink()
        self.private.mkdir(mode=0o700)
        (self.private / 'current.json').symlink_to(target)
        with self.assertRaises(ValueError):
            self.begin()
        self.assertEqual(target.read_text(encoding='utf-8'), 'original')
        (self.private / 'current.json').unlink()
        (self.private / 'probe.lock').unlink(missing_ok=True)
        (self.private / 'probe.lock').symlink_to(target)
        with self.assertRaises(ValueError):
            self.begin()
        self.assertEqual(target.read_text(encoding='utf-8'), 'original')

    def test_overlapping_or_linked_workspace_roots_cannot_start_probe(self):
        with self.assertRaises(ValueError):
            begin_probe(self.workspaces, self.workspaces / 'nested-state', self.version)
        self.workspaces.mkdir()
        (self.workspaces / '_supervisor').symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.begin()
        self.assertFalse(self.state.exists())

    def test_concurrent_confirmations_only_complete_once(self):
        probe = self.begin()
        nonce = self.response_nonce(probe)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(self.confirm, probe, nonce)
            second = workers.submit(self.confirm, probe, nonce)
            self.assertEqual([first.result()[0], second.result()[0]].count(0), 1)

    def test_native_probe_records_configured_transport_without_identity_claim(self):
        probe = self.begin_native()
        self.assertEqual(probe['transport'], 'native-shell')
        self.assertEqual(probe['client_version'], '2')
        self.assertEqual(probe['client_protocol'], 'folder-receipt-v2')
        self.assertFalse(self.workspaces.exists())
        code, receipt = self.confirm(probe, self.response_nonce(probe))
        self.assertEqual(code, 0, receipt)
        completed = json.loads(receipt)
        self.assertEqual(completed['state'], 'native-roundtrip-passed')
        self.assertFalse(completed['identity_authenticated'])
        self.assertFalse(completed['shell_execution_authenticated'])
        result = self.native_status()
        self.assertEqual(result['state'], 'native-roundtrip-passed')
        self.assertEqual(result['result'], 'native-roundtrip-passed')
        self.assertIsInstance(result['completed_at'], (int, float))
        self.assertFalse(result['identity_authenticated'])
        self.assertFalse(result['shell_execution_authenticated'])

    def test_native_commands_preserve_paths_and_payload_and_use_same_id_lookup(self):
        self.workspaces = self.root / "workspace 'quoted $HOME'"
        probe = self.begin_native()
        ctl = self.workspaces / '_supervisor/ctl'
        executable = str(ctl / 'bin/pure_gemini_client.py')
        for phase in ('respond', 'confirm'):
            lines = probe[phase + '_command'].splitlines()
            command, separator, delimiter = lines[0].partition(' <<')
            self.assertTrue(separator)
            self.assertEqual(shlex.split(command), ['/usr/bin/python3', '-I', '-B', executable,
                                                   'call', '--ctl', str(ctl), '--wait', '5'])
            self.assertEqual(json.loads(lines[1]), probe[phase + '_payload'])
            self.assertEqual(lines[-1], shlex.split(delimiter)[0])
            identity = probe[phase + '_payload']['request_id']
            self.assertEqual(shlex.split(probe[phase + '_wait_command']),
                             ['/usr/bin/python3', '-I', '-B', executable, 'wait', '--ctl', str(ctl),
                              '--request-id', identity, '--action', 'connection_probe', '--wait', '5'])
            self.assertEqual(probe[phase + '_request_path'], str(ctl / 'requests' / f'req_{identity}.json'))
        self.assertFalse(self.workspaces.exists())

    def test_native_client_version_and_protocol_changes_invalidate_compatibility(self):
        probe = self.begin_native()
        self.assertEqual(self.confirm(probe, self.response_nonce(probe))[0], 0)
        self.assertEqual(self.native_status(client_version='3')['state'], 'client-version-changed')
        self.assertEqual(self.native_status(client_protocol='folder-receipt-v3')['state'], 'client-version-changed')
        for arguments in ({'client_version': None}, {'client_protocol': None}, {'client_version': ''}):
            self.assertEqual(self.native_status(**arguments)['state'], 'client-version-unknown')
        self.assertEqual(probe_status(self.state, self.version)['state'], 'client-version-unknown')
        self.assertEqual(probe_status(self.state, 'new-host', client_version='3',
                                     client_protocol='folder-receipt-v3')['state'], 'host-version-changed')
        self.assertEqual(probe_status(self.state, None, client_version='2',
                                     client_protocol='folder-receipt-v2')['state'], 'host-version-unknown')

    def test_legacy_passed_record_remains_readable_without_native_metadata(self):
        probe = self.begin()
        self.assertEqual(self.confirm(probe, self.response_nonce(probe))[0], 0)
        path = self.private / 'current.json'
        record = json.loads(path.read_text())
        for key in ('transport', 'client_version', 'client_protocol'):
            record.pop(key, None)
        path.write_text(json.dumps(record))
        status = self.native_status()
        self.assertEqual(status['state'], 'roundtrip-passed')
        self.assertEqual(status['transport'], 'mailbox')
        self.assertIsNone(status['client_version'])

    def test_native_probe_rejects_missing_metadata_without_replacing_current_probe(self):
        current = self.begin()
        for arguments in ({'client_version': None}, {'client_protocol': None},
                          {'client_protocol': 'x' * 1000}, {'transport': 'unknown'}):
            with self.assertRaises(ValueError):
                self.begin_native(**arguments)
        self.assertEqual(probe_status(self.state, self.version)['probe_id'], current['probe_id'])
        self.assertEqual(self.confirm(current, self.response_nonce(current))[0], 0)

    def test_native_nonce_proof_and_expiry_are_not_weakened(self):
        with patch('ag_v4_lib.connection_probe.time.time', return_value=1000):
            probe = self.begin_native()
            self.assertNotEqual(self.confirm(probe, probe['challenge'])[0], 0)
            self.assertNotEqual(self.respond(dict(probe, challenge='0' * 64))[0], 0)
            nonce = self.response_nonce(probe)
        with patch('ag_v4_lib.connection_probe.time.time', return_value=1900):
            self.assertNotEqual(self.confirm(probe, nonce)[0], 0)
            self.assertEqual(self.native_status()['state'], 'expired')

    def test_corrupt_native_record_cannot_fall_back_to_mailbox_passed(self):
        probe = self.begin_native()
        self.assertEqual(self.confirm(probe, self.response_nonce(probe))[0], 0)
        path = self.private / 'current.json'
        record = json.loads(path.read_text())
        record.pop('client_protocol')
        path.write_text(json.dumps(record))
        self.assertEqual(self.native_status()['state'], 'unavailable')


if __name__ == '__main__':
    unittest.main()
