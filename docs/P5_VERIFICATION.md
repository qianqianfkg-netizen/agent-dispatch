# P5 验证：DSH、跨宿主接管、写入互斥与统计

日期：2026-12-20 · 状态：**P5 实现完成，调度器/本地 MCP 层验证通过；桌面宿主两链路与真实跨宿主接管待实机验收（P5 暂不标通过）**

## 一、交付内容

- **共享调度器进程（daemon）**：`src/agent_dispatch/daemon.py` 按状态目录维护一个 Unix socket 调度器；`mcp_server.py` 变为薄代理。任务、Pi/DSH 进程、待答问题与审查状态不再随某个宿主 MCP 进程退出而丢失；任意数量 MCP 进程按任务号查询、回答、取消同一任务时共享同一状态与锁。无活跃执行器且空闲时 daemon 自动退出（MCP 退出时请求 idle 关闭；仍有等待回答的 B 时保留）。
- **DSH 执行器**：`executor="dsh"` 使用 DSH headless `--profile headless --json`，每次通过 `--patch` 临时覆盖 `agent-default-model` 的 `provider/model`（默认 `deepseek-official` / `deepseek-flash`），使用 `--permission-mode workspace-write --approval-policy never`，在隔离工作副本 cwd 运行。解析 `session/status/text/thinking/tool_call/tool_result/final/error` 事件；支持 `--session-id` 原会话返工续接；任务结束仍走隔离范围/快验/独立只读 B2 审查（DSH 任务的 B2 使用配置的 Pi 只读审查路由 `review_provider/review_model`）。
- **不静默降级**：DSH 不支持的模型、`provider` 覆盖、`provider_order`、Pi 扩展参数（如 bugfix `--skill`）在启动前返回明确 `failed` 错误；DSH headless 不支持实时交互提问/审批（无回答/批准通道），遇到 `ask_user_question` 或审批拒绝/错误事件时明确失败并保留错误原因，不切换 Pi/其他模型。DSH 未接入账号池，不声称共享 Pi 额度。
- **跨宿主接管与单写者**：共享 daemon 串行处理回复/取消，同一待答问题只接受一次有效回答；接管仅按任务号操作，不会另起 B。仓库写入锁继续按 Git 根目录排他，第二个写任务暂停 `repo_locked`，`progress.classification=queued`，任务摘要持久化，MCP 重启后可按任务号查询。
- **统计**：任务 `stats` 记录接单时间、实际启动时间、完成时间，以及接单到启动、模型等待、切换、开发、复审、总耗时；分别记录 `A/B1/B2` 的 Token（input/output/total/cacheRead/cacheWrite）与可获得费用，附 `tokens_status/cost_status`。拿不到的指标保持 `null` / `unknown`，不按 0 计（A 的 Token/费用始终未知；DSH 费用未知；Pi 仅在事件提供 usage/cost 时记为已知）。

## 二、自动化测试

命令：`python3.12 tests/test_p5_scheduler.py` → **9/9 通过**（P2 4/4、P3 证据 8/8、P3 调度器 33/33、P4 43/43 全部回归通过，合计 **97/97**）。

| 用例 | 验证内容 |
|---|---|
| `test_dsh_executor_write_review_and_stats` | DSH B1 写隔离副本并完成快验/只读 B2；`--patch` 模型与权限/审批参数正确；B1 未改用 Pi；统计 B1/B2 Token、费用、耗时与 A 未知占位正确 |
| `test_dsh_rework_resumes_same_session_without_pi_fallback` | B2 要求返工后 DSH 第二次调用携带同一 `--session-id`，B1 始终 DSH |
| `test_dsh_unsupported_model_and_options_explicit_no_silent_fallback` | 不支持的模型/provider/provider_order 与 bugfix `--skill` 明确失败，零 DSH/Pi 启动，不静默降级 |
| `test_dsh_question_and_approval_are_explicitly_unsupported` | DSH 提问工具与审批拒绝事件明确失败，不自动切换渠道；无 final 的进程异常退出明确失败 |
| `test_cross_host_takeover_answers_question_single_executor` | 一个 MCP 进程退出后另一个按任务号接管回答原问题，B 只启动一次、prompt 只下发一次 |
| `test_concurrent_takeover_replies_deliver_only_one_answer` | 两个 MCP 进程并发回答，仅一个回答生效，B 不重复启动 |
| `test_queued_second_writer_survives_mcp_restart_and_reports_progress` | 第二个写任务 `repo_locked` 排队且 `progress=queued`，MCP 重启后仍可查询，写入者仍只有一个 |
| `test_stats_unknown_are_none_not_zero_without_usage` | 无 usage 时三角色 Token/费用均为 `null`/`unknown`（非 0），耗时仍记录 |
| `test_stats_switch_and_pi_usage_cost` | Provider 切换耗时与次数、Pi usage/cost 累计正确 |

## 三、真实 DSH 实测证据

- 直接 headless（真实 `dsh 0.3.0-rc.4`，模型 patch `deepseek-official/deepseek-flash`）：`docs/p5/live-dsh-probe.jsonl`，返回 `ADP5_DSH_OK`，`final reason=completed`，usage `inputTokens=7698/outputTokens=135/totalTokens=7833`。
- 经共享 daemon + MCP 调度器真实 DSH 任务：`docs/p5/live-dsh-task.json`（任务 `p2-241a56ab`，`executor=dsh`，session `session-497c59f9-bc5c-49fa-8395-c4edf6a9dd63`，返回 `ADP5_DSH_LIVE_OK`，B1 Token 已知/费用未知，A/B2 未知，耗时字段已填）。
- 真实原会话恢复：`docs/p5/live-dsh-resume.jsonl`（同一 session 第二轮 `turn=2`，正确返回 `ADP5_DSH_OK`）。
- 全程未改 DSH 全局配置、未改宿主权限，仅使用临时 `--patch` 覆盖与隔离目录。

## 四、未完成 / 待实机验收项（不标通过）

1. **两个桌面宿主 → DSH 实际调用**：ChatGPT 桌面端与 Antigravity 桌面端尚未本轮重新安装 MCP 配置并各做一次真实 DSH 派活/审批（P0 已证明两宿主经 MCP 可派给 Pi；本轮验证了调度器与 MCP 代理，桌面端需后续按上线步骤安装/重启/批准）。
2. **真实跨宿主接管**：已在两个独立 MCP 进程间验证按任务号接管回答/取消/排队；尚未用 AGY 桌面与 ChatGPT 桌面真实会话各跑一遍。
3. **真实 DSH 交互/审批**：DSH headless 文档明确无实时交互/审批通道；本轮用 fake DSH 覆盖明确失败路径，未触发真实模型工具审批场景。
4. **Agent Island 本地通知**与真实 Pi 工具级审批拦截仍待后续。
