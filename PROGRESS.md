# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-20` | `代码基线: 458fb86` | `工作树: clean` | `活跃任务: P3 范围/基线/差异修复复核通过，准备进入 P4`

## 一、当前基线
- P3 范围识别、内存基线正文、相对基线差异与敏感路径过滤已由 `p3_evidence.py` 实现并有 8 条专项回归。
- 复核（Pi 宿主，非 Codex 嵌套沙箱）：`test_p2_scheduler` 4/4、`test_p3_evidence` 8/8、`test_p3_scheduler` 33/33 全部通过；此前 Codex 宿主 2/4、8/33 为宿主嵌套 sandbox 限制，不是代码缺陷。详见 `docs/P3_VERIFICATION.md` 第六节。
- 正式加载源：Pi 的 `pi-workbuddy-hub` 已指向自维护仓（旧副本 `.bak-20261220-155800`，回退见 `docs/HUB_SWITCH.md`）；真实账号池未试改。
- Codex 两项权限放宽收回清单：`docs/P0_MCP_VERIFICATION.md` 第七节（等正式调度器上线后执行）。

## 二、生效中决策与已知坑点
- 范围优先使用相对路径数组。不能解析的文字在执行前暂停，越界改动在快验前暂停。基线正文仅存于内存，无法还原差异时不放行。
- 快验在 `/tmp` 副本 + macOS `sandbox-exec` 执行；状态 `unconfigured/isolation_unavailable/cannot_start/failed/passed` 分别处理，无隔离能力暂停不降级；无改动但配置了快验失败同样不完成。
- 启动 Pi 先 `get_state` 校验会话再下发；每次启动执行器前重检对应 Skill 可读；B2 会话必须全新独立；返工/切 Provider sessionId 必须一致。
- `completed` 仅在 `_finalize` 通过后写入；暂停仅接受 decision.options 中列出的选项；审查 verdict 必须首行精确 canonical 且全文唯一。
- `continue_rework` 仅允许额外一轮（累计 `rework_rounds` 不清零，`rework_history` 保留各轮证据）；付费渠道未授权绝不调用；切 Provider 只走精确同名模型。

## 三、下一步入口
- P3 修复已确认无问题并提交；下一步按 PLAN 进入 P4（提问/审批/卡住反馈与本地通知）。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-20 | 待提交 | P3 范围/基线/差异修复复核通过（新增 evidence 8/8；Pi 宿主 P2 4/4、P3 33/33 全通过）；准备进入 P4。 |
| 2026-12-20 | 458fb86 | P3 三次整改：8 项问题修复 + 反向测试 33/33 + P2 回归 4/4；复用真实 Pi 正向证据。 |
| 2026-12-20 | 4ad6f3e | P3 二次整改（先校验会话、暂停白名单、验证沙箱、严格解析、允许范围与 Skill 预检）。 |
| 2026-12-20 | 0fe5fc2 | P3 一次整改（快验门禁/隔离、全任务审查、越界读取、暂停决策、会话身份）。 |
| 2026-12-20 | 8d5935b | P3 初版（fake 夹具）；后续独立审查 NEEDS_CHANGES。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P1 Hub | 2026-12-20 | `/tmp` 沙盒 | `npm run unittest`；`tsc --noEmit`；`npm run checkbins` | 22/22；类型/语法通过 |
| P2 调度器 | 2026-12-20 | 隔离 `/tmp`（Pi 宿主） | `python3.12 tests/test_p2_scheduler.py` | 4/4 通过 |
| P3 调度器 | 2026-12-20 | 隔离 `/tmp`（Pi 宿主） | `python3.12 tests/test_p3_scheduler.py` | 33/33 通过 |
| P3 范围/基线/差异回归 | 2026-12-20 | 隔离 Git、fake Pi | `TMPDIR=/tmp python3.12 -B tests/test_p3_evidence.py` | 8/8 通过 |
| P3 真实 Pi 全流程 | 2026-12-20 | 历史记录 | `docs/p3/live-task.json` | 原版本返工通过，本次未重跑 |
