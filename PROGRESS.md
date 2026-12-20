# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-20` | `代码基线: b57b938` | `工作树: clean` | `活跃任务: P3 整改完成，待独立复审（未进入 P4）`

## 一、当前基线
- P3 整改完成：`docs/P3_VERIFICATION.md` 更新，修复快验失败放行、验证隔离、普通开发任务漏审、越界读取、暂停决策失效、会话身份校验六项；真实 Pi 隔离全流程（修复→审查 NEEDS_CHANGES→返工→复审 PASS）已通过，任务 `p2-9e5ade35`。
- 相关实现：`src/agent_dispatch/p3_scheduler.py`、`p3_helpers.py`、`scheduler.py`、`mcp_server.py`；MCP server 使用 P3Scheduler。
- 正式加载源：Pi 的 `pi-workbuddy-hub` 已指向自维护仓（旧副本 `.bak-20261220-155800`，回退见 `docs/HUB_SWITCH.md`）；真实账号池未试改。
- Codex 两项权限放宽收回清单：`docs/P0_MCP_VERIFICATION.md` 第七节（等正式调度器上线后执行）。

## 二、生效中决策与已知坑点
- 所有任务有代码改动都会走隔离快验 + 独立只读 B2 审查（普通开发任务不再漏审）；bugfix 额外加载 `oil-bug-fix`。
- 快验在 `/tmp` 项目副本执行（忽略 `.git`/依赖缓存/符号链接）并清理；`exit!=0` 或未运行快验一律暂停，审查 PASS 与 finalize 前二次复核。
- B2 会话必须全新且独立于 B1/历史审查；B1 返工/切 Provider 续接必须 sessionId 一致，否则失败不静默新开。
- 暂停 decision 选项均已实现：retry_verification/retry_review/continue_rework/stop_task。
- 付费渠道未获 A 明确授权绝不调用；切 Provider 只走精确同名模型；Hub 正式加载源已切换，切换前备份保留。
- 桌面端 MCP 启动器不传 `[mcp_servers.*.env]`；MCP 工具调用需宿主审批；MCP server 重启后运行中 Pi 句柄不自动接管。

## 三、下一步入口
- 将本次 P3 整改提交交独立复审（NEEDS_CHANGES 复核）；复审通过后再按 PLAN 进入 P4，不提前进入 P4。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-20 | 待提交 | P3 整改：六项问题修复 + 13 项反向/正向测试 + 真实 Pi 隔离全流程验收（修复/审查/返工/复审 PASS）。 |
| 2026-12-20 | 8d5935b | P3 初版通过（fake 夹具）；后续独立审查 NEEDS_CHANGES。 |
| 2026-12-20 | ff7603c | Hub 正式加载源切换并验证（备份与回退见 `docs/HUB_SWITCH.md`）。 |
| 2026-12-20 | e5f3922 | P2 通过：五操作、同模型切 Provider/续接、不可用选项、未授权零扣费。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P1 Hub | 2026-12-20 | `/tmp` 沙盒 | `npm run unittest`；`tsc --noEmit`；`npm run checkbins` | 22/22；类型/语法通过 |
| P2 调度器 | 2026-12-20 | `/tmp` 沙盒 | `python3.12 tests/test_p2_scheduler.py` | 4/4 通过（已适配 P3 审查夹具） |
| P3 调度器 | 2026-12-20 | 隔离 git 夹具 + fake Pi | `python3.12 tests/test_p3_scheduler.py` | 13/13 通过（含 6 类反向用例） |
| P3 真实 Pi 全流程 | 2026-12-20 | 隔离 session/项目 + 真实 Pi | MCP dispatch once + wait（`/tmp/adp3-live5`） | completed，NEEDS_CHANGES→返工→PASS，写入一次 |
