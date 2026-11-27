# Gemini 原生命令与本地后台

Pure-Gemini 的日常入口仍是 Gemini App。原生助手负责安装、自检、更新和恢复。原生文件工具编辑授权工作树；短命令在实际可用时使用 Gemini 自带 Shell；开发服务器、专用浏览器和受保护检查点由已安装后台承担。

## 已验证的边界

2026-11-25，在 Gemini App 1.147.6.1557、Carbon、Tasks 和已授权的独立工作目录中，原生 Shell 成功执行文件夹客户端。1、5、15 秒后台探针各运行三次；失败、等待超时、客户端中断后的同 ID 续查，以及后台离线均得到预期结果。测试中后台没有重复执行。

长于约 10 秒的原生命令在该宿主中转入原生进程跟踪，再取得同一进程的结果。这不是保证任意长任务都能在一次同步工具返回中完成，也不保证模型会话永不中断。测试使用原生 Shell 启动固定探针脚本，客户端终止测试不等于所有 Gemini UI 中断场景已覆盖。

同机原生 Shell 可以运行 Python、小型单测及子进程；本机 loopback listen 被拒绝。其他版本、模型、账户和依赖工具链需要单独自检，不能仅凭版本号推定能力。

本轮精确候选的单文件与三文件改码闭环通过，但浏览器请求在 Gemini 文件写入工具处收到 `POLICY_DECISION_DENY`，未到达后台。宿主策略仍可能限制个别动作；没有通过换通道绕过拒绝，也不承诺所有本地能力在每次会话中都可用。

## 文件夹客户端

安装器从可信应用包复制独立标准库脚本到：

`~/ag-workspaces/_supervisor/ctl/bin/pure_gemini_client.py`

它不导入后台模块，不访问 `~/ag-runner-state`，也不会在后台离线时自行执行任务。Darwin 通过内核的整路径 no-symlink 标志直接打开已授权的 ctl，避免请求读取 `/Users` 等未授权祖先目录。缺少安全文件原语的平台不启用这条路径，原有 CLI/MCP/文件信箱仍保留。

示例为在已登记的 `demo` 槽位运行完整验证；每个新动作必须使用未使用过的 request_id：

```sh
/usr/bin/python3 -I -B ~/ag-workspaces/_supervisor/ctl/bin/pure_gemini_client.py \
  call --ctl ~/ag-workspaces/_supervisor/ctl --wait 5 <<'JSON'
{"request_id":"replace_with_unique_id","action":"slot_dispatch","slot":"demo","slot_payload":{"action":"verify","recipe_id":"full"}}
JSON
```

客户端标准输出是有界 JSON。默认等待 5 秒，最长 20 秒。`completed` 表示该请求已返回终态；`backend_exit` 为 0 才是请求成功。对于 `project_task start`，请求成功仅表示启动被接受；任务是否结束必须查看 task_state、task_completed 和 exit_code，或按 run_id 等待。

`result_unconfirmed` 表示还未确认结果，可能仍在执行。使用原 ID 继续等待：

```sh
/usr/bin/python3 -I -B ~/ag-workspaces/_supervisor/ctl/bin/pure_gemini_client.py \
  wait --ctl ~/ag-workspaces/_supervisor/ctl \
  --request-id replace_with_unique_id --action slot_dispatch --wait 5
```

`status` 使用相同参数但不加 `--wait`，只读取一次。客户端退出码：0 为已确认的请求成功，1 为后台失败或协议错误，2 为参数错误，3 为结果未确认。退出码 3 不允许重新投递；发布后发生读取错误也必须保留原 ID。取消等待不会取消后台工作。

## 防止误认旧结果

新客户端在公开 `ctl/client_intents/<id>.json` 保留不可覆盖的 ID、动作和请求哈希。它只记录提交凭据，不维护任务运行状态。公共终态回执增加 `RequestHash`；客户端核对 ID、动作和与私有账本算法一致的请求摘要后才确认结果。

凭据和公共回执都处于授权文件夹，不能用于认证调用者。后台不读取凭据授权，不根据公开 PASS 解锁检查点，继续以原有私有账本和实时验证作依据。

旧文件信箱仍能读取新回执。新客户端遇到缺少 RequestHash 的旧后台回执会明确报告协议不匹配，不能自动重发同一任务。回退到旧包后应使用对应版本的接入说明。

## 长任务与状态

`project_task` 增加 `op=wait`，要求 `name`、`run_id` 和 0–20 秒的 `wait_seconds`。公开 run_id 与停止操作使用的私有 nonce 分开。旧实例被新运行替换时返回 `TASK_RUN_CHANGED`，不会将新任务的结果冒充旧任务结果。

`TASK_STATUS.md` 保留为唯一任务摘要入口，增加采集时间、来源时间和未知状态。后台在现有循环中响应任务生命周期变化；空闲 runner 通常在下一个最长 5 秒周期刷新，supervisor 为未运行独立 runner 的已登记槽位在最长 10 秒周期刷新。同步操作占用循环时可能更久；后台离线时文件是带时间的旧快照。显式状态查询返回最新 JSON，文件写入每秒最多一次。临时执行器释放槽位所有权前会在维护许可下刷出待更新快照，最多等待剩余 1 秒；无法取得许可时保留带日期旧快照。

原生改文件后，旧的完整验证证据会变为 STALE。原生快速单测不能替代检查点的干净快照复验。

## 测量和兼容

诊断在私有状态的 `metrics/requests.jsonl` 记录请求检出、执行、阶段与回执发布时间；只存固定元数据，单文件 1 MiB，最多三份。跨进程记录进程/会话标识，进程内用单调时钟测时。平台缺少安全落盘原语时诊断降级，不影响任务执行。

真实任务对照分别记录后台耗时、请求数、可观测工具交互、总耗时和人工介入；总耗时差包含模型行为，不能全部算成信箱损耗。没有充分样本时不报告普遍加速百分比。

用户继续主动检查更新。旧 Gemini 保留兼容版本，宿主或客户端协议变化需要复验接入；后台健康与 Gemini 往返是不同证据。私有候选包仍受发行源认证、签名公证、干净机器安装和实际平台验证范围限制。
