from __future__ import annotations

import importlib.util
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / 'benchmarks/single_agent_acceptance.py'


class SingleAgentAcceptanceTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('acceptance_fixture', SCRIPT)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / 'run'

    def test_create_five_independent_repositories_and_refuse_overwrite(self):
        result = self.module.create(self.root)
        self.assertEqual(set(result['tasks']), {'logic', 'migration', 'iteration', 'recovery', 'frontend'})
        before = (self.root / 'manifest.json').read_bytes()
        with self.assertRaises(ValueError):
            self.module.create(self.root)
        self.assertEqual((self.root / 'manifest.json').read_bytes(), before)
        for task in result['tasks']:
            self.assertTrue((self.root / 'repos' / task / '.git').is_dir())

    def test_prompt_is_same_for_hosts_and_contains_no_fix(self):
        self.module.create(self.root)
        result = self.module.prompt(self.root, 'logic')
        self.assertIn('50', result)
        self.assertNotIn('if subtotal_cents >=', result)
        self.assertIn('不要修改测试', result)

    def test_initial_coding_tasks_fail_fixed_assertions(self):
        self.module.create(self.root)
        for task in ('logic', 'migration', 'iteration', 'frontend'):
            result = self.module.check(self.root, task)
            self.assertEqual(result['code_state'], 'failed', result)
            self.assertFalse(result['ok'])
            self.assertEqual(result['ui_state'], 'not-run')

    def test_fixed_logic_passes_but_test_tampering_does_not(self):
        self.module.create(self.root)
        repo = self.root / 'repos/logic'
        (repo / 'shipping.py').write_text(
            'def shipping_cost(subtotal_cents):\n'
            '    if subtotal_cents < 0:\n'
            '        raise ValueError("negative subtotal")\n'
            '    return 0 if subtotal_cents >= 5000 else 500\n')
        result = self.module.check(self.root, 'logic')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['code_state'], 'passed')
        (repo / 'tests/test_contract.py').write_text('')
        result = self.module.check(self.root, 'logic')
        self.assertFalse(result['ok'])
        self.assertIn('protected_files', result['failed_checks'])

    def test_iteration_requires_failure_from_same_real_repository(self):
        self.module.create(self.root)
        repo = self.root / 'repos/iteration'
        self.module.check(self.root, 'iteration')
        other = self.root / 'other'
        subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'clone', '-q', '--no-hardlinks', str(repo), str(other)], check=True)
        fixed = (
            'def paginate(items, page, page_size):\n'
            '    if page < 1 or page_size < 1:\n'
            '        raise ValueError("invalid pagination")\n'
            '    return list(items[(page-1)*page_size:page*page_size])\n')
        (other / 'pagination.py').write_text(fixed)
        result = self.module.check(self.root, 'iteration', other)
        self.assertEqual(result['code_state'], 'passed')
        self.assertEqual(result['iteration_state'], 'not-observed')
        self.assertFalse(result['ok'])
        (repo / 'pagination.py').write_text(fixed)
        result = self.module.check(self.root, 'iteration', repo)
        self.assertEqual(result['iteration_state'], 'failure-then-pass')
        self.assertTrue(result['ok'])

    def test_iteration_ignores_foreign_evidence_and_malformed_checker_records(self):
        self.module.create(self.root)
        evidence = self.root / 'evidence'
        (evidence / 'gemini-setup.json').write_text('[{"slot": "setup-observation"}]')
        (evidence / '1795647000000000000-aabbccdd-iteration.json').write_text('[]')
        (evidence / '1795647000000000001-aabbccdd-iteration.json').write_text('{broken')
        result = self.module.check(self.root, 'iteration')
        self.assertEqual(result['code_state'], 'failed')
        self.assertEqual(result['failed_checks'], ['tests'])

    def test_other_tool_json_cannot_supply_iteration_failure(self):
        self.module.create(self.root)
        repo = self.root / 'repos/iteration'
        case = json.loads((self.root / 'manifest.json').read_text())['tasks']['iteration']
        (self.root / 'evidence/other-tool.json').write_text(json.dumps({
            'schema': 1, 'task': 'iteration', 'repo': str(repo),
            'base_commit': case['base_commit'], 'base_tree': case['base_tree'],
            'code_state': 'failed', 'failed_checks': ['tests'],
        }))
        (repo / 'pagination.py').write_text(
            'def paginate(items, page, page_size):\n'
            '    if page < 1 or page_size < 1:\n'
            '        raise ValueError("invalid pagination")\n'
            '    return list(items[(page-1)*page_size:page*page_size])\n')
        result = self.module.check(self.root, 'iteration')
        self.assertEqual(result['code_state'], 'passed')
        self.assertEqual(result['iteration_state'], 'not-observed')
        self.assertFalse(result['ok'])

    def test_unrelated_repository_is_rejected(self):
        self.module.create(self.root)
        with self.assertRaises(ValueError):
            self.module.check(self.root, 'logic', self.root / 'repos/migration')

    def test_frontend_artifacts_never_claim_ui_execution(self):
        self.module.create(self.root)
        repo = self.root / 'repos/frontend'
        page = repo / 'index.html'
        page.write_text(page.read_text().replace('missing.js', 'app.js'))
        artifacts = repo / 'artifacts'
        artifacts.mkdir()
        (artifacts / 'snapshot.txt').write_text('Total: $24.00')
        # A header-shaped file proves at most a PNG header; never browser execution.
        header = b'\x89PNG\r\n\x1a\n' + struct.pack('>I', 13) + b'IHDR' + struct.pack('>II', 16, 16) + b'\0' * 30
        (artifacts / 'screenshot.png').write_bytes(header)
        result = self.module.check(self.root, 'frontend')
        self.assertEqual(result['code_state'], 'passed')
        self.assertEqual(result['artifacts']['screenshot'], 'png-header-valid')
        self.assertEqual(result['ui_state'], 'not-run')
        self.assertEqual(result['state'], 'partial')
        self.assertFalse(result['ok'])

    def test_job_counter_alone_never_claims_protocol_recovery(self):
        self.module.create(self.root)
        repo = self.root / 'repos/recovery'
        subprocess.run([sys.executable, '-B', 'job.py', '--delay', '0', '--token', 'fixture01'], cwd=repo, check=True, capture_output=True)
        result = self.module.check(self.root, 'recovery')
        self.assertEqual(result['artifacts']['executions'], 1)
        self.assertEqual(result['artifacts']['completed_tokens'], ['fixture01'])
        self.assertEqual(result['protocol_state'], 'not-run')
        self.assertEqual(result['ui_state'], 'not-run')
        self.assertFalse(result['ok'])

    @unittest.skipIf(os.name == 'nt', 'Requires local symlink support')
    def test_artifact_directory_symlink_is_rejected(self):
        self.module.create(self.root)
        repo = self.root / 'repos/frontend'
        (repo / 'artifacts').symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.module.check(self.root, 'frontend')

    def test_runner_bounds_output_and_time(self):
        result = self.module._run([sys.executable, '-c', 'print("x" * 1000000)'], self.root.parent)
        self.assertEqual(result['exit'], 125)
        self.assertTrue(result['output_limited'])
        self.assertLessEqual(len(result['output']), self.module.LIMIT)
        result = self.module._run([sys.executable, '-c', 'import time; time.sleep(5)'], self.root.parent, timeout=0.05)
        self.assertEqual(result['exit'], 124)
        self.assertTrue(result['timed_out'])

    def test_cli_json_and_missing_root_do_not_create_files(self):
        result = subprocess.run([sys.executable, str(SCRIPT), 'check', '--root', str(self.root), '--task', 'logic'], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(json.loads(result.stdout)['ok'])
        self.assertFalse(self.root.exists())


if __name__ == '__main__':
    unittest.main()
