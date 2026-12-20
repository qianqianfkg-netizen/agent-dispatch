# P4 报告：提问、审批与卡住反馈

日期：2026-12-20 · 状态：**P4 调度器实现与离线反向验收通过**（未调用真实模型、未改宿主权限/沙箱；Agent Island 通知集成未验证）

## 一、交付内容

- **产品选择提问**：Pi RPC `extension_ui_request`（select/input/confirm/editor）保存为 `question` 并暂停 `waiting_question`；`reply` 关联原任务通过 `extension_ui_response` 回原 Pi 会话，不重启执行器、不重发原 prompt。
- **执行审批**：高风险操作生成绑定 `approval_id/task_id/operation/scope/risk/consequence_if_denied/created_at/expires_at/status` 的待审批记录（范围扩大 `expand_scope`、付费渠道 `authorize_paid`）；未获批准不得执行；拒绝、过期或任务取消后保持安全状态，迟到批准无效；过期返回 `批准已过期`。
- **长时间无进展**：`snapshot.progress` 区分 `waiting_user`（等待提问/决策）、`long_tool`（工具运行中，安静长测试不误杀不重启）、`model_retry`（模型自动重试）、`stalled`（进程存活但静默超 `stall_after_sec`，建议停止）、`disconnected`（进程不存在）；给出已等待/静默秒数、活动工具、`can_continue/should_stop` 与最后活动说明。
- **重复相同失败**：记录工具失败历史（工具、参数摘要、错误摘要、当时变更内容指纹、尝试次数）；同一命令+错误+代码变更指纹连续两轮不变即暂停 `repeated_failure_no_progress`，返回已试办法/剩余问题/建议并中止执行器；代码有变化则指纹不同，不误判同假设。
- **仓库写入锁**：按项目路径哈希维护排他写入锁（状态目录 `locks/`），执行器运行时持有；同项目第二个任务暂停 `repo_locked` 不启动执行器；取消时先发送中止并确认执行器进程已停止，再释放写入锁。
- **切换/返工记录**：`switch_trail`、`review_history`、`rework_history` 保留本地记录，A 默认只在结果/简报查看汇总。

## 二、验收测试

命令：`python3.12 tests/test_p4_scheduler.py` → **7/7 通过**；回归：`test_p2_scheduler.py` 4/4、`test_p3_evidence.py` 8/8、`test_p3_scheduler.py` 33/33 全通过。

| 用例 | 断言要点 |
|---|---|
| `test_question_answer_returns_to_original_session` | 收到真实 RPC 交互 `waiting_question`（含标题/选项/推荐选项文本），`progress=waiting_user`；回复 `B 方案` 后原会话返回 `ANSWER:B 方案`，sessionId 不变，不新增执行器/prompt |
| `test_cancel_revokes_approval_and_late_approval_is_ignored` | 越界改动暂停生成绑定任务/操作/范围/有效期的审批；取消后 `pending_approval=None`、历史 `revoked`、写入锁释放；取消后迟到的 `allow_scope_expansion` 无效，执行器/审查零启动 |
| `test_expired_approval_is_rejected` | TTL 过期后回复批准被拒（`批准已过期`），历史 `expired`，不进入审查/执行、无 final_brief |
| `test_quiet_long_tool_not_misclassified_or_killed` | 安静长工具 1.1s 期间状态仍 `running`、`progress=long_tool`、`should_stop=false`；不误杀重启；结束后正常完成 |
| `test_model_retry_and_stalled_progress_classification` | 模型重试期间 `progress=model_retry`；静默无事件期间 `progress=stalled` 且 `should_stop=true`，随后仍可恢复完成 |
| `test_repeated_same_tool_failure_without_changes_pauses` | 持续输出但同一工具/参数/错误/内容指纹连续两轮失败 → 暂停 `repeated_failure_no_progress`，记录两次尝试、已停止执行器并释放写入锁 |
| `test_cancel_stops_executor_before_releasing_write_lock_and_blocks_second_writer` | 任务一问等待期间持有写入锁；同项目第二任务 `repo_locked` 不启动；取消后确认执行器进程已死再移除锁；迟到回复无效 |

## 三、边界与未验证项

- **Agent Island 本地通知**：本阶段未安装/调用 Agent Island 通知接口；当前仅提供本机持久化的任务/待答/审批状态与 `progress` 查询，离线时需 A 重连后查询（P5/上线阶段再接本地通知）。通知中不得放源码/密钥/原始日志。
- **Pi 内建工具审批拦截**：P4 审批仅覆盖调度器自身的受控高风险动作（扩大允许范围、付费渠道）；Pi/其扩展自身是否有可拦截的审批机制仍需按 PLAN 后续实测，缺少可靠拦截时继续只允许受限只读/写操作（B2 仅 read/grep/find/ls）。
- **真实模型**：本轮只用 fake Pi 离线验收，未重复消耗真实模型额度；此前真实 Pi 正向证据仍见 `docs/p3/live-task.json`。
- 未进入 P5（DSH 两链路、跨宿主接管、成本统计）。
