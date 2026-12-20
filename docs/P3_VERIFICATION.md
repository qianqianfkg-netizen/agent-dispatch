# P3 报告：Bug 修复、独立审查与自动返工

日期：2026-12-20 · 状态：**P3 调度编排与异常暂停验收通过（确定性 fake Pi + 隔离 git 夹具；真实 Pi 仅验证只读/技能参数可加载）**

## 一、交付内容

- `src/agent_dispatch/p3_helpers.py`：
  - `git_snapshot` / `git_delta`：派活前记录仓库 HEAD 与已脏/未跟踪文件指纹；完成后计算本任务新增/修改/删除文件（含未跟踪文件），排除派活前就存在且未变化的用户原有工作。
  - `run_verify`：按任务 `verify_command` 在项目目录执行受限快验并保留命令、退出码、输出尾部（截断）。
  - `skill_info`：记录 Skill 路径、存在性与 sha256；`parse_review_verdict` 解析 `REVIEW_VERDICT:`。
- `src/agent_dispatch/p3_scheduler.py`（`P3Scheduler`，MCP server 使用该类）：
  - 任务 `task_type=bugfix` 时：B1 启动参数真实追加 `--skill <oil-bug-fix/SKILL.md>`（记录 sha256 与 `skills_loaded`），提示词补充复现/根因/同类影响/修复前后证据/回归检查要求；无法复现须说明依据与不确定性。
  - B1 完成后：计算基线差异与改动文件清单；有代码改动时启动 B2 全新只读会话（`--tools read,grep,find,ls --no-mcp --skill <oil-code-review/SKILL.md>`，不带 `--session`，不继承 B1 聊天），只给原始需求、允许范围、真实改动、验证证据；审查前后对比 git 快照确认工作树未被 B2 改写。
  - 审查结论三态：`PASS` → 汇总最终简报（A 只收简报）；`NEEDS_CHANGES` → 默认把问题（位置/影响/证据/验证办法）打回 B1 原 Pi 会话（`--session` 续接、同 Provider/模型）修复并重测，之后新建全新 B2 会话复审相关改动与关联风险；`CANNOT_VERIFY`/无 verdict/中断/改写工作树/技能缺失 → 暂停交 A 决策。
  - 两轮/无进展保护：返工后改动指纹与问题签名不变即暂停（`review_no_progress`）；最多 2 轮返工；不无限循环；B1/B2 不会互相触发下游审查。
  - 纯调研无代码改动：不启动代码审查，直接完成。
- `tests/fake_pi.py`：增加 P3 脚本化行为（B1 写入/返工步骤、B2 审查结论序列、退出无终态模拟中断），旧 P2 行为保持兼容。
- `tests/test_p3_scheduler.py`：隔离 git 夹具（含预先存在的用户未跟踪文件）验收。

## 二、验收证据

命令：`/Users/qianqian/.local/bin/python3.12 tests/test_p3_scheduler.py`（结果 **4/4 通过**，约 7.5s）；回归 `python3.12 tests/test_p2_scheduler.py` **4/4 通过**。

| 用例 | 验收覆盖 |
|---|---|
| `bugfix_review_bounce_rework_pass_and_brief` | 隔离 bug 夹具：B1 初次修复写入 `src/app.py`（带 `--skill oil-bug-fix`，sha256 已记录）；快验运行 exit=0；B2 全新只读会话发现遗漏返回 `NEEDS_CHANGES`（`--tools read,grep,find,ls`、`--no-mcp`、`--skill oil-code-review`、无 `--session`）；调度器自动打回 B1 原会话（`--session` 与 B1 会话一致、模型不变），B1 返工补充 `src/edge.py`；B2 再次全新会话复审返回 `PASS`；改动清单只含 `modified: src/app.py`、`added: src/edge.py`，不含预先存在的 `user-note.txt`；两次 B2 会话均独立且与 B1 不同；两次 `worktree_unchanged=true`；最终 `final_brief` 含审查轮次/返工次数/改动/验证；A 仅在完成时收到最终简报 |
| `review_interrupted_pauses` | B2 审查进程无终态退出 → `blocked_needs_decision`，`decision.reason=review_interrupted`，`review_history` 标记 `INTERRUPTED`，不继续返工（只启动 B1 + 中断审查） |
| `two_rounds_no_progress_pauses` | B2 连续两轮同一问题 `NEEDS_CHANGES`，B1 返工无改动（改动指纹不变）→ 第二轮即暂停 `review_no_progress`，返工 1 轮、审查 2 轮，不再循环（启动总数受限） |
| `pure_research_without_code_changes_skips_review` | 纯调研无代码改动 → 不启动 B2（仅 1 次 B1 启动），直接完成并返回结论 |

真实 Pi 参数可加载冒烟（不调用模型、不产生费用）：`pi --mode rpc --no-session --provider workbuddy-global --model deepseek-v4.1-flash --tools read,grep,find,ls --no-mcp --skill <oil-code-review/SKILL.md>` 与带 `--skill oil-bug-fix` 的 RPC `get_state` 均成功返回；证明真实 Pi 接受只读审查与技能参数。

## 三、未验证项 / 交接备注

- 真实模型对 `oil-bug-fix` / `oil-code-review` 的文字执行质量未做端到端 live 评定（避免不可控的长对话/额度消耗；编排层已由确定性夹具覆盖）；真实审查回复若缺少 `REVIEW_VERDICT:` 行会被暂停（`review_unparseable_verdict`），不会误报通过。
- P3 自动审查仅对 `task_type ∈ {bugfix, bug_fix, bug}` 自动启用；其他任务类型可后续按需扩展为「有代码改动即审查」。
- B2 只读由工具集 `read,grep,find,ls --no-mcp` 限制 + 审查前后 git 快照比对双保险；若 B2 期间工作树被外部改动同样会暂停（`review_mutated_worktree`）。
- 未做 P4 的审批/长任务超时/离线通知与 P5 的 DSH/跨宿主接管/成本统计。
