# 4.4.4 项目入口与单 Agent 验收记录（本地候选）

日期：2026-11-25。候选版本 **4.4.4 / build 4441**，macOS 本地候选，未声明发布。本文将源码回归、Gemini 实机编码、Codex CLI 参考执行、独立后端探针和安装 UI 验收分开；待完成项目不计为通过。

## 本轮结果

| 范围 | 当前证据 | 状态 |
| --- | --- | --- |
| Gemini 单文件逻辑修复 | 私有验证回执失败→通过，固定 checker 通过 | 已通过本次小任务 |
| Gemini 三文件字段迁移 | 私有验证回执失败→通过，固定 checker 通过 | 已通过本次小任务 |
| Gemini 分页迭代修复 | 私有验证回执失败→通过，固定 checker 确认同一仓库 failure-then-pass | 已通过本次小任务 |
| Codex CLI 三类参考任务 | 三次进程 exit 0，最终 checker 通过 | 已通过 CLI 参考执行；不是 Codex App 对照 |
| 中断客户端后同 ID 恢复 | 实际客户端退出 -15，同 ID 找回后台终态，任务执行一次 | 已通过协议/进程恢复；不是 Gemini UI 断线恢复 |
| 本地前端修复与渲染 | 固定测试及独立浏览器探针通过 | 已通过本地后端探针；不是 Gemini 完成 |
| 初轮源码回归 | 364 项运行，360 项通过、4 项可选 Docker 跳过 | 已通过初轮检查 |
| 独立源码快照最终回归 | 365 项运行，5 项/组按条件跳过，141.481 秒，OK | 已通过；跳过原因见下文 |
| 4.4.4 安装、实时健康、原生入口操作 | 安装健康通过；取消、错误、创建、再次进入及剪贴板实测 | 已通过本机操作 |
| 4.4.4 Gemini 接入往返 | 粘贴助手实际生成的说明；私有 ga444_entry_health 回执返回版本 4.4.4、rc 0 | 已通过本次接入冒烟 |

本轮三项 Gemini 编码的已安装后台为 **4.4.3**；之后安装 **4.4.4**，另行实测新增项目入口与 Gemini 接入往返。这些证据不能合并冒充“所有编码场景均在精确 4.4.4 安装包重跑过”。

## Gemini 实机编码

宿主：Gemini App **1.147.6.1557**，Carbon，Tasks，新建验收聊天。Gemini 原生文件工具修改隔离工作树，通过授权目录中的 `pure_gemini_client.py` 调用后台验证；未用模型自述代替测试结果。

所有任务采用固定的独立小 Git 夹具。受测源文件范围、不可修改的测试和基准 commit/tree 由 `benchmarks/single_agent_acceptance.py` 核验。

| 任务与槽位 | 修改前私有回执 | 修改后私有回执 | 独立结果 |
| --- | --- | --- | --- |
| 运费边界修复，`accept-444-logic` | `ga444_logic_before`，rc 1 / FAIL | `ga444_logic_after`，rc 0 / PASS | checker passed，仅改 `shipping.py` |
| 金额字段迁移，`accept-444-migration` | `ga444_migration_before`，rc 1 / FAIL | `ga444_migration_after`，rc 0 / PASS | checker passed，仅改 `models.py`、`service.py`、`api.py` |
| 分页迭代，`accept-444-iteration` | `ga444_iteration_before`，rc 1 / FAIL | `ga444_iteration_after`，rc 0 / PASS | checker passed、failure-then-pass，仅改 `pagination.py` |

私有回执位于本机 `~/ag-runner-state/_supervisor/receipts/`，对应 action 为 `slot_dispatch`。公开与私有证据的用途不同；公开文件不能认证调用者身份。

计时采用 `gemini-*-start.json` 中的 `submit_ms`（提示提交记录）到修改后私有最终回执文件 mtime：

| 任务 | 提交记录（Unix 毫秒） | 最终私有回执 mtime（Unix 纳秒） | 观察窗口 |
| --- | --- | --- | --- |
| logic | 1795648147294 | 1795648275198359915 | 127.904 秒 |
| migration | 1795648571439 | 1795648688779293394 | 117.340 秒 |
| iteration | 1795648759378 | 1795648863486944424 | 104.109 秒 |

这不是完整 UI 完成时间：没有覆盖 Gemini 最后回复展示等后续时间，也没有独立拆出所有模型思考、工具调用和界面操作。mtime 只是该本地回执落盘的观察点，不是模型内部计时。三项均已在 Gemini UI 观察到最终完成回复；各次提交后没有发送催促、批准工具弹窗或重新投递任务。过程中只查看了验收会话及执行详情，没有停止其他用户任务。此前已有的目录授权不计为本轮零配置安装证据。

## Codex CLI 参考执行

三个任务分别在独立 Codex 工作树中执行，与 Gemini 对应任务具有相同基准树和任务需求。记录明确标为 `Codex CLI reference, not app UI`。

| 任务 | CLI exit / timeout | CLI 进程耗时 | 最终 checker |
| --- | --- | --- | --- |
| logic | 0 / false | 63.406 秒 | passed，仅改 `shipping.py` |
| migration | 0 / false | 68.254 秒 | passed，仅改三个要求的源文件 |
| iteration | 0 / false | 64.538 秒 | passed，failure-then-pass，仅改 `pagination.py` |

`iteration` 的失败→通过来自同一真实仓库、同一基准树的 checker 记录；不把另一宿主的失败记录用于满足本宿主的迭代条件。该观察也不认证模型内部运行了几次测试或修改了几轮。

**这里没有 Codex App UI 对照，不能将上述时间直接计算为 Gemini/Codex 的性能比例，更不能推出能力达到 85%–90%。** Gemini 观察窗口和 CLI 进程窗口不同；模型、权限、界面和工具调度也未被控制为相同条件。

## 后台慢任务恢复

此项由独立本地测试客户端完成，不是 Gemini 会话中断试验。

- 启动请求：`ga444_recovery_start`，后台受理成功。
- 任务 run_id：`a8e1af7c8be94a8091a70b8d14315f61`。
- 被中断的等待请求：`ga444_recovery_wait`；仅测试客户端等待进程被终止，exit -15。
- 同 ID 续查得到 `completed`、backend_exit 0；同一 run_id 的任务终态为 `exited`、task_completed true、exit_code 0。
- 夹具执行计数文件只有 **1** 条，token 为 `entry4441recovery`；没有通过重投动作制造新的任务来“恢复”。

证据是实际客户端结果、私有后台回执及执行计数的组合，不是模型填写的报告。该结果不覆盖 Gemini UI 卡死、云端会话丢失、手机切换或客户端策略拒绝。

## 独立前端后端探针

测试维护者在 `accept-444-frontend/worktree` 直接修复页面资源引用，先备份 `index.html`，仅将缺失资源引用改为已有脚本。固定测试先失败、修复后 1/1 通过。**这是明确的测试维护操作，不是 Gemini 完成了前端任务。**

实际浏览器探针使用已安装 agent-browser 0.38.1，独立 namespace `fe614f4000`、session `probe` 和全新私有 profile。仅访问临时 loopback 服务；没有使用用户 managed/default 浏览器会话、个人登录资料或外部网站。

DOM、快照和截图都观察到 `Order preview / Total: $24.00`。截图 9,586 字节，SHA-256：

`2e8a8af607d02bf54a973030a494f8bc7c078dd72ffa7289c47dd85ad312f2a3`

直接修复与 checker 耗时 0.179 秒；浏览器启动、验证、截图与关闭耗时 4.651 秒。这些计时不包含分析和工具调度，不是模型执行基准。清理后，探针及 daemon 进程已退出，该 profile 的剩余进程数为 0，服务线程停止，监听端口关闭。只停止了本次新建的进程。

通用 checker 继续输出 `partial / ui_state=not-run`；它只检查工件形状和内容摘要，不能凭截图文件存在认定 Gemini UI 验收通过。本次真实浏览器观察单列于 `frontend-backend/probe-result.json` 和 `cleanup-verification.json`。

## 源码、构建和回归

本轮独立候选源码快照：

`~/.codex/backups/pure-gemini-project-entry/20261125-181500/source`

快照以 `240897814b0073d0e12177d78aef1c446a42aeb9` 为基线叠加本轮改动。`source-manifest.json` 明确排除了同时存在的他人 `ag_v4_lib/git_ops.py` 改动，未将其混入候选包，也未撤销该他人工作。

`validation/bundle-source-hashes.json` 记录 **30 个随包源文件全部匹配独立快照**。这证明包与该快照一致，不证明工作目录中所有并行修改都在此包内。

初轮全回归：364 项，146.731 秒，4 项可选 Docker 跳过。独立快照第一次检查发现测试夹具的 Git 写入与残留总控扫描竞争 index.lock。仅修正测试生命周期：停止并 join 整个测试后台、确认无锁后再模拟外部提交，没有重试命令、删除锁或更改产品代码。目标测试及三次独立模块检查均通过。

最终独立快照全回归：**365 项，141.481 秒，OK（5 项/组跳过）**，见 `validation/final-snapshot-unittest-2.log`。四项是真实 Docker 可选测试；另一项是快照不含 Git 历史而跳过的旧版升级组，该组随后在具有历史的原仓库单独运行 **2 项通过**。安装包运行源码与原仓库对应的 30 个文件也全部相同。

严格 Python 编译通过；新增模块在系统 Python 3.9 下 **34 项通过**。Swift 以 warnings-as-errors 构建通过。5,000 文件基准使用 kqueue：0.6 秒空闲窗口 CPU 0.066 ms、0 次伪唤醒；此数字是本机观察，不是 Gemini 整体响应速度。

## 安装与原生入口

安装器从 4.4.3 切换到 **4.4.4 / build 4441**，由独立 LaunchAgent 启动后台并通过版本、进程及实时响应核验。安装后再次执行 doctor 通过。只重载了 PureGemini 菜单栏助手，没有重启 Gemini 或用户浏览器。

原生 UI 实测：取消选择返回空闲；选择非 Git 根目录显示错误；两者之后粘贴的原测试标记保持不变。选择固定测试仓库后创建 `project-logic-42e0ed697b49a24e`，显示真实工作树，并明确测试尚未配置。随后增加测试专用未提交标记、配置测试配方，再从 UI 进入同一项目；配置和标记的 SHA-256 均保持不变，说明更新为“已有测试配方，仍需实际验证”。实际复制的开场说明已粘贴到 Gemini 测试会话。

Gemini 据此读取该项目，通过现有目录客户端提交 `ga444_entry_health`；私有回执 rc 0、version 4.4.4、PID 78045，与安装后后台一致。该冒烟未运行项目测试，不以测试配方存在冒充验证通过。

安装前后 managed 浏览器 daemon PID **6301**、profile inode、模式摘要及当前页面响应摘要均一致；浏览器继续 ready，没有重新打开登录窗口。实际 URL 未写入公开验收文档。

4.4.3 安装目录保留为 previous；本轮没有再次切换回旧版做实机回退。原生 UI 自动化连接曾超时重置，恢复连接后重新检查了实际状态；不将工具连接错误归因于 Gemini 或本项目。

## 证据与备份位置

- 任务证据根：`~/pure-gemini-acceptance/single-agent-20261125-entry4441/evidence/`。包含宿主开始记录、三个 Codex CLI 摘要、逐次 checker 结果和恢复结果。
- 前端独立探针：上述根下 `frontend-backend/`；原页面备份为 `frontend-backend/backup/index.html`。
- 本轮主备份、源码快照、构建及验证：`~/.codex/backups/pure-gemini-project-entry/20261125-181500/`。
- 安装器备份：`~/.codex/backups/pure-gemini-native/20261125-182404-60affcbe/`。
- 项目入口实机夹具的原配置：主备份下 `validation/entry-fixture-backup/slot_config.json`。
- 验收夹具脚本第一版备份：上述主备份下 `acceptance-first-pass/`。
- 验收历史扫描修复前备份：上述主备份下 `acceptance-history-fix/`。

夹具历史读取曾误将其他工具写入的列表 JSON 当作 checker 对象。该问题已由两项失败测试复现并修复：只读取自身命名空间、schema、producer 和时间字段匹配的对象，并限制目录项数、历史数量和单文件大小。修复后夹具的 13 项定向测试在当前 Python 与系统 Python 3.9 均通过。

## 分发与结论边界

本记录不声明公开发布。Developer ID 签名/公证、干净机器安装验收、私有发布源的 App 内认证更新仍未完成；既有私有候选更新限制继续适用。完整 Gemini 断线恢复与前端端到端验收未通过上述局部测试自动获得认证。

现有证据支持“小型原生编码闭环、同 ID 协议续查、独立本地浏览器渲染及轻量项目入口可工作”。本轮本地候选已安装；没有据此计算与 Codex App 的能力百分比。
