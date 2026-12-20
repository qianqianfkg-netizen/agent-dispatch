#!/usr/bin/env python3
"""P3 scheduler extension: baseline/diff + isolated verify + independent read-only review + rework loop."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

if __package__:
    from . import p3_helpers as h, p3_evidence as evidence
    from .scheduler import PiRpc, Scheduler, SchedulerConfig, _now
else:
    import p3_helpers as h
    import p3_evidence as evidence
    from scheduler import PiRpc, Scheduler, SchedulerConfig, _now

BUGFIX_TYPES = {"bugfix", "bug_fix", "bug"}
REVIEW_TIMEOUT_SEC = 180.0
PAUSE_REASONS = {
    "verification_failed", "verification_missing", "review_skill_missing",
    "review_interrupted", "review_unparseable_verdict", "review_cannot_verify",
    "review_session_not_independent", "review_mutated_worktree", "review_no_progress",
    "session_missing", "scope_expansion_required", "rework_no_changes",
    "verification_isolation_unavailable", "verification_unavailable",
    "invalid_scope", "evidence_unavailable",
}


class P3Scheduler(Scheduler):
    def __init__(self, config: SchedulerConfig):
        super().__init__(config)
        self._baselines: dict[str, dict[str, bytes]] = {}
        self._staging: dict[str, dict[str, Any]] = {}

    def _save(self, task: dict[str, Any]) -> None:
        if task["status"] in ("failed", "cancelled", "completed"):
            self._baselines.pop(task["id"], None)
            staging = self._staging.pop(task["id"], None)
            if staging:
                shutil.rmtree(Path(staging["workdir"]).parent, ignore_errors=True)
        super()._save(task)

    def _needs_bugfix_skill(self, task: dict[str, Any]) -> bool:
        return task.get("task_type") in BUGFIX_TYPES

    # ------------------------------------------------------------------ hooks
    def _prepare_task(self, task: dict[str, Any], args: dict[str, Any]) -> None:
        task["review_skill"] = h.skill_info(self.cfg.review_skill_path)
        if self._needs_bugfix_skill(task):
            task["bugfix_skill"] = h.skill_info(self.cfg.bugfix_skill_path)
        task["verify_command"] = args.get("verify_command")
        task["p3_enabled"] = True
        task["p3_finalized"] = False
        task["p3_stage"] = "b1"
        task["review_history"] = []
        task["rework_rounds"] = 0
        task["review_round"] = 0
        task["changes"] = None
        task["verification"] = None
        task["skills_loaded"] = []
        task["scope_approved_files"] = []
        task["had_code_changes"] = False
        task["max_rework_rounds"] = 2
        task["continue_rework_used"] = False
        task["rework_history"] = []

    def _ensure_workspace(self, task: dict[str, Any]) -> None:
        project = Path(task["project"])
        if "baseline" not in task:
            baseline = h.git_snapshot(project)
            task["baseline"] = baseline
            self._baselines[task["id"]] = evidence.capture_baseline(project, baseline, task["allowed_scope"])
        if task.get("executor_workdir") and task["id"] in self._staging:
            return
        workroot = self.cfg.state_dir / "work" / task["id"]
        workdir = workroot / "workspace"
        if workroot.exists():
            shutil.rmtree(workroot, ignore_errors=True)
        workroot.mkdir(parents=True, exist_ok=True)
        h._copy_isolated(project, workdir)
        staging_baseline = h.git_snapshot(workdir)
        task["executor_workdir"] = str(workdir)
        self._staging[task["id"]] = {
            "workdir": str(workdir), "baseline": staging_baseline, "touched": set(),
        }

    def _preflight(self, task: dict[str, Any]) -> None:
        if not evidence.scope_patterns(task["allowed_scope"]):
            self._pause(task, "invalid_scope", "允许范围无法明确解析，请用相对路径数组重新派活")
            return
        if self._needs_bugfix_skill(task):
            skill = task.get("bugfix_skill") or {}
            if not (skill.get("exists") and skill.get("readable") and skill.get("sha256")):
                task["status"] = "failed"
                task["current_step"] = "failed"
                task["error"] = "oil-bug-fix Skill 缺失或不可读，禁止执行"
                return
        review = task.get("review_skill") or {}
        if not (review.get("exists") and review.get("readable") and review.get("sha256")):
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = "oil-code-review Skill 缺失或不可读，禁止执行"
            return
        self._ensure_workspace(task)

    def _initial_prompt(self, task: dict[str, Any]) -> str:
        prompt = super()._initial_prompt(task)
        if self._needs_bugfix_skill(task):
            skill = task.get("bugfix_skill") or {}
            if skill.get("exists") and skill.get("readable") and skill.get("sha256"):
                prompt += (
                    f"\n[bugfix Skill] 本轮通过 --skill 加载 oil-bug-fix（{skill.get('path')}，sha256={skill.get('sha256')}）。"
                    "最终报告必须明确写出：复现步骤/现象、根因、同类影响、修复前后证据、回归检查；"
                    "无法复现时说明依据与不确定性。不要执行 git add/commit/push。"
                )
        return prompt

    def _pre_start_skill_check(self, task: dict[str, Any]) -> str | None:
        if self._needs_bugfix_skill(task):
            skill = h.skill_info(self.cfg.bugfix_skill_path)
            task["bugfix_skill"] = skill
            if not (skill.get("exists") and skill.get("readable") and skill.get("sha256")):
                return "oil-bug-fix Skill 缺失或不可读，禁止启动执行器"
        review = h.skill_info(self.cfg.review_skill_path)
        task["review_skill"] = review
        if not (review.get("exists") and review.get("readable") and review.get("sha256")):
            return "oil-code-review Skill 缺失或不可读，禁止启动执行器"
        self._ensure_workspace(task)
        return None

    def _wrap_pi_command(self, task: dict[str, Any], args: list[str]) -> list[str]:
        if sys.platform != "darwin":
            return args
        sb = shutil.which("sandbox-exec") or ("/usr/bin/sandbox-exec" if Path("/usr/bin/sandbox-exec").exists() else None)
        if not sb:
            return args
        st = self._staging.get(task["id"])
        if not st:
            return args
        workdir = Path(st["workdir"]).resolve()
        allowed = {str(workdir), str(workdir.parent / "tmp")}
        if self.cfg.session_dir:
            allowed.add(str(Path(self.cfg.session_dir).resolve()))
        allowed.add(str((self.cfg.state_dir / "fake").resolve()))
        pi_agent = Path(os.environ.get("PI_CODING_AGENT_DIR") or (Path.home() / ".pi" / "agent"))
        allowed.add(str(pi_agent.resolve()))
        for extra in ("/tmp", "/private/tmp"):
            if Path(extra).exists():
                allowed.add(str(Path(extra).resolve()))
        rules = []
        for path in sorted(allowed):
            real = path.replace("\\", "/").replace('"', '\\"')
            rules.append(f'(allow file-write* (subpath "{real}"))')
        for dev in ("/dev/null", "/dev/zero", "/dev/tty"):
            rules.append(f'(allow file-write* (literal "{dev}"))')
        profile = "(version 1)(allow default)(deny file-write*)" + "".join(rules)
        return [sb, "-p", profile, *args]

    def _pi_env(self, task: dict[str, Any]) -> dict[str, str] | None:
        st = self._staging.get(task["id"])
        if not st:
            return None
        env = os.environ.copy()
        tmp = Path(st["workdir"]).parent / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        env["TMPDIR"] = str(tmp)
        env["TMP"] = str(tmp)
        env["TEMP"] = str(tmp)
        return env

    def _extra_pi_args(self, task: dict[str, Any]) -> list[str]:
        if self._needs_bugfix_skill(task):
            skill = task.get("bugfix_skill") or {}
            if skill.get("exists") and skill.get("readable") and skill.get("sha256"):
                return ["--skill", str(skill["path"])]
        return []

    def _on_pi_session_ready(self, task: dict[str, Any], extra_args: list[str]) -> None:
        if not self._needs_bugfix_skill(task):
            return
        skill = task.get("bugfix_skill") or {}
        if "--skill" in extra_args and skill.get("sha256"):
            if not any(item.get("role") == "b1" for item in task.get("skills_loaded", [])):
                task.setdefault("skills_loaded", []).append({"role": "b1", "skill": "oil-bug-fix", **skill})

    def _current_change_fingerprint(self, task: dict[str, Any]) -> str:
        try:
            baseline = task.get("baseline")
            if not baseline:
                return ""
            project = Path(task["project"])
            return h.changes_fingerprint(h.git_delta(baseline, h.git_snapshot(project), project))
        except Exception:
            return ""

    def _handle_success(self, task: dict[str, Any], rt: dict[str, Any]) -> bool:
        if not task.get("p3_enabled") or task.get("p3_finalized"):
            return False
        task["result"] = rt["final_text"]
        task["b1_result"] = rt["final_text"]
        self._after_b1(task)
        return True

    def _snapshot(self, task: dict[str, Any]) -> dict[str, Any]:
        snap = super()._snapshot(task)
        for key in ("final_brief", "changes", "verification", "review_history", "rework_history",
                    "skills_loaded", "review_verdict", "rework_rounds", "out_of_scope", "scope_approved_files"):
            if key in task:
                snap[key] = task[key]
        return snap

    def _sync_staging_to_project(self, task: dict[str, Any], staging: dict[str, Any], touched: set[str]) -> None:
        workdir = Path(staging["workdir"]).resolve()
        project = Path(task["project"]).resolve()
        for rel in sorted(touched):
            if not evidence.safe_rel(rel):
                continue
            src = workdir / rel
            dst = project / rel
            if src.is_symlink():
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.is_symlink() or dst.is_file():
                    dst.unlink()
                try:
                    os.symlink(os.readlink(src), dst)
                except Exception:
                    pass
                continue
            if src.exists() and src.is_file() and src.resolve().is_relative_to(workdir):
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.is_symlink():
                    dst.unlink()
                dst.write_bytes(src.read_bytes())
            else:
                if dst.is_symlink() or dst.is_file():
                    dst.unlink()

    # ------------------------------------------------------------------ P3 stages
    def _after_b1(self, task: dict[str, Any]) -> None:
        project = Path(task["project"])
        baseline = task.get("baseline") or h.git_snapshot(project)
        staging = self._staging.get(task["id"])
        task["b1_result"] = task.get("result") or task.get("b1_result")

        def record_rework(delta: dict[str, Any]) -> None:
            if task.get("p3_stage") == "reworking" and task.get("rework_history"):
                entry = task["rework_history"][-1]
                if entry.get("status") == "started":
                    entry.update({
                        "status": "b1_completed",
                        "completed_at": _now(),
                        "changes_after": h.changes_fingerprint(delta),
                        "changes_after_summary": h.changes_summary(delta),
                        "b1_result": task.get("b1_result"),
                    })

        if staging:
            workdir = Path(staging["workdir"])
            staged_current = h.git_snapshot(workdir)
            staged_changes = h.git_delta(staging["baseline"], staged_current, workdir)
            changed_paths = set(staged_changes["files"])
            approved = task.get("scope_approved_files") or []
            # 越界/敏感文件在同步回真实项目之前拦截：未批准前真实项目零改动
            out_of_scope = sorted(p for p in changed_paths
                                  if not evidence.scope_allows(task.get("allowed_scope"), p, approved))
            if out_of_scope:
                task["changes"] = staged_changes
                task["out_of_scope"] = out_of_scope
                record_rework(staged_changes)
                task["p3_stage"] = "reviewing"
                task["status"] = "reviewing"
                task["current_step"] = "reviewing"
                self._save(task)
                self._pause(task, "scope_expansion_required",
                            f"改动超出允许范围: {', '.join(out_of_scope)}", extra={"out_of_scope": out_of_scope})
                return
            sensitive = sorted(p for p in changed_paths if evidence.sensitive_path(p))
            if sensitive:
                task["changes"] = staged_changes
                record_rework(staged_changes)
                task["p3_stage"] = "reviewing"
                task["status"] = "reviewing"
                task["current_step"] = "reviewing"
                self._save(task)
                self._pause(task, "evidence_unavailable", "改动包含敏感文件，已暂停快验和审查")
                return
            touched = set(staging.get("touched") or set()) | changed_paths
            self._sync_staging_to_project(task, staging, touched)
            staging["touched"] = touched

        current = h.git_snapshot(project)
        changes = h.git_delta(baseline, current, project)
        task["changes"] = changes
        record_rework(changes)
        task["p3_stage"] = "reviewing"
        task["status"] = "reviewing"
        task["current_step"] = "reviewing"
        self._save(task)
        has_rework = task.get("rework_rounds", 0) > 0

        def verification_pause(verification: dict[str, Any]) -> None:
            status = verification.get("status")
            if status == "isolation_unavailable":
                self._pause(task, "verification_isolation_unavailable",
                            verification.get("output") or "当前宿主缺少有效沙箱隔离能力，未执行快验")
            elif status == "cannot_start":
                self._pause(task, "verification_unavailable",
                            verification.get("output") or "快验无法启动")
            else:
                self._pause(task, "verification_failed",
                            f"快验失败（exit={verification.get('exit_code')}）: {verification.get('output', '')[-500:]}")

        if not changes["files"]:
            verification = h.run_verify(project, task.get("verify_command"))
            task["verification"] = verification
            if task.get("rework_history"):
                entry = task["rework_history"][-1]
                if entry.get("status") == "b1_completed":
                    entry["verification_after"] = {
                        "status": verification.get("status"),
                        "exit_code": verification.get("exit_code"),
                    }
            status = verification.get("status")
            if status not in ("unconfigured", "passed"):
                self._save(task)
                verification_pause(verification)
                return
            self._save(task)
            if has_rework or task.get("had_code_changes"):
                self._pause(task, "rework_no_changes",
                            "返工后相对基线无代码改动（可能恢复原始缺陷或撤销改动），不得标记完成")
                return
            task["review_history"].append({
                "round": 0, "verdict": "SKIPPED_NO_CODE_CHANGES", "issues": "",
                "session_id": None, "worktree_unchanged": True, "changes_fp": h.changes_fingerprint(changes),
            })
            self._finalize(task, "NO_CODE_CHANGES")
            return
        task["had_code_changes"] = True
        # 1) 先检查允许范围，越界时不得执行快验或审查
        approved = task.get("scope_approved_files") or []
        out_of_scope = [p for p in changes["files"] if not evidence.scope_allows(task.get("allowed_scope"), p, approved)]
        if out_of_scope:
            task["out_of_scope"] = out_of_scope
            self._pause(task, "scope_expansion_required",
                        f"改动超出允许范围: {', '.join(out_of_scope)}", extra={"out_of_scope": out_of_scope})
            return
        task["out_of_scope"] = None
        if any(evidence.sensitive_path(path) for path in changes["files"]):
            self._pause(task, "evidence_unavailable", "改动包含敏感文件，已暂停快验和审查")
            return
        # 2) 再进行隔离快验
        verification = h.run_verify(project, task.get("verify_command"))
        task["verification"] = verification
        if task.get("rework_history"):
            entry = task["rework_history"][-1]
            if entry.get("status") == "b1_completed":
                entry["verification_after"] = {
                    "status": verification.get("status"),
                    "exit_code": verification.get("exit_code"),
                }
        status = verification.get("status")
        if status == "unconfigured":
            self._save(task)
            self._pause(task, "verification_missing", "未配置快验，不能放行代码改动")
            return
        if status != "passed":
            self._save(task)
            verification_pause(verification)
            return
        review_skill = h.skill_info(self.cfg.review_skill_path)
        task["review_skill"] = review_skill
        if not (review_skill.get("exists") and review_skill.get("readable") and review_skill.get("sha256")):
            self._save(task)
            self._pause(task, "review_skill_missing", "oil-code-review Skill 缺失或不可读，无法启动独立审查")
            return
        self._save(task)
        self._run_review_round(task, project, changes)

    def _review_prompt(self, task: dict[str, Any], project: Path, changes: dict[str, Any],
                       previous_issues: str | None) -> str:
        verification = task.get("verification") or {}
        verify_text = json.dumps({
            "command": verification.get("command"), "ran": verification.get("ran"),
            "exit_code": verification.get("exit_code"), "isolated": verification.get("isolated"),
            "sandboxed": verification.get("sandboxed"), "output": verification.get("output", "")[-800:],
        }, ensure_ascii=False)
        parts = [
            "[Agent Dispatch 复核审查]",
            f"任务号: {task['id']}",
            f"原始需求: {task.get('user_request')}",
            f"允许范围: {task.get('allowed_scope')}",
            f"已批准范围外文件: {json.dumps(task.get('scope_approved_files') or [], ensure_ascii=False)}",
            f"验收标准: {json.dumps(task.get('acceptance') or [], ensure_ascii=False)}",
            f"真实改动: {h.changes_summary(changes)}",
            f"改动文件: {json.dumps(changes.get('files') or [], ensure_ascii=False)}",
            f"验证证据: {verify_text}",
            "差异/证据片段:\n" + evidence.diff_evidence_text(
                project, changes, task["baseline"], self._baselines.get(task["id"])),
        ]
        if previous_issues:
            parts.append("上一轮审查问题（复审聚焦相关改动及关联风险）:\n" + previous_issues[:2000])
        parts.append(
            "你是独立只读审查者（全新会话，不继承执行者聊天记录）。已通过 --skill 加载 oil-code-review，"
            "只能读取/搜索当前项目目录内且在允许范围内的文件；不得读取项目外路径、符号链接目标或与任务无关的敏感文件；"
            "不得修改仓库或执行写操作。\n"
            "请逐条核对验收标准：任一验收项未满足、未被验证或与任务说明冲突，必须返回 NEEDS_CHANGES 并写明，"
            "不得以首轮限制、用户未要求等理由豁免验收标准。\n"
            "最终回复第一行必须严格为以下之一（不得有多余前缀或第二个 VERDICT 行）：\n"
            "REVIEW_VERDICT: PASS\nREVIEW_VERDICT: NEEDS_CHANGES\nREVIEW_VERDICT: CANNOT_VERIFY\n"
            "若 NEEDS_CHANGES，每条问题写清：位置、影响、证据、验证办法；证据不足或未运行验证不得报 PASS。"
        )
        return "\n".join(parts)

    def _run_review_pi(self, project: Path, provider: str, model: str, prompt: str,
                       forbidden_sessions: set[str]) -> dict[str, Any]:
        skill = self.cfg.review_skill_path
        skill_now = h.skill_info(skill)
        if not (skill_now.get("exists") and skill_now.get("readable") and skill_now.get("sha256")):
            return {"session_id": None, "final_text": "", "error": "oil-code-review Skill 缺失或不可读",
                    "actual_provider": None, "actual_model": None, "settled": False, "aborted": False,
                    "prompt_sent": False, "session_invalid": False, "skill_invalid": True}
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
        prompt_sent = False
        cursor = 0
        try:
            rpc.send({"id": "state", "type": "get_state"})
            deadline = time.time() + 15
            while time.time() < deadline:
                recs, cursor = rpc.snapshot(cursor)
                for rec in recs:
                    if rec.get("type") == "response" and rec.get("command") == "get_state" and rec.get("success"):
                        data = rec.get("data") or {}
                        session_id = data.get("sessionId") or data.get("session_id") or session_id
                if session_id is not None or rpc.proc.poll() is not None:
                    break
                time.sleep(0.05)
            if not session_id or session_id in forbidden_sessions:
                rpc.close()
                return {"session_id": session_id, "final_text": "", "error": "审查会话身份无效或复用了已有会话",
                        "actual_provider": None, "actual_model": None, "settled": False, "aborted": False,
                        "prompt_sent": False, "session_invalid": True}
            rpc.send({"id": "prompt-review", "type": "prompt", "message": prompt})
            prompt_sent = True
            deadline = time.time() + REVIEW_TIMEOUT_SEC
            while time.time() < deadline:
                recs, cursor = rpc.snapshot(cursor)
                for rec in recs:
                    rtype = rec.get("type")
                    if rtype == "message_end":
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
            "settled": settled, "aborted": aborted, "prompt_sent": prompt_sent, "session_invalid": False,
        }

    def _run_review_round(self, task: dict[str, Any], project: Path, changes: dict[str, Any]) -> None:
        review_skill = h.skill_info(self.cfg.review_skill_path)
        task["review_skill"] = review_skill
        if not (review_skill.get("exists") and review_skill.get("readable") and review_skill.get("sha256")):
            self._pause(task, "review_skill_missing", "oil-code-review Skill 缺失或不可读，未启动审查")
            return
        provider = task.get("current_provider") or task.get("actual_provider")
        model = task.get("current_model") or task.get("actual_model")
        if not provider or not model:
            self._pause(task, "review_interrupted", "缺少可用的 Provider/模型，无法启动独立审查")
            return
        previous_issues = task.get("current_review_issues")
        before = h.git_snapshot(project)
        b1_session = task.get("session_id")
        prior_sessions = {r.get("session_id") for r in task.get("review_history", []) if r.get("session_id")}
        forbidden = set(prior_sessions)
        if b1_session:
            forbidden.add(str(b1_session))
        try:
            prompt = self._review_prompt(task, project, changes, previous_issues)
        except evidence.EvidenceUnavailable as error:
            self._pause(task, "evidence_unavailable", str(error))
            return
        review = self._run_review_pi(project, str(provider), str(model), prompt, forbidden)
        if review.get("skill_invalid"):
            self._save(task)
            self._pause(task, "review_skill_missing", "oil-code-review Skill 缺失或不可读，未启动审查")
            return
        if review.get("prompt_sent"):
            task["skills_loaded"].append({"role": "b2", "skill": "oil-code-review", **(task.get("review_skill") or {})})
        after = h.git_snapshot(project)
        worktree_unchanged = before == after
        task["review_round"] = task.get("review_round", 0) + 1
        record: dict[str, Any] = {
            "round": task["review_round"], "session_id": review.get("session_id"),
            "actual_provider": review.get("actual_provider"), "actual_model": review.get("actual_model"),
            "worktree_unchanged": worktree_unchanged, "changes_fp": h.changes_fingerprint(changes),
            "at": _now(),
        }
        task["review_history"].append(record)
        if review.get("session_invalid"):
            record["verdict"] = "SESSION_INVALID"
            record["error"] = review.get("error") or "审查会话身份无效或复用了已有会话"
            self._save(task)
            self._pause(task, "review_session_not_independent",
                        "B2 必须是全新独立会话（不能缺失会话号，也不能复用 B1 或此前审查会话）；未发送任务")
            return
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
            self._pause(task, "review_unparseable_verdict", "审查回复未按严格格式给出唯一 REVIEW_VERDICT")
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
            approved = task.get("scope_approved_files") or []
            out_of_scope = [p for p in changes["files"] if not evidence.scope_allows(task.get("allowed_scope"), p, approved)]
            if out_of_scope:
                task["out_of_scope"] = out_of_scope
                self._save(task)
                self._pause(task, "scope_expansion_required",
                            f"改动超出允许范围: {', '.join(out_of_scope)}", extra={"out_of_scope": out_of_scope})
                return
            self._save(task)
            self._finalize(task, "PASS")
            return
        issue_signature = hashlib.sha256(issues.strip().encode("utf-8")).hexdigest()[:16]
        current_fp = h.changes_fingerprint(changes)
        previous_sig = task.get("previous_issue_signature")
        previous_fp = task.get("last_review_changes_fp")
        task["current_review_issues"] = issues
        task["previous_issue_signature"] = issue_signature
        task["last_review_changes_fp"] = current_fp
        max_rounds = int(task.get("max_rework_rounds", 2))
        if (previous_sig is not None and issue_signature == previous_sig and previous_fp is not None
                and current_fp == previous_fp) or task.get("rework_rounds", 0) >= max_rounds:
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
        task.setdefault("rework_history", []).append({
            "round": task["rework_rounds"], "at": _now(), "issues": issues,
            "changes_before": h.changes_fingerprint(changes), "changes_before_summary": h.changes_summary(changes),
            "verification_before": {"status": verification.get("status"), "exit_code": verification.get("exit_code")},
            "session_id": task.get("session_id"), "provider": provider, "model": model, "status": "started",
        })
        self._save(task)
        rework_prompt = (
            f"[Agent Dispatch 返工] 任务号: {task['id']}\n"
            f"原始需求: {task.get('user_request')}\n"
            f"验收标准: {json.dumps(task.get('acceptance') or [], ensure_ascii=False)}\n"
            f"允许范围: {task.get('allowed_scope')}\n"
            f"已批准范围外文件: {json.dumps(task.get('scope_approved_files') or [], ensure_ascii=False)}\n"
            f"独立审查问题:\n{issues[:2500]}\n"
            f"当前改动: {h.changes_summary(changes)}\n"
            f"上次验证: command={verification.get('command')} exit={verification.get('exit_code')}\n"
            "请在原会话中核实这些问题，直接修复并重新自测；本轮按审查问题可修改验收所需的相关文件，"
            "但不得越出允许范围、不得执行 git add/commit/push；完成后报告修复内容、验证结果与未验证风险。"
        )
        self._start_pi(task, provider, model, rework_prompt, resume=True)

    def _pause(self, task: dict[str, Any], reason: str, detail: str, extra: dict[str, Any] | None = None) -> None:
        task["status"] = "blocked_needs_decision"
        task["p3_stage"] = "paused"
        task["current_step"] = "blocked_needs_decision"
        options: list[dict[str, Any]] = []
        if reason in ("verification_failed", "verification_isolation_unavailable", "verification_unavailable"):
            options.append({"id": "retry_verification", "label": "重新执行快验", "description": "在隔离副本重新跑验证。"})
        if reason in ("review_interrupted", "review_unparseable_verdict", "review_cannot_verify",
                      "review_session_not_independent"):
            options.append({"id": "retry_review", "label": "重新独立审查", "description": "重新开启全新只读 B2 会话复审。"})
        if reason == "review_no_progress" and not task.get("continue_rework_used"):
            options.append({"id": "continue_rework", "label": "继续让 B1 返工", "description": "仅允许额外一轮返工与复审。"})
        approval = None
        if reason == "scope_expansion_required":
            scope = task.get("out_of_scope") or (extra or {}).get("out_of_scope") or []
            approval = self._create_approval(
                task, "expand_scope", scope,
                risk="批准后允许修改允许范围外的文件并继续快验与独立审查",
                consequence_if_denied="保持暂停，不执行快验/审查，也不修改范围外文件",
            )
            options.append({"id": f"allow_scope_expansion:{approval['approval_id']}",
                            "label": "允许扩大允许范围", "approval_id": approval["approval_id"],
                            "description": "批准本次越界文件并继续验证与审查。"})
        options.append({"id": "stop_task", "label": "停止并交 A 处理", "description": "暂停自动流程，由 A 判断下一步。"})
        decision = {"reason": reason, "detail": detail, "locked": False, "skipped": [], "options": options}
        if extra:
            decision.update(extra)
        if approval is not None:
            decision["approval"] = {k: approval[k] for k in (
                "approval_id", "task_id", "operation", "scope", "risk", "consequence_if_denied",
                "created_at", "expires_at", "status")}
        task["decision"] = decision
        self._save(task)

    def _handle_decision(self, task: dict[str, Any], answer: str) -> dict[str, Any]:
        decision = task.get("decision") or {}
        options = [opt for opt in decision.get("options", []) if isinstance(opt, dict)]
        ids = {opt.get("id") for opt in options}
        if task.get("p3_enabled") and decision.get("reason") in PAUSE_REASONS:
            if answer not in ids:
                if answer.startswith("allow_scope_expansion:"):
                    approval_error = self._validate_approval(task, "expand_scope", answer.split(":", 1)[1])
                    if approval_error is not None:
                        task["decision"] = {**decision, "reply_error": approval_error}
                        self._save(task)
                        return self._snapshot(task)
                task["decision"] = {**decision, "reply_error": "无效的选择（仅允许已提供的选项）"}
                self._save(task)
                return self._snapshot(task)
            if answer == "stop_task":
                self._stop_task(task, reason="cancelled", approval_status="denied")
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
            if answer.startswith("allow_scope_expansion:"):
                approval_id = answer.split(":", 1)[1]
                approval_error = self._validate_approval(task, "expand_scope", approval_id)
                if approval_error is not None:
                    task["decision"] = {**decision, "reply_error": approval_error}
                    self._save(task)
                    return self._snapshot(task)
                self._resolve_approval(task, "approved")
                extra = list(task.get("scope_approved_files") or [])
                for p in decision.get("out_of_scope") or task.get("out_of_scope") or []:
                    if isinstance(p, str) and p not in extra:
                        extra.append(p)
                task["scope_approved_files"] = extra
                task["out_of_scope"] = None
                task["decision"] = None
                task["p3_stage"] = "b1"
                self._save(task)
                self._after_b1(task)
                return self._snapshot(task)
            if answer == "continue_rework":
                issues = str(task.get("current_review_issues") or decision.get("detail") or "")
                task["decision"] = None
                task["continue_rework_used"] = True
                task["max_rework_rounds"] = int(task.get("rework_rounds", 0)) + 1
                task["previous_issue_signature"] = None
                task["last_review_changes_fp"] = None
                self._save(task)
                provider = str(task.get("current_provider") or task.get("actual_provider"))
                model = str(task.get("current_model") or task.get("actual_model"))
                self._start_rework(task, provider, model, issues, task.get("changes") or {},
                                   task.get("verification") or {})
                return self._snapshot(task)
            return self._snapshot(task)
        return super()._handle_decision(task, answer)

    def _finalize(self, task: dict[str, Any], verdict: str) -> None:
        changes = task.get("changes") or {}
        verification = task.get("verification") or {}
        if verdict == "NO_CODE_CHANGES" and (task.get("rework_rounds", 0) > 0 or task.get("had_code_changes")):
            self._pause(task, "rework_no_changes", "返工后无代码改动，不得标记完成")
            return
        if changes.get("files") and not h.verification_passed(verification):
            self._pause(task, "verification_failed", "快验未通过/未运行，禁止标记完成")
            return
        if changes.get("files"):
            approved = task.get("scope_approved_files") or []
            out_of_scope = [p for p in changes["files"] if not evidence.scope_allows(task.get("allowed_scope"), p, approved)]
            if out_of_scope:
                task["out_of_scope"] = out_of_scope
                self._pause(task, "scope_expansion_required",
                            f"改动超出允许范围: {', '.join(out_of_scope)}", extra={"out_of_scope": out_of_scope})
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
