# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-23` | `代码基线: 6ff1e68` | `工作树: clean(P6 返工本地提交)` | `活跃任务: P6 返工经独立复审 PASS（p2-fcd2bf99），已释放 p2-ee863f97 写锁并提交`

## 一、当前基线
- P0–P6 已落地；P6 独立审查阻断项返工（`p2-ee863f97`）已完成并经独立只读复审 `p2-fcd2bf99` 给出 `PASS`。执行器仅支持 Pi，双端共享 daemon（`~/.local/state/agent-dispatch`）。
- `failover.py` 负责别名/动态选型/版本锁定/等价核实/错误分类/付费校验；`scheduler.py`/`p3_scheduler.py` 统一付费审批与阶段续接、精简 wait、简报区分开发/审查（详见 [docs/P6_VERIFICATION.md](docs/P6_VERIFICATION.md)）。
- 对外 Skill 仍在 `~/Workspace/skills/agent-dispatch/`（本轮未改）；Hub 为可选兼容。

## 二、生效中决策与已知坑点
- 仅支持 Pi；B1 写隔离副本，同仓写任务排队自动出队。
- 默认别名 `wbg/wb/op/ds`，顺序 `wbg wb op ds`；付费渠道（如 `ds`）在所有阶段调用前必须校验当前任务+渠道+准确版本审批；旧 `routes` 不豁免付费；直接指定付费先问；切模型清除旧批；锁定免费渠道不跨渠道。
- 动态族 `flash/pro/hy` 选起点渠道最高数字稳定版（排除 fast/preview/beta/sg 等变体）并全程锁定；跨渠道只认精确同款或带可信版本证据的等价映射，缺证据/显示名漂移即拒绝，不降级。
- 只切渠道故障（池空/额度/认证/下架/限流/超时/5xx/空响应/`UND_ERR_SOCKET` 等）；不误切工具/编译/文件不存在/取消/权限/上下文错误；先断连重试成功后清除旧 `last_error`。
- 付费暂停保存阶段与隔离副本指纹，批准后按原阶段续接，不重放/不重复记返工；精简 wait 去掉完整切换轨迹（`get` 保留），简报分开发/审查；测试已移除假 `sandbox-exec`。
- 运行时依赖 `~/Workspace/skills/oil-bug-fix` 与 `oil-code-review`；`py_compile` 需带 `PYTHONPYCACHEPREFIX=/tmp/adpyc`。

## 三、下一步入口
- 重启常驻 `daemon.py`（或等空闲 300s 退出重连）使 P6 新代码生效。
- 原生 `sandbox-exec` 集成项需在具备原生沙箱的宿主环境复核留证（见 [docs/P6_VERIFICATION.md](docs/P6_VERIFICATION.md)）。
- 可选后续（需用户授权）：同步更新 `~/Workspace/skills/agent-dispatch/SKILL.md` 的 P6 用法；真机 Pi/Hub 冒烟；`git push`。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-23 | 工作区 | P6 独立审查返工完成并经 `p2-fcd2bf99` 复审 PASS；`p2-ee863f97` 已停止释放写锁并本地提交。 |
| 2026-12-22 | 工作区 | P6 轻量通用同模型 Provider Failover 初版落地。 |
| 2026-12-22 | 2df280b | 调度器并发/隔离验证/自动恢复修复（135/135 通过）。 |
| 2026-12-22 | d7a6766 | 等待/监工增强：300s 可配、精简快照、`supervisor`、长结果保护（120/120 通过）。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P6 快速验收 | 2026-12-23 | `FailoverUnitTests` 18 项 | `PYTHONDONTWRITEBYTECODE=1 python3.12 -m unittest -v tests.test_failover.FailoverUnitTests` | 18/18 通过 |
| wait 精简/监工 | 2026-12-23 | 3 项定向 | `WaitSupervisorTests` 定向 3 项 | 3/3 通过 |
| 独立只读复审 | 2026-12-23 | `p2-fcd2bf99` | P6 返工 7 类阻断项复核 | PASS |
| 原生沙箱集成 | 2026-12-23 | `FailoverIntegrationTests` 等 | 嵌套环境不可用，待宿主复核留证 | 未在仓内留证，不记通过 |
