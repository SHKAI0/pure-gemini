from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
import uuid
from unittest import mock

from ag_v4_lib.connection_probe import begin_probe
from ag_v4_lib.git_ops import atomic_write_json, sh_git
from ag_v4_lib.mcp_server import MCPStdioServer
from ag_v4_lib.supervisor import GlobalSupervisor
from ag_v4_lib.runner_v4 import V4Runner


class CapabilityIntegrationTests(unittest.TestCase):
    def test_supervisor_probe_uses_real_receipt_nonce(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            sup = GlobalSupervisor(root / 'ws', root / 'state', quiet=True)
            try:
                probe = begin_probe(sup.ws_root, sup.st_root, 'test-version')
                rc, out = sup.execute_supervisor_payload('probe1', probe['respond_payload'])
                self.assertEqual(rc, 0, out)
                nonce = json.loads(out)['response_nonce']
                payload = dict(probe['confirm_payload'], response_nonce=nonce)
                rc, out = sup.execute_supervisor_payload('probe2', payload)
                self.assertEqual(rc, 0, out)
                self.assertEqual(json.loads(out)['state'], 'roundtrip-passed')
                self.assertNotEqual(sup.execute_supervisor_payload('probe3', payload)[0], 0)
            finally:
                sup.close()

    def test_mcp_routes_and_rejects_execution_overrides(self):
        bridge = mock.Mock()
        bridge.call_slot.return_value = (0, '{}')
        bridge.call_supervisor.return_value = (0, '{}')
        server = MCPStdioServer(bridge)
        self.assertEqual(server.execute_tool('pg_project_task', {'slot':'demo','op':'status'})[0], 0)
        bridge.call_slot.assert_called_with('demo', {'action':'project_task','op':'status'}, timeout=30)
        self.assertNotEqual(server.execute_tool('pg_project_task', {'op':'start','name':'dev','argv':['evil']})[0], 0)
        self.assertEqual(server.execute_tool('pg_task_status', {'slot':'demo'})[0], 0)
        bridge.call_slot.assert_called_with('demo', {'action':'task_status'}, timeout=30)

    def test_private_dispatch_recovers_between_execution_receipt_and_index(self):
        for fail_at in ('save_private_receipt', 'save_index'):
            with self.subTest(fail_at=fail_at), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp).resolve()
                repo = root / 'repo'
                repo.mkdir()
                sh_git(['init', '-q'], cwd=repo)
                sh_git(['-c', 'user.name=T', '-c', 'user.email=t@example.test',
                        'commit', '--allow-empty', '-qm', 'init'], cwd=repo)
                ctl, state = root / 'ctl', root / 'private' / 'slot'
                request = {'request_id': 'req_direct-save', 'action': 'status'}
                runner = V4Runner(repo, ctl, state, 'none', quiet=True)
                try:
                    # Interrupt an actual action after execution at each durable write boundary.
                    with mock.patch.object(runner, fail_at, side_effect=SystemExit), self.assertRaises(SystemExit):
                        runner.dispatch_private(request)
                    receipt_path = runner.priv_res_dir / 'req_direct-save.json'
                    expected = json.loads(receipt_path.read_text()) if receipt_path.exists() else None
                finally:
                    runner.close()
                runner = V4Runner(repo, ctl, state, 'none', quiet=True)
                try:
                    with mock.patch.object(runner, '_execute_payload', side_effect=AssertionError('re-executed')):
                        rc, body = runner.dispatch_private(request)
                        if fail_at == 'save_index':
                            self.assertEqual((rc, body), (expected['rc'], expected['body']))
                        else:
                            self.assertEqual(rc, 1)
                            self.assertIn('INTERRUPTED_ON_RESTART', body)
                        self.assertIn('ID_COLLISION', runner.dispatch_private(dict(request, action='verify'))[1])
                    self.assertIn(request['request_id'], runner.load_index()['requests'])
                    self.assertEqual(list(runner.res_dir.iterdir()), [])
                    # A restored private receipt can also predate its index without
                    # a surviving journal. Public slot retry must repair and respect its visibility.
                    runner.save_index({'requests': {}})
                    # A public retry cannot turn a supervisor-only receipt into a public response.
                    atomic_write_json(runner.req_dir / 'duplicate.json', request)
                    self.assertEqual(runner.poll_once(), 1)
                    self.assertTrue(runner.load_index()['requests'][request['request_id']]['supervisor_only'])
                    for public in runner.res_dir.glob('*.md'):
                        self.assertIn('PRIVATE_RECEIPT', public.read_text())
                        self.assertNotIn(body, public.read_text())
                finally:
                    runner.close()

    @unittest.skipIf(os.name == 'nt', 'Registered process groups currently require POSIX')
    def test_registered_job_roundtrip_policy_and_continuation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo = root / 'main'; repo.mkdir()
            sh_git(['init','-q','-b','main'], cwd=repo)
            sh_git(['config','user.name','Test'], cwd=repo)
            sh_git(['config','user.email','test@example.test'], cwd=repo)
            (repo / 'hello.txt').write_text('hello')
            sh_git(['add','.'], cwd=repo); sh_git(['commit','-qm','init'], cwd=repo)
            sup = GlobalSupervisor(root / 'ws', root / 'state', policy_mode='turbo', quiet=True)
            try:
                payload = {'action':'slot_open','main_repo':str(repo),'slot':'demo','branch':'feat/demo','spawn_daemon':False,'skip_startup_verify':True,
                           'project_tasks':{'build':[sys.executable,'-c','print("BUILD_OK", flush=True)']}}
                rc, out = sup.execute_supervisor_payload('open', payload)
                self.assertEqual(rc, 0, out)
                def call(sub):
                    return sup.execute_supervisor_payload(uuid.uuid4().hex, {'action':'slot_dispatch','slot':'demo','slot_payload':sub})
                start_request = {'action':'slot_dispatch','slot':'demo','slot_payload':{'action':'project_task','op':'start','name':'build'}}
                slot_ctl = root / 'ws/demo/ctl'
                sub_id = 'supdisp_' + hashlib.sha256(b'stable-start').hexdigest()[:40]
                sentinel = slot_ctl / 'requests' / ('req_' + sub_id + '.json')
                sentinel.write_text('existing caller-owned file')
                rc, out = sup.execute_supervisor_payload('stable-start', start_request)
                original_reply = out
                self.assertEqual(rc, 0, out)
                for _ in range(100):
                    rc, out = call({'action':'project_task','op':'status','name':'build'})
                    self.assertEqual(rc, 0, out)
                    if json.loads(out)['state'] not in ('starting','running'): break
                    time.sleep(.03)
                self.assertEqual(json.loads(out)['state'], 'exited')
                self.assertEqual(sup.execute_supervisor_payload('stable-start', start_request), (0, original_reply))
                self.assertTrue(sentinel.exists(), 'Direct dispatch consumed a public slot request')
                self.assertEqual(sentinel.read_text(), 'existing caller-owned file')
                self.assertFalse((slot_ctl / 'responses' / ('res_' + sub_id + '.md')).exists())
                sentinel.unlink()
                collision = dict(start_request, slot_payload={'action':'project_task','op':'status'})
                self.assertIn('ID_COLLISION_REJECTED', sup.execute_supervisor_payload('stable-start', collision)[1])
                rc, out = call({'action':'project_task','op':'logs','name':'build'})
                self.assertIn('BUILD_OK', out)
                rc, out = call({'action':'task_status'})
                self.assertEqual(rc, 0, out)
                self.assertIn('build', json.loads(out)['project_tasks']['registered'])
                self.assertTrue(any(r['action'] == 'project_task' for r in json.loads(out)['recent_receipts']))
                self.assertTrue((root / 'ws/demo/ctl/TASK_STATUS.md').is_file())
                rc, out = sup.execute_supervisor_payload('escape', {'action':'slot_dispatch','slot':'demo','isolation':'host','slot_payload':{'action':'project_task','op':'start','name':'build'}})
                self.assertNotEqual(rc, 0, out)
                payload.pop('project_tasks')
                self.assertEqual(sup.execute_supervisor_payload('reopen', payload)[0], 0)
                self.assertIn('build', call({'action':'project_task','op':'status'})[1])
                policy = sup.load_policy(); policy['allow_dynamic_slot_recipes'] = False; policy['policy_mode'] = 'standard'
                atomic_write_json(sup.policy_path, policy)
                rc, out = call({'action':'project_task','op':'start','name':'build'})
                self.assertNotEqual(rc, 0)
                self.assertIn('POLICY_DENIED', out)
                self.assertEqual(call({'action':'project_task','op':'logs','name':'build'})[0], 0)
                invalid = dict(payload, slot='bad', branch='feat/bad', project_tasks={'unknown':['x']})
                self.assertNotEqual(sup.execute_supervisor_payload('bad', invalid)[0], 0)
                self.assertFalse((root / 'ws/bad').exists())
                # Omitting isolation while reopening must retain a Docker slot.
                docker = dict(payload, slot='docker', branch='feat/docker', isolation='docker', project_tasks={'build':['python3','-m','unittest']})
                self.assertEqual(sup.execute_supervisor_payload('docker-open', docker)[0], 0)
                docker.pop('isolation')
                self.assertEqual(sup.execute_supervisor_payload('docker-reopen', docker)[0], 0)
                cfg = json.loads((root / 'state/docker/slot_config.json').read_text())
                self.assertEqual(cfg['isolation'], 'docker')
                for sub in ({'action':'status'}, {'action':' project_task ','op':'start','name':'build'}):
                    rc, out = sup.execute_supervisor_payload(uuid.uuid4().hex, {'action':'slot_dispatch','slot':'docker','isolation':'host','slot_payload':sub})
                    self.assertNotEqual(rc, 0, out)
                    self.assertIn('POLICY_DENIED', out)
                self.assertEqual(json.loads((root / 'state/docker/slot_config.json').read_text())['isolation'], 'docker')
            finally:
                sup.close()


if __name__ == '__main__': unittest.main()
