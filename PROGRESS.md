# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-20` | `代码基线: b57b938` | `工作树: clean` | `活跃任务: P1 实现与脱敏样例验收通过，准备进入 P2`

## 一、当前基线
- P0 全部通过：直连探针与统一 MCP 调度器原型均实测；两桌面端均经宿主 MCP 调用同一调度器并真实调起 Pi，不使用 `BypassSandbox`。
- P1 已完成（`plugins/pi-workbuddy-hub` 本地提交 `aa9f2d8`）：账号整体/账号×模型分开记账、带目标模型选号、只读查询 `wb-pool-status`、旧数据未知降级与并发文件锁；验收见 `docs/P1_VERIFICATION.md`。
- 未切换 Pi 实际加载来源（等待用户授权）；真实账号池未试改；Codex 两项权限放宽暂留待正式调度器上线后收回（清单见 `docs/P0_MCP_VERIFICATION.md` 第七节）。

## 二、生效中决策与已知坑点
- 两宿主对 MCP 工具调用都需审批（Codex `approval_policy=never` 直接拒绝，桌面端弹批准；AGY 首次弹批准并记入授权列表）；不能绕过审批。
- ChatGPT 桌面端 MCP 启动器不传 `[mcp_servers.*.env]` 环境变量，调度器配置用命令行参数或默认路径。
- Hub 改动只在 `plugins/pi-workbuddy-hub` 自维护仓；切换 Pi 加载来源需用户授权并保留回退。
- Hub 派活模式开关 `WORKBUDDY_DISPATCH_MODE=1`；查询 CLI `wb-pool-status <providerId> <modelId>` 只读本地记录；无明确恢复时间的 429 查询返回 `unknown`（不报确定不可用/额度耗尽）。
- AGY 后台任务完成会把应用窗口拉回前台；应用退出后无主动唤醒，需要本地通知 + 持久化查询。

## 三、下一步入口
- 按 PLAN 进入 P2（一次派活、同模型自动切换与续接）；如需先做真实 Pi 会话冒烟，先请用户授权切换 Hub 加载来源并保留回退。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-20 | 待提交 | P1 完成：Hub 分模型记账/选号/只读查询/兼容与并发测试通过（Hub `aa9f2d8`）；证据 `docs/P1_VERIFICATION.md`。 |
| 2026-12-20 | e93b109 | P0 补充验证（V1–V5）全通过：最小 MCP 调度器、两桌面端经 MCP 派活、审批/拒绝边界、MCP 链路写入/续接/提问/取消。 |
| 2026-12-20 | 8d69565 | 直连探针与 MCP 可行性评估；按复核记录旧直连路径为有条件通过。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P0 探针自测 | 2026-12-20 | 隔离 `/tmp` | `python3.12 tools/p0_probe.py suite --chain selftest ...` | write/resume/question/cancel 全通过，28.6s |
| Codex 链路 | 2026-12-20 | 隔离 `/tmp` | `codex exec ... p0_probe.py suite --chain codex ...` | 全通过，31.0s，真实 Pi 会话与会话续接 |
| AGY 链路 | 2026-12-20 | 隔离 `/tmp` | `agentapi new-conversation` + `p0_probe.py suite --chain agy ...` | 全通过，30.4s；默认沙箱路径拦网失败已记录（有条件通过） |
| MCP 可行性 | 2026-12-20 | 隔离 `/tmp` + 临时配置 | Codex CLI `-c mcp_servers...`；AGY 临时写入 `mcp_config.json` 后恢复 | Codex CLI 通过 `--approve-for-me` 拿到标记/会话；配置已恢复 |
| P0 补充 V1–V5 | 2026-12-20 | 隔离 `/tmp` + 临时 MCP 配置（已恢复） | MCP 客户端自测；AGY 对话；ChatGPT 桌面端手动一条消息 | V1–V5 全通过；拒绝边界无任务无会话；配置与授权已清理 |
| P1 Hub 单元测试 | 2026-12-20 | `/tmp` 沙盒、脱敏样例 | `npm run unittest` | 22 通过 / 0 失败 |
| P1 Hub 类型/语法 | 2026-12-20 | 隔离副本链入 Pi peer 依赖 | `tsc -p tsconfig.check.json --noEmit`；`npm run checkbins` | 类型检查退出 0；bin 语法通过 |
