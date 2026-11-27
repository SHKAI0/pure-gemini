# Pure-Gemini V3.0 隔离工作树与本地端口测试实战手册

## 一、核心设计定位

1. **单根目录常驻挂载**：只需在桌面端 `Connected folders` 中永久添加一次 `~/ag-workspaces`。主仓库（如 `~/projects/my-app`）与私有状态目录（`~/ag-runner-state`）全部留在外部物理隔离区。
2. **原生零延迟改码与重命名**：隔离工作树 `~/ag-workspaces/<slot>/worktree/` 直接对原生文件工具开放，读文件、跨文件多块精确编辑、全局正则搜索、`git mv` 重命名、`git rm` 删除全部直连完成。
3. **宿主机完整网络与端口权限执行单测**：终端运行的 `~/pure_gemini_v3.py` 拥有完整宿主机权限并自动注入 `/opt/homebrew/bin` 与 `~/.local/bin`，通过轻量 `ctl/` 信箱运行本地端口/Socket 单测（`test_target`）与静态诊断（`diagnose`）。
4. **AST 反向依赖波及图与干净快照门禁**：自动构建 `ctl/CODE_GRAPH.md`，支持派生独立 `sub_worktrees` 并行开发，最后通过零软链 `git archive` 干净快照复验并生成 `ctl/WALKTHROUGH.md`。

## 二、快速启动与终检

```bash
python3 ~/pure_gemini_v3.py start \
  --main-repo /path/to/your-main-repo \
  --branch feat/your-feature \
  --verify "python3 -m unittest discover -s . -q"

python3 ~/pure_gemini_v3.py check \
  --slot <slot名称> \
  --verify "python3 -m unittest discover -s . -q"
```
