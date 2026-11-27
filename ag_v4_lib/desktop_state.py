"""Passive desktop metadata; client self-report is never proof of app identity."""
from __future__ import annotations

import dataclasses
import json
import pathlib
import plistlib
import time
from xml.parsers.expat import ExpatError

from .git_ops import safe_ctl_write_json
from .review_board import _bounded_review_read


@dataclasses.dataclass(frozen=True)
class DesktopPaths:
    home: pathlib.Path

    @property
    def support(self):
        return self.home / 'Library/Application Support/PureGemini'

    @property
    def state_root(self):
        return self.home / 'ag-runner-state'

    @property
    def ws_root(self):
        return self.home / 'ag-workspaces'

    @property
    def current(self):
        return self.support / 'current'

    @property
    def python(self):
        return self.current / 'Contents/Resources/runtime/python/bin/python3'

    @property
    def code(self):
        return self.current / 'Contents/Resources/runtime/app'

    @property
    def plist(self):
        return self.home / 'Library/LaunchAgents/com.puregemini.supervisor.plist'

    @property
    def companion_plist(self):
        return self.home / 'Library/LaunchAgents/com.puregemini.companion.plist'


def read_state(root: pathlib.Path, relative: str, limit: int = 65536) -> dict:
    raw = _bounded_review_read(root, relative, limit, missing_ok=True)
    if raw is None:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError('Invalid desktop metadata')
    return data


def _label(value: object, limit: int = 80) -> str:
    if not isinstance(value, str):
        return ''
    return ''.join(c for c in value if c.isprintable())[:limit]


def record_client_event(state_root: pathlib.Path, client: dict, protocol: str,
                        tool: str, rc: int) -> None:
    root = state_root / '_desktop'
    root.mkdir(parents=True, exist_ok=True)
    safe_ctl_write_json(root, root / 'client_activity.json', {
        'schema_version': 1, 'client_name': _label(client.get('name')),
        'client_version': _label(client.get('version')), 'protocol': _label(protocol),
        'tool': _label(tool), 'rc': int(rc), 'timestamp': time.time(),
        'identity': 'self-reported',
    }, mode=0o600)


def gemini_metadata(app: pathlib.Path) -> dict:
    if not app.exists():
        return {'state': 'missing', 'version': None, 'message': '未检测到 Gemini App'}
    try:
        raw = _bounded_review_read(app, 'Contents/Info.plist', 256 * 1024)
        info = plistlib.loads(raw)
        if not isinstance(info, dict) or info.get('CFBundleIdentifier') != 'com.google.GeminiMacOS':
            raise ValueError('Unexpected app identifier')
        version = _label(info.get('CFBundleShortVersionString'))
        if not version:
            raise ValueError('Missing version')
        return {'state': 'installed', 'version': version, 'message': '已安装；版本号不代表连接已验证'}
    except (OSError, ValueError, plistlib.InvalidFileException, ExpatError):
        return {'state': 'unknown', 'version': None, 'message': '无法读取 Gemini 版本'}
