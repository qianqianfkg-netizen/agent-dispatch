# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-20` | `代码基线: b57b938` | `工作树: clean` | `活跃任务: P3 通过（fake 夹具全链路），准备进入 P4`

## 一、当前基线
- P0/P1/P2/P3 均通过；P3 见 `docs/P3_VERIFICATION.md`：bugfix `--skill` 加载与 sha256、基线/改动清单（含未跟踪且排除用户原有工作）、隔离快验、独立只读 B2 审查、自动打回 B1 原会话返工与复审、中断/无进展暂停。
- P2 调度器 `src/agent_dispatch/scheduler.py`；P3 扩展 `p3_scheduler.py` + `p3_helpers.py`；MCP server 使用 P3Scheduler。P0/P1/P2 证据见 `docs/`。
- Pi 正式 Hub 加载源已切到自维护仓（软链，旧副本 `.bak-20261220-155800`）；真实 Pi `/wb failover reset` 写出 `modelProbes/claims` 验证加载新版（`docs/HUB_SWITCH.md`）。真实账号池未试改。
- Codex 两项权限放宽收回清单：`docs/P0_MCP_VERIFICATION.md` 第七节（等正式调度器上线后执行）。

## 二、生效中决策与已知坑点
- 调度器只按精确同名模型切 Provider（HY 的 `hy4-flash` 不自动等价）；付费兜底未获 A 明确授权绝不调用。
- P3 自动审查目前仅对 `task_type ∈ {bugfix,bug_fix,bug}` 启用；B2 只读工具 + git 快照双保险；缺可识别 `REVIEW_VERDICT:` 行按暂停处理，不误报通过。
- 切 Provider 用 `--session` 续接并校验实际 Provider/模型；完成判定要求非空回复 + 实际模型匹配。
- 桌面端 MCP 启动器不传 `[mcp_servers.*.env]`；MCP 工具调用需审批（Codex `never` 拒、桌面端/AGY 弹批准）。
- MCP server 重启后运行中 Pi 句柄不自动接管（摘要可查）；三状态本地通知边界在 P4/P5 补验。

## 三、下一步入口
- 按 PLAN 进入 P4：提问/审批绑定任务与有效期、长任务与重复失败区分、离线通知边界（优先 Agent Island）。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-20 | 待提交 | P3 通过：bugfix Skill、基线/改动、独立只读审查、自动返工/复审、中断与两轮无进展暂停；fake 4/4 + P2 回归 4/4。 |
| 2026-12-20 | ff7603c | P2 通过后 Hub 正式加载源切换并验证（备份与回退见 `docs/HUB_SWITCH.md`）。 |
| 2026-12-20 | e5f3922 | P2 通过：五操作、同模型切 Provider/续接、不可用选项、未授权零扣费。 |
| 2026-12-20 | 782483b | P1 通过：Hub 分模型记账/选号/只读查询/兼容/并发（Hub `aa9f2d8`）。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P0 探针/链路 | 2026-12-20 | 隔离 `/tmp` | `tools/p0_probe.py suite`（Codex/AGY） | 全通过，真实会话与续接 |
| P0 MCP V1–V5 | 2026-12-20 | 隔离 `/tmp` + 临时配置 | MCP 自测、AGY 对话、ChatGPT 桌面端一次消息 | 全通过，配置/授权已恢复 |
| P1 Hub | 2026-12-20 | `/tmp` 沙盒 | `npm run unittest`；`tsc --noEmit`；`npm run checkbins` | 22/22；类型/语法通过 |
| P2 调度器 | 2026-12-20 | `/tmp` 沙盒 | `python3.12 tests/test_p2_scheduler.py` | 4/4 通过 |
| P2 真实冒烟 | 2026-12-20 | 隔离 session/数据 | MCP dispatch once + wait | completed，`workbuddy-global/deepseek-v4.1-flash` |
| P3 调度器 | 2026-12-20 | 隔离 git 夹具 + fake Pi | `python3.12 tests/test_p3_scheduler.py`；P2 回归 | 4/4 + 4/4 通过 |
