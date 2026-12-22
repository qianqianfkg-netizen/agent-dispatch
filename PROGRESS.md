# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-22` | `代码基线: 2df280b` | `工作树: clean` | `活跃任务: 并发/隔离验证/自动恢复核心缺陷修复完成`

## 一、当前基线
- P0–P5 全部落地并继续加固（自动化 135/135）；执行器**仅支持 Pi**，双端共享 daemon（`~/.local/state/agent-dispatch`）。
- 2026-12-22 可靠性修复：审查 PASS 后与并发 `wait`/`get` 竞争不再回退 `reviewing` 或误报隔离缺失；隔离验证可只读复用原仓 `.venv`/`node_modules`，缓存全部引流到隔离临时目录；快验失败自动回 B1 原会话返工，验证暂停可带新 `verify_command` 原地重跑；B2 回复格式异常自动追问一次；`.env.example` 等样例模板放行。
- 隔离写回、同仓真排队（FIFO 自动出队）、跨宿主 `takeover`、独立审查与统计均已实机通过（`docs/p5/`）；对外 Skill 已收紧 A 的行为边界并保持精简。
- Pi 正式 Hub 加载源已指向自维护仓（回退见 `docs/HUB_SWITCH.md`）。

## 二、生效中决策与已知坑点
- 仅允许 Pi；非 Pi 明确 `failed`。B1 写隔离副本，批准且无冲突才写回；同仓写任务排队 `queued` 自动出队。
- 快验失败先自动返工（共享 `rework_rounds` 与 `max_rework_rounds`）；连续两轮同一失败无代码进展、轮次用完或环境无法启动才暂停交 A。
- 写回在内容相同时不重写（不刷新 mtime）；`.venv`/`node_modules` 只读链接，绝不写回原仓。
- 单控制方：`get`/`wait` 只读；`reply`/`cancel` 非控制方须显式 `takeover`；未授权不调付费渠道；未知 Token/费用保持 `null`/`unknown`。
- 运行时读取 `~/Workspace/skills/oil-bug-fix` 与 `oil-code-review`，勿删；本仓 `py_compile` 需带 `PYTHONPYCACHEPREFIX=/tmp/adpyc`；嵌套沙箱禁二层 `sandbox-exec`，socket 回退 `state_dir/.d/s`。

## 三、下一步入口
- 需重启常驻 `daemon.py`（或等其空闲 300s 退出后重连）并重载 MCP，本轮 `reply(verify_command)`、精简快照与调度器修复才生效。
- 可选增强：Agent Island 通知、真实 Pi 工具级审批拦截、2 处 stats 细节（`model_wait_sec`、`final_brief.stats.durations.total_sec`）。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-22 | 工作区 | 调度器并发/隔离验证/自动恢复修复；135/135 通过。 |
| 2026-12-22 | 工作区 | 等待/监工增强：300s 可配、精简快照、`supervisor`、长 `result` 加固；120/120 通过。 |
| 2026-12-21 | 工作区 | 落盘对外短 Skill 并完成双端五项复验。 |
| 2026-12-20 | 9308619 | 归档双端实机记录；P5 批次 3 整改（19/19）与复核补丁。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| 静态编译 | 2026-12-22 | 全量 | `PYTHONPYCACHEPREFIX=/tmp/adpyc python3 -m py_compile tools/p0_probe.py src/agent_dispatch/*.py` | 通过 |
| 全套回归 | 2026-12-22 | 隔离 git/fake Pi | `test_p2` / `p3_evidence` / `p3` / `p4` / `p5` / `wait_supervisor` | 4/10/44/44/19/14（135/135） |
| 并发 PASS 回归 | 2026-12-22 | 慢清理 250ms + 并发轮询 | `test_review_pass_not_reverted_by_concurrent_cleanup_and_polling` | 通过 |
| 隔离验证/自动恢复 | 2026-12-22 | 带 `.venv`/`node_modules` | `test_isolated_verify_uses_venv_and_blocks_project_writes` 等 12 项 | 通过 |
