"""A single expiring challenge for the supervisor tool round trip."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from .desktop_state import read_state
from .git_ops import ensure_safe_ctl_path, safe_ctl_write_json
from .platform_compat import lock_file


_DIRECTORY = 'connection-probe-v1'
_RECORD = 'current.json'
_RECORD_LIMIT = 4096
_TTL = 15 * 60
_CHANNEL = 'supervisor'
_PROBE_ID = re.compile(r'[0-9a-f]{32}')
_SECRET = re.compile(r'[0-9a-f]{64}')
_VERSION = re.compile(r'[A-Za-z0-9][A-Za-z0-9 ._+\-]{0,79}')
_PROTOCOL = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+\-]{0,79}')
_PHASES = {'respond': 'awaiting-response', 'confirm': 'awaiting-confirmation', 'passed': 'roundtrip-passed'}
_RECORD_FIELDS = {'channel', 'probe_id', 'phase', 'started_at', 'expires_at', 'gemini_version'}
_CLIENT_FIELDS = {'transport', 'client_version', 'client_protocol'}


def _matches(pattern: re.Pattern, value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode('ascii')).hexdigest()


def _root(path: Path) -> Path:
    path = path.absolute()
    if path.resolve() != path:
        raise ValueError('Connection probe roots must be canonical, link-free paths.')
    return path


def _private(info: os.stat_result) -> bool:
    return os.name != 'posix' or (info.st_uid == os.getuid() and info.st_mode & 0o077 == 0)


def _private_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and _private(info)


def _directory(state_root: Path, create: bool = False) -> Path:
    root = _root(state_root)
    directory = ensure_safe_ctl_path(root, root / _DIRECTORY)
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        info = directory.lstat()
    except FileNotFoundError:
        if create:
            raise
        return directory
    if not stat.S_ISDIR(info.st_mode) or not _private(info):
        raise ValueError('Connection probe directory must be private.')
    return directory


@contextmanager
def _locked(directory: Path):
    lock = ensure_safe_ctl_path(directory, directory / 'probe.lock')
    flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(lock, flags, 0o600), 'r+b') as handle:
        if not _private_file(os.fstat(handle.fileno())):
            raise ValueError('Connection probe lock must be a private regular file.')
        lock_file(handle)
        yield


def _record_path(directory: Path) -> Path:
    path = ensure_safe_ctl_path(directory, directory / _RECORD)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if not _private_file(info):
        raise ValueError('Connection probe record must be a private regular file.')
    return path


def _load(directory: Path) -> dict:
    _record_path(directory)
    record = read_state(directory, _RECORD, _RECORD_LIMIT)
    if not record:
        return {}
    phase = record.get('phase')
    stage_field = 'completed_at' if phase == 'passed' else 'proof_digest'
    started = record.get('started_at')
    expires = record.get('expires_at')
    completed = record.get('completed_at')
    version = record.get('gemini_version')
    # Legacy v1 records deliberately remain readable without migration.
    client_fields = _CLIENT_FIELDS if record.keys() & _CLIENT_FIELDS else set()
    if (record.keys() != _RECORD_FIELDS | {stage_field} | client_fields or record['channel'] != _CHANNEL
            or not isinstance(phase, str) or phase not in _PHASES
            or not _matches(_PROBE_ID, record.get('probe_id'))
            or version is not None and not _matches(_VERSION, version)
            or type(started) not in (int, float) or type(expires) not in (int, float)
            or not 0 <= started < expires < float('inf') or expires != started + _TTL):
        raise ValueError('Invalid connection probe metadata.')
    if client_fields:
        transport = record['transport']
        if (transport not in ('mailbox', 'native-shell')
                or transport == 'native-shell' and (
                    not _matches(_VERSION, record['client_version'])
                    or not _matches(_PROTOCOL, record['client_protocol']))
                or transport == 'mailbox' and (record['client_version'] is not None or record['client_protocol'] is not None)):
            raise ValueError('Invalid connection probe client metadata.')
    if phase == 'passed':
        if type(completed) not in (int, float) or not started <= completed < expires:
            raise ValueError('Invalid connection probe completion time.')
    elif not _matches(_SECRET, record.get('proof_digest')):
        raise ValueError('Invalid connection probe proof.')
    return record


def _save(directory: Path, record: dict) -> None:
    safe_ctl_write_json(directory, _record_path(directory), record, mode=0o600)


def _mailbox_step(workspaces_root: Path, probe_id: str, operation: str, **field: str) -> dict:
    request_id = f'probe_{probe_id}_{operation}'
    ctl = workspaces_root / '_supervisor' / 'ctl'
    request = ensure_safe_ctl_path(workspaces_root, ctl / 'requests' / f'req_{request_id}.json')
    response = ensure_safe_ctl_path(workspaces_root, ctl / 'responses' / f'res_{request_id}.md')
    return {
        operation + '_request_path': str(request),
        operation + '_response_path': str(response),
        operation + '_payload': dict(request_id=request_id, action='connection_probe', op=operation,
                                     probe_id=probe_id, **field),
    }


def _native_step(workspaces: Path, operation: str, payload: dict) -> dict:
    ctl = workspaces / '_supervisor' / 'ctl'
    executable = ensure_safe_ctl_path(workspaces, ctl / 'bin' / 'pure_gemini_client.py')
    base = ['/usr/bin/python3', '-I', '-B', str(executable)]
    call = shlex.join(base + ['call', '--ctl', str(ctl), '--wait', '5'])
    query = ['--ctl', str(ctl), '--request-id', payload['request_id'], '--action', 'connection_probe']
    return {
        operation + '_command': call + " <<'PURE_GEMINI_JSON'\n" + json.dumps(payload, ensure_ascii=False)
                                + '\nPURE_GEMINI_JSON',
        operation + '_wait_command': shlex.join(base + ['wait'] + query + ['--wait', '5']),
        operation + '_status_command': shlex.join(base + ['status'] + query),
    }


def _metadata(record: dict) -> dict:
    # Transport is the configured instructions, not an authenticated observation
    # of the caller. Either set of nonces can also be submitted by a local script.
    return dict(transport=record.get('transport', 'mailbox'),
                client_version=record.get('client_version'), client_protocol=record.get('client_protocol'),
                identity_authenticated=False, shell_execution_authenticated=False)


def _phase_state(record: dict) -> str:
    if record['phase'] == 'passed' and record.get('transport') == 'native-shell':
        return 'native-roundtrip-passed'
    return _PHASES[record['phase']]


def begin_probe(workspaces_root: Path, state_root: Path, gemini_version: str | None, *,
                transport: str = 'mailbox', client_version: str | None = None,
                client_protocol: str | None = None) -> dict:
    if transport not in ('mailbox', 'native-shell'):
        raise ValueError('Connection probe transport must be mailbox or native-shell.')
    if transport == 'native-shell' and (not _matches(_VERSION, client_version) or not _matches(_PROTOCOL, client_protocol)):
        raise ValueError('Native connection probe requires known client version and protocol.')
    workspaces = _root(workspaces_root)
    state = _root(state_root)
    if workspaces == state or workspaces in state.parents or state in workspaces.parents:
        raise ValueError('Connection probe public and private roots must be disjoint.')
    if not str(workspaces).isprintable() or len(os.fsencode(workspaces)) > 1024:
        raise ValueError('Connection probe workspace path cannot be included in the instructions.')
    probe_id, challenge = secrets.token_hex(16), secrets.token_hex(32)
    version = gemini_version if _matches(_VERSION, gemini_version) else None
    steps = {
        **_mailbox_step(workspaces, probe_id, 'respond', challenge=challenge),
        **_mailbox_step(workspaces, probe_id, 'confirm', response_nonce='<response_nonce>'),
    }
    instructions = '\n'.join((
        f'请使用 Gemini 的关联文件夹工具，在已授权的目录 {workspaces} 中完成 Pure Gemini 接入自检。',
        '请在 15 分钟内完成以下两步。每次提交后等待后台服务写入对应回执，直到回执出现或测试过期。',
        '',
        '1. 将下面的 JSON 写入这个请求文件。',
        steps['respond_request_path'],
        json.dumps(steps['respond_payload'], ensure_ascii=False),
        '读取这个回执。确认 EXIT 为 0，从回执的 JSON 提取 response_nonce。',
        steps['respond_response_path'],
        '',
        '2. 用刚从回执读取的值替换 <response_nonce>，将下面的 JSON 写入这个确认请求文件。',
        steps['confirm_request_path'],
        json.dumps(steps['confirm_payload'], ensure_ascii=False),
        '读取这个确认回执，报告 EXIT 和 state。回执由后台服务生成。',
        steps['confirm_response_path'],
    ))
    metadata = dict(transport=transport,
                    client_version=client_version if transport == 'native-shell' else None,
                    client_protocol=client_protocol if transport == 'native-shell' else None)
    if transport == 'native-shell':
        steps.update(_native_step(workspaces, 'respond', steps['respond_payload']))
        steps.update(_native_step(workspaces, 'confirm', steps['confirm_payload']))
        instructions = '\n'.join((
            f'请在 Gemini Tasks 中使用原生 Shell，在已授权目录 {workspaces} 完成 Pure Gemini 接入自检。',
            '两步必须在 15 分钟内完成。命令仅调用授权目录中的独立客户端，不需要打开私有状态目录。',
            '此次结果仅证明配置对应的双随机值往返，不认证调用者身份，也不证明实际使用了 Shell。',
            '',
            '1. 运行以下命令，JSON 通过标准输入传入。',
            steps['respond_command'],
            '读取 stdout JSON：仅当 state=completed 且 backend_exit=0，解析 summary 中的 JSON 并提取 response_nonce。',
            '等待超时（result_unconfirmed/退出码3）或调用中断不等于任务失败；只能按同一 ID 续查，不重发 call，也不换 ID。',
            steps['respond_wait_command'],
            '也可立即查询一次：',
            steps['respond_status_command'],
            '若出现协议不匹配或权限错误，报告原错误并停止；不得扩大目录授权或自动改用其他通道重投。',
            '',
            '2. 将 <response_nonce> 替换为刚从成功结果读取的新值，再运行确认命令。',
            steps['confirm_command'],
            '确认请求同样只能按原 ID 续查：',
            steps['confirm_wait_command'],
            '报告 stdout 中的 state、backend_exit 及 summary 内的最终 state。成功应为 native-roundtrip-passed。',
        ))
    directory = _directory(state, create=True)
    with _locked(directory):
        started = time.time()
        expires = started + _TTL
        record = dict(channel=_CHANNEL, probe_id=probe_id, phase='respond', started_at=started, expires_at=expires,
                      gemini_version=version, proof_digest=_digest(challenge))
        if transport == 'native-shell':
            record.update(metadata)
        _save(directory, record)
    return dict(state='awaiting-response', probe_id=probe_id, challenge=challenge, gemini_version=version,
                expires_at=expires, channel=_CHANNEL, instructions=instructions, **_metadata(record), **steps)


def handle_probe(payload: dict, state_root: Path) -> tuple[int, str]:
    if not isinstance(payload, dict) or len(payload) != 3:
        return 1, 'INVALID_CONNECTION_PROBE: Invalid request fields.'
    operation = payload.get('op')
    if operation not in ('respond', 'confirm'):
        return 1, 'INVALID_CONNECTION_PROBE: Expected respond or confirm.'
    probe_id = payload.get('probe_id')
    proof = payload.get('challenge' if operation == 'respond' else 'response_nonce')
    if not _matches(_PROBE_ID, probe_id) or not _matches(_SECRET, proof):
        return 1, 'INVALID_CONNECTION_PROBE: Invalid probe ID or proof.'
    try:
        directory = _directory(state_root)
        with _locked(directory):
            record = _load(directory)
            if not record or record['probe_id'] != probe_id:
                return 1, 'CONNECTION_PROBE_NOT_CURRENT: Start a new connection test.'
            now = time.time()
            if not record['started_at'] <= now < record['expires_at']:
                return 1, 'CONNECTION_PROBE_EXPIRED: Start a new connection test.'
            if record['phase'] != operation:
                return 1, 'CONNECTION_PROBE_WRONG_STAGE: This step is out of order or was already used.'
            if not hmac.compare_digest(record['proof_digest'], _digest(proof)):
                return 1, 'CONNECTION_PROBE_WRONG_PROOF: Check the active challenge or response nonce.'
            if operation == 'respond':
                nonce = secrets.token_hex(32)
                record.update(phase='confirm', proof_digest=_digest(nonce))
                _save(directory, record)
                return 0, json.dumps(dict(state='awaiting-confirmation', probe_id=probe_id,
                                         response_nonce=nonce, **_metadata(record)))
            record.pop('proof_digest')
            record.update(phase='passed', completed_at=now)
            _save(directory, record)
            return 0, json.dumps(dict(state=_phase_state(record), probe_id=probe_id, channel=_CHANNEL,
                                     **_metadata(record)))
    except FileNotFoundError:
        return 1, 'CONNECTION_PROBE_NOT_CURRENT: Start a new connection test.'
    except BlockingIOError:
        return 1, 'CONNECTION_PROBE_BUSY: Retry the connection test with a fresh request ID.'
    except (OSError, ValueError, RuntimeError):
        return 1, 'CONNECTION_PROBE_UNAVAILABLE: Unable to read or update private probe state.'


def probe_status(state_root: Path, gemini_version: str | None, *, client_version: str | None = None,
                 client_protocol: str | None = None) -> dict:
    try:
        record = _load(_directory(state_root))
    except (OSError, ValueError, RuntimeError):
        return dict(state='unavailable', identity_authenticated=False)
    if not record:
        return dict(state='not-verified', identity_authenticated=False)
    phase = record['phase']
    state = _phase_state(record)
    if phase != 'passed' and not record['started_at'] <= time.time() < record['expires_at']:
        state = 'expired'
    if phase == 'passed':
        recorded_version = record['gemini_version']
        if recorded_version is None or not _matches(_VERSION, gemini_version):
            state = 'host-version-unknown'
        elif recorded_version != gemini_version:
            state = 'host-version-changed'
        elif record.get('transport') == 'native-shell':
            if not _matches(_VERSION, client_version) or not _matches(_PROTOCOL, client_protocol):
                state = 'client-version-unknown'
            elif record['client_version'] != client_version or record['client_protocol'] != client_protocol:
                state = 'client-version-changed'
    return dict(state=state, result=_phase_state(record), probe_id=record['probe_id'], channel=record['channel'],
                gemini_version=record['gemini_version'], started_at=record['started_at'], expires_at=record['expires_at'],
                completed_at=record.get('completed_at'), **_metadata(record))
