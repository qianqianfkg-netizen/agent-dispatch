# P4 报告：提问、审批与卡住反馈

日期：2026-12-20 · 状态：**P4 三次复审整改完成，待独立复审**（未调用真实模型、未改宿主权限/沙箱；Agent Island 通知集成未验证）

## 一、交付内容

- **产品选择提问**：Pi RPC `extension_ui_request`（select/input/confirm/editor）保存为 `question` 并暂停 `waiting_question`；`reply` 关联原任务通过 `extension_ui_response` 回原 Pi 会话，不重启执行器、不重发原 prompt。
- **执行审批**：高风险操作生成绑定 `approval_id/task_id/operation/scope/risk/consequence_if_denied/created_at/expires_at/status` 的待审批记录（范围扩大 `expand_scope`、付费渠道 `authorize_paid`）；未获批准不得执行；拒绝、过期或任务取消后保持安全状态，迟到批准无效；过期返回 `批准已过期`。
- **长时间无进展**：`snapshot.progress` 区分 `waiting_user`（等待提问/决策）、`long_tool`（工具运行中，安静长测试不误杀不重启）、`model_retry`（模型自动重试）、`stalled`（进程存活但静默超 `stall_after_sec`，建议停止）、`disconnected`（进程不存在）；给出已等待/静默秒数、活动工具、`can_continue/should_stop` 与最后活动说明。
- **重复相同失败**：记录工具失败历史（工具、参数摘要、错误摘要、当时变更内容指纹、尝试次数）；同一命令+错误+代码变更指纹连续两轮不变即暂停 `repeated_failure_no_progress`，返回已试办法/剩余问题/建议并中止执行器；代码有变化则指纹不同，不误判同假设。
- **仓库写入锁**：按 Git 仓库根目录（无仓库时按项目目录）哈希维护排他写入锁（状态目录 `locks/`），执行器运行时持有；同仓库根目录与子目录共用同一把锁，第二个任务暂停 `repo_locked` 不启动执行器；取消（含跨 MCP 进程取消）先发送中止并确认原执行器进程已停止，再释放写入锁；无法确认停止时保留锁并暂停，绝不释放。
- **切换/返工记录**：`switch_trail`、`review_history`、`rework_history` 保留本地记录，A 默认只在结果/简报查看汇总。

## 二、复审整改（2026-12-20）

针对 P4 复审退回的异常场景，已完成以下整改并补齐自动化测试：

1. **审批不可复用**：`expand_scope` 选项 ID 改为 `allow_scope_expansion:<approval_id>`，`authorize_paid` 改为 `authorize_paid:<provider>:<model>:<approval_id>`；校验必须精确匹配当前 `pending_approval.approval_id`，旧轮次/旧任务/过期/取消后的审批编号均被拒绝；创建新审批时旧待审批标记为 `superseded`。
2. **写入锁不可提前释放**：任务持久化 `executor_pid`；释放锁前检查进程存活（含僵尸态判断）；跨进程 `cancel` 向原执行器进程组发 `SIGTERM` 并在确认进程已退出后才删锁；无法确认停止则保留锁并返回 `executor_stop_unconfirmed`；锁键取 `git rev-parse --show-toplevel`，同一仓库根目录/子目录共享一把锁。
3. **提问期间执行器失联不丢回答、不自动完成**：执行器在 `waiting_question` 期间退出时转为 `blocked_needs_decision`（原因 `question_executor_lost`），保留原 `question`；A 的回复记录到 `question_answer` 与 `decision.answer`，不自动切换 Provider、不启动新执行器、不产生 `final_brief`；只有 A 明确 `stop_task` 才取消。
4. **越界写入前拦截**：执行器 B1 在状态目录 `work/<task>/workspace` 的隔离副本中运行（macOS 再用 `sandbox-exec` 限制可写路径仅为该副本、会话/临时/测试目录，真实项目不可写）；B1 完成后先校验范围与敏感路径，越界或敏感改动未获批准前不写回真实项目；批准后才同步落入真实项目并进入快验/审查，拒绝/停止后真实项目保持原样。
5. **重复失败与自动暂停**：失败次数按“连续同一签名”计数（中间换工具或成功后重置，A→B→A 不算连续两次）；调度器新增后台监视线程，无需 A 调用 `wait/get` 即可自动识别连续失败、停止执行器、暂停并释放锁。
6. **停止选项可用**：`repo_locked`、`repeated_failure_no_progress` 等暂停/阻塞决策的 `stop_task` 统一走停止流程，确认执行器停止后释放锁并置为 `cancelled`。

## 三、验收测试

命令：`python3.12 tests/test_p4_scheduler.py` → **43/43 通过**；回归：`test_p2_scheduler.py` 4/4、`test_p3_evidence.py` 8/8、`test_p3_scheduler.py` 33/33 全通过（合计 88/88）。

| 用例 | 断言要点 |
|---|---|
| `test_question_answer_returns_to_original_session` | 收到真实 RPC 交互 `waiting_question`（含标题/选项/推荐选项文本），`progress=waiting_user`；回复 `B 方案` 后原会话返回 `ANSWER:B 方案`，sessionId 不变，不新增执行器/prompt |
| `test_cancel_revokes_approval_and_late_approval_is_ignored` | 越界改动暂停生成绑定任务/操作/范围/有效期的审批；取消后 `pending_approval=None`、历史 `revoked`、写入锁释放；取消后迟到的 `allow_scope_expansion` 无效，执行器/审查零启动 |
| `test_expired_approval_is_rejected` | TTL 过期后回复批准被拒（`批准已过期`），历史 `expired`，不进入审查/执行、无 final_brief |
| `test_quiet_long_tool_not_misclassified_or_killed` | 安静长工具 1.1s 期间状态仍 `running`、`progress=long_tool`、`should_stop=false`；不误杀重启；结束后正常完成 |
| `test_model_retry_and_stalled_progress_classification` | 模型重试期间 `progress=model_retry`；静默无事件期间 `progress=stalled` 且 `should_stop=true`，随后仍可恢复完成 |
| `test_repeated_same_tool_failure_without_changes_pauses` | 持续输出但同一工具/参数/错误/内容指纹连续两轮失败 → 暂停 `repeated_failure_no_progress`，记录两次尝试、已停止执行器并释放写入锁 |
| `test_cancel_stops_executor_before_releasing_write_lock_and_blocks_second_writer` | 任务一问等待期间持有写入锁；同项目第二任务 `repo_locked` 不启动；取消后确认执行器进程已死再移除锁；迟到回复无效 |
| `test_old_scope_approval_id_cannot_authorize_next_round` | 同一任务第二轮越界生成新审批编号；重放第一轮选项 ID 被拒（旧审批/编号不匹配），不启动新执行器、不写回越界文件；使用新编号批准后才完成 |
| `test_old_paid_approval_id_cannot_authorize_new_task` | 新任务的付费审批拒绝旧任务审批编号，未授权前零付费渠道调用；使用新编号后才调用 |
| `test_out_of_scope_writes_blocked_before_approval_and_stop_option_works` | 越界改动暂停时真实项目允许范围内外文件均未被修改；`stop_task` 取消后仍保持原样并释放锁 |
| `test_executor_lost_during_question_preserves_answer_and_never_completes` | 提问后执行器崩溃，后台自动转 `question_executor_lost`；回复 `B 方案` 记录保留，不切换 Provider、不自动完成，可 `stop_task` 取消 |
| `test_alternating_failures_do_not_count_as_consecutive` | A→B→A 交替失败不计连续两次，全部 `attempt=1`，任务正常完成 |
| `test_delayed_repeated_failure_auto_pauses_without_polling_and_stop_option_works` | 不调用 `wait/get`，延迟出现的第二次同失败由后台自动暂停/终止进程/释放锁，`stop_task` 可用 |
| `test_cross_process_cancel_stops_executor_before_releasing_lock` | 另一 MCP 进程取消任务，先确认原执行器进程死亡再释放锁；之后新任务可正常取得锁并启动 |
| `test_git_root_and_subdir_share_same_write_lock_and_repo_locked_stop_option_works` | Git 仓库根目录与子目录共用写入锁；`repo_locked` 的 `stop_task` 可用 |
| `test_release_write_lock_refuses_live_executor_pid` | 执行器 PID 仍存活时 `_release_write_lock` 返回 False 且锁文件保留 |

## 四、二次复审整改（2026-12-20）

1. **写回前重新取锁并校验冲突**：隔离副本同步回真实项目前重新 `_acquire_write_lock`，并用基线/上次已写回状态比对目标文件哈希；锁被其他任务占用暂停 `repo_locked`，目标文件被其他任务或用户改动暂停 `writeback_conflict`（附 `conflicts` 列表），真实项目不被覆盖。
2. **持久化隔离副本与基线**：`work/<task>/staging.json` 保存隔离基线快照、已改动/已写回状态；`baseline_cache.json`（0600）保存允许范围内的基线内容；重启恢复校验元数据/工作副本/缓存，失败暂停 `isolation_recovery_failed`，禁止重新拷贝覆盖或虚假完成。
3. **提问失联空值修复**：`_mark_question_executor_lost` 兼容 `decision=None`；前台 `reply` 与后台监控共用状态锁，失联瞬间回复不再抛空值异常，仍保留问题与回答。
4. **工作副本指纹**：重复失败的内容指纹改为基于执行器实际隔离工作副本相对其基线计算；同一失败命令但副本代码已变化时不计连续无进展。
5. **统一前后台状态**：调度器以内存活动任务对象为单一状态，由锁串行化后台 watcher 与前台 `wait/get/reply/cancel`，每次访问同步磁盘最新状态；等待与后台暂停结果一致，不互相覆盖。
6. **收窄隔离写权限**：执行器写沙箱不再放行整个 `/tmp`、`/private/tmp`、`/dev/tty` 或状态目录，仅放行本任务工作副本、本任务临时目录、Pi 会话/agent 目录及显式测试替身目录（生产为空）。
7. **补齐反向测试**：新增 10 个 P4 用例覆盖写回锁冲突/文件冲突、重启恢复成功与三类恢复失败、提问失联空值、工作副本指纹、前后台并发状态、写沙箱收窄。

## 五、三次复审整改（2026-12-20）

针对独立复审退回的 4 类问题：

1. **隔离副本/基线完整性校验**：进入审批暂停时保存完整工作副本文件指纹（相对路径+类型+SHA-256）；`staging.json` 持久化待审批指纹与基线缓存摘要，`baseline_cache.json` 恢复/写回前校验文件摘要及逐文件哈希。恢复、写回前（含重新取锁后）均重新核对；文件缺失/改动、改动全部丢失或基线缓存被改（即使 JSON+base64 仍合法）一律暂停 `isolation_recovery_failed`，不写回、不按 `NO_CODE_CHANGES` 完成。`get/wait` 预检查也会触发暂停。
2. **跨进程取消与写回互斥**：新增跨进程任务级文件锁（`state_dir/task_locks/<task>.lock`，`flock`）串行化写回关键段与跨进程取消；`_save` 在磁盘状态已是 `cancelled` 时拒绝旧进程覆盖并同步为取消态；写回、验证后、审查/返工/完成前均检查磁盘取消标记，已取消后旧进程不再写项目也不覆盖状态。
3. **回答发送失败显式处理**：`PiRpc.send` 返回真实发送结果；回复写入/刷新失败时标记 `question_send_failed`，保留待答 `question` 与 `question_answer`，暂停 `question_executor_lost`，不置 running、不自动切换渠道；发送失败后关闭执行器并释放锁。
4. **短时间连续失败**：这一版曾用 0.1 秒区分两轮失败。独立复测发现持续快速失败会漏停，间隔稍长但同批处理时仍会误停。第六节记录了替代办法。

新增 6 个 P4 反向测试：待审批隔离文件丢失不删原文件、隔离改动全丢重启不完成、合法格式基线缓存损坏不写回、旧进程跨进程取消后不写回/不覆盖状态、回答发送失败保留问题并判失联、同批短时间失败改代码不误暂停。

## 六、重试写回与连续失败修复（2026-12-20）

复现时，快验退出码为 7。重启前从隔离副本移除一份文件，选择重新验证后，项目原文件也被删除。即使副本完好，重试也会重写相同内容。另一组用例中，连续 32 次相同失败没有暂停，两次失败之间改过代码却被误判无进展。

- B1 每轮结束时保存工作副本指纹，保留至下一轮返工。审批、重试和继续返工均重新读取持久化证据。缺少必要指纹、写回清单与记录不匹配、文件丢失或内容损坏时暂停 `isolation_recovery_failed`。旧任务缺少必要证据时也按此处理。
- 重新验证和重新审查从项目现状开始，验证仍在隔离目录执行。已写回文件被他人修改时暂停 `writeback_conflict`。重试期间再次批准扩大范围也只继续检查。只有新的 B1 改动才进入写回流程。
- 每批失败只采集一次代码指纹。只有后一次工具启动事件在首次采样结束后到达，且命令、错误和有效指纹仍一致，才计为第二轮。持续快速失败可以跨采样暂停。同批事件、采样时已运行的工具和缺少启动证据的失败不能单独证明两轮无进展。

| 新增用例 | 验证内容 |
|---|---|
| [重启与重试](../tests/p4_recovery_cases.py) 共 8 项 | 缺少指纹、缺少写回记录、隔离文件丢失或损坏、用户改动、新增范围审批、完好副本重新验证及重新审查。核对文件内容和修改时间，确保没有重写。 |
| [失败事件](../tests/test_p4_scheduler.py) 共 3 项 | 32 次、间隔 0.04 秒的失败流无需轮询即可暂停。间隔 0.11 秒但同批处理，以及第二个工具已启动、跨批返回的情况均不得误停。 |

## 七、边界与未验证项

- **Agent Island 本地通知**：本阶段未安装/调用 Agent Island 通知接口；当前仅提供本机持久化的任务/待答/审批状态与 `progress` 查询，离线时需 A 重连后查询（P5/上线阶段再接本地通知）。通知中不得放源码/密钥/原始日志。
- **Pi 内建工具审批拦截**：P4 审批仅覆盖调度器自身的受控高风险动作（扩大允许范围、付费渠道）；Pi/其扩展自身是否有可拦截的审批机制仍需按 PLAN 后续实测，缺少可靠拦截时继续只允许受限只读/写操作（B2 仅 read/grep/find/ls）。
- **真实模型**：本轮只用 fake Pi 离线验收，未重复消耗真实模型额度；此前真实 Pi 正向证据仍见 `docs/p3/live-task.json`。
- 未进入 P5（DSH 两链路、跨宿主接管、成本统计）。
