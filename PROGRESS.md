# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-20` | `代码基线: b57b938` | `工作树: clean` | `活跃任务: P0 有条件通过，等待用户确认 MCP 补充验证项（V1–V7）后再进入 P1`

## 一、当前基线
- 目录由规划稿变为可运行项目：P0 直连探针已跑通，`tools/p0_probe.py` 是 Pi RPC 探针；P0 结论为**有条件通过**（AGY 直连依赖 `BypassSandbox: true`，默认终端沙箱拦网；ChatGPT 桌面端未验证）。
- 下一步统一架构：A 通过宿主 MCP 工具接入本地调度器，由调度器在自身环境调用 Pi；Codex 与 AGY 一致，不依赖 `BypassSandbox`。
- 可行性评估见 `docs/P0_MCP_ASSESSMENT.md`；临时测试的 AGY MCP 配置已恢复原状，未改宿主设置。

## 二、生效中决策与已知坑点
- Codex 无头调用需 `-c 'approval_policy="never"'`；MCP 工具调用在 `never` 下被拒，`--approve-for-me` 可自动审批通过（桌面端需实测审批行为）。
- Codex 既有 `writable_roots`（`~/.pi`、`~/.oil-delegate`）+ `network_access = true` 暂时保留、不再扩大；待 MCP 调度器验证可用后再评估撤销。
- AGY 无 `agy` 命令行，保留桌面应用 + `agentapi` 桥接入口；AGY 全局 MCP 配置在 `~/.gemini/config/mcp_config.json`（已实测能热加载并生成工具声明，新 MCP 工具调用默认停在权限审批）。
- AGY 后台任务完成时会把应用窗口拉回前台；应用退出后无主动唤醒通道，需要本地通知 + 持久化查询。

## 三、下一步入口
- 等用户确认补充 P0 验证项（V1 最小 MCP 调度器、V2 AGY MCP、V3 ChatGPT 桌面端、V5 MCP 链路重跑 0.3）；通过后再进入 P1。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-20 | 待提交 | 完成 P0 环境画像与直连探针；按用户复核改为有条件通过，补充 MCP 可行性评估（`docs/P0_MCP_ASSESSMENT.md`）与待验证清单。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P0 探针自测 | 2026-12-20 | 隔离 `/tmp` | `python3.12 tools/p0_probe.py suite --chain selftest ...` | write/resume/question/cancel 全通过，28.6s |
| Codex 链路 | 2026-12-20 | 隔离 `/tmp` | `codex exec ... p0_probe.py suite --chain codex ...` | 全通过，31.0s，真实 Pi 会话与会话续接 |
| AGY 链路 | 2026-12-20 | 隔离 `/tmp` | `agentapi new-conversation` + `p0_probe.py suite --chain agy ...` | 全通过，30.4s；默认沙箱路径拦网失败已记录（有条件通过） |
| MCP 可行性 | 2026-12-20 | 隔离 `/tmp` + 临时配置 | Codex CLI `-c mcp_servers...` 注入临时探针服务器；AGY 临时写入 `mcp_config.json` 后恢复 | Codex CLI 通过 `--approve-for-me` 成功调用并拿到标记/会话；AGY 已加载工具并发起 `call_mcp_tool`，停在审批；临时配置已恢复 |
