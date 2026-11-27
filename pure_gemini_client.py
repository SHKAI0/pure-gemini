#!/usr/bin/env python3
"""Folder-only mailbox client. Public receipts are results, never authentication.

This file intentionally imports no backend code, reads no private runner state,
and never executes requests itself. A timed-out wait leaves the request intact.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import time
import uuid

CLIENT_VERSION = '2'
PROTOCOL_VERSION = 'folder-receipt-v2'
MAX_INPUT = 64 * 1024
MAX_RECEIPT = 256 * 1024
MAX_INTENT = 4096
MAX_SUMMARY = 16 * 1024
MAX_OUTPUT = 24 * 1024
_IDENTIFIER = re.compile(r'[A-Za-z0-9_.-]{1,64}\Z')
_HASH = re.compile(r'[a-f0-9]{32}\Z')
_HEADER = re.compile(
    r'# (?:SUPERVISOR )?RECEIPT: `([A-Za-z0-9_.-]{1,64})` '
    r'\| ACTION: `([A-Za-z0-9_.-]{1,64})` \| EXIT: `(-?[0-9]{1,10})`\Z')


def _identity(request_id: str, action: str) -> None:
    if not all(isinstance(value, str) and _IDENTIFIER.fullmatch(value)
               for value in (request_id, action)):
        raise ValueError('request_id and action must be 1–64 ASCII identifier characters')


def _deadline(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or not 0 <= value <= 20:
        raise ValueError('wait must be a finite number from 0 to 20 seconds')
    return float(value)


def _ctl_path(ctl: Path) -> Path:
    path = Path(ctl)
    if not path.is_absolute() or '..' in path.parts or len(str(path).encode('utf-8')) > 4096:
        raise ValueError('ctl must be an absolute path without parent traversal (maximum 4096 bytes)')
    return path


@contextlib.contextmanager
def _mailbox(ctl: Path):
    """Pin ctl and its children without following links or reading parent directories."""
    required = (os.open, os.stat, os.link, os.unlink, os.mkdir)
    if not all(operation in os.supports_dir_fd for operation in required) or not hasattr(os, 'O_NOFOLLOW'):
        raise OSError('This client requires descriptor-relative no-follow filesystem operations')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    descriptors = []
    try:
        if sys.platform == 'darwin':
            # Public Darwin fcntl.h flag; older Python builds do not expose it.
            # The kernel rejects symlinks anywhere in the path in this one open.
            # Unsupported kernels fail explicitly; never weaken this to lstat+open.
            nofollow_any = getattr(os, 'O_NOFOLLOW_ANY', 0x20000000)
            # Darwin rejects combining O_NOFOLLOW_ANY with O_NOFOLLOW (EINVAL).
            current = os.open(str(ctl), (flags & ~os.O_NOFOLLOW) | nofollow_any)
            descriptors.append(current)
        else:
            current = os.open(ctl.anchor, flags)
            descriptors.append(current)
            for component in ctl.parts[1:]:
                current = os.open(component, flags, dir_fd=current)
                descriptors.append(current)
        requests = os.open('requests', flags, dir_fd=current)
        descriptors.append(requests)
        responses = os.open('responses', flags, dir_fd=current)
        descriptors.append(responses)
        yield requests, responses, current
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _exists(directory: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def _clip(value: str, limit: int) -> tuple[str, bool]:
    raw = value.encode('utf-8', errors='replace')
    return raw[:limit].decode('utf-8', errors='ignore'), len(raw) > limit


def _serialize(result: dict) -> bytes:
    return (json.dumps(result, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')


def _result(ctl: Path, request_id: str, action: str, state: str,
            summary: str, backend_exit: int | None = None, *, request_hash: str | None = None,
            submitted: bool | None = None) -> dict:
    text, clipped = _clip(summary, MAX_SUMMARY)
    result = {'request_id': request_id, 'action': action, 'state': state,
              'backend_exit': backend_exit, 'summary': text,
              'receipt_path': str(ctl / 'responses' / f'res_{request_id}.md'),
              'truncated': clipped, 'request_hash': request_hash,
              'submitted': True if state == 'completed' else submitted,
              'result_confirmed': state == 'completed'}
    # Control characters may expand sixfold in JSON, even when UTF-8 is bounded.
    while len(_serialize(result)) > MAX_OUTPUT and result['summary']:
        result['summary'] = result['summary'][:len(result['summary']) // 2]
        result['truncated'] = True
    return result


def _unconfirmed(ctl: Path, request_id: str, action: str, request_hash=None, submitted=None, reason='') -> dict:
    return _result(ctl, request_id, action, 'result_unconfirmed',
                   (reason + ' ' if reason else '') + 'No terminal result confirmed. The task may still run. '
                   'Use wait/status with the SAME request_id; do not resubmit or infer cancellation.',
                   request_hash=request_hash, submitted=submitted)


def _read(directory: int, name: str, limit: int = MAX_RECEIPT) -> bytes | None:
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK |
                             getattr(os, 'O_CLOEXEC', 0), dir_fd=directory)
    except FileNotFoundError:
        return None
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
            raise OSError('Mailbox record must be a bounded regular file with one link')
        chunks, length = [], 0
        while length <= limit:
            chunk = os.read(descriptor, min(65536, limit + 1 - length))
            if not chunk:
                break
            chunks.append(chunk)
            length += len(chunk)
        after = os.fstat(descriptor)
        if length > limit or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise OSError('Mailbox record is oversized or changed while being read')
        return b''.join(chunks)
    finally:
        os.close(descriptor)


@contextlib.contextmanager
def _intents(ctl_descriptor: int, create: bool):
    if create:
        try:
            os.mkdir('client_intents', 0o700, dir_fd=ctl_descriptor)
        except FileExistsError:
            pass
    try:
        descriptor = os.open('client_intents', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW |
                             getattr(os, 'O_CLOEXEC', 0), dir_fd=ctl_descriptor)
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _reserve_intent(directory: int, request_id: str, action: str, request_hash: str) -> None:
    # O_EXCL is the durable reservation: even an interrupted/partial intent is
    # retained. Neither a missing request nor a failed wait permits reusing it.
    data = json.dumps({'request_id': request_id, 'action': action, 'request_hash': request_hash},
                      separators=(',', ':')).encode('utf-8')
    try:
        descriptor = os.open(f'{request_id}.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW |
                             getattr(os, 'O_CLOEXEC', 0), 0o600, dir_fd=directory)
    except FileExistsError as error:
        raise ValueError('Request ID has a submission intent; use wait/status, never resubmit') from error
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _intent_hash(directory: int | None, request_id: str, action: str) -> str | None:
    raw = _read(directory, f'{request_id}.json', MAX_INTENT) if directory is not None else None
    if raw is None:
        return None
    record = json.loads(raw.decode('utf-8'), object_pairs_hook=_json_object, parse_constant=_invalid_constant)
    if (not isinstance(record, dict) or set(record) != {'request_id', 'action', 'request_hash'}
            or record['request_id'] != request_id or record['action'] != action
            or not isinstance(record['request_hash'], str) or not _HASH.fullmatch(record['request_hash'])):
        raise ValueError('Invalid submission intent; no result can be confirmed and the request must not be resubmitted')
    return record['request_hash']


def _read_result(directory: int, ctl: Path, request_id: str, action: str, request_hash: str,
                 submitted=None) -> dict:
    raw = _read(directory, f'res_{request_id}.md')
    if raw is None:
        return _unconfirmed(ctl, request_id, action, request_hash, submitted)
    text = raw.decode('utf-8')
    heading, separator, remainder = text.partition('\n')
    match = _HEADER.fullmatch(heading)
    if not separator or not match or (match[1], match[2]) != (request_id, action):
        raise ValueError('Receipt header does not match request_id, action and terminal EXIT')
    # Read only the envelope; embedded backticks and newlines in the body are data.
    metadata, opening, body = remainder.partition('\n\n```\n')
    if not opening or not metadata.startswith('- ') or not body.endswith('\n```\n'):
        raise ValueError('Receipt is incomplete or has an invalid envelope')
    hashes = [line for line in metadata.split('\n') if line.startswith('- RequestHash:')]
    if len(hashes) != 1 or hashes[0] != f'- RequestHash: `{request_hash}`':
        raise ValueError('Receipt protocol mismatch: missing or mismatched RequestHash; do not resubmit')
    return _result(ctl, request_id, action, 'completed', body[:-5], int(match[3]), request_hash=request_hash)


def _wait(directory: int, ctl: Path, request_id: str, action: str, seconds: float,
          request_hash: str, submitted=None) -> dict:
    deadline = time.monotonic() + seconds
    interval = 0.025
    while True:
        result = _read_result(directory, ctl, request_id, action, request_hash, submitted)
        if result['state'] != 'result_unconfirmed':
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return result
        time.sleep(min(interval, remaining))
        interval = min(interval * 1.5, 0.25)


def read_result(ctl: Path, request_id: str, action: str) -> dict:
    return wait_result(ctl, request_id, action, 0)


def wait_result(ctl: Path, request_id: str, action: str, wait_seconds: float = 5) -> dict:
    ctl = _ctl_path(ctl)
    _identity(request_id, action)
    seconds = _deadline(wait_seconds)
    request_hash = None
    try:
        with _mailbox(ctl) as (_, responses, control):
            with _intents(control, False) as intents:
                request_hash = _intent_hash(intents, request_id, action)
            if request_hash is None:
                return _unconfirmed(ctl, request_id, action, reason='No client submission intent exists for this ID.')
            return _wait(responses, ctl, request_id, action, seconds, request_hash)
    except (OSError, ValueError, RecursionError) as error:
        return _result(ctl, request_id, action, 'protocol_error',
                       str(error) + ' Result not confirmed; use the SAME ID, do not resubmit.',
                       request_hash=request_hash)


def call(ctl: Path, payload: dict, wait_seconds: float = 5) -> dict:
    ctl = _ctl_path(ctl)
    seconds = _deadline(wait_seconds)
    if not isinstance(payload, dict):
        raise ValueError('Request must be a JSON object')
    request_id, action = payload.get('request_id'), payload.get('action')
    _identity(request_id, action)
    try:
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
        # Match the existing backend canonical_payload_hash, including request_id.
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=True, allow_nan=False,
                               separators=(',', ':')).encode('utf-8')
        request_hash = hashlib.sha256(canonical).hexdigest()[:32]
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError('Request must contain finite JSON values') from error
    if len(data) > MAX_INPUT:
        raise ValueError('Request exceeds 64 KiB')
    published = False
    try:
        with _mailbox(ctl) as (requests, responses, control):
            name = f'req_{request_id}.json'
            if _exists(requests, name) or _exists(responses, f'res_{request_id}.md'):
                raise ValueError('Request ID already exists; use wait/status, never resubmit')
            with _intents(control, True) as intents:
                _reserve_intent(intents, request_id, action, request_hash)
            # A legacy writer may publish while this client reserves its ID.
            if _exists(requests, name) or _exists(responses, f'res_{request_id}.md'):
                raise ValueError('Request ID became occupied after reservation; do not resubmit')
            temporary = f'.client-{uuid.uuid4().hex}.tmp'
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW |
                                 getattr(os, 'O_CLOEXEC', 0), 0o600, dir_fd=requests)
            try:
                with os.fdopen(descriptor, 'wb') as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                # link() publishes the complete inode atomically and fails if the name exists.
                os.link(temporary, name, src_dir_fd=requests, dst_dir_fd=requests, follow_symlinks=False)
                published = True
            finally:
                os.unlink(temporary, dir_fd=requests)
            return _wait(responses, ctl, request_id, action, seconds, request_hash, submitted=True)
    except OSError as error:
        if published:
            return _unconfirmed(ctl, request_id, action, request_hash, True, str(error))
        return _result(ctl, request_id, action, 'protocol_error',
                       str(error) + ' Submission not confirmed; inspect the SAME ID, do not resubmit or change IDs.',
                       request_hash=request_hash)
    except ValueError as error:
        return _result(ctl, request_id, action, 'protocol_error',
                       str(error) + ' Result not confirmed; inspect the SAME ID, do not resubmit or change IDs.',
                       request_hash=request_hash, submitted=True if published else None)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _json_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Duplicate JSON keys are not allowed')
        value[key] = item
    return value


def _invalid_constant(_):
    raise ValueError('Non-finite JSON numbers are not allowed')


def main(argv=None) -> int:
    parser = _Parser(description=__doc__)
    parser.add_argument('--version', action='version', version=CLIENT_VERSION)
    commands = parser.add_subparsers(dest='command', required=True, parser_class=_Parser)
    for command in ('call', 'wait', 'status'):
        command_parser = commands.add_parser(command)
        command_parser.add_argument('--ctl', required=True, type=Path)
        if command != 'status':
            command_parser.add_argument('--wait', type=float, default=5)
        if command != 'call':
            command_parser.add_argument('--request-id', required=True)
            command_parser.add_argument('--action', required=True)
    try:
        arguments = parser.parse_args(argv)
        if arguments.command == 'call':
            data = sys.stdin.buffer.read(MAX_INPUT + 1)
            if len(data) > MAX_INPUT:
                raise ValueError('Request exceeds 64 KiB')
            payload = json.loads(data.decode('utf-8'), object_pairs_hook=_json_object, parse_constant=_invalid_constant)
            result = call(arguments.ctl, payload, arguments.wait)
        else:
            result = wait_result(arguments.ctl, arguments.request_id, arguments.action,
                                 arguments.wait if arguments.command == 'wait' else 0)
        code = 3 if result['state'] == 'result_unconfirmed' else (
            0 if result['state'] == 'completed' and result['backend_exit'] == 0 else 1)
    except (ValueError, TypeError, RecursionError) as error:
        result = {'request_id': None, 'action': None, 'state': 'protocol_error', 'backend_exit': None,
                  'summary': _clip('Invalid arguments: ' + str(error), 1024)[0],
                  'receipt_path': None, 'truncated': False, 'request_hash': None,
                  'submitted': False, 'result_confirmed': False}
        code = 2
    sys.stdout.buffer.write(_serialize(result))
    sys.stdout.buffer.flush()
    return code


if __name__ == '__main__':
    raise SystemExit(main())
