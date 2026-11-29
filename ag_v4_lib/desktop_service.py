"""Fixed commands for the macOS menu companion and its versioned installation."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import platform
import plistlib
import re
import select
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from . import __version__
from .activity import ActivityError, activity_status, maintenance_guard, operation_lease
from .browser_ops import browser_status, execute_browser
from .harness_control import (
    adopt_or_import_folder,
    build_project_resume_prompt,
    create_turn_snapshot,
    discover_projects,
    get_plan_mode_status,
    render_session_ledger,
    resolve_project,
    set_plan_mode,
    sync_back_managed_folder,
    undo_last_turn,
)
from .secret_vault import delete_secret, list_secret_keys, set_secret, set_secrets_from_dotenv
from .gemini_health import get_auto_heal_config, inspect_gemini_health, reconnect_gemini_app, set_auto_heal_enabled
from .session_handoff import prepare_compact_handoff, read_session_fatigue
from .user_chrome_bridge import connect_user_chrome, user_browser_status
from .connection_probe import begin_probe, probe_status
from .desktop_state import DesktopPaths, gemini_metadata, read_state
from .first_run import derive_setup
from .git_ops import ensure_safe_ctl_path, safe_ctl_write_bytes, safe_ctl_write_json
from .mcp_server import HarnessBridge
from .platform_compat import is_symlink_or_junction, lock_file
from .release_feed import FeedUnavailable, download_release, fetch_releases as fetch_release_candidates
from .review_board import _bounded_review_read
from .update_manager import APP, activate_release, app_version, prune_old_releases, recover_release, stage_release, select_release


_SUPERVISOR = 'com.puregemini.supervisor'
_COMPANION = 'com.puregemini.companion'
_ENTRYPOINTS = ('pure_gemini_supervisor.py', 'pure_gemini_v4.py', 'pure_gemini_mcp.py')
_RUNTIME = 'Contents/Resources/runtime'
_APP_EXE = 'Contents/MacOS/PureGemini'
_UPDATE_CACHE = '_desktop/update_check.json'
_HOST_INTENT = 'desktop-first-install-v1.json'
_OUTPUT_LIMIT = 64 * 1024
_FOLDER_CLIENT = 'pure_gemini_client.py'
_FOLDER_CLIENT_STUB = (
    '#!/usr/bin/env python3\n'
    'from __future__ import annotations\n'
    'import json\n'
    'import sys\n'
    'print(json.dumps({"state": "client_unavailable", "submitted": False, '
    '"message": "This installed release has no compatible folder client. Use the mailbox instructions or update Pure-Gemini."}))\n'
    'sys.exit(2)\n'
).encode('utf-8')
_CONNECTION_MESSAGES = {
    'not-verified': '待验证 Gemini 的实际工具调用。',
    'awaiting-response': '已生成挑战，等待请求。',
    'awaiting-confirmation': '已生成响应值，等待读取回执并确认。',
    'roundtrip-passed': '原接入通道往返已通过；原生命令路径需单独自检。',
    'native-roundtrip-passed': '已按原生命令说明完成往返；此结果不认证客户端身份或执行路径。',
    'client-version-changed': '本地客户端版本或协议已变更，请重新运行接入自检。',
    'client-version-unknown': '当前客户端副本无法核实，请先修复安装再运行接入自检。',
    'expired': '接入测试已过期。',
    'host-version-changed': 'Gemini 版本已变更，请重新运行接入测试。',
    'host-version-unknown': '已记录通道往返。请确认 Gemini 版本后重新测试。',
    'unavailable': '无法读取接入测试状态。',
}
_UPDATE_MESSAGES = {
    'available': '找到兼容的稳定更新。',
    'up_to_date': '当前已是最新兼容版本。',
    'no_compatible_release': '未找到兼容的稳定版本。',
    'unknown': '缺少验证更新兼容性所需的信息。',
}


class DesktopError(RuntimeError):
    """An operational error safe to report in the companion."""


def _reply(ok: bool, message: str, **fields) -> dict:
    return dict(ok=ok, message=message, **fields)


def bundled_app() -> Path | None:
    path = Path(__file__).resolve()
    for parent in path.parents:
        if parent.name == APP:
            return parent
    return None


def _launch_command(arguments: list[str], timeout: float) -> tuple[int, str]:
    deadline = time.monotonic() + timeout
    output = bytearray()
    with subprocess.Popen(['/bin/launchctl', *arguments], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
        assert process.stdout is not None
        fd = process.stdout.fileno()
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                    raise DesktopError('launchd 查询超时。')
                data = os.read(fd, min(4096, _OUTPUT_LIMIT + 1 - len(output)))
                if not data:
                    break
                output.extend(data)
                if len(output) > _OUTPUT_LIMIT:
                    raise DesktopError('launchd 响应超过大小限制。')
            return process.wait(timeout=max(0, deadline - time.monotonic())), output.decode('utf-8', 'replace')
        except subprocess.TimeoutExpired as exc:
            raise DesktopError('launchd 查询超时。') from exc
        finally:
            if process.poll() is None:
                process.kill()


def _wait_until(check, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if check():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def _direct_link(path: Path, target: Path) -> bool:
    if not path.is_symlink():
        return False
    value = os.readlink(path)
    return os.path.abspath(path.parent / value) == str(target)


class _HostBackup:
    def __init__(self, home: Path, originals: list[Path], links: set[Path], *, recovery: dict | None = None):
        self.home = home
        self.changed: list[Path] = []
        self.originals: dict[Path, Path | None] = {}
        timestamp = (recovery['backup'] if recovery is not None else
                     time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8])
        if not re.fullmatch(r'\d{8}-\d{6}-[0-9a-f]{8}', timestamp):
            raise DesktopError('安装恢复备份路径无法核实。')
        self.root = home / '.codex/backups/pure-gemini-native' / timestamp
        ensure_safe_ctl_path(home, self.root)
        if recovery is not None:
            if not self.root.is_dir():
                raise DesktopError('安装恢复备份不存在。')
            saved_names = recovery['files']
            if any(name not in {path.relative_to(home).as_posix() for path in originals} for name in saved_names):
                raise DesktopError('安装恢复文件清单无法核实。')
            for path in originals:
                rel = path.relative_to(home)
                saved = self.root / rel if rel.as_posix() in saved_names else None
                if saved is not None:
                    ensure_safe_ctl_path(self.root, saved.parent)
                    mode = saved.lstat().st_mode
                    if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode) and path in links):
                        raise DesktopError('安装恢复备份类型无法核实。')
                self.originals[path] = saved
            return
        self.root.mkdir(mode=0o700, parents=True)
        for path in originals:
            ensure_safe_ctl_path(home, path.parent)
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                self.originals[path] = None
                continue
            saved = self.root / path.relative_to(home)
            saved.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if stat.S_ISLNK(mode) and path in links:
                saved.symlink_to(os.readlink(path))
            elif stat.S_ISREG(mode):
                raw = _bounded_review_read(home, path.relative_to(home).as_posix(), 2 << 20)
                assert raw is not None
                safe_ctl_write_bytes(self.root, saved, raw, mode=stat.S_IMODE(mode))
            else:
                raise DesktopError('存在无法安全备份的安装路径。')
            self.originals[path] = saved

    def write(self, path: Path, value: bytes, mode: int) -> bool:
        previous = _bounded_review_read(self.home, path.relative_to(self.home).as_posix(), 2 << 20, missing_ok=True)
        if previous == value and stat.S_IMODE(path.stat().st_mode) == mode:
            return False
        safe_ctl_write_bytes(self.home, path, value, mode=mode)
        self.changed.append(path)
        return True

    def link(self, path: Path, target: Path) -> None:
        if _direct_link(path, target):
            return
        if os.path.lexists(path):
            raise DesktopError('应用程序目录中存在另一个 PureGemini.app。')
        ensure_safe_ctl_path(self.home, path.parent)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target, target_is_directory=True)
        self.changed.append(path)

    def restore_first_install(self) -> None:
        for path in reversed(self.changed):
            ensure_safe_ctl_path(self.home, path.parent)
            saved = self.originals[path]
            if saved is None:
                path.unlink(missing_ok=True)
            elif saved.is_symlink():
                if os.path.lexists(path):
                    raise DesktopError('应用程序链接已发生变化。')
                path.symlink_to(os.readlink(saved), target_is_directory=True)
            else:
                raw = _bounded_review_read(self.root, saved.relative_to(self.root).as_posix(), 2 << 20)
                assert raw is not None
                safe_ctl_write_bytes(self.home, path, raw, mode=stat.S_IMODE(saved.stat().st_mode))

    def archive(self, path: Path) -> None:
        ensure_safe_ctl_path(self.home, path)
        saved = self.originals[path]
        if saved is not None and saved.is_file():
            path.unlink()


class DesktopService:
    def __init__(self, paths: DesktopPaths, *, gemini_app: Path | None = None, source_app: Path | None = None):
        self.paths = paths
        self.gemini_app = gemini_app if gemini_app is not None else Path('/Applications/Gemini.app')
        self.source_app = source_app
        self.domain = f'gui/{os.getuid()}' if hasattr(os, 'getuid') else 'gui/0'

    @property
    def app_link(self) -> Path:
        return self.paths.home / 'Applications' / APP

    def _job(self, label: str) -> str:
        return f'{self.domain}/{label}'

    def _launchctl(self, *arguments: str, timeout: float = 3) -> tuple[int, str]:
        if sys.platform != 'darwin':
            raise DesktopError('本地助手需要 macOS。')
        return _launch_command(list(arguments), timeout)

    def _launch_info(self, label: str = _SUPERVISOR) -> dict:
        try:
            code, output = self._launchctl('print', self._job(label), timeout=1)
        except (DesktopError, OSError):
            return dict(loaded=None, pid=None)
        if code:
            missing = bool(re.search(r'could not find (?:service|specified service)|no such process', output, re.I))
            return dict(loaded=False if missing else None, pid=None)
        pid = re.search(r'(?m)^\tpid = ([1-9]\d*)\s*$', output)
        path = re.search(r'(?m)^\tpath = (.+)$', output)
        program = re.search(r'(?m)^\tprogram = (.+)$', output)
        argv = re.search(r'(?m)^\targuments = \{\n((?:\t\t[^\n]*\n)*)\t\}$', output)
        return dict(loaded=True, pid=int(pid[1]) if pid else None, path=path[1] if path else None,
                    program=program[1] if program else None,
                    arguments=[line[2:] for line in argv[1].splitlines()] if argv else None)

    def _disabled(self) -> bool:
        code, output = self._launchctl('print-disabled', self.domain)
        if code:
            raise DesktopError('无法验证 launchd 启用状态。')
        entry = re.search(rf'(?m)^\s*"{re.escape(_SUPERVISOR)}"\s*=>\s*(disabled|enabled|true|false)\s*$', output)
        return bool(entry and entry[1] in {'disabled', 'true'})

    def _command(self, action: str, target: str, *extra: str) -> None:
        code, _ = self._launchctl(action, target, *extra)
        if code:
            raise DesktopError(f'launchd 未能执行 {action}。')

    def _lock(self) -> dict | None:
        return self._held_lock(self.paths.state_root / '_supervisor/supervisor.lock')

    def _held_lock(self, path: Path) -> dict | None:
        path = ensure_safe_ctl_path(self.paths.home, path)
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        except FileNotFoundError:
            return None
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
                raise DesktopError('服务锁文件无法核实。')
            try:
                lock_file(handle)
            except BlockingIOError:
                try:
                    data = json.loads(handle.read(8193))
                except (ValueError, RecursionError):
                    raise DesktopError('服务锁文件无法核实。') from None
                if isinstance(data, dict) and type(data.get('pid')) is int and data['pid'] > 1:
                    return data
                raise DesktopError('服务锁文件无法核实。')
        return None

    def _current(self, name: str = 'current') -> Path | None:
        root = ensure_safe_ctl_path(self.paths.home, self.paths.support)
        pointer = root / name
        if not os.path.lexists(pointer):
            return None
        if not pointer.is_symlink():
            raise DesktopError('安装版本链接无法核实。')
        target = pointer.resolve(strict=True)
        version = app_version(target)
        if target != root / 'releases' / version / APP:
            raise DesktopError('安装版本链接超出托管发行目录。')
        return target

    def _update_status(self, version: str, gemini_version: str | None) -> dict:
        try:
            data = read_state(self.paths.state_root, _UPDATE_CACHE)
        except (OSError, ValueError, RuntimeError):
            data = {}
        if data and (data.get('checked_version') != version or data.get('checked_gemini') != gemini_version):
            return dict(state='unknown', message='安装版本已变更，请手动检查更新。')
        if data.get('state') in {'available', 'up_to_date', 'no_compatible_release', 'unavailable', 'unknown'}:
            message = data.get('message')
            version = data.get('version')
            return dict(state=data['state'], message=message[:260] if isinstance(message, str) else '',
                        version=version[:30] if isinstance(version, str) else None)
        return dict(state='unknown', message='尚未手动检查更新。')

    def _connection_state(self, gemini_version: str | None) -> dict:
        client = self._native_client_info()
        if self._client_repair_required(client):
            return dict(state='client-version-unknown', message=_CONNECTION_MESSAGES['client-version-unknown'],
                        identity_authenticated=False, shell_execution_authenticated=False)
        probe = probe_status(self.paths.state_root, gemini_version,
                             client_version=client.get('client_version') if client else None,
                             client_protocol=client.get('client_protocol') if client else None)
        probe['message'] = _CONNECTION_MESSAGES[probe['state']]
        try:
            record = read_state(self.paths.state_root, '_desktop/client_activity.json')
        except (OSError, ValueError, RuntimeError):
            record = {}
        client = record.get('client_name')
        if (record.get('identity') == 'self-reported' and isinstance(client, str)
                and 'gemini' in client.casefold() and record.get('rc') == 0):
            observation = dict(state='client-observed', message='收到 Gemini 客户端自报的成功调用。')
            if probe['state'] == 'not-verified':
                return dict(probe, **observation)
            probe['client_activity'] = observation
        return probe

    def _service_status(self, info: dict, version: str | None) -> dict:
        loaded = info.get('loaded')
        installed = self.paths.plist.is_file() and not is_symlink_or_junction(self.paths.plist)
        if loaded is False:
            return (dict(state='stopped', message='LaunchAgent 未加载。') if installed else
                    dict(state='not-installed', message='尚未安装本地 LaunchAgent。'))
        if loaded is True:
            lock = self._lock()
            if lock and lock['pid'] == info.get('pid'):
                if info.get('path') != str(self.paths.plist):
                    return dict(state='unknown', message='LaunchAgent 配置路径与预期不一致。')
                if version and (lock.get('version') != version or lock.get('maintenance_protocol') != 1):
                    return dict(state='unknown', message='运行中的服务与托管版本不一致。')
                if version is None:
                    legacy = lock.get('version')
                    if not isinstance(legacy, str) or not re.fullmatch(r'\d{1,5}(?:\.\d{1,5}){2}', legacy):
                        legacy = None
                    return dict(state='running', version=legacy, message='旧版服务正在运行。独立本地助手尚未安装。')
                return dict(state='running', message='LaunchAgent 和服务进程一致。诊断可验证响应。')
            return dict(state='unknown', message='LaunchAgent 已加载；服务进程尚未核实。')
        return dict(state='unknown', message='无法读取当前登录会话的 LaunchAgent。')

    def status(self) -> dict:
        version = None
        try:
            current = self._current()
            version = app_version(current) if current else None
            launch = self._launch_info()
            service = self._service_status(launch, version)
            legacy = self.paths.plist.is_file() and not is_symlink_or_junction(self.paths.plist)
            if version and legacy:
                installation = dict(state='installed', message='本地助手已安装。')
            elif legacy:
                installation = dict(state='legacy', message='检测到旧版服务。可安装独立本地助手。')
            else:
                installation = dict(state='not-installed', message='本地助手的服务尚未安装。')
        except (OSError, ValueError, RuntimeError):
            service = dict(state='unknown', message='无法核实服务或安装版本。')
            installation = dict(state='unknown', message='无法核实本地助手安装。')
        registry = self.paths.state_root / 'activity-v1/registry.lock'
        activity = (activity_status(self.paths.state_root) if registry.is_file() else
                    dict(busy=False, active_count=0, unknown=service['state'] in {'unknown', 'running'}))
        version = version or __version__
        gemini = gemini_metadata(self.gemini_app)
        plan_mode = get_plan_mode_status(self.paths.ws_root, self.paths.state_root)
        projects_raw = discover_projects(self.paths.ws_root, self.paths.state_root)
        projects_brief = [
            {
                'name': p['name'],
                'kind': p['kind'],
                'work_dir': p['work_dir'],
                'origin_dir': p['origin_dir'],
                'plan_locked': p['plan_locked'],
                'daemon_exempt': p.get('daemon_exempt', False),
                'is_archived': p.get('is_archived', False),
                'dirty_count': p.get('dirty_count', 0),
                'timed_unlock_remaining_min': p.get('timed_unlock_remaining_min', 0),
                'has_snapshot': p['has_snapshot'],
                'latest_snapshot_at': p['latest_snapshot_at'],
                'current_step': str((p.get('ledger') or {}).get('current_step') or ''),
                'session_fatigue': read_session_fatigue(Path(p['state_dir'])),
            }
            for p in projects_raw[:24]
        ]
        gemini_health = inspect_gemini_health(self.paths.state_root, home=self.paths.home)
        from .read_relay import relay_status
        read_relay = relay_status(self.paths.ws_root, self.paths.state_root)
        return dict(version=version, service=service, installation=installation, gemini=gemini,
                    gemini_health=gemini_health,
                    read_relay=read_relay,
                    browser=browser_status(self.paths.state_root),
                    user_browser=user_browser_status(self.paths.state_root, home=self.paths.home),
                    user_chrome=user_browser_status(self.paths.state_root, home=self.paths.home, channel='chrome'),
                    user_chrome_beta=user_browser_status(self.paths.state_root, home=self.paths.home, channel='chrome_beta'),
                    plan_mode=plan_mode,
                    projects=projects_brief,
                    activity=activity,
                    connection=self._connection_state(gemini['version']),
                    update=self._update_status(version, gemini['version']))

    def _known_job(self, info: dict, path: Path) -> None:
        if info.get('loaded') is None:
            raise DesktopError('无法核实服务的 launchd 作业。')
        if info.get('loaded') and info.get('path') != str(path):
            raise DesktopError('launchd 当前作业的配置路径与预期不一致。')

    def _call_live(self, action: str, timeout: float) -> tuple[int, str] | None:
        bridge = HarnessBridge(self.paths.ws_root, self.paths.state_root)
        return bridge._dispatch_to_live_supervisor({'action': action}, timeout=timeout)

    def _health(self, version: str, timeout: float = 1.2) -> bool:
        info = self._launch_info()
        self._known_job(info, self.paths.plist)
        lock = self._lock()
        if not lock or lock.get('pid') != info.get('pid') or lock.get('version') != version or lock.get('maintenance_protocol') != 1:
            return False
        response = self._call_live('desktop_health', timeout)
        if response is None or response[0] != 0:
            return False
        try:
            proof = json.loads(response[1])
        except (ValueError, RecursionError):
            return False
        after = self._lock()
        return (isinstance(proof, dict) and proof.get('pid') == lock['pid'] and proof.get('version') == version
                and proof.get('maintenance_protocol') == 1 and after == lock
                and self._launch_info().get('pid') == lock['pid'])

    def doctor(self) -> dict:
        status = self.status()
        try:
            healthy = status['service']['state'] == 'running' and self._health(status['version'])
        except (DesktopError, OSError, ValueError):
            healthy = False
        if healthy:
            status['service']['message'] = '已收到当前 LaunchAgent 进程的实时响应。'
        gh = status.get('gemini_health') or {}
        extra_details = str(gh.get('message') or '') if gh.get('state') in {'wedged', 'lagging'} else None
        return _reply(
            healthy,
            '本地服务已通过实时诊断。' if healthy else '本地服务尚未通过实时诊断。',
            status=status,
            **({'details': extra_details} if extra_details else {}),
        )

    def setup_status(self) -> dict:
        diagnostic = self.doctor()
        status = diagnostic['status']
        setup = derive_setup(status, healthy=diagnostic['ok'],
                             client_available=self._native_client_info() is not None,
                             workspace_path=str(self.paths.ws_root))
        return _reply(True, '首次设置状态已检查。', status=status, setup=setup)

    def supervisor_plist(self) -> dict:
        p = self.paths
        return dict(Label=_SUPERVISOR, RunAtLoad=True, KeepAlive=True,
                    ProgramArguments=[str(p.python), '-B', '-E', '-s', str(p.code / _ENTRYPOINTS[0]), 'watch',
                                      '--workspaces-root', str(p.ws_root), '--state-root', str(p.state_root)],
                    WorkingDirectory=str(p.code),
                    EnvironmentVariables={'HOME': str(p.home), 'PATH': '/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin',
                                          'PYTHONNOUSERSITE': '1', 'PYTHONDONTWRITEBYTECODE': '1'},
                    StandardOutPath=str(p.state_root / '_supervisor/logs/launchd.out.log'),
                    StandardErrorPath=str(p.state_root / '_supervisor/logs/launchd.err.log'))

    def companion_plist(self) -> dict:
        return dict(Label=_COMPANION, RunAtLoad=True, KeepAlive=False, LimitLoadToSessionType='Aqua',
                    ProgramArguments=[str(self.paths.current / _APP_EXE), '--background'])

    def _idle_queue(self) -> None:
        p = self.paths
        ws = ensure_safe_ctl_path(p.home, p.ws_root)
        queues = [ws / '_supervisor/ctl/requests', p.state_root / '_supervisor/inflight']
        if ws.is_dir():
            for child in ws.iterdir():
                tree = child / 'worktree'
                if (child.name != '_supervisor' and not is_symlink_or_junction(child) and child.is_dir()
                        and not is_symlink_or_junction(tree) and tree.is_dir()):
                    queues.extend((child / 'ctl/requests', p.state_root / child.name / 'inflight'))
        for directory in queues:
            ensure_safe_ctl_path(p.home, directory)
            if next(directory.glob('*.json'), None) is not None:
                raise DesktopError('服务仍有待处理请求。请等当前任务结束。')

    def _legacy_runners_idle(self) -> None:
        state = ensure_safe_ctl_path(self.paths.home, self.paths.state_root)
        if state.is_dir():
            for child in state.iterdir():
                if not is_symlink_or_junction(child) and child.is_dir() and self._held_lock(child / 'runner.lock'):
                    raise DesktopError('发现独立运行的旧版工作区进程。请先正常结束该进程。')

    def _legacy_idle(self) -> None:
        response = self._call_live('slot_list', 2)
        if response is not None and response[0] == 0:
            try:
                slots = json.loads(response[1])
            except (ValueError, RecursionError):
                slots = None
            if isinstance(slots, dict) and slots.get('active_daemons') == []:
                return
        raise DesktopError('旧版服务仍有活动工作区，或无法核实任务已结束。')

    def _service_ownership(self) -> tuple[dict, dict | None]:
        info = self._launch_info()
        self._known_job(info, self.paths.plist)
        lock = self._lock()
        if (lock and lock.get('pid') != info.get('pid')) or (info.get('pid') and not lock):
            raise DesktopError('运行中的进程与 launchd 服务锁不一致。')
        return info, lock

    def _preflight_stop(self) -> None:
        self._idle_queue()
        _, lock = self._service_ownership()
        if self._current() is None or lock and lock.get('maintenance_protocol') != 1:
            self._legacy_runners_idle()
        if lock and lock.get('maintenance_protocol') != 1:
            self._legacy_idle()

    def _legacy_argv(self, backup: _HostBackup) -> list[str] | None:
        saved = backup.originals[self.paths.plist]
        entrypoint = self.paths.home / _ENTRYPOINTS[0]
        if saved is None or backup.originals[entrypoint] is None:
            return None
        raw = _bounded_review_read(backup.root, saved.relative_to(backup.root).as_posix(), 1 << 20)
        assert raw is not None
        config = plistlib.loads(raw)
        argv = config.get('ProgramArguments') if isinstance(config, dict) else None
        if (not isinstance(argv, list) or len(argv) < 3 or not all(isinstance(item, str) for item in argv)
                or not Path(argv[0]).is_absolute() or argv[1:3] != [str(entrypoint), 'watch']
                or config.get('Program', argv[0]) != argv[0] or config.get('Label') != _SUPERVISOR):
            return None
        return argv

    def _legacy_hold_bytes(self, backup: _HostBackup, argv: list[str]) -> bytes:
        marker = backup.root / 'legacy-hold.lock'
        tag = f'# PureGemini legacy migration {backup.root.name}\n'
        return ('#!/usr/bin/env python3\n' + tag + 'import fcntl\nimport hashlib\nimport json\nimport os\nimport sys\nimport time\n'
                f'if sys.argv[1:] != {argv[2:]!r}:\n    raise SystemExit(75)\n'
                f'fd = os.open({str(marker)!r}, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)\n'
                'with os.fdopen(fd, "r+b") as handle:\n'
                '    fcntl.flock(handle, fcntl.LOCK_EX)\n'
                '    with open(__file__, "rb") as source:\n'
                '        data = source.read(65536)\n'
                f'    if {tag.encode("utf-8")!r} not in data.splitlines(keepends=True)[:2]:\n'
                '        raise SystemExit(75)\n'
                '    digest = hashlib.sha256(data).hexdigest()\n'
                f'    marker = dict(pid=os.getpid(), nonce={backup.root.name!r}, entrypoint_sha256=digest)\n'
                '    handle.truncate(0)\n'
                '    handle.write(json.dumps(marker).encode("ascii"))\n'
                '    handle.flush()\n'
                '    while True:\n'
                '        time.sleep(1)\n'
                '        try:\n'
                '            with open(__file__, "rb") as source:\n'
                '                if hashlib.sha256(source.read(65536)).hexdigest() != digest:\n'
                '                    break\n'
                '        except OSError:\n'
                '            break\n').encode('utf-8')

    def _matches_legacy_job(self, info: dict, argv: list[str]) -> bool:
        return info.get('program') == argv[0] and info.get('arguments') == argv

    def _stop_legacy(self, backup: _HostBackup, info: dict, lock: dict | None, argv: list[str]) -> None:
        if not self._matches_legacy_job(info, argv) or lock and lock['pid'] != info.get('pid'):
            raise DesktopError('旧版 LaunchAgent 的运行入口无法核实。')
        self._legacy_runners_idle()
        if lock:
            self._legacy_idle()
        entrypoint = self.paths.home / _ENTRYPOINTS[0]
        saved = backup.originals[entrypoint]
        assert saved is not None
        original = _bounded_review_read(backup.root, saved.relative_to(backup.root).as_posix(), 2 << 20)
        assert original is not None
        current = _bounded_review_read(self.paths.home, entrypoint.name, 2 << 20)
        hold = self._legacy_hold_bytes(backup, argv)
        if current not in (original, hold):
            raise DesktopError('旧版服务入口已变化，无法安全迁移。')
        backup.write(entrypoint, hold, 0o755)
        digest = hashlib.sha256(hold).hexdigest()

        def unloaded_or_held() -> bool:
            current_job = self._launch_info()
            self._known_job(current_job, self.paths.plist)
            if self._lock() is not None:
                return False
            if current_job.get('loaded') is False:
                return True
            try:
                marker = self._held_lock(backup.root / 'legacy-hold.lock')
            except DesktopError:
                # The replacement may have acquired the lock before publishing
                # its marker. An unverifiable marker never authorizes bootout.
                return False
            if (marker is None or marker['pid'] != current_job.get('pid') or marker.get('nonce') != backup.root.name
                    or marker.get('entrypoint_sha256') != digest or not self._matches_legacy_job(current_job, argv)):
                return False
            # The original supervisor has released its lock. Only the owned,
            # inert KeepAlive replacement can be stopped through this path.
            self._command('bootout', self._job(_SUPERVISOR))
            return True

        try:
            if lock:
                response = self._call_live('reload', 3)
                if response is None or response[0] != 0 or 'SUPERVISOR_RELOADING' not in response[1]:
                    raise DesktopError('旧版服务未确认有序退出。')
            if not _wait_until(unloaded_or_held, 16):
                raise DesktopError('旧版服务尚未切换到可安全注销的进程。')
        except (DesktopError, OSError, ValueError):
            if _bounded_review_read(self.paths.home, entrypoint.name, 2 << 20, missing_ok=True) == hold:
                backup.write(entrypoint, original, stat.S_IMODE(saved.stat().st_mode))
            raise

    def _stop(self, legacy_backup: _HostBackup | None = None) -> None:
        info = self._launch_info()
        self._known_job(info, self.paths.plist)
        lock = self._lock()
        argv = self._legacy_argv(legacy_backup) if legacy_backup is not None else None
        if not info.get('loaded') and lock is None:
            return
        if (lock and lock.get('maintenance_protocol') != 1) or (argv and self._matches_legacy_job(info, argv)):
            if legacy_backup is None or argv is None:
                raise DesktopError('请先将旧版服务迁移到本地助手。')
            self._stop_legacy(legacy_backup, info, lock, argv)
        else:
            if lock is None and info.get('arguments') != self.supervisor_plist()['ProgramArguments']:
                raise DesktopError('LaunchAgent 尚无可核实的托管进程。')
            self._service_ownership()
            self._command('bootout', self._job(_SUPERVISOR))
        if not _wait_until(lambda: self._launch_info().get('loaded') is False and self._lock() is None, 6):
            raise DesktopError('无法确认本地服务已停止。')

    def _bootstrap(self, label: str, path: Path) -> None:
        info = self._launch_info(label)
        self._known_job(info, path)
        self._command('enable', self._job(label))
        if not info['loaded']:
            self._command('bootstrap', self.domain, str(path))

    def _wrapper(self, filename: str) -> bytes:
        return ('#!/usr/bin/env python3\nimport runpy\nimport sys\n\n'
                f'code = {str(self.paths.code)!r}\n'
                f'entry = {str(self.paths.code / filename)!r}\n'
                'sys.dont_write_bytecode = True\nsys.path.insert(0, code)\nsys.argv[0] = entry\n'
                'runpy.run_path(entry, run_name="__main__")\n').encode('utf-8')

    def _configure(self, backup: _HostBackup) -> None:
        p = self.paths
        for name in _ENTRYPOINTS:
            backup.write(p.home / name, self._wrapper(name), 0o755)
        backup.link(self.app_link, p.current)
        backup.write(p.plist, plistlib.dumps(self.supervisor_plist()), 0o644)
        changed = backup.write(p.companion_plist, plistlib.dumps(self.companion_plist()), 0o644)
        companion = self._launch_info(_COMPANION)
        self._known_job(companion, p.companion_plist)
        if changed and companion['loaded']:
            self._command('bootout', self._job(_COMPANION))
        for directory in (p.ws_root, p.state_root / '_supervisor/logs'):
            ensure_safe_ctl_path(p.home, directory)
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        backup.write(self._folder_client_path(), self._managed_folder_client(), 0o644)
        self._bootstrap(_SUPERVISOR, p.plist)
        self._bootstrap(_COMPANION, p.companion_plist)

    def _bundle(self, app: Path) -> Path:
        app = app.resolve(strict=True)
        app_version(app)
        content = _bounded_review_read(app, 'Contents/Info.plist', 1 << 20)
        if content is None or plistlib.loads(content).get('CFBundleIdentifier') != 'local.puregemini.companion':
            raise DesktopError('请选择完整的 PureGemini.app。')
        for relative in (_APP_EXE, _RUNTIME + '/python/bin/python3', _RUNTIME + '/app/pure_gemini_desktop.py',
                         *(_RUNTIME + '/app/' + name for name in _ENTRYPOINTS)):
            path = app / relative
            if not path.is_file() or not path.resolve().is_relative_to(app):
                raise DesktopError('PureGemini.app 缺少完整的随包运行时。')
        if not all(os.access(app / path, os.X_OK) for path in (_APP_EXE, _RUNTIME + '/python/bin/python3')):
            raise DesktopError('PureGemini.app 缺少可执行的随包运行时。')
        rel_path = app / 'Contents/Resources/release.json'
        if rel_path.is_file() and not rel_path.is_symlink():
            try:
                rel_raw = _bounded_review_read(app, 'Contents/Resources/release.json', 1 << 16)
            except (OSError, ValueError):
                rel_raw = None
            if rel_raw is not None:
                try:
                    rel_meta = json.loads(rel_raw.decode('utf-8'))
                except (UnicodeDecodeError, ValueError):
                    rel_meta = {}
                if isinstance(rel_meta, dict) and rel_meta.get('agent_browser_version'):
                    ab_bin = app / 'Contents/Resources/bin/agent-browser'
                    if not ab_bin.is_file() or not ab_bin.resolve().is_relative_to(app) or not os.access(ab_bin, os.X_OK):
                        raise DesktopError('PureGemini.app 声明了内置浏览器桥但缺少可执行的 agent-browser。')
        return app

    def _ensure_live(self) -> bool:
        current = self._current()
        if current is None:
            return False
        version = app_version(current)
        return _wait_until(lambda: self._health(version), 12)

    def _restore_legacy(self, backup: _HostBackup, previous_job: dict, previous_companion: dict,
                        was_disabled: bool) -> None:
        companion = self._launch_info(_COMPANION)
        self._known_job(companion, self.paths.companion_plist)
        if companion['loaded'] and self.paths.companion_plist in backup.changed:
            self._command('bootout', self._job(_COMPANION))
        backup.restore_first_install()
        if previous_companion['loaded']:
            self._bootstrap(_COMPANION, self.paths.companion_plist)
        if previous_job['loaded']:
            self._bootstrap(_SUPERVISOR, self.paths.plist)

            def original_started() -> bool:
                info = self._launch_info()
                self._known_job(info, self.paths.plist)
                lock = self._lock()
                return bool(lock and lock['pid'] == info.get('pid'))

            if not _wait_until(original_started, 10):
                raise DesktopError('旧版 LaunchAgent 的配置已恢复，服务进程待核实。')
        if was_disabled:
            self._command('disable', self._job(_SUPERVISOR))

    def _folder_client_path(self) -> Path:
        return self.paths.ws_root / '_supervisor/ctl/bin' / _FOLDER_CLIENT

    @staticmethod
    def _folder_client_source(app: Path | None) -> bytes | None:
        if app is None:
            return None
        return _bounded_review_read(app, _RUNTIME + '/app/' + _FOLDER_CLIENT, 256 * 1024, missing_ok=True)

    def _managed_folder_client(self, app: Path | None = None) -> bytes:
        source = self._folder_client_source(app if app is not None else self._current())
        return source if source is not None else _FOLDER_CLIENT_STUB

    def _native_client_info(self) -> dict | None:
        """Inspect trusted package constants; never execute/import the public copy."""
        try:
            app = self._current()
            source = self._folder_client_source(app)
            if source is None:
                return None
            public = _bounded_review_read(self.paths.home, self._folder_client_path().relative_to(self.paths.home).as_posix(),
                                          256 * 1024, missing_ok=True)
            if public != source:
                return None
            values = {}
            for node in ast.parse(source).body:
                if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                    key = node.targets[0].id
                    if key in ('CLIENT_VERSION', 'PROTOCOL_VERSION'):
                        if key in values or not isinstance(node.value, ast.Constant) or not isinstance(node.value.value, str):
                            return None
                        values[key] = node.value.value
            version, protocol = values.get('CLIENT_VERSION'), values.get('PROTOCOL_VERSION')
            if (not isinstance(version, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', version)
                    or not isinstance(protocol, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', protocol)):
                return None
            return {'client_version': version, 'client_protocol': protocol}
        except (OSError, ValueError, RuntimeError, SyntaxError, RecursionError):
            return None

    def _client_repair_required(self, client: dict | None) -> bool:
        if client is not None:
            return False
        try:
            return self._folder_client_source(self._current()) is not None
        except (OSError, ValueError, RuntimeError):
            return True

    def _backup_paths(self) -> tuple[list[Path], set[Path]]:
        p = self.paths
        links = {p.current, p.support / 'previous', self.app_link}
        return [p.plist, p.companion_plist, *(p.home / name for name in _ENTRYPOINTS),
                p.state_root / '_supervisor/host_policy.json', self._folder_client_path(), *sorted(links)], links

    def _track_recovery_changes(self, backup: _HostBackup, candidate: Path | None = None) -> None:
        p = self.paths
        installed = {p.plist: (plistlib.dumps(self.supervisor_plist()), 0o644),
                     p.companion_plist: (plistlib.dumps(self.companion_plist()), 0o644)}
        installed.update({p.home / name: (self._wrapper(name), 0o755) for name in _ENTRYPOINTS})
        installed[self._folder_client_path()] = (self._managed_folder_client(), 0o644)
        backup.changed.clear()
        for path, (managed, managed_mode) in installed.items():
            saved = backup.originals[path]
            original = (_bounded_review_read(backup.root, saved.relative_to(backup.root).as_posix(), 2 << 20)
                        if saved is not None else None)
            current = _bounded_review_read(p.home, path.relative_to(p.home).as_posix(), 2 << 20, missing_ok=True)
            current_mode = stat.S_IMODE(path.stat().st_mode) if current is not None else None
            original_mode = stat.S_IMODE(saved.stat().st_mode) if saved is not None else None
            if (current, current_mode) != (original, original_mode):
                known = current is None or (current, current_mode) == (managed, managed_mode)
                if not known and path == self._folder_client_path() and candidate is not None:
                    known = (current, current_mode) == (self._managed_folder_client(candidate), 0o644)
                if not known and path == p.home / _ENTRYPOINTS[0]:
                    argv = self._legacy_argv(backup)
                    known = argv is not None and (current, current_mode) == (self._legacy_hold_bytes(backup, argv), 0o755)
                if not known:
                    raise DesktopError('安装配置已在恢复前被修改，请检查备份。')
                backup.changed.append(path)

        policy = p.state_root / '_supervisor/host_policy.json'
        saved_policy = backup.originals[policy]
        if saved_policy is not None:
            original_policy = _bounded_review_read(backup.root, saved_policy.relative_to(backup.root).as_posix(), 2 << 20)
            current_policy = _bounded_review_read(p.home, policy.relative_to(p.home).as_posix(), 2 << 20, missing_ok=True)
            if current_policy != original_policy:
                backup.changed.append(policy)
        if backup.originals[self.app_link] is None and os.path.lexists(self.app_link):
            if not _direct_link(self.app_link, p.current):
                raise DesktopError('应用程序链接已发生变化。')
            backup.changed.append(self.app_link)

    def _recover_first_install(self) -> bool:
        p = self.paths
        journal = ensure_safe_ctl_path(p.home, p.support / _HOST_INTENT)
        if not journal.exists():
            return False
        record = read_state(p.support, _HOST_INTENT, limit=8192)
        if (record.get('schema') != 1 or not isinstance(record.get('backup'), str)
                or not isinstance(record.get('version'), str) or not isinstance(record.get('files'), list)
                or any(not isinstance(item, str) for item in record.get('files', []))
                or any(type(record.get(key)) is not bool for key in ('supervisor', 'companion', 'disabled'))):
            raise DesktopError('安装恢复记录无法核实。')
        files, links = self._backup_paths()
        backup = _HostBackup(p.home, files, links, recovery=record)
        recovered = recover_release(p.support, p.state_root, lambda: self._stop(backup),
                                    lambda: self._configure(backup), self._ensure_live)
        current = self._current()
        if current is not None:
            if recovered or app_version(current) != record['version']:
                raise DesktopError('安装恢复记录与当前发行版本冲突。')
        else:
            candidate = ensure_safe_ctl_path(p.support, p.support / 'releases' / record['version'] / APP)
            self._track_recovery_changes(backup, candidate=candidate)
            self._restore_legacy(backup, {'loaded': record['supervisor']}, {'loaded': record['companion']}, record['disabled'])
        journal.unlink()
        return True

    def _recover_pending(self) -> None:
        if self._recover_first_install():
            return
        p = self.paths

        def start_previous() -> None:
            if not p.plist.is_file() or not p.companion_plist.is_file():
                raise DesktopError('缺少上一个托管版本的 LaunchAgent 配置。')
            self._managed_plist(p.plist, _SUPERVISOR, p.python)
            self._managed_plist(p.companion_plist, _COMPANION, p.current / _APP_EXE)
            # Recovery can run in a later process, after the current pointer was
            # switched back. Synchronize the public transport before old backend
            # startup, preserving the interrupted candidate copy in a backup.
            backup = _HostBackup(p.home, [self._folder_client_path()], set())
            backup.write(self._folder_client_path(), self._managed_folder_client(), 0o644)
            self._bootstrap(_SUPERVISOR, p.plist)
            self._bootstrap(_COMPANION, p.companion_plist)

        # Pending ordinary requests cannot drain until this journal is cleared.
        recover_release(p.support, p.state_root, self._stop, start_previous, self._ensure_live)

    def _activate(self, staged: Path, compatible_release: dict | None = None) -> dict:
        staged = self._bundle(staged)
        p = self.paths
        with maintenance_guard(p.state_root):
            self._recover_pending()
            original = self._current()
            if compatible_release is not None:
                version, gemini = self._fingerprint()
                if select_release([compatible_release], version, self._environment(gemini))['state'] != 'available':
                    raise DesktopError('安装版本或 Gemini 兼容性已变化，请重新检查更新。')
                if original is not None and (original / 'Contents/Resources/bin/agent-browser').is_file():
                    if not (staged / 'Contents/Resources/bin/agent-browser').is_file():
                        raise DesktopError('更新包缺少内置浏览器桥组件（agent-browser），已拒绝降级覆盖。')
            self._preflight_stop()
            previous_job = self._launch_info()
            previous_companion = self._launch_info(_COMPANION)
            self._known_job(previous_companion, p.companion_plist)
            was_disabled = self._disabled()
            ensure_safe_ctl_path(p.home, self.app_link.parent)
            if os.path.lexists(self.app_link) and not _direct_link(self.app_link, p.current):
                raise DesktopError('应用程序目录中存在另一个 PureGemini.app。')
            files, managed_links = self._backup_paths()
            backup = _HostBackup(p.home, files, managed_links)
            journal = p.support / _HOST_INTENT
            if original is None:
                record = {'schema': 1, 'backup': backup.root.name, 'version': app_version(staged),
                          'files': [path.relative_to(p.home).as_posix() for path, saved in backup.originals.items() if saved is not None],
                          'supervisor': previous_job['loaded'], 'companion': previous_companion['loaded'], 'disabled': was_disabled}
                safe_ctl_write_json(p.home, journal, record, mode=0o600)
            failures = []

            def run(callback):
                try:
                    return callback()
                except DesktopError as exc:
                    failures.append(str(exc))
                    raise

            try:
                stop = (lambda: self._stop(backup)) if original is None else self._stop
                result = activate_release(staged, p.support, p.state_root, lambda: run(stop),
                                          lambda: run(lambda: self._configure(backup)), lambda: run(self._ensure_live))
                if not result['ok'] and original is None and result.get('rolled_back'):
                    self._track_recovery_changes(backup, candidate=staged)
                    self._restore_legacy(backup, previous_job, previous_companion, was_disabled)
                if original is None and (result['ok'] or result.get('rolled_back')):
                    journal.unlink()
            except DesktopError as exc:
                return _reply(False, str(exc), backup_path=str(backup.root))
            except (OSError, ValueError, RuntimeError):
                return _reply(False, '安装未完成。请查看当前状态和备份。', backup_path=str(backup.root))
            message = ('已安装并通过当前服务的实时诊断。' if result['ok'] else
                       '安装未通过实时诊断，已恢复此前状态。' if result.get('rolled_back') else
                       '安装未完成，请检查服务和恢复状态。')
            if failures:
                message += ' ' + failures[0]
            reply = _reply(result['ok'], message, backup_path=str(backup.root), activation=result)
            if result['ok'] and original and result.get('previous_version') != result.get('version'):
                if self._launch_info(_COMPANION).get('loaded'):
                    try:
                        self._command('bootout', self._job(_COMPANION))
                        self._bootstrap(_COMPANION, p.companion_plist)
                    except DesktopError:
                        reply['details'] = '请退出并重新打开菜单栏助手以加载当前版本的界面。'
                else:
                    reply['details'] = '请退出并重新打开菜单栏助手以加载当前版本的界面。'
            return reply

    def install(self) -> dict:
        app = self.source_app or bundled_app()
        if app is None:
            raise DesktopError('请从完整的 PureGemini.app 启动安装。')
        return self._activate(app)

    def repair(self) -> dict:
        with maintenance_guard(self.paths.state_root):
            self._recover_pending()
            current = self._current()
            return self._activate(current) if current else self.install()

    def pause(self) -> dict:
        with maintenance_guard(self.paths.state_root):
            self._recover_pending()
            info, _ = self._service_ownership()
            if not info['loaded'] and not self.paths.plist.is_file():
                raise DesktopError('本地服务尚未安装。')
            self._preflight_stop()
            self._stop()
            self._command('disable', self._job(_SUPERVISOR))
        return _reply(True, '本地服务已暂停。')

    def resume(self) -> dict:
        with maintenance_guard(self.paths.state_root):
            self._recover_pending()
            if not self._current() or not self.paths.plist.is_file():
                raise DesktopError('请先安装或修复本地助手。')
            self._service_ownership()
            ensure_safe_ctl_path(self.paths.home, self.paths.plist)
            self._bootstrap(_SUPERVISOR, self.paths.plist)
            if not self._ensure_live():
                raise DesktopError('服务已请求启动，但尚未通过实时诊断。')
        return _reply(True, '本地服务已恢复并通过实时诊断。')

    def _managed_plist(self, path: Path, label: str, executable: Path) -> None:
        raw = _bounded_review_read(self.paths.home, path.relative_to(self.paths.home).as_posix(),
                                   1 << 20, missing_ok=True)
        if raw is None:
            return
        data = plistlib.loads(raw)
        if (not isinstance(data, dict) or data.get('Label') != label or not isinstance(data.get('ProgramArguments'), list)
                or data['ProgramArguments'][:1] != [str(executable)]):
            raise DesktopError('发现未由此助手管理的 LaunchAgent 配置。')

    def uninstall(self) -> dict:
        p = self.paths
        with maintenance_guard(p.state_root):
            self._recover_pending()
            if not self._current():
                raise DesktopError('没有找到由本地助手安装的版本。')
            self._managed_plist(p.plist, _SUPERVISOR, p.python)
            self._managed_plist(p.companion_plist, _COMPANION, p.current / _APP_EXE)
            self._preflight_stop()
            companion = self._launch_info(_COMPANION)
            self._known_job(companion, p.companion_plist)
            backup = _HostBackup(p.home, [p.plist, p.companion_plist], set())
            try:
                self._stop()
                self._command('disable', self._job(_SUPERVISOR))
                if companion['loaded']:
                    self._command('bootout', self._job(_COMPANION))
                self._command('disable', self._job(_COMPANION))
                backup.archive(p.plist)
                backup.archive(p.companion_plist)
            except (OSError, RuntimeError, ValueError):
                return _reply(False, '卸载尚未完成。安装配置已备份，可重新运行卸载或修复。', backup_path=str(backup.root))
        return _reply(True, '已注销本地服务和登录助手。', backup_path=str(backup.root),
                      details='已保留安装版本、工作区、策略、浏览器资料和备份。重新打开 PureGemini.app 并选择安装可恢复两个服务。')

    def _fingerprint(self) -> tuple[str, str | None]:
        current = self._current()
        return app_version(current) if current else __version__, gemini_metadata(self.gemini_app)['version']

    def _environment(self, gemini_version: str | None) -> dict:
        return dict(platform=sys.platform, arch=platform.machine(), gemini_version=gemini_version, capabilities=[])

    def _update_summary(self, selection: dict) -> dict:
        release = selection.get('release') or {}
        state = selection['state']
        return dict(state=state, message=_UPDATE_MESSAGES.get(state, selection['message']), version=release.get('version'))

    def check_updates(self) -> dict:
        try:
            version, gemini = self._fingerprint()
        except (OSError, ValueError, RuntimeError):
            summary = dict(state='unknown', message='无法核实当前安装版本。')
            return _reply(False, summary['message'], update=summary)
        try:
            selection = select_release(fetch_release_candidates(), version, self._environment(gemini))
            summary = self._update_summary(selection)
        except (FeedUnavailable, OSError, ValueError, RuntimeError):
            summary = dict(state='unavailable', message='无法访问或验证发布源。私有发布源需要另行取得访问权限。')
        cache = self.paths.state_root / _UPDATE_CACHE
        fields = {'update': summary}
        try:
            if os.path.lexists(cache):
                backup = _HostBackup(self.paths.home, [cache], set())
                fields['backup_path'] = str(backup.root)
            data = dict(summary, checked_version=version, checked_gemini=gemini, checked_at=time.time())
            safe_ctl_write_json(self.paths.home, cache, data, mode=0o600)
        except (OSError, ValueError, RuntimeError):
            return _reply(False, '无法写入本地更新检查记录。', **fields)
        return _reply(summary['state'] not in {'unknown', 'unavailable'}, summary['message'], **fields)

    def update(self) -> dict:
        try:
            version, gemini = self._fingerprint()
            selection = select_release(fetch_release_candidates(), version, self._environment(gemini))
            summary = self._update_summary(selection)
            if selection['state'] != 'available':
                return _reply(False, summary['message'], update=summary)
            release = selection['release']
            ensure_safe_ctl_path(self.paths.home, self.paths.support)
            self.paths.support.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                prune_old_releases(self.paths.support, keep=2)
            except Exception:
                pass
            with tempfile.TemporaryDirectory(prefix='.update-', dir=self.paths.support) as folder:
                private = Path(folder)
                package = download_release(release, private)
                app = stage_release(package, release['sha256'], private / 'staged')
                if app_version(app) != release['version']:
                    raise DesktopError('更新包版本与发布记录不一致。')
                result = self._activate(app, compatible_release=release)
                if result['ok']:
                    result['update'] = dict(state='up_to_date', message='已安装通过实时诊断的兼容更新。', version=release['version'])
                return result
        except FeedUnavailable:
            summary = dict(state='unavailable', message='无法访问或验证发布源或更新包。')
            return _reply(False, summary['message'], update=summary)

    def rollback(self) -> dict:
        with maintenance_guard(self.paths.state_root):
            self._recover_pending()
            previous = self._current('previous')
            if previous is None:
                raise DesktopError('没有可恢复的上一版。')
            return self._activate(previous)

    def browser_open(self) -> dict:
        with operation_lease(self.paths.state_root, 'browser-open'):
            code, message = execute_browser({'visible': True, 'steps': [{'action': 'launch'}]}, self.paths.state_root)
        return _reply(code == 0, '已打开专用浏览器。' if code == 0 else message[:600])

    def _connect_personal_channel(self, channel: str, lease_name: str) -> dict:
        with operation_lease(self.paths.state_root, lease_name):
            py = str(self.paths.python) if self.paths.python.is_file() else sys.executable
            ok, message = connect_user_chrome(
                self.paths.state_root,
                home=self.paths.home,
                channel=channel,
                wait_seconds=75.0,
                activate_browser=True,
                python_executable=py,
            )
        return _reply(ok, message[:600], status=self.status())

    def user_browser_connect(self) -> dict:
        return self._connect_personal_channel('auto', 'user-browser-connect')

    def chrome_connect(self) -> dict:
        return self._connect_personal_channel('chrome', 'chrome-connect')

    def chrome_beta_connect(self) -> dict:
        return self._connect_personal_channel('chrome_beta', 'chrome-beta-connect')

    def resume_prompt(self, project: str = '') -> dict:
        ws = ensure_safe_ctl_path(self.paths.home, self.paths.ws_root)
        uc = user_browser_status(self.paths.state_root, home=self.paths.home, channel='chrome')
        ub = user_browser_status(self.paths.state_root, home=self.paths.home, channel='chrome_beta')
        res = build_project_resume_prompt(
            ws,
            self.paths.state_root,
            project_name=project,
            chrome_ready=(uc.get('state') == 'ready'),
            beta_ready=(ub.get('state') == 'ready'),
        )
        return _reply(bool(res.get('ok')), str(res.get('message', '')), details=res.get('details'), project=res.get('project', ''), status=self.status())

    def compact_handoff(self, project: str = '') -> dict:
        ws = ensure_safe_ctl_path(self.paths.home, self.paths.ws_root)
        uc = user_browser_status(self.paths.state_root, home=self.paths.home, channel='chrome')
        ub = user_browser_status(self.paths.state_root, home=self.paths.home, channel='chrome_beta')
        res = prepare_compact_handoff(
            ws,
            self.paths.state_root,
            project_name=project,
            chrome_ready=(uc.get('state') == 'ready'),
            beta_ready=(ub.get('state') == 'ready'),
        )
        return _reply(
            bool(res.get('ok')),
            str(res.get('message', '')),
            details=res.get('details'),
            project=res.get('project', ''),
            snapshot_id=res.get('snapshot_id', ''),
            status=self.status(),
        )

    def gemini_reconnect(self) -> dict:
        res = reconnect_gemini_app(gemini_app=self.gemini_app, preserve_focus=False, notify=False)
        return _reply(bool(res.get('ok')), str(res.get('message', '')), status=self.status())

    def gemini_auto_heal_toggle(self) -> dict:
        cur = get_auto_heal_config(self.paths.state_root)
        updated = set_auto_heal_enabled(self.paths.state_root, not bool(cur.get('enabled', False)))
        msg = (
            '已开启「自动修复僵死的 Gemini」（仅在外网畅通且连续 iRPC code=4 时自动重连）。'
            if updated['enabled']
            else '已关闭「自动修复僵死的 Gemini」（保留只读诊断与手动一键重启）。'
        )
        return _reply(True, msg, auto_heal=updated, status=self.status())

    def plan_lock(self, project: str = '', include_daemons: bool = False) -> dict:
        res = set_plan_mode(
            self.paths.ws_root,
            self.paths.state_root,
            True,
            project_name=project,
            include_daemons=include_daemons,
        )
        return _reply(bool(res.get('ok')), str(res.get('message', '')), plan_mode=get_plan_mode_status(self.paths.ws_root, self.paths.state_root), status=self.status())

    def plan_unlock(self, project: str = '', ttl_minutes: int = 0) -> dict:
        res = set_plan_mode(
            self.paths.ws_root,
            self.paths.state_root,
            False,
            project_name=project,
            ttl_minutes=ttl_minutes,
        )
        return _reply(bool(res.get('ok')), str(res.get('message', '')), plan_mode=get_plan_mode_status(self.paths.ws_root, self.paths.state_root), status=self.status())

    def plan_toggle(self, project: str = '', ttl_minutes: int = 0) -> dict:
        cur = get_plan_mode_status(self.paths.ws_root, self.paths.state_root)
        if project.strip():
            proj = resolve_project(self.paths.ws_root, self.paths.state_root, project.strip())
            currently_locked = bool(proj and proj.get('plan_locked'))
        else:
            currently_locked = bool(cur.get('global_locked') or cur.get('locked_projects'))
        return self.plan_unlock(project, ttl_minutes=ttl_minutes) if currently_locked else self.plan_lock(project)

    def snapshot_create(self, project: str = '') -> dict:
        proj = resolve_project(self.paths.ws_root, self.paths.state_root, project)
        if proj is None:
            return _reply(False, f'未找到项目 `{project}`。', status=self.status())
        snap = create_turn_snapshot(proj, trigger='manual_menu')
        render_session_ledger(self.paths.ws_root, self.paths.state_root)
        return _reply(True, f'已为 `{project}` 创建快照 `{snap["snapshot_id"]}`。', snapshot=snap, status=self.status())

    def undo_turn(self, project: str = '') -> dict:
        if not project.strip():
            return _reply(False, '请指定要撤销改动的项目名称。', status=self.status())
        res = undo_last_turn(self.paths.ws_root, self.paths.state_root, project.strip())
        return _reply(bool(res.get('ok')), str(res.get('message', '')), backup_path=res.get('safety_backup', ''), status=self.status())

    def folder_adopt(self, folder: Path | None) -> dict:
        if folder is None:
            return _reply(False, '请选择要打开或纳管的文件夹。')
        res = adopt_or_import_folder(self.paths.ws_root, self.paths.state_root, folder)
        return _reply(bool(res.get('ok')), str(res.get('message', '')), details=res.get('details'), project=res.get('project'), status=self.status())

    def inspect_any_folder(self, folder: Path | None) -> dict:
        if folder is None:
            return _reply(False, '请选择一个项目文件夹。')
        p = Path(folder)
        if not p.is_dir():
            return _reply(False, f'所选目录不存在：{p}')
        from .git_ops import parse_porcelain_z, sh_git
        from .platform_compat import IS_WINDOWS
        if (p / '.git').exists():
            if not IS_WINDOWS and Path('/usr/bin/git').exists():
                from .project_entry import ProjectEntry
                insp = ProjectEntry(self.paths).inspect(p)
                if insp.get('ok'):
                    proj_info = dict(insp.get('project') or {})
                    dirty_files = [rel for _, rel, _ in parse_porcelain_z(p, untracked_all=False) if rel] if proj_info.get('dirty') else []
                    return _reply(
                        True,
                        insp.get('message', ''),
                        folder_info={
                            'kind': 'git_slot',
                            'name': str(proj_info.get('name') or p.name),
                            'path': str(p),
                            'dirty': bool(proj_info.get('dirty', False)),
                            'dirty_count': len(dirty_files),
                            'dirty_files': dirty_files[:12],
                            'exists': bool(proj_info.get('exists', False)),
                        },
                    )
                return _reply(False, str(insp.get('message') or '无法核实 Git 仓库。'))
            # Cross-platform Git inspection fallback (Windows / non-standard git prefix)
            rc_top, top_out = sh_git(['rev-parse', '--show-toplevel'], cwd=p)
            rc_head, _ = sh_git(['rev-parse', '--verify', 'HEAD^{commit}'], cwd=p)
            if rc_top != 0 or not top_out.strip() or rc_head != 0:
                return _reply(False, '无法核实 Git 仓库根目录或已提交的 HEAD；请先完成首次提交。')
            dirty_files = [rel for _, rel, _ in parse_porcelain_z(p, untracked_all=False) if rel]
            return _reply(
                True,
                f'已识别 Git 仓库「{p.name}」。',
                folder_info={
                    'kind': 'git_slot',
                    'name': p.name,
                    'path': str(p),
                    'dirty': bool(dirty_files),
                    'dirty_count': len(dirty_files),
                    'dirty_files': dirty_files[:12],
                    'exists': False,
                },
            )
        return _reply(
            True,
            f'将按普通文件夹安全纳管「{p.name}」。',
            folder_info={
                'kind': 'managed_dir',
                'name': p.name,
                'path': str(p),
                'dirty': False,
                'dirty_count': 0,
                'dirty_files': [],
                'exists': False,
            },
        )

    def open_any_folder(self, folder: Path | None) -> dict:
        if folder is None:
            return _reply(False, '请选择一个项目文件夹。')
        p = Path(folder)
        if not p.is_dir():
            return _reply(False, f'所选目录不存在：{p}')
        if (p / '.git').exists():
            from .project_entry import ProjectEntry
            res = ProjectEntry(self.paths).open(p)
            res['status'] = self.status()
            return res
        return self.folder_adopt(p)

    def folder_sync_back(self, project: str = '', dry_run: bool = False) -> dict:
        if not project.strip():
            return _reply(False, '请指定要同步回原目录的项目名称。')
        res = sync_back_managed_folder(self.paths.ws_root, self.paths.state_root, project.strip(), dry_run=dry_run)
        return _reply(bool(res.get('ok')), str(res.get('message', '')), backup_path=res.get('backup_path', ''), diff=res, status=self.status())

    def secret_list(self, scope: str = '') -> dict:
        vault = list_secret_keys(self.paths.state_root, scope)
        lines: list[str] = []
        if 'keys' in vault:
            lines.append(f"作用域 `{vault['scope']}` 已有密钥键名（明文不展示）：")
            for item in vault['keys']:
                lines.append(f"- {item['key']} (len={item['length']})")
            if not vault['keys']:
                lines.append("- （暂无已录入密钥）")
        else:
            for sc, keys in (vault.get('scopes') or {}).items():
                lines.append(f"[{sc}] " + (", ".join(k['key'] for k in keys) or "（空）"))
            if not lines:
                lines.append("本机密钥保险箱暂无已录入密钥。")
        return _reply(True, '已读取本地密钥清单（仅键名，不含明文）。', details="\n".join(lines), vault=vault)

    def secret_set(self, scope: str = 'global', key: str = '', value: str = '', dotenv_text: str = '') -> dict:
        try:
            if dotenv_text.strip():
                res = set_secrets_from_dotenv(self.paths.state_root, scope or 'global', dotenv_text)
                return _reply(True, f'已安全写入 {len(res["keys_updated"])} 个密钥到本机私有保险箱（{res["scope"]}）。', vault=list_secret_keys(self.paths.state_root, scope or 'global'))
            res = set_secret(self.paths.state_root, scope or 'global', key, value)
            return _reply(True, f'已安全保存密钥 `{res["key"]}` 到本机私有保险箱（{res["scope"]}）。', vault=list_secret_keys(self.paths.state_root, scope or 'global'))
        except ValueError as exc:
            return _reply(False, str(exc))

    def secret_delete(self, scope: str = 'global', key: str = '') -> dict:
        try:
            res = delete_secret(self.paths.state_root, scope or 'global', key)
            return _reply(True, f'已从本机保险箱移除 `{res["key"]}`。' if res['deleted'] else f'未找到密钥 `{res["key"]}`。', vault=list_secret_keys(self.paths.state_root, scope or 'global'))
        except ValueError as exc:
            return _reply(False, str(exc))

    def share_file(self, path: Path | None) -> dict:
        if path is None:
            return _reply(False, '请选择要临时共享给 Gemini 的文件或文件夹。')
        from .read_relay import share_path_to_workspace
        res = share_path_to_workspace(self.paths.ws_root, self.paths.state_root, path, home=self.paths.home)
        return _reply(bool(res.get('ok')), str(res.get('message', '')), details=res.get('details'), shared_item=res, status=self.status())

    def clear_shared(self) -> dict:
        from .read_relay import clear_shared_dir
        res = clear_shared_dir(self.paths.ws_root)
        return _reply(bool(res.get('ok')), str(res.get('message', '')), shared_clear=res, status=self.status())

    def relay_status_op(self) -> dict:
        from .read_relay import relay_status
        st = relay_status(self.paths.ws_root, self.paths.state_root)
        return _reply(True, '已读取白名单只读中转状态。', read_relay=st, status=self.status())

    def relay_toggle(self) -> dict:
        from .read_relay import read_relay_config, set_read_relay_enabled
        cur = read_relay_config(self.paths.state_root)
        updated = set_read_relay_enabled(self.paths.state_root, not bool(cur.get('enabled', False)))
        state_lbl = '已启用' if updated['enabled'] else '已关闭'
        cnt = len(updated.get('allow_dirs') or [])
        extra = '（当前白名单为空，请再添加需要放行的目录）' if updated['enabled'] and cnt == 0 else f'（已放行 {cnt} 个目录）'
        return _reply(True, f'白名单只读中转{state_lbl}{extra}。', read_relay=updated, status=self.status())

    def relay_add_dir(self, path: Path | None) -> dict:
        if path is None:
            return _reply(False, '请选择要加入只读白名单的目录。')
        from .read_relay import add_read_relay_dir
        res = add_read_relay_dir(self.paths.state_root, path, home=self.paths.home)
        return _reply(bool(res.get('ok')), str(res.get('message', '')), read_relay=res.get('config'), status=self.status())

    def relay_remove_dir(self, path: Path | None) -> dict:
        if path is None:
            return _reply(False, '请指定要移除的白名单目录。')
        from .read_relay import remove_read_relay_dir
        res = remove_read_relay_dir(self.paths.state_root, str(path))
        return _reply(bool(res.get('ok')), str(res.get('message', '')), read_relay=res.get('config'), status=self.status())

    def connection_instructions(self) -> dict:
        command = shlex.join([str(self.paths.python), '-B', str(self.paths.code / _ENTRYPOINTS[2]),
                              '--workspaces-root', str(self.paths.ws_root), '--state-root', str(self.paths.state_root)])
        details = ('在 Gemini Tasks 的 Connected Folders 中连接以下工作目录，再点击本助手的「接入自检」，'
                   '复制完整说明到 Gemini 完成实际往返。\n' + str(self.paths.ws_root)
                   + '\n\n当前安装的客户端副本经校验后，自检会提供原生命令说明。旧版包保留文件信箱说明；新版副本缺失或不匹配时，请先点击「修复」。'
                   '\n\n支持本地 MCP 的客户端仍可使用以下 stdio 命令：\n' + command)
        return _reply(True, '已准备本地接入说明。', details=details)

    def connection_test(self) -> dict:
        gemini = gemini_metadata(self.gemini_app)
        client = self._native_client_info()
        if self._client_repair_required(client):
            return _reply(False, _CONNECTION_MESSAGES['client-version-unknown'])
        probe = begin_probe(self.paths.ws_root, self.paths.state_root, gemini['version'],
                            transport='native-shell' if client else 'mailbox',
                            client_version=client.get('client_version') if client else None,
                            client_protocol=client.get('client_protocol') if client else None)
        details = probe.pop('instructions')
        return _reply(True, '已生成接入测试。请在 15 分钟内完成。', details=details, probe=probe)

    def dispatch(
        self,
        action: str,
        *,
        project: str = '',
        folder: Path | None = None,
        path: Path | None = None,
        scope: str = '',
        key: str = '',
        value: str = '',
        dotenv_text: str = '',
        dry_run: bool = False,
        ttl_minutes: int = 0,
    ) -> dict:
        target_path = path if path is not None else folder
        operations = {'status': lambda: _reply(True, '本地状态已读取。', status=self.status()), 'doctor': self.doctor,
                      'setup-status': self.setup_status,
                      'install': self.install, 'repair': self.repair, 'pause': self.pause, 'resume': self.resume,
                      'uninstall': self.uninstall, 'check-updates': self.check_updates, 'update': self.update, 'rollback': self.rollback,
                      'browser-open': self.browser_open, 'user-browser-connect': self.user_browser_connect,
                      'chrome-connect': self.chrome_connect, 'chrome-beta-connect': self.chrome_beta_connect,
                      'resume-prompt': lambda: self.resume_prompt(project=project),
                      'compact-handoff': lambda: self.compact_handoff(project=project),
                      'gemini-reconnect': self.gemini_reconnect,
                      'gemini-auto-heal-toggle': self.gemini_auto_heal_toggle,
                      'plan-lock': lambda: self.plan_lock(project=project),
                      'plan-unlock': lambda: self.plan_unlock(project=project, ttl_minutes=ttl_minutes),
                      'plan-toggle': lambda: self.plan_toggle(project=project, ttl_minutes=ttl_minutes),
                      'snapshot-create': lambda: self.snapshot_create(project=project),
                      'undo-turn': lambda: self.undo_turn(project=project),
                      'folder-adopt': lambda: self.folder_adopt(folder),
                      'inspect-any-folder': lambda: self.inspect_any_folder(folder),
                      'open-any-folder': lambda: self.open_any_folder(folder),
                      'folder-sync-back': lambda: self.folder_sync_back(project=project, dry_run=dry_run),
                      'share-file': lambda: self.share_file(target_path),
                      'clear-shared': self.clear_shared,
                      'relay-status': self.relay_status_op,
                      'relay-toggle': self.relay_toggle,
                      'relay-add-dir': lambda: self.relay_add_dir(target_path),
                      'relay-remove-dir': lambda: self.relay_remove_dir(target_path),
                      'secret-list': lambda: self.secret_list(scope=scope),
                      'secret-set': lambda: self.secret_set(scope=scope or 'global', key=key, value=value, dotenv_text=dotenv_text),
                      'secret-delete': lambda: self.secret_delete(scope=scope or 'global', key=key),
                      'connection-instructions': self.connection_instructions,
                      'connection-test': self.connection_test}
        operation = operations.get(action)
        if operation is None:
            return _reply(False, 'UNKNOWN_OPERATION')
        try:
            return operation()
        except ActivityError:
            return _reply(False, '有任务或维护进行中，或者无法核实任务状态。')
        except DesktopError as exc:
            return _reply(False, str(exc))
        except (OSError, ValueError, RuntimeError):
            return _reply(False, '无法安全完成本地助手操作。请检查安装和当前登录会话。')
