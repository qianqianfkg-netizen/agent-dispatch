# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-20` | `代码基线: f623f50` | `工作树: clean` | `活跃任务: P5 及批次 3 整改完成，调度器/本地 MCP 验证通过；桌面两链路待验收`

## 一、当前基线
- P0–P4 已通过并提交（P4 44/44，见 `docs/P4_VERIFICATION.md`；P3 真实 Pi 见 `docs/p3/live-task.json`）。
- P5 已实现并完成批次 3 整改：执行器**仅支持 Pi**；共享 daemon（MCP 薄代理，重启可查/接管）；同仓库写锁占用保存真排队态（`queued_at`/`queued_lock_root`/`queued_args`，获锁前不拷贝隔离副本），持锁任务完成/失败/取消释放锁后 FIFO 自动出队并基于最新仓库建基线；后台 watcher 离线也推进结算与出队；单控制方 `controller`+`controller_history`，`takeover`（及 `reply`/`cancel` 的 `takeover:true`）不重启 Pi、不重发 prompt，非控制方与并发迟到 `reply` 明确拒绝；统计三角色 Token/费用/耗时（未知=null/unknown）。P5 17/17，见 `docs/P5_VERIFICATION.md`。**待验收：ChatGPT/AGY 桌面端 → Pi 两链路、真实跨宿主接管**。
- Pi 正式 Hub 加载源已指向自维护仓（旧副本 `.bak-20261220-155800`，回退见 `docs/HUB_SWITCH.md`）；真实账号池未试改。
- Codex 两项权限放宽收回清单：`docs/P0_MCP_VERIFICATION.md` 第七节（等正式调度器上线后执行）。

## 二、生效中决策与已知坑点
- 执行器仅允许 Pi；非 Pi 执行器明确 `failed`，不启动进程、不拷贝隔离副本、不静默降级。
- B1 写持久化隔离副本，批准且重取 Git 根锁、无文件冲突才写回；重试不重放写回；基线/完整性损坏暂停 `isolation_recovery_failed`。
- 执行器持 Git 根锁；取消/暂停确认进程停止再释放；同仓库第二写任务真排队 `queued`，FIFO 自动出队；锁被其他任务接走时保持排队不重复启动。
- 单控制方：`get`/`wait` 任意宿主只读；`reply`/`cancel` 非当前 controller 未显式 takeover 拒绝；接管不改执行会话；并发 reply 先到者生效，后到者明确 `rejected`。
- 提问失联保留问答并暂停；失败按工具启动采样，无进展才暂停；`stop_task` 全场景可用；审查 verdict 首行精确唯一；未授权不调付费渠道。
- 共享 daemon 持任务/执行器，MCP 重启不丢状态；后台 watcher 主动推进 settled/process_exited 任务；统计未知 Token/费用为 null/unknown 非 0。

## 三、下一步入口
- 完成 P5 实机验收：安装/临时配置两桌面端 MCP → 分别用 Pi 派活；AGY 派发后 Codex 先 `takeover` 再回答（B 仅执行一次）；复核后更新进度。Agent Island 本地通知待补。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-20 | 工作区 | P5 批次 3 整改：真排队自动出队、单控制方 takeover 与并发 reply 拒绝；P5 17/17（合计 106/106）。 |
| 2026-12-20 | f623f50 | P5 复核补丁：共享 daemon 重连、启停竞态、Socket 安全与任务级锁。 |
| 2026-12-20 | c9acf3a | P5 首次实现：共享 daemon、跨宿主接管、排队与统计；P5 9/9（合计 97/97）；桌面两链路待验收。 |
| 2026-12-20 | 87fa3b2 | P4 复核补丁（重试不回放写回、失败采样）；44/44。 |
| 2026-12-20 | 3b86486 | P4 三次整改；32/32。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P2 调度器 | 2026-12-20 | `/tmp` 沙盒 | `python3.12 tests/test_p2_scheduler.py` | 4/4 通过 |
| P3 回归 | 2026-12-20 | 隔离 git/fake Pi | `test_p3_evidence.py` 8/8；`test_p3_scheduler.py` 33/33 | 全通过 |
| P4 调度器 | 2026-12-20 | 隔离 git/fake Pi | `python3.12 tests/test_p4_scheduler.py` | 44/44 通过 |
| P5 调度器 | 2026-12-20 | 隔离 git/fake Pi | `python3.12 tests/test_p5_scheduler.py` | 17/17 通过（合计 106/106） |
