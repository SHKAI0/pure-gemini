"""A fixed, conservative project entry for the native companion."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import time

from .activity import ActivityError, operation_lease
from .code_intelligence import detect_project_recipes
from .desktop_state import DesktopPaths, read_state
from .git_ops import assert_dirs_disjoint, safe_ctl_write_json
from .mcp_server import HarnessBridge
from .platform_compat import is_symlink_or_junction, lock_file
from .supervisor import redact_secrets


class ProjectError(ValueError):
    pass


def _slot(repo: Path) -> str:
    slug = re.sub('[^A-Za-z0-9-]+', '-', repo.name).strip('-')[:20] or 'repo'
    return 'project-' + slug + '-' + hashlib.sha256(str(repo).encode()).hexdigest()[:16]


def _diagnostic_text(value: str, limit: int) -> str:
    text = redact_secrets(value)
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text)
    text = ''.join(c if c in '\n\t' or ord(c) >= 32 and ord(c) != 127 else ' ' for c in text)
    return text.encode('utf-8', 'replace')[:limit].decode('utf-8', 'ignore')


def _path(value: Path) -> Path:
    path = Path(value)
    if (not path.is_absolute() or '..' in path.parts or len(str(path).encode()) > 2048
            or any(ord(c) < 32 or ord(c) == 127 for c in str(path))):
        raise ProjectError('请选择绝对路径的 Git 仓库根目录。')
    for part in (path, *path.parents):
        if is_symlink_or_junction(part):
            raise ProjectError('项目或工作区路径含符号链接，无法核实实际位置。')
    return path


def _git(repo: Path, args: list[str], *, truncate: bool = False,
         configuration: list[str] | None = None) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env['GIT_OPTIONAL_LOCKS'] = '0'
    command = ['/usr/bin/git', '-c', 'core.fsmonitor=false', '-c', 'core.untrackedCache=false']
    for item in configuration or []:
        command.extend(['-c', item])
    command.extend(args)
    deadline = time.monotonic() + 8
    data = bytearray()
    with subprocess.Popen(command, cwd=str(repo), env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([child.stdout], [], [], remaining)[0]:
                    raise ProjectError('Git 检查超时，未自动重试。')
                chunk = os.read(child.stdout.fileno(), 4096)
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > 64 * 1024:
                    if truncate:
                        return 0, 'changed'
                    raise ProjectError('Git 检查结果过大，无法核实项目。')
            code = child.wait(timeout=max(.01, deadline - time.monotonic()))
            return code, data.decode('utf-8', 'replace').strip()
        except subprocess.TimeoutExpired as exc:
            raise ProjectError('Git 检查超时，未自动重试。') from exc
        finally:
            if child.poll() is None:
                child.kill()


def _required(repo: Path, args: list[str]) -> str:
    rc, value = _git(repo, args)
    if rc or not value:
        raise ProjectError('无法核实 Git 仓库根目录和已提交的 HEAD；请先完成首次提交。')
    return value


def _dirty(repo: Path) -> bool:
    code, keys = _git(repo, ['config', '--name-only', '--get-regexp', r'^filter\..*\.(clean|smudge|process|required)$'])
    if code not in (0, 1):
        raise ProjectError('无法核实 Git 文件过滤器配置。')
    overrides = []
    for key in keys.splitlines():
        if not re.fullmatch(r'filter\..+\.(clean|smudge|process|required)', key):
            raise ProjectError('Git 文件过滤器名称无法安全核实。')
        overrides.append(key + ('=false' if key.endswith('.required') else '='))
    # Status can invoke clean/process filters to compare equal-length files.
    # These overrides affect this read-only child only, never stored Git config.
    rc, output = _git(repo, ['status', '--porcelain', '--untracked-files=normal', '--ignore-submodules=all'],
                      truncate=True, configuration=overrides)
    if rc:
        raise ProjectError('无法核实工作区改动。')
    return bool(output)


class ProjectEntry:
    def __init__(self, paths: DesktopPaths):
        self.paths = paths

    def _inspect(self, value: Path) -> dict:
        repo = _path(value)
        if not repo.is_dir():
            raise ProjectError('所选 Git 仓库目录不存在。')
        for root in (self.paths.ws_root, self.paths.state_root):
            _path(root)
            assert_dirs_disjoint(repo, 'project', root, 'managed root')
        if (repo / '.git').is_symlink():
            raise ProjectError('Git 元数据路径含符号链接。')
        top = _required(repo, ['rev-parse', '--show-toplevel'])
        if Path(top).resolve() != repo:
            raise ProjectError('请选择 Git 仓库根目录，不要选择其中的子目录。')
        commit = _required(repo, ['rev-parse', '--verify', 'HEAD^{commit}'])
        if not re.fullmatch('[0-9a-f]{40,64}', commit):
            raise ProjectError('Git HEAD 无法核实。')
        branch = _required(repo, ['rev-parse', '--abbrev-ref', 'HEAD'])
        common = Path(_required(repo, ['rev-parse', '--git-common-dir']))
        common = _path((repo / common).absolute()).resolve()
        slot = _slot(repo)
        project = dict(repo=str(repo), name=repo.name, base_branch=branch, base_commit=commit,
                       dirty=_dirty(repo), slot=slot, worktree=str(self.paths.ws_root / slot / 'worktree'),
                       exists=False, suggested_recipe=detect_project_recipes(repo))
        existing = self._existing(project, common)
        if existing is not None:
            project['exists'] = True
        return project

    def _existing(self, project: dict, common: Path | None = None) -> dict | None:
        repo, tree = Path(project['repo']), Path(project['worktree'])
        slot = project['slot']
        state, ctl = self.paths.state_root / slot, tree.parent / 'ctl'
        for path in (tree, ctl, state):
            _path(path)
        if not tree.parent.exists() and not state.exists():
            return None
        binding = read_state(self.paths.state_root, slot + '/binding.json')
        config = read_state(self.paths.state_root, slot + '/slot_config.json')
        branch = 'pure-gemini/' + slot
        if (not binding or not config or binding.get('main_repo') != str(repo)
                or binding.get('repo') != str(tree) or binding.get('ctl') != str(ctl)
                or config.get('main_repo') != str(repo) or config.get('slot') != slot
                or config.get('branch') != branch or not tree.is_dir()):
            raise ProjectError('槽位已有内容但项目绑定无法核实；未覆盖配置或工作文件。')
        if (tree / '.git').is_symlink():
            raise ProjectError('槽位 Git 元数据含符号链接。')
        if Path(_required(tree, ['rev-parse', '--show-toplevel'])).resolve() != tree:
            raise ProjectError('槽位工作树位置无法核实。')
        source_common = common or (repo / _required(repo, ['rev-parse', '--git-common-dir'])).resolve()
        target_common = (tree / _required(tree, ['rev-parse', '--git-common-dir'])).resolve()
        if source_common != target_common or _required(tree, ['rev-parse', '--abbrev-ref', 'HEAD']) != branch:
            raise ProjectError('槽位的仓库或分支身份不匹配；未重置现有工作树。')
        if not (ctl / 'HANDOFF.md').is_file() or (ctl / 'HANDOFF.md').is_symlink():
            raise ProjectError('槽位接入说明尚未就绪，未重新创建槽位。')
        return config

    def inspect(self, repo: Path) -> dict:
        try:
            project = self._inspect(repo)
            message = '已核实项目；未提交的改动保留在原仓库。' if project['dirty'] else '已核实项目当前提交。'
            return dict(ok=True, message=message, project=project)
        except (OSError, ValueError, RuntimeError) as exc:
            return self._failure(repo, exc)

    def _failure(self, repo: Path, error: Exception) -> dict:
        result = dict(ok=False, message=_diagnostic_text(str(error), 1600))
        try:
            repo = _path(repo)
            slot = _slot(repo)
            records = _path(self.paths.state_root / '_desktop/project-entry')
            diagnostic = read_state(records, slot + '.bridge.json', limit=24 * 1024)
            confirmed = read_state(records, slot + '.confirmed.json')
            if (not confirmed and diagnostic.get('repo') == str(repo)
                    and diagnostic.get('slot') == slot and type(diagnostic.get('rc')) is int
                    and isinstance(diagnostic.get('body'), str)):
                location = str(records / (slot + '.bridge.json'))
                result['diagnostic_path'] = location
                result['message'] += ('\n需人工核实并恢复半成品槽位；未删除、重置或重复投递。'
                                      '\n诊断记录：' + location + '\n上次后台返回（'
                                      + str(diagnostic['rc']) + '）：\n'
                                      + _diagnostic_text(diagnostic['body'], 8192))
        except (OSError, ValueError, RuntimeError):
            pass  # Keep the original failure if its private diagnostics are unavailable.
        return result

    def _record_bridge(self, project: dict, records: Path, code: int, body: str) -> None:
        body = _diagnostic_text(body, 8192)
        match = re.search(r'\b(?:bridge_[0-9a-f]{12}|inproc_[0-9a-f]{10})\b', body)
        safe_ctl_write_json(records, records / (project['slot'] + '.bridge.json'), {
            'repo': project['repo'], 'slot': project['slot'], 'rc': code, 'body': body,
            'request_id': match.group(0) if match else None,
            'intent_path': str(records / (project['slot'] + '.json')),
        }, mode=0o600)

    def _check_checkout(self, repo: Path) -> None:
        rc, conditional = _git(repo, ['config', '--get-regexp', r'^includeif\..*\.path$'])
        if rc not in (0, 1) or conditional:
            raise ProjectError('仓库存在条件 includeIf 配置，无法在源分支核实目标分支/工作树配置；未自动创建。请先人工核实。')
        rc, hook = _git(repo, ['rev-parse', '--git-path', 'hooks'])
        if rc:
            raise ProjectError('无法核实 Git hooks 目录。')
        path = repo / hook
        if path.exists():
            if not path.is_dir():
                raise ProjectError('Git hooks 目录无法核实。')
            for name in ('post-checkout', 'post-index-change', 'reference-transaction'):
                candidate = path / name
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    raise ProjectError('仓库配置了可执行 Git hook。入口不会自动运行仓库脚本，请先人工处理。')
        rc, filters = _git(repo, ['config', '--show-scope', '--get-regexp', r'^filter\..*\.(clean|smudge|process)$'])
        if rc not in (0, 1):
            raise ProjectError('仓库配置了 checkout filter。入口不会自动运行下载或转换脚本，请先人工处理。')
        if filters:
            global_filter_names: set[str] = set()
            for line in filters.splitlines():
                parts = line.split(None, 2)
                if len(parts) < 2:
                    raise ProjectError('仓库配置了 checkout filter。入口不会自动运行下载或转换脚本，请先人工处理。')
                scope, key = parts[0].lower(), parts[1]
                if scope not in ('system', 'global'):
                    raise ProjectError('仓库配置了 checkout filter。入口不会自动运行下载或转换脚本，请先人工处理。')
                match = re.match(r'^filter\.(.+)\.(?:clean|smudge|process)$', key)
                if match:
                    global_filter_names.add(match.group(1))
            if global_filter_names:
                attr_paths: list[Path] = []
                rc_attr, info_attr = _git(repo, ['rev-parse', '--git-path', 'info/attributes'])
                if rc_attr == 0 and info_attr:
                    p_info = Path(info_attr) if Path(info_attr).is_absolute() else (repo / info_attr)
                    if p_info.is_file():
                        attr_paths.append(p_info)
                rc_ls, tracked_attrs = _git(repo, ['ls-files', '--', '.gitattributes', '**/.gitattributes'])
                if rc_ls == 0 and tracked_attrs:
                    for rel in tracked_attrs.splitlines():
                        p_attr = repo / rel
                        if p_attr.is_file():
                            attr_paths.append(p_attr)
                root_attr = repo / '.gitattributes'
                if root_attr.is_file() and root_attr not in attr_paths:
                    attr_paths.append(root_attr)
                for p_attr in attr_paths:
                    try:
                        attr_text = p_attr.read_text(encoding='utf-8', errors='replace')
                    except OSError:
                        raise ProjectError('仓库配置了 checkout filter。入口不会自动运行下载或转换脚本，请先人工处理。')
                    for fname in global_filter_names:
                        if re.search(rf'(?:^|\s)filter={re.escape(fname)}(?:\s|$)', attr_text):
                            raise ProjectError('仓库配置了 checkout filter。入口不会自动运行下载或转换脚本，请先人工处理。')
        rc, monitor = _git(repo, ['config', '--get-all', 'core.fsmonitor'])
        if rc not in (0, 1) or any(v.lower() not in ('false', 'true', '') for v in monitor.splitlines()):
            raise ProjectError('仓库配置了外部文件监控脚本，入口不会自动运行它。')

    def _ready(self, project: dict, *, reused: bool) -> dict:
        config = self._existing(project)
        if config is None:
            raise ProjectError('创建结果未确认：尚未核实工作树与接入说明，请勿重复创建。')
        project['exists'] = True
        configured = str(config.get('verify_cmd') or '').strip().lower() not in ('', 'none', 'skip')
        tree = Path(project['worktree'])
        suggested = project.get('suggested_recipe') or detect_project_recipes(Path(project['repo']))
        sug_cmd = str(suggested.get('verify_cmd') or 'none')
        sug_hint = (f"（自动嗅探到建议配方：`{sug_cmd}`，确认安全后可通过 `slot_open` 启用）"
                    if sug_cmd not in ('', 'none') else '')
        note = ('已有测试配方；仍须实际执行验证，不能沿用旧 PASS。' if configured else
                f'尚未配置项目测试配方{sug_hint}。先确认并配置实际测试命令，再验证；不得把 none/skip 当作验证通过。')
        details = ('请接入此 Pure-Gemini 项目。\n'
                   'Connected Folders：' + str(self.paths.ws_root) + '\n'
                   '先读取：' + str(self.paths.ws_root / '_supervisor/ctl/HANDOFF.md') + '\n'
                   '项目说明：' + str(tree.parent / 'ctl/HANDOFF.md') + '\n'
                   '槽位：' + project['slot'] + '\n工作树：' + str(tree) + '\n'
                   '原生文件工具只在该工作树读改代码；验证和受管服务按 HANDOFF 调用。\n'
                   + note + '\n未提交的原仓库改动没有复制到工作树。已有工作树的未提交改动必须保留。\n'
                   '先检查当前代码和任务状态，再等我描述要完成的任务；不要自行创建替代槽位或提交代码。')
        return dict(ok=True, message='已复用现有项目工作树。' if reused else '已创建独立项目工作树。',
                    project=project, details=details, reused=reused, verification_configured=configured)

    def _confirm_intent(self, project: dict, records: Path) -> None:
        intent = read_state(records, project['slot'] + '.json')
        if not intent:
            return
        saved = intent.get('project')
        if (not isinstance(saved, dict) or any(saved.get(key) != project[key] for key in ('repo', 'slot', 'worktree'))
                or not isinstance(saved.get('base_commit'), str)
                or not re.fullmatch('[0-9a-f]{40,64}', saved['base_commit'])):
            raise ProjectError('原始创建记录无法核实；未重试或覆盖工作树。')
        expected = {key: saved[key] for key in ('repo', 'slot', 'base_commit')}
        filename = project['slot'] + '.confirmed.json'
        confirmed = read_state(records, filename)
        if confirmed:
            if confirmed != expected:
                raise ProjectError('创建确认记录不匹配，未自动修复。')
            return
        if _required(Path(project['worktree']), ['rev-parse', 'HEAD']) != saved['base_commit']:
            raise ProjectError('上一次创建结果未确认：现有 HEAD 与原始创建提交不一致，未自动重置。')
        safe_ctl_write_json(records, records / filename, expected, mode=0o600)

    def open(self, repo: Path) -> dict:
        project = None
        try:
            project = self._inspect(repo)
            bridge = HarnessBridge(self.paths.ws_root, self.paths.state_root)
            code, _ = bridge.call_supervisor({'action': 'desktop_health'}, timeout=2)
            if code:
                raise ProjectError('后台离线或未响应，请先在助手中恢复后台并诊断；未创建项目。')
            with operation_lease(self.paths.state_root, 'project-open'):
                records = _path(self.paths.state_root / '_desktop/project-entry')
                records.mkdir(parents=True, exist_ok=True, mode=0o700)
                lock = records / (project['slot'] + '.lock')
                _path(lock)
                fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                with os.fdopen(fd, 'r+b') as handle:
                    info = os.fstat(handle.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ProjectError('项目锁无法核实。')
                    try:
                        lock_file(handle)
                    except BlockingIOError as exc:
                        raise ProjectError('该项目正在建立或检查，请等待当前操作完成。') from exc
                    project = self._inspect(repo)
                    if project['exists']:
                        self._confirm_intent(project, records)
                        return self._ready(project, reused=True)
                    intent_path = records / (project['slot'] + '.json')
                    _path(intent_path)
                    if any((records / (project['slot'] + suffix)).exists()
                           for suffix in ('.json', '.bridge.json', '.confirmed.json')):
                        raise ProjectError('上一次创建结果未确认；未重复投递。请先诊断后台并核实原请求。')
                    branch = 'pure-gemini/' + project['slot']
                    rc, _ = _git(Path(project['repo']), ['show-ref', '--verify', '--quiet', 'refs/heads/' + branch])
                    if rc != 1:
                        raise ProjectError('项目工作分支已存在或无法核实，但没有匹配的槽位绑定；未采用或重置该分支。')
                    self._check_checkout(Path(project['repo']))
                    safe_ctl_write_json(records, intent_path, dict(project=project, phase='submitted-or-unconfirmed'), mode=0o600)
                    payload = dict(action='slot_open', main_repo=project['repo'], slot=project['slot'],
                                   branch=branch, verify='none', quick_verify='none',
                                   deps_cmd='', dev_cmd='', spawn_daemon=True, skip_startup_verify=True)
                    code, body = bridge.call_supervisor(payload, timeout=35)
                    self._record_bridge(project, records, code, body)
                    if code:
                        raise ProjectError('创建结果未确认或被后台拒绝；未重试。请先诊断后台并核实原请求。')
                    config = self._existing(project)
                    if config is None or _required(Path(project['worktree']), ['rev-parse', 'HEAD']) != project['base_commit']:
                        raise ProjectError('创建结果未确认：工作树与原始 HEAD 不一致，未自动重置或重试。')
                    self._confirm_intent(project, records)
                    return self._ready(project, reused=False)
        except ActivityError:
            return dict(ok=False, message='维护正在进行或状态无法核实；未创建项目。')
        except (OSError, ValueError, RuntimeError) as exc:
            result = self._failure(repo, exc)
            if project is not None:
                result['project'] = project
            return result
