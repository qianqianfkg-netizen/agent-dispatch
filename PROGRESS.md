# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-20` | `代码基线: b57b938` | `工作树: clean` | `活跃任务: 无（P0 已实测通过，等待进入 P1）`

## 一、当前基线
- 目录由规划稿变为可运行项目：P0 连通性验证已执行，`tools/p0_probe.py` 是 Pi RPC 探针。
- 两条链路实测通过：Codex → Pi、AGY（`BypassSandbox: true`）→ Pi；统一用 `workbuddy/deepseek-v4.1-flash`。
- AGY 默认终端沙箱会拦网（含回环），这是现有的宿主策略，未改动任何用户设置。

## 二、生效中决策与已知坑点
- Codex 无头调用（`codex exec`）需加 `-c 'approval_policy="never"'`，否则非白名单命令会被审批拒绝；沙箱仍为 `workspace-write`。
- `~/.codex/config.toml` 在本轮之前已存在 `writable_roots`（`~/.pi`、`~/.oil-delegate`）与 `network_access = true`；本轮未改，后续需用户确认是否保留。
- AGY 无 `agy` 命令行，只有桌面应用 + `agentapi` 桥接；其终端沙箱默认拦网，现有 `DELEGATE_WORKFLOW` 的 `BypassSandbox: true` 机制被命令评审自动放行。
- AGY 后台任务完成时会把应用窗口拉回前台；AGY 应用退出后无主动唤醒通道，需要本地通知 + 持久化查询。

## 三、下一步入口
- 先请用户验收 P0 报告 `docs/P0_REPORT.md` 与两项待确认（Codex 既有沙箱配置、AGY 入口形态）；通过后进入 P1。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-20 | 初始 | 完成 P0 环境画像、双链路只读/写入/续接/提问/取消实测，沉淀 `docs/P0_REPORT.md` 与探针。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P0 探针自测 | 2026-12-20 | 隔离 `/tmp` | `python3.12 tools/p0_probe.py suite --chain selftest ...` | write/resume/question/cancel 全通过，28.6s |
| Codex 链路 | 2026-12-20 | 隔离 `/tmp` | `codex exec ... p0_probe.py suite --chain codex ...` | 全通过，31.0s，真实 Pi 会话与会话续接 |
| AGY 链路 | 2026-12-20 | 隔离 `/tmp` | `agentapi new-conversation` + `p0_probe.py suite --chain agy ...` | 全通过，30.4s；默认沙箱路径拦网失败已记录 |
