# Pure-Gemini (V4.7.1)

[![CI](https://github.com/SHKAI0/pure-gemini/actions/workflows/ci.yml/badge.svg)](https://github.com/SHKAI0/pure-gemini/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/SHKAI0/pure-gemini)](https://github.com/SHKAI0/pure-gemini/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](./LICENSE)

**为 Gemini Desktop、Claude Code、Antigravity、Cursor 与 Codex 打造的确定性本地工程护栏 + 默认内置研发工作流套件**

[English README](./README_EN.md) | [下载最新版 (Releases)](https://github.com/SHKAI0/pure-gemini/releases/latest) | [架构规范 (ARCHITECTURE.md)](./ARCHITECTURE.md) | [安全与威胁边界 (SECURITY.md)](./SECURITY.md) | [更新日志 (CHANGELOG.md)](./CHANGELOG.md) | [默认核心技能 (skills/pure-gemini-v4)](./skills/pure-gemini-v4/SKILL.md)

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

## 核心特性一览（V4.7.1）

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
| **macOS（Apple Silicon arm64）** | 全量核心引擎 + 原生 Swift 菜单栏 App + Seatbelt 沙箱 + `kqueue` + Chrome CDP 复用 | [Releases 下载 `.app` 压缩包](https://github.com/SHKAI0/pure-gemini/releases/latest) 或 `scripts/install_local.sh` |
| **macOS（Intel x86_64）** | 全量核心引擎 + CLI + Web 控制台 + MCP（可本地运行 `build_macos_app.py` 自建 App） | `scripts/install_local.sh` |
| **Windows 10 / 11** | 全量核心引擎 + NTFS Junction 工作区 + Chrome/Edge 复用 + Web 控制台 + MCP（**无 `.exe` 菜单栏托盘外壳**） | PowerShell 一键安装 `scripts/install_windows.ps1` |
| **Linux** | 全量核心引擎 + Docker 隔离 + Web 控制台 + MCP + CLI | `scripts/install_local.sh` |

---

## 3 步快速上手

### 方式 A：Gemini Desktop + macOS 原生菜单栏助手（Apple Silicon 推荐）

1. **安装 macOS 助手（Apple Silicon arm64）**：
   - 从 [GitHub Releases](https://github.com/SHKAI0/pure-gemini/releases/latest) 下载 `PureGemini-4.7.1-macos-arm64.zip`；
   - 解压后因开源包未做付费公证，执行一次 `xattr -dr com.apple.quarantine PureGemini.app` 后打开，点击「安装」并运行「诊断」。
2. **上传默认核心技能包**：
   - 在 Gemini Desktop 左侧 **Skills Manager** 上传 Releases 里的 **`pure-gemini-v4-skill-v4.7.1.zip`**（单包已内置协议 + 头脑风暴 / 系统性排错 / 验收盲审全套工作流）；
   - 在 Gemini Tasks 的 **Connected Folders** 挂载 `~/ag-workspaces`。
3. **开始使用**：
   - 点击菜单栏「进入项目…」或「纳管普通目录…」，再点「📋 复制续接口令 ▸」粘贴到 Gemini 即可开干；
   - 讨论方案前点「🔒 只读讨论锁 ▸」锁住目标项目，拍板后点「⏳ 放行 30 分钟」自动打快照并执行。

### 方式 B：Windows 用户（PowerShell + Web 控制台 + MCP）

```powershell
git clone https://github.com/SHKAI0/pure-gemini.git
cd pure-gemini
powershell -ExecutionPolicy Bypass -File scripts/install_windows.ps1
```

安装完成后即可通过同步 CLI、MCP Server 或本地 Web 控制台管理工作区；配合 Gemini Desktop 时同样上传 **`pure-gemini-v4-skill-v4.7.1.zip`** 并挂载 `~/ag-workspaces`。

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
