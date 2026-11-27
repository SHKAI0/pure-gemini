#!/usr/bin/env python3
"""Disposable native-Shell/mailbox probe; never operates on a user's repository.

setup creates a new directory; serve owns only its child runners. Connect only
the printed workspace path in Gemini, not the private or source directories.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import time

SOURCE = Path(__file__).resolve().parents[1]
CASES = {"delay1": (1, 0), "delay5": (5, 0), "delay15": (15, 0), "failure": (1, 7)}
PROBE = '''import json, secrets, sys, time
from pathlib import Path
delay, code = int(sys.argv[1]), int(sys.argv[2])
started = time.time_ns()
nonce = secrets.token_hex(16)
time.sleep(delay)
event = dict(nonce=nonce, started_ns=started, ended_ns=time.time_ns(), exit_code=code)
with Path('.probe-events.jsonl').open('a') as out:
    out.write(json.dumps(event) + '\\n')
print(json.dumps(event), flush=True)
sys.exit(code)
'''


def setup(root: Path) -> dict:
    root.mkdir(parents=True, exist_ok=False)
    workspace = root / 'workspace'
    source = root / 'source'
    source.mkdir()
    (source / 'probe.py').write_text(PROBE)
    (source / '.gitignore').write_text('.probe-events.jsonl\n__pycache__/\n')
    def git(*args):
        subprocess.run(['git', '-C', str(source), *args], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    git('init', '-q', '-b', 'main')
    git('add', '.')
    git('-c', 'user.name=Probe', '-c', 'user.email=probe@example.invalid',
        'commit', '-qm', 'fixed probe fixture')
    for name in CASES:
        tree = workspace / name / 'worktree'
        tree.parent.mkdir(parents=True)
        git('worktree', 'add', '-q', '-b', 'probe/' + name, str(tree))
    (workspace / 'offline' / 'ctl' / 'requests').mkdir(parents=True)
    (workspace / 'offline' / 'ctl' / 'responses').mkdir()
    manifest = dict(root=str(root), workspace=str(workspace), cases=CASES,
                    created_ns=time.time_ns(), backend_source=str(SOURCE))
    (root / 'manifest.json').write_text(json.dumps(manifest, indent=2))
    return manifest


def serve(root: Path) -> None:
    if not (root / 'manifest.json').is_file():
        raise ValueError('Run setup first')
    children = []
    handles = []
    def stop(*_args):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    try:
        for name, (delay, code) in CASES.items():
            log = (root / (name + '.log')).open('ab')
            handles.append(log)
            argv = [sys.executable, '-B', str(SOURCE / 'pure_gemini_v4.py'), 'watch',
                    '--repo', str(root / 'workspace' / name / 'worktree'),
                    '--ctl', str(root / 'workspace' / name / 'ctl'),
                    '--state', str(root / 'private' / name),
                    '--workspaces-root', str(root / 'workspace'),
                    '--state-root', str(root / 'private'),
                    '--verify', shlex.join([sys.executable, 'probe.py', str(delay), str(code)]),
                    '--skip-startup-verify', '--quiet']
            children.append(subprocess.Popen(argv, stdout=log, stderr=log, start_new_session=True))
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if any(p.poll() is not None for p in children):
                raise RuntimeError('Probe runner exited; inspect bounded per-case logs')
            if all((root / 'workspace' / name / 'ctl' / 'HANDOFF.md').is_file() for name in CASES):
                break
            time.sleep(.1)
        else:
            raise RuntimeError('Probe runners did not become ready')
        print(json.dumps(dict(ready=True, root=str(root), pids=[p.pid for p in children])), flush=True)
        while all(p.poll() is None for p in children):
            time.sleep(.5)
    except KeyboardInterrupt:
        pass
    finally:
        for child in children:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGTERM)
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
        for handle in handles:
            handle.close()


def report(root: Path) -> dict:
    results = {}
    for name in CASES:
        events = root / 'workspace' / name / 'worktree' / '.probe-events.jsonl'
        rows = [json.loads(line) for line in events.read_text().splitlines()] if events.exists() else []
        receipts = list((root / 'private' / name / 'receipts').glob('*.json'))
        results[name] = dict(executions=len(rows), nonces=[r['nonce'] for r in rows],
                             receipts=len(receipts), durations_s=[round((r['ended_ns'] - r['started_ns']) / 1e9, 3) for r in rows])
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['setup', 'serve', 'report', 'copy-client'])
    parser.add_argument('--root', type=Path, required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    if args.mode == 'setup':
        print(json.dumps(setup(root), indent=2))
    elif args.mode == 'serve':
        serve(root)
    elif args.mode == 'copy-client':
        destination = root / 'workspace' / 'pure_gemini_client.py'
        if destination.exists():
            raise ValueError('Refusing to overwrite existing probe client')
        shutil.copy2(SOURCE / 'pure_gemini_client.py', destination)
        print(destination)
    else:
        print(json.dumps(report(root), indent=2))


if __name__ == '__main__':
    main()
