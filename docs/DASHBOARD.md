# Pure-Gemini 本地看板

本地看板把工作槽位、验证证据和代码审阅放在同一个页面。默认地址是 `http://127.0.0.1:18443/`，仅监听本机回环地址；Python 标准库提供 HTTP 服务，页面不需要 npm 构建或外部 CDN。

## 能做什么

- 查看槽位、分支、工作树、变更文件、隔离模式和验证记录。
- 新建槽位，并执行已有的完整验证、受影响测试和 diff 生成动作。
- 查看带行号的 diff，添加、编辑、解决或删除审阅批注，直接保存到槽位的 `ctl/REVIEW_FEEDBACK.json`。
- 查看后台任务进度与失败输出；写入动作通过既有 HarnessBridge 和 runner 执行。

看板显示的是查询时的状态快照。验证状态只有在记录对应当前工作树时才显示为有效；代码之后仍可能发生变化，界面状态不是持续锁定或实时证明。提交前仍由 runner 的验证与审阅门禁决定是否允许 checkpoint。

“监督器运行中”只说明本地监督器状态，不能证明某个 MCP 客户端已连接或已发起调用。没有对应客户端的直接证据时，应视为连接未验证。看板不自动配置 AI 客户端，也不包含浏览器连接、标签页控制或浏览器自动化集成。

## macOS 日常入口

在项目根目录执行：

```bash
/usr/bin/python3 scripts/dashboard_service.py
```

默认动作是 `open`：先调用服务管理器 `ensure`，等待健康检查成功后，再打开浏览器。首次运行会创建项目根目录的 `local-service.json`，并安装当前用户的 LaunchAgent；后续会检查并沿用既有配置。安装是用户登录服务变更，适用于已经选择日常后台使用的场景。

服务管理使用 durable-local-frontend 技能的 `scripts/service_manager.py`，技能说明位于 `~/.codex/skills/durable-local-frontend/SKILL.md`。默认在实际用户目录的 `~/.codex/skills/durable-local-frontend/` 查找；若安装在其他位置，可传 `--service-manager /绝对路径/service_manager.py`。技能用于生命周期管理，已安装的 LaunchAgent 直接调用项目代码，不依赖技能来运行服务器，也不会自行打开浏览器。

常用命令：

```bash
/usr/bin/python3 scripts/dashboard_service.py install
/usr/bin/python3 scripts/dashboard_service.py ensure
/usr/bin/python3 scripts/dashboard_service.py status
/usr/bin/python3 scripts/dashboard_service.py open
/usr/bin/python3 scripts/dashboard_service.py uninstall
```

- `install`：明确安装或重新安装本项目的登录服务。
- `ensure`：检查已注册配置与健康状态；缺失时安装。已安装服务与有效清单不一致时，由服务管理器备份后重装；脚本发现清单与当前项目或显式选项不一致时则报 `CONFIG_DRIFT` 并停止。
- `status`：查询配置、进程、监听地址、健康状态和日志路径；清单不存在时不会创建清单。
- `open`：成功 `ensure` 后打开页面。
- `uninstall`：停止本项目服务并取消登录启动，保留日志、槽位和项目清单。

服务关闭 Codex 聊天或终端后仍由 LaunchAgent 管理。这里描述的是配置行为；实际登录、唤醒或异常恢复是否已验证，需要看当前机器上的直接验收结果。

## Python、端口和清单

首次创建清单可指定服务解释器和端口：

```bash
/usr/bin/python3 scripts/dashboard_service.py install --python /usr/bin/python3 --port 18443
```

`--python` 必须是可执行文件的绝对路径，Python 版本需为 3.9 或以上。`--port` 范围为 1024–65535。未显式提供选项时，新清单默认使用 `/usr/bin/python3` 和 `18443`，已有清单则沿用其中的解释器与端口。

清单写入当前项目的绝对路径。后台命令为：

```text
/usr/bin/python3 -m ag_v4_lib.dashboard --port 18443
```

工作目录为项目根目录，监听地址固定为 `127.0.0.1`。默认数据目录是实际用户目录下的 `ag-workspaces` 与 `ag-runner-state`。服务 label 和日志名包含项目路径摘要，使不同 checkout 的服务身份可区分；端口仍必须互不冲突。

[local-service.example.json](local-service.example.json) 仅用于说明字段，不应直接当作本机清单。真实清单由入口脚本生成。不要把含当前机器绝对路径的清单复制到另一台机器继续使用。

入口脚本使用排他创建，不覆盖任何已有清单。若显式选项或项目位置与清单不一致，会报 `CONFIG_DRIFT`，并保留原文件和服务。调整现有配置时：

1. 先运行 `status`，记录现有配置和日志路径；需要停服务时运行 `uninstall`。
2. 把 `local-service.json` 复制到项目外的带时间戳目录，例如 `~/.codex/backups/pure-gemini-dashboard/YYYYMMDD-HHMMSS/local-service.json`，记录原始位置。
3. 编辑清单。变更端口时同步修改 `port`、`arguments` 中的端口、`frontend_url` 和 `health_url`；变更 Python 时修改 `program`。
4. 执行 `install`，再运行 `status` 确认配置与健康状态。不要用覆盖清单的方式跳过漂移提示。

若另一个进程占用端口，服务管理器会拒绝安装并说明占用者，不会终止未知进程。

## 审阅反馈与冲突

保存反馈携带工作树 hash、完整 HEAD 和当前反馈文件原始字节的 SHA-256。runner 在保存时重新校验实际工作树与 HEAD，并用反馈摘要进行比较后写入：

- `STALE_REVIEW`：代码或 HEAD 已变化，需要重新生成或刷新 diff 后审阅。
- `FEEDBACK_CONFLICT`：其他审阅者保存过反馈，或 agent 已执行 `resolve_feedback`；重新读取最新反馈，再合并自己的修改。
- `INVALID_FEEDBACK`：字段、行号、文件路径或大小不合法，或既有反馈文件损坏、不可读。看板不会把损坏文件当作空反馈覆盖。

保存被拒绝时，保留草稿并先处理冲突；旧页面不能直接覆盖新的反馈。批注最多 100 条，正文最多 4000 个 UTF-8 字节，总反馈不超过 256 KiB。文件路径必须安全且属于当前 diff，或是已有批注的保留位置。

未解决的 `must_fix` 会阻止 checkpoint，即使总体 decision 为 `approved`。`changes_requested` 存在未解决批注时也会阻止提交。解决批注后仍需满足原有验证门禁。

## 状态、日志、停止与恢复

`status` 输出中应同时检查进程是否加载、端口是否只在回环监听、健康检查是否成功，以及安装配置是否与清单一致。`/health` 是只读接口；成功只证明看板所需的页面和本地数据目录可用，不证明监督器或 MCP 客户端在线。

日志位于实际用户目录下：

```text
~/Library/Logs/CodexLocalApps/<清单中的 log_slug>.out.log
~/Library/Logs/CodexLocalApps/<清单中的 log_slug>.err.log
```

登录服务 plist 位于 `~/Library/LaunchAgents/<label>.plist`，共享登记表位于 `~/Library/Application Support/CodexLocalApps/registry.json`。不要手工删除共享登记表或其他项目的 plist。

停止并卸载本项目服务：

```bash
/usr/bin/python3 scripts/dashboard_service.py uninstall
```

安装、卸载和恢复操作由服务管理器生成项目外备份，默认在 `~/.codex/backups/local-frontend-services/`。命令输出中的 `backup` 是本次操作的精确恢复目录；该目录含恢复说明。需要恢复服务时，使用对应备份，而非其他项目的备份：

```bash
/usr/bin/python3 ~/.codex/skills/durable-local-frontend/scripts/service_manager.py restore /绝对路径/服务备份目录
```

恢复服务备份不会自动替换项目的 `local-service.json`。如该文件曾手动修改，应先备份当前版本，再从自己保存的清单备份恢复；随后用 `status` 核对。卸载保留日志，入口脚本不会删除或截断历史日志。

## 临时运行与其他系统

不需要登录后台服务时，在项目根目录运行：

```bash
python3 -m ag_v4_lib.dashboard --port 18443
```

然后手动打开 `http://127.0.0.1:18443/`。这是任务或终端绑定的临时服务，按 Ctrl+C 停止；终端退出后不保证继续可用。

Linux、Windows 等其他系统可使用上述 Python 命令临时运行。项目入口脚本的持久化管理仅支持 macOS，不会在其他系统注册服务。
