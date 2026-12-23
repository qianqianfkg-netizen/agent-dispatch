#!/usr/bin/env python3
"""P3 acceptance tests: bugfix skill, baseline/diff, independent B2 review, rework, pause cases."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from test_p2_scheduler import McpClient, P2TestBase

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "agent_dispatch"))
import p3_helpers as ph
import p3_scheduler as p3_mod
from scheduler import SchedulerConfig
from p3_scheduler import P3Scheduler

BUG_SKILL = "/Users/qianqian/Workspace/skills/oil-bug-fix/SKILL.md"
REVIEW_SKILL = "/Users/qianqian/Workspace/skills/oil-code-review/SKILL.md"


def sha256_file(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class P3SchedulerTests(P2TestBase):
    def setUp(self) -> None:
        super().setUp()
        self.project.mkdir(exist_ok=True)
        (self.project / "src").mkdir(exist_ok=True)
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (self.project / "README.md").write_text("# fixture\n", encoding="utf-8")
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "P3 Test")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "initial")
        # 预先存在的用户未跟踪文件：不能算进本任务改动
        (self.project / "user-note.txt").write_text("preexisting user work\n", encoding="utf-8")

    def git(self, *args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=str(self.project), capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, f"git {' '.join(args)} failed: {proc.stderr}")
        return proc.stdout

    def dispatch_bugfix(self, client: McpClient, verify_command: str, acceptance: list[str] | None = None) -> dict:
        return client.call({
            "action": "dispatch", "project": str(self.project),
            "user_request": "修复 add 函数的 bug", "acceptance": acceptance or ["src/app.py 返回 a+b"],
            "task_type": "bugfix", "model": "deepseek-v4.1-flash", "verify_command": verify_command,
        })

    def test_bugfix_review_bounce_rework_pass_and_brief(self) -> None:
        self.seed_hub("both_available")
        verify_cmd = "python3 -c \"import pathlib,sys; sys.exit(0 if 'fixed' in pathlib.Path('src/app.py').read_text() else 1)\""
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "复现: add 返回差值；根因: 运算符写错；同类影响: 仅 add；修复前后证据: - → +；回归检查: 待审查"},
                {"write_files": {"src/edge.py": "def add_edge():\n    return True\n"},
                 "final_text": "已按审查意见补充边界修复并重测"},
            ],
            "p3_reviews": [
                {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 缺少边界处理\n位置: src/app.py\n影响: 边界未覆盖\n证据: 无 src/edge.py\n验证办法: 补充边界文件并重跑验证"},
                {"text": "REVIEW_VERDICT: PASS\n审查通过"},
            ],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, verify_cmd, ["src/app.py 返回 a+b", "补充边界处理"])
            self.assertNotEqual(snap["status"], "failed", snap)
            task_id = snap["task_id"]
            snap = self.wait_until(client, task_id, timeout=20)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["review_verdict"], "PASS")
            self.assertEqual(snap["rework_rounds"], 1)
            self.assertEqual(len(snap["review_history"]), 2)
            self.assertEqual([r["verdict"] for r in snap["review_history"]], ["NEEDS_CHANGES", "PASS"])
            self.assertTrue(all(r["worktree_unchanged"] for r in snap["review_history"]))
            review_sessions = [r["session_id"] for r in snap["review_history"]]
            self.assertTrue(all(review_sessions))
            self.assertNotIn(snap["session_id"], review_sessions, "B2 必须是全新会话，不复用 B1 会话")
            self.assertEqual(len(set(review_sessions)), 2, "每次审查应为独立新会话")
            # 改动清单：只含本任务改动，不含预先存在的用户未跟踪文件
            self.assertEqual(snap["changes"]["modified"], ["src/app.py"])
            self.assertEqual(snap["changes"]["added"], ["src/edge.py"])
            self.assertEqual(snap["changes"]["deleted"], [])
            self.assertNotIn("user-note.txt", snap["changes"]["files"])
            self.assertEqual(snap["verification"]["exit_code"], 0)
            # 最终简报
            brief = snap["final_brief"]
            self.assertEqual(brief["status"], "completed")
            self.assertEqual(brief["review"]["final_verdict"], "PASS")
            self.assertEqual(brief["review"]["rounds"], 2)
            self.assertEqual(brief["review"]["rework_rounds"], 1)
            self.assertEqual(brief["changes"]["modified"], ["src/app.py"])
            self.assertEqual(brief["verification"]["exit_code"], 0)
            # 技能真实通过 --skill 加载并记录 sha256
            loaded = {item["skill"]: item for item in snap["skills_loaded"]}
            self.assertEqual(loaded["oil-bug-fix"]["sha256"], sha256_file(BUG_SKILL))
            self.assertEqual(loaded["oil-code-review"]["sha256"], sha256_file(REVIEW_SKILL))
            starts = self.fake_starts()
            self.assertEqual(len(starts), 4, "B1 初次 + 审查1 + B1 返工 + 审查2")
            # B1 初次：带 --skill oil-bug-fix
            self.assertIn("--skill", starts[0]["argv"])
            self.assertEqual(starts[0]["argv"][starts[0]["argv"].index("--skill") + 1], BUG_SKILL)
            self.assertIsNone(starts[0]["session"])
            # B2 审查：只读工具、--no-mcp、--skill oil-code-review、无 --session、模型一致
            for idx in (1, 3):
                argv = starts[idx]["argv"]
                self.assertIn("--tools", argv)
                self.assertEqual(argv[argv.index("--tools") + 1], "read,grep,find,ls")
                self.assertIn("--no-mcp", argv)
                self.assertEqual(argv[argv.index("--skill") + 1], REVIEW_SKILL)
                self.assertNotIn("--session", argv)
                self.assertEqual(starts[idx]["model"], "deepseek-v4.1-flash")
                self.assertIsNone(starts[idx]["session"])
            # B1 返工：续接 B1 原会话，模型不变
            rework = starts[2]
            self.assertEqual(rework["session"], snap["session_id"])
            self.assertIn("--session", rework["argv"])
            self.assertEqual(rework["model"], "deepseek-v4.1-flash")
            prompts = self.fake_prompts()
            self.assertEqual(len(prompts), 4)
            self.assertEqual(prompts[0]["session"], snap["session_id"])
            self.assertEqual(prompts[2]["session"], snap["session_id"])
            self.assertIn("[Agent Dispatch 复核审查]", prompts[1]["message"])
            self.assertIn("修复 add 函数的 bug", prompts[1]["message"])
            self.assertNotIn("最终报告必须明确写出", prompts[1]["message"], "B2 不应继承 B1 的聊天/技能提示")
            self.assertIn("[Agent Dispatch 返工]", prompts[2]["message"])
            self.assertIn("ISSUE-1", prompts[2]["message"])
            self.assertIn("上一轮审查问题", prompts[3]["message"])
            self.assertEqual((self.project / "user-note.txt").read_text(encoding="utf-8"), "preexisting user work\n")
        finally:
            client.close()

    def test_review_interrupted_pauses(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"behavior": "exit_no_settle"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "python3 -c \"pass\"")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "review_interrupted")
            self.assertEqual(snap["review_history"][-1]["verdict"], "INTERRUPTED")
            self.assertEqual(snap["rework_rounds"], 0)
            self.assertEqual(len(self.fake_starts()), 2, "B1 + 中断的审查，不应继续返工")
        finally:
            client.close()

    def test_two_rounds_no_progress_pauses(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
                {"write_files": {}, "final_text": "尝试处理但无改动"},
            ],
            "p3_reviews": [
                {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 同一问题未解决\n位置: src/app.py\n影响: 未修复\n验证办法: 重试"},
                {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 同一问题未解决\n位置: src/app.py\n影响: 未修复\n验证办法: 重试"},
            ],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "python3 -c \"pass\"")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "review_no_progress")
            self.assertEqual(snap["rework_rounds"], 1)
            self.assertEqual(len(snap["review_history"]), 2)
            self.assertEqual([r["verdict"] for r in snap["review_history"]], ["NEEDS_CHANGES", "NEEDS_CHANGES"])
            self.assertEqual(len(self.fake_starts()), 4, "不应无限循环：B1 + 审查1 + 返工 + 审查2")
        finally:
            client.close()

    def test_verify_failure_blocks_pass_and_retry_decision_works(self) -> None:
        self.seed_hub("both_available")
        flag = self.tmp / "allow-verify.flag"
        verify_cmd = (
            "python3 -c \"import pathlib,sys; "
            f"sys.exit(0 if pathlib.Path('{flag}').exists() else 1)\""
        )
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
                {"write_files": {}, "final_text": "尝试处理但无改动"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, verify_cmd)
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "verification_failed")
            # 自动验证返工累计 1 轮（无代码进展后暂停）；B2 审查未启动，也未被 PASS 放行
            self.assertEqual(snap["rework_rounds"], 1, snap)
            self.assertEqual(len(self.fake_starts()), 2, "快验失败不得启动 B2 审查，更不能 PASS 放行")
            self.assertEqual([o["id"] for o in snap["decision"]["options"]], ["retry_verification", "stop_task"])
            # 修复验证条件后选择 retry_verification，应重新快验并进入审查通过
            flag.write_text("ok", encoding="utf-8")
            self.addCleanup(lambda: flag.unlink(missing_ok=True))
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": "retry_verification"})
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["review_verdict"], "PASS")
            self.assertEqual(snap["verification"]["exit_code"], 0)
        finally:
            client.close()

    def test_missing_verify_blocks_dev_changes(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "verification_missing")
            self.assertEqual(len(self.fake_starts()), 1, "未运行快验不得进入审查放行")
            # 暂停决策 stop_task 必须生效
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": "stop_task"})
            self.assertEqual(snap["status"], "cancelled", snap)
        finally:
            client.close()

    def test_verify_runs_in_isolated_copy(self) -> None:
        self.seed_hub("both_available")
        verify_cmd = "python3 -c \"import pathlib; pathlib.Path('verify-artifact.txt').write_text('only-in-copy')\""
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, verify_cmd)
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["verification"]["exit_code"], 0)
            self.assertTrue(snap["verification"]["isolated"])
            self.assertFalse((self.project / "verify-artifact.txt").exists(), "快验写入不能污染真实项目工作树")
        finally:
            client.close()

    def test_general_dev_task_with_code_changes_gets_reviewed(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "开发完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "普通开发任务：修 add",
                "acceptance": ["src/app.py 返回 a+b"], "task_type": "general",
                "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["review_verdict"], "PASS")
            self.assertEqual(len(self.fake_starts()), 2, "普通开发任务有代码改动也必须走 B2 审查")
            self.assertEqual(snap["review_history"][0]["verdict"], "PASS")
            self.assertIn("final_brief", snap)
        finally:
            client.close()

    def test_symlink_outside_not_read_into_review(self) -> None:
        self.seed_hub("both_available")
        secret = self.tmp / "outside-secret.txt"
        secret.write_text("OUTSIDE_SECRET_TOKEN_12345", encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "symlinks": {"src/leak.txt": str(secret)}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            prompts = self.fake_prompts()
            review_prompt = [p["message"] for p in prompts if "[Agent Dispatch 复核审查]" in p["message"]][0]
            self.assertNotIn("OUTSIDE_SECRET_TOKEN_12345", review_prompt, "不得把符号链接指向的项目外内容读入审查")
            self.assertIn("符号链接，跳过读取", review_prompt)
            self.assertIn("不得读取项目外路径", review_prompt)
        finally:
            client.close()

    def test_review_session_must_be_independent(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "fixed_sid": "same-sid-for-all",
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "review_session_not_independent")
            self.assertEqual(snap["review_history"][-1]["verdict"], "SESSION_INVALID")
            self.assertNotEqual(snap.get("review_verdict"), "PASS")
            self.assertEqual(len(self.fake_prompts()), 1, "复用会话的 B2 不得收到审查任务下发")
            self.assertEqual(len(self.fake_starts()), 2, "B1 + 启动但未下发任务的 B2")
        finally:
            client.close()

    def test_resume_session_mismatch_fails_without_silent_new_session(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "override_resume_sid": "wrong-resume-sid",
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
                {"write_files": {"src/edge.py": "def add_edge():\n    return True\n"}, "final_text": "返工完成"},
            ],
            "p3_reviews": [
                {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 缺少边界处理"},
                {"text": "REVIEW_VERDICT: PASS"},
            ],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "failed", snap)
            self.assertIn("会话身份校验失败", snap.get("error", ""))
            self.assertIn("未发送任务", snap.get("error", ""))
            self.assertEqual(len(snap["review_history"]), 1, "会话身份不一致不得继续复审")
            self.assertEqual(len(self.fake_starts()), 3, "B1 + 审查1 + 返工续接失败，不静默新开会话")
            self.assertEqual(len(self.fake_prompts()), 2, "异常会话不得收到返工任务下发")
            self.assertFalse((self.project / "src" / "edge.py").exists(), "异常会话不得发生写入")
        finally:
            client.close()

    def test_review_interrupted_retry_decision_works(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [
                {"behavior": "exit_no_settle"},
                {"text": "REVIEW_VERDICT: PASS"},
            ],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "review_interrupted")
            self.assertIn("retry_review", [o["id"] for o in snap["decision"]["options"]])
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": "retry_review"})
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["review_verdict"], "PASS")
            self.assertEqual([r["verdict"] for r in snap["review_history"]], ["INTERRUPTED", "PASS"])
        finally:
            client.close()

    def test_no_progress_continue_rework_decision_works(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
                {"write_files": {}, "final_text": "尝试处理但无改动"},
                {"write_files": {"src/edge.py": "def add_edge():\n    return True\n"}, "final_text": "补充边界修复"},
            ],
            "p3_reviews": [
                {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 同一问题未解决"},
                {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 同一问题未解决"},
                {"text": "REVIEW_VERDICT: PASS"},
            ],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "review_no_progress")
            self.assertIn("continue_rework", [o["id"] for o in snap["decision"]["options"]])
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": "continue_rework"})
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["review_verdict"], "PASS")
            self.assertEqual(snap["rework_rounds"], 2, "累计返工次数不能因继续授权被清零")
            self.assertEqual(len(snap["rework_history"]), 2, "各轮返工修复证据都应保留")
            self.assertTrue(all(r.get("issues") for r in snap["review_history"][:2]))
            self.assertEqual([r["verdict"] for r in snap["review_history"]], ["NEEDS_CHANGES", "NEEDS_CHANGES", "PASS"])
        finally:
            client.close()

    def test_rework_restoring_bug_cannot_complete_via_no_changes(self) -> None:
        self.seed_hub("both_available")
        verify_cmd = "python3 -c \"import pathlib,sys; sys.exit(0 if 'fixed' in pathlib.Path('src/app.py').read_text() else 1)\""
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
                {"write_files": {"src/app.py": "def add(a, b):\n    return a - b\n"}, "final_text": "返工恢复原样"},
                {"write_files": {}, "final_text": "无新改动"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 缺少边界处理"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, verify_cmd)
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "verification_failed")
            self.assertEqual(len(snap["review_history"]), 1, "返工后无改动/快验失败不得进入复审或完成")
            self.assertNotIn("final_brief", snap)
            self.assertEqual(len(self.fake_prompts()), 4,
                             "B1 + 审查1 + 审查返工 + 无进展的验证返工，不再进入审查2")
        finally:
            client.close()

    def test_rework_restoring_bug_with_passing_verify_pauses_rework_no_changes(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
                {"write_files": {"src/app.py": "def add(a, b):\n    return a - b\n"}, "final_text": "返工恢复原样"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 缺少边界处理"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "rework_no_changes")
            self.assertNotIn("final_brief", snap)
            self.assertEqual(len(snap["review_history"]), 1)
        finally:
            client.close()

    def test_pause_rejects_unlisted_options_including_model_switch(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"behavior": "exit_no_settle"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["decision"]["reason"], "review_interrupted")
            before_starts = len(self.fake_starts())
            for bad in ("change_model:deepseek-v4.1-flash", "authorize_paid:deepseek:deepseek-flash", "bogus"):
                got = client.call({"action": "reply", "task_id": snap["task_id"], "answer": bad})
                self.assertEqual(got["status"], "blocked_needs_decision")
                self.assertEqual(got["model"], "deepseek-v4.1-flash")
                self.assertEqual(got["decision"].get("reason"), "review_interrupted")
                self.assertIn("无效的选择", got["decision"].get("reply_error", ""))
            self.assertEqual(len(self.fake_starts()), before_starts, "被拒绝的选项不得触发任何模型/任务调用")
        finally:
            client.close()

    def test_verify_absolute_path_cannot_pollute_project(self) -> None:
        self.seed_hub("both_available")
        polluted = self.project / "polluted.txt"
        verify_cmd = (
            "python3 -c \"import pathlib; pathlib.Path('" + str(polluted) + "').write_text('bad')\""
        )
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, verify_cmd)
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertFalse(polluted.exists(), "验证命令不得通过绝对路径污染真实项目")
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "verification_environment_error")
            self.assertIn("Operation not permitted", snap["verification"]["output"])
            self.assertTrue(snap["decision"].get("environment_error"))
            self.assertEqual(len(self.fake_starts()), 1, "环境受限不得盲目打回 B1 返工")
            self.assertEqual(snap["rework_rounds"], 0)
            ids = [opt["id"] for opt in snap["decision"]["options"]]
            self.assertIn("retry_verification", ids)
            # 修正 verify_command 原地重跑后正常进入审查并完成
            snap = client.call({"action": "reply", "task_id": snap["task_id"],
                                "answer": "retry_verification", "verify_command": "true"})
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["review_verdict"], "PASS")
            self.assertEqual(snap["rework_rounds"], 0)
            self.assertFalse((self.project / "polluted.txt").exists())
        finally:
            client.close()

    def test_strict_review_verdict_parser(self) -> None:
        self.assertEqual(ph.parse_review_verdict("REVIEW_VERDICT: PASS\n说明")[0], "PASS")
        self.assertEqual(ph.parse_review_verdict("REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: x")[0], "NEEDS_CHANGES")
        self.assertIsNone(ph.parse_review_verdict("")[0])
        self.assertIsNone(ph.parse_review_verdict("   \n  ")[0])
        self.assertIsNone(ph.parse_review_verdict("前面有废话\nREVIEW_VERDICT: PASS")[0])
        self.assertIsNone(ph.parse_review_verdict("REVIEW_VERDICT: PASS\nREVIEW_VERDICT: NEEDS_CHANGES\nISSUE")[0])
        self.assertIsNone(ph.parse_review_verdict("REVIEW_VERDICT: PASS extra")[0])
        self.assertIsNone(ph.parse_review_verdict("REVIEW_VERDICT: NEEDS_CHANGES")[0])
        self.assertIsNone(ph.parse_review_verdict("REVIEW_VERDICT: pass\n说明")[0])
        self.assertIsNone(ph.parse_review_verdict("REVIEW_VERDICT: CANNOT_VERIFY\nREVIEW_VERDICT: PASS")[0])
        self.assertIsNone(ph.parse_review_verdict("review_verdict: PASS\n说明")[0])
        self.assertIsNone(ph.parse_review_verdict("Review_Verdict: PASS\n说明")[0])
        self.assertIsNone(ph.parse_review_verdict("REVIEW_VERDICT: PASS\nreview_verdict: NEEDS_CHANGES")[0])
        self.assertIsNone(ph.parse_review_verdict("REVIEW_VERDICT: PASS\nREVIEW_VERDICT : NEEDS_CHANGES")[0])
        self.assertIsNone(ph.parse_review_verdict("REVIEW_VERDICT : PASS\n说明")[0])
        self.assertIsNone(ph.parse_review_verdict("REVIEW_VERDICT:  PASS\n说明")[0])
        self.assertIsNone(ph.parse_review_verdict("REVIEW_VERDICT：PASS\n说明")[0])
        self.assertIsNone(ph.parse_review_verdict("REVIEW VERDICT: PASS\n说明")[0])

    def test_conflicting_verdict_text_pauses_review(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS\nREVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 冲突"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "review_unparseable_verdict")
            self.assertEqual(snap["review_history"][-1]["verdict"], "UNPARSEABLE")
            self.assertNotIn("final_brief", snap)
        finally:
            client.close()

    def test_scope_violation_pauses_and_requires_user_decision(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n",
                                 "README.md": "# fixture\nextra out-of-scope change\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "修复 add", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "bugfix", "model": "deepseek-v4.1-flash", "verify_command": "true",
                "allowed_scope": "src/app.py",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "scope_expansion_required")
            self.assertEqual(snap["decision"].get("out_of_scope"), ["README.md"])
            self.assertEqual(len(self.fake_starts()), 1, "越界改动不得进入审查")
            # 未提供的模型切换选项也被拒绝
            got = client.call({"action": "reply", "task_id": snap["task_id"], "answer": "change_model:deepseek-v4.1-flash"})
            self.assertEqual(got["status"], "blocked_needs_decision")
            self.assertIn("无效的选择", got["decision"].get("reply_error", ""))
            # A 批准扩大范围后继续并完成
            allow_id = next(opt["id"] for opt in snap["decision"]["options"]
                            if opt["id"].startswith("allow_scope_expansion:"))
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": allow_id})
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["review_verdict"], "PASS")
            self.assertIn("README.md", snap["scope_approved_files"])
            self.assertEqual(sorted(snap["changes"]["modified"]), ["README.md", "src/app.py"])
        finally:
            client.close()

    def test_deleted_file_attribution_and_preexisting_dirty_untouched(self) -> None:
        # 预先制造一个已跟踪文件修改（用户原有工作，不得算进本任务）
        (self.project / "README.md").write_text("# fixture\nuser dirty edit\n", encoding="utf-8")
        (self.project / "src" / "obsolete.py").write_text("old = 1\n", encoding="utf-8")
        self.git("add", "src/obsolete.py")
        self.git("commit", "-q", "-m", "add obsolete")
        # 用户原有未提交修改应在变更后保留但不归属任务
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "delete_files": ["src/obsolete.py"], "final_text": "修复并删除废弃文件"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["changes"]["modified"], ["src/app.py"])
            self.assertEqual(snap["changes"]["deleted"], ["src/obsolete.py"])
            self.assertEqual(snap["changes"]["added"], [])
            self.assertNotIn("README.md", snap["changes"]["files"])
            self.assertNotIn("user-note.txt", snap["changes"]["files"])
            self.assertEqual((self.project / "README.md").read_text(encoding="utf-8"), "# fixture\nuser dirty edit\n")
        finally:
            client.close()

    def test_content_fingerprint_changes_avoid_false_no_progress(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed v1\n"}, "final_text": "修复 v1"},
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed v2\n"}, "final_text": "修复 v2"},
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed v3\n"}, "final_text": "修复 v3"},
            ],
            "p3_reviews": [
                {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 同一问题未解决"},
                {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 同一问题未解决"},
                {"text": "REVIEW_VERDICT: PASS"},
            ],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=20)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["review_verdict"], "PASS")
            self.assertEqual(snap["rework_rounds"], 2)
            self.assertEqual([r["verdict"] for r in snap["review_history"]], ["NEEDS_CHANGES", "NEEDS_CHANGES", "PASS"])
            fps = [r["changes_fp"] for r in snap["review_history"]]
            self.assertEqual(len(set(fps)), 3, "同文件内容变化必须改变内容指纹")
        finally:
            client.close()

    def test_missing_or_unreadable_skill_blocks_before_execution(self) -> None:
        # 缺失 bugfix skill
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg["bugfix_skill_path"] = str(self.tmp / "missing-bugfix-SKILL.md")
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            self.assertEqual(snap["status"], "failed", snap)
            self.assertIn("oil-bug-fix Skill 缺失或不可读", snap["error"])
            self.assertEqual(self.fake_starts(), [], "Skill 缺失不得启动 Pi/下发任务")
            self.assertFalse((self.project / "src" / "edge.py").exists())
            self.assertFalse(any(item.get("role") == "b1" for item in snap.get("skills_loaded") or []),
                             "Skill 缺失不得记录加载成功")
        finally:
            client.close()
        # 不可读 review skill（chmod 000）
        unreadable = self.tmp / "unreadable-review-SKILL.md"
        unreadable.write_text("secret skill content", encoding="utf-8")
        unreadable.chmod(0)
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg["bugfix_skill_path"] = BUG_SKILL
        cfg["review_skill_path"] = str(unreadable)
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")
        self.fake_log.unlink(missing_ok=True)
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "普通任务",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
                "verify_command": "true",
            })
            self.assertEqual(snap["status"], "failed", snap)
            self.assertIn("oil-code-review Skill 缺失或不可读", snap["error"])
            self.assertEqual(self.fake_starts(), [], "Skill 不可读不得启动 Pi/下发任务")
            self.assertFalse(snap.get("skills_loaded"), "Skill 不可读不得记录加载成功")
        finally:
            unreadable.chmod(0o644)
            client.close()

    def test_no_premature_completed_status_before_review(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        sched = P3Scheduler(cfg)
        statuses = []
        orig_save = sched._save

        def wrapped_save(task):
            statuses.append(task.get("status"))
            orig_save(task)

        sched._save = wrapped_save
        with mock.patch.dict(os.environ, self.env, clear=False):
            snap = sched.dispatch({
                "project": str(self.project), "user_request": "修复 add", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "bugfix", "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            snap = sched.wait(snap["task_id"], 15)
        self.assertEqual(snap["status"], "completed", snap)
        # 第一次出现 completed 必须是在 finalize 之后（review_history 已写入 PASS）
        first_completed_idx = statuses.index("completed")
        self.assertIn("reviewing", statuses[:first_completed_idx], "B1 完成后应先进入 reviewing 而非 completed")
        persisted = json.loads((self.state_dir / f"{snap['task_id']}.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["status"], "completed")
        self.assertEqual(persisted["review_verdict"], "PASS")

    def test_scope_keyword_does_not_expand_and_scope_checked_before_verify(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n",
                                 "README.md": "# fixture\nchanged\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            # 包含“项目目录”关键词但并非明确全项目标记，不得扩大授权
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "修复 add", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "bugfix", "model": "deepseek-v4.1-flash",
                "verify_command": "exit 1", "allowed_scope": "仅修改 src/app.py，项目目录内其他文件不要动",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "scope_expansion_required", "必须先查范围，再执行快验")
            self.assertEqual(snap["decision"].get("out_of_scope"), ["README.md"])
            self.assertIsNone(snap.get("verification"), "越界时不得执行快验")
            self.assertEqual(len(self.fake_starts()), 1)
        finally:
            client.close()

    def test_workspace_manifest_records_symlinks_and_ignores_dependency_dirs(self) -> None:
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        sched = P3Scheduler(cfg)
        sched._watch_stop.set()
        task = {"id": "manifest-unit", "project": str(self.project), "allowed_scope": "项目目录内"}
        self.assertIsNone(sched._ensure_workspace(task))
        workdir = Path(sched._staging[task["id"]]["workdir"])
        outside = self.tmp / "outside-target.txt"
        outside.write_text("outside", encoding="utf-8")
        # 普通目录符号链接（非忽略目录）必须记录；顶层与子目录的 .venv/node_modules 不得进入 manifest
        os.symlink(str(outside), str(workdir / "src" / "linked.txt"))
        os.symlink(str(self.tmp), str(workdir / "linked-dir"))
        os.symlink(str(self.tmp), str(workdir / ".venv"))
        (workdir / "web" / "node_modules").mkdir(parents=True)
        (workdir / "web" / "node_modules" / "dep.js").write_text("module.exports=1\n")
        manifest = sched._workspace_manifest(workdir)
        self.assertIn("src/linked.txt", manifest)
        self.assertEqual(manifest["src/linked.txt"]["kind"], "symlink")
        self.assertIn("linked-dir", manifest)
        self.assertFalse([p for p in manifest if p.startswith(".venv")], "顶层 .venv 不应进入 manifest")
        self.assertFalse([p for p in manifest if "node_modules" in p], "子目录 node_modules 不应进入 manifest")
        # 篡改符号链接目标必须能被指纹发现
        (workdir / "src" / "linked.txt").unlink()
        os.symlink(str(workdir / "README.md"), str(workdir / "src" / "linked.txt"))
        self.assertNotEqual(sched._workspace_manifest(workdir), manifest)

    def test_isolated_verify_uses_venv_and_blocks_project_writes(self) -> None:
        venv_bin = self.project / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        tool = venv_bin / "check"
        tool.write_text(
            "#!/bin/sh\nexec python3 -c \"import pathlib,sys; "
            "sys.exit(0 if 'fixed' in pathlib.Path('src/app.py').read_text() else 1)\"\n",
            encoding="utf-8",
        )
        tool.chmod(0o755)
        (self.project / "web" / "node_modules" / "pkg").mkdir(parents=True)
        (self.project / "web" / "node_modules" / "pkg" / "index.js").write_text("module.exports=1\n")
        verify_cmd = (
            ".venv/bin/check && test -f web/node_modules/pkg/index.js "
            "&& python3 -c \"import pathlib; pathlib.Path('verify-ok.txt').write_text('ok')\""
        )
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, verify_cmd)
            snap = self.wait_until(client, snap["task_id"], timeout=20)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["verification"]["exit_code"], 0, snap["verification"])
            # 隔离副本可用 .venv 与 node_modules，但不计入任务改动，也不写回原仓
            self.assertNotIn("web/node_modules/pkg/index.js", snap["changes"]["files"])
            self.assertFalse((self.project / "verify-ok.txt").exists(), "隔离验证产物不得污染原仓")
            self.assertTrue((self.project / ".venv").is_dir(), "原仓 .venv 必须保持真实目录")
            self.assertFalse((self.project / ".venv").is_symlink())
            self.assertEqual((self.project / "src" / "app.py").read_text(encoding="utf-8"),
                             "def add(a, b):\n    return a + b  # fixed\n")
        finally:
            client.close()
        # 验证脚本尝试写原仓 .venv 与原仓文件时必须被沙箱拦住
        evil = self.project / ".venv" / "evil.txt"
        res = ph.run_verify(self.project, f"python3 -c \"import pathlib; pathlib.Path(r'{evil}').write_text('bad')\"")
        self.assertEqual(res["status"], "failed", res)
        self.assertFalse(evil.exists(), "不得写入原仓 .venv")
        polluted = self.project / "polluted2.txt"
        res2 = ph.run_verify(self.project, f"python3 -c \"import pathlib; pathlib.Path(r'{polluted}').write_text('bad')\"")
        self.assertEqual(res2["status"], "failed", res2)
        self.assertFalse(polluted.exists(), "不得写入原仓")

    def test_verify_statuses_and_no_silent_degradation(self) -> None:
        # 直接验证状态区分与隔离缺失不降级
        from unittest import mock
        self.assertFalse((self.project / "should-not-exist.txt").exists())
        with mock.patch.object(ph, "_sandbox_command", return_value=None):
            res = ph.run_verify(self.project, "python3 -c \"import pathlib; pathlib.Path('should-not-exist.txt').write_text('x')\"")
        self.assertEqual(res["status"], "isolation_unavailable")
        self.assertFalse(res["ran"])
        self.assertFalse((self.project / "should-not-exist.txt").exists(), "无隔离能力时禁止执行验证命令")
        unconf = ph.run_verify(self.project, None)
        self.assertEqual(unconf["status"], "unconfigured")
        failed = ph.run_verify(self.project, "exit 1")
        self.assertEqual(failed["status"], "failed")
        passed = ph.run_verify(self.project, "true")
        self.assertEqual(passed["status"], "passed")
        with mock.patch.object(ph, "_copy_isolated", side_effect=RuntimeError("copy boom")):
            cannot = ph.run_verify(self.project, "true")
        self.assertEqual(cannot["status"], "cannot_start")
        self.assertFalse(cannot["ran"])

    def test_no_isolation_pauses_and_never_degrades_in_scheduler(self) -> None:
        from unittest import mock
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
                {"write_files": {}, "final_text": "调研结论：无需改代码"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        sched = P3Scheduler(cfg)
        with mock.patch.dict(os.environ, self.env, clear=False), mock.patch.object(ph, "_sandbox_command", return_value=None):
            snap = sched.dispatch({
                "project": str(self.project), "user_request": "修复 add", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "bugfix", "model": "deepseek-v4.1-flash",
                "verify_command": "python3 -c \"import pathlib; pathlib.Path('should-not-exist.txt').write_text('x')\"",
            })
            snap = sched.wait(snap["task_id"], 15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "verification_isolation_unavailable")
            self.assertEqual(snap["verification"]["status"], "isolation_unavailable")
            self.assertFalse((self.project / "should-not-exist.txt").exists())
            self.assertEqual(len(self.fake_starts()), 1, "无隔离能力不得进入审查")
            # 无改动但已配置快验且无法执行：同样不得标记完成
            snap2 = sched.dispatch({
                "project": str(self.project), "user_request": "纯调研", "acceptance": ["给结论"],
                "task_type": "research", "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            snap2 = sched.wait(snap2["task_id"], 15)
            self.assertEqual(snap2["status"], "blocked_needs_decision", snap2)
            self.assertEqual(snap2["decision"]["reason"], "verification_isolation_unavailable")
            self.assertNotIn("final_brief", snap2)

    def test_no_changes_with_configured_verify_failure_cannot_complete(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [{"write_files": {}, "final_text": "调研结论：无需改代码"},
                             {"write_files": {}, "final_text": "再次确认：确实无需改代码"}],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "纯调研",
                "acceptance": ["给结论"], "task_type": "research", "model": "deepseek-v4.1-flash",
                "verify_command": "exit 1",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "verification_failed")
            self.assertNotIn("final_brief", snap)
            self.assertEqual(len(self.fake_starts()), 1, "只读调研不触发自动返工")
            self.assertEqual(snap["rework_rounds"], 0)
            # 修正 verify_command 原地重跑不抛 KeyError 且正常完成
            snap = client.call({"action": "reply", "task_id": snap["task_id"],
                                "answer": "retry_verification", "verify_command": "true"})
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["review_verdict"], "NO_CODE_CHANGES")
            self.assertEqual(snap["changes"]["files"], [])
        finally:
            client.close()

    def test_preexisting_deleted_file_not_attributed(self) -> None:
        (self.project / "src" / "predeleted.py").write_text("old = 1\n", encoding="utf-8")
        self.git("add", "src/predeleted.py")
        self.git("commit", "-q", "-m", "add predeleted")
        (self.project / "src" / "predeleted.py").unlink()  # 派活前用户已删除（未暂存删除）
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["changes"]["modified"], ["src/app.py"])
            self.assertNotIn("src/predeleted.py", snap["changes"]["deleted"])
            self.assertNotIn("src/predeleted.py", snap["changes"]["files"])
        finally:
            client.close()

    def test_rename_source_attributed_as_deleted_and_dest_added(self) -> None:
        (self.project / "src" / "oldname.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.git("add", "src/oldname.py")
        self.git("commit", "-q", "-m", "add oldname")
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "rename_files": {"src/oldname.py": "src/newname.py"}, "final_text": "修复并重命名"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["changes"]["modified"], ["src/app.py"])
            self.assertIn("src/oldname.py", snap["changes"]["deleted"], "重命名源文件必须归入删除")
            self.assertIn("src/newname.py", snap["changes"]["added"])
            self.assertNotIn("src/oldname.py", snap["changes"]["modified"])
        finally:
            client.close()

    def test_same_file_preexisting_user_edit_not_attributed_in_review_diff(self) -> None:
        (self.project / "README.md").write_text("# fixture\nUSER_EDIT_LINE\n", encoding="utf-8")
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {
                    "src/app.py": "def add(a, b):\n    return a + b  # fixed\n",
                    "README.md": "# fixture\nUSER_EDIT_LINE\nTASK_EDIT_LINE\n",
                 }, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            prompts = self.fake_prompts()
            review_prompt = [p["message"] for p in prompts if "[Agent Dispatch 复核审查]" in p["message"]][0]
            self.assertIn("+TASK_EDIT_LINE", review_prompt)
            self.assertNotIn("+USER_EDIT_LINE", review_prompt, "用户原有修改不得被归属为本任务新增")
            self.assertNotIn("-USER_EDIT_LINE", review_prompt)
        finally:
            client.close()

    def test_continue_rework_only_allows_one_extra_round_and_keeps_history(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
                {"write_files": {}, "final_text": "尝试处理但无改动"},
                {"write_files": {}, "final_text": "再次尝试仍无改动"},
            ],
            "p3_reviews": [
                {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 同一问题未解决"},
                {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 同一问题未解决"},
                {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 同一问题未解决"},
            ],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["decision"]["reason"], "review_no_progress")
            self.assertIn("continue_rework", [o["id"] for o in snap["decision"]["options"]])
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": "continue_rework"})
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "review_no_progress")
            self.assertEqual(snap["rework_rounds"], 2, "只允许累计额外一轮返工")
            self.assertEqual(len(snap["review_history"]), 3)
            self.assertEqual(len(snap["rework_history"]), 2)
            self.assertTrue(all(r.get("issues") for r in snap["review_history"]), "历史问题必须保留")
            self.assertNotIn("continue_rework", [o["id"] for o in snap["decision"]["options"]],
                             "额外一轮用完后不得再次提供继续返工")
            self.assertEqual(len(self.fake_starts()), 6, "B1/审查各3次，无更多循环")
        finally:
            client.close()

    def test_skill_rechecked_before_each_executor_start(self) -> None:
        # B1 返工前 bugfix skill 消失 → 不启动返工执行器
        bug_copy = self.fake_state / "bugfix-skill-copy.md"
        bug_copy.write_bytes(Path(BUG_SKILL).read_bytes())
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg["bugfix_skill_path"] = str(bug_copy)
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "delete_files": [str(bug_copy)], "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 需要返工"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "failed", snap)
            self.assertIn("oil-bug-fix Skill 缺失或不可读", snap.get("error", ""))
            self.assertEqual(len(self.fake_starts()), 2, "B1 + 审查1；返工执行器不得启动")
            self.assertEqual(len(self.fake_prompts()), 2, "返工任务不得下发")
            self.assertFalse((self.project / "src" / "edge.py").exists())
        finally:
            client.close()
        # B1 完成后 review skill 消失 → 不启动 B2 执行器
        review_copy = self.fake_state / "review-skill-copy.md"
        review_copy.write_bytes(Path(REVIEW_SKILL).read_bytes())
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg["bugfix_skill_path"] = BUG_SKILL
        cfg["review_skill_path"] = str(review_copy)
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")
        self.fake_log.unlink(missing_ok=True)
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "delete_files": [str(review_copy)], "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "review_skill_missing")
            self.assertEqual(len(self.fake_starts()), 1, "仅 B1；审查执行器不得启动")
            self.assertFalse(any(item.get("role") == "b2" for item in snap.get("skills_loaded") or []))
        finally:
            client.close()

    def test_review_pass_not_reverted_by_concurrent_cleanup_and_polling(self) -> None:
        """审查 PASS 后清理隔离副本很慢时，并发 wait/get 不得把状态回退成 reviewing 或报隔离副本缺失。"""
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        sched = P3Scheduler(cfg)
        sched._watch_stop.set()
        real_rmtree = p3_mod.shutil.rmtree
        calls = [0]
        calls_lock = threading.Lock()
        window_queries: list[int] = []
        cleanup_entered = threading.Event()

        def slow_rmtree(path, *args, **kwargs):
            cleanup_entered.set()
            with calls_lock:
                before = calls[0]
            time.sleep(0.25)  # 模拟大体积依赖目录清理耗时 100-300ms
            with calls_lock:
                window_queries.append(calls[0] - before)
            return real_rmtree(path, *args, **kwargs)

        with mock.patch.dict(os.environ, self.env, clear=False), \
                mock.patch.object(p3_mod.shutil, "rmtree", side_effect=slow_rmtree):
            snap = sched.dispatch({
                "project": str(self.project), "user_request": "修复 add",
                "acceptance": ["src/app.py 返回 a+b"], "task_type": "bugfix",
                "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            tid = snap["task_id"]
            seen: list[str] = []
            errors: list[BaseException] = []
            stop = threading.Event()

            def poll(kind: str) -> None:
                while not stop.is_set():
                    with calls_lock:
                        calls[0] += 1
                    try:
                        got = sched.wait(tid, 0.2) if kind == "wait" else sched.get(tid)
                        seen.append(str(got.get("status")))
                        if (got.get("decision") or {}).get("reason") == "isolation_recovery_failed":
                            seen.append("ISOLATION_RECOVERY_FAILED")
                    except BaseException as exc:  # noqa: BLE001
                        errors.append(exc)
                    time.sleep(0.02)

            # 不提前 wait：由并发线程（wait + get）驱动任务跑完，确保它们真正落在清理窗口内
            workers = [threading.Thread(target=poll, args=(kind,), daemon=True)
                       for kind in ("wait", "get", "wait", "get")]
            for worker in workers:
                worker.start()
            self.assertTrue(cleanup_entered.wait(20), "未进入隔离副本清理窗口")
            deadline = time.time() + 20
            while time.time() < deadline:
                disk_now = sched._load_disk(tid) or {}
                if disk_now.get("status") == "completed":
                    break
                time.sleep(0.02)
            time.sleep(0.3)
            stop.set()
            for worker in workers:
                worker.join(5)
            final = sched.get(tid)
        self.assertFalse(errors, errors)
        self.assertTrue(window_queries, "slow_rmtree 未被调用，未测到并发清理窗口")
        self.assertGreater(max(window_queries), 0,
                           "清理窗口内没有任何并发 wait/get 查询，未验证并发竞争")
        self.assertEqual(final["status"], "completed", final)
        self.assertEqual(final["review_verdict"], "PASS")
        self.assertNotIn("ISOLATION_RECOVERY_FAILED", seen)
        self.assertIn("completed", seen)
        disk = json.loads((self.state_dir / f"{tid}.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["status"], "completed")
        self.assertEqual(disk["review_verdict"], "PASS")
        self.assertFalse((self.state_dir / "work" / tid).exists(), "终态落盘后才清理隔离副本")

    def test_verify_failure_auto_rework_then_passes(self) -> None:
        self.seed_hub("both_available")
        verify_cmd = (
            "python3 -c \"import pathlib,sys; "
            "sys.exit(0 if 'fixed' in pathlib.Path('src/app.py').read_text() else 1)\""
        )
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a - b\n"}, "final_text": "首轮未修好"},
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "按验证输出修复并自测通过"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, verify_cmd)
            snap = self.wait_until(client, snap["task_id"], timeout=20)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["review_verdict"], "PASS")
            self.assertEqual(snap["verification"]["exit_code"], 0)
            self.assertEqual(snap["rework_rounds"], 1, "自动验证返工复用既有返工计数")
            kinds = [item.get("kind") for item in snap["rework_history"]]
            self.assertEqual(kinds, ["verification"])
            prompts = self.fake_prompts()
            self.assertTrue(any("[Agent Dispatch 验证返工]" in p["message"] for p in prompts))
            self.assertEqual(all(p["session"] == snap["session_id"] for p in prompts[:2]), True,
                             "验证返工必须回到 B1 原会话")
        finally:
            client.close()

    def test_reply_with_corrected_verify_command_reruns_in_place(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
                {"write_files": {}, "final_text": "无改动"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "修复 add", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "bugfix", "model": "deepseek-v4.1-flash",
                "verify_command": "exit 9",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["decision"]["reason"], "verification_failed", snap)
            self.assertEqual(snap["verification"]["exit_code"], 9)
            starts_before = len(self.fake_starts())
            # 不取消任务、不丢隔离改动，仅原地修正验证命令重跑快验
            snap = client.call({"action": "reply", "task_id": snap["task_id"],
                               "answer": "retry_verification", "verify_command": "true"})
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual((snap.get("final_brief") or {}).get("verification", {}).get("command"), "true")
            self.assertEqual(snap["verification"]["exit_code"], 0)
            self.assertEqual(snap["review_verdict"], "PASS")
            b1_starts = [s for s in self.fake_starts() if "--tools" not in s["argv"]]
            self.assertEqual(len(b1_starts), 2, "修正验证命令后直接重跑快验，不再额外启动 B1")
            self.assertEqual(snap["rework_rounds"], 1, "不得额外增加返工轮次")
        finally:
            client.close()

    def test_stop_task_with_verify_command_still_cancels(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
                {"write_files": {}, "final_text": "无改动"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "修复 add", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "bugfix", "model": "deepseek-v4.1-flash",
                "verify_command": "exit 9",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["decision"]["reason"], "verification_failed", snap)
            # 显式选择 stop_task 时，即使同时带了 verify_command，也必须按取消处理
            snap = client.call({"action": "reply", "task_id": snap["task_id"],
                               "answer": "stop_task", "verify_command": "true"})
            self.assertEqual(snap["status"], "cancelled", snap)
            disk = json.loads((self.state_dir / f"{snap['task_id']}.json").read_text(encoding="utf-8"))
            self.assertEqual(disk["status"], "cancelled")
            self.assertEqual(disk.get("verify_command"), "exit 9",
                             "未选 retry_verification 时不得改写原验证命令")
            self.assertNotIn("final_brief", snap)
        finally:
            client.close()

    def test_blank_verify_command_is_rejected_without_corrupting_config(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
                {"write_files": {}, "final_text": "无改动"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "修复 add", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "bugfix", "model": "deepseek-v4.1-flash",
                "verify_command": "exit 9",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["decision"]["reason"], "verification_failed", snap)
            got = client.call({"action": "reply", "task_id": snap["task_id"],
                               "answer": "retry_verification", "verify_command": "   "})
            self.assertEqual(got["status"], "blocked_needs_decision", got)
            self.assertIn("verify_command 不能为空", got["decision"].get("reply_error", ""))
            disk = json.loads((self.state_dir / f"{snap['task_id']}.json").read_text(encoding="utf-8"))
            self.assertEqual(disk.get("verify_command"), "exit 9", "空白命令不得把原配置改写成 None")
            self.assertEqual(disk["decision"]["reason"], "verification_failed")
            # 仍可用合法新命令恢复
            snap = client.call({"action": "reply", "task_id": snap["task_id"],
                               "answer": "retry_verification", "verify_command": "true"})
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
        finally:
            client.close()

    def test_verify_rework_abort_keeps_terminal_state(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
                {"write_files": {}, "final_text": "无改动"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        sched = P3Scheduler(cfg)
        sched._watch_stop.set()
        with mock.patch.dict(os.environ, self.env, clear=False):
            snap = sched.dispatch({
                "project": str(self.project), "user_request": "修复 add",
                "acceptance": ["src/app.py 返回 a+b"], "task_type": "bugfix",
                "model": "deepseek-v4.1-flash", "verify_command": "exit 9",
            })
            tid = snap["task_id"]
            paused = sched.wait(tid, 15)
            self.assertEqual(paused["decision"]["reason"], "verification_failed", paused)
            # 模拟返工启动阶段自行判定隔离副本损坏并暂停（isolation_recovery_failed）
            task = sched._load(tid)
            assert task is not None
            task["previous_verify_failure"] = None
            task["rework_rounds"] = 0
            task["status"] = "blocked_needs_decision"

            def fail_start(_task, _verification, _changes):
                _task["status"] = "blocked_needs_decision"
                _task["p3_stage"] = "paused"
                _task["decision"] = {"reason": "isolation_recovery_failed", "detail": "副本损坏",
                                    "locked": False, "skipped": [],
                                    "options": [{"id": "stop_task", "label": "停止并交 A 处理"}]}
                return False

            with mock.patch.object(sched, "_start_verify_rework", side_effect=fail_start):
                sched._handle_verify_failure(task, {"status": "failed", "exit_code": 9, "output": "boom",
                                                    "command": "exit 9"}, {"files": ["src/app.py"]})
            self.assertEqual(task["decision"]["reason"], "isolation_recovery_failed",
                             "返工启动失败后的暂停/终态不得被 verification_failed 覆盖")
            self.assertNotEqual(task["status"], "completed")
            self.assertNotIn("final_brief", task)

    def test_missing_verify_paused_can_supply_verify_command(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["decision"]["reason"], "verification_missing", snap)
            self.assertIn("retry_verification", [o["id"] for o in snap["decision"]["options"]])
            snap = client.call({"action": "reply", "task_id": snap["task_id"],
                               "answer": "retry_verification", "verify_command": "true"})
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["review_verdict"], "PASS")
            self.assertEqual(snap["verification"]["exit_code"], 0)
        finally:
            client.close()

    def test_review_format_follow_up_recovers_once(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
            ],
            "p3_reviews": [
                {"text": "**REVIEW_VERDICT: PASS**\n格式不规范"},
                {"text": "REVIEW_VERDICT: PASS\n格式已纠正"},
            ],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=20)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["review_verdict"], "PASS")
            history = snap["review_history"][-1]
            self.assertTrue(history.get("format_follow_up"), "应记录已自动追问格式")
            review_starts = [s for s in self.fake_starts() if "--tools" in s["argv"]]
            self.assertEqual(len(review_starts), 1,
                             "格式追问必须复用同一个只读 B2 会话，不新开审查会话")
            prompts = [p["message"] for p in self.fake_prompts()]
            self.assertTrue(any("第一行必须严格是以下三种之一" in msg for msg in prompts))
        finally:
            client.close()

    def test_review_format_follow_up_still_unparseable_pauses(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
            ],
            "p3_reviews": [
                {"text": "**REVIEW_VERDICT: PASS**\n格式不规范"},
                {"text": "REVIEW_VERDICT: PASS\nREVIEW_VERDICT: NEEDS_CHANGES\n冲突"},
            ],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=20)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "review_unparseable_verdict")
            self.assertEqual(snap["review_history"][-1]["verdict"], "UNPARSEABLE")
            review_starts = [s for s in self.fake_starts() if "--tools" in s["argv"]]
            self.assertEqual(len(review_starts), 1, "不得反复追问或猜结论")
            self.assertNotIn("final_brief", snap)
        finally:
            client.close()

    def test_pure_research_without_code_changes_skips_review(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [{"write_files": {}, "final_text": "调研结论：无需改代码"}],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "调研问题根因",
                "acceptance": ["给出结论"], "task_type": "research", "model": "deepseek-v4.1-flash",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(len(self.fake_starts()), 1, "无代码改动不应启动 B2 审查")
            self.assertEqual(len(self.fake_prompts()), 1)
            # 无代码改动跳过审查：round=0 的占位记录不计为真实审查轮次
            self.assertEqual(snap["review_history"][0]["verdict"], "SKIPPED_NO_CODE_CHANGES")
            self.assertEqual(snap["final_brief"]["review"]["rounds"], 0)
            self.assertEqual(snap["final_brief"]["executor"], "pi")
            self.assertEqual(snap["final_brief"]["switch_trail"], [])
            self.assertIn("durations", snap["final_brief"]["stats"])
            self.assertIn("调研结论", snap["result"])
        finally:
            client.close()

    def test_verify_environment_error_af_unix_path_too_long_pauses_without_rework(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
            ],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(
                client, "python3 -c \"import sys; sys.stderr.write('OSError: [Errno 63] AF_UNIX path too long\\n'); sys.exit(1)\"")
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["decision"]["reason"], "verification_environment_error", snap)
            self.assertEqual(snap["rework_rounds"], 0)
            self.assertEqual(len(self.fake_starts()), 1)
        finally:
            client.close()

    def test_thinking_defaults_config_override_and_invalid_validation(self) -> None:
        with self.assertRaises(ValueError):
            SchedulerConfig(state_dir=self.tmp / "bad", default_thinking="turbo")
        with self.assertRaises(ValueError):
            SchedulerConfig(state_dir=self.tmp / "bad2", review_thinking="ultra")
        with self.assertRaises(ValueError):
            SchedulerConfig(state_dir=self.tmp / "bad3", review_idle_timeout_sec=0)
        with self.assertRaises(ValueError):
            SchedulerConfig(state_dir=self.tmp / "bad4", review_total_timeout_sec=-1)
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "thinking 默认档位", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "general", "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=20)
            self.assertEqual(snap["status"], "completed", snap)
            starts = self.fake_starts()
            b1 = [x for x in starts if "--tools" not in x["argv"]][0]
            b2 = [x for x in starts if "--tools" in x["argv"]][0]
            for item in (b1, b2):
                self.assertIn("--thinking", item["argv"])
                self.assertEqual(item["argv"][item["argv"].index("--thinking") + 1], "low",
                                 "默认 thinking 应为 low")
            # B1 提示语包含合并读取引导
            prompt = self.fake_prompts()[0]["message"]
            self.assertIn("read/grep/find", prompt)
            self.assertIn("减少零碎 bash", prompt)

            # dispatch thinking 显式覆盖（high / medium）作用于本任务 B1 与独立审查，不改模型
            seen = len(self.fake_starts())
            for idx, level in enumerate(("high", "medium")):
                self.set_scenario({
                    "p3_b1_steps": [
                        {"write_files": {"src/app.py": f"def add(a, b):\n    return a + b  # fixed-{level}\n"},
                         "final_text": f"修复完成-{level}"},
                    ],
                    "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
                })
                snap = client.call({
                    "action": "dispatch", "project": str(self.project),
                    "user_request": f"thinking 覆盖 {level}", "acceptance": ["src/app.py 返回 a+b"],
                    "task_type": "general", "model": "deepseek-v4.1-flash", "verify_command": "true",
                    "thinking": level,
                })
                snap = self.wait_until(client, snap["task_id"], timeout=20)
                self.assertEqual(snap["status"], "completed", snap)
                all_new = self.fake_starts()[seen:]
                seen += len(all_new)
                new_starts = [x for x in all_new if "--tools" not in x["argv"]]
                self.assertEqual(new_starts[0]["argv"][new_starts[0]["argv"].index("--thinking") + 1], level)
                self.assertEqual(new_starts[0]["model"], "deepseek-v4.1-flash")
                review_new = [x for x in all_new if "--tools" in x["argv"]]
                self.assertEqual(review_new[0]["argv"][review_new[0]["argv"].index("--thinking") + 1], level,
                                 "任务级 thinking 显式覆盖同时作用于 B1 与独立审查")

            # 非法 thinking 不静默纠正，直接拒绝
            bad = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "非法档位", "acceptance": ["完成"],
                "model": "deepseek-v4.1-flash", "thinking": "turbo",
            })
            self.assertEqual(bad["status"], "failed", bad)
            self.assertIn("thinking 非法", bad["error"])
        finally:
            client.close()

    def test_review_thinking_comes_from_config(self) -> None:
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg["default_thinking"] = "low"
        cfg["review_thinking"] = "high"
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = self.dispatch_bugfix(client, "true")
            snap = self.wait_until(client, snap["task_id"], timeout=20)
            self.assertEqual(snap["status"], "completed", snap)
            starts = self.fake_starts()
            b1 = [x for x in starts if "--tools" not in x["argv"]][0]
            b2 = [x for x in starts if "--tools" in x["argv"]][0]
            self.assertEqual(b1["argv"][b1["argv"].index("--thinking") + 1], "low")
            self.assertEqual(b2["argv"][b2["argv"].index("--thinking") + 1], "high")
        finally:
            client.close()

    def test_sandbox_allows_task_cache_and_pycache_and_denies_project_writes(self) -> None:
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        cfg.hub_query_script = str(self.tmp / "no-such-hub.mjs")
        sched = P3Scheduler(cfg)
        try:
            task = {"id": "sandbox-cache", "project": str(self.project),
                    "allowed_scope": "项目目录内", "task_type": "general"}
            with mock.patch.dict(os.environ, self.env, clear=False):
                self.assertIsNone(sched._ensure_workspace(task))
            wrapped = sched._wrap_pi_command(task, ["/bin/true"])
            profile = wrapped[2]
            workdir = Path(sched._staging[task["id"]]["workdir"]).resolve()
            self.assertIn(str(workdir.parent / "cache"), profile)
            self.assertIn(str(workdir.parent / "pycache"), profile)
            cmd = sched._wrap_pi_command(task, [
                "/bin/sh", "-c",
                f"echo ok > '{workdir.parent / 'cache'}/warm' && echo ok > '{workdir.parent / 'pycache'}/warm'"])
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((workdir.parent / "cache" / "warm").is_file())
            self.assertTrue((workdir.parent / "pycache" / "warm").is_file())

            # research 只读模式：允许任务临时缓存，但绝对禁止写原仓
            research = {"id": "research-ro", "project": str(self.project),
                        "allowed_scope": "项目目录内", "task_type": "research",
                        "readonly_research": True}
            ro_wrapped = sched._wrap_pi_command(research, [
                "/bin/sh", "-c", f"echo bad > '{self.project}/evil.txt'"])
            self.assertNotIn(str(self.project.resolve()), ro_wrapped[2])
            denied = subprocess.run(ro_wrapped, capture_output=True, text=True, timeout=20)
            self.assertNotEqual(denied.returncode, 0)
            self.assertFalse((self.project / "evil.txt").exists())
            self.assertFalse((self.state_dir / "work" / research["id"] / "workspace").exists())
        finally:
            sched._watch_stop.set()

    def test_run_verify_passes_task_cache_dir(self) -> None:
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        cfg.hub_query_script = str(self.tmp / "no-such-hub.mjs")
        sched = P3Scheduler(cfg)
        try:
            workdir = self.tmp / "work" / "tid-cache" / "workspace"
            workdir.mkdir(parents=True)
            sched._staging["tid-cache"] = {"workdir": str(workdir)}
            seen = {}

            def fake_verify(project, command, **kwargs):
                seen.update(kwargs)
                return {"status": "passed"}

            task = {"id": "tid-cache", "project": str(self.project), "verify_command": "true"}
            with sched._lock_for("tid-cache"), mock.patch.object(ph, "run_verify", side_effect=fake_verify):
                res = sched._run_verify(task, self.project)
            self.assertEqual(res["status"], "passed")
            self.assertEqual(Path(seen["cache_dir"]), workdir.parent / "cache")
            self.assertEqual(Path(seen["pycache_dir"]), workdir.parent / "pycache")
            # 与 B1 的隔离环境共享同一套 cache/<tool> 与 pycache 路径
            b1_env = ph.isolated_env(workdir.parent)
            verify_env = ph.isolated_env(self.tmp / "single-verify-tmp",
                                         cache_dir=seen["cache_dir"], pycache_dir=seen["pycache_dir"])
            self.assertEqual(verify_env["XDG_CACHE_HOME"], b1_env["XDG_CACHE_HOME"])
            self.assertEqual(verify_env["PYTHONPYCACHEPREFIX"], b1_env["PYTHONPYCACHEPREFIX"])
            self.assertEqual(verify_env["XDG_CACHE_HOME"], str(workdir.parent / "cache" / "xdg"))
            self.assertEqual(verify_env["PYTHONPYCACHEPREFIX"], str(workdir.parent / "pycache"))
        finally:
            sched._watch_stop.set()

    def test_research_skips_copy_and_write_lock_and_uses_readonly_tools(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "providers": {"workbuddy-global": {"behavior": "long_tool", "duration": 0.9,
                                                "final_text": "调研结论"}},
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "只读调研", "acceptance": ["给结论"],
                "task_type": "research", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            self.assertEqual(snap["status"], "running", snap)
            self.assertFalse((self.state_dir / "work" / tid / "workspace").exists(),
                             "research 不应复制隔离工作副本")
            locks_dir = self.state_dir / "locks"
            self.assertFalse(locks_dir.exists() and any(locks_dir.iterdir()),
                             "research 不应获取仓库写锁")
            self.assertIsNone(snap.get("executor_workdir"))
            starts = self.fake_starts()
            self.assertEqual(len(starts), 1)
            argv = starts[0]["argv"]
            self.assertIn("--tools", argv)
            self.assertEqual(argv[argv.index("--tools") + 1], "read,grep,find,ls")
            self.assertIn("--no-mcp", argv)
            self.assertEqual(Path(starts[0]["cwd"]).resolve(), self.project.resolve())
            # 运行期间外部/并发写入共享原仓，不得归属为本次调研改动
            (self.project / "external-writer.txt").write_text("concurrent\n", encoding="utf-8")
            snap = self.wait_until(client, tid, timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["review_verdict"], "NO_CODE_CHANGES")
            self.assertEqual(snap["final_brief"]["review"]["rounds"], 0)
            self.assertEqual(snap["changes"]["files"], [], "共享原仓外部变动不得归属给只读调研")
            self.assertNotIn("external-writer.txt", snap["changes"]["files"])
            self.assertIn("调研结论", snap["result"])
            self.assertFalse((self.state_dir / "work" / tid).exists(), "终态应清理只读临时目录")
        finally:
            client.close()

    def test_non_git_large_baseline_externalized_to_disk(self) -> None:
        bigproj = self.tmp / "bigproj"
        bigproj.mkdir()
        for i in range(220):
            (bigproj / f"f{i:03d}.txt").write_text(f"v{i}\n", encoding="utf-8")
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        cfg.hub_query_script = str(self.tmp / "no-such-hub.mjs")
        sched = P3Scheduler(cfg)
        try:
            task = {"id": "big-base", "project": str(bigproj),
                    "allowed_scope": "项目目录内", "task_type": "general"}
            with mock.patch.dict(os.environ, self.env, clear=False):
                error = sched._ensure_workspace(task)
            self.assertIsNone(error)
            ref = task["baseline"]
            self.assertIn("external_path", ref)
            self.assertGreaterEqual(ref["entry_count"], 220)
            self.assertNotIn("entries", ref)
            baseline_path = Path(ref["external_path"])
            self.assertTrue(baseline_path.is_file())
            self.assertEqual(baseline_path.parent, self.state_dir / "work" / "big-base")
            loaded = sched._baseline_of(task)
            self.assertGreaterEqual(len(loaded["entries"]), 220)
            self.assertLess(len(json.dumps(task, ensure_ascii=False)), 4096,
                            "主任务 JSON 中的 baseline 只保留路径与摘要")
        finally:
            sched._watch_stop.set()

    def test_model_wait_sec_records_first_model_response(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "providers": {"workbuddy-global": {"behavior": "hang_silent", "duration": 0.4,
                                                "final_text": "MW_DONE"}},
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "统计模型等待", "acceptance": ["完成"],
                "task_type": "research", "model": "deepseek-v4.1-flash",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            wait = snap["stats"]["durations"]["model_wait_sec"]
            self.assertIsInstance(wait, (int, float), snap["stats"]["durations"])
            self.assertGreaterEqual(wait, 0.2, f"首包模型等待应真实记录: {wait}")
        finally:
            client.close()

    def test_low_risk_change_gets_focused_review_guidance(self) -> None:
        self.seed_hub("both_available")
        (self.project / "README.md").write_text("# fixture\n", encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"README.md": "# fixture\nupdated doc\n"}, "final_text": "文档更新"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "更新文档", "acceptance": ["README 更新"],
                "task_type": "general", "model": "deepseek-v4.1-flash",
                "allowed_scope": ["README.md"], "verify_command": "true",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=20)
            self.assertEqual(snap["status"], "completed", snap)
            review_prompt = self.fake_prompts()[-1]["message"]
            self.assertIn("低风险聚焦快审", review_prompt)
        finally:
            client.close()

    def test_review_turn_dual_timeout_idle_vs_total(self) -> None:
        default_cfg = SchedulerConfig(state_dir=self.tmp / "defaults")
        self.assertEqual(default_cfg.review_idle_timeout_sec, 120.0)
        self.assertEqual(default_cfg.review_total_timeout_sec, 1200.0)
        self.assertEqual(p3_mod.DEFAULT_REVIEW_IDLE_TIMEOUT_SEC, 120.0)
        self.assertEqual(p3_mod.DEFAULT_REVIEW_TOTAL_TIMEOUT_SEC, 1200.0)

        class FakeProc:
            def poll(self):
                return None

        class SilentRpc:
            proc = FakeProc()
            def send(self, obj):
                return True
            def snapshot(self, cursor):
                return [], cursor

        class ActiveRpc:
            proc = FakeProc()
            def send(self, obj):
                return True
            def snapshot(self, cursor):
                return [{"type": "message_update", "usage": {}}], cursor

        started = time.time()
        silent_turn, _ = P3Scheduler._review_turn(
            SilentRpc(), 0, "prompt", idle_timeout=0.15, total_timeout=2.0)
        self.assertEqual(silent_turn.get("timeout_reason"), "idle")
        self.assertFalse(silent_turn["settled"])
        self.assertLess(time.time() - started, 0.8)
        self.assertIn("无任何事件", silent_turn["error"])

        started = time.time()
        active_turn, _ = P3Scheduler._review_turn(
            ActiveRpc(), 0, "prompt", idle_timeout=0.25, total_timeout=0.35)
        self.assertEqual(active_turn.get("timeout_reason"), "total")
        self.assertFalse(active_turn["settled"])
        self.assertLess(time.time() - started, 0.9)
        self.assertIn("总时长达到上限", active_turn["error"])
        # 超时不当作渠道故障自动换渠道
        self.assertFalse(p3_mod.fo.review_channel_failure(
            {"error": active_turn["error"], "timeout_reason": "total", "settled": False})[0])


    def test_research_falls_back_to_isolated_copy_without_sandbox_exec(self) -> None:
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        cfg.hub_query_script = str(self.tmp / "no-such-hub.mjs")
        sched = P3Scheduler(cfg)
        try:
            task = {"id": "research-fallback", "project": str(self.project),
                    "allowed_scope": "项目目录内", "task_type": "research"}
            with mock.patch.object(sched, "_sandbox_executable", return_value=None):
                sched._prepare_task(task, {})
            self.assertFalse(task["readonly_research"], "无 sandbox-exec 时禁止免拷贝直跑")
            self.assertTrue(sched._requires_write_lock(task))
            with mock.patch.dict(os.environ, self.env, clear=False):
                self.assertIsNone(sched._ensure_workspace(task))
            staging = sched._staging.get("research-fallback")
            self.assertIsNotNone(staging)
            self.assertTrue((Path(staging["workdir"]) / "src" / "app.py").is_file())
            extra = sched._extra_pi_args(task)
            self.assertNotIn("--no-mcp", extra)
        finally:
            sched._watch_stop.set()

    def test_model_wait_ignores_user_echo_and_records_delayed_assistant_response(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "providers": {"workbuddy-global": {"behavior": "user_echo_then_assistant",
                                                "duration": 0.35, "final_text": "ECHO_DONE"}},
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "模型等待过滤用户回显", "acceptance": ["完成"],
                "task_type": "research", "model": "deepseek-v4.1-flash",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            wait = snap["stats"]["durations"]["model_wait_sec"]
            self.assertIsInstance(wait, (int, float), snap["stats"]["durations"])
            self.assertGreaterEqual(wait, 0.25, f"不得把 user 回显计为模型首包: {wait}")
            disk = json.loads((self.state_dir / f"{snap['task_id']}.json").read_text(encoding="utf-8"))
            self.assertEqual(disk["stats"]["durations"]["model_wait_sec"], wait)
        finally:
            client.close()

    def test_external_baseline_integrity_missing_corrupt_or_outside_pauses(self) -> None:
        bigproj = self.tmp / "bigproj-integrity"
        bigproj.mkdir()
        for i in range(210):
            (bigproj / f"f{i:03d}.txt").write_text(f"v{i}\n", encoding="utf-8")
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        cfg.hub_query_script = str(self.tmp / "no-such-hub.mjs")
        sched = P3Scheduler(cfg)
        try:
            task = {"id": "big-integrity", "project": str(bigproj),
                    "allowed_scope": "项目目录内", "task_type": "general"}
            with mock.patch.dict(os.environ, self.env, clear=False):
                self.assertIsNone(sched._ensure_workspace(task))
            ref = task["baseline"]
            path = Path(ref["external_path"])
            self.assertEqual(sched._baseline_of(task)["entries"].keys() >= {"f000.txt"}, True)
            # 内容损坏 -> sha 校验失败
            original = path.read_bytes()
            path.write_text('{"is_git": false, "entries": {}}', encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx:
                sched._baseline_of(task)
            self.assertIn("sha256", str(ctx.exception))
            self.assertIn("sha256", sched._verify_isolation_integrity(
                task, sched._staging["big-integrity"]) or "")
            _, recover_err = sched._recover_staging(task)
            self.assertIn("sha256", recover_err or "")
            # 文件缺失
            path.unlink()
            with self.assertRaises(RuntimeError) as ctx:
                sched._baseline_of(task)
            self.assertIn("缺失", str(ctx.exception))
            # 路径越界（不在当前任务 work/<id> 内）
            evil = self.tmp / "evil-baseline.json"
            evil.write_bytes(original)
            task["baseline"] = {**ref, "external_path": str(evil)}
            with self.assertRaises(RuntimeError) as ctx:
                sched._baseline_of(task)
            self.assertIn("不在当前任务隔离目录内", str(ctx.exception))
            self.assertIn("不在当前任务隔离目录内",
                          sched._verify_isolation_integrity(task, sched._staging["big-integrity"]) or "")
        finally:
            sched._watch_stop.set()

    def test_low_risk_excludes_deleted_symlink_and_truncated_diff(self) -> None:
        base_task = {"project": str(self.project), "verification": {"status": "passed", "ran": True, "exit_code": 0}}
        self.assertTrue(P3Scheduler._is_low_risk_change(
            base_task, {"files": ["README.md"], "deleted": []}, "--- a\n+++ b\n+x\n"))
        self.assertFalse(P3Scheduler._is_low_risk_change(
            base_task, {"files": ["src/app.py"], "deleted": ["old.py"]}, "--- a\n+++ b\n+x\n"))
        self.assertFalse(P3Scheduler._is_low_risk_change(
            base_task, {"files": ["README.md"], "deleted": []},
            "--- a\n+++ b\n+x\n[仅展示部分差异，请逐文件核实]"))
        link = self.project / "link.md"
        link.symlink_to(self.tmp / "somewhere.md")
        self.assertFalse(P3Scheduler._is_low_risk_change(
            base_task, {"files": ["link.md"], "deleted": []}, "--- a\n+++ b\n+x\n"))

    def test_detect_verify_environment_error_line_based_no_false_positive(self) -> None:
        self.assertIsNone(ph.detect_verify_environment_error({
            "status": "failed",
            "output": (
                "tests/test_env.py::test_operation_not_permitted FAILED\n"
                "    assert 'operation not permitted' in message\n"
                "E   AssertionError: expected OSError / AF_UNIX path too long mention\n"
                "    raise PermissionError('not a real sandbox failure')\n"
            ),
        }))
        self.assertIsNotNone(ph.detect_verify_environment_error({
            "status": "failed",
            "output": "OSError: [Errno 63] AF_UNIX path too long",
        }))
        self.assertIsNotNone(ph.detect_verify_environment_error({
            "status": "failed",
            "output": "bash: /tmp/x: Operation not permitted",
        }))
        self.assertIsNotNone(ph.detect_verify_environment_error({
            "status": "failed",
            "output": "sandbox-exec: sandbox_apply: Operation not permitted",
        }))


if __name__ == "__main__":
    unittest.main(verbosity=2)
