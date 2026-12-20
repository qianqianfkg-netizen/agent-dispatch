# P5 验证：共享后台、跨宿主接管、写入排队与成本统计

日期：2026-12-20 · 状态：**P5 实现完成，调度器/本地 MCP 层验证通过；桌面宿主真实跨宿主接管待实机验收（P5 暂不标通过）**

> 已按决定放弃全部 DSH 支持，执行器**仅支持 Pi**。传入非 Pi 执行器（如 `executor="dsh"`）会明确返回 `failed` 并说明「不支持的执行器 … 仅支持 pi … 不会静默改用 pi」，不会启动任何 Pi 进程、不会拷贝隔离副本。

## 一、交付内容

- **共享调度器进程（daemon）**：`src/agent_dispatch/daemon.py` 按状态目录维护一个 Unix socket 调度器；`mcp_server.py` 变为薄代理。任务、Pi 进程、待答问题与审查状态不再随某个宿主 MCP 进程退出而丢失；任意数量 MCP 进程按任务号查询、回答、取消同一任务时共享同一状态与锁。无活跃执行器且空闲时 daemon 自动退出（MCP 退出时请求 idle 关闭；仍有等待回答的 B 时保留）。
- **仅 Pi 执行器**：`executor` 默认且只能是 `pi`；校验顺序为先执行器、再项目目录，最后才做 `_preflight` 建隔离副本，非法执行器或不存在目录不会触发无谓拷贝。DSH 相关配置字段、执行器类、模拟脚本与实测证据均已移除。
- **真排队与自动出队**：`dispatch` 在 `_preflight` 拷贝隔离副本/基线**之前**先尝试获取仓库写入锁；命中同仓库占用（`repo_locked`）时保存为排队态（`status=blocked_needs_decision`、`decision.reason=repo_locked`、`progress.classification=queued`，并持久化 `queued_at`、`queued_lock_root`、`queued_args`），获锁前不复制隔离副本与基线。持锁任务完成/失败/取消（或暂停释放锁）后，后台 watcher 触发同 `queued_lock_root` 的 FIFO（`queued_at` 升序）自动出队：重新取锁 → 基于最新仓库执行 `_preflight` → 解析 Provider → 启动 Pi。被取消的排队任务跳过；锁被其他任务接走时保持排队不重复启动，队列不死锁。
- **后台主动推进**：`_watch_loop` 在 B1 已 `settled` 或 `process_exited` 时通过后台驱动线程安全推进结算、写回、审查、释放锁并触发队列出队，派发方离线不调 `wait`/`get` 也能推进。
- **单控制方与接管**：MCP 进程默认生成唯一 `controller`（可用 `--controller` / 工具参数 `controller` 显式覆盖），daemon 连接缺省也生成唯一 controller。任务持久化 `controller`（初始为派发方）与 `controller_history`。`get`/`wait` 任意宿主只读允许；非当前 controller 直接 `reply`/`cancel` 明确拒绝（`rejected: true` + 「任务控制权归属于 <owner>，请先 takeover 接管」，MCP 侧 `isError: true`）。新增 `takeover` action，并允许 `reply`/`cancel` 传 `takeover: true`；显式接管只切换控制方并记入历史，不另起 Pi、不重发原 prompt。接管后原宿主再 `reply`/`cancel` 被明确拒绝。
- **并发 `reply` 明确拒绝**：同一任务的并发回答先到者生效并推进状态；后到者（任务已离开 `waiting_question`/`blocked_needs_decision` 或问题已答复）返回 `rejected: true` 的明确错误（`status 不可回答`），不再静默返回普通成功快照。
- **统计**：统计逻辑独立到 `src/agent_dispatch/stats.py`（`new_role_stats/init_stats/ensure_stats/normalize_usage/refresh_role_stats/add_role_usage/mark_role_usage_unknown/add_role_duration/mark_actual_start/record_model_wait/record_switch_stats/finalize_run_stats/strip_internal_stats`），`scheduler.py` 改为导入并委托调用。任务 `stats` 记录接单时间、实际启动时间、完成时间，以及接单到启动、模型等待、切换、开发、复审、总耗时；分别记录 `A/B1/B2` 的 Token（input/output/total/cacheRead/cacheWrite）与可获得费用，附 `tokens_status/cost_status`。拿不到的指标保持 `null` / `unknown`，不按 0 计：
  - `cacheRead` / `cacheWrite` 缺失时保持 `null`，仅当该角色全部已见样本都明确给出数值时才累计为整数；
  - Pi 助手 `message_end` 缺少 `usage` 时调用 `mark_role_usage_unknown`（B1 见 `scheduler.py`，B2 见 `p3_scheduler.py:_run_review_pi`），整角色标为未知；例如切换前 Provider 缺 usage、切换后有 30 token 时，B1 `tokens_status="unknown"` 且 `tokens=null`；
  - Pi 的 `prompt_sent_monotonic` 在握手完成后、真正 `rpc.send(prompt)` 前一刻记录，避免把 `_wait_for_pi_session` 算进 `model_wait_sec`；
  - 取消/中止任务在 `_stop_task_locked` 与 `_watch_loop` 清理分支都调用 `_finalize_run_stats`，仍记录 `development_sec` 与 `B1.duration_sec`；
  - `_run_review_pi` 在 `session_invalid` 早退时也返回 `duration_sec` 与 `usage_samples: []`。
- **最终简报**：`p3_scheduler.py:_finalize` 的 `final_brief.review.rounds` 只统计真实审查轮次（`round > 0`），跳过审查（无代码改动）为 `0` 而非 `1`；`final_brief` 增加 `executor`、`switch_trail` 与 `stats.durations` 摘要。

## 二、自动化测试

命令：`python3.12 tests/test_p5_scheduler.py` → **17/17 通过**（P2 4/4、P3 证据 8/8、P3 调度器 33/33、P4 44/44 全部回归通过，合计 **106/106**）。

| 用例 | 验证内容 |
|---|---|
| `test_cache_fields_missing_stay_none_and_known_when_all_samples_have_them` | `stats.py` 单元：缺失 `cacheRead`/`cacheWrite` 保持 `None`（非 0）；仅全部样本都给数值时才累计；`mark_role_usage_unknown` 使整角色未知 |
| `test_dsh_executor_is_rejected_without_starting_pi` | 传 `executor="dsh"` 明确返回 `failed`、错误说明仅支持 `pi` 且不静默改用，零 Pi 启动、零隔离副本拷贝 |
| `test_cross_host_takeover_answers_question_single_executor` | 一个 MCP 进程退出后另一个按任务号 `takeover` 接管回答原问题，B 只启动一次、prompt 只下发一次 |
| `test_single_controller_takeover_rejects_other_host` | 宿主 A 派发后宿主 B 直接 `reply`/`cancel` 被明确拒绝；B 显式 `takeover` 后回答完成且 B1 只启动一次；接管后 A 再 `reply`/`cancel` 被明确拒绝 |
| `test_reply_and_cancel_accept_explicit_takeover_flag` | `reply`/`cancel` 传 `takeover: true` 可接管并生效，`controller_history` 记录 `takeover_reply`/`takeover_cancel` |
| `test_concurrent_takeover_replies_deliver_only_one_answer` | 两个 MCP 进程并发回答，明确断言恰 1 个成功、1 个 `rejected` 且错误为「不可回答」，B 不重复启动 |
| `test_queued_second_writer_survives_mcp_restart_and_reports_progress` | 第二个写任务 `repo_locked` 排队且 `progress=queued`、持久化 `queued_at`/`queued_lock_root`/`queued_args`，不提前拷贝隔离副本；MCP 重启后仍可查询；非控制方取消被拒绝 |
| `test_queued_writer_auto_dequeues_after_holder_completes_with_latest_repo` | T1 持锁时 T2 排队且只启动 1 个 Pi；派发方离线不调 `wait`/`get`，后台 watcher 推进 T1 完成并释放锁后自动 FIFO 出队 T2；T2 基于 T1 落盘后的最新仓库建基线（`t1.txt` 不算 T2 改动）并完成 |
| `test_queued_writer_auto_dequeues_after_holder_cancel` | T1 取消释放锁后排队 T2 自动出队并在新基线完成写入 |
| `test_stats_unknown_are_none_not_zero_without_usage` | 无 usage 时三角色 Token/费用均为 `null`/`unknown`（非 0），耗时仍记录 |
| `test_missing_cache_fields_stay_none_not_zero` | 端到端：B1 缺 cache 字段为 `null`；B2 给了 `cacheRead` 但缺 `cacheWrite` 时后者仍为 `null` |
| `test_stats_switch_missing_usage_marks_role_unknown` | 切换前 Provider 缺 usage、切换后有 30 token 时，B1 `tokens_status="unknown"` 且 `tokens=None`；B2 统计正确 |
| `test_cancel_running_task_records_development_duration` | 取消运行中任务仍记录 `development_sec` 与 `B1.duration_sec`，写入锁释放 |
| `test_daemon_auto_reconnects_after_idle_exit` | daemon 空闲退出后新请求自动拉起并保留任务状态 |
| `test_host_a_exit_does_not_stop_shared_daemon_for_host_b` | 宿主 A 退出不关闭共享 daemon；宿主 B 经 takeover 后可继续接管 |
| `test_same_state_dir_different_config_is_rejected` | 同 state_dir 不同配置明确拒绝，不静默复用 |
| `test_task_a_long_verify_does_not_block_task_b_get` | 长耗时快验期间其他任务 `get` 与 `cancel`（先 takeover）不被阻塞 |

## 三、未完成 / 待实机验收项（不标通过）

1. **真实跨宿主接管**：已在两个独立 MCP 进程间验证按任务号查询、拒绝非控制方、`takeover` 接管回答/取消、排队与并发拒绝；尚未用 AGY 桌面与 ChatGPT 桌面真实会话各跑一遍。
2. **桌面宿主两条链路**：ChatGPT 桌面端与 Antigravity 桌面端的 MCP 配置安装/重启/批准与实际派活，需后续按上线步骤实机验证。
3. **Agent Island 本地通知**与真实 Pi 工具级审批拦截仍待后续。
