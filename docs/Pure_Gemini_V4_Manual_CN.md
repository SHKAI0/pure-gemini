# Pure-Gemini V4.3 完整中文使用手册（MCP + 同步 CLI + 文件信箱 | macOS · Windows · Linux）

本手册对应 **`pure_gemini_mcp.py`**（原生 MCP 服务）、**`pure_gemini_v4.py`**（槽位引擎与同步 CLI）、**`pure_gemini_supervisor.py`**（全局总控守护进程）及核心库 **`ag_v4_lib/`**。

> 注：仓库内的 V2.1 (`pure_gemini_runner.py`) 与 V3.0 (`pure_gemini_v3.py`) 已冻结为纯历史性能基准对比，所有安装脚本默认**仅部署轻量 V4.3 单核引擎**。

---

## 一、环境要求

- **操作系统**：macOS（`kqueue` 零空转 + LaunchAgent + Seatbelt）、Windows 10/11（原生 `msvcrt` 虚拟高偏移文件锁 + `pythonw.exe` 无窗自启）、Linux / WSL2。
- **Python**：`>= 3.9`（100% 标准库，零外部 PyPI 强制依赖；若环境装有 `tree_sitter_languages` 可自动启用符号增强）。
- **Git**：`>= 2.38`（支持 `git merge-tree --write-tree` 内存三方冲突预检）。
- **可选工具**：
  - `docker` 或 `podman`：用于开启槽位级 `isolation="docker"` 无网容器隔离跑不可信仓库测试。
  - `gh`（GitHub CLI）、`node`、Chrome / Edge / Chromium（用于 `probe_ui` 真实截图与 DOM 捕获）。

---

## 二、安装与接入（按客户端形态选择）

### 1. 部署到本地环境

```bash
# 方式 A（macOS 推荐）：同步 V4.3 单核引擎 + MCP 服务，并注册开机自启 LaunchAgent
bash scripts/install_autonomy.sh
# 高安全收敛策略（禁用 host_exec 与自定义动态测试配方）：
bash scripts/install_autonomy.sh --policy standard

# 方式 A-Win（Windows 10/11 原生）：管理员自动注册计划任务，普通窗口自动写入当前用户 HKCU\...\Run 自启
powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1
# 卸载自启服务（保留工作区文件）：
powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1 -Uninstall

# 方式 B：仅安装命令行包（不后台常驻，MCP 或 call CLI 按需直跑即可！）
pip install -e .
```

### 2. 接入主流 MCP 客户端（Claude Code / Cursor / Antigravity / Windsurf — 最推荐）

无需记忆任何 JSON 文件路径，直接在客户端 MCP 配置中加入：

```json
{
  "mcpServers": {
    "pure-gemini": {
      "command": "python3",
      "args": ["/Users/<你的用户名>/pure_gemini_mcp.py"]
    }
  }
}
```
- **Windows 配置注意**：MCP 走标准输入输出管道（`stdio`），`command` 请填控制台版 `"python"`（不要填 `pythonw.exe`），`args` 填 `["C:\\Users\\<你的用户名>\\pure_gemini_mcp.py"]`；若已执行 `pip install -e .`，三端均可直接填 `"command": "pure-gemini-mcp", "args": []`。
- **零锁冲突设计**：无论后台是否运行着常驻 `Supervisor` 或 `V4Runner` 守护进程，`pure_gemini_mcp.py` 都会通过 `HarnessBridge` 自动感知文件锁——后台在线时走防篡改私有回执通道，后台未启动时自动进程内按需执行。
- **持久守护进程**：按需模式默认使用 `spawn_daemon=false`。显式请求 `spawn_daemon=true` 时必须已有后台 Supervisor，否则返回 `BACKGROUND_SUPERVISOR_REQUIRED`；可先启动 `pure-gemini-supervisor watch`，或继续按需模式。

### 3. 接入终端型 Agent（一步同步 CLI `call` 模式）

如果使用的 Agent 擅长直接调终端命令但未挂载 MCP，可直接同步执行任意动作（退出码与动作结果严格一致）：

```bash
# 1. 开辟隔离工作树槽位（如需无网容器隔离，加上 "isolation":"docker","container_image":"python:3.12-slim"）
python3 ~/pure_gemini_supervisor.py call --action slot_open \
  --payload '{"main_repo":"/path/to/my-repo","branch":"feat/login","slot":"login","verify":"pytest -q"}'

# 2. 自动根据 AST 波及图筛选并只跑受当前修改影响的单元测试
python3 ~/pure_gemini_v4.py call --slot login --action test_impact

# 3. 混合检索代码符号 / 跑前端无头截图探针 / 跑全量验证
python3 ~/pure_gemini_v4.py call --slot login --action search_code --payload '{"query":"VerifyToken"}'
python3 ~/pure_gemini_v4.py call --slot login --action probe_ui --payload '{"target":"web/index.html"}'
python3 ~/pure_gemini_v4.py call --slot login --action verify

# 4. 通过批注门禁与 git archive 纯净快照复验后正式提交
python3 ~/pure_gemini_v4.py call --slot login --action checkpoint --payload '{"msg":"feat(auth): add login flow"}'
```

### 4. 接入受限文件夹客户端（Gemini Desktop Connected Folders）

1. 在客户端 **Connected Folders** 中仅挂载 `~/ag-workspaces`（主仓库与 `~/ag-runner-state` 不挂载）。
2. 导入 `skills/pure-gemini-v4/SKILL.md`，Agent 会自动通过 `ctl/requests/req_<id>.json` 与后台守护进程交互。

---

## 三、核心 MCP 工具速查表（共 19 个原子工具）

| MCP 工具名 | 核心用途 |
| :--- | :--- |
| `pg_supervisor_ping` | 检查本机 `gh` 登录态、无头浏览器、Docker/Podman 容器运行时与 Seatbelt 状态 |
| `pg_slot_open` / `pg_slot_list` / `pg_slot_close` | 创建/复用隔离 Git worktree 槽位（支持 `isolation="host"\|"docker"`）、列出或停止后台槽位守护进程 |
| `pg_slot_status` | 一步读取槽位分支、脏文件、验证状态、记忆规则与未销账代码批注 |
| `pg_test_impact` | 沿 `ImportedBy` 链筛选测试并分批全部执行；支持 `dry_run=true` 与 `sub_id`，覆盖不足则回退全量验证 |
| `pg_verify` / `pg_test_target` | 执行注册的 `full`/`quick` 验证配方或指定测试文件 |
| `pg_search_code` / `pg_code_graph` | 双 FTS5 混合代码检索；重建 Python / TS 桶重导出 / Go / Rust 双向依赖图 |
| `pg_diagnose` / `pg_probe_ui` | 静态语法/类型检查；HTML/JS 校验 + 无头浏览器视口截图与运行时异常捕获 |
| `pg_memory` | 跨槽位写入 (`remember`) 或召回 (`recall`) 仓库踩坑经验库 `knowledge.db` |
| `pg_sub_worktree` | 子工作树创建、`git merge-tree` 零污染冲突预检、合并与清理 |
| `pg_review` / `pg_epoch` | 渲染 `REVIEW_DIFF.html`、导出盲审包 `DIFF_BUNDLE.md`、销账批注；标记或备份回滚工作树 |
| `pg_checkpoint` | 核验批注门禁 + 纯净 `git archive` 快照（支持无网 Docker 容器）复验通过后提交，失败自动退回 `HEAD` |
| `pg_github` / `pg_host_exec` | 受防公开泄露护栏保护的 GitHub 私有建仓/推送/PR，以及可信开发命令直跑 |

---

## 四、安全模型与隔离等级选择（V4.3 重要边界）

请根据目标代码库的可信程度选择对应组合（详见 **[SECURITY.md](../SECURITY.md)**）：

| 场景 | 推荐配置 | 实际保护边界说明 |
| :--- | :--- | :--- |
| **自有可信项目日常开发** | `isolation="host"` + `policy="turbo"`（默认） | 防止 AI 误操作（防强推 `git push -f`、防私有库变公开、防改坏主分支、防未销账批注或脏文件混入提交）。注意：`host` 模式下跑测试以当前用户身份执行项目测试代码。 |
| **高敏内部仓库 / 多人协作** | `isolation="host"` + `--policy standard` | 禁用 `host_exec` 与动态配方，仅允许白名单标准测试运行器。 |
| **不可信外部仓库 / 第三方 PR** | **`isolation="docker"`**（如 `container_image="python:3.12-slim"`） | 所有 `verify`、`test_target`、`deps_cmd` 与 `checkpoint` 快照验证均在 **`--network none --cap-drop ALL --security-opt no-new-privileges`** 容器内执行，物理隔绝外网泄露与宿主机 `$HOME` 凭证目录。 |

Docker 的 `auto` 测试运行器按已配置的 pytest/unittest 配方选择，不依据宿主机安装了哪些工具。默认 `diagnose` 只做 Python AST 检查，不调用宿主机 ruff、pyright 或 tsc；需要这些工具时，在镜像内预装并配置 `diag_cmd`。每个容器阶段使用唯一名称，超时后强制移除。镜像和依赖须提前准备；Docker 隔离不覆盖所有管理动作，具体边界以 [SECURITY.md](../SECURITY.md) 为准。

## 五、受影响测试的使用与回退

```bash
# 先查看子工作树的影响范围，不执行测试
pure-gemini-v4 call --slot login --action test_impact \
  --payload '{"sub_id":"auth-tests","dry_run":true}'

# 在同一子工作树中执行受影响测试，必要时回退 full 配方
pure-gemini-v4 call --slot login --action test_impact \
  --payload '{"sub_id":"auth-tests"}'
```

- 所有改动输入参与分析，全部受影响测试以每批最多 25 个目标执行；不会只取前 50 个改动文件或前 25 个测试。直接调用 `test_target` 超过 25 个目标会明确拒绝。
- 删除、重命名旧路径、未索引输入、解析错误或没有找到受影响测试时，执行已配置的 `full` 配方；`dry_run` 对应返回 `FULL_VERIFY_REQUIRED`。没有改动时返回 `NO_CHANGED_FILES`。
- Go 建立同包文件依赖边，并按包运行测试；Rust 解析分组 `use`。静态依赖图无法证明覆盖所有运行时依赖，提交仍须通过完整快照验证。

## 六、桥接边界与发布验证

后台回执来自私有状态目录，并核对请求 ID、动作及 payload 哈希；MCP 资源读取校验路径、拒绝软链接/目录联接和非普通文件，使用平台支持的 no-follow 打开，文件正文最多返回 1 MiB，超出时明确标注截断。

本次在 Python 3.9.6 与 3.14.4 上各运行 76 项测试，结果均为 `OK (skipped=4)`，含新增 13 项发布回归用例。4 项真实容器测试需在 Linux CI 启用，本机未执行；远端 CI、安装与发布状态见独立交付记录。MCP 的非法 ID、空 batch 等协议角落行为仍待后续处理，本版不宣称完整协议标准认证。详见 [V4.3.0 发布说明](./RELEASE_NOTES_v4.3.0.md)。
