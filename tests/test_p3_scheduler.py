#!/usr/bin/env python3
"""P3 acceptance tests: bugfix skill, baseline/diff, independent B2 review, rework, pause cases."""
from __future__ import annotations

import hashlib
import json
import subprocess
import unittest
from pathlib import Path

from test_p2_scheduler import McpClient, P2TestBase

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
        verify_cmd = (
            "python3 -c \"import pathlib,sys; "
            "sys.exit(0 if pathlib.Path('allow-verify.flag').exists() else 1)\""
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
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "verification_failed")
            self.assertEqual(len(self.fake_starts()), 1, "快验失败不得启动 B2 审查，更不能 PASS 放行")
            self.assertEqual([o["id"] for o in snap["decision"]["options"]], ["retry_verification", "stop_task"])
            # 修复验证条件后选择 retry_verification，应重新快验并进入审查通过
            (self.project / "allow-verify.flag").write_text("ok", encoding="utf-8")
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
            self.assertIn("会话身份不一致", snap.get("error", ""))
            self.assertEqual(len(snap["review_history"]), 1, "会话身份不一致不得继续复审")
            self.assertEqual(len(self.fake_starts()), 3, "B1 + 审查1 + 返工续接失败，不静默新开会话")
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
            self.assertEqual([r["verdict"] for r in snap["review_history"]], ["NEEDS_CHANGES", "NEEDS_CHANGES", "PASS"])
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
            self.assertEqual(snap["review_history"][0]["verdict"], "SKIPPED_NO_CODE_CHANGES")
            self.assertIn("调研结论", snap["result"])
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
