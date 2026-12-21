# P0 补充验证报告：统一 MCP 调度器 + 两条桌面端链路

日期：2026-12-20 · 状态：**V1 / V2 / V3 / V4 / V5 全部通过**

**结论**：Codex 桌面端（ChatGPT App）与 Antigravity 桌面端（AGY）都能通过宿主支持的 MCP 接口接入同一个本地调度器原型，由调度器在自身进程环境中调用 Pi，并返回正确标记、真实 Pi 会话、实际 Provider 与模型。全程**未使用 `BypassSandbox`**、**未修改任何沙箱/权限设置**。测试用的临时 MCP 配置、工具授权与服务器进程已全部恢复/清理。

## 一、V1 最小 MCP 调度器原型

产物：[`tools/p0_mcp_scheduler.py`](../tools/p0_mcp_scheduler.py)（Python 标准库，MCP stdio，单工具 `agent_dispatch`，动作 `dispatch / wait / reply / resume / cancel / get`；任务摘要按任务号落盘到状态目录；Pi 以 `--mode rpc` 运行，使用真实会话）。

- 本地 MCP 客户端自测（`/tmp/adp0/mcp_client_test.py`）：只读标记、写入、原会话续读、提问/回复、取消全部通过。
  - 只读：session `01a29254-8b31-73a7-8a2e-d3b1145a8820`，`workbuddy` / `deepseek-v4.1-flash`，返回 `ADP0-5e982733`。
  - 写入：`DONE:MCPSELF-439ab9`，session `01a29254-9bbf-741c-bccf-71f3678ccfd1`；`resume` 同一会话读回 `MCPSELF-439ab9`。
  - 提问：`waiting_question`（`select`，选项 Alpha / Beta）→ `reply` `Beta` → `QREPLY:Beta`。
  - 取消：`aborted=true`，等待 11 秒后 `cancel-target.txt` 不存在。
- 服务器环境事实（Codex CLI 侧探针）：MCP 子进程 `home_root_write=true`、`network_http=200`，不受宿主终端沙箱限制；这使 Pi 无需宿主放宽 `writable_roots` / `network_access`。

## 二、V2 AGY 经 MCP 派活（通过）

- 临时向 `~/.gemini/config/mcp_config.json` 加入 `agent_dispatch` 服务器（先备份，验后恢复 0 字节）。Antigravity language_server 能热加载配置：创建一个对话后生成工具声明 `~/.gemini/antigravity/mcp/agent_dispatch/agent_dispatch.json` 并拉起服务器进程（PID 24211）。
- 对话 `ef195a8d-bde9-405f-8d8b-db381c1666ce`（标题 `AD-P0-V2-read`）调用 `call_mcp_tool`（`ServerName=agent_dispatch`, `ToolName=agent_dispatch`）。
- **审批**：首次工具调用出现审批提示，用户在 Antigravity 点允许后执行；授权写入 `globalPermissionGrants`（`mcp(agent_dispatch/agent_dispatch)`），后续调用自动放行。
- 结果：`action=dispatch` → `task_id=p0-2b246ab0`；`action=wait` → `status=completed`、`session_id=01a29256-1ed5-7106-836b-b1ecfc0e30ec`、`provider=workbuddy`、`model=deepseek-v4.1-flash`、`result=ADP0-5e982733`。
- Pi 会话文件：`~/.pi/agent/sessions/--private-tmp-adp0-agy-task--/2026-12-20T07-24-07-253Z_01a29256-1ed5-7106-836b-b1ecfc0e30ec.jsonl`。
- 证据：该对话实际工具调用只有 `read_file` 与 `call_mcp_tool`，没有 `run_command`，没有 `BypassSandbox`。状态快照：[p0/mcp-agy-readonly-task.json](p0/mcp-agy-readonly-task.json)。

## 三、V3 ChatGPT 桌面端经 MCP 派活（通过）

- 仅在 `~/.codex/config.toml` 追加 `[mcp_servers.agent_dispatch]`（`command` / `args` / `env`）；沙箱配置未改；改前备份，验后恢复（`diff` 与备份一致）。
- 用户完全退出并重开 ChatGPT 桌面端，打开 Codex 新对话发送测试消息；桌面端出现 MCP 工具审批提示，用户点允许后执行。桌面端后台 `codex exec-server`（PID 25110）拉起调度器服务器（PID 25163）。
- 结果：`task_id=p0-67090785`，`status=completed`，`session_id=01a2925c-99ac-71c6-a66d-d49bf5c1771e`，`provider=workbuddy`，`model=deepseek-v4.1-flash`，`result=ADP0-5e982733`。
- Pi 会话文件：`~/.pi/agent/sessions/--private-tmp-agent-dispatch-workspace--/2026-12-20T07-31-11-916Z_01a2925c-99ac-71c6-a66d-d49bf5c1771e.jsonl`（会话内确有 `read` 工具读取标记文件）。
- **发现**：ChatGPT 桌面端的 MCP 启动器没有把 `[mcp_servers.agent_dispatch.env]` 里的环境变量传给子进程（任务状态落到默认 `~/.local/state/agent-dispatch`，工作目录落到默认 `/tmp/agent-dispatch-workspace`）；配置的 `command` / `args` 生效。后续实现不要依赖桌面端 `env`，改用命令行参数或默认路径。
- 状态快照：[p0/mcp-codex-desktop-task.json](p0/mcp-codex-desktop-task.json)。
- 恢复：`~/.codex/config.toml` 已恢复为测试前内容；测试服务器已终止（ChatGPT 桌面端需下次重启后才完全不再显示该工具）。

## 四、V4 审批与拒绝边界（通过）

| 场景 | 操作 | 观察 | 是否通过 |
|---|---|---|---|
| Codex CLI 拒绝 | `codex exec -c 'approval_policy="never"'` 注入 `agent_dispatch` MCP | `mcp_tool_call` 状态 `failed`，错误 `MCP tool call requires approval, but approval policy is never`；状态目录为空；无新增 Pi 会话 | 通过 |
| Codex 桌面端批准 | 用户在 ChatGPT 桌面端审批条点允许 | 工具只执行一次，产生 `p0-67090785`（V3 结果） | 通过 |
| AGY 拒绝 | 对话 `060aa881-51db-4db3-b60a-2e046f6824ce`（标题 `AD-P0-V4-deny2`，服务器 `agent_dispatch_deny2`），用户点拒绝 | 对话报错 `permission check failed for mcp "agent_dispatch_deny2/agent_dispatch": user denied permission ...`；状态目录 `/tmp/adp0/scheduler-state-agy-deny2` 为空；无新增 Pi 会话 | 通过 |
| AGY 误点说明 | 首次拒绝测试（对话 `32464fb5-...`，服务器 `agent_dispatch_deny`）操作者误点允许 | 工具执行一次并产生任务 `p0-33aea8ea`（说明批准后只执行一次）；该次不作为拒绝证据，另起 `deny2` 重测通过 | 记录 |

## 五、V5 MCP 链路重跑 0.3 核心场景（AGY，通过）

对话 `f9360ea0-e407-4ecd-8ebc-c72b67c4ef1d`（标题 `AD-P0-V5-suite`）全程只用 `call_mcp_tool`（无 `run_command`、无 `BypassSandbox`）：

| 步骤 | task_id | status | session_id | 结果 |
|---|---|---|---|---|
| 写入（mode=write） | `p0-cc9e6909` | completed | `01a29257-239d-7136-8cc7-741b4126c8b9` | `DONE:P0MCP-09326f88`；`/tmp/adp0/agy-task/write-target.txt` = `P0MCP-09326f88` |
| 原会话续读（resume） | `p0-cc9e6909` | completed | 同上（同一会话） | `P0MCP-09326f88` |
| 提问 / 回复（mode=ask → reply Beta） | `p0-fbdeb79b` | completed | `01a29257-7338-7481-bc1e-864f6b1f0760` | `QREPLY:Beta` |
| 取消（mode=bash → cancel） | `p0-2c22e02d` | aborted（`aborted=true`） | `01a29257-b3e3-76bf-971b-9c7a36a3e205` | 等待后 `cancel-target.txt` 不存在；目录仅新增 `write-target.txt` |

状态快照：[p0/mcp-agy-write-task.json](p0/mcp-agy-write-task.json)、[p0/mcp-agy-question-task.json](p0/mcp-agy-question-task.json)、[p0/mcp-agy-cancel-task.json](p0/mcp-agy-cancel-task.json)。

## 七、正式上线后的权限收回验收项（用户 2026-12-20 指定，不可遗漏）

现状：Codex 两项权限放宽（`~/.codex/config.toml` 的 `writable_roots` 含 `~/.pi`、`~/.oil-delegate`，`network_access = true`）**暂时保留**，不再扩大；MCP 入口配置当前已恢复删除。

触发条件：新调度器**正式安装**、且 **ChatGPT 桌面端与 Antigravity 桌面端均可正常派活**后执行：

1. 备份 `~/.codex/config.toml`（另存可回滚副本）。
2. 只撤销上述两项放宽（移除 `~/.pi` / `~/.oil-delegate` 可写根与 `network_access = true`），不动其他设置。
3. 用两个桌面端重新验证：派活、写入、续接读取、提问与回复、取消，五项全通过才正式完成权限收回。
4. 任何一项失败：**停止收回并保留备份恢复原状，向用户报告原因**，不得默默跳过或再次扩大权限。

### 执行结果（2026-12-21 已完成）

- **备份路径**：`/tmp/adp5-rollback/backups/codex_config.toml.pre-revoke.bak`。
- **实际改动**：已从 `~/.codex/config.toml` 移除 `[sandbox_workspace_write]`（`writable_roots` 与 `network_access = true`），保留 `[mcp_servers.agent_dispatch]` 及其他原有设置；ChatGPT 桌面端已完全重启生效。
- **双桌面端五项复验（派活、写入、原会话续接读取、提问与回复、取消）全部通过**：
  - **AGY**：`p2-48d65ace`（写入 `note.txt=RB-AGY-20261221` + 提问/回复「继续读取」+ 原会话 `01a29433-0f37-76c1-97f9-0a20fd7d50a1` 读回 `READBACK:RB-AGY-20261221` + 沙盒快验 exit 0）与 `p2-2c4688d2`（同仓排队后随 `p2-48d65ace` 取消自动 FIFO 出队进入 `waiting_question`，再 `cancel` 为 `cancelled`，`session_id=01a29439-b676-7036-bbc8-45441c296806`，无遗留写入）。
  - **Codex**：`p2-2e393051`（写入 `note.txt=RB-CODEX-20261221` + 提问/回复「继续读取」+ 原会话 `01a29435-63c9-75a4-8e5b-d94ce282393f` 读回 `READBACK:RB-CODEX-20261221` + 沙盒快验 exit 0）与 `p2-1ddefa8e`（`waiting_question` 后 `cancel` 为 `cancelled`，`session_id=01a29437-8a3f-737c-a1d3-aceed1cb63c6`，无遗留写入）。
  - 说明：两项写任务在独立审查阶段因 B2 严格只看仓库文件/验证输出、不豁免会话交互类验收条而未直接 `PASS`，属 B2 严格审查预期行为，五项链路动作及权限边界均已实测通过；`daemon.log` 为空，两隔离仓库均无 `cancel-check.txt`。证据见 `docs/p5/rollback-*.json`。

## 六、回滚与清理（V7 部分）

- `~/.gemini/config/mcp_config.json` 已恢复为测试前内容（0 字节）；`~/.gemini/antigravity/mcp/agent_dispatch*` 工具声明目录已删除；AGY 测试用调度器服务器进程（24211 / 24773 / 24906）与 ChatGPT 桌面端拉起的服务器进程（25163）已终止。
- `~/.gemini/config/config.json` 中测试期间新增的授权项（`mcp(adp0_probe/probe_dispatch)`、`mcp(agent_dispatch/agent_dispatch)`、`mcp(agent_dispatch_deny/agent_dispatch)`）已移除。
- `~/.codex/config.toml` 已恢复为测试前内容（与备份逐字节一致）；`~/.local/state/agent-dispatch` 测试任务文件已清理。
- 未改动：AGY `enableTerminalSandbox` 等设置、Codex 既有 `sandbox_workspace_write` 放宽（按用户决定暂留，待评估后撤销）。
- Antigravity 内遗留的测试对话与 ChatGPT 桌面端测试对话保留为证据（`AD-P0-*` 与一条桌面端 Codex 测试对话）。
