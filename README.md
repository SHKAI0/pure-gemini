# Pure-Gemini (V4.11.0)

[![CI](https://github.com/SHKAI0/pure-gemini/actions/workflows/ci.yml/badge.svg)](https://github.com/SHKAI0/pure-gemini/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/SHKAI0/pure-gemini)](https://github.com/SHKAI0/pure-gemini/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](./LICENSE)

**为 Gemini Desktop、Claude Code、Antigravity、Cursor 与 Codex 打造的操作系统级确定性工程护栏 + 内置研发工作流套件**

> `obra/superpowers` 解决了“**怎么教 AI 守纪律**”，Pure-Gemini 解决的是“**当 AI 忍不住打破纪律时，用操作系统、Git 和熔断器把它物理拦住**”。两者天然互补，且 Pure-Gemini 开箱自带默认核心研发技能包。

[English README](./README_EN.md) | [下载最新版 (Releases)](https://github.com/SHKAI0/pure-gemini/releases/latest) | [架构规范 (ARCHITECTURE.md)](./ARCHITECTURE.md) | [安全与威胁边界 (SECURITY.md)](./SECURITY.md) | [更新日志 (CHANGELOG.md)](./CHANGELOG.md) | [默认核心技能 (skills/pure-gemini-v4)](./skills/pure-gemini-v4/SKILL.md)

```mermaid
flowchart LR
    A["AI 编程助手<br/>Gemini App / Claude Code<br/>Antigravity / Cursor / Codex"]
    B["Pure-Gemini 硬护栏底座<br/>🔒 内核只读锁 · 🌐 浏览器写门禁<br/>📸 APFS/Git 秒级撤销 · 🔑 0o600 密钥箱<br/>🛑 无改动空转熔断 · 👁️ 本机独立盲审"]
    C["受隔离工作区<br/>~/ag-workspaces<br/>(Git Worktree / 纳管目录)"]
    D["双个人浏览器 CDP 桥<br/>Chrome + Chrome Beta<br/>(按 session 隔离标签页)"]

    A <-->|"MCP (28 工具) / CLI / Connected Folders"| B
    B <-->|"只读锁 + 改前快照 + 干净归档提交"| C
    B <-->|"单连接多路复用 / 零重复弹窗"| D
```

---

## 为什么做 Pure-Gemini？

AI 编程助手在真实工程里最常见的 5 个翻车点，单靠写 Prompt 永远拦不住：

1. **只问一句意见，模型直接动手改代码**（没有物理刹车）
2. **改歪了很难秒退回**，或者在主仓库里直接裸改污染现场
3. **贴 API Key 进对话触发云端 DLP 拦截**，或者密钥漏进日志
4. **多窗口并发开干互不知道进度**，浏览器互相抢标签页，或者每次重连弹窗点 `Allow`
5. **模型口头宣称“改好了”**，实际漏跑测试、自己审自己放水、甚至带脏文件提交

**Pure-Gemini V4.7** 用「**零外部依赖 Python 标准库底座 + macOS 原生菜单栏助手 + 内置类 Superpowers 核心工作流技能**」，把软件工程纪律从“口头约定”升级成**操作系统与 Git 级别的硬门禁**：

| 研发环节 | 纯 Prompt 约束的局限 | Pure-Gemini V4.7 硬底座闭环 |
|---|---|---|
| **头脑风暴 / 问询讨论** | 模型聊着聊着忍不住直接改文件、点浏览器 | **内核级只读讨论锁（Plan Mode）**：macOS `chflags uchg` 物理禁写 + **浏览器写动作门禁**（放行截屏/快照，硬拦点击/输入）+ 按项目限时放行（如 30 分钟到期自动复锁） |
| **执行契约与悔棋保护** | 长对话越界改文件、改歪难回滚 | 写入 **`SESSION_LEDGER.md` 契约**（`approved_goal` / `approved_files` / `non_goals`），越界标红 **`SCOPE DRIFT`**；解锁/开槽自动打 **Git / APFS `cp -cR` 写时复制快照**，菜单栏 0.1 秒无损撤销 |
| **系统性排错与大仓导航** | 日志爆上下文、大仓符号找漏调用方 | SQLite WAL 增量 AST + FTS5/Trigram 毫秒检索 + **PageRank 脏文件加权精简地图（`CODE_MAP_COMPACT.md`）** + 测试失败**报错脱水** |
| **个人浏览器登录态复用** | 每次重连弹 `Allow`、多窗口抢页或回退 Computer Use | 零依赖本地 **CDP 单连接常驻多路复用桥**，同时独立支持日常 Chrome（`chrome`）与 Chrome Beta（`chrome_beta`），按 `session` 独立 `--pin-tab` 隔离标签页 |
| **密钥与环境隔离** | 聊天贴 Key 触发 DLP 或泄露进回执 | **本机密钥保险箱（`0o600`）**：经 `stdin` 录入，子进程自动注入、动态精确值脱敏（`[REDACTED_SECRET_VAULT]`），密钥全程不进云端对话框 |
| **验证、盲审与干净交付** | 自己审自己放水、漏测或带未提交脏文件 | 自动嗅探测试配方（`verify="auto"`）→ 波及单测（`test_impact`）→ 全量 `verify` → **零断连本机只读盲审（`blind_review`）** → **无软链干净快照复验提交（`checkpoint`）** |

> 声明：Pure-Gemini 是独立的本地开源工程护栏套件（MIT 协议），非 Google 官方产品，不会修改 Gemini 客户端私有配置或绕过宿主权限提示。

---

## 核心特性一览（V4.9.0）

- **改动落盘回执（`[CHANGE_DELTA]`）+ 无改动空转熔断**：每次验证/任务回执自动汇报「自上次运行以来实际落盘改动了哪些文件」，哪怕模型漏存只重跑 1 次就当场提示 `0 file(s) changed on disk`；连败 ≥3 次且零改动自动触发 `[NO_CHANGE_LOOP_DETECTED]` 熔断。
- **长任务进度与 ETA 解析 + 实时监工看板**：`project_task` 自动从日志尾部解析进度比/百分比（如 `frame 120/240`、`68.5%`）并计算预计剩余时间（ETA）；本地 Web 控制台实时汇总各槽位的 **只读锁态、长任务进度条、空转告警与上轮文件改动量**，一屏总览多窗口并发任务。
- **Gemini App 两步零阻力接入**：macOS `PureGemini.app` 内置打包好的 `pure-gemini-v4-skill.zip`，菜单栏一键「📦 导出核心技能包」和「📂 打开工作区目录」，直接拖进 Gemini Desktop 的 Skills Manager 与 Connected Folders。
- **Windows 轻量系统托盘伴侣**：新增零依赖 [scripts/windows_tray.ps1](./scripts/windows_tray.ps1)（.NET `NotifyIcon`），Windows 用户也可右键一键开关 Plan Mode、打开 Web 控制台、导出技能包与复制续接口令。
- **全隔离工作区与非 Git 目录纳管**：
  - Git 项目自动创建独立 `git worktree` 槽位（绝不碰人类主工作区）；
  - 任意非 Git 普通文件夹支持就地纳管或无软链 APFS 克隆进 `~/ag-workspaces`，改完一键安全回写原目录（自动备份）。
- **按项目内核只读锁 + 后台守护自动豁免**：
  - 菜单栏可按单个项目上锁、长期解锁或「⏳ 放行 30 分钟（到期自动复锁）」；
  - 含 `.pure-gemini-daemon` / `*.pid` 或配置 `daemon_exempt: true` 的后台守护目录自动豁免全局锁，支持 `.pure-gemini-lockignore` 精细放行状态文件。
- **默认内置核心研发工作流技能包（单包渐进加载）**：
  - [skills/pure-gemini-v4/SKILL.md](./skills/pure-gemini-v4/SKILL.md)：三档起手门禁（L0 纯问询绝不动手 / L1 明确微改直做 / L2 开放需求先轻 Grill-Me）+ 底座总控协议；
  - [references/brainstorm-and-contract.md](./skills/pure-gemini-v4/references/brainstorm-and-contract.md)：头脑风暴、带 `(推荐)` 选项的轻 Grill-Me 与 `SESSION_LEDGER` 契约；
  - [references/systematic-debugging.md](./skills/pure-gemini-v4/references/systematic-debugging.md)：报错脱水 + 精简地图定位 + 快照兜底的系统性排错流；
  - [references/verify-review-ship.md](./skills/pure-gemini-v4/references/verify-review-ship.md)：波及单测、全量验证、本机只读盲审与干净快照提交闭环。
  - 同时完全兼容叠加 `obra/superpowers` 等第三方技能。
- **三模统一接入（macOS / Linux / Windows）**：
  - **原生 MCP Server**（`pure_gemini_mcp.py` / `pure-gemini-mcp`，提供 28 个 `pg_*` 工具，支持 Claude Code / Antigravity / Cursor / Codex / Windsurf）；
  - **一步同步 CLI**（`pure_gemini_supervisor.py call` / `pure_gemini_v4.py call`）；
  - **零终端文件信箱 + 原生文件夹客户端**（专为 Gemini Desktop Connected Folders 设计，macOS `kqueue` 0% 空闲 CPU，槽位守护 15 分钟空闲自动休眠）。

---

## 平台支持矩阵

| 平台 | 支持能力 | 安装方式 |
|---|---|---|
| **macOS（Apple Silicon & Intel）** | 全量核心引擎 + 原生 Swift 菜单栏 App（内置技能包一键导出）+ Seatbelt 沙箱 + `kqueue` + Chrome CDP 复用 | [Releases 下载 `arm64`/`x86_64` `.app`](https://github.com/SHKAI0/pure-gemini/releases/latest) 或 `scripts/install_local.sh` |
| **Windows 10 / 11** | 全量核心引擎 + 轻量系统托盘（`windows_tray.ps1`）+ NTFS Junction 工作区 + NTFS ACL 密钥保险箱 + Chrome/Edge 复用 + Web 控制台 + MCP（注：Windows 只读讨论锁采用文件只读位 + 总控门禁，不做高风险目录拒绝写 ACL） | PowerShell 一键安装 `scripts/install_windows.ps1` |
| **Linux** | 全量核心引擎 + Docker 隔离 + Web 控制台 + MCP + CLI | `scripts/install_local.sh` |

---

## 3 步快速上手

### 方式 A：Gemini Desktop + macOS 原生菜单栏助手（推荐）

1. **安装 macOS 助手（支持 Apple Silicon `arm64` 与 Intel `x86_64`）**：
   - 从 [GitHub Releases](https://github.com/SHKAI0/pure-gemini/releases/latest) 下载对应架构的 `PureGemini-4.11.0-macos-<arch>.zip`（已内置 Python 3.13 + `agent-browser` + 核心技能包）；
   - 解压后因开源包未做付费公证，执行一次 `xattr -dr com.apple.quarantine PureGemini.app` 后打开，点击「安装」并运行「诊断」。
2. **两步对接 Gemini App**：
   - 点菜单栏 **「📦 导出核心技能包（上传 Gemini Skills）」**，把桌面自动弹出的 `pure-gemini-v4-skill.zip` 拖进 Gemini Desktop 的 **Skills Manager**；
   - 点菜单栏 **「📂 打开工作区目录」**，在 Gemini Tasks 的 **Connected Folders** 挂载 `~/ag-workspaces`（请勿挂载整个家目录）。
3. **开始使用**：
   - 点击菜单栏「进入项目…」或「纳管普通目录…」，再点「📋 复制续接口令 ▸」粘贴到 Gemini 即可开干；
   - 讨论方案前点「🔒 只读讨论锁 ▸」锁住目标项目，拍板后点「⏳ 放行 30 分钟」自动打快照并执行。

### 方式 B：Windows 用户（PowerShell + 轻量托盘 + Web 控制台 + MCP）

```powershell
git clone https://github.com/SHKAI0/pure-gemini.git
cd pure-gemini
powershell -ExecutionPolicy Bypass -File scripts/install_windows.ps1

# 启动零依赖 Windows 系统托盘伴侣（右键开关 Plan Mode / 打开 Web 控制台 / 导出技能包）
powershell -ExecutionPolicy Bypass -WindowStyle Hidden -File scripts/windows_tray.ps1
```

配合 Gemini Desktop 时，右键托盘点 **Export Core Skill ZIP to Desktop** 上传技能包，并将 `~/ag-workspaces` 挂进 Connected Folders 即可。

### 方式 C：Claude Code / Antigravity / Cursor / Codex（原生 MCP + 插件）

本仓库根目录已提供标准插件清单 [`.claude-plugin/plugin.json`](./.claude-plugin/plugin.json) 与可安装的 Python 包：

```bash
# 克隆并直接以 stdio MCP 启动（零外部 PyPI 依赖，Python >= 3.9）
git clone https://github.com/SHKAI0/pure-gemini.git
cd pure-gemini
python3 pure_gemini_mcp.py --workspaces-root ~/ag-workspaces --state-root ~/ag-runner-state
```

或在客户端的 MCP 配置中加入：

```json
{
  "mcpServers": {
    "pure-gemini": {
      "command": "python3",
      "args": ["-B", "/path/to/pure-gemini/pure_gemini_mcp.py"]
    }
  }
}
```

### 方式 D：本地自测与打包（macOS / Linux / Windows）

```bash
# 运行全量自动化测试（零外部依赖）
PYTHONWARNINGS=error python3 -m unittest discover -s tests -q

# 打包 Skill ZIP（及可选 macOS App ZIP + desktop manifest + SHA256SUMS）
python3 scripts/package_release.py
```

Linux / Intel macOS CLI 用户可直接执行 [scripts/install_local.sh](./scripts/install_local.sh)。

---

## 本地安全与目录边界

- **工作区根目录**（`~/ag-workspaces`）：AI 可挂载目录，包含隔离槽位与控制信箱；
- **私有状态根目录**（`~/ag-runner-state`）：永不挂载给 AI，存放权威回执、锁文件、改前快照与 `0o600` 密钥保险箱；
- 详细安全模型见 [SECURITY.md](./SECURITY.md) 与 [ARCHITECTURE.md](./ARCHITECTURE.md)。

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源。
