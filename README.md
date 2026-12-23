# Agent Dispatch

跨 Agent 派活与验收调度器：用户只跟 Codex 或 Antigravity（AGY）沟通一次，A 发出一次任务，Pi 负责开发、自测与返工，独立只读会话负责审查，正常完成只回一份简报。

- **做什么**：把「A 派活 → 调度器选路 → B1 执行 → 独立快验 → B2 审查 → 简报」串成一条可靠流水线，卡住或需要拍板时才打断用户。
- **当前状态**：P0–P5 已落地；P6 轻量通用同模型 Provider Failover 已实现并通过隔离 fake Pi 自动化验证（见 [docs/P6_VERIFICATION.md](docs/P6_VERIFICATION.md)）。当前默认 `thinking=low`；B2 独立审查默认异构模型主备路由 `opencode-go/kimi-k3.1-pro → workbuddy/minimax-m4`（可配置/可按任务覆盖，全不可用暂停不静默回退开发模型）。阶段规划见 [PLAN.md](PLAN.md)，历次实测见 `docs/`。
- **实现源**：本仓库是调度器唯一实现源；对外短 Skill 放在 `~/Workspace/skills/agent-dispatch/`（不在本仓内改它）。
- **动态进度与规则**：见 [PROGRESS.md](PROGRESS.md) 与 [AGENTS.md](AGENTS.md)。

## P6 用法：Provider 别名、动态模型简写与自动故障转移

### 派活模型/渠道写法

| 写法 | 含义 |
| --- | --- |
| `model="wb-flash"` / `model="wb/flash"` | 渠道别名 `wb=workbuddy` 作为**起点** + 动态 `flash` 族；失效后按许可顺序自动切下一家 |
| `provider="wbg", model="flash"` | 分开传参；`provider` 作为起点（搭配简写/`provider_order` 时可继续切换） |
| `model="flash"` / `"pro"` / `"hy"` | 动态族：从起点渠道的 Pi 目录按数字版本选最新**稳定精确**型号，任务全程锁定该版本（开发/返工/审查） |
| `model="deepseek-v4.1-flash"` | 精确模型 id（兼容旧写法） |
| `provider="workbuddy", model="deepseek-v4.1-flash"` | 旧语义：**锁定**该 Provider，不可用只停下给原因/选项，不自动回退 |
| `model="deepseek-v4.1-flash", provider_order=["wb","op"]` | 按给定顺序自动切换 |
| `start_provider="wb", model="flash"` | 显式“起点”入口：起点失效后按许可顺序继续 |

- **默认别名**：`wbg=workbuddy-global`、`wb=workbuddy`、`op=opencode-go`、`ds=deepseek`。
- **默认顺序**：`workbuddy-global → workbuddy → opencode-go → deepseek`。`ds` 默认是付费渠道，**自动切换会停在它之前**，只有 `reply` 明确批准 `authorize_paid:...` 后才调用。
- **宿主缺选择时先询问**：如果宿主没有用户明确的模型/渠道/组合选择，应先问用户再 dispatch；完全不传 `model`/组合仍兼容旧 API（用默认模型）。

### 思考强度与 B2 审查模型

- `thinking` 默认 `low`（`default_thinking` / `review_thinking` 均默认 `low`）；极简规则：**平时发 `low`，疑难排查/复杂架构/高风险改动发 `high`**。任务级 `thinking` 显式覆盖同时作用于 B1 与 B2；非法档位直接拒绝。
- B2 独立只读审查默认使用异构模型主备路由：`opencode-go/kimi-k3.1-pro`（主审）→ `workbuddy/minimax-m4`（备选）。按配置顺序逐个检查目录/付费审批/Hub 池状态后尝试；运行期仅渠道类故障自动切下一个（每轮每个候选最多一次），超时/取消/权限拒绝/会话不独立/改写工作树/结论无法解析等非渠道错误不切换。
- 所有配置的审查候选都不可用或失败时暂停 `review_interrupted`，给出 `retry_review` / `stop_task`（如有付费候选则附审批项）；**严禁静默降级回 B1 开发模型**。
- 审查阶段独立维护 `review_provider` / `review_model` 与 `final_review_provider` / `final_review_model`，**绝不覆写 B1 的 `current_provider` / `current_model`**；B2 打回 `NEEDS_CHANGES` 后的 B1 返工（含验证返工/继续返工）严格使用 B1 自己的 `development_provider` / `development_model`，不会被 B2 的 `kimi-k3.1-pro` / `minimax-m4` 串味。
- 任务级参数：`review_model` 可传渠道+模型简写（如 `op-kimi-k3.1-pro`、`opencode-go/kimi-k3.1-pro`）或 `same` 强制与 B1 同款；`review_models` 为有序候选数组（字符串简写或 `[provider, model]`）；显式 `review_models=[]` 或 `review_model="same"` 保持旧的“与 B1 同款锁定模型 + 同款跨渠道切换”逻辑。非法格式直接报错拒绝，不静默忽略。
- 配置项 `review_models` 默认 `[["opencode-go", "kimi-k3.1-pro"], ["workbuddy", "minimax-m4"]]`，支持 `"op-kimi-k3.1-pro"`、`"opencode-go/kimi-k3.1-pro"`、`["opencode-go", "kimi-k3.1-pro"]`、`"same"`、`[]` 等写法，经 `provider_aliases` 规范化；`final_brief` 准确区分 `development` 与 `review`（含实际渠道/模型与审查切换次数）。

### 动态族的版本与等价规则

- 从起点渠道的 Pi 可用目录选最高数字版本（`4.10 > 4.2`），严格排除 `fast / preview / beta / rc / sg / highspeed / alpha/mini/lite/nano/vision/thinking` 等变体。
- 任务一开始即锁定该 canonical 版本（如 `deepseek-v4.10-flash`）；跨渠道**只能用精确同款**，或经核实的显式等价映射；**不降级**。
- 已内置可信等价：`deepseek/deepseek-flash` ↔ `deepseek-v4.1-flash`（核实本机显示名 `DeepSeek V4.1 Flash`）；显示名漂移（如未来 4.2）自动拒绝；**缺可信版本证据（无显示名且模型 id 无版本）也拒绝**，不再按配置放行。
- 无法解析（未知族/歧义/无候选）→ 停下 `model_resolution_failed`，不猜、不启动执行器。

### 配置（JSON，均向后兼容，都可省略）

```json
{
  "provider_aliases": {"wbg": "workbuddy-global", "wb": "workbuddy", "op": "opencode-go", "ds": "deepseek"},
  "provider_order": ["workbuddy-global", "workbuddy", "opencode-go", "deepseek"],
  "paid_providers": ["deepseek"],
  "model_shortcuts": {"flash": "dynamic:flash", "pro": "dynamic:pro", "hy": "dynamic:hy", "my-model": "deepseek-v4.1-flash"},
  "model_equivalents": {
    "deepseek-v4.1-flash": [
      {"provider": "deepseek", "model": "deepseek-flash", "expect_version": "4.1", "expect_name": "DeepSeek V4.1 Flash"}
    ]
  },
  "models_store_path": "/optional/path/to/models-store.json",
  "default_thinking": "low",
  "review_thinking": "low",
  "review_models": [["opencode-go", "kimi-k3.1-pro"], ["workbuddy", "minimax-m4"]]
}
```

- 旧 `routes` / `paid_fallbacks` 配置继续生效，但 `routes` 只表示候选顺序，**不构成付费授权**；付费渠道每次调用前都需当前任务+渠道+准确版本审批。
- **Hub 可选兼容**：`hub_query_script` 不存在时不影响通用 Provider 的按顺序/简写选路；`workbuddy`/`workbuddy-global` 仍会先问可选 Hub 查询（不可用不限流）。Provider 内部账号轮换由插件处理。

### 自动切换与安全边界

- **只切渠道类故障**：池空/额度/认证失效/模型下架/限流(429/529)/连接超时中断/`UND_ERR_SOCKET` 等断连/服务异常(5xx)/空响应；先断连自动重试后正常 stop 不会因旧错误丢失有效结果。**不误切**：取消、工具 timeout/编译错误/文件不存在等业务工具错误、策略/权限拒绝、模型或会话不符、上下文可能丢失、未确认旧执行器停止。
- **每家仅一次，不循环**；开发、返工、独立审查各阶段/各轮独立计量，不会跨阶段锁死。
- **续接**：开发/返工切渠道以 `--session <原会话>` 续原 Pi 会话与工作目录，不重放原任务、不重复写入；独立只读审查拿到同款锁定模型、仍为全新只读会话（与开发隔离）；付费批准后按真实暂停阶段（开发/返工/验证返工/审查）续接，保留隔离完整性校验，不重复记返工轮次、不重放初始任务、不自动换模型。
- **付费**：未批准零调用；所有阶段调用前校验当前任务+渠道+准确版本审批；直接指定付费起点先询问、不先跑其他免费渠道；模型切换清除旧批准；审查无免费候选时提供付费选项。
- **轻量反馈**：正常切换由后台完成，不唤醒宿主；`wait` 超时精简快照只含 `current_provider`、`switch_count`（只计真实换渠道）、`last_switch`，去掉完整 `switch_trail` 与嵌套 `stats.switches`，完整明细用 `get`；`final_brief` 区分开发与审查（`development` / `review` 及分阶段 `provider_trail`）、汇总实际版本、每次切换原因/结果、已知恢复时间（仅当 Hub 确实给出）与下次指派建议。

### 限制

- 不做跨任务额度记忆、定时探测、账号池管理。
- 不做真实的同模型跨渠道“模糊等价”——只认精确同款或经核实的显式映射。
- 本轮仅在隔离 fake Pi/脱敏样例验证；需要 macOS 原生 `sandbox-exec` 的集成项未在嵌套环境运行，也不再用假 `sandbox-exec` 放行，需由宿主复核（见 [docs/P6_VERIFICATION.md](docs/P6_VERIFICATION.md) 第四节）。

### 验证

```bash
# 无需原生沙箱的快速验收入口
PYTHONDONTWRITEBYTECODE=1 python3.12 -m unittest -v tests.test_failover.FailoverUnitTests
# 以下集成测试需要可用 macOS 原生 sandbox-exec，由宿主复核
python3 tests/test_failover.py
python3 tests/test_p2_scheduler.py && python3 tests/test_p3_evidence.py && \
python3 tests/test_wait_supervisor.py && python3 tests/test_p4_scheduler.py && \
python3 tests/test_p5_scheduler.py
```
