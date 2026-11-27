from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import pure_gemini_client as client


@unittest.skipUnless(os.open in os.supports_dir_fd and os.link in os.supports_dir_fd,
                     'The folder client requires descriptor-relative filesystem operations')
class FolderClientTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.ctl = self.root / 'ctl'
        self.requests = self.ctl / 'requests'
        self.responses = self.ctl / 'responses'
        self.requests.mkdir(parents=True)
        self.responses.mkdir()
        self.payload = {'request_id': 'probe_01', 'action': 'verify', 'recipe_id': 'full'}

    def digest(self, payload):
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True,
                                         separators=(',', ':')).encode('utf-8')).hexdigest()[:32]

    def intent(self, ident='probe_01', action='verify', payload=None):
        payload = payload or dict(self.payload, request_id=ident, action=action)
        directory = self.ctl / 'client_intents'
        directory.mkdir(exist_ok=True)
        target = directory / f'{ident}.json'
        if not target.exists():
            target.write_text(json.dumps({'request_id': ident, 'action': action,
                                          'request_hash': self.digest(payload)}))

    def receipt(self, ident='probe_01', action='verify', rc=0, body='ok', supervisor=False, request_hash=None):
        title = '# SUPERVISOR RECEIPT' if supervisor else '# RECEIPT'
        metadata = '- NextRequestId: `next_01`' if supervisor else '- FullVerifyStatus: `PASS` | NextRequestId: `next_01`'
        digest = request_hash or self.digest(dict(self.payload, request_id=ident, action=action))
        metadata += f'\n- RequestHash: `{digest}`'
        return f'{title}: `{ident}` | ACTION: `{action}` | EXIT: `{rc}`\n{metadata}\n\n```\n{body}\n```\n'

    def write_receipt(self, **options):
        ident = options.get('ident', 'probe_01')
        self.intent(ident=ident, action=options.get('action', 'verify'))
        target = self.responses / f'res_{ident}.md'
        temporary = self.responses / f'.{ident}.tmp'
        temporary.write_text(self.receipt(**options), encoding='utf-8')
        os.replace(temporary, target)

    def responder(self, delay=0, rc=0, body='ok'):
        executed = []
        errors = []
        def run():
            try:
                deadline = time.monotonic() + 3
                request = self.requests / 'req_probe_01.json'
                while not request.exists():
                    if time.monotonic() >= deadline:
                        raise AssertionError('Request was never published')
                    time.sleep(0.005)
                executed.append(json.loads(request.read_bytes()))
                time.sleep(delay)
                self.write_receipt(rc=rc, body=body)
            except BaseException as error:
                errors.append(error)
        thread = threading.Thread(target=run)
        thread.start()
        def cleanup():
            thread.join(4)
            self.assertFalse(thread.is_alive())
            self.assertFalse(errors, errors)
        self.addCleanup(cleanup)
        return executed, thread

    def test_fast_success(self):
        executed, thread = self.responder(body='nonce=literal-123\n```\nquoted output')
        result = client.call(self.ctl, self.payload, 1)
        thread.join()
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['backend_exit'], 0)
        self.assertEqual(result['summary'], 'nonce=literal-123\n```\nquoted output')
        self.assertEqual(executed, [self.payload])

    def test_nonzero_backend_exit(self):
        self.responder(rc=7, body='EXPECTED_TEST_ERROR')
        result = client.call(self.ctl, self.payload, 1)
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['backend_exit'], 7)
        self.assertEqual(result['summary'], 'EXPECTED_TEST_ERROR')

    def test_timeout_preserves_request(self):
        executed, thread = self.responder(delay=0.15)
        result = client.call(self.ctl, self.payload, 0.01)
        self.assertEqual(result['state'], 'result_unconfirmed')
        self.assertIsNone(result['backend_exit'])
        request = self.requests / 'req_probe_01.json'
        self.assertEqual(json.loads(request.read_bytes()), self.payload)
        resumed = client.wait_result(self.ctl, 'probe_01', 'verify', 1)
        thread.join()
        self.assertEqual(resumed['state'], 'completed')
        self.assertEqual(len(executed), 1)

    def test_wait_never_resubmits(self):
        result = client.wait_result(self.ctl, 'unknown', 'verify', 0.01)
        self.assertEqual(result['state'], 'result_unconfirmed')
        self.assertEqual(list(self.requests.iterdir()), [])
        self.write_receipt(ident='unknown')
        self.assertEqual(client.read_result(self.ctl, 'unknown', 'verify')['backend_exit'], 0)
        self.assertEqual(list(self.requests.iterdir()), [])

    def test_duplicate_id_rejected(self):
        first = client.call(self.ctl, self.payload, 0)
        self.assertEqual(first['state'], 'result_unconfirmed')
        original = (self.requests / 'req_probe_01.json').read_bytes()
        second = client.call(self.ctl, dict(self.payload, recipe_id='changed'), 0)
        self.assertEqual(second['state'], 'protocol_error')
        self.assertEqual((self.requests / 'req_probe_01.json').read_bytes(), original)

    def test_concurrent_publication_does_not_overwrite(self):
        barrier = threading.Barrier(2)
        results = []
        def publish(recipe):
            barrier.wait()
            results.append(client.call(self.ctl, dict(self.payload, recipe_id=recipe), 0))
        threads = [threading.Thread(target=publish, args=(value,)) for value in ('left', 'right')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(3)
        self.assertEqual(sorted(result['state'] for result in results), ['protocol_error', 'result_unconfirmed'])
        self.assertIn(json.loads((self.requests / 'req_probe_01.json').read_bytes())['recipe_id'], ('left', 'right'))
        self.assertEqual(len(list(self.requests.iterdir())), 1)

    def test_existing_receipt_prevents_republication(self):
        self.write_receipt()
        result = client.call(self.ctl, self.payload, 0)
        self.assertEqual(result['state'], 'protocol_error')
        self.assertEqual(list(self.requests.iterdir()), [])

    def test_public_receipt_mismatch(self):
        self.intent()
        target = self.responses / 'res_probe_01.md'
        for options in ({'ident': 'other'}, {'action': 'rollback_epoch'}):
            target.write_text(self.receipt(**options))
            result = client.read_result(self.ctl, 'probe_01', 'verify')
            self.assertEqual(result['state'], 'protocol_error')
            self.assertIsNone(result['backend_exit'])

    def test_supervisor_receipt(self):
        self.write_receipt(action='slot_dispatch', supervisor=True)
        result = client.read_result(self.ctl, 'probe_01', 'slot_dispatch')
        self.assertEqual((result['state'], result['backend_exit']), ('completed', 0))

    def test_partial_receipt_not_terminal(self):
        self.intent()
        target = self.responses / 'res_probe_01.md'
        for text in (self.receipt()[:-5], '# RECEIPT: `probe_01` | ACTION: `verify` | EXIT: `0`\n',
                     self.receipt().replace('EXIT: `0`', 'EXIT: `RUNNING`')):
            target.write_text(text)
            result = client.read_result(self.ctl, 'probe_01', 'verify')
            self.assertNotEqual(result['state'], 'completed')
            self.assertIsNone(result['backend_exit'])

    def test_truncated_output_is_utf8_and_serialization_bounded(self):
        self.write_receipt(body='中\x00\t' * 10000)
        result = client.read_result(self.ctl, 'probe_01', 'verify')
        self.assertTrue(result['truncated'])
        self.assertLessEqual(len(result['summary'].encode('utf-8')), 16384)
        process = self.cli('status', '--request-id', 'probe_01', '--action', 'verify')
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertLessEqual(len(process.stdout), 24576)
        self.assertEqual(json.loads(process.stdout)['state'], 'completed')

    def test_oversized_receipt_rejected(self):
        self.intent()
        (self.responses / 'res_probe_01.md').write_bytes(b'x' * (262144 + 1))
        result = client.read_result(self.ctl, 'probe_01', 'verify')
        self.assertEqual(result['state'], 'protocol_error')

    def test_symlink_escape_rejected(self):
        external = self.root / 'external'
        external.mkdir()
        self.requests.rmdir()
        self.requests.symlink_to(external, target_is_directory=True)
        result = client.call(self.ctl, self.payload, 0)
        self.assertEqual(result['state'], 'protocol_error')
        self.assertEqual(list(external.iterdir()), [])

    def test_receipt_symlink_and_fifo_do_not_read_or_block(self):
        self.intent()
        target = self.responses / 'res_probe_01.md'
        external = self.root / 'outside-secret'
        external.write_text(self.receipt(body='SHOULD_NOT_LEAK'))
        target.symlink_to(external)
        result = client.read_result(self.ctl, 'probe_01', 'verify')
        self.assertEqual(result['state'], 'protocol_error')
        self.assertNotIn('SHOULD_NOT_LEAK', json.dumps(result))
        target.unlink()
        os.mkfifo(target)
        started = time.monotonic()
        self.assertEqual(client.read_result(self.ctl, 'probe_01', 'verify')['state'], 'protocol_error')
        self.assertLess(time.monotonic() - started, 1)

    def test_ancestor_symlink_and_parent_traversal_rejected(self):
        alias = self.root / 'alias'
        alias.symlink_to(self.ctl, target_is_directory=True)
        self.assertEqual(client.call(alias, self.payload, 0)['state'], 'protocol_error')
        with self.assertRaises(ValueError):
            client.call(self.ctl / '..' / 'ctl', self.payload, 0)

    @unittest.skipUnless(sys.platform == 'darwin', 'Darwin full-path no-follow operation')
    def test_authorized_ctl_does_not_open_unauthorized_ancestors(self):
        real_open = os.open
        ancestor_names = {path.name for path in self.ctl.parents}
        ancestor_paths = {str(path) for path in self.ctl.parents}
        def sandbox_open(path, flags, mode=0o777, *, dir_fd=None):
            if str(path) in ancestor_names or str(path) in ancestor_paths:
                raise PermissionError(1, 'Operation not permitted', str(path))
            return real_open(path, flags, mode, dir_fd=dir_fd)
        with patch.object(client.os, 'open', sandbox_open), \
                patch.object(client.os, 'supports_dir_fd', os.supports_dir_fd | {sandbox_open}):
            result = client.call(self.ctl, self.payload, 0)
        self.assertEqual(result['state'], 'result_unconfirmed', result)
        self.assertEqual(json.loads((self.requests / 'req_probe_01.json').read_bytes()), self.payload)

    def test_symlink_parent_above_ctl_rejected_by_kernel(self):
        alias = self.root / 'ancestor-link'
        real = self.root / 'real-parent'
        real.mkdir()
        (real / 'ctl').mkdir()
        (real / 'ctl' / 'requests').mkdir()
        (real / 'ctl' / 'responses').mkdir()
        alias.symlink_to(real, target_is_directory=True)
        result = client.call(alias / 'ctl', self.payload, 0)
        self.assertEqual(result['state'], 'protocol_error', result)
        self.assertEqual(list((real / 'ctl' / 'requests').iterdir()), [])

    def test_invalid_ids_actions_and_deadlines_do_not_publish(self):
        for payload in (dict(self.payload, request_id='../escape'), dict(self.payload, action='verify\nEXIT: 0'), {}, []):
            with self.assertRaises(ValueError):
                client.call(self.ctl, payload, 0)
        for deadline in (-1, 21, float('nan'), float('inf'), True):
            with self.assertRaises(ValueError):
                client.call(self.ctl, self.payload, deadline)
        self.assertEqual(list(self.requests.iterdir()), [])

    def cli(self, command, *arguments, data=None):
        return subprocess.run([sys.executable, '-I', '-B', str(Path(client.__file__).resolve()), command,
                               '--ctl', str(self.ctl), *arguments], input=data, capture_output=True, timeout=3)

    def test_oversized_input(self):
        process = self.cli('call', '--wait', '0', data=b' ' * 65537)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(list(self.requests.iterdir()), [])
        self.assertLess(len(process.stdout), 24576)

    def test_cli_rejects_duplicate_keys_and_invalid_json(self):
        for data in (b'{"request_id":"a","request_id":"b","action":"verify"}',
                     b'{"request_id":"a","action":"verify","value":NaN}', b'[]', b'not json'):
            process = self.cli('call', '--wait', '0', data=data)
            self.assertEqual(process.returncode, 2, process.stdout)
            self.assertFalse(json.loads(process.stdout)['submitted'])
            self.assertFalse(json.loads(process.stdout)['result_confirmed'])
        self.assertEqual(list(self.requests.iterdir()), [])

    def test_cli_exit_codes_and_status_without_backend(self):
        waiting = self.cli('call', '--wait', '0', data=json.dumps(self.payload).encode())
        self.assertEqual(waiting.returncode, 3, waiting.stderr)
        self.write_receipt(rc=7)
        failed = self.cli('wait', '--wait', '0', '--request-id', 'probe_01', '--action', 'verify')
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertEqual(json.loads(failed.stdout)['backend_exit'], 7)
        self.assertEqual(len(list(self.requests.iterdir())), 1)

    def test_intent_blocks_reuse_after_request_was_consumed(self):
        result = client.call(self.ctl, self.payload, 0)
        self.assertEqual(result['state'], 'result_unconfirmed')
        (self.requests / 'req_probe_01.json').unlink()
        repeated = client.call(self.ctl, dict(self.payload, recipe_id='other'), 0)
        self.assertEqual(repeated['state'], 'protocol_error')
        self.assertEqual(list(self.requests.iterdir()), [])
        intent = json.loads((self.ctl / 'client_intents' / 'probe_01.json').read_bytes())
        self.assertEqual(set(intent), {'request_id', 'action', 'request_hash'})
        self.assertEqual(intent['request_hash'], self.digest(self.payload))

    def test_same_id_inflight_different_payload_cannot_false_complete(self):
        previous_hash = self.digest(dict(self.payload, recipe_id='old-command'))
        def complete_old():
            deadline = time.monotonic() + 2
            while not (self.requests / 'req_probe_01.json').exists():
                if time.monotonic() >= deadline:
                    return
                time.sleep(0.005)
            self.write_receipt(request_hash=previous_hash, body='old payload succeeded')
        thread = threading.Thread(target=complete_old)
        thread.start()
        try:
            result = client.call(self.ctl, self.payload, 1)
        finally:
            thread.join(3)
        self.assertNotEqual(result['state'], 'completed', result)
        self.assertIsNone(result['backend_exit'])
        self.assertTrue(result['submitted'])
        self.assertIn('hash', result['summary'].lower())

    def test_legacy_request_occupancy_is_not_overwritten(self):
        legacy = dict(self.payload, recipe_id='legacy')
        (self.requests / 'req_probe_01.json').write_text(json.dumps(legacy))
        result = client.call(self.ctl, self.payload, 0)
        self.assertEqual(result['state'], 'protocol_error')
        self.assertEqual(json.loads((self.requests / 'req_probe_01.json').read_bytes()), legacy)

    def test_legacy_receipt_without_hash_is_not_confirmed(self):
        self.intent()
        text = self.receipt()
        text = '\n'.join(line for line in text.split('\n') if not line.startswith('- RequestHash:'))
        (self.responses / 'res_probe_01.md').write_text(text)
        result = client.read_result(self.ctl, 'probe_01', 'verify')
        self.assertEqual(result['state'], 'protocol_error')
        self.assertIsNone(result['backend_exit'])
        self.assertIn('hash', result['summary'].lower())

    def test_publish_then_read_failure_reports_submitted_unknown(self):
        original_read = client._read
        def fail_receipt(directory, name, *args, **kwargs):
            if name.startswith('res_'):
                raise OSError('synthetic read failure')
            return original_read(directory, name, *args, **kwargs)
        with patch.object(client, '_read', fail_receipt):
            result = client.call(self.ctl, self.payload, 0)
        self.assertTrue(result['submitted'])
        self.assertFalse(result['result_confirmed'])
        self.assertIsNone(result['backend_exit'])
        self.assertIn('same', result['summary'].lower())
        self.assertTrue((self.requests / 'req_probe_01.json').is_file())

    def test_intent_directory_symlink_creation_race_rejected(self):
        external = self.root / 'outside-intents'
        external.mkdir()
        original_mkdir = os.mkdir
        def raced_mkdir(path, mode=0o777, *, dir_fd=None):
            original_mkdir(path, mode, dir_fd=dir_fd)
            if path == 'client_intents':
                (self.ctl / 'client_intents').rmdir()
                (self.ctl / 'client_intents').symlink_to(external, target_is_directory=True)
        with patch.object(client.os, 'mkdir', raced_mkdir):
            result = client.call(self.ctl, self.payload, 0)
        self.assertEqual(result['state'], 'protocol_error')
        self.assertEqual(list(external.iterdir()), [])
        self.assertEqual(list(self.requests.iterdir()), [])

    def test_intent_symlink_hardlink_and_oversize_are_rejected(self):
        directory = self.ctl / 'client_intents'
        directory.mkdir()
        target = directory / 'probe_01.json'
        external = self.root / 'intent-secret'
        external.write_text('SHOULD_NOT_LEAK')
        for kind in ('symlink', 'hardlink', 'oversize'):
            if kind == 'symlink':
                target.symlink_to(external)
            elif kind == 'hardlink':
                os.link(external, target)
            else:
                target.write_bytes(b'x' * 4097)
            result = client.read_result(self.ctl, 'probe_01', 'verify')
            self.assertEqual(result['state'], 'protocol_error', kind)
            self.assertNotIn('SHOULD_NOT_LEAK', json.dumps(result))
            self.assertEqual(list(self.requests.iterdir()), [])
            target.unlink()

    def test_unpublished_intent_is_preserved_and_query_does_not_send(self):
        self.intent()
        result = client.wait_result(self.ctl, 'probe_01', 'verify', 0)
        self.assertEqual(result['state'], 'result_unconfirmed')
        self.assertIsNone(result['submitted'])
        self.assertEqual(list(self.requests.iterdir()), [])
        self.assertEqual(client.call(self.ctl, self.payload, 0)['state'], 'protocol_error')

    def test_unicode_request_hash_uses_canonical_ascii_json(self):
        payload = dict(self.payload, label='中文')
        client.call(self.ctl, payload, 0)
        intent = json.loads((self.ctl / 'client_intents' / 'probe_01.json').read_bytes())
        self.assertEqual(intent['request_hash'], self.digest(payload))


if __name__ == '__main__':
    unittest.main()
