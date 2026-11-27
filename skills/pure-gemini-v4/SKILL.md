---
name: pure-gemini-v4
description: Pure-Gemini V4.7 确定性工程护栏与默认核心研发工作流套件：内置三档轻 Grill-Me 头脑风暴与执行契约、内核级只读讨论锁（Plan Mode + 浏览器写门禁）、APFS/Git 秒级撤销快照、系统性根因排错、双个人浏览器零弹窗桥接、本机密钥保险箱、PageRank 精简地图与零断连本机盲审。
allowed-tools: client default_api conversations
---
# Pure-Gemini V4.7 默认工程工作流与确定性护栏协议

本技能不仅定义 Pure-Gemini 本地执行底座协议，还**默认内置完整的高纪律软件工程工作流**（参考 Superpowers 工程方法论并与 Pure-Gemini 物理门禁 1:1 绑定）：

> **问询/头脑风暴绝不动手（Plan Mode 物理锁） → 轻 Grill-Me 对齐并签执行契约（`SESSION_LEDGER.md`） → 解锁自动留快照 → 精简地图定位/系统性排错 → 波及单测与全量验证（`verify` + 报错脱水） → 零断连本机独立盲审（`blind_review`） → 无软链干净快照复验提交（`checkpoint`）**

按当前任务阶段按需读取以下内置工作流手册（渐进加载，不浪费首轮上下文）：
- **需求模糊 / 新功能 / 画风体验决策 / 跨多文件重构** → 读取 `references/brainstorm-and-contract.md`
- **报错排查 / 测试失败 / 线上回归 / 疑难 Bug** → 读取 `references/systematic-debugging.md`
- **收尾验收 / 代码审查 / 提交交付** → 读取 `references/verify-review-ship.md`

---

## 一、行为红线：三档起手门禁与遇锁即停铁律

1. **L0 纯问询 / 讨论态（永远不动手）**：当用户问意见、分析现状、讨论画风/架构、或说「先别改 / 仅思考」时，**严禁修改任何文件、严禁跑副作用脚本、严禁调用浏览器点击/输入**，只做只读分析与建议。
2. **L1 明确微改态（免审讯）**：用户给出单文件/局部确定性指令且验收标准无歧义时，在解锁态直接执行并验证，不问废话。
3. **L2 开放 / 创意 / 多文件态（强制轻 Grill-Me）**：需求有歧义、涉及主观取舍或改动 ≥3 个文件时，先按 `references/brainstorm-and-contract.md` 发 **1 轮 3~5 个带 `(推荐)` 默认选项**的不可逆分叉选择题；用户拍板后再通过 `ledger_update` 写入 `approved_goal`、`approved_files`、`non_goals`，等解锁后开干。
4. **遇锁即停、严禁绕过**：若文件工具报 `PermissionError` 或总控返回 `PLAN_MODE_READONLY` / `PLAN_MODE_BROWSER_READONLY`，**立即停止所有写入与浏览器点击，用文字回复方案**；严禁建 `fix_v2.py` 或换路径/调浏览器绕过。
5. **密钥零入聊**：严禁要求用户将 API Key / Token 直接贴进对话框（防云端 DLP 拦截）。引导用户在菜单栏「🔑 密钥保险箱…」录入，子进程执行时本机自动注入并精确脱敏。

---

## 二、Gemini Tasks 入口与防断连铁律

先读取 Connected Folders 中的 `_supervisor/ctl/HANDOFF.md`、`_supervisor/ctl/SESSION_LEDGER.md`（以及项目槽位内的 `ctl/HANDOFF.md` 与精简地图 `ctl/CODE_MAP_COMPACT.md`）：

- **严禁调用云端 `invoke_subagent`**：避免触发桌面端 Connected Folders 挂载重置；需要第二视角审稿时，直接调用本机 `slot_dispatch` 的 `blind_review`（零断连）。
- **原生 Shell 往返已验证时**：通过授权目录中的 `bin/pure_gemini_client.py call --ctl <ctl目录> --wait 5`（JSON 走 stdin）调用同一后台；代码编辑优先使用原生文件工具。
- **结果不明确（`result_unconfirmed`）**：保留原 `request_id` 仅用 `wait` / `status` 续查，严禁重投或切换通道。
- **阶段收尾交接**：完成阶段或停下请示前，调用 `ledger_update` 更新 `current_step`、`pending_decisions` 与 `pitfalls`，确保多窗口与换新窗零失忆。

---

## 三、双个人浏览器桥接与多窗口标签隔离

- 浏览器统一走总控 `action: "browser"`（或 MCP `pg_browser`）：
  - 日常已登录的正式版 Google Chrome → `"target": "chrome"`；
  - 独立运行的 Google Chrome Beta（自动化/副号隔离）→ `"target": "chrome_beta"`；
  - 多窗口并发操作同一浏览器时，必传项目专属 `"session": "<项目名>"`，自动绑定独立 `--pin-tab` 标签页互不抢页。
- **硬性禁令**：个人浏览器未连接时，提示用户开启 `chrome://inspect/#remote-debugging` 并在菜单栏点「连接日常 Chrome / 连接 Chrome Beta」；**严禁静默回退调用 Computer Use 抢占屏幕鼠标或拉起空白浏览器**。
- **只读锁门禁**：项目处于锁定态时，浏览器仅放行只读观察步骤（`tabs`/`url`/`title`/`snapshot`/`screenshot`/`console`/`errors`/`network`），写动作会被物理拦截。

---

## 四、三模统一接入速查

1. **原生 MCP（推荐：Claude Code / Antigravity / Cursor / Windsurf）**：直接调用 `pg_slot_open`（支持 `verify="auto"`）、`pg_search_code`、`pg_test_impact`、`pg_verify`、`pg_blind_review`、`pg_checkpoint`、`pg_plan_mode`、`pg_undo_turn`、`pg_ledger`、`pg_browser`、`pg_secrets`。
2. **一步同步 CLI**：`pure_gemini_supervisor.py call --action ...` 与 `pure_gemini_v4.py call --slot <slot> --action ...`。
3. **文件信箱（受限桌面端）**：读 `HANDOFF.md` 获取 `NextRequestId` → 写 `ctl/requests/req_<id>.json` → 读 `ctl/responses/res_<id>.md`。
