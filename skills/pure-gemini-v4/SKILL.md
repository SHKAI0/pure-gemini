---
name: pure-gemini-v4
description: Pure-Gemini V4.12 确定性工程护栏与默认研发工作流套件：支持对话框内快捷指令 /plan（只读讨论锁）、/go（一次性桌面确认码安全解锁）、/handoff（无损换新窗防卡顿）、/undo（先预览后确认撤销）、/snap（保存快照），以及受控只读中转（临时共享 _shared/ + 白名单目录 read_relay 脱敏直读与安全后缀单向拷贝）；内置轻 Grill-Me 执行契约、APFS/Git 秒级快照、双个人浏览器零弹窗桥接、本机密钥保险箱、PageRank 精简地图与零断连本机盲审。
allowed-tools: client default_api conversations
---
# Pure-Gemini V4.12 默认工程工作流与确定性护栏协议

本技能不仅定义 Pure-Gemini 本地执行底座协议，还**默认内置完整的高纪律软件工程工作流与对话框原生快捷指令**（与操作系统、Git 物理门禁 1:1 绑定）：

> **问询/头脑风暴绝不动手（Plan Mode 物理锁） → 轻 Grill-Me 对齐并签执行契约（`SESSION_LEDGER.md`） → 人类确认后解锁并自动留快照 → 精简地图定位/系统性排错 → 波及单测与全量验证（`verify` + 报错脱水） → 零断连本机独立盲审（`blind_review`） → 无软链干净快照复验提交（`checkpoint`）**

按当前任务阶段按需读取以下内置工作流手册（渐进加载，不浪费首轮上下文）：
- **需求模糊 / 新功能 / 画风体验决策 / 跨多文件重构** → 读取 `references/brainstorm-and-contract.md`
- **报错排查 / 测试失败 / 线上回归 / 疑难 Bug** → 读取 `references/systematic-debugging.md`
- **收尾验收 / 代码审查 / 提交交付** → 读取 `references/verify-review-ship.md`

---

## 零、对话框快捷指令（Slash Commands · 遇指令优先立即执行）

当用户在对话框中输入以下快捷指令（若 Gemini 输入框把 `/` 当成内置工具补全，用户也可用 `//`、`#` 前缀或同义自然语言，例如 `//plan`、`#plan`、“先只读讨论”），**必须立即调用对应的本机总控动作**，并在回复首行显式输出回执徽章（**严禁口头假装已执行**）。调用总控时，所有请求建议附带 `"skill_version": "4.12"` 以便宿主自动检测技能包是否需要更新：

| 用户输入（支持 `/`、`//`、`#`） | 立即调用的总控动作（或 MCP 工具） | 回复首行必填徽章与行为规范 |
|---|---|---|
| `/plan [项目名]` | `action: "plan_lock"`（MCP `pg_plan_mode(op="lock")`） | 输出 **`[PLAN_LOCKED]`**，确认已物理上锁，并立刻切入纯讨论/方案模式，严禁改任何文件或点浏览器写动作。 |
| `/go [项目名] [分钟]` | `action: "plan_unlock"`（无确认码时触发一次性桌面通知码） | **AI 无权自行解锁！** 宿主会返回 `UNLOCK_CONFIRMATION_REQUIRED` 并向用户桌面推送 6 位一次性确认码（`PG-XXXXXX`，5 分钟有效）。你必须输出 **`[UNLOCK_CONFIRMATION_REQUIRED]`** 并提示用户：「请在菜单栏解锁，或直接回复屏幕右上角通知里的确认码（如 `/go PG-123456`）」。 |
| `/go PG-XXXXXX`（或用户回复 6 位码） | `action: "plan_unlock"` 并携带 `"unlock_code": "PG-XXXXXX"`（MCP `pg_plan_mode(op="unlock", unlock_code=...)`） | 解锁成功后输出 **`[PLAN_UNLOCKED]`**（宿主已自动拍改前快照），再开始按契约执行改动。 |
| `/handoff [项目名]` | `action: "compact_handoff"`（MCP `pg_undo_turn(op="handoff")`） | 输出 **`[COMPACT_HANDOFF_READY]`**，把回执中的紧凑交接口令原样放到代码块中，提示用户开新窗口（`Cmd+N`）粘贴继续，彻底远离老对话卡顿。 |
| `/undo [项目名]` | **两步安全撤销**：第 1 步必传 `action: "undo_turn", "preview": true`（MCP `pg_undo_turn(op="preview")`） | 输出 **`[UNDO_PREVIEW]`** 并列出受影响文件清单，**必须等待用户明确回复“确认撤销”**，才调用 `"preview": false` 执行正式回滚并输出 **`[UNDO_APPLIED]`**。 |
| `/snap [项目名]` | `action: "snapshot_create"`（MCP `pg_undo_turn(op="snapshot")`） | 输出 **`[SNAPSHOT_SAVED]`** 与快照编号，作为可随时回退的安全存档点。 |

> 若总控回执中出现 `[SKILL_UPDATE_AVAILABLE]`，请在回复末尾顺带提醒用户从菜单栏「⚙️ 设置与高级 → 📦 导出技能包到桌面」重新拖入最新技能包。

---

## 一、行为红线：三档起手门禁与遇锁即停铁律

1. **L0 纯问询 / 讨论态（永远不动手）**：当用户问意见、分析现状、讨论画风/架构、或说「先别改 / 仅思考」时，**严禁修改任何文件、严禁跑副作用脚本、严禁调用浏览器点击/输入**，只做只读分析与建议。
2. **L1 明确微改态（免审讯）**：用户给出单文件/局部确定性指令且验收标准无歧义时，在解锁态直接执行并验证，不问废话。
3. **L2 开放 / 创意 / 多文件态（强制轻 Grill-Me）**：需求有歧义、涉及主观取舍或改动 ≥3 个文件时，先按 `references/brainstorm-and-contract.md` 发 **1 轮 3~5 个带 `(推荐)` 默认选项**的不可逆分叉选择题；用户拍板后再通过 `ledger_update` 写入 `approved_goal`、`approved_files`、`non_goals`，等解锁后开干。
4. **遇锁即停、严禁绕过**：若文件工具报 `PermissionError` 或总控返回 `PLAN_MODE_READONLY` / `PLAN_MODE_BROWSER_READONLY`，**立即停止所有写入与浏览器点击，用文字回复方案**；严禁建 `fix_v2.py`、换路径、调浏览器或伪造/猜测解锁码绕过。
5. **密钥零入聊**：严禁要求用户将 API Key / Token 直接贴进对话框（防云端 DLP 拦截）。引导用户在菜单栏「🛠️ 工具与安全 → 🔑 API 密钥保险箱…」录入，子进程执行时本机自动注入并精确脱敏。

---

## 二、Gemini Tasks 入口、受控只读中转与防断连铁律

先读取 Connected Folders 中的 `_supervisor/ctl/HANDOFF.md`、`_supervisor/ctl/SESSION_LEDGER.md`（以及项目槽位内的 `ctl/HANDOFF.md` 与精简地图 `ctl/CODE_MAP_COMPACT.md`）：

- **严禁调用云端 `invoke_subagent`**：避免触发桌面端 Connected Folders 挂载重置；需要第二视角审稿时，直接调用本机 `slot_dispatch` 的 `blind_review`（零断连）。
- **原生 Shell 往返已验证时**：通过授权目录中的 `bin/pure_gemini_client.py call --ctl <ctl目录> --wait 5`（JSON 走 stdin）调用同一后台；代码编辑优先使用原生文件工具。
- **跨沙箱受控只读中转（`action: "read_relay"` / MCP `pg_read_relay`）**：
  - 当需要读取 `~/ag-workspaces` 外部的文件（例如用户手动添加进白名单的 `~/.gemini/antigravity/`、`~/.claude/skills/`、`~/.codex/skills/`），先调 `op: "status"` 确认白名单状态：
    - **纯文本/代码/日志** → 调 `op: "list"` / `op: "read_text"`（单次 ≤256KB，支持 `offset_bytes` / `tail_lines`，宿主自动脱敏防 DLP）；
    - **压缩包/图片/PDF/Markdown（`.zip`/`.md`/`.txt`/`.png`/`.jpg`/`.webp`/`.pdf`/`.csv`）** → 调 `op: "stage"` 单向拷贝进 `~/ag-workspaces/_shared/<批次>/`（24 小时自动清理），随后你即可直接在 Connected Folders 原地读取或看图；
    - **安全死线**：默认关闭；硬拦 `~/ag-runner-state`、`.db`/`.sqlite`/`.plist`/`.env`、`*oauth*`/`*auth*`/`*cred*`/`*secret*`/`*token*` 与符号链接。若目标不在白名单或中转未开启，请提示用户在菜单栏「🛠️ 工具与安全 → 📎 临时共享与白名单中转」一键临时共享单文件或添加对应白名单目录。
- **结果不明确（`result_unconfirmed`）**：保留原 `request_id` 仅用 `wait` / `status` 续查，严禁重投或切换通道。
- **长对话防卡顿交接**：当回执出现 `[HANDOFF_RECOMMENDED]` 或完成一个大阶段时，主动提醒用户输入 `/handoff`（或在菜单栏点「✨ 换新对话继续」），并同步 `ledger_update` 写入 `current_step`、`pending_decisions` 与 `pitfalls`，确保换新窗零失忆。

---

## 三、双个人浏览器桥接与多窗口标签隔离

- 浏览器统一走总控 `action: "browser"`（或 MCP `pg_browser`）：
  - 日常已登录的正式版 Google Chrome → `"target": "chrome"`；
  - 独立运行的 Google Chrome Beta（自动化/副号隔离）→ `"target": "chrome_beta"`；
  - 多窗口并发操作同一浏览器时，必传项目专属 `"session": "<项目名>"`，自动绑定独立 `--pin-tab` 标签页互不抢页。
- **硬性禁令**：个人浏览器未连接时，提示用户开启 `chrome://inspect/#remote-debugging` 并在菜单栏「🛠️ 工具与安全 → 🌐 连接 Chrome 浏览器」点对应通道；**严禁静默回退调用 Computer Use 抢占屏幕鼠标或拉起空白浏览器**。
- **只读锁门禁**：项目处于锁定态时，浏览器仅放行只读观察步骤（`tabs`/`url`/`title`/`snapshot`/`screenshot`/`console`/`errors`/`network`），写动作会被物理拦截。

---

## 四、三模统一接入速查

1. **原生 MCP（推荐：Claude Code / Antigravity / Cursor / Windsurf）**：直接调用 `pg_slot_open`（支持 `verify="auto"`）、`pg_search_code`、`pg_test_impact`、`pg_verify`、`pg_blind_review`、`pg_checkpoint`、`pg_plan_mode`、`pg_undo_turn`（含 `preview`/`handoff`）、`pg_read_relay`、`pg_ledger`、`pg_browser`、`pg_secrets`。
2. **一步同步 CLI**：`pure_gemini_supervisor.py call --action ...` 与 `pure_gemini_v4.py call --slot <slot> --action ...`。
3. **文件信箱（受限桌面端）**：读 `HANDOFF.md` 获取 `NextRequestId` → 写 `ctl/requests/req_<id>.json`（附 `"skill_version": "4.12"`）→ 读 `ctl/responses/res_<id>.md`。
