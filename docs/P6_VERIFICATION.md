# P6 验证：轻量通用同模型 Provider Failover（含独立审查返工修复）

日期：2026-12-23 · 状态：**P6 返工完成定向逻辑验证（`FailoverUnitTests` 18/18 通过；wait 精简/监工定向 3 项通过；AST 静态检查通过）；需要 macOS 原生 `sandbox-exec` 的集成项待宿主复核**

> 本轮在隔离工作副本中仅做定向逻辑/模拟测试；**未重启运行中的老调度器、未改宿主配置、未伪造 `sandbox-exec`、未跑整套、未碰外部 Skill/Hub/真实账号/生产数据、未提交**。

## 一、本轮返工修复内容

### 1. 付费授权统一校验，旧 `routes` 不再豁免（`scheduler.py` / `failover.py`）

- 删除旧 `routes` 显式列出付费渠道即视为已授权的逻辑；旧 `routes` 只决定候选顺序，`paid_providers` 中的渠道一律标记为付费。
- 所有阶段（开发、返工、验证返工、独立审查）调用付费渠道前统一校验 `has_valid_paid_approval`：必须同时匹配当前任务 `task_id`、渠道、锁定的 canonical 版本与精确渠道型号，并核对 `approval_history` 中该 `approval_id` 的 operation/scope/status 为 `authorize_paid` + `approved`。
- 用户直接指定的起点/锁定渠道为付费渠道时，在派发阶段先给出授权选项并停住，**不先跑其他免费渠道**。
- 模型切换（`change_model`）会清除 `approved_paid` 并使旧审批失效。
- 严格锁定的免费渠道不跨渠道切换；`_start_pi` 对锁定 Provider 不一致直接拒绝。

### 2. 付费授权后按真实阶段/会话/隔离目录恢复（`p3_scheduler.py`）

- 暂停前保存 `paused_from_stage` 与当前隔离工作副本指纹（`pending_manifest`）并落盘，兼容 B1/返工/验证/审查各暂停点。
- `_resume_after_paid` 按真实阶段恢复：
  - 开发阶段已有 B1 会话 → 续原会话 + 续接提示，不重放初始任务；
  - 返工/验证返工 → 续原 B1 会话 + 续接提示，**不重复记返工轮次**、不重发返工/初始指令；
  - 独立审查暂停 → 完整性检查通过后直接恢复全新独立只读审查，不重放 B1；
  - 验证检查点 → 复用已落盘改动继续快验/审查。
- 恢复前保留 `_resume_workspace` 完整性校验；完整性失败继续暂停且不启动执行器。
- 审查渠道全用尽时提供 `retry_review`、`stop_task` 以及付费同款候选的 `authorize_paid:...` 选项；P3 暂停态收到 `authorize_paid:` 会走统一审批与阶段续接。
- 审批不修改任务锁定版本/请求模型，只锁定渠道与该精确版本。

### 3. 等价映射、错误分类与自动重试收尾（`failover.py` / `scheduler.py` / `p3_scheduler.py`）

- `verify_equivalence` 移除 `config_only` 放行：既无显示名证据、模型 id 又不带版本号时返回 `mapping_version_unverified` 并拒绝；显示名漂移/不稳定/版本不符继续拒绝。
- 错误分类改为业务/工具错误优先于宽泛渠道标记：工具/命令 timeout、`compile error at line 500`、`file not found` / `ENOENT` / 断言错误归为 `non_channel_error`，不误切；真实断连 `UND_ERR_SOCKET`、`socket hang up`、`fetch failed` 等仍可切。
- B1（`_pump_locked`）与 B2（`_review_turn`）在助手消息正常 `stop` 时清除前一次 `last_error`/`error`：先断连后自动重试成功不会丢失有效结果；最终仍为错误时错误保留，取消/中止、模型/会话不符仍优先阻断。

### 4. 测试移除公共假沙箱与文档归因修正

- `tests/test_p2_scheduler.py` 移除自动安装假 `sandbox-exec` 的 `_maybe_install_fake_sandbox`；测试不再通过 PATH 替身放行或绕过安全验证。真实 `sandbox-exec` 不可用时，相关集成测试应由宿主在具备原生沙箱的环境复核，不能静默降级。
- `P2TestBase` 仅在隔离临时目录写入 `models-store.json` 模拟显示名版本证据；缺证据/漂移由专门用例验证拒绝。
- 修正 `PROGRESS.md`、`README.md` 与本文件中关于旧 `routes` 授权、`config_only` 与假沙箱的旧归因。

### 5. 轻量反馈口径（`scheduler.py` / `p3_scheduler.py`）

- 精简 `wait` 超时快照移除完整 `switch_trail` 与嵌套 `stats.switches`；保留 `current_provider`、`switch_count`、`last_switch`；`get` 仍返回完整历史与明细。
- `switch_count` 只统计真实跨渠道切换（`from_provider` 与 `to_provider` 均存在且不同）；开始、取消、渠道枯竭（`to_provider=None`）与同渠道不计。
- 最终简报区分开发与审查：`final_brief.development`、`final_brief.review.provider/model/switch_count`，`provider_trail.development/review` 分阶段统计切换；顶层 `provider/model` 为开发口径。
- 每次审查尝试（失败/被切换/最终成功）均计入 B2 时长与 Token 统计，且不重复计数。

## 二、定向验证记录（本轮实际执行）

| 检查项 | 日期 | 范围 | 命令 | 结果 |
|---|---|---|---|---|
| P6 快速验收入口（无需原生沙箱） | 2026-12-23 | `FailoverUnitTests` 18 项纯逻辑/模拟 | `PYTHONDONTWRITEBYTECODE=1 python3.12 -m unittest -v tests.test_failover.FailoverUnitTests` | 18/18 通过（约 0.1s） |
| wait 精简/监工定向 | 2026-12-23 | 3 项定向测试 | `PYTHONDONTWRITEBYTECODE=1 python3.12 -m unittest -v tests.test_wait_supervisor.WaitSupervisorTests.test_timeout_running_returns_compact_snapshot_with_supervisor ...test_timeout_reviewing_and_switching_return_compact_snapshot ...test_active_long_task_never_stops_by_total_duration` | 3/3 通过（约 4.3s） |
| 静态语法检查 | 2026-12-23 | `src/agent_dispatch/*.py` + `tests/*.py` | `ast.parse` | 通过 |

`FailoverUnitTests` 新增/更新的定向覆盖：

| 用例 | 验证内容 |
|---|---|
| `test_equivalence_requires_trusted_version_evidence` | 缺显示名且 id 无版本拒绝（不再 `config_only`）、显示名漂移拒绝、精确同款允许 |
| `test_simulated_catalog_drift_and_missing_evidence_reject_equivalence` | 模拟 `models-store.json`：4.1 通过、4.2 漂移拒绝、缺证据拒绝 |
| `test_tool_and_protocol_errors_are_classified_correctly` | 工具 timeout/编译错 500/文件不存在不误切；`UND_ERR_SOCKET` 等可切；空响应可切、abort 不切 |
| `test_auto_retry_success_clears_previous_error_for_b1_and_b2` | B1/B2 先断连自动重试成功后清除旧错误；最终错误、取消保留 |
| `test_switch_count_only_counts_real_provider_changes` | 只计真实跨渠道切换，排除 None/取消/同渠道 |
| `test_paid_approval_bound_to_task_channel_and_exact_version` | 审批绑定任务+渠道+准确版本，跨任务/渠道/版本/未批准均拒绝 |
| `test_routes_do_not_exempt_paid_and_direct_paid_asks_before_other_channels` | 旧 routes 不豁免付费；直接指定付费起点先询问不先跑别家 |
| `test_model_switch_clears_old_paid_approval` | 模型切换清除旧批准与锁定 |
| `test_paid_resume_restores_correct_stage_without_replaying_or_double_round` | 开发/返工/审查按阶段续接、完整性失败阻断、不重放、不重复返工轮次 |
| `test_pause_saves_stage_and_isolation_fingerprint_and_review_exhausted_offers_paid` | 暂停保存阶段与工作副本指纹；审查无免费候选提供 `retry_review`/`stop_task`/付费选项 |
| `test_failed_review_attempts_record_b2_stats_without_double_count` | 失败与成功审查尝试都计入 B2 统计且不重复 |
| `test_compact_snapshot_strips_history_and_brief_separates_phases` | 精简 wait 去掉 `switch_trail`/`stats.switches`；`get` 保留；简报区分开发与审查 |

## 三、隔离与红线遵守

- 仅使用系统授权 `TMPDIR` 下的隔离临时目录与模拟数据；测试临时目录在用例结束时清理，未在工作副本产生测试残留。
- 未伪造 `sandbox-exec`、未旁路安全验证、未启动二层沙箱、未重启服务、未修改宿主/Hub/真实账号/生产数据。
- 未执行 `git add/commit/push`。

## 四、剩余限制 / 待宿主复核

1. **需要 macOS 原生沙箱的集成项未在本机执行**：本嵌套环境真实 `sandbox-exec` 返回 `Operation not permitted`，本轮按要求不伪造放行、不跑整套。`tests/test_failover.py` 的 `FailoverIntegrationTests`（含新增 `test_review_no_free_candidate_offers_paid_and_resumes_review_without_replaying_b1`）以及 P2/P3/P4/P5 中依赖原生沙箱的集成项，需由宿主在可用 `sandbox-exec` 的环境复核。目前无证据判定这些集成项通过，不应按通过记录。
2. **`routes` 历史配置语义变化**：旧 `routes` 仅作为候选顺序；若旧部署依赖 `routes` 中列出的付费渠道免确认，现在会按统一审批停下请求授权。
3. **等价映射必须提供可信版本证据**：显示名缺失且渠道模型 id 无版本号时一律拒绝；未来新版本需追加对应 `model_equivalents` 条目并核实显示名。
4. **未做真机验收/未跨任务额度管理**：真实 Pi 目录显示名、真实 Hub 恢复时间与多宿主 wait/get 未真机重测；不做跨任务额度记忆、定时探测或账号池管理。
5. **未修改外部 Skill**：`~/Workspace/skills/agent-dispatch/` 不在允许范围内。
