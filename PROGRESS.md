# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-22` | `代码基线: 9308619+工作区改动` | `工作树: clean` | `活跃任务: P0–P5、对外 Skill 与等待/监工增强完成`

## 一、当前基线
- P0–P5 全部落地（自动化 120/120，见 `docs/P5_VERIFICATION.md`）；执行器**仅支持 Pi**，已接入 AGY 与 Codex 双端共享 daemon（`~/.local/state/agent-dispatch`）。
- 2026-12-22 等待与监工增强：`wait` 上限放宽至默认 300s（`AGENT_DISPATCH_MAX_WAIT_SEC` 可配），新增 `timed_out`/`effective_timeout_sec`/`attention_required`/`question_at`、超时精简快照（`compact=true`）、零 Token `supervisor` 与强制展示 `task_id` 提示；长 `result` 上限 100 万字符，超限落盘 `state_dir/results/`。
- 隔离写回、同仓真排队（FIFO 自动出队）、跨宿主 `takeover`、独立审查与统计均已实机通过（`docs/p5/`）；Codex 临时权限已收回并复验通过；对外 Skill 与 `DELEGATE_WORKFLOW.md` 已同步。
- Pi 正式 Hub 加载源已指向自维护仓（回退见 `docs/HUB_SWITCH.md`）。

## 二、生效中决策与已知坑点
- 仅允许 Pi；非 Pi 明确 `failed`，不静默降级。B1 写隔离副本，批准且无冲突才写回；同仓写任务排队 `queued` 自动出队。
- 单控制方：`get`/`wait` 只读；`reply`/`cancel` 非控制方须显式 `takeover`；未授权不调付费渠道；未知 Token/费用保持 `null`/`unknown`。
- 运行时读取 `~/Workspace/skills/oil-bug-fix` 与 `oil-code-review`，勿删。
- 核查结论：`p2-c2e165c9` 落盘 JSON 与 Pi 会话均完整保存 6945 字符，源码无 4000 字符截断；本次已加固上限与落盘标记。
- 本仓在默认沙箱跑 `py_compile` 需带 `PYTHONPYCACHEPREFIX=/tmp/adpyc`；嵌套沙箱环境禁止二层 `sandbox-exec`，socket 优先回退 `state_dir/.d/s`。

## 三、下一步入口
- 可选增强：Agent Island 本地通知、真实 Pi 工具级审批拦截、2 处 stats 细节（`model_wait_sec` 与 `final_brief.stats.durations.total_sec`）。
- 生效提醒：旧常驻 `daemon.py` 空闲 300s 退出（或空档重启）并重载 MCP 后，新 `wait` 上限与工具说明正式生效。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-22 | 工作区 | 等待/监工增强：300s 可配、超时精简快照、`supervisor`、强制 `task_id` 提示与长 `result` 加固；120/120 通过。 |
| 2026-12-21 | 工作区 | 落盘对外短 Skill，收回 Codex 临时权限并通过双端五项复验。 |
| 2026-12-20 | 9308619 | 归档双桌面端实机与权限收回复验记录并更新进度快照。 |
| 2026-12-20 | 321e084 | P5 批次 3 整改（空闲/退出落盘判定、`queued_seq` 精度与类型导入）；19/19 通过。 |
| 2026-12-20 | f623f50 | P5 复核补丁：共享 daemon 重连、启停竞态、Socket 安全与任务级锁。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P5 桌面端实机 | 2026-12-20 | AGY + Codex | 派活与跨宿主接管（`docs/p5/`） | 3/3 通过 |
| 权限收回复验 | 2026-12-21 | AGY + Codex | 派活/写入/续读/提问/取消（`docs/p5/`） | 双端 5/5 通过 |
| 等待/监工增强 | 2026-12-22 | 隔离 /tmp + fake Pi | `python3.12 tests/test_wait_supervisor.py` | 12/12 通过 |
| P2–P5 全套回归 | 2026-12-22 | 隔离 git/fake Pi | `test_p2` / `test_p3_evidence` / `test_p3` / `test_p4` / `test_p5` | 4/4, 8/8, 33/33, 44/44, 19/19（120/120） |
