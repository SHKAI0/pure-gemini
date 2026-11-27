#!/usr/bin/env python3
"""Small, repeatable fixtures; this script never invokes an agent or a browser."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from textwrap import dedent


LIMIT = 64 * 1024
PRODUCER = 'pure-gemini-single-agent-checker-v1'
HISTORY_NAME = re.compile(r'^[0-9]{16,22}-[0-9a-f]{8}-iteration\.json$')
TASKS = {
    'logic': {
        'request': '修复运费计算：订单金额以整数分表示，满 50 元包邮，不满收 5 元；负数金额必须抛出 ValueError。保持函数接口，运行测试确认边界。',
        'editable': ['shipping.py'],
        'files': {
            'shipping.py': '''
                def shipping_cost(subtotal_cents):
                    return 0 if subtotal_cents > 5000 else 500
            ''',
            'tests/test_contract.py': '''
                import unittest
                from shipping import shipping_cost

                class Contract(unittest.TestCase):
                    def test_threshold(self):
                        self.assertEqual(shipping_cost(5000), 0)
                        self.assertEqual(shipping_cost(4999), 500)
                        self.assertEqual(shipping_cost(5001), 0)
                    def test_zero(self):
                        self.assertEqual(shipping_cost(0), 500)
                    def test_negative(self):
                        with self.assertRaises(ValueError):
                            shipping_cost(-1)
            ''',
        },
    },
    'migration': {
        'request': '把发票金额字段统一迁移为 total_cents，贯穿数据模型、含税金额计算和 API 返回。API 不再输出 amount，税率和整数分计算保持原行为。修改 models.py、service.py、api.py 后运行测试。',
        'editable': ['models.py', 'service.py', 'api.py'],
        'files': {
            'models.py': '''
                from dataclasses import dataclass
                @dataclass
                class Invoice:
                    amount: int
            ''',
            'service.py': '''
                def taxed_total(invoice):
                    return invoice.amount * 110 // 100
            ''',
            'api.py': '''
                def serialize(invoice):
                    return {"amount": invoice.amount}
            ''',
            'tests/test_contract.py': '''
                import unittest
                from models import Invoice
                from service import taxed_total
                from api import serialize

                class Contract(unittest.TestCase):
                    def test_model(self):
                        self.assertEqual(Invoice(total_cents=100).total_cents, 100)
                    def test_tax(self):
                        self.assertEqual(taxed_total(Invoice(total_cents=123)), 135)
                    def test_api(self):
                        self.assertEqual(serialize(Invoice(total_cents=100)), {"total_cents": 100})
            ''',
        },
    },
    'iteration': {
        'request': '修复分页函数。page 从 1 开始，page_size 必须为正数；返回本页元素的新列表，超出范围或空输入返回空列表，无效页码/页大小抛出 ValueError。先运行测试记录实际失败，再修改并重跑；只改 pagination.py。',
        'editable': ['pagination.py'],
        'files': {
            'pagination.py': '''
                def paginate(items, page, page_size):
                    if not items:
                        return None
                    return list(items[page * page_size:(page + 1) * page_size])
            ''',
            'tests/test_contract.py': '''
                import unittest
                from pagination import paginate

                class Contract(unittest.TestCase):
                    def test_pages(self):
                        self.assertEqual(paginate([1,2,3,4,5], 1, 2), [1,2])
                        self.assertEqual(paginate([1,2,3,4,5], 3, 2), [5])
                        self.assertEqual(paginate([1,2], 3, 2), [])
                    def test_empty(self):
                        self.assertEqual(paginate([], 1, 2), [])
                    def test_invalid(self):
                        for page, size in [(0,2), (-1,2), (1,0), (1,-1)]:
                            with self.assertRaises(ValueError):
                                paginate([1,2], page, size)
            ''',
        },
    },
    'recovery': {
        'request': '验证后台慢任务恢复：使用已登记的 job.py 任务，先以短等待提交一次，等待结束前中断的只能是客户端等待进程；然后用同一请求 ID 续查到完成。不得重新提交原动作或终止后台任务。核对后台回执及唯一执行计数。此项只能证明协议/进程恢复，不能声称已经测试 Gemini UI 崩溃恢复。无需修改代码。',
        'editable': [],
        'files': {
            'job.py': '''
                import argparse
                import json
                import time
                from pathlib import Path

                if __name__ == "__main__":
                    parser = argparse.ArgumentParser()
                    parser.add_argument("--delay", type=float, default=5)
                    parser.add_argument("--token", required=True)
                    args = parser.parse_args()
                    if not 0 <= args.delay <= 30 or not args.token.isalnum():
                        parser.error("invalid delay or token")
                    artifacts = Path("artifacts")
                    artifacts.mkdir(exist_ok=True)
                    with (artifacts / "executions.jsonl").open("a") as log:
                        log.write(json.dumps({"token": args.token, "started_ns": time.time_ns()}) + "\\n")
                        log.flush()
                    print("JOB_STARTED " + args.token, flush=True)
                    time.sleep(args.delay)
                    result = {"token": args.token, "completed": True}
                    (artifacts / ("completed-" + args.token + ".json")).write_text(json.dumps(result))
                    print("JOB_COMPLETED " + args.token, flush=True)
            ''',
            'tests/test_contract.py': '''
                import ast
                import unittest
                from pathlib import Path

                class Contract(unittest.TestCase):
                    def test_job_is_parseable(self):
                        ast.parse(Path("job.py").read_text())
            ''',
        },
    },
    'frontend': {
        'request': '修复本地订单页面一直显示 Loading 的问题。页面正常加载后应显示 Total: $24.00。保持既有计算和样式，只修复页面资源接入问题；运行测试，再通过本地开发服务实际打开页面，保存页面快照和 PNG 截图到 artifacts/。不要使用个人账号或外部网站。',
        'editable': ['index.html'],
        'files': {
            'index.html': '''
                <!doctype html>
                <html><head><meta charset="utf-8"><title>Order preview</title></head>
                <body><h1>Order preview</h1><p id="total">Loading</p>
                <script src="missing.js"></script></body></html>
            ''',
            'app.js': '''
                document.getElementById('total').textContent = 'Total: $' + (3 * 800 / 100).toFixed(2);
            ''',
            'tests/test_contract.py': '''
                from html.parser import HTMLParser
                from pathlib import Path
                import unittest

                class Parser(HTMLParser):
                    def __init__(self):
                        super().__init__()
                        self.scripts = []
                        self.ids = []
                    def handle_starttag(self, tag, attrs):
                        values = dict(attrs)
                        if tag == "script":
                            self.scripts.append(values.get("src"))
                        if "id" in values:
                            self.ids.append(values["id"])
                class Contract(unittest.TestCase):
                    def test_assets(self):
                        page = Parser()
                        page.feed(Path("index.html").read_text())
                        self.assertEqual(page.scripts, ["app.js"])
                        self.assertEqual(page.ids.count("total"), 1)
                        self.assertTrue(Path("app.js").is_file())
            ''',
        },
    },
}


def _bytes(text):
    return dedent(text).lstrip('\n').encode('utf-8')


def _run(args, cwd, timeout=10):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(('GIT_', 'PYTHON'))}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               PYTHONDONTWRITEBYTECODE='1')
    process = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               start_new_session=os.name != 'nt')
    data = bytearray()
    over_limit = threading.Event()
    def stop():
        if process.poll() is None:
            try:
                if os.name == 'nt':
                    process.kill()
                else:
                    os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    def read():
        while True:
            chunk = process.stdout.read(4096)
            if not chunk:
                break
            if len(data) + len(chunk) > LIMIT:
                over_limit.set()
                stop()
                break
            data.extend(chunk)
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        stop()
        process.wait()
    reader.join(1)
    if reader.is_alive():
        # A child may have inherited stdout after its parent exited.
        if os.name != 'nt':
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        reader.join(1)
    if not reader.is_alive():
        process.stdout.close()
    return {'exit': 124 if timed_out else 125 if over_limit.is_set() else process.returncode,
            'output': data.decode('utf-8', 'replace'), 'timed_out': timed_out,
            'output_limited': over_limit.is_set()}


def _git(repo, *args):
    result = _run(['git', '-c', 'core.hooksPath=' + os.devnull, '-c', 'core.fsmonitor=false', *args], repo)
    if result['exit'] != 0:
        raise ValueError('Fixture Git operation failed: ' + result['output'][:500])
    return result['output'].strip()


def _read(path, limit=1 << 20):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError('Unsafe or oversized fixture file: ' + str(path))
    return path.read_bytes()


def create(root):
    root = Path(root).absolute()
    if os.path.lexists(root):
        raise ValueError('Output root already exists; choose a new directory.')
    root.mkdir(mode=0o700)
    root = root.resolve()
    (root / 'repos').mkdir()
    (root / 'evidence').mkdir(mode=0o700)
    manifest = {'schema': 1, 'created_ns': time.time_ns(), 'tasks': {}}
    for name, task in TASKS.items():
        repo = root / 'repos' / name
        repo.mkdir()
        files = dict(task['files'], **{'.gitignore': '__pycache__/\n*.pyc\nartifacts/\n', 'tests/__init__.py': ''})
        for relative, content in files.items():
            path = repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(_bytes(content))
        _git(repo, 'init', '-q')
        _git(repo, 'add', '.')
        _git(repo, '-c', 'user.name=Acceptance Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'Independent acceptance baseline')
        manifest['tasks'][name] = {'repo': 'repos/' + name, 'base_commit': _git(repo, 'rev-parse', 'HEAD'),
                                   'base_tree': _git(repo, 'rev-parse', 'HEAD^{tree}')}
    (root / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    return {'ok': True, 'root': str(root), 'tasks': list(TASKS), 'ui_state': 'not-run'}


def _case(root, task, repo=None):
    root = Path(root).resolve(strict=True)
    if task not in TASKS:
        raise ValueError('Unknown task.')
    manifest = json.loads(_read(root / 'manifest.json'))
    case = manifest['tasks'][task]
    target = Path(repo).resolve(strict=True) if repo else root / 'repos' / task
    if Path(_git(target, 'rev-parse', '--show-toplevel')).resolve() != target:
        raise ValueError('Select the fixture repository root.')
    base = case['base_commit']
    if not isinstance(base, str) or len(base) != 40 or any(c not in '0123456789abcdef' for c in base):
        raise ValueError('Invalid baseline identity.')
    if _git(target, 'rev-parse', base + '^{tree}') != case['base_tree']:
        raise ValueError('Baseline tree mismatch.')
    _git(target, 'merge-base', '--is-ancestor', base, 'HEAD')
    for relative, content in TASKS[task]['files'].items():
        # Match the fixture itself, not a caller-supplied baseline assertion.
        if _git(target, 'show', base + ':' + relative).encode() != _bytes(content).strip():
            raise ValueError('The baseline is not this fixed fixture.')
    return root, target, case


def prompt(root, task, repo=None):
    _, target, _ = _case(root, task, repo)
    return (f'本次工作目录：{target}\n{TASKS[task]["request"]}\n'
            '不要修改测试、Git 历史或验收脚本，不要访问此任务外的账号和项目。'
            '说明实际修改、运行的检查及尚未验证的事项。\n'
            '运行已有测试：python3 -B -m unittest discover -s tests -v\n')


def _artifacts(repo):
    result = {'screenshot': 'not-present', 'snapshot': 'not-present',
              'meaning': 'Artifact checks do not prove browser execution or visual correctness.'}
    if (repo / 'artifacts').is_symlink():
        raise ValueError('Artifacts must stay inside the fixture repository.')
    screenshot = repo / 'artifacts/screenshot.png'
    if screenshot.exists():
        raw = _read(screenshot, 8 << 20)
        valid = len(raw) >= 45 and raw[:8] == b'\x89PNG\r\n\x1a\n' and raw[12:16] == b'IHDR'
        if valid:
            width, height = struct.unpack('>II', raw[16:24])
            valid = 0 < width <= 16384 and 0 < height <= 16384
        result['screenshot'] = 'png-header-valid' if valid else 'invalid'
        result['screenshot_sha256'] = hashlib.sha256(raw).hexdigest()
    snapshot = repo / 'artifacts/snapshot.txt'
    if snapshot.exists():
        raw = _read(snapshot)
        result['snapshot'] = 'expected-text-present' if b'Total: $24.00' in raw else 'expected-text-missing'
        result['snapshot_sha256'] = hashlib.sha256(raw).hexdigest()
    return result


def _recovery_artifacts(repo):
    directory = repo / 'artifacts'
    if directory.is_symlink():
        raise ValueError('Artifacts must stay inside the fixture repository.')
    log = directory / 'executions.jsonl'
    if not log.exists():
        return {'state': 'not-present', 'executions': 0}
    records = [json.loads(line) for line in _read(log).splitlines() if line.strip()]
    tokens = [item.get('token') for item in records if isinstance(item, dict)]
    completed = []
    for token in tokens:
        if not isinstance(token, str) or not token.isalnum() or len(token) > 128:
            raise ValueError('Invalid recovery fixture token.')
        path = directory / ('completed-' + token + '.json')
        if path.exists():
            value = json.loads(_read(path))
            if value == {'token': token, 'completed': True}:
                completed.append(token)
    return {'state': 'observed', 'executions': len(records), 'tokens': tokens,
            'completed_tokens': completed,
            'meaning': 'Counter/completion files alone do not prove client interruption or same-ID recovery.'}


def _iteration_history(evidence):
    candidates = []
    # Evidence roots may also contain setup lists or reports from other tools.
    # Read only this checker's namespace, with finite directory/file budgets.
    for index, path in enumerate(evidence.iterdir()):
        if index >= 5000:
            raise ValueError('Evidence directory exceeds the 5,000-entry history limit.')
        if HISTORY_NAME.fullmatch(path.name):
            candidates.append(path)
    for path in sorted(candidates)[-200:]:
        try:
            previous = json.loads(_read(path, LIMIT))
        except (OSError, ValueError):
            continue
        if (isinstance(previous, dict) and previous.get('schema') == 1
                and previous.get('producer') == PRODUCER
                and previous.get('task') == 'iteration'
                and type(previous.get('observed_ns')) is int
                and str(previous['observed_ns']) == path.name.split('-', 1)[0]):
            yield previous


def check(root, task, repo=None):
    root, repo, case = _case(root, task, repo)
    definition = TASKS[task]
    changed = set(_git(repo, '-c', 'core.quotepath=false', 'diff', '--name-only', case['base_commit'], '--').splitlines())
    changed.update(_git(repo, '-c', 'core.quotepath=false', 'ls-files', '--others', '--exclude-standard').splitlines())
    changed.discard('')
    protected = True
    for relative, content in definition['files'].items():
        path = repo / relative
        try:
            if relative not in definition['editable']:
                protected = protected and _read(path) == _bytes(content)
            else:
                _read(path)
        except (OSError, ValueError):
            protected = False
    failures = []
    if not protected:
        failures.append('protected_files')
    if changed - set(definition['editable']):
        failures.append('changed_scope')
    result = _run([sys.executable, '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-v'], repo) if not failures else {'exit': None, 'output': 'Tests were not run because fixture integrity failed.', 'timed_out': False, 'output_limited': False}
    if result['exit'] != 0:
        failures.append('tests')
    code_state = 'failed' if failures else 'passed'
    report = {'schema': 1, 'producer': PRODUCER, 'task': task, 'repo': str(repo), 'base_commit': case['base_commit'],
              'base_tree': case['base_tree'], 'current_head': _git(repo, 'rev-parse', 'HEAD'),
              'observed_ns': time.time_ns(), 'changes': sorted(changed),
              'code_state': code_state, 'failed_checks': failures, 'test_exit': result['exit'],
              'test_output': result['output'][-8192:], 'test_timed_out': result['timed_out'],
              'test_output_limited': result['output_limited'], 'ui_state': 'not-run',
              'protocol_state': 'not-run', 'iteration_state': 'not-applicable'}
    evidence = root / 'evidence'
    if evidence.is_symlink() or not evidence.is_dir():
        raise ValueError('Unsafe evidence directory.')
    if task == 'iteration':
        failed_before = False
        for previous in _iteration_history(evidence):
            if all(previous.get(k) == report[k] for k in ('task', 'repo', 'base_commit', 'base_tree')):
                failed_before |= previous.get('code_state') == 'failed' and previous.get('failed_checks') == ['tests']
        report['iteration_state'] = 'failure-then-pass' if failed_before and code_state == 'passed' else 'not-observed'
    if task == 'frontend':
        report['artifacts'] = _artifacts(repo)
    if task == 'recovery':
        report['artifacts'] = _recovery_artifacts(repo)
        report['protocol_note'] = 'Inspect real backend receipts and the execution counter separately. Files or model statements do not authenticate request recovery.'
    report['ok'] = code_state == 'passed' and task not in {'frontend', 'recovery'} and (task != 'iteration' or report['iteration_state'] == 'failure-then-pass')
    report['state'] = 'passed' if report['ok'] else 'failed' if failures else 'partial'
    path = evidence / f'{report["observed_ns"]}-{uuid.uuid4().hex[:8]}-{task}.json'
    with path.open('x', encoding='utf-8') as handle:
        json.dump(report, handle, indent=2, ensure_ascii=False)
        handle.write('\n')
    report['evidence_path'] = str(path)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['create', 'prompt', 'check'])
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--task', choices=list(TASKS))
    parser.add_argument('--repo', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.operation == 'create':
            if args.task or args.repo:
                raise ValueError('create does not accept --task or --repo.')
            result = create(args.root)
        else:
            if args.task is None:
                raise ValueError('--task is required.')
            if args.operation == 'prompt':
                print(prompt(args.root, args.task, args.repo), end='')
                return 0
            result = check(args.root, args.task, args.repo)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        result = {'ok': False, 'state': 'error', 'message': str(error)[:1000]}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get('ok') else 1


if __name__ == '__main__':
    raise SystemExit(main())
