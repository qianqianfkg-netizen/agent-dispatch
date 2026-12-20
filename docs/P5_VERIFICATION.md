# P5 验证：共享后台、跨宿主接管、写入排队与成本统计

日期：2026-12-20 · 状态：**P5 实现完成，调度器/本地 MCP 层验证通过；桌面宿主真实跨宿主接管待实机验收（P5 暂不标通过）**

> 已按决定放弃全部 DSH 支持，执行器**仅支持 Pi**。传入非 Pi 执行器（如 `executor="dsh"`）会明确返回 `failed` 并说明「不支持的执行器 … 仅支持 pi … 不会静默改用 pi」，不会启动任何 Pi 进程、不会拷贝隔离副本。

## 一、交付内容

- **共享调度器进程（daemon）**：`src/agent_dispatch/daemon.py` 按状态目录维护一个 Unix socket 调度器；`mcp_server.py` 变为薄代理。任务、Pi 进程、待答问题与审查状态不再随某个宿主 MCP 进程退出而丢失；任意数量 MCP 进程按任务号查询、回答、取消同一任务时共享同一状态与锁。无活跃执行器且空闲时 daemon 自动退出（MCP 退出时请求 idle 关闭；仍有等待回答的 B 时保留）。
- **仅 Pi 执行器**：`executor` 默认且只能是 `pi`；校验顺序为先执行器、再项目目录、最后才做 `_preflight` 建隔离副本，非法执行器或不存在目录不会触发无谓拷贝。DSH 相关配置字段、执行器类、模拟脚本与实测证据均已移除。
- **跨宿主接管与单写者**：共享 daemon 串行处理回复/取消，同一待答问题只接受一次有效回答；接管仅按任务号操作，不会另起 B。仓库写入锁继续按 Git 根目录排他，第二个写任务暂停 `repo_locked`，`progress.classification=queued`，任务摘要持久化，MCP 重启后可按任务号查询。返工（`_start_rework`）只有在真正拿到写入锁并启动执行器之后才清空 `pending_manifest` 与递增 `rework_rounds`；命中 `repo_locked` 时保留原指纹与轮次。
- **统计**：统计逻辑独立到 `src/agent_dispatch/stats.py`（`new_role_stats/init_stats/ensure_stats/normalize_usage/refresh_role_stats/add_role_usage/mark_role_usage_unknown/add_role_duration/mark_actual_start/record_model_wait/record_switch_stats/finalize_run_stats/strip_internal_stats`），`scheduler.py` 改为导入并委托调用。任务 `stats` 记录接单时间、实际启动时间、完成时间，以及接单到启动、模型等待、切换、开发、复审、总耗时；分别记录 `A/B1/B2` 的 Token（input/output/total/cacheRead/cacheWrite）与可获得费用，附 `tokens_status/cost_status`。拿不到的指标保持 `null` / `unknown`，不按 0 计：
  - `cacheRead` / `cacheWrite` 缺失时保持 `null`，仅当该角色全部已见样本都明确给出数值时才累计为整数；
  - Pi 助手 `message_end` 缺少 `usage` 时调用 `mark_role_usage_unknown`（B1 见 `scheduler.py`，B2 见 `p3_scheduler.py:_run_review_pi`），整角色标为未知；例如切换前 Provider 缺 usage、切换后有 30 token 时，B1 `tokens_status="unknown"` 且 `tokens=null`；
  - Pi 的 `prompt_sent_monotonic` 在握手完成后、真正 `rpc.send(prompt)` 前一刻记录，避免把 `_wait_for_pi_session` 算进 `model_wait_sec`；
  - 取消/中止任务在 `_stop_task_locked` 与 `_watch_loop` 清理分支都调用 `_finalize_run_stats`，仍记录 `development_sec` 与 `B1.duration_sec`；
  - `_run_review_pi` 在 `session_invalid` 早退时也返回 `duration_sec` 与 `usage_samples: []`。
- **最终简报**：`p3_scheduler.py:_finalize` 的 `final_brief.review.rounds` 只统计真实审查轮次（`round > 0`），跳过审查（无代码改动）为 `0` 而非 `1`；`final_brief` 增加 `executor`、`switch_trail` 与 `stats.durations` 摘要。

## 二、自动化测试

命令：`python3.12 tests/test_p5_scheduler.py` → **9/9 通过**（P2 4/4、P3 证据 8/8、P3 调度器 33/33、P4 44/44 全部回归通过，合计 **98/98**）。

| 用例 | 验证内容 |
|---|---|
| `test_cache_fields_missing_stay_none_and_known_when_all_samples_have_them` | `stats.py` 单元：缺失 `cacheRead`/`cacheWrite` 保持 `None`（非 0）；仅全部样本都给数值时才累计；`mark_role_usage_unknown` 使整角色未知 |
| `test_dsh_executor_is_rejected_without_starting_pi` | 传 `executor="dsh"` 明确返回 `failed`、错误说明仅支持 `pi` 且不静默改用，零 Pi 启动、零隔离副本拷贝 |
| `test_cross_host_takeover_answers_question_single_executor` | 一个 MCP 进程退出后另一个按任务号接管回答原问题，B 只启动一次、prompt 只下发一次 |
| `test_concurrent_takeover_replies_deliver_only_one_answer` | 两个 MCP 进程并发回答，仅一个回答生效，B 不重复启动 |
| `test_queued_second_writer_survives_mcp_restart_and_reports_progress` | 第二个写任务 `repo_locked` 排队且 `progress=queued`，MCP 重启后仍可查询，写入者仍只有一个 |
| `test_stats_unknown_are_none_not_zero_without_usage` | 无 usage 时三角色 Token/费用均为 `null`/`unknown`（非 0），耗时仍记录 |
| `test_missing_cache_fields_stay_none_not_zero` | 端到端：B1 缺 cache 字段为 `null`；B2 给了 `cacheRead` 但缺 `cacheWrite` 时后者仍为 `null` |
| `test_stats_switch_missing_usage_marks_role_unknown` | 切换前 Provider 缺 usage、切换后有 30 token 时，B1 `tokens_status="unknown"` 且 `tokens=None`；B2 统计正确 |
| `test_cancel_running_task_records_development_duration` | 取消运行中任务仍记录 `development_sec` 与 `B1.duration_sec`，写入锁释放 |

## 三、未完成 / 待实机验收项（不标通过）

1. **真实跨宿主接管**：已在两个独立 MCP 进程间验证按任务号接管回答/取消/排队；尚未用 AGY 桌面与 ChatGPT 桌面真实会话各跑一遍。
2. **桌面宿主两条链路**：ChatGPT 桌面端与 Antigravity 桌面端的 MCP 配置安装/重启/批准与实际派活，需后续按上线步骤实机验证。
3. **Agent Island 本地通知**与真实 Pi 工具级审批拦截仍待后续。
