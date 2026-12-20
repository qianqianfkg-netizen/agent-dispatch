# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-20` | `代码基线: b57b938` | `工作树: clean` | `活跃任务: P2 通过，待申请切换 Hub 正式加载源后进入 P3`

## 一、当前基线
- P0 通过（两桌面端 MCP 派活）、P1 通过（Hub 分模型记账/查询，Hub 提交 `aa9f2d8`）、P2 通过（`src/agent_dispatch/scheduler.py` + `mcp_server.py`，验收见 `docs/P2_VERIFICATION.md`）。
- 日常 Pi 仍加载旧 Hub；新版 Hub 只在隔离环境冒烟（`--no-extensions -e 自维护仓 index.ts`）；真实账号池未试改。
- Codex 两项权限放宽收回清单见 `docs/P0_MCP_VERIFICATION.md` 第七节（等正式调度器上线后执行）。

## 二、生效中决策与已知坑点
- 调度器只按精确同名模型切 Provider（HY 的 `hy4-flash` 不自动等价）；付费兜底未获 A 明确授权绝不调用。
- 切 Provider 每次只试一家并用 `--session` 续接、校验实际 Provider/模型；完成判定要求非空回复 + 实际模型匹配。
- 切换 Pi 正式 Hub 加载源需用户授权并保留备份回退（当前未切）。
- 桌面端 MCP 启动器不传 `[mcp_servers.*.env]`；MCP 工具调用需审批（Codex `never` 拒、桌面端/AGY 弹批准）。
- MCP server 重启后运行中 Pi 句柄不自动接管（摘要可查）；三状态本地通知边界在 P4/P5 补验。

## 三、下一步入口
- 向用户申请切换 Hub 正式加载源（备份 + 回退）；获准后进入 P3（Bug 修复 Skill、独立审查 B2、默认返工与两轮无进展暂停）。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-20 | 待提交 | P2 通过：五操作、同模型切 Provider/续接、不可用选项、未授权零扣费；fake 4/4 + 真实 Pi 隔离冒烟。 |
| 2026-12-20 | 782483b | P1 通过：Hub 分模型记账/选号/只读查询/兼容/并发（Hub `aa9f2d8`）。 |
| 2026-12-20 | e93b109 | P0 补充 V1–V5 全通过：MCP 调度器原型、两桌面端派活、审批/拒绝边界。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P0 探针/链路 | 2026-12-20 | 隔离 `/tmp` | `tools/p0_probe.py suite`（Codex/AGY 各一次） | 全通过，真实会话与续接 |
| P0 MCP V1–V5 | 2026-12-20 | 隔离 `/tmp` + 临时配置 | MCP 自测、AGY 对话、ChatGPT 桌面端一次消息 | 全通过，配置/授权已恢复 |
| P1 Hub | 2026-12-20 | `/tmp` 沙盒 | `npm run unittest`；`tsc --noEmit`；`npm run checkbins` | 22/22 通过；类型/语法通过 |
| P2 调度器 | 2026-12-20 | `/tmp` 沙盒 | `python3.12 tests/test_p2_scheduler.py` | 4/4 通过 |
| P2 真实冒烟 | 2026-12-20 | 隔离 session/数据 | MCP dispatch once + wait | completed，`workbuddy-global/deepseek-v4.1-flash` |
