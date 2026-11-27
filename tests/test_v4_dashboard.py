from __future__ import annotations

import hashlib
import http.client
import json
import os
import pathlib
import tempfile
import threading
import time
import unittest
from unittest import mock

from ag_v4_lib.dashboard import DashboardApp, DashboardServer, read_bounded
from ag_v4_lib.git_ops import provision_workspace_slot, sh_git


class TestDashboardHTTP(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name).resolve()
        self.app = DashboardApp(self.root / 'ws', self.root / 'state')
        self.server = DashboardServer(('127.0.0.1', 0), self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.app.close()
        self.tmp.cleanup()

    def request(self, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=10)
        h = dict(headers or {})
        if body is not None:
            body = json.dumps(body)
            h.setdefault('Content-Type', 'application/json')
        conn.request(method, path, body=body, headers=h)
        resp = conn.getresponse()
        data = resp.read().decode()
        result = resp.status, dict(resp.getheaders()), data
        conn.close()
        return result

    def test_health_is_read_only_and_html_has_no_external_dependency(self) -> None:
        before = sorted(str(p.relative_to(self.root)) for p in self.root.rglob('*'))
        code, _, body = self.request('GET', '/health')
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)['ok'])
        self.assertEqual(before, sorted(str(p.relative_to(self.root)) for p in self.root.rglob('*')))
        code, headers, html = self.request('GET', '/')
        self.assertEqual(code, 200)
        self.assertIn(self.app.token, html)
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertNotIn('__CSRF_TOKEN__', html)

    def test_api_rejects_missing_token_foreign_origin_and_rebinding_host(self) -> None:
        self.assertEqual(self.request('GET', '/api/overview')[0], 403)
        auth = {'X-PG-Token': self.app.token}
        self.assertEqual(self.request('GET', '/api/overview', headers={**auth, 'Origin': 'https://evil.example'})[0], 403)
        self.assertEqual(self.request('GET', '/api/overview', headers={**auth, 'Host': 'evil.example'})[0], 403)
        self.assertEqual(self.request('GET', '/api/overview', headers=auth)[0], 200)

    def test_arbitrary_command_and_non_json_inputs_do_not_dispatch(self) -> None:
        auth = {'X-PG-Token': self.app.token}
        with mock.patch.object(self.app.bridge, 'call_supervisor') as call:
            code, _, _ = self.request('POST', '/api/actions', {'action': 'host_exec', 'argv': ['git', 'commit']}, auth)
            self.assertEqual(code, 400)
            call.assert_not_called()
        self.assertEqual(self.request('POST', '/api/actions', [], auth)[0], 400)
        self.assertEqual(self.request('POST', '/api/actions', {'action': []}, auth)[0], 400)
        self.assertEqual(self.request('POST', '/api/actions', {'action': 'verify', 'slot': '../escape'}, auth)[0], 400)
        self.assertEqual(self.request('GET', '/../../etc/passwd', headers=auth)[0], 404)

    def test_oversized_payload_is_rejected_before_dispatch(self) -> None:
        # Send only headers: the server must reject before reading the body.
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        try:
            conn.putrequest('POST', '/api/actions')
            conn.putheader('X-PG-Token', self.app.token)
            conn.putheader('Content-Type', 'application/json')
            conn.putheader('Content-Length', '270000')
            conn.endheaders()
            self.assertEqual(conn.getresponse().status, 413)
        finally:
            conn.close()

    def test_serialized_jobs_bound_output_and_expose_failure(self) -> None:
        entered, release = threading.Event(), threading.Event()
        repo = self.root / 'repo'
        repo.mkdir()
        sh_git(['init', '-b', 'main'], cwd=repo)
        sh_git(['config', 'user.name', 'Test'], cwd=repo)
        sh_git(['config', 'user.email', 'test@example.invalid'], cwd=repo)
        (repo / 'a.py').write_text('x = 1\n')
        sh_git(['add', '.'], cwd=repo)
        sh_git(['commit', '-m', 'init'], cwd=repo)
        _, ctl, st = provision_workspace_slot(repo, self.app.ws_root, self.app.st_root, 'feat/demo', 'demo')
        ctl.mkdir(parents=True, exist_ok=True)
        st.mkdir(parents=True, exist_ok=True)
        def execute(*args, **kwargs):
            entered.set()
            release.wait(5)
            return 1, 'failed\n' + ('x' * 100000)
        with mock.patch.object(self.app.bridge, 'call_slot', side_effect=execute):
            first = self.app.submit({'action': 'verify', 'slot': 'demo'})
            self.assertTrue(entered.wait(3))
            with self.assertRaisesRegex(ValueError, 'BUSY'):
                self.app.submit({'action': 'verify', 'slot': 'demo'})
            release.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                job = next(j for j in self.app.jobs() if j['id'] == first['id'])
                if job['status'] == 'failed':
                    break
                time.sleep(.02)
            self.assertEqual(job['status'], 'failed')
            self.assertLess(len(job['output']), 20000)


class TestDashboardEvidence(unittest.TestCase):
    @unittest.skipIf(os.name == 'nt', 'Windows uses final-handle path validation')
    def test_missing_safe_read_capability_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            (root / 'data').write_bytes(b'safe')
            with mock.patch('os.supports_dir_fd', set()):
                with self.assertRaisesRegex(ValueError, 'unavailable'):
                    read_bounded(root, root / 'data')

    @unittest.skipUnless(os.open in os.supports_dir_fd, 'requires descriptor-relative file access')
    def test_directory_swap_during_read_cannot_escape_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            ws, outside = root / 'ws', root / 'outside'
            ctl = ws / 'demo' / 'ctl'
            ctl.mkdir(parents=True)
            outside.mkdir()
            (ctl / 'state.json').write_bytes(b'safe')
            (outside / 'state.json').write_bytes(b'PRIVATE_SENTINEL')
            original_open = os.open
            moved = ctl.with_name('original')
            def swap_open(path, *args, **kwargs):
                if pathlib.Path(path).name == 'state.json':
                    ctl.rename(moved)
                    ctl.symlink_to(outside, target_is_directory=True)
                    try:
                        return original_open(path, *args, **kwargs)
                    finally:
                        ctl.unlink()
                        moved.rename(ctl)
                return original_open(path, *args, **kwargs)
            with mock.patch('os.open', side_effect=swap_open) as patched:
                # Retain capability detection while substituting the deterministic race.
                with mock.patch('os.supports_dir_fd', os.supports_dir_fd | {patched}):
                    self.assertEqual(read_bounded(ws, ctl / 'state.json'), b'safe')

    def test_stale_pass_and_symlinked_slot_are_not_reported_as_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            repo = root / 'repo'
            repo.mkdir()
            sh_git(['init', '-b', 'main'], cwd=repo)
            sh_git(['config', 'user.name', 'Test'], cwd=repo)
            sh_git(['config', 'user.email', 'test@example.invalid'], cwd=repo)
            (repo / 'a.py').write_text('x = 1\n')
            sh_git(['add', '.'], cwd=repo)
            sh_git(['commit', '-m', 'init'], cwd=repo)
            app = DashboardApp(root / 'ws', root / 'state')
            try:
                wt, ctl, st = provision_workspace_slot(repo, app.ws_root, app.st_root, 'feat/demo', 'demo')
                ctl.mkdir(parents=True, exist_ok=True)
                st.mkdir(parents=True, exist_ok=True)
                (st / 'slot_config.json').write_text(json.dumps({'verify_cmd': 'python -m unittest'}))
                (st / 'verify_state.json').write_text(json.dumps({'status':'PASS','tree_hash':'old-tree','workspace':str(wt),'verify_cmd':'python -m unittest','recipe_id':'full'}))
                detail = app.slot_detail('demo')
                self.assertFalse(detail['verification']['current'])
                self.assertEqual(detail['verification']['status'], 'STALE')
                self.assertEqual(detail['review']['feedback_revision'], hashlib.sha256(b'').hexdigest())
                try:
                    (app.ws_root / 'escape').symlink_to(root, target_is_directory=True)
                except OSError:
                    pass  # Windows users without symlink privileges still cover path validation above.
                else:
                    with self.assertRaises(ValueError):
                        app.slot_detail('escape')
            finally:
                app.close()


if __name__ == '__main__':
    unittest.main()
