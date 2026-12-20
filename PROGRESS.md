# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-20` | `代码基线: b57b938` | `工作树: clean` | `活跃任务: P0 补充验证通过，准备进入 P1`

## 一、当前基线
- P0 全部通过：直连探针（`tools/p0_probe.py`）与统一 MCP 调度器原型（`tools/p0_mcp_scheduler.py`）均已实测。
- 统一架构已验证：ChatGPT 桌面端 + Antigravity 桌面端均通过宿主 MCP 工具调用同一调度器原型，由调度器在自身进程环境运行 Pi；不使用 `BypassSandbox`。
- 测试用 MCP 配置/授权/服务器已恢复与清理；Codex 既有 `writable_roots` 与 `network_access` 暂留待评估撤销（MCP 路径已证明不依赖它们）。

## 二、生效中决策与已知坑点
- 两宿主对 MCP 工具调用都需要审批（Codex `approval_policy=never` 直接拒绝，桌面端弹批准；AGY 首次弹批准并记入授权列表）；不能靠绕过审批。
- ChatGPT 桌面端 MCP 启动器不传 `[mcp_servers.*.env]` 环境变量，调度器配置用命令行参数或默认路径（`~/.local/state/agent-dispatch`）。
- AGY 无 `agy` 命令行，保留桌面应用 + `agentapi` 桥接；全局 MCP 配置 `~/.gemini/config/mcp_config.json` 可热加载但新建对话才触发；终端沙箱拦网（旧直连路径仍属有条件）。
- AGY 后台任务完成会把应用窗口拉回前台；应用退出后无主动唤醒，需要本地通知 + 持久化查询。

## 三、下一步入口
- 按 PLAN 进入 P1（WorkBuddy Hub 分模型记账、带目标模型选号与只读查询）；修改在 `plugins/pi-workbuddy-hub` 自维护仓进行，验证前不改真实账号池。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-20 | 待提交 | P0 补充验证（V1–V5）全部通过：最小 MCP 调度器；AGY/ChatGPT 桌面端经 MCP 派活；审批与拒绝边界；MCP 链路写入/续接/提问/取消。证据 `docs/P0_MCP_VERIFICATION.md`。 |
| 2026-12-20 | 8d69565 | 直连探针与 MCP 可行性评估；按复核改为有条件通过。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P0 探针自测 | 2026-12-20 | 隔离 `/tmp` | `python3.12 tools/p0_probe.py suite --chain selftest ...` | write/resume/question/cancel 全通过，28.6s |
| Codex 链路 | 2026-12-20 | 隔离 `/tmp` | `codex exec ... p0_probe.py suite --chain codex ...` | 全通过，31.0s，真实 Pi 会话与会话续接 |
| AGY 链路 | 2026-12-20 | 隔离 `/tmp` | `agentapi new-conversation` + `p0_probe.py suite --chain agy ...` | 全通过，30.4s；默认沙箱路径拦网失败已记录（有条件通过） |
| MCP 可行性 | 2026-12-20 | 隔离 `/tmp` + 临时配置 | Codex CLI `-c mcp_servers...`；AGY 临时写入 `mcp_config.json` 后恢复 | Codex CLI 通过 `--approve-for-me` 拿到标记/会话；配置已恢复 |
| P0 补充 V1–V5 | 2026-12-20 | 隔离 `/tmp` + 临时 MCP 配置（已恢复） | MCP 客户端自测；AGY 对话；ChatGPT 桌面端手动一条消息 | V1–V5 全通过（AGY 只读/写入/续读/提问/取消；ChatGPT 桌面端只读）；拒绝边界无任务无会话；配置与授权已清理 |
