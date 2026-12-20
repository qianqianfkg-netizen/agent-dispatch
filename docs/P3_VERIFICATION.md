# P3 报告：Bug 修复、独立审查与自动返工（含 NEEDS_CHANGES 整改）

日期：2026-12-20 · **范围、基线及差异修复已在工作树完成，当前结果见第六节。** 前五节为历史验收记录。

## 一、初版交付内容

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


## 五、第三次复审 NEEDS_CHANGES 整改记录（2026-12-20）

本轮保留已通过的会话身份校验、暂停选项白名单、内容指纹与完成状态修复；继续离线整改与反向回归，未调用真实模型、未修改宿主权限或绕过沙箱。

| 审查问题 | 修复内容 | 反向/正向测试 |
|---|---|---|
| 允许范围明确匹配，禁止关键词扩大；先查范围再快验 | `scope_allows` 仅接受明确全项目标记（精确等于 `项目目录内/项目目录/全项目/*/all/project`）或显式路径/glob 列表，不再因字符串包含“项目目录”放行；`_after_b1` 先检查改动是否越界（越界即暂停 `scope_expansion_required`，不执行快验/审查），通过后才运行隔离快验 | `test_scope_keyword_does_not_expand_and_scope_checked_before_verify`（含关键词的范围不放行；越界时 `verification` 仍为 None，验证失败命令不执行） |
| 区分快验状态；无隔离能力暂停不降级 | `run_verify` 明确返回 `status`：`unconfigured`（未配置）、`isolation_unavailable`（宿主无有效沙箱隔离，未执行命令）、`cannot_start`（副本创建/启动失败）、`failed`（执行退出非 0/超时）、`passed`；macOS 使用既有 `sandbox-exec` 限制写入副本外路径，无隔离能力时**不再降级直接执行**；调度器映射 `verification_missing` / `verification_isolation_unavailable` / `verification_unavailable` / `verification_failed` 并暂停 | `test_verify_statuses_and_no_silent_degradation`（五种状态单测；无沙箱时命令未执行、原项目无写入）；`test_no_isolation_pauses_and_never_degrades_in_scheduler`（进程内 mock 宿主无沙箱：暂停且不进入审查）；`test_verify_absolute_path_cannot_pollute_project` |
| 无改动但已配置快验且无法执行不得完成 | `_after_b1` 无代码改动分支也执行已配置快验：`failed`/`isolation_unavailable`/`cannot_start` 均暂停，不得进入 `NO_CODE_CHANGES` 完成；仅未配置快验或快验通过时才允许无改动跳过审查 | `test_no_changes_with_configured_verify_failure_cannot_complete`；`test_no_isolation_pauses_and_never_degrades_in_scheduler`（无改动 + 快验无法执行 → 暂停、无 final_brief） |
| 严格识别大小写/空格等变体冲突结论 | `parse_review_verdict` 用大小写不敏感的 `review[\s_]*verdict\s*[:：]` 扫描全文，任何变体行出现多于一行即无效；首行必须精确 `REVIEW_VERDICT: (PASS|NEEDS_CHANGES|CANNOT_VERIFY)`（要求标准大写与单空格、英文冒号） | `test_strict_review_verdict_parser` 新增大小写、双空格、空格变体冒号、全角冒号、`REVIEW VERDICT:`、第二行小写冲突等断言；`test_conflicting_verdict_text_pauses_review` |
| 修复改动归属（预先删除/同文件用户修改/重命名源） | `git_snapshot` 对 `R` 重命名记录源路径为删除项；`git_delta` 预先不存在的路径不再归为任务删除，重命名源归 `deleted`、目标归 `added`；`save_baseline_files` 保存派活前脏/未跟踪文件副本，`diff_evidence_text` 相对基线副本生成差异，用户原有同文件修改不再显示为本任务增删 | `test_preexisting_deleted_file_not_attributed`；`test_rename_source_attributed_as_deleted_and_dest_added`；`test_same_file_preexisting_user_edit_not_attributed_in_review_diff`（审查提示含 `+TASK_EDIT_LINE`，不含 `+/-USER_EDIT_LINE`）；`test_deleted_file_attribution_and_preexisting_dirty_untouched` |
| 继续返工仅允许额外一轮，保留累计/历史/各轮证据 | `rework_rounds` 不再清零；`max_rework_rounds` 默认 2，`continue_rework` 仅在未使用过时提供，授权后 `max_rework_rounds = 当前已返工数 + 1`、`continue_rework_used=true`；新增 `rework_history` 记录每轮问题、修复前后变更指纹/摘要、验证前后状态、会话/Provider/模型；`review_history` 保留每轮问题 | `test_no_progress_continue_rework_decision_works`（累计 rounds=2、2 条返工证据、历史问题保留）；`test_continue_rework_only_allows_one_extra_round_and_keeps_history`（额外一轮后再次暂停且不再提供 continue_rework；累计 rework=2、review=3、rework_history=2，无多余启动） |
| 每次启动执行器前重新检查 Skill | `scheduler._start_pi` 新增 `_pre_start_skill_check` 钩子（在任何 B1 初次/返工/切 Provider 启动前执行）；P3 每次重读 bugfix/review Skill 的 `exists/readable/sha256`，缺失或不可读直接 `failed` 且不启动、不记录加载成功；B2 `_run_review_round` 与 `_run_review_pi` 启动前再次刷新检查 review Skill | `test_skill_rechecked_before_each_executor_start`（B1 返工前 bugfix Skill 消失 → 仅 B1+审查1 启动、无返工 prompt/写入；B1 完成后 review Skill 消失 → 仅 B1 启动、无 b2 skills_loaded、暂停 `review_skill_missing`） |

### 宿主环境限制与代码缺陷区分

- 本机 macOS 具备 `/usr/bin/sandbox-exec`，验证隔离使用既有系统沙箱能力，未修改任何宿主权限或安全设置。
- `isolation_unavailable` 的测试通过 mock `p3_helpers._sandbox_command` 模拟「宿主无有效沙箱能力」环境限制；代码行为是暂停而非静默降级，属于对宿主限制的显式处理，不是代码缺陷。若在无该能力的宿主运行，快验会按设计暂停并交 A 决定。

### 回归结果

- `python3.12 tests/test_p3_scheduler.py`：**33/33 通过**（原有 24 条保留 + 新增 9 条）。
- `python3.12 tests/test_p2_scheduler.py`：**4/4 通过**。
- 未重复调用真实模型；复用 `docs/p3/live-task.json`（`p2-9e5ade35`）真实 Pi 正向闭环证据。未推送、未进入 P4。

## 六、基于 458fb86 的三项修复

1. **基线正文不再写入任务状态目录。** 初次启动前检查通过后，只在进程内缓存范围内已有修改的文件正文。完成、失败和取消时释放。状态中保留路径和指纹。常见凭据路径（如 `.env`、`credentials.json`、私钥文件）排除在基线正文、快验临时副本和审查正文之外。文件名规则无法辨别普通文件中的所有敏感信息。未访问或清理旧版状态目录。
2. **先计算差异，再限制展示长度。** 干净文件使用派活时的 Git 提交，已有修改使用内存基线。仅新增文件从空内容比较。展示最多 4,000 个字符，超出时注明省略。单文件上限 4 MB，单任务内存基线上限 20 MB。如果更改涉及无法完整还原的基线（如进程重启、超限或已批准扩围的原有脏文件），暂停为 `evidence_unavailable`，不把原文误判成新增。
3. **授权使用明确路径。** `allowed_scope` 推荐传 `["src/app.py", "tests/**"]`。目录前缀按路径段匹配，`*` 不跨目录，`**` 可跨目录。省略字段沿用整个项目。兼容精确全项目标记、简单路径字符串与有限的正向旧写法。中文或含空格的路径使用数组。混合允许与禁止的句子、空列表及非法路径在启动前暂停为 `invalid_scope`，需重新派活。B1 已产生的越界改动仍在快验和 B2 之前拦截。

### 本轮复测

- `TMPDIR=/tmp python3.12 -B tests/test_p3_evidence.py` 通过 8/8。覆盖无效范围零启动、路径数组越界暂停、预检失败无副本、敏感路径过滤、长文件末尾变更、用户预改动及任务完成后释放缓存。含一个模拟快验通过的 fake Pi 审查用例。
- 原 P2 为 2/4、P3 为 8/33，与本宿主修改前结果相同。单独执行 `run_verify(..., "true")` 返回 71 和 `sandbox_apply: Operation not permitted`。当前宿主不能启动第二层系统沙箱，仍会记为验证失败。未关闭沙箱或放宽权限。
- 另在进程内模拟快验返回值，调用原 MCP 处理函数，复测 30 项调度用例全部通过。排除了 7 项依赖快验执行、失败或隔离状态的用例。这组结果不计入原始实机通过数。未调用真实模型。
- **独立复核（Pi 宿主，非 Codex 嵌套沙箱）**：`tests/test_p2_scheduler.py` **4/4**、`tests/test_p3_evidence.py` **8/8**、`tests/test_p3_scheduler.py` **33/33** 全部通过；此前文档记录的 2/4、8/33 及 `sandbox_apply: Operation not permitted` 是 Codex 宿主内嵌套 sandbox 的环境限制，不是代码缺陷。已核对新增源码与测试无越权/泄密回归，同意提交并进入 P4。
