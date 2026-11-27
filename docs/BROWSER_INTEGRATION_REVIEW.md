# 浏览器集成方案核查

核查日期：2026-11-25。本文评估用户提供的五条路线，不把其中的操作要求当作实现指令。本次交付轻量面板，浏览器连接与控制尚未实现；下述结论来自公开文档，未完成三系统浏览器实机验收。

## 建议

可以吸收“复用成熟浏览器工具、少维护协议栈”的方向。若下一阶段需要浏览器能力，优先验证可选的 `agent-browser` CLI 适配器，同时保留替换提供方的边界。它不应成为 Pure-Gemini 核心的强制 Node 依赖，也不应以绕过宿主客户端的授权为产品目标。

Pure-Gemini 的主体是本地工程执行与验证服务，通过 MCP、CLI、文件信箱接入不同客户端；轻量面板提供人的日常入口。浏览器自动化是可选扩展，并非项目成为“插件”所必需的部分。

## 五条路线逐项修正

| 提议 | 核查结果 | 对本项目的意义 |
| --- | --- | --- |
| `mcp_config.json` 加 `alwaysAllow` | 所引论坛是一则用户提问，不能视为官方确认。当前官方文档已描述 `mcp(server/tool)`、`mcp(server/*)` 等权限规则；未证明任意客户端支持 `alwaysAllow` 字段。 | 先确认具体客户端、版本与正式权限机制，不能宣称所有 MCP 调用必弹窗。 |
| 客户端原生浏览器控制 | 当前产品形态存在差异：个人 App 使用独立持久 profile，IDE/CLI 等可连接现有 Chrome。不能概括为“一律空白临时目录”。 | 优先利用客户端已有能力，避免重复集成；实际账户版本需另测。 |
| `_supervisor` + mcporter | npm 安装的 Node 24 要求确实存在，但另有发行方式。所引 #66 是特定打包/平台问题，已关闭并标记修复。 | 不应以一个已修复的问题永久排除；若需要多个 MCP 服务，可单独评估。 |
| `_supervisor` + chrome-devtools-mcp | 当前项目还提供 CLI；用于浏览器时不一定需要自写 Python MCP 长连接池，也支持自动连接等方式。 | “必须自写约 130 行协议桥”不是成立的前提。通用 MCP 代理应有独立需求再做。 |
| `_supervisor` + agent-browser | CLI、元素引用、持久 profile 与自动连接能力适合薄适配；自动扫描已由 `--auto-connect` 提供。安装、登录、首次连接授权与策略配置仍有实际成本。 | 值得优先做小范围验证，但不能承诺 45 行生产可用、永久登录或所有确认消失。 |

来源：[Google MCP 官方文档](https://antigravity.google/docs/mcp)、[原论坛提问](https://discuss.ai.google.dev/t/how-to-auto-approve-specific-local-mcp-tools-bypass-accept-prompt-in-antigravity/135984)、[Google Chrome profile 文档](https://antigravity.google/docs/ide/separate-chrome-profile/)、[mcporter README](https://github.com/openclaw/mcporter/blob/main/README.md)、[mcporter #66](https://github.com/openclaw/mcporter/issues/66)、[Chrome DevTools MCP README](https://github.com/ChromeDevTools/chrome-devtools-mcp/blob/main/README.md)。

## agent-browser 可以借鉴的部分

- 用官方 CLI 的会话、元素引用与自动连接能力，避免重复写端口扫描器或 JSON-RPC 池。
- 明确区分“用户选择的现有浏览器”和“工具专用持久 profile”。连接断开应显示错误，不能悄悄切换浏览器身份。
- 批量动作适合已知的固定步骤；页面导航后应获取新快照，再使用其中的元素引用，不能预先假设 `@e1` 的含义。
- npm 安装与浏览器运行时准备是不同步骤；新浏览器通常还需要 `agent-browser install`，Linux 可能另有系统依赖。连接现有 Chrome 则是另一种路径。
- profile 可保留会话，但 Cookie 仍会过期、被撤销或需要重新登录。

来源：[安装](https://agent-browser.dev/installation)、[CDP 模式](https://agent-browser.dev/cdp-mode)、[命令](https://agent-browser.dev/commands)。

## 不能省略的授权与验收

客户端工具审批、Chrome 远程连接许可、网站登录及敏感操作确认是三个不同层次。文件信箱只改变工具请求的传递方式，不能保证消除后两者。`agent-browser` 的导航、动作和输出限制为可选配置，默认并不限制这些能力；“已有安全策略”不等于集成后自动具备合适的限制。[安全文档](https://agent-browser.dev/security)

未来实现应由用户显式选择浏览器模式和 profile，在面板展示连接对象、断连状态与授权范围；使用 argv 调用、有限的命令集合、超时与输出上限，并测试配置缺失、首次连接拒绝、浏览器重启、登录过期及失败后的恢复。保留需要用户确认的操作，不用信箱绕过客户端或网站的控制。

“全部技术路线”“唯一 100% 零弹窗”“省 80% Token”“45/130 行”和 Star 数均不是当前方案的验收依据。先用真实任务对比成功率、安装步骤、延迟、快照体积及维护成本，再决定是否正式内置。
