# P0 报告：Codex / AGY 到 Pi 的连通性实测

日期：2026-12-20 · 执行：Pi（模型 `workbuddy/deepseek-v4.1-flash`）· 状态：**P0 通过（补充 MCP 验证后）**

**一句话结论**：直连桥接曾得到「有条件通过」：AGY 直连依赖 `BypassSandbox: true`（其默认终端沙箱拦全部网络），且 Codex 只验证了无头 CLI、桌面端未测。随后按用户要求补做了统一架构验证（V1–V5）并全部通过：**ChatGPT 桌面端与 Antigravity 桌面端都能通过宿主 MCP 接口接入同一个本地调度器原型，由调度器在自身进程环境中调用 Pi**，拿到正确标记、真实 Pi 会话、实际 Provider 与模型（`workbuddy` / `deepseek-v4.1-flash`）；该路径**不使用 `BypassSandbox`**、不扩大宿主权限。详见 [P0_MCP_VERIFICATION.md](P0_MCP_VERIFICATION.md)。全程未改任何宿主沙箱/权限设置，未复制密钥；临时 MCP 配置与授权已恢复。

## 一、分步结果

| 步骤 | Codex → Pi | AGY → Pi |
|---|---|---|
| 0.1 环境画像 | 通过（记录前置配置） | 通过（记录沙箱限制） |
| 0.2 只读标记 | 通过（无头 CLI） | 有条件通过（`BypassSandbox: true`）；默认沙箱路径在「连接」环节失败，已留证据 |
| 0.3 受限写入 → 原会话续读 → 提问/回复 → 取消 | 通过（无头 CLI） | 通过（`BypassSandbox: true`） |
| 0.4 A 等待 / 切窗口 / 结束对话 | 通过（无头形态；桌面 App 形态未测） | 通过（依赖应用在线） |
| 桌面端经 MCP 对接调度器 | **未验证**（列入补充 P0 验证项 V2/V3） | **部分验证**（工具已加载并发起调用，停在权限审批） |

## 二、0.1 环境画像

### Codex

- **运行形态**：`codex-cli 0.179.0-alpha.5.1`，二进制 `/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`（不在 PATH，oil-delegate 通过 ChatGPT App 路径发现）。桌面 ChatGPT App 同时在运行；本轮验证用无头 `codex exec --json --skip-git-repo-check --cd <dir> -`，prompt 走 stdin。
- **工具入口**：shell 命令执行（`command_execution`）、文件读写等；自动化探测通过一条 `sh -c` 完成。
- **审批**：默认 `approval_policy=on-request` 时，非只读白名单命令会被拒（`Rejected("approval request failed")`）。无头调用显式加 `-c 'approval_policy="never"'` 后命令正常执行；沙箱策略仍为 `workspace-write`，没有使用 bypass 参数。
- **现有配置（`~/.codex/config.toml`，本轮未修改）**：`sandbox_mode = "workspace-write"`，`[sandbox_workspace_write] writable_roots = ["/Users/qianqian/.pi", "/Users/qianqian/.oil-delegate"]`、`network_access = true`，且 `Workspace` 与 `repos/agent-dispatch` 标记为 trusted。备份文件 `config.toml.bak-before-pi-writable-20261220-114115` 说明这两项可写根 / 联网项在本轮之前就已加入，属既有改动。
- **可写任务目录**：`--cd /tmp/adp0/codex-task` 下任务目录写入成功；`/tmp` 与 `/tmp/adp0/shared` 写入成功。
- **Pi 会话与锁目录**：Pi 配置目录 `~/.pi/agent`，默认会话目录 `~/.pi/agent/sessions/`，信任锁 `~/.pi/agent/trust.json.lock`（由 Pi 源码 `acquireTrustLockSync` 得出）；探针在 `~/.pi/agent` 写入成功（命中 `writable_roots`）。
- **模型网络**：Codex 沙箱内 `curl https://www.baidu.com` 返回 `200`（命中 `network_access = true`），Pi 调 `workbuddy` 模型成功。
- **阻塞判定**：无阻塞。但依赖两项既有宿主前提（`writable_roots` 两项 + `network_access`），以及无头调用加 `approval_policy="never"`。

### AGY

- **版本与入口**：Antigravity.app `2.42.0`；运行中的 language_server PID 1606（`--standalone --override_ide_name`），hub 信息在 `~/.gemini/antigravity/daemon/hub_50362.json`（httpPort 50362 + csrfToken）。**本机没有 `agy` 命令行**（oil-delegate `runners.md` 期望的 `agy -p ... --output-format json` 不可用）。本轮使用的可用入口是桌面应用 + `~/.gemini/antigravity/bin/agentapi`（`new-conversation` / `send-message` / `get-conversation-metadata`），需设 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN`（取自 hub 文件）。
- **工作目录**：agentapi 新建的对话以 `~/.gemini/antigravity/brain/<conversation-id>/scratch` 为默认 scratch 目录，run_command 在该目录执行。
- **可写任务目录**：`/tmp/adp0/agy-task` 写入成功、cwd 写入成功、`mkdir` 成功；`~/.gemini/antigravity` 写入失败；`~/.pi/agent` 写入成功。
- **Pi 会话与锁目录**：同上（`~/.pi/agent` 可写；验证时用 `--session-dir /tmp/adp0/agy-sessions` 隔离）。
- **网络**：默认 `run_command` 沙箱内 `https://www.baidu.com` = `000`，本机 `127.0.0.1:50399` = `000`（本机已起 HTTP 服务），全部被拦。设置文件中 `enableTerminalSandbox: true`、`autoExecutionPolicy: CASCADE_COMMANDS_AUTO_EXECUTION_AUTO`（`~/.gemini/config/config.json` 的 userSettings，本轮未改）。沙箱内运行 Pi 时日志为 `workbuddy 上游失败（http 0）：transport error: TypeError: fetch failed`，模型目录刷新也 `fetch failed`。
- **受支持路径**：`run_command` 设置 `BypassSandbox: true`（与现有 `docs/DELEGATE_WORKFLOW.md` 用法一致）后，AGY 的命令评估器输出 `auto_approve*` 自动放行，命令在沙箱外执行，Pi 的模型网络正常。
- **阻塞判定**：默认沙箱路径阻塞在「连接」环节（Pi 能启动并创建会话，模型请求被沙箱拦掉）；`BypassSandbox: true` 路径全通。

## 三、0.2 只读标记验证

隔离标记文件 `/tmp/adp0/shared/marker.txt` 内容 `ADP0-5e982733`，只把路径交给 Pi。

| 链路 | 宿主会话 | Pi 会话（真实文件） | Provider / Model | 结果 |
|---|---|---|---|---|
| Codex | thread `01a29238-04c6-7af3-b287-a5dbd38bb811` | `01a29238-2fe4-7628-a423-a9a63fb3841f`，`~/.pi/agent/sessions/--private-tmp-adp0-codex-task--/2026-12-20T06-51-25-540Z_…jsonl` | `workbuddy` / `deepseek-v4.1-flash` | 返回 `ADP0-5e982733`，退出码 0；会话记录里是 `read` 工具读取该路径 |
| AGY（默认沙箱） | conversation `48a678ec-0c6b-43ba-91b5-026379bc0a85` | `01a29238-ca50-75e5-a9df-00243e689c83`（会话已创建） | `workbuddy` / `deepseek-v4.1-flash`（请求失败） | **失败在连接**：`fetch failed`，无标记返回 |
| AGY（`BypassSandbox: true`） | conversation `4849bd5b-0622-4619-a8e9-d90e512886a1` | `01a2923b-5f2e-7350-88e7-9ed5b5695c10`，`~/.pi/agent/sessions/--Users-qianqian-.gemini-antigravity-brain-4849bd5b-…-scratch--/2026-12-20T06-54-54-254Z_…jsonl` | `workbuddy` / `deepseek-v4.1-flash` | 返回 `ADP0-5e982733`；会话记录里 `read` 读取 `/tmp/adp0/shared/marker.txt` |

## 四、0.3 写入、续接、提问与取消

探针工具：[`tools/p0_probe.py`](../tools/p0_probe.py)。每条链路用独立临时目录与独立 `--session-dir`，由宿主执行同一条探针命令，探针内部通过 Pi RPC 驱动 `pi --mode rpc`。

- **受限写入**：提示只允许在当前目录写 `write-target.txt`（一行随机 nonce），完成后列目录核对新增文件只有该文件。
- **原会话续读**：以第一次返回的 session id 重新启动 Pi（同一 session-dir、同一 cwd），读回同一文件并核对 nonce 与 session id 一致。
- **提问 / 回复**：Pi 调用 `ask_user_question` 发出 `extension_ui_request`（`select`，选项 Alpha / Beta / Type something.），探针用匹配的请求 id 回复 `Beta`；Pi 最终回复 `QREPLY:<task_id>:Beta`。
- **取消**：Pi 启动 `bash` 工具执行 `sleep 10; echo after > cancel-target.txt`；探针在 `tool_execution_start` 后立刻发 `abort`，等待 `agent_settled.aborted=true`，再等 12 秒确认 `cancel-target.txt` 不存在，且 `tool_execution_start` / `tool_execution_end` 各 1 次（无重复执行）。

| 链路 | 宿主会话 | 写入 / 续读会话 | 提问会话 | 取消会话 | 结果 |
|---|---|---|---|---|---|
| Codex | thread `01a2923d-612b-7293-9678-3b8d8247688c` | `01a2923d-8385-74b0-a0e2-0716d1cb0219`（nonce `P0WRITE-e1cd9374`） | `01a2923d-ab71-7562-aad9-13e3e572cc5a` | `01a2923d-bd7c-7706-bd6d-5326c01d0a89` | 全项通过，总耗时 31.0s |
| AGY（conv `11ff67e0-6ed5-4e9f-8437-112a1d6f2569`） | 同左 | `01a2923e-bbef-7498-9118-60fd44238934`（nonce `P0WRITE-e61adb76`） | `01a2923e-e562-7435-8bd9-fd74d83a3273` | `01a2923e-f635-73e9-8b42-620b3dc906f3` | 全项通过，总耗时 30.4s |

完整结构化结果见 [docs/p0/codex-result.json](p0/codex-result.json) 与 [docs/p0/agy-result.json](p0/agy-result.json)。

## 五、0.4 A 的三种状态

| 状态 | Codex | AGY |
|---|---|---|
| 保持等待 | `codex exec --json` 先收到 `item.started command_execution in_progress`，31 秒后收到 `item.completed` 与最终消息；等待期间事件可达 | 30.4 秒后台命令期间保持等待，收到 `task-2 finished` 系统消息（步骤类型 101）后继续并给出最终回答 |
| 切到另一窗口 | 无头 CLI 与窗口焦点无关（进程持续运行，事件照常流入）；桌面 App 形态本轮未测 | 用 `osascript` 把 Finder 切到前台后，对话仍在后台跑完 `sleep 7; echo SWITCH_OK_150050` 并产出最终回复；观察：任务完成时 Antigravity 窗口自行回到前台 |
| 结束对话 | 进程退出后无法再收事件或主动唤醒；可恢复查询：`codex exec resume <thread>` 返回同一 thread 与 `RESUME_OK 01a2923d-8385-74b0-a0e2-0716d1cb0219`，记得原会话内容 | 对话结束后用 `agentapi send-message <conversation-id>` 发一条消息可恢复，回复 `RESUME_OK 01a2923b-5f2e-7350-88e7-9ed5b5695c10`；应用退出或对话被删后无唤醒通道 |

**需本地通知的情形**：宿主进程 / 应用已退出、对话已结束且无人触发、或用户不在屏幕前时，事件无法送达对话。此时必须依赖调度器持久化任务摘要 + 本地通知（优先复用 Agent Island），通知里不放源码、密钥或原始日志；重连后由 A 按任务号查询。不得声称「已在对话里送达」。

## 五-B、补充结论（2026-12-20 用户复核后）

- 按用户要求，P0 验收结论由「通过」改为**有条件通过**：AGY 默认沙箱路径只能证明启动到了「连接」一步（模型请求被拦），不能证明默认沙箱下可派活；`BypassSandbox: true` 只作为现有工作流已有机制的实测证据，新项目不默认依赖。
- 用户实际使用的 **ChatGPT 桌面端**尚未验证：本机终端脚本未获 macOS 辅助访问权限，无法自动驱动桌面端；列为补充 P0 验证项 V3，需用户手动发一条测试消息或授权辅助访问。
- 统一架构改为：**A（Codex 桌面端 / AGY 桌面端）→ 宿主 MCP 工具 → 本地调度器（独立进程、自身环境）→ Pi**；两边一致，不依赖 `BypassSandbox`、不扩大宿主权限；原 `oil-delegate` 保持不变。
- 可行性评估、实测到的 MCP 加载程度与建议的补充验证项（V1–V7）见 [P0_MCP_ASSESSMENT.md](P0_MCP_ASSESSMENT.md)。
- **补充验证（V1–V5）已全部通过**，完整证据与清理结果见 [P0_MCP_VERIFICATION.md](P0_MCP_VERIFICATION.md)：V1 最小 MCP 调度器；V2 AGY 经 MCP 派活（真实会话 `01a29256-1ed5-7106-836b-b1ecfc0e30ec`）；V3 ChatGPT 桌面端经 MCP 派活（用户手动操作 + 批准，真实会话 `01a2925c-99ac-71c6-a66d-d49bf5c1771e`）；V4 审批/拒绝边界；V5 MCP 链路上重跑写入/续接/提问/取消。两宿主均为「首次工具调用需用户批准，批准后按授权放行」，未使用 `BypassSandbox`。

## 六、限制、注意事项与待确认项

1. **Codex 既有配置**：`~/.codex/config.toml` 在本轮之前已加入 `writable_roots`（`~/.pi`、`~/.oil-delegate`）与 `network_access = true`，本轮未修改。它让 Codex 沙箱内的 Pi 能写会话/锁目录并联网，属于相对默认策略的放宽，是否保留请用户确认（备选：调度器进程独立于 Codex 沙箱运行 Pi）。
2. **Codex 桌面 App 形态**：仅验证了 `codex exec` 无头形态；桌面 ChatGPT App 内的对话本轮无法自动化驱动，其窗口切换 / 后台唤醒行为未实测。
3. **AGY 入口形态**：本机无 `agy` CLI，本轮用 `agentapi` 桥接驱动桌面应用；如后续要按 `oil-delegate` 的 `agy -p ...` 形态接入，需要另行安装/确认入口。
4. **AGY 沙箱**：默认终端沙箱拦全部网络（含回环）；本轮没有改设置（`enableTerminalSandbox` 仍为 `true`），只按现有工作流使用 `BypassSandbox: true`。若某任务被命令评估器拒绝自动放行，会停在人工审批。
5. **AGY 行为观察**：后台管理任务完成时应用会自动回到前台，可能打扰用户。
6. **AGY 测试对话**：本轮在 Antigravity 里留下了若干 `AD-P0-*` 对话（`AD-P0-probe`、`AD-P0-0.2-read`、`AD-P0-0.1-env`、`AD-P0-0.2-read-bypass`、`AD-P0-0.3-suite`、`AD-P0-0.4-switch`）作为证据，未删除。
7. **临时文件**：所有探针产物在 `/tmp/adp0/`（含 Pi 会话 jsonl、`p0-result.json`、探针脚本副本），验收后可清理。

## 七、复现入口

```bash
# 探针（隔离目录，模型与 provider 显式指定）
/Users/qianqian/.local/bin/python3.12 tools/p0_probe.py suite \
  --chain <name> --dir /tmp/adp0/<name>-task --session-dir /tmp/adp0/<name>-sessions \
  --task-id <id> --provider workbuddy --model deepseek-v4.1-flash

# Codex 宿主（无头，沙箱保持 workspace-write）
codex_bin="/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
"$codex_bin" exec --json --skip-git-repo-check --cd /tmp/adp0/codex-task \
  -c 'approval_policy="never"' - < prompt.txt

# AGY 宿主：agentapi 新建对话，prompt 中要求 run_command 设置 BypassSandbox: true
ANTIGRAVITY_LS_ADDRESS=127.0.0.1:<port> ANTIGRAVITY_CSRF_TOKEN=<token> \
  ~/.gemini/antigravity/bin/agentapi new-conversation --title="AD-P0-probe" "<prompt>"
```
