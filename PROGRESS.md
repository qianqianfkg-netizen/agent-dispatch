# PROGRESS.md — Agent Dispatch 当前状态快照

> 动态台账，非追加日志。长期规则见 [AGENTS.md](AGENTS.md)，全局规范见 [../../RULES.md](../../RULES.md)。
> 状态头：`更新: 2026-12-20` | `代码基线: 4ad6f3e` | `工作树: clean` | `活跃任务: P3 第二次整改完成，待独立复审（未进入 P4）`

## 一、当前基线
- P3 第二次整改完成：修复会话先校验后下发、返工无改动/快验失败禁止完成、暂停选项严格限制、验证沙箱防绝对路径污染、审查结论严格解析、允许范围执行与 A 决策、Skill 缺失/不可读预检；同步修删除识别、改动归属、内容指纹、提前标记完成。证据 `docs/P3_VERIFICATION.md`。
- 真实 Pi 隔离全流程正向证据复用 `p2-9e5ade35`（修复→NEEDS_CHANGES→返工→PASS）；本轮未调用模型、未产生费用。
- 正式加载源：Pi 的 `pi-workbuddy-hub` 已指向自维护仓（旧副本 `.bak-20261220-155800`，回退见 `docs/HUB_SWITCH.md`）；真实账号池未试改。
- Codex 两项权限放宽收回清单：`docs/P0_MCP_VERIFICATION.md` 第七节（等正式调度器上线后执行）。

## 二、生效中决策与已知坑点
- 所有有代码改动的任务均走隔离快验 + 只读 B2 审查；bugfix 额外加载 `oil-bug-fix`；Skill 缺失/不可读派活前直接失败且不记录加载成功。
- 启动 Pi 先 `get_state` 校验会话身份再下发 prompt（异常零下发零写入）；B2 会话必须全新独立；返工/切 Provider 续接 sessionId 必须一致。
- 快验在 `/tmp` 副本 + macOS sandbox-exec（写仅限副本）执行；无改动分支对返工/快验失败一律暂停，不标记完成；`completed` 仅在 `_finalize` 通过后写入。
- 暂停仅接受 decision.options 中列出的选项（拒绝 change_model 等未提供项）；越界改动暂停 `scope_expansion_required` 等 A 决策；审查 verdict 必须首行严格唯一匹配。
- 付费渠道未获 A 明确授权绝不调用；切 Provider 只走精确同名模型；桌面端 MCP 调用需宿主审批。

## 三、下一步入口
- 将本次 P3 第二次整改提交交独立复审；复审通过后再按 PLAN 进入 P4，不提前进入 P4。

## 四、近期里程碑
| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-20 | 待提交 | P3 二次整改：7 项问题 + 4 项同步修复；反向测试 24/24 + P2 回归 4/4；复用真实 Pi 正向证据。 |
| 2026-12-20 | 0fe5fc2 | P3 第一次整改（快验门禁/隔离、全任务审查、越界读取、暂停决策、会话身份）提交待复审。 |
| 2026-12-20 | 8d5935b | P3 初版（fake 夹具）；后续独立审查 NEEDS_CHANGES。 |
| 2026-12-20 | ff7603c | Hub 正式加载源切换并验证（备份与回退见 `docs/HUB_SWITCH.md`）。 |

## 五、最近实测基线
| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P1 Hub | 2026-12-20 | `/tmp` 沙盒 | `npm run unittest`；`tsc --noEmit`；`npm run checkbins` | 22/22；类型/语法通过 |
| P2 调度器 | 2026-12-20 | `/tmp` 沙盒 | `python3.12 tests/test_p2_scheduler.py` | 4/4 通过 |
| P3 调度器 | 2026-12-20 | 隔离 git 夹具 + fake Pi | `python3.12 tests/test_p3_scheduler.py` | 24/24 通过 |
| P3 真实 Pi 全流程 | 2026-12-20 | 隔离 session/项目 + 真实 Pi | MCP dispatch once + wait（`/tmp/adp3-live5`） | completed，NEEDS_CHANGES→返工→PASS（本轮复用） |
