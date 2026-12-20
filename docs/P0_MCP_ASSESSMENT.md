# P0 补充评估：统一 MCP 接入本地调度器的可行性

日期：2026-12-20 · 状态：**评估完成，待用户确认补充验证项后再进入 P1**

## 一、需求与结论

用户要求：Codex 与 AGY 采用**一致架构**——A 通过宿主支持的本地 MCP 接口连接独立调度器，由调度器在自身获授权的环境中统一调用 Pi；新项目**不默认依赖 `BypassSandbox`**、不扩大宿主权限；同时补验用户实际使用的 ChatGPT 桌面端能否派活。原有 `oil-delegate` 工作流保持不变。

**结论：方案可行，两个宿主的 MCP 入口都已验证到「能加载服务器并经宿主发起工具调用」这一步，但都需要补齐「桌面端 + 审批」的实际验证。**

| 宿主 | 配置入口 | 本轮实测到的程度 | 还未验证 |
|---|---|---|---|
| Codex（CLI 无头） | `~/.codex/config.toml` 的 `[mcp_servers.<name>]`（本轮用命令行 `-c` 临时注入，未改配置文件） | 临时 MCP 服务器被成功加载；`--approve-for-me` 自动审批后工具调用成功；MCP 子进程不受 Codex 终端沙箱限制（可写 `$HOME` 根目录、可联网）；成功调用 Pi 并返回标记、真实会话 `01a2924b-400d-7449-b07b-2de7e7a0cbf2`、`workbuddy` / `deepseek-v4.1-flash` | ChatGPT 桌面端（用户实际入口）能否加载并通过审批调用同一工具 |
| AGY（Antigravity 桌面 + agentapi） | `~/.gemini/config/mcp_config.json` 的 `mcpServers`（stdio：`command` / `args` / `env`） | 临时加入全局配置后，language_server 立即拉起 MCP 服务器并生成工具声明文件（`~/.gemini/antigravity/mcp/<server>/<tool>.json`）；新对话能看到该工具并发出 `call_mcp_tool`（`ServerName=adp0_probe`, `ToolName=probe_dispatch`） | 该工具调用停在权限环节（`status=9`，等待批准/授权），未真正执行；需在桌面端批准一次或设计授权方式后复核 |

补充事实：
- Codex CLI 在 `approval_policy="never"` 下会直接拒绝 MCP 工具调用（`MCP tool call requires approval, but approval policy is never`）；`--approve-for-me` 时会自动审批并成功执行。桌面端预计走审批弹窗或自动审批配置，需要实测确认。
- AGY 的终端沙箱设置 `enableTerminalSandbox: true` 保持不变；MCP 服务器由 language_server 直接拉起、不走 `run_command`，因此从机制上绕开了终端沙箱的网络限制，这正好满足「不依赖 BypassSandbox」。
- 本轮临时加入的 AGY MCP 配置已**原样恢复**（`~/.gemini/config/mcp_config.json` 恢复为 0 字节）；临时服务器进程已终止，`~/.gemini/antigravity/mcp/adp0_probe/` 已清理。Codex 配置未改。
- Codex 的现有放宽配置（`writable_roots` 含 `~/.pi`、`~/.oil-delegate`，`network_access = true`）暂时保留、本轮未再扩大；待 MCP 调度器验证可用后再评估撤销。
- 本轮已确认 MCP 服务器在 Codex 侧位于终端沙箱之外；AGY 侧由 language_server 拉起（不是 `run_command`），预期同样不受终端沙箱限制，待工具调用获批后实测确认。

## 二、建议的统一架构（P0 补充验证范围）

```
A（Codex 桌面端 / Antigravity 桌面端）
   │  宿主支持的 MCP stdio 工具调用（新对话 / 审批一次）
   ▼
本地调度器（独立进程，持有任务状态；不依赖宿主终端沙箱）
   │  Pi RPC（独立进程组，默认使用 ~/.pi/agent 与 ~/.workbuddy 授权）
   ▼
Pi（workbuddy/deepseek-v4.1-flash，可切模型 / Provider）
```

- 一个调度器脚本同时被两个宿主以 MCP stdio 方式拉起；任务状态落盘（任务号、阶段、会话、写入范围、最近事件），进程重启或宿主换窗口后可按任务号查询。
- MCP 工具按「短小、单一职责」设计（如 `dispatch_task` / `get_task` / `answer_question` / `cancel_task` / `wait_event`），方便宿主审批与后续 Skill 约束；A 只通过工具与调度器交互，不再拼 shell 命令。
- 调度器进程由宿主拉起，但**不会**继承宿主的终端沙箱限制；它使用当前用户正常权限运行 Pi，不额外扩大任何宿主设置，也不需要 `BypassSandbox`。
- 不需要改动现有 `oil-delegate`；新 Skill 后续放 `~/Workspace/skills/agent-dispatch/`。

## 三、需要补充的 P0 验证项（建议按序执行）

| 编号 | 验证项 | 通过判据 | 备注 |
|---|---|---|---|
| V1 | 最小 MCP 调度器原型（stdio）：`dispatch_readonly` + `get_task`，内部通过 Pi RPC 启动 Pi 并落盘任务状态 | 调度器可被宿主拉起；调用返回任务号；状态文件可查询；Pi 使用 `~/.pi/agent` 真实会话与 `workbuddy/deepseek-v4.1-flash` | 只做 P0 验证用最小实现，不提前做 P1/P2 功能 |
| V2 | AGY 桌面端 MCP 派活（用 `agentapi` 新建对话） | 新对话出现调度器工具；在桌面端批准一次工具调用后，AGY 收到正确标记、真实 Pi 会话、Provider 与模型；**全程不用 `BypassSandbox`**、不改 `enableTerminalSandbox` | 需临时改 `~/.gemini/config/mcp_config.json`（先备份，验完恢复）；需要用户在 Antigravity 弹窗里批准一次或明确授权该工具 |
| V3 | Codex 桌面端（我实际用的 ChatGPT App）MCP 派活 | 在 ~/.codex/config.toml 零改动或用临时测试配置下，桌面端对话能调用同一调度器工具并拿到正确标记 + 真实 Pi 会话 + Provider/模型 | 桌面端无法用 osascript 自动化（本机未授权辅助访问），需要用户手动发一条消息完成一手验证 |
| V4 | 审批与拒绝边界 | 拒绝/不批准工具调用时：不产生 Pi 会话、不写入任何文件；批准后只执行一次 | 同步观察两宿主的审批提示形式 |
| V5 | 在 MCP 链路上重跑 0.3 核心场景 | 受限写入 → 原会话续读 → 提问/回复 → 取消，结果与直连探针一致；不依赖 `BypassSandbox`、不扩大权限 | 可在调度器里复用 `tools/p0_probe.py` 的 RPC 逻辑 |
| V6 | 桌面端三状态（等待 / 切窗口 / 对话结束） | 等待时能通过工具拿到结果；切窗口不影响后台执行；对话结束后按任务号可重新查询；明确哪些情况需要本地通知 | 桌面端无法主动唤醒时写入限制说明 |
| V7 | 回滚与收敛 | 移除 MCP 配置并恢复备份后两宿主正常；随后再评估是否撤销 Codex 的 `writable_roots` / `network_access` 放宽 | 撤销前需 MCP 调度器路径验证通过 |

**建议先做 V1 + V2 + V3 + V5**：能一次回答「两个桌面端是否都能经 MCP 对接统一调度器并真实派活」。通过后再进入 P1；若桌面端存在宿主策略阻塞，记录具体限制与可选方案，不绕过。

## 四、风险与注意点

1. **审批是必经环节**：Codex 与 AGY 都会对 MCP 工具调用要审批/授权（Codex `never` 直接拒绝、`approve-for-me` 才放行；AGY 未授权 MCP 工具停在等待）。这是正常的安全边界，不能通过修改策略绕过；后续把「一次授权/自动审批策略」作为安装时的用户选择项。
2. **桌面端一手验证需要用户参与**：本机未给终端/脚本授予 macOS 辅助访问权限，ChatGPT 桌面端无法脚本化。V3 需要用户手动发一条测试消息（或明确授权辅助访问）。
3. **宿主重启/加载**：AGY 的 language_server 能热加载 `mcp_config.json` 并拉起 MCP 服务器；Codex 桌面端是否需重启 ChatGPT App 尚未确认（V3 会记录）。配置改动都要备份可回滚。
4. **长任务与 MCP 调用生命周期**：宿主一次工具调用可能设置超时/后台化；调度器需要立即返回任务号 + 单独 `wait_event` / `get_task` 查询，避免长任务拖死工具调用。
5. **单写者与状态持久化**：MCP 服务器进程可能被宿主按会话重启，调度器必须把任务状态落盘，并保证同一仓库同一时间只有一个写入者。

## 五、仍待用户确认的选择

1. 是否同意按第三节做补充 P0 验证（先做 V1 + V2 + V3 + V5）；其中 V2 需要临时写入 `~/.gemini/config/mcp_config.json`（备份后验证、验完恢复），V3 需要在 ChatGPT 桌面端手动发一条测试消息或明确授权辅助访问。
2. Codex 现有 `writable_roots` / `network_access` 放宽按之前答复暂时保留；等 MCP 调度器验证通过后再评估是否撤销。
