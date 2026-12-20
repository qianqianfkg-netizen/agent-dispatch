# P3 报告：Bug 修复、独立审查与自动返工（含 NEEDS_CHANGES 整改）

日期：2026-12-20 · 状态：**P3 第二次整改完成，待复审**（确定性测试 24/24 + P2 回归 4/4；真实 Pi 隔离全流程证据复用 `p2-9e5ade35`，本轮未新增模型调用）

## 一、交付内容

- `src/agent_dispatch/p3_helpers.py`：
  - `git_snapshot` / `git_delta`：派活前记录仓库基线（Git 或非 Git 目录文件快照），完成后只算本任务新增/修改/删除（含未跟踪），排除派活前就存在且未变化的用户原有工作；**符号链接只记录链接目标文本，不读取/哈希项目外目标**；拒绝绝对路径与 `..`。
  - `run_verify`：**隔离快验**——把项目复制到 `/tmp/adp-verify-*` 临时副本（忽略 `.git`/依赖缓存/符号链接），在副本内用独立 `TMPDIR` 执行 `verify_command`，结束后清理；绝不污染真实工作树。
  - `safe_read_text` / `diff_evidence_text`：新增文件证据只在项目根内读取普通文件；符号链接/逃逸路径返回占位说明，不读内容。`verification_passed` 统一判定（必须 `ran && exit_code==0`）。
- `src/agent_dispatch/p3_scheduler.py`（`P3Scheduler`，MCP server 使用该类）：
  - **普通开发任务也审查**：所有任务派活前记录基线与 sha256 审查 Skill；`task_type ∈ {bugfix,bug_fix,bug}` 额外通过 `--skill` 加载 `oil-bug-fix` 并记录 sha256/报告要求；任意任务只要有代码改动就走隔离快验 + 独立只读 B2 审查，纯调研无代码改动才跳过。
  - **快验失败禁止放行**：有代码改动但未配置/未运行快验 → 暂停 `verification_missing`；`exit_code != 0` → 暂停 `verification_failed`（不启动审查）；B2 返回 `PASS` 及 `_finalize` 前再次复核快验通过，绝不把失败快验标成完成。
  - **独立审查**：B2 全新只读会话（`--tools read,grep,find,ls --no-mcp --skill oil-code-review`，无 `--session`），只给原始需求、允许范围、真实改动、验证证据；逐条核对验收标准（任一未满足或任务说明冲突必须 `NEEDS_CHANGES`，不得豁免）；审查前后比对 git 快照确认工作树未被改写；审查会话号不得缺失、不得等于 B1 或此前审查会话。
  - **会话身份校验**：续接（返工/切 Provider）必须带原会话号并核对 `get_state` 返回的 sessionId，缺失或不一致直接失败（不静默新开会话）；B2 每次独立新会话。
  - **自动返工与复审**：`NEEDS_CHANGES` 默认打回 B1 原会话（`--session`、同 Provider/模型），允许按审查问题修改验收所需文件；返工后重算改动、隔离快验、再开全新 B2 复审；两轮无进展/同问题无新证据暂停。
  - **暂停决策可用**：`verification_failed` 提供 `retry_verification`、`stop_task`；`review_interrupted`/`review_unparseable_verdict`/`review_cannot_verify`/`review_session_not_independent` 提供 `retry_review`、`stop_task`；`review_no_progress` 提供 `continue_rework`、`stop_task`；均真实生效。
- `tests/fake_pi.py`：支持 P3 脚本化 B1 步骤/符号链接、B2 审查结论序列、退出无终态、固定/篡改续接会话号等反向场景；兼容 P2。
- `tests/test_p2_scheduler.py` / `tests/test_p3_scheduler.py`：保留并适配原有回归，新增反向测试。

## 二、验收证据

### 1) 确定性测试（隔离 `/tmp`，无网络）

- `python3.12 tests/test_p2_scheduler.py`：**4/4 通过**（原有 P2 回归保留，适配 P3 审查：验证命令 `true` + 审查 PASS 夹具）。
- `python3.12 tests/test_p3_scheduler.py`：**13/13 通过**，含 6 类整改反向用例：

| 整改问题 | 正向/反向测试 | 断言要点 |
|---|---|---|
| 快验失败仍放行 | `test_verify_failure_blocks_pass_and_retry_decision_works`、`test_missing_verify_blocks_dev_changes` | 快验 exit=1 → `blocked_needs_decision/verification_failed`，不启动 B2（仅 1 次 B1 启动）；无验证命令 → `verification_missing` 不放行；`retry_verification` 在条件满足后重跑并完成；`stop_task` 变为 cancelled |
| 验证隔离 | `test_verify_runs_in_isolated_copy` | 验证命令在副本写 `verify-artifact.txt`，真实项目目录无该文件；`verification.isolated=true` |
| 普通开发任务漏审 | `test_general_dev_task_with_code_changes_gets_reviewed` | `task_type=general` 有代码改动也启动 B2（2 次启动 = B1+B2），返回 `review_history PASS` 与 `final_brief` |
| 越界读取 | `test_symlink_outside_not_read_into_review` | 项目内符号链接指向项目外 secret 文件；审查提示词含「符号链接，跳过读取」「不得读取项目外路径」，不含 secret 内容 |
| 暂停决策失效 | `test_verify_failure_blocks_pass_and_retry_decision_works`、`test_missing_verify_blocks_dev_changes`、`test_review_interrupted_retry_decision_works`、`test_no_progress_continue_rework_decision_works` | pause options 真实可执行：`retry_verification`、`stop_task`、`retry_review`、`continue_rework` 均按预期改变状态并完成 |
| 会话身份校验 | `test_review_session_must_be_independent`、`test_resume_session_mismatch_fails_without_silent_new_session` | B2 复用 B1/固定同一会话号 → `blocked_needs_decision/review_session_not_independent` 且标记 `SESSION_INVALID`；B1 返工续接返回不同 sessionId → `failed` 且错误含「会话身份不一致」，不静默新开会话、不继续复审 |

原有 P3 正向用例（审查发现遗漏→打回→返工→复审通过、工作树未被 B2 改写、B2 会话独立、中断暂停、两轮无进展暂停、纯调研不审查、`--skill` 与 sha256 记录）全部保留通过。

### 2) 真实 Pi 隔离环境全流程验收（2026-12-20）

- 隔离：项目 `/tmp/adp3-live5/project`（git 夹具，预置未跟踪 `user-note.txt`）；会话 `/tmp/adp3-live5/sessions`；`WORKBUDDY_PLUGIN_DATA_DIR=/tmp/adp3-live5/hub-data`（仅软链真实 auth 文件，无账号池副本）；正式加载自维护仓 Hub（`aa9f2d8`）；MCP `agent_dispatch` 一次 `dispatch`（`task_type=bugfix`、`model=deepseek-v4.1-flash`、隔离 `verify_command`：断言 `add(2,3)==5` + `python3 -m unittest discover -s tests -q`）。
- 结果（任务 `p2-9e5ade35`）：`status=completed`，`review_verdict=PASS`，`rework_rounds=1`；`review_history` 两轮：`NEEDS_CHANGES`（真实 B2 指出缺少验收要求的 `tests/test_add.py` 与 0 tests 假通过）→ B1 原会话返工（同一 session `01a2928a-f482-73b3-a167-6519714d5263`）新增 `tests/test_add.py` → 全新 B2 复审 `PASS`（审查会话 `01a2928b-5e3c-71a4-b12e-a4f860d52794`、`01a2928b-dc97-7721-bcd2-5c6cbe3895be`，均独立于 B1 且互不相同；两次 `worktree_unchanged=true`）；改动：`modified: src/app.py`、`added: tests/test_add.py`，不含 `user-note.txt`；`verification.exit_code=0`、`isolated=true`；`final_brief` 完整。
- 真实模型调用仅使用现有已授权的 `workbuddy-global/deepseek-v4.1-flash`（未启用任何付费渠道，未产生额外付费）；未修改真实账号池。
- 证据文件：[p3/live-task.json](p3/live-task.json)、[p3/live-output.txt](p3/live-output.txt)（全流程）；辅助记录：[p3/live-pass-single-round.txt](p3/live-pass-single-round.txt)（单轮通过夹具）、[p3/live-question-conflict-pause.txt](p3/live-question-conflict-pause.txt)（冲突夹具触发真实问答/暂停演练）。

## 三、未验证项 / 交接备注

- 真实 Pi 审查文字质量仍是模型输出，可能因措辞/模型变化不同；编排层对 `REVIEW_VERDICT` 缺失/冲突/中断/会话无效均有暂停与反向测试兜底。
- 真实 Pi 全流程只做了 1 次成功返工闭环（NEEDS_CHANGES→返工→PASS）；两轮无进展/中断/会话身份篡改等边界由确定性 fake Pi 反向测试覆盖。
- 未进入 P4/P5（提问审批持久化、长任务/离线通知、DSH、跨宿主接管、成本统计）。


## 四、第二次复审 NEEDS_CHANGES 整改记录（2026-12-20）

本轮保留现有实现与真实 Pi 正向证据（`p2-9e5ade35`），只做离线整改与反向回归，未调用模型、未产生费用。

### 1) 指定问题逐项修复

| 审查问题 | 修复内容 | 反向/回归测试 |
|---|---|---|
| 先校验会话身份，再发送任务；异常会话零下发零写入 | `scheduler._start_pi` 启动 Pi 后只发 `get_state`，先由 `_wait_for_pi_session` 等待并校验会话号（续接必须匹配期望）；失败立即关闭进程、标记 `failed`，**不发送 prompt**；`_on_pi_session_ready` 成功后才记录 Skill 加载并下发任务；B2 `_run_review_pi` 同样先校验 `get_state` 且排除 B1/历史审查会话，异常时不发送审查 prompt | `test_resume_session_mismatch_fails_without_silent_new_session`（断言 prompt 数仅 B1+审查1、返工未下发、无 `edge.py` 写入）；`test_review_session_must_be_independent`（断言复用会话的 B2 无 prompt 下发） |
| 返工恢复原始缺陷或快验失败时禁止无改动分支完成 | `_after_b1` 在无改动分支先判快验（失败→`verification_failed`），返工后无改动或曾有改动→`rework_no_changes`，不得走 `NO_CODE_CHANGES` 完成；`_finalize` 再次守卫 `rework_rounds>0/had_code_changes` 与快验必须通过 | `test_rework_restoring_bug_cannot_complete_via_no_changes`、`test_rework_restoring_bug_with_passing_verify_pauses_rework_no_changes` |
| 暂停时严格限制可选操作，拒绝未提供的模型切换等选项 | P3 暂停决策只接受 `decision.options` 中列出的 id；非提供项（含 `change_model:*`、`authorize_paid:*`、任意文本）一律返回 `reply_error` 且不改任务/不启动调用；基础调度器 `change_model` 也必须命中选项 id 或该选项的 `choices` | `test_pause_rejects_unlisted_options_including_model_switch`、`test_scope_violation_pauses_and_requires_user_decision`（拒绝模型切换后继续有效决策） |
| 验证执行边界（绝对路径污染原项目） | `run_verify` 在临时项目副本执行并用 macOS `sandbox-exec` 限制 `file-write*` 仅允许临时根目录（含 `/dev/null` 等）；无沙箱环境禁止命令引用原项目绝对路径；执行后清理临时目录 | `test_verify_absolute_path_cannot_pollute_project`（命令绝对路径写原项目 → 被拒，原项目无 `polluted.txt`，暂停不审查） |
| 严格解析审查结论（冲突/空白/格式异常暂停） | `parse_review_verdict` 要求第一非空行严格匹配 `REVIEW_VERDICT: PASS|NEEDS_CHANGES|CANNOT_VERIFY`；全文仅允许一行 VERDICT；空白、前置文本、尾随多余 token、大小写错误、`NEEDS_CHANGES` 无问题正文均判无效 | `test_strict_review_verdict_parser`（10 组严格断言）、`test_conflicting_verdict_text_pauses_review`（冲突文本暂停 `review_unparseable_verdict`） |
| 严格执行允许范围，扩大范围须交 A 决策 | 新增 `scope_allows`（默认「项目目录内」=整个项目；支持路径/前缀/glob/逗号列表）；`_after_b1` 与 `_finalize` 检查改动文件是否越界，越界即暂停 `scope_expansion_required` 并列出 `out_of_scope`，不进入审查；A 回复 `allow_scope_expansion` 后才继续验证/审查 | `test_scope_violation_pauses_and_requires_user_decision`（越界不审查、拒绝未提供选项、批准后完成） |
| Skill 缺失或不可读禁止执行及记录加载成功 | `skill_info` 增加 `readable`（读取+sha256 成功）；`_preflight` 在派活前检查 bugfix/review Skill，缺失/不可读直接 `failed` 且不启动 Pi；去除 `_initial_prompt` 提前记录加载成功；B1 仅在会话校验成功后记录 `skills_loaded`，B2 仅在审查 prompt 真正下发后记录；Skill 路径支持 config 覆盖便于测试 | `test_missing_or_unreadable_skill_blocks_before_execution`（缺失 bugfix Skill 与 chmod 000 review Skill：零启动、零写入、无加载记录） |
| 同步：改动归属/删除识别/内容指纹/提前标记完成 | `git_delta` 修正已跟踪文件删除（`deleted` 而非 `modified`）、含前置用户脏文件不归属（哈希比对）、新增 `contentHashes` 并纳入 `changes_fingerprint`（同文件内容变化改变指纹）；`_drive` 增加 `_handle_success` 钩子，P3 在 `_after_b1`/验证/审查完成前不写入 `completed`，只有 `_finalize` 成功后才标完成 | `test_deleted_file_attribution_and_preexisting_dirty_untouched`、`test_content_fingerprint_changes_avoid_false_no_progress`、`test_no_premature_completed_status_before_review` |

### 2) 回归结果

- `python3.12 tests/test_p3_scheduler.py`：**24/24 通过**（原有 13 条全部保留 + 新增 11 条整改反向/正向用例）。
- `python3.12 tests/test_p2_scheduler.py`：**4/4 通过**。
- 真实 Pi 正向闭环证据复用：`docs/p3/live-task.json` / `live-output.txt`（任务 `p2-9e5ade35`，修复→真实 B2 NEEDS_CHANGES→返工→真实 B2 PASS），本轮未重复消耗模型额度。
