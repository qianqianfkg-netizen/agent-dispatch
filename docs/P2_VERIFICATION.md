# P2 报告：一次派活、同模型自动切换与续接

日期：2026-12-20 · 状态：**P2 调度器原型与验收通过（模拟全链路 + 真实 Pi 隔离冒烟）**

## 一、交付内容

- `src/agent_dispatch/scheduler.py`：P2 本地调度器核心（标准库）。
  - 任务记录：任务号、项目、用户原话、验收标准、任务类型、允许范围、执行器、模型、锁定 Provider / Provider 顺序、会话号、当前步骤、最近成功操作、实际 Provider/模型、切换轨迹（`switch_trail`）、预算内已试 Provider、运行期跳过记录。
  - A 的五个操作（经 MCP 单工具 `agent_dispatch`）：`dispatch` 派活、`wait` 等关键事件、`reply` 回答 Pi 提问或选择阻塞决策、`get` 查询、`cancel` 取消。
  - 选路规则：锁定 Provider+模型严格使用该组合（不可用只给原因和选项，不自动换）；只给模型或允许切换时按配置的同模型 Provider 顺序尝试；精确核对 `pi --list-models` 的 `provider + 精确模型 id`（同名别名不算等价）；`workbuddy` / `workbuddy-global` 先问 Hub 只读查询（`wb-pool-status`），已知整池不可用直接跳过，未启动 Pi、不发请求。
  - 默认路由：Flash `workbuddy-global → workbuddy → opencode-go`；Pro `workbuddy → opencode-go`；HY `workbuddy-global → workbuddy`（不同名 `hy4-flash` 不自动视为等价）；GPT 仅 `openai-codex`。付费兜底（`deepseek/deepseek-flash` 等）只作为选项列出，未获 A 明确授权前绝不调用。
  - 两层切换各一次：Hub 负责同一 Provider 内账号轮换；调度器按整池结果切 Provider，每个候选 Provider 最多尝试一次，不回头循环。
  - 会话续接：切 Provider 时以 `--session <原会话>` 重启 Pi RPC，发送「续接」提示（附最近成功操作与「不要重复已完成的操作」约束，不重放原用户提示）；校验 Pi `message_end` 中的实际 Provider/模型与要求一致，不一致立即失败（不静默换模型）。
  - 中断判定：只有 `agent_settled` 且未中止、无错误、有非空最终回复且实际模型校验通过才算完成；进程退出/缺最终事件/空结果视为中断并进入有限切换，不把「请求收到/单轮结束/进程退出」当成功。
  - 全渠道不可用：返回 `blocked_needs_decision`，选项含 `wait_recovery`（最早可重试时间）、`change_model`、`authorize_paid:...`（仅列出本地已授权模型目录中存在者）；未授权前零请求、零扣费；`reply` 可选后续派。
- `src/agent_dispatch/mcp_server.py`：MCP stdio 入口（单工具 `agent_dispatch`），支持 `--state-dir` / `--config`；任务摘要 JSON 落盘。
- `tests/fake_pi.py` + `tests/test_p2_scheduler.py`：确定性 fake Pi（无网络）+ 隔离 Hub 沙箱（`/tmp` 脱敏假账号）验收。

## 二、验收证据

### 1) 确定性全链路验收（2026-12-20）

命令：`/Users/qianqian/.local/bin/python3.12 tests/test_p2_scheduler.py`

结果：**4/4 通过**

| 用例 | 断言要点 |
|---|---|
| 第一家整池不可用 → 第二家成功（经 MCP 一次 `dispatch`） | Hub 沙箱 `workbuddy-global` 3 账号账号级耗尽、`workbuddy` 正常；调度器跳过第一家，仅启动 `workbuddy`（fake Pi start 次数 1，provider=workbuddy，model=deepseek-v4.1-flash）；任务完成、返回最终文本、真实会话号；`write-target.txt` 仅一行 `write`；状态目录仅 1 个任务文件（A 只派一次） |
| 运行期 Provider 切换（同会话续接、模型不变、写入一次） | 第一家 `workbuddy-global` 写入一次后报整池不可用；调度器切到 `workbuddy`（仅 2 次启动，`switch_trail` 1 条），第二次启动带 `--session <原会话>`，模型仍为 `deepseek-v4.1-flash`；续接提示不含原用户提示且要求不重复已完成操作；`write-target.txt` 只有一行（写入只发生一次）；`last_successful_operation.tool=write` |
| 全部授权渠道不可用 | `workbuddy-global`/`workbuddy` 均池不可用且 `opencode-go` 未授权/不在目录 → `blocked_needs_decision`；fake Pi 零启动（零扣费）；选项含 `wait_recovery`（带最早重试时间）、`change_model`、`authorize_paid:deepseek:deepseek-flash`；仅当 A `reply` 明确授权后才调用 `deepseek/deepseek-flash` 并完成 |
| 锁定 Provider 不可用不自动回退 | `provider=workbuddy-global` 不可用时 `blocked_needs_decision` 且 `decision.locked=true`，选项只有 `wait_recovery` / `change_model`，无自动换 Provider、无 fake Pi 启动 |

### 2) 真实 Pi 进程 + 隔离环境加载新版 Hub 冒烟 / 联合验收（2026-12-20）

隔离方式：Pi 包装脚本 `pi --no-extensions -e /Users/qianqian/Workspace/plugins/pi-workbuddy-hub/src/index.ts`（只加载自维护仓新版 Hub，不加载旧安装副本）；`WORKBUDDY_PLUGIN_DATA_DIR=/tmp/adp2-live/hub-data`（只有指向真实 `auth.cn.json`/`auth.global.json` 的只读软链，无 pool.json/无账号池副本）；Pi 会话目录隔离在 `/tmp/adp2-live/sessions`；任务目录 `/tmp/adp2-live/project`；不触碰 `~/.codex`/Antigravity 配置。

- 经 MCP 一次 `dispatch`（`model=deepseek-v4.1-flash`，默认路由）；结果：`status=completed`，`current_provider=workbuddy-global`，`actual_provider=workbuddy-global`，`actual_model=deepseek-v4.1-flash`，`session_id=01a2926e-c73b-7188-8b1b-29762c6f72aa`，`result=DONE:P2LIVE-OK`；`/tmp/adp2-live/project/write-target.txt` = `P2LIVE-OK`（一次执行）；Pi 会话文件真实存在（隔离目录），会话内工具调用为 `write` + `bash` 校验（`wc -l -c write-target.txt && cat write-target.txt`）。任务快照见 [p2/live-task.json](p2/live-task.json)、输出见 [p2/live-output.txt](p2/live-output.txt)。
- 说明：真实进程内未强行触发 Provider 切换（避免干扰真实账号/产生额外调用）；运行期切换、跳过不可用 Provider、付费未授权阻断、锁定不回退由上面的确定性 fake Pi + 沙箱 Hub 用例验收。真实账号池未被本次冒烟修改（隔离 Hub 数据目录没有 pool.json；运行中 `~/.pi/agent/workbuddy/pool.json` 的变动来自当前 Pi 会话自身的正常调用）。
- 注意：真实模型调用产生一次 `workbuddy-global/deepseek-v4.1-flash` 请求（现有已授权免费/额度内渠道，未触发付费渠道）。

## 三、未验证项 / 交接备注

- **正式加载源尚未切换**：日常 Pi 仍加载 `~/.pi/agent/npm/node_modules/pi-workbuddy-hub` 旧副本；按用户要求，P2 通过后再申请切换正式加载来源（备份 + 回退方案）。
- **真实 Provider 运行中切换**：仅用 fake Pi 确定性验证会话续接与写入一次；真实 Pi 进程的 `--session` + 换 Provider 续接未以「强制一家真实 Provider 失败」的方式实测（避免影响真实账号）。
- **MCP server 进程重启**：任务摘要落盘可查（`get` 读取历史快照），但运行中的 Pi RPC 句柄在调度器进程内；调度器进程被杀后不会自动接管正在运行的任务（重启/接管归 P5/P4 处理）。
- 未做 P3 的独立审查与返工（P3 阶段实现）；P2 成功判定仅校验 Pi 最终回复非空与实际模型一致，尚未有独立验收器。

## 四、下一步

1. 请用户授权切换 Pi 正式加载的 Hub 来源（备份旧副本 → 指向自维护仓，保留回退），或按用户安排后续处理。
2. 按 PLAN 进入 P3（Bug 修复 Skill、独立 B2 审查、默认返工、两轮无进展暂停）。
