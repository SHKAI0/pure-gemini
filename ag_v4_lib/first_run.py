"""Derive first-run guidance from existing diagnostics, without changing state."""
from __future__ import annotations

import math
from datetime import datetime


_OPTIONAL_HELP = (
    '浏览器与屏幕操作按需设置，不影响基础目录接入。'
    '如需使用已经登录的 Chrome / Chrome Beta，请在你要连接的那个浏览器中启用对应的远程调试功能，'
    '并按 Chrome 可能出现的授权提示确认；本助手不会因此自动打开新的浏览器资料或要求重新登录。'
    '专用浏览器就绪也不代表你的个人 Chrome 已连接。'
    '只有使用 Gemini 的 Computer Use（屏幕操作）时，才按 Gemini 提示给予那条能力需要的系统权限；'
    '无需为了基础接入把所有权限都打开。'
    '\nGemini 官方设置帮助：https://support.google.com/gemini/answer/17208717?hl=en'
)

_CONNECTION_STEPS = {
    'not-verified': ('等待接入自检', '先在 Gemini Tasks 的 Connected Folders 中连接上方工作目录，再生成自检说明并交给 Gemini 执行。'),
    'client-observed': ('尚未完成接入自检', '收到过客户端自报的成功调用；这不能替代接入往返自检。请连接工作目录并完成自检。'),
    'awaiting-response': ('等待 Gemini 执行自检', '自检已生成。请打开自检说明，复制交给 Gemini；刷新只查询结果，不会替换正在进行的自检。'),
    'awaiting-confirmation': ('等待读取回执并确认', '后台已返回响应值，请让 Gemini 完成说明中的确认步骤，再刷新结果。'),
    'expired': ('本次自检已过期', '本次挑战未在有效期内完成。请重新生成自检说明并执行。'),
    'roundtrip-passed': ('已有旧通道往返记录', '原文件信箱往返曾通过；当前原生命令说明尚需单独自检，请重新生成并执行。'),
    'native-roundtrip-passed': ('已记录接入往返通过', '已收到自检请求与确认回执；只确认本地接入，不代表网站或屏幕操作已授权。'),
    'host-version-changed': ('Gemini 版本已变更', '历史往返使用了另一个 Gemini 版本，请在当前版本重新完成接入自检。'),
    'host-version-unknown': ('历史往返的版本待核实', '无法将历史往返对应到当前 Gemini 版本。请先确认 Gemini 安装，再重新自检。'),
    'client-version-changed': ('本地客户端已变更', '历史往返使用了另一个客户端版本或协议，请重新完成接入自检。'),
    'client-version-unknown': ('接入客户端待修复', '工作目录内的客户端副本无法与已安装版本核实，请先修复本地安装。'),
    'unavailable': ('接入记录暂无法核实', '无法读取现有往返记录。请检查本地服务，恢复后再刷新或重新自检。'),
}


def _local_step(status: dict, healthy: bool, client_available: bool) -> dict:
    installation = status.get('installation', {}).get('state')
    service = status.get('service', {}).get('state')
    if installation in {'not-installed', 'legacy'}:
        title = '准备本地服务' if installation == 'not-installed' else '更新旧版安装'
        return dict(state='needs-install', title=title,
                    detail='点击准备，在当前用户下安装本地助手和工作目录。', action='install')
    if installation != 'installed' or service == 'unknown':
        return dict(state='unknown', title='本地状态待核实',
                    detail='无法确认当前安装或服务状态，请先运行诊断。', action='doctor')
    if service == 'stopped':
        return dict(state='stopped', title='本地服务已暂停',
                    detail='恢复服务后再检查接入；不会因此修改 Gemini 的权限。', action='resume')
    if service != 'running' or not healthy:
        return dict(state='needs-repair', title='本地服务未响应',
                    detail='尚未收到当前托管进程的实时健康响应，请修复本地服务。', action='repair')
    if not client_available:
        return dict(state='needs-repair', title='工作目录客户端待修复',
                    detail='未找到与已安装版本一致的可用客户端，请修复后再生成接入自检。', action='repair')
    return dict(state='ready', title='本地服务就绪',
                detail='当前托管服务已响应实时诊断，工作目录客户端与安装版本一致。', action=None)


def _gemini_step(metadata: dict, workspace_path: str) -> dict:
    version = metadata.get('version')
    if metadata.get('state') == 'missing':
        return dict(state='missing', title='未检测到 Gemini App',
                    detail='请安装并打开 Gemini App，再刷新检查。本助手不会代替你登录账号或授予权限。')
    if metadata.get('state') != 'installed' or not isinstance(version, str) or not version.strip():
        return dict(state='unknown', title='Gemini 安装待核实',
                    detail='无法读取有效的 Gemini 安装版本。请确认应用可正常打开，再刷新；这不表示权限被拒绝。')
    return dict(state='installed', title='已检测到 Gemini ' + version,
                detail='本助手无法仅凭安装信息确认账号是否支持 Tasks 或目录是否已授权。'
                       '请在 Gemini 中登录可用账号，并在任务的 Connected Folders 中连接工作目录：\n' + workspace_path)


def derive_setup(status: dict, *, healthy: bool, client_available: bool, workspace_path: str) -> dict:
    """Return guidance only; all evidence comes from the current diagnostic input."""
    local = _local_step(status, healthy, client_available)
    gemini = _gemini_step(status.get('gemini', {}), workspace_path)
    evidence = status.get('connection', {})
    state = evidence.get('state')
    if state not in _CONNECTION_STEPS:
        state = 'unavailable'
    title, detail = _CONNECTION_STEPS[state]
    completed = evidence.get('completed_at')
    if type(completed) not in (int, float) or not math.isfinite(completed) or completed <= 0:
        completed = None
    if completed is not None:
        try:
            completed_text = datetime.fromtimestamp(completed).astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')
        except (OverflowError, OSError, ValueError):
            completed = None
        else:
            detail += (' 上次通过：' + completed_text + '。新会话、账号变化或目录授权变化后仍需确认。')
    connection = dict(state=state, title=title, detail=detail, completed_at=completed,
                      scope='configured-roundtrip')
    can_probe = local['state'] == 'ready' and gemini['state'] == 'installed' and client_available
    if local['state'] != 'ready':
        stage = 'local'
    elif gemini['state'] != 'installed':
        stage = 'connect'
    elif state == 'native-roundtrip-passed' and completed is not None and can_probe:
        stage = 'verified'
    else:
        stage = 'verify'
    return dict(schema_version=1, stage=stage, workspace_path=workspace_path,
                local=local, gemini=gemini, connection=connection,
                can_probe=can_probe, optional_help=_OPTIONAL_HELP)
