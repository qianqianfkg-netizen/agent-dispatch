# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-20` | `代码基线: 4ad6f3e` | `工作树: clean` | `活跃任务: P3 第三次整改完成，待独立复审（未进入 P4）`

## 一、当前基线
- P3 第三次整改完成（证据 `docs/P3_VERIFICATION.md`）：范围明确匹配且先查范围再快验；快验五态区分且无隔离能力不降级；无改动但快验无法执行不得完成；审查结论严格识别大小写/空格变体冲突；预先删除/同文件用户修改/重命名源归属修复；继续返工仅额外一轮并保留累计与各轮证据；每次启动执行器前重检 Skill。
- 测试：P3 33/33 + P2 回归 4/4；真实 Pi 正向证据复用 `p2-9e5ade35`，本轮未调用模型、未改宿主权限/沙箱。
- 正式加载源：Pi 的 `pi-workbuddy-hub` 已指向自维护仓（旧副本 `.bak-20261220-155800`，回退见 `docs/HUB_SWITCH.md`）；真实账号池未试改。
- Codex 两项权限放宽收回清单：`docs/P0_MCP_VERIFICATION.md` 第七节（等正式调度器上线后执行）。

## 二、生效中决策与已知坑点
- 范围仅精确全项目标记或显式路径/glob 放行；越界先暂停 `scope_expansion_required`，不执行快验/审查。
- 快验在 `/tmp` 副本 + macOS `sandbox-exec` 执行；状态 `unconfigured/isolation_unavailable/cannot_start/failed/passed` 分别处理，无隔离能力暂停不降级；无改动但配置了快验失败同样不完成。
- 启动 Pi 先 `get_state` 校验会话再下发；每次启动执行器前重检对应 Skill 可读；B2 会话必须全新独立；返工/切 Provider sessionId 必须一致。
- `completed` 仅在 `_finalize` 通过后写入；暂停仅接受 decision.options 中列出的选项；审查 verdict 必须首行精确 canonical 且全文唯一。
- `continue_rework` 仅允许额外一轮（累计 `rework_rounds` 不清零，`rework_history` 保留各轮证据）；付费渠道未授权绝不调用；切 Provider 只走精确同名模型。

## 三、下一步入口
- 将本次 P3 第三次整改提交交独立复审；复审通过后再按 PLAN 进入 P4，不提前进入 P4。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-20 | 待提交 | P3 三次整改：8 项问题修复 + 反向测试 33/33 + P2 回归 4/4；复用真实 Pi 正向证据。 |
| 2026-12-20 | 4ad6f3e | P3 二次整改（先校验会话、暂停白名单、验证沙箱、严格解析、允许范围与 Skill 预检）。 |
| 2026-12-20 | 0fe5fc2 | P3 一次整改（快验门禁/隔离、全任务审查、越界读取、暂停决策、会话身份）。 |
| 2026-12-20 | 8d5935b | P3 初版（fake 夹具）；后续独立审查 NEEDS_CHANGES。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P1 Hub | 2026-12-20 | `/tmp` 沙盒 | `npm run unittest`；`tsc --noEmit`；`npm run checkbins` | 22/22；类型/语法通过 |
| P2 调度器 | 2026-12-20 | `/tmp` 沙盒 | `python3.12 tests/test_p2_scheduler.py` | 4/4 通过 |
| P3 调度器 | 2026-12-20 | 隔离 git 夹具 + fake Pi + 进程内 mock | `python3.12 tests/test_p3_scheduler.py` | 33/33 通过 |
| P3 真实 Pi 全流程 | 2026-12-20 | 隔离 session/项目 + 真实 Pi | MCP dispatch once + wait（`/tmp/adp3-live5`） | completed，NEEDS_CHANGES→返工→PASS（本轮复用） |
