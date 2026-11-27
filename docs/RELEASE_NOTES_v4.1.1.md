# Pure-Gemini v4.1.1 Release Notes (Draft)

Zero-Dependency Local Engineering Harness for macOS & POSIX AI Coding Agents  
Python `>= 3.9` stdlib only | `0.0%` Idle CPU via `kqueue` | `51x` Faster Git Tree Hashing | Sub-ms Dual-FTS5 Code Search | Hardened LaunchAgent Supervisor

## v4.1.1 Security & Reliability Patch Summary (中文摘要)

**Pure-Gemini v4.1.1** 在 v4.1.0 架构基础上完成了 5 项安全边界与可靠性加固：

1. **安全回滚零丢改动与备份强校验 (`parse_porcelain_z` + `ROLLBACK_BACKUP_FAILED`)**：修复 `sh_git()` 截断首行前导空格导致的未暂存文件名解析偏移问题，全面切换至 `git status --porcelain=v1 -z` 二进制无损解析，并在重置工作区前强制核验 `.tar` 备份包内文件列表与脏文件数量完全一致。
2. **私有发布同名公开仓防覆盖保护 (`PUBLIC_REPO_CONFLICT_BLOCKED`)**：`gh_create_private` 与 `scripts/publish_private.sh` 检测到远端同名仓库已存在时，强制核验 `isPrivate == true` 且 `visibility == "PRIVATE"`，严禁将私有源码推送到已有的公开或组织内部仓库。
3. **全局总控 `host_exec` 三层纵深权限收敛**：默认白名单（`policy_schema_version: 2`）收敛为安全版本控制与检索工具（`git`、`gh`、`rg`），自动迁移旧版默认配置；参数层拦截 `python -c`、`node -e`、`git -c/-C`、`gh api`、`rg --pre` 及越界路径；macOS 原生会话自动启用 `/usr/bin/sandbox-exec` 内核级写沙盒（仅允许在 `cwd` 内落盘）。
4. **干净快照提交软链逃逸拦截 (`ARCHIVE_SYMLINK_ESCAPE`)**：在 V4.1 / V3.0 / V2.1 的 `extract_git_archive()` 中新增 `audit_archive_symlinks()`，拒绝任何指向快照目录外部或绝对路径的已提交软链接，确保测试无法穿透读取主仓中被忽略的本地文件。
5. **开槽守护与 `slot_dispatch` 锁感知协同**：`slot_open` 默认拉起后台守护进程持有 `runner.lock` 后，`slot_dispatch` 自动感知文件锁并经由槽位 `ctl/requests/` 信箱无锁冲突转发请求。

## Quantitative Benchmark: V3.0 vs. V4.1.1

Reproducible via `python3 benchmarks/bench_v3_vs_v4.py --files 20000` (measured on Apple Silicon macOS, Python 3.14.4, Git 2.55.0, SQLite 3.53.4):

| Metric / Operation | 5,000 Files (V3.0) | 5,000 Files (V4.1.1) | 20,000 Files (V3.0) | 20,000 Files (V4.1.1) | Speedup (20k) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **Worktree Hash (Cold, 1 dirty file)** | `240.18 ms` | `38.01 ms` | `1,973.35 ms` | **`105.71 ms`** | **`18.7x`** |
| **Worktree Hash (Warm index cache)** | `240.18 ms` | `17.62 ms` | `1,973.35 ms` | **`38.42 ms`** | **`51.4x`** |
| **Idle File-Watch Tick Overhead** | `60.56 ms` / `0.2s` | **`0.00 ms`** (`0%` CPU) | `210.52 ms` / `0.2s` | **`0.00 ms`** (`0%` CPU) | **Eliminated** |
| **AST Blast-Radius Sync (1-file edit)** | `71.00 ms` (full) | **`34.35 ms`** (`reparsed=1`) | `342.96 ms` (full) | **`121.17 ms`** (`reparsed=1`) | **`2.8x`** |
| **FTS5 `BM25` Symbol Search** | N/A | **`0.92 ms`** | N/A | **`1.35 ms`** | **New** |
| **FTS5 `trigram` Substring Search** | N/A | **`0.18 ms`** | N/A | **`0.15 ms`** | **New** |
| **Control Bus `ping` Roundtrip** | `~320 ms` floor | **`55.14 ms`** | `~530 ms` floor | **`57.49 ms`** | **`~9.2x`** |

## Core Architecture References

- **Event-Driven IPC**: [Python `select.kqueue`](https://docs.python.org/3/library/select.html) (`O_EVTONLY` kernel vnode notifications)
- **Code Intelligence & Rules**: [SQLite FTS5](https://sqlite.org/fts5.html) (`BM25` + `trigram`), [Google Antigravity Features](https://antigravity.google/docs/features/), and [Google Antigravity Rules](https://antigravity.google/docs/rules/)
- **Merge Preflight & Review Gate**: [Git `merge-tree`](https://git-scm.com/docs/git-merge-tree), [Google Antigravity Review Changes](https://antigravity.google/docs/review-changes/), and [MDN `showSaveFilePicker`](https://developer.mozilla.org/en-US/docs/Web/API/Window/showSaveFilePicker)

## Verification Suite

```bash
python3 -W error -m unittest discover -s tests -v
python3 benchmarks/bench_v3_vs_v4.py --files 5000
```
