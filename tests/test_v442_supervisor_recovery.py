from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pure_gemini_client as client
from ag_v4_lib.git_ops import atomic_write_json, canonical_payload_hash
from ag_v4_lib.supervisor import GlobalSupervisor


@unittest.skipUnless(os.open in os.supports_dir_fd, 'Folder client requires descriptor-relative operations')
class SupervisorRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.workspaces, self.state = root / 'workspaces', root / 'private'
        self.supervisor = GlobalSupervisor(self.workspaces, self.state, quiet=True)
        self.addCleanup(lambda: self.supervisor.close())
        self.payload = {'request_id': 'restart_probe', 'action': 'slot_list'}

    def enqueue_inflight(self, payload=None):
        payload = payload or self.payload
        result = client.call(self.supervisor.ctl, payload, 0)
        self.assertEqual(result['state'], 'result_unconfirmed', result)
        self.assertTrue(result['submitted'])
        request_id = payload['request_id']
        os.replace(self.supervisor.req_dir / f'req_{request_id}.json',
                   self.supervisor.inflight_dir / f'{request_id}.json')

    def restart(self):
        self.supervisor.close()
        with patch.object(GlobalSupervisor, 'execute_supervisor_payload',
                          side_effect=AssertionError('Recovery must never execute a payload')):
            self.supervisor = GlobalSupervisor(self.workspaces, self.state, quiet=True)

    def result(self):
        return client.wait_result(self.supervisor.ctl, self.payload['request_id'], self.payload['action'], 0)

    def private_receipt(self):
        return self.supervisor.priv_res_dir / f"{self.payload['request_id']}.json"

    def index(self):
        return json.loads(self.supervisor.index_path.read_bytes())['requests']

    def seed_receipt(self, payload, rc=0, body='original completion', indexed=False):
        identity = payload['request_id']
        digest = canonical_payload_hash(payload)
        self.supervisor.save_private_sup_receipt(identity, digest, payload['action'], rc, body)
        if indexed:
            atomic_write_json(self.supervisor.index_path,
                              {'requests': {identity: {'payload_hash': digest, 'action': payload['action'],
                                                       'rc': rc, 'at': 'fixture-time'}}})

    def test_restart_persists_interrupted_terminal_result_for_original_client_id(self):
        self.enqueue_inflight()
        self.restart()
        result = self.result()
        self.assertEqual(result['state'], 'completed', result)
        self.assertEqual(result['backend_exit'], 1)
        self.assertTrue(result['result_confirmed'])
        self.assertIn('INTERRUPTED_ON_RESTART', result['summary'])
        digest = canonical_payload_hash(self.payload)
        self.assertEqual(result['request_hash'], digest)
        private = json.loads(self.private_receipt().read_bytes())
        self.assertEqual(private['payload_hash'], digest)
        self.assertEqual(private['rc'], 1)
        self.assertEqual(self.index()['restart_probe']['payload_hash'], digest)
        self.assertEqual(list(self.supervisor.inflight_dir.iterdir()), [])
        self.assertEqual(len(list(self.supervisor.dead_dir.glob('interrupted_restart_probe_*.json'))), 1)

    def test_recovery_commits_private_receipt_and_index_before_publication(self):
        self.enqueue_inflight()
        original = GlobalSupervisor.write_sup_receipt
        def publish(supervisor, request_id, action, rc, body, **options):
            private = json.loads((supervisor.priv_res_dir / f'{request_id}.json').read_bytes())
            index = json.loads(supervisor.index_path.read_bytes())['requests'][request_id]
            self.assertEqual(private['payload_hash'], canonical_payload_hash(self.payload))
            self.assertEqual(index['payload_hash'], private['payload_hash'])
            self.assertEqual(private['rc'], rc)
            return original(supervisor, request_id, action, rc, body, **options)
        with patch.object(GlobalSupervisor, 'write_sup_receipt', publish):
            self.restart()
        self.assertEqual(self.result()['backend_exit'], 1)

    def test_orphan_private_receipt_repairs_index_and_keeps_original_outcome(self):
        self.enqueue_inflight()
        self.seed_receipt(self.payload)
        original_private = self.private_receipt().read_bytes()
        self.assertFalse(self.supervisor.index_path.exists())
        self.restart()
        result = self.result()
        self.assertEqual(result['state'], 'completed', result)
        self.assertEqual(result['backend_exit'], 0)
        self.assertEqual(result['summary'], 'original completion')
        self.assertEqual(self.private_receipt().read_bytes(), original_private)
        self.assertEqual(self.index()['restart_probe']['rc'], 0)

    def test_indexed_matching_receipt_is_restored_without_replacement(self):
        self.enqueue_inflight()
        self.seed_receipt(self.payload, rc=7, body='finished before publication', indexed=True)
        original_private = self.private_receipt().read_bytes()
        original_index = self.supervisor.index_path.read_bytes()
        self.restart()
        result = self.result()
        self.assertEqual(result['backend_exit'], 7)
        self.assertEqual(result['summary'], 'finished before publication')
        self.assertEqual(self.private_receipt().read_bytes(), original_private)
        self.assertEqual(self.supervisor.index_path.read_bytes(), original_index)

    def test_conflicting_index_and_receipt_are_preserved(self):
        self.enqueue_inflight()
        old_payload = dict(self.payload, prior='different request content')
        self.seed_receipt(old_payload, indexed=True)
        private_before = self.private_receipt().read_bytes()
        index_before = self.supervisor.index_path.read_bytes()
        self.restart()
        result = self.result()
        self.assertEqual(result['state'], 'completed', result)
        self.assertEqual(result['backend_exit'], 1)
        self.assertIn('ID_COLLISION', result['summary'])
        self.assertEqual(self.private_receipt().read_bytes(), private_before)
        self.assertEqual(self.supervisor.index_path.read_bytes(), index_before)

    def test_conflicting_orphan_receipt_is_not_overwritten_or_indexed_as_new_request(self):
        self.enqueue_inflight()
        old_payload = dict(self.payload, prior='different request content')
        self.seed_receipt(old_payload)
        private_before = self.private_receipt().read_bytes()
        self.restart()
        result = self.result()
        self.assertEqual(result['backend_exit'], 1, result)
        self.assertIn('ID_COLLISION', result['summary'])
        self.assertEqual(self.private_receipt().read_bytes(), private_before)
        if self.supervisor.index_path.exists():
            self.assertNotEqual(self.index().get('restart_probe', {}).get('payload_hash'), canonical_payload_hash(self.payload))

    def test_missing_indexed_receipt_reports_unknown_instead_of_fabricating_success(self):
        self.enqueue_inflight()
        self.seed_receipt(self.payload, indexed=True)
        self.private_receipt().unlink()
        index_before = self.supervisor.index_path.read_bytes()
        self.restart()
        result = self.result()
        self.assertEqual(result['backend_exit'], 1, result)
        self.assertIn('RECEIPT_MISMATCH', result['summary'])
        self.assertFalse(self.private_receipt().exists())
        self.assertEqual(self.supervisor.index_path.read_bytes(), index_before)

    def test_duplicate_of_interrupted_request_replays_terminal_without_execution(self):
        self.enqueue_inflight()
        self.restart()
        private_before = self.private_receipt().read_bytes()
        request = self.supervisor.req_dir / 'req_restart_probe.json'
        request.write_text(json.dumps(self.payload))
        with patch.object(self.supervisor, 'execute_supervisor_payload',
                          side_effect=AssertionError('A duplicate must not execute')):
            self.assertEqual(self.supervisor.poll_once(), 1)
        self.assertEqual(self.result()['backend_exit'], 1)
        self.assertEqual(self.private_receipt().read_bytes(), private_before)


if __name__ == '__main__':
    unittest.main()
