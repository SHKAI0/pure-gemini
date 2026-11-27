# Pure-Gemini 4.4.1 候选版使用说明

在 Gemini App 的 Tasks 中发起项目任务。Pure Gemini 菜单栏助手负责安装、状态、诊断、修复、暂停与恢复、更新和回退。4.4.1 已在 Gemini App 1.147.6.1557 完成实际样例验收；范围及限制见 [验收记录](VALIDATION_4_4_1.md)。

一键安装包适用于 Apple Silicon Mac（macOS arm64），随包提供 Python 和 `agent-browser`。使用浏览器功能时，系统还须安装 Chrome 或 Chromium。首次目录授权在 Gemini App 中完成。

## 接入自检

1. 打开 `PureGemini.app`，点击「安装」，再点「诊断」检查本地后台是否响应。
2. 在 Gemini Tasks 的 Connected Folders 中授权 `~/ag-workspaces`。工作区入口是该目录下的 `_supervisor/ctl/HANDOFF.md`。主仓库和 `~/ag-runner-state` 留在授权目录之外。
3. 在助手中点击「接入自检」和「复制说明」，将完整说明粘贴到 Gemini Task。Gemini 按指定路径写入挑战请求，读取后台回执中的新随机值，再提交确认。两步须在同一个 15 分钟窗口内完成。点击「接入自检」可重新生成挑战。
4. 确认回执的 `EXIT` 为 `0` 且 `state` 为 `roundtrip-passed` 后，回助手查看状态。助手在本机可读的 Gemini 版本与测试版本一致时显示「往返已通过」。版本变更后重新测试，版本未知时显示「版本未知」。

往返结果说明工具通道完成了两步交互。`identity_authenticated` 为 `false`。MCP 的 `client-observed` 表示收到了客户端自报的成功调用。本地「诊断」和 `pg_health` 检查后台响应。支持本地 MCP 的客户端还可用 `pg_connection_probe` 提交 `respond` 和 `confirm`，字段与自检说明一致。

## 登记和运行工程任务

打开槽位时通过 `slot_open` 的 `project_tasks` 登记项目的前台命令。每条命令用 `argv` 数组表示。以下示例要求项目提供相应的 npm 脚本，并且当前策略允许这些命令。Connected Folders 客户端将请求写到 `_supervisor/ctl/requests/req_open_web.json`，从 `_supervisor/ctl/responses/res_open_web.md` 读取回执。

```json
{
  "request_id": "open_web",
  "action": "slot_open",
  "main_repo": "/absolute/path/to/repo",
  "slot": "web",
  "branch": "feat/web",
  "isolation": "host",
  "project_tasks": {
    "prepare": ["npm", "ci"],
    "build": ["npm", "run", "build"],
    "dev": ["npm", "run", "dev"]
  }
}
```

MCP 客户端使用 `pg_slot_open`，工具参数取上例中除了 `request_id` 和 `action` 的字段。登记后用 `pg_project_task` 操作槽位，例如 `{"slot":"web","op":"start","name":"dev"}`。文件夹客户端可以在对应槽位的 `ctl/requests/req_<id>.json` 中提交 `{"request_id":"<id>","action":"project_task","op":"start","name":"dev"}`，然后读取 `ctl/responses/res_<id>.md`。

| `op` | 用法 |
| --- | --- |
| `start` | 按 `name` 启动已登记的 `prepare`、`build` 或 `dev`。 |
| `status` | 查看指定任务的状态。可省略 `name` 查看整个槽位。 |
| `logs` | 按 `name` 读取最近的日志，最多 16 KiB。工程任务 JSON 回执最多 30,000 字节。 |
| `stop` | 请求停止指定任务，再查 `status` 确认结果。 |

每次启动都会按当前策略重新检查配方。运行请求只接收槽位、操作和任务名，命令、工作目录和环境由后台决定。启动仅支持 POSIX 宿主隔离模式的槽位。Docker 槽位与 Windows 会拒绝启动。`prepare` 和 `build` 的时限各为 600 秒，`dev` 为 8 小时。守护进程管理它创建的进程组，脱离进程组并创建独立会话的子进程超出管理范围。`dev` 配方应保持前台运行。

## 中断后续接

在继续改代码或执行命令前，先读槽位的 `ctl/TASK_STATUS.md`。MCP 客户端可用 `pg_task_status` 刷新，文件夹客户端可在槽位提交 `{"request_id":"continue_01","action":"task_status"}`。摘要包含分支、未提交文件、验证状态、近期回执、中断请求、待处理审阅及工程任务。根据回执和当前文件决定下一步。摘要读取和刷新均无自动重试。

## 在同一个浏览器会话中排查问题

先用 `pg_browser` 打开页面并重现问题。Connected Folders 客户端可以向全局信箱提交 `action="browser"` 的请求，`steps` 字段与 MCP 相同。调试前端时，可用 `dev` 任务启动开发服务器，从日志拿到 URL，再打开页面。`console`、`errors` 和 `network` 可以在重现后读取同一个专用会话中的记录。

| `steps` 中的 `action` | 用途 |
| --- | --- |
| `console` | 查看最近的控制台消息。 |
| `errors` | 查看最近的页面异常。 |
| `network` | 查看近期请求的方法、状态码、资源类型与清理过的 URL。 |
| `wait` | 等待简单的 `selector`、页面 `text` 或 `load` 状态，三选一。 |
| `viewport` | 用 `width` 和 `height` 设置视口，每边为 1–4,096 像素的整数。 |

浏览器使用独立资料。遇到需要登录的网站，可在助手中点「打开专用浏览器」，在专用窗口内登录。更多参数与同会话示例见 [专用浏览器文档](BROWSER.md)。
