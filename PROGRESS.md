# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-23` | `代码基线: 1c930f1` | `工作树: clean` | `活跃任务: 无`

## 一、当前基线
- P0–P6 与「审查隐患修复 + 耗时/Token 优化」已落地；执行器仅支持 Pi，双端共享 daemon（`~/.local/state/agent-dispatch`）。
- 已去除 daemon `os.chdir` socket 补丁；`_hub_query` 权限错误返回 error；等价映射缺版本证据拒绝；测试 Hub 改为本地 fixture。
- Pi 显式传 `--thinking`（默认 `low`，规则：平时 low、疑难/高风险 high，可按任务覆盖）；B1 沙箱放行 `cache/pycache`，快验复用缓存并区分环境错误。
- B2 默认异构审查：`opencode-go/kimi-k3.1-pro → workbuddy/minimax-m4`（`review_models`/`review_model` 可配，`same`/`[]` 回退同款）；审查独立维护模型不覆写 B1，全不可用暂停 `review_interrupted`，返工沿用 B1。
- 审查双阈值超时（静默 120s / 总上限 1200s，可配），Diff 带 3 行上下文，低风险改动注入聚焦快审；wait 仅保留单次安全上限 720s（对齐双端 780s 宿主超时与 B1 12 分钟撤退阈值，`AGENT_DISPATCH_MAX_WAIT_SEC` 可配）与精简超时快照，已删除动态 `next_wait_sec` 与正常推进 `delay_reasons`。
- B1 连续活跃超 12 分钟自动撤退（`DEFAULT_B1_RETREAT_SEC=720.0`，`AGENT_DISPATCH_B1_RETREAT_SEC` 可配，reply/恢复重置计时）；B2 `reviewing` 不收尾撤退，异常仍 `notify_user`。
- macOS 隔离副本优先 APFS 克隆失败回退 copytree；`research` 纯只读免拷贝免写锁；大非 Git 基线外置 `work/<id>/baseline.json`；`model_wait_sec` 已记录。

## 二、生效中决策与已知坑点
- 仅支持 Pi；写任务 B1 隔离副本+单写者，同仓排队自动出队；research 只读无需写锁。
- 默认别名 `wbg/wb/op/ds`，顺序 `wbg wb op ds`；付费渠道调用前必须当前任务+渠道+准确版本审批，旧 routes 不豁免付费，直接指定付费先问；切模型清旧批；锁定免费渠道不跨渠道。
- 动态族 `flash/pro/hy` 选起点渠道最高数字稳定版并全程锁定；跨渠道只认精确同款或可信版本证据等价映射，缺证据/显示名漂移拒绝。
- 只切渠道故障（池空/额度/认证/下架/限流/超时/5xx/空响应/`UND_ERR_SOCKET` 等）；不误切工具/编译/文件不存在/取消/权限/上下文/审查超时；先断连重试成功后清旧错误。
- 付费暂停保存阶段与隔离指纹，批准后按原阶段续接；审查超时/环境错误不盲目返工或切渠道；运行时依赖 `~/Workspace/skills/oil-bug-fix` 与 `oil-code-review`。
- 台账以本地源码与测试为准。

## 三、下一步入口
- 720s 改造已本地验证；重启共享 daemon，并在 Codex / AGY 重载 MCP 使新工具说明生效。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-23 | 待提交 | 单次 wait 上限 240s→720s，对齐双端 780s 宿主超时与 B1 12 分钟撤退。 |
| 2026-12-23 | 已提交 | 默认 thinking=low；B2 默认异构主审 kimi-k3.1-pro → 备选 minimax-m4，不串味 B1。 |
| 2026-12-23 | 3e93769 | P6 审查隐患修复 + 耗时/Token 优化；全量 191 项通过。 |
| 2026-12-23 | 1fc7c93 | 落地同模型 Provider 故障转移与独立审查返工修复。 |
| 2026-12-22 | 2df280b | 调度器并发/隔离验证/自动恢复修复。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| 等待/撤退单测 | 2026-12-23 | supervisor 21项 | `python3.12 -m unittest test_wait_supervisor` | 21/21 通过 |
| 全量测试 | 2026-12-23 | 7套205项 | `python3.12 -m unittest`（PYTHONPATH=tests） | 202/205；3 项需真实 sandbox-exec，本嵌套沙箱 `sandbox_apply` 不可用 |
| 静态检查 | 2026-12-23 | src+tests+tools | AST compile 全部文件 | 通过 |
