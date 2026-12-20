# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-20` | `代码基线: 87fa3b2` | `工作树: clean` | `活跃任务: P5 实现完成，调度器/本地 MCP 验证通过；桌面宿主两链路待实机验收`

## 一、当前基线
- P0–P4 已通过并提交（P4 离线 43/43，证据 `docs/P4_VERIFICATION.md`；P3 真实 Pi 证据 `docs/p3/live-task.json`）。
- P5 已实现：共享 daemon（MCP 薄代理，重启后可查/接管）；DSH 执行器（模型 patch、会话续接、交互/审批明确失败、不静默换 Pi/模型）；写任务排队 `queued` 持久化；统计 A/B1/B2 Token/费用/耗时（未知=null/unknown）。P5 9/9（合计 97/97）；真实 DSH 直连/调度器/续接证据 `docs/p5/`，报告 `docs/P5_VERIFICATION.md`。**待验收：ChatGPT/AGY 桌面端 → DSH 两链路、真实桌面跨宿主接管**。
- Pi 正式 Hub 加载源已指向自维护仓（旧副本 `.bak-20261220-155800`，回退见 `docs/HUB_SWITCH.md`）；真实账号池未试改。
- Codex 两项权限放宽收回清单：`docs/P0_MCP_VERIFICATION.md` 第七节（等正式调度器上线后执行）。

## 二、生效中决策与已知坑点
- B1 写持久化隔离副本，批准且重取 Git 根锁、无文件冲突才写回；重试不重放写回；完整性/基线损坏暂停 `isolation_recovery_failed`。
- 执行器持有 Git 根目录写入锁；取消/暂停确认进程停止再释放；同仓库第二写任务排队 `queued`；审批唯一编号、旧批准无效。
- 提问失联保留问答并暂停；失败按工具启动采样，无进展才暂停；`stop_task` 全场景可用；审查 verdict 首行精确唯一；未授权不调付费渠道。
- 共享 daemon 持任务/执行器，MCP 退出重启不丢状态；DSH 用临时模型 patch，交互/审批/未支持选项明确失败不降级。
- 统计未知 Token/费用为 null/unknown 非 0；拿不到指标不填 0。

## 三、下一步入口
- 完成 P5 实机验收：安装/临时配置两桌面端 MCP → 分别用 DSH 派活；AGY 派发后 Codex 接管回答；复核后更新进度。Agent Island 本地通知待补。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-20 | 待提交 | P5 实现：共享 daemon、DSH/会话续接、接管/队列、统计；P5 9/9（合计 97/97），真实 DSH 探针通过；桌面两链路待验收。 |
| 2026-12-20 | 87fa3b2 | P4 复核补丁（重试不回放写回、失败采样）；43/43。 |
| 2026-12-20 | 3b86486 | P4 三次整改；32/32。 |
| 2026-12-20 | 36ac35d | P4 二次整改；26/26。 |
| 2026-12-20 | 377d2cc | P4 首次复审整改；16/16。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P1 Hub | 2026-12-20 | `/tmp` 沙盒 | `npm run unittest`；`tsc --noEmit`；`npm run checkbins` | 22/22；类型/语法通过 |
| P2 调度器 | 2026-12-20 | `/tmp` 沙盒 | `python3.12 tests/test_p2_scheduler.py` | 4/4 通过 |
| P3 回归 | 2026-12-20 | 隔离 git/fake Pi | `test_p3_evidence.py` 8/8；`test_p3_scheduler.py` 33/33 | 全通过 |
| P4 调度器 | 2026-12-20 | 隔离 git/fake Pi | `python3.12 tests/test_p4_scheduler.py` | 43/43 通过 |
| P5 调度器 | 2026-12-20 | fake/真实 DSH | `python3.12 tests/test_p5_scheduler.py` | 9/9（合计 97/97）；真实 DSH 直连/调度器/续接通过 |
