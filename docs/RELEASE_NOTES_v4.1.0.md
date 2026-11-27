# Pure-Gemini v4.1.0 Release Notes (Draft)

Zero-Dependency Local Engineering Harness for macOS & POSIX AI Coding Agents  
Python `>= 3.9` stdlib only | `0.0%` Idle CPU via `kqueue` | `51x` Faster Git Tree Hashing | Sub-ms Dual-FTS5 Code Search | LaunchAgent Global Supervisor

## Highlights (中文摘要)

**Pure-Gemini v4.1.0** 为桌面端 AI 编程助手（如 Gemini Desktop Connected Folders，同时兼容 Claude Code、Codex、Cursor 等多 Agent 协同）提供零第三方依赖的全栈本地工程底座：

1. **常驻全局总控通道 (`pure_gemini_supervisor.py` + `LaunchAgent`)**：在 macOS 原生用户会话下以 `0.0%` 空闲功耗监听 `~/ag-workspaces/_supervisor/ctl/`，支持免终端一键拉起项目工作槽位 (`slot_open`)、复用本机认证状态完成私有仓库创建与分支推送 (`gh_create_private` / `gh_push` / `gh_pr_create`) 以及预设研发工具调度 (`host_exec`)，内置输出敏感凭证脱敏与破坏性指令拦截。
2. **`select.kqueue` 零空转唤醒 + `FastTreeHasher` 增量树哈希**：通过 [Python `select.kqueue`](https://docs.python.org/3/library/select.html) (`O_EVTONLY`) 仅挂载 5 个关键目录与索引节点，彻底消除后台轮询；复用干净追踪文件的 Git Index Blob OID，仅对脏文件流式计算 SHA-256，20,000 文件仓库哈希耗时从 `1,973.35 ms` 降至冷态 **`105.71 ms`** / 热态 **`38.42 ms`**（最高提速 **`51.4x`**）。
3. **SQLite WAL 三合一代码智能与持久记忆引擎**：`(mtime_ns, size_bytes)` 增量 AST 依赖图（穿透 Python `__init__.py` 桶文件重导出与 TypeScript `tsconfig.json` `paths` 别名）+ 基于 [SQLite FTS5](https://sqlite.org/fts5.html) 的 `unicode61 BM25` 与 `trigram` 混合代码检索（耗时低于 `1.5 ms`）+ 跨槽位持久经验库 `knowledge.db` 与对标 [Google Antigravity Rules](https://antigravity.google/docs/rules/) 的 `.agents/rules/*.md` 规则自动注入。
4. **双阶前端 UI 探针 (`probe_ui`) 与交互式行级批注台 (`REVIEW_DIFF.html`)**：结合 HTML 断链检查、`node --check` JS 语法校验与无头 Chromium (`--headless=new`) 视口渲染截图及 `CONSOLE` 异常捕获；对齐 [Google Antigravity Review Changes](https://antigravity.google/docs/review-changes/) 生成单文件零外部依赖批注台，支持通过 [MDN `showSaveFilePicker`](https://developer.mozilla.org/en-US/docs/Web/API/Window/showSaveFilePicker) 保存 `REVIEW_FEEDBACK.json` 硬门禁拦截未解决的 `must_fix` 提交。
5. **`git merge-tree` 零污染三方冲突预检 + 无软链干净快照终检**：基于 [Git `merge-tree`](https://git-scm.com/docs/git-merge-tree) (`--write-tree`) 在内存中完成并行子工作树合并冲突预演，零污染主工作区，合并后自动将验证状态置为 `STALE` 强制重跑集成测试；`checkpoint` 自动通过 `git archive` 导出无软链纯净目录复验测试。

## Quantitative Benchmark: V3.0 vs. V4.1

Reproducible via `python3 benchmarks/bench_v3_vs_v4.py --files 20000` (measured on Apple Silicon macOS, Python 3.14.4, Git 2.55.0, SQLite 3.53.4):

| Metric / Operation | 5,000 Files (V3.0) | 5,000 Files (V4.1) | 20,000 Files (V3.0) | 20,000 Files (V4.1) | Speedup (20k) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **Worktree Hash (Cold, 1 dirty file)** | `240.18 ms` | `38.01 ms` | `1,973.35 ms` | **`105.71 ms`** | **`18.7x`** |
| **Worktree Hash (Warm index cache)** | `240.18 ms` | `17.62 ms` | `1,973.35 ms` | **`38.42 ms`** | **`51.4x`** |
| **Idle File-Watch Tick Overhead** | `60.56 ms` / `0.2s` | **`0.00 ms`** (`0%` CPU) | `210.52 ms` / `0.2s` | **`0.00 ms`** (`0%` CPU) | **Eliminated** |
| **AST Blast-Radius Sync (1-file edit)** | `71.00 ms` (full) | **`34.35 ms`** (`reparsed=1`) | `342.96 ms` (full) | **`121.17 ms`** (`reparsed=1`) | **`2.8x`** |
| **FTS5 `BM25` Symbol Search** | N/A | **`0.92 ms`** | N/A | **`1.35 ms`** | **New** |
| **FTS5 `trigram` Substring Search** | N/A | **`0.18 ms`** | N/A | **`0.15 ms`** | **New** |
| **Control Bus `ping` Roundtrip** | `~320 ms` floor | **`55.14 ms`** | `~530 ms` floor | **`57.49 ms`** | **`~9.2x`** |

## What's Included in v4.1.0

- **Global Supervisor (`pure_gemini_supervisor.py` & `ag_v4_lib/supervisor.py`)**: LaunchAgent-managed multi-slot supervisor (`slot_open`, `slot_dispatch`, `gh_create_private`, `gh_push`, `gh_pr_create`, allowlisted `host_exec`) with automatic credential redaction and safety guardrails against repository deletion, unauthorized public flips, or force-pushing `main`.
- **Core V4 Engine (`pure_gemini_v4.py` & `ag_v4_lib/`)**: `git_ops.py`, `kqueue_watcher.py`, `sqlite_index.py`, `ui_probe.py`, `review_board.py`, and `runner_v4.py`.
- **Side-by-Side Legacy Engines**: `pure_gemini_v3.py` (`ag_v3_lib/`) and `pure_gemini_runner.py` (V2.1) preserved intact.
- **Agent Skills & Multi-Agent Optimization Guides**: `skills/{pure-gemini-v4,pure-gemini-v3,pure-gemini}/SKILL.md`, `AGENTS.md`, `CLAUDE.md`, `ARCHITECTURE.md`, and `SECURITY.md`.
- **Automated Verification & CI Matrix**: 10 zero-warning unit, guardrail, and end-to-end hermetic tests under `tests/` plus `.github/workflows/ci.yml` (macOS & Ubuntu, Python 3.9–3.13).

## Verification Suite

```bash
python3 -W error -m unittest discover -s tests -v
python3 benchmarks/bench_v3_vs_v4.py --files 5000
```
