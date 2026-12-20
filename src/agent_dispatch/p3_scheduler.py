#!/usr/bin/env python3
"""P3 scheduler extension: baseline/diff + isolated verify + independent read-only review + rework loop."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

import p3_helpers as h
from scheduler import PiRpc, Scheduler, _now

BUGFIX_TYPES = {"bugfix", "bug_fix", "bug"}
REVIEW_TIMEOUT_SEC = 180.0
PAUSE_REASONS = {
    "verification_failed", "verification_missing", "review_skill_missing",
    "review_interrupted", "review_unparseable_verdict", "review_cannot_verify",
    "review_session_not_independent", "review_mutated_worktree", "review_no_progress",
    "session_missing",
}


class P3Scheduler(Scheduler):
    def _needs_bugfix_skill(self, task: dict[str, Any]) -> bool:
        return task.get("task_type") in BUGFIX_TYPES

    # ------------------------------------------------------------------ hooks
    def _prepare_task(self, task: dict[str, Any], args: dict[str, Any]) -> None:
        project = Path(task["project"])
        task["review_skill"] = h.skill_info(h.OIL_CODE_REVIEW_SKILL)
        if self._needs_bugfix_skill(task):
            task["bugfix_skill"] = h.skill_info(h.OIL_BUG_FIX_SKILL)
        task["verify_command"] = args.get("verify_command")
        task["baseline"] = h.git_snapshot(project)
        task["p3_enabled"] = True
        task["p3_finalized"] = False
        task["p3_stage"] = "b1"
        task["review_history"] = []
        task["rework_rounds"] = 0
        task["review_round"] = 0
        task["changes"] = None
        task["verification"] = None
        task["skills_loaded"] = []

    def _initial_prompt(self, task: dict[str, Any]) -> str:
        prompt = super()._initial_prompt(task)
        if self._needs_bugfix_skill(task):
            skill = task.get("bugfix_skill") or {}
            prompt += (
                f"\n[bugfix Skill] 已通过 --skill 加载 oil-bug-fix（{skill.get('path')}，sha256={skill.get('sha256')}）。"
                "最终报告必须明确写出：复现步骤/现象、根因、同类影响、修复前后证据、回归检查；"
                "无法复现时说明依据与不确定性。不要执行 git add/commit/push。"
            )
            if not any(item.get("role") == "b1" for item in task.get("skills_loaded", [])):
                task.setdefault("skills_loaded", []).append({"role": "b1", "skill": "oil-bug-fix", **skill})
        return prompt

    def _extra_pi_args(self, task: dict[str, Any]) -> list[str]:
        if self._needs_bugfix_skill(task):
            skill = task.get("bugfix_skill") or {}
            if skill.get("exists") and skill.get("path"):
                return ["--skill", str(skill["path"])]
        return []

    def _snapshot(self, task: dict[str, Any]) -> dict[str, Any]:
        snap = super()._snapshot(task)
        for key in ("final_brief", "changes", "verification", "review_history",
                    "skills_loaded", "review_verdict", "rework_rounds"):
            if key in task:
                snap[key] = task[key]
        return snap

    # ------------------------------------------------------------------ drive hook
    def _drive(self, task: dict[str, Any]) -> None:
        super()._drive(task)
        if not task.get("p3_enabled") or task.get("p3_finalized"):
            return
        if task.get("status") == "completed":
            self._after_b1(task)

    # ------------------------------------------------------------------ P3 stages
    def _after_b1(self, task: dict[str, Any]) -> None:
        project = Path(task["project"])
        baseline = task.get("baseline") or h.git_snapshot(project)
        current = h.git_snapshot(project)
        changes = h.git_delta(baseline, current, project)
        task["changes"] = changes
        task["b1_result"] = task.get("result")
        task["verification"] = h.run_verify(project, task.get("verify_command"))
        task["p3_stage"] = "reviewing"
        task["status"] = "reviewing"
        task["current_step"] = "reviewing"
        self._save(task)
        if not changes["files"]:
            task["review_history"].append({
                "round": 0, "verdict": "SKIPPED_NO_CODE_CHANGES", "issues": "",
                "session_id": None, "worktree_unchanged": True, "changes_fp": h.changes_fingerprint(changes),
            })
            self._finalize(task, "NO_CODE_CHANGES")
            return
        review_skill = task.get("review_skill") or {}
        if not review_skill.get("exists"):
            self._pause(task, "review_skill_missing", "oil-code-review Skill 不存在，无法启动独立审查")
            return
        verification = task.get("verification") or {}
        if not verification.get("ran"):
            self._pause(task, "verification_missing", "未配置或无法执行快验，不能放行代码改动")
            return
        if not h.verification_passed(verification):
            detail = f"快验失败（exit={verification.get('exit_code')}）: {verification.get('output', '')[-500:]}"
            self._pause(task, "verification_failed", detail)
            return
        self._run_review_round(task, project, changes)

    def _review_prompt(self, task: dict[str, Any], project: Path, changes: dict[str, Any],
                       previous_issues: str | None) -> str:
        verification = task.get("verification") or {}
        verify_text = json.dumps({
            "command": verification.get("command"), "ran": verification.get("ran"),
            "exit_code": verification.get("exit_code"), "isolated": verification.get("isolated"),
            "output": verification.get("output", "")[-800:],
        }, ensure_ascii=False)
        parts = [
            "[Agent Dispatch 复核审查]",
            f"任务号: {task['id']}",
            f"原始需求: {task.get('user_request')}",
            f"允许范围: {task.get('allowed_scope')}",
            f"验收标准: {json.dumps(task.get('acceptance') or [], ensure_ascii=False)}",
            f"真实改动: {h.changes_summary(changes)}",
            f"改动文件: {json.dumps(changes.get('files') or [], ensure_ascii=False)}",
            f"验证证据: {verify_text}",
            "差异/证据片段:\n" + h.diff_evidence_text(project, changes),
        ]
        if previous_issues:
            parts.append("上一轮审查问题（复审聚焦相关改动及关联风险）:\n" + previous_issues[:2000])
        parts.append(
            "你是独立只读审查者（全新会话，不继承执行者聊天记录）。已通过 --skill 加载 oil-code-review，"
            "只能读取/搜索当前项目目录内且在允许范围内的文件；不得读取项目外路径、符号链接目标或与任务无关的敏感文件；"
            "不得修改仓库或执行写操作。\n"
            "请逐条核对验收标准：任一验收项未满足、未被验证或与任务说明冲突，必须返回 NEEDS_CHANGES 并写明，"
            "不得以首轮限制、用户未要求等理由豁免验收标准。\n"
            "最终回复第一行必须是以下之一：\nREVIEW_VERDICT: PASS\nREVIEW_VERDICT: NEEDS_CHANGES\nREVIEW_VERDICT: CANNOT_VERIFY\n"
            "若 NEEDS_CHANGES，每条问题写清：位置、影响、证据、验证办法；证据不足或未运行验证不得报 PASS。"
        )
        return "\n".join(parts)

    def _run_review_pi(self, project: Path, provider: str, model: str, prompt: str) -> dict[str, Any]:
        skill = h.OIL_CODE_REVIEW_SKILL
        args = [self.cfg.pi_bin, "--mode", "rpc", "--provider", provider, "--model", model,
                "--tools", "read,grep,find,ls", "--no-mcp", "--skill", skill]
        if self.cfg.session_dir:
            args.extend(["--session-dir", self.cfg.session_dir])
        rpc = PiRpc(args, str(project))
        session_id = None
        final_text = ""
        error = None
        actual_provider = None
        actual_model = None
        settled = False
        aborted = False
        cursor = 0
        try:
            rpc.send({"id": "state", "type": "get_state"})
            rpc.send({"id": "prompt-review", "type": "prompt", "message": prompt})
            deadline = time.time() + REVIEW_TIMEOUT_SEC
            while time.time() < deadline:
                recs, cursor = rpc.snapshot(cursor)
                for rec in recs:
                    rtype = rec.get("type")
                    if rtype == "response" and rec.get("command") == "get_state" and rec.get("success"):
                        data = rec.get("data") or {}
                        session_id = data.get("sessionId") or data.get("session_id") or session_id
                    elif rtype == "message_end":
                        msg = rec.get("message") or {}
                        if msg.get("role") == "assistant":
                            actual_provider = msg.get("provider") or actual_provider
                            actual_model = msg.get("model") or actual_model
                            parts = [c.get("text", "") for c in msg.get("content") or [] if c.get("type") == "text"]
                            if parts:
                                final_text = "".join(parts)
                            if msg.get("stopReason") == "error":
                                error = msg.get("errorMessage") or "assistant error"
                    elif rtype == "agent_settled":
                        settled = True
                        aborted = bool(rec.get("aborted"))
                if settled:
                    break
                if rpc.proc.poll() is not None:
                    time.sleep(0.1)
                    recs, cursor = rpc.snapshot(cursor)
                    for rec in recs:
                        if rec.get("type") == "agent_settled":
                            settled = True
                    break
                time.sleep(0.15)
        finally:
            rpc.close()
        return {
            "session_id": session_id, "final_text": final_text, "error": error,
            "actual_provider": actual_provider, "actual_model": actual_model,
            "settled": settled, "aborted": aborted,
        }

    def _run_review_round(self, task: dict[str, Any], project: Path, changes: dict[str, Any]) -> None:
        provider = task.get("current_provider") or task.get("actual_provider")
        model = task.get("current_model") or task.get("actual_model")
        if not provider or not model:
            self._pause(task, "review_interrupted", "缺少可用的 Provider/模型，无法启动独立审查")
            return
        previous_issues = task.get("current_review_issues")
        before = h.git_snapshot(project)
        task["skills_loaded"].append({"role": "b2", "skill": "oil-code-review", **(task.get("review_skill") or {})})
        self._save(task)
        review = self._run_review_pi(project, str(provider), str(model),
                                     self._review_prompt(task, project, changes, previous_issues))
        after = h.git_snapshot(project)
        worktree_unchanged = before == after
        task["review_round"] = task.get("review_round", 0) + 1
        b1_session = task.get("session_id")
        prior_sessions = {r.get("session_id") for r in task.get("review_history", []) if r.get("session_id")}
        record: dict[str, Any] = {
            "round": task["review_round"], "session_id": review.get("session_id"),
            "actual_provider": review.get("actual_provider"), "actual_model": review.get("actual_model"),
            "worktree_unchanged": worktree_unchanged, "changes_fp": h.changes_fingerprint(changes),
            "at": _now(),
        }
        task["review_history"].append(record)
        if not worktree_unchanged:
            record["verdict"] = "MUTATED_WORKTREE"
            self._save(task)
            self._pause(task, "review_mutated_worktree", "B2 审查期间工作树被改写，已暂停")
            return
        if (not review.get("settled") or review.get("aborted") or review.get("error")
                or not str(review.get("final_text") or "").strip()):
            record["verdict"] = "INTERRUPTED"
            record["error"] = review.get("error") or "审查中断或没有最终回复"
            self._save(task)
            self._pause(task, "review_interrupted", str(record["error"]))
            return
        if review.get("actual_provider") != provider or review.get("actual_model") != model:
            record["verdict"] = "MODEL_MISMATCH"
            self._save(task)
            self._pause(task, "review_interrupted", "审查会话实际 Provider/模型与要求不一致")
            return
        review_session = review.get("session_id")
        if not review_session or review_session == b1_session or review_session in prior_sessions:
            record["verdict"] = "SESSION_INVALID"
            record["error"] = "审查会话身份无效或复用了已有会话"
            self._save(task)
            self._pause(task, "review_session_not_independent",
                        "B2 必须是全新独立会话（不能缺失会话号，也不能复用 B1 或此前审查会话）")
            return
        verdict, issues = h.parse_review_verdict(str(review.get("final_text")))
        record["verdict"] = verdict or "UNPARSEABLE"
        record["issues"] = issues
        if verdict is None:
            self._save(task)
            self._pause(task, "review_unparseable_verdict", "审查回复缺少可识别的 REVIEW_VERDICT 行")
            return
        if verdict == "CANNOT_VERIFY":
            self._save(task)
            self._pause(task, "review_cannot_verify", issues or "审查表示证据不足无法验收")
            return
        if verdict == "PASS":
            if not h.verification_passed(task.get("verification")):
                self._save(task)
                self._pause(task, "verification_failed", "快验未通过/未运行，审查 PASS 不得放行")
                return
            self._save(task)
            self._finalize(task, "PASS")
            return
        # NEEDS_CHANGES
        issue_signature = hashlib.sha256(issues.strip().encode("utf-8")).hexdigest()[:16]
        current_fp = h.changes_fingerprint(changes)
        previous_sig = task.get("previous_issue_signature")
        previous_fp = task.get("last_review_changes_fp")
        task["current_review_issues"] = issues
        task["previous_issue_signature"] = issue_signature
        task["last_review_changes_fp"] = current_fp
        if (previous_sig is not None and issue_signature == previous_sig and previous_fp is not None
                and current_fp == previous_fp) or task.get("rework_rounds", 0) >= 2:
            self._save(task)
            self._pause(task, "review_no_progress",
                        f"同一问题连续两轮无新证据/无进展（已返工 {task.get('rework_rounds', 0)} 轮）")
            return
        self._start_rework(task, str(provider), str(model), issues, changes, task.get("verification") or {})

    def _start_rework(self, task: dict[str, Any], provider: str, model: str, issues: str,
                      changes: dict[str, Any], verification: dict[str, Any]) -> None:
        if not task.get("session_id"):
            self._pause(task, "session_missing", "缺少 B1 原会话号，无法续接返工")
            return
        task["rework_rounds"] = task.get("rework_rounds", 0) + 1
        task["p3_stage"] = "reworking"
        task["status"] = "running"
        task["current_step"] = "reworking"
        self._save(task)
        rework_prompt = (
            f"[Agent Dispatch 返工] 任务号: {task['id']}\n"
            f"原始需求: {task.get('user_request')}\n"
            f"验收标准: {json.dumps(task.get('acceptance') or [], ensure_ascii=False)}\n"
            f"允许范围: {task.get('allowed_scope')}\n"
            f"独立审查问题:\n{issues[:2500]}\n"
            f"当前改动: {h.changes_summary(changes)}\n"
            f"上次验证: command={verification.get('command')} exit={verification.get('exit_code')}\n"
            "请在原会话中核实这些问题，直接修复并重新自测；本轮按审查问题可修改验收所需的相关文件，"
            "但不得越出项目目录、不得执行 git add/commit/push；完成后报告修复内容、验证结果与未验证风险。"
        )
        self._start_pi(task, provider, model, rework_prompt, resume=True)

    def _pause(self, task: dict[str, Any], reason: str, detail: str) -> None:
        task["status"] = "blocked_needs_decision"
        task["p3_stage"] = "paused"
        task["current_step"] = "blocked_needs_decision"
        options: list[dict[str, Any]] = []
        if reason == "verification_failed":
            options.append({"id": "retry_verification", "label": "重新执行快验", "description": "在隔离副本重新跑验证。"})
        if reason in ("review_interrupted", "review_unparseable_verdict", "review_cannot_verify",
                      "review_session_not_independent"):
            options.append({"id": "retry_review", "label": "重新独立审查", "description": "重新开启全新只读 B2 会话复审。"})
        if reason == "review_no_progress":
            options.append({"id": "continue_rework", "label": "继续让 B1 返工", "description": "允许再一轮返工与复审。"})
        options.append({"id": "stop_task", "label": "停止并交 A 处理", "description": "暂停自动流程，由 A 判断下一步。"})
        task["decision"] = {"reason": reason, "detail": detail, "locked": False, "skipped": [], "options": options}
        self._save(task)

    def _handle_decision(self, task: dict[str, Any], answer: str) -> dict[str, Any]:
        decision = task.get("decision") or {}
        options = [opt for opt in decision.get("options", []) if isinstance(opt, dict)]
        ids = {opt.get("id") for opt in options}
        if task.get("p3_enabled") and decision.get("reason") in PAUSE_REASONS and answer in ids:
            if answer == "stop_task":
                task["status"] = "cancelled"
                task["current_step"] = "cancelled"
                task["decision"] = {**decision, "reply": "stop_task"}
                self._save(task)
                return self._snapshot(task)
            if answer == "retry_verification":
                task["decision"] = None
                task["p3_stage"] = "b1"
                self._save(task)
                self._after_b1(task)
                return self._snapshot(task)
            if answer == "retry_review":
                task["decision"] = None
                self._save(task)
                self._after_b1(task)
                return self._snapshot(task)
            if answer == "continue_rework":
                issues = str(task.get("current_review_issues") or decision.get("detail") or "")
                task["decision"] = None
                task["rework_rounds"] = 0
                task["previous_issue_signature"] = None
                task["last_review_changes_fp"] = None
                self._save(task)
                provider = str(task.get("current_provider") or task.get("actual_provider"))
                model = str(task.get("current_model") or task.get("actual_model"))
                self._start_rework(task, provider, model, issues, task.get("changes") or {},
                                   task.get("verification") or {})
                return self._snapshot(task)
        return super()._handle_decision(task, answer)

    def _finalize(self, task: dict[str, Any], verdict: str) -> None:
        changes = task.get("changes") or {}
        verification = task.get("verification") or {}
        if changes.get("files") and not h.verification_passed(verification):
            self._pause(task, "verification_failed", "快验未通过/未运行，禁止标记完成")
            return
        brief = {
            "task_id": task["id"],
            "status": "completed",
            "task_type": task.get("task_type"),
            "provider": task.get("actual_provider") or task.get("current_provider"),
            "model": task.get("actual_model") or task.get("current_model"),
            "session_id": task.get("session_id"),
            "changes": {k: changes.get(k) or [] for k in ("added", "modified", "deleted")},
            "verification": {"command": verification.get("command"), "exit_code": verification.get("exit_code")},
            "review": {
                "rounds": len(task.get("review_history") or []),
                "final_verdict": verdict,
                "rework_rounds": task.get("rework_rounds", 0),
            },
            "notes": "风险提示: 独立审查基于当前改动列表与验证证据；业务目标外风险未覆盖。",
        }
        task["final_brief"] = brief
        task["review_verdict"] = verdict
        task["p3_finalized"] = True
        task["p3_stage"] = "final"
        task["status"] = "completed"
        task["current_step"] = "completed"
        task["result"] = task.get("b1_result") or (
            f"完成（审查 {verdict}，返工 {task.get('rework_rounds', 0)} 轮）；"
            + h.changes_summary(changes)
            + f"；验证 exit={verification.get('exit_code')}"
        )
        self._save(task)
