# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-21` | `代码基线: 321e084` | `工作树: clean` | `活跃任务: P0–P5、对外 Skill 与 Codex 权限收回全部完成；仅余可选体验增强`

## 一、当前基线
- P0–P5 全部通过并落地（自动化 108/108，见 `docs/P5_VERIFICATION.md`）；执行器**仅支持 Pi**，已接入 AGY 与 ChatGPT/Codex 双桌面端共享 daemon（`--state-dir ~/.local/state/agent-dispatch`）。
- 隔离写回、同仓库真排队（FIFO 自动出队）、单控制方跨宿主 `takeover`、独立只读审查与 Token/费用统计均已实机通过（证据见 `docs/p5/`）。
- Codex 两项临时权限放宽已收回并完成双端五项复验（见 `docs/P0_MCP_VERIFICATION.md`）；对外短 Skill 已落盘 `~/Workspace/skills/agent-dispatch/SKILL.md`。
- Pi 正式 Hub 加载源已指向自维护仓（回退见 `docs/HUB_SWITCH.md`）。

## 二、生效中决策与已知坑点
- 仅允许 Pi；非 Pi 明确 `failed`，不静默降级、不启动进程、不拷贝隔离副本。
- B1 写隔离副本，批准且无冲突才写回；同仓库写任务真排队 `queued`，释放锁后 FIFO 自动出队。
- 单控制方：`get`/`wait` 任意宿主只读；`reply`/`cancel` 非控制方须显式 `takeover`；并发迟到 `reply` 明确拒绝。
- 未授权不调付费渠道；统计未知 Token/费用保持 `null`/`unknown`，不按 0 计。
- 运行时直接读取 `~/Workspace/skills/oil-bug-fix` 与 `oil-code-review`，两者不可删除。

## 三、下一步入口
- 可选增强：Agent Island 本地通知、真实 Pi 工具级审批拦截、2 处 stats 细节（`model_wait_sec` 与 `final_brief.stats.durations.total_sec`）。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-21 | 工作区 | 落盘对外短 Skill，收回 Codex 临时权限并通过双端五项复验（含同仓排队出队）。 |
| 2026-12-20 | 工作区 | 完成双桌面端 MCP 接入与 P5 实机验收（含跨宿主 `takeover`），归档 `docs/p5/`。 |
| 2026-12-20 | 321e084 | P5 批次 3 整改（空闲/退出落盘判定、`queued_seq` 精度与类型导入）；19/19 通过。 |
| 2026-12-20 | f623f50 | P5 复核补丁：共享 daemon 重连、启停竞态、Socket 安全与任务级锁。 |
| 2026-12-20 | c9acf3a | P5 首次实现：共享 daemon、跨宿主接管、排队与统计。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P2–P4 回归 | 2026-12-20 | 隔离 git/fake Pi | `test_p2_scheduler.py` / `test_p3_*` / `test_p4_scheduler.py` | 4/4, 8/8, 33/33, 44/44 |
| P5 调度器 | 2026-12-20 | 隔离 git/fake Pi | `python3.12 tests/test_p5_scheduler.py` | 19/19（合计 108/108） |
| P5 桌面端实机 | 2026-12-20 | AGY + Codex | 派活与跨宿主接管（见 `docs/p5/`） | 3/3 通过 |
| 权限收回复验 | 2026-12-21 | AGY + Codex（默认沙箱） | 派活/写入/续读/提问回复/取消（见 `docs/p5/`） | 双端 5/5 通过 |
