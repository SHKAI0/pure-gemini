# Pure-Gemini 本地助手

## 产品范围

任务主要在 Gemini App 中发起。Pure-Gemini 提供工程工作区、验证/审阅门禁、代码索引与专用浏览器等本地能力。macOS 菜单栏助手只负责运行和维护，不另建聊天入口。

原生助手采用 AppKit，窗口不是网页。关闭窗口后后台继续运行，菜单栏和后台服务在用户登录时启动。安装默认包含全部已支持能力，不要求普通用户选择 MCP、CLI、驱动或执行引擎；Gemini 的首次权限授权仍由 Gemini 展示给用户。

本轮首次设置候选为 `4.4.6`、build `4461`，沿用 `4.4.5` 的个人 Chrome 接入能力，桌面包范围是 macOS arm64（Apple Silicon）。实际构建、安装与实机结果见 [首次设置验收记录](VALIDATION_FIRST_RUN.md)；此前入口结果见 [项目入口验收记录](VALIDATION_PROJECT_ENTRY.md)，`v4.4.2-rc.1` 分发记录见 [历史验收](VALIDATION_NATIVE_FIRST.md)。GitHub 发布状态以 Releases 页面为准。Windows/Linux 继续使用原有核心 CLI/MCP 安装方式，本轮不增加原生桌面支持。源码测试通过不等于 Gemini 接入已验证；Google 官方插件资格和完整 Antigravity/Codex 功能对等不属于本版完成声明。

## 安装和使用

1. 使用有仓库访问权限的 GitHub 账号登录 [私有 Releases](https://github.com/SHKAI0/pure-gemini/releases)，核对本轮 `v4.4.2-rc.1` 的发布状态及资产 `PureGemini-4.4.2-rc.1-macos-arm64.zip`，以发布页和验收记录中的 SHA-256 为准。已发布的 [v4.4.1-rc.1](https://github.com/SHKAI0/pure-gemini/releases/tag/v4.4.1-rc.1) 保留供回退。
2. 解压并打开 `PureGemini.app`。4.4.6 的「接入设置…」依次引导准备本地服务、连接 Gemini 目录和执行自检；旧版本可先点「安装」和「诊断」。若窗口已关闭，可点击菜单栏图标，选择「打开助手」。普通启动会打开窗口；登录时使用 `--background` 后台启动，不主动打开窗口。
3. 以后可从 `~/Applications/PureGemini.app` 打开助手。接入说明中的账号登录和目录授权须在 Gemini 内完成，安装成功不会自动开启这些权限。

应用包包含可重定位 Python 和固定版本 `agent-browser` 原生二进制；开发构建工具不属于用户安装依赖。浏览器能力另外需要系统已安装 Chrome/Chromium；助手检测到缺失会显示不可用，本候选包尚未包含浏览器本体的自动安装。

本包没有 Developer ID 签名或 Apple 公证，macOS 可能阻止首次打开；尚未完成干净机器安装验收。构建源码、包摘要、本机安装及迁移验证应分别在验收记录中核对。不要以相同内部版本覆盖字节不同的包：安装器会拒绝已有版本目录中的不同内容，后续变更需要新的内部版本。

安装位置：

- `~/Applications/PureGemini.app`：用户入口。
- `~/Library/Application Support/PureGemini/releases/<版本>/PureGemini.app`：各版独立运行时。
- 同目录 `current` / `previous`：当前版与上一个可恢复版本。
- `~/Library/LaunchAgents/com.puregemini.supervisor.plist`：执行后台。
- `~/Library/LaunchAgents/com.puregemini.companion.plist`：登录后菜单栏助手。
- `~/ag-workspaces`：Gemini 可授权的工作区和请求信箱。
- `~/ag-workspaces/_supervisor/ctl/bin/pure_gemini_client.py`：授权目录中的独立客户端副本；后台不执行或信任这份公开副本来授权任务。
- `~/ag-runner-state`：私有状态、回执和专用浏览器资料。

旧入口 `~/pure_gemini_supervisor.py`、`~/pure_gemini_v4.py`、`~/pure_gemini_mcp.py` 会在备份后转接至托管运行时。已有执行策略保留。不要再用旧版复制式安装器覆盖已托管的版本。

助手提供状态、诊断/修复、暂停/恢复、打开专用浏览器、手动检查更新、更新和回退。暂停后台会持续到主动恢复；这是停止常驻服务，主动发起的按需 CLI/MCP 调用仍可运行，不是紧急终止全部执行。工作中的任务阻止维护操作，不会把等待超时误报为任务已经取消。

## 接入 Gemini

### 首次设置

「接入设置…」把已有操作放在一个三步原生窗口内。第一步使用实时诊断检查当前本地后台和客户端副本，按结果提供安装、恢复或修复；第二步显示实际工作目录，可复制路径并打开 Gemini；第三步由用户主动生成自检说明，复制给 Gemini 执行，再返回设置查看结果。未验证的安装会在普通打开助手时提示设置，登录后台启动不会弹窗。

「重新检测」只查询现有自检结果，不会更换正在执行的挑战。通过后显示上次完成时间；换账号、开新会话或撤销目录权限后仍需确认接入。App 版本、客户端版本或协议变化会让旧记录失效。本轮复用现有双随机值往返协议，不能仅凭通道成功证明实际调用者身份、原生文件编辑权限或整个任务链路。

浏览器和屏幕操作的说明按需查看。使用已登录的个人 Chrome 时，在选定浏览器内启用对应远程调试并确认 Chrome 提示；基础文件接入不要求打开辅助功能、屏幕录制或完全磁盘访问。Gemini Computer Use 的权限按该功能自己的提示授予。助手不扫描或修改 Gemini 私有设置、不自动授予系统权限，也不会在刷新设置时连接浏览器。

### 4.4.4 项目入口（本地候选）

点击「进入项目…」并选择本地 Git 仓库根目录。首次进入时，助手基于当前已提交 HEAD 建立隔离工作区；原仓库未提交的修改保留原处。再次选择同一仓库会核验并继续原工作区，不重置其中的修改，也不覆盖已有测试配方。

后台确认工作区准备成功后，助手复制带真实路径的开场说明并显示说明窗口。在 Gemini 新任务中粘贴即可使用；首次仍需连接 `ag-workspaces` 并按实际工具能力完成接入自检。选择项目不自动安装依赖或运行仓库脚本。未配置验证的项目会提示先确认真实测试方式，不把「工作区已准备」当成「测试已通过」。

无已提交版本、路径/绑定冲突、后台离线或创建结果尚未确认时，助手明确报错，不覆盖剪贴板为成功说明、不重建已有工作树。首次建立工作区前会检查可能触发的 Git hook、文件过滤器和条件 include；无法核实目标分支配置时停止创建，不修改仓库设置。失败时保留经过脱敏的原因和私有诊断记录路径；若已有部分工作区，需要先检查恢复，助手不会自动删除或重复创建。该入口不提供多 Agent 调度，也不自动发布代码。

此节描述 4.4.4 源码能力；本地构建/安装验收与已发布的 4.4.2 候选记录分开。

### 连接与自检

以当前 Gemini UI 的实际入口为准，安装器不修改 Google 私有配置数据库，不自动授予目录权限，也不伪造连接证据。

4.4.2 的「接入自检」先校验授权目录中的客户端与托管应用包是否一致，再生成原生命令说明。副本缺失或不一致时显示「客户端待修复」，先点击「修复」，再自检；旧包仍保留信箱说明。宿主、客户端版本或协议变化后需要重新验证。实际 Gemini 版本、模式及操作范围见 [本轮验收记录](VALIDATION_NATIVE_FIRST.md)，上一版证据保留在 [4.4.1 历史验收](VALIDATION_4_4_1.md)。

Gemini Tasks 的 [Connected Folders](https://support.google.com/gemini/answer/17208717?hl=en) 可连接 `~/ag-workspaces`。读取 `_supervisor/ctl/HANDOFF.md` 和助手生成的当前接入说明。原生命令可用时通过独立客户端提交和等待；仅文件工具可用时保留信箱路径。具体行为见 [原生命令与本地后台](NATIVE_TRANSPORT.md)。[Skills](https://support.google.com/gemini/answer/17094296?hl=en) 可导入仓库现有技能；`/` 或 `@` 的实际表现由 Gemini 版本决定。

客户端返回 `result_unconfirmed` 时，只用同一个请求 ID 进行 `wait/status` 续查。取消等待不会取消后台任务，读取错误也不允许自动换 ID 重投。注册工程任务的启动确认不等于结束；`project_task op=wait` 必须带该次运行的 `run_id`。任务摘要 `TASK_STATUS.md` 带采集时间和验证新鲜度，后台离线时它仍是旧快照；原生编辑后需重新验证，不能沿用旧 `PASS`。

如果当前 Gemini 版本提供自定义本地 MCP 入口，助手的「连接说明」会给出固定的托管 Python 和 MCP 脚本命令。宿主沙盒和确认要求仍有效；不能因另一客户端支持某配置字段就推断 Gemini 同样支持。

状态证据分层：

| 显示 | 实际含义 |
|---|---|
| Gemini 已安装 | 读到了有效应用元数据 |
| 后台运行中 | 启动服务存在活跃进程 |
| 诊断通过 | 实际向该后台发起请求，匹配进程及运行版本后收到回执 |
| 已观察到客户端 | MCP 客户端自报名称并调用了工具，身份未独立证明 |
| 往返已通过 | 两步随机挑战已完成且本机可读的 Gemini 版本一致；不验证调用者身份 |
| 原生命令往返通过 | 已按配置的原生命令说明完成双随机值往返，宿主和客户端版本/协议匹配；不认证调用者或实际 Shell 路径 |
| 客户端需复验 | 客户端版本或协议已变更，旧接入证据不能证明当前组合 |
| 客户端待修复 | 当前客户端副本缺失或无法与托管包核实，先修复再自检 |

## 兼容更新

**当前私有候选版使用手动下载。** 维护者可以通过认证访问本仓库；App 内更新器不携带 GitHub 认证，其私有发布源请求返回 HTTP 404，因此当前「检查更新」不可用。这不是维护者无法访问仓库，也不会修改已有安装。请登录上述私有发布页手动下载。

更新器仅选择稳定版，跳过 GitHub 预发布及 `candidate` 通道；`v4.4.2-rc.1` 不进入稳定更新清单。后续稳定包还必须有高于当前内部版本的版本号，才能被选为更新。

稳定更新源固定为本项目 GitHub Releases；发行清单必须属于同一个已发布 release，下载文件验证 SHA-256。版本选择考虑操作系统、架构、Gemini 版本范围和已验证能力。`gemini_min` 包含下界，`gemini_max` 不含上界。

旧 Gemini 不会被迫安装只支持新版宿主的 Pure-Gemini。无兼容包、未知兼容条件、网络失败或私有源不可访问时保留当前版，并明确显示原因。没有桌面发行包不能显示为“已是最新”。本版不静默更新 Gemini 本身。

更新先暂存、校验，再在无任务时切换；启动健康检查失败则恢复旧版。中断的切换留下恢复记录并阻止新任务，下一次维护先完成恢复。回退不删除工作区或已有策略。

保留 4.4.1 安装目录及历史验收记录作为回退依据。回退后使用对应版本的接入说明；新客户端不能把缺少 `RequestHash` 的旧后台回执当作已确认完成。GitHub Actions 账户限制和尚未运行的平台检查应在本轮验收中单列，不以本机测试替代。

面向公开稳定分发前仍需测试支持的 Gemini 组合、提供实际兼容声明并完成 Developer ID 签名/公证。此次私有候选发布不代表这些步骤已完成。浏览器二进制及便携 Python 应固定版本、核验来源并按各自许可证随包分发。

## 开发构建与验证

```sh
python3 scripts/build_macos_app.py \
  --python-runtime /absolute/relocatable-python \
  --agent-browser-bin /absolute/agent-browser-native \
  --output /absolute/PureGemini.app

python3 scripts/install_desktop.py /absolute/PureGemini.app --json
```

构建器拒绝覆盖已有应用包；使用新的输出目录，避免破坏可回退版本。普通用户无需运行上述命令。

托管助手 CLI 路径：

```sh
"$HOME/Library/Application Support/PureGemini/current/Contents/Resources/runtime/python/bin/python3" -B \
  "$HOME/Library/Application Support/PureGemini/current/Contents/Resources/runtime/app/pure_gemini_desktop.py" doctor --json
```

将 `doctor` 替换为 `uninstall` 可卸载两个登录后台项，保留工作区、私有状态、浏览器资料、安装包和备份。重新打开应用并安装可恢复运行。主助手退出不等于卸载后台。

已有文件的安装/维护备份保存在 `~/.codex/backups/pure-gemini-native/<时间戳>/`，操作回执返回实际目录；恢复前先暂停后台，按备份目录保留的原始路径还原。不要覆盖正在执行任务的后台文件。
