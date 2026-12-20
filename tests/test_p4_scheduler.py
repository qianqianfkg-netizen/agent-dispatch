#!/usr/bin/env python3
"""P4 acceptance tests: questions, approvals/expiry/late-approval, progress states, repeated failure pause, cancel+lock."""
from __future__ import annotations

import json
import os
import time
import unittest
from pathlib import Path

from test_p2_scheduler import McpClient, P2TestBase


class P4SchedulerTests(P2TestBase):
    def update_config(self, **values) -> None:
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg.update(values)
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")

    def last_fake_pid(self) -> int | None:
        starts = self.fake_starts()
        return int(starts[-1]["pid"]) if starts else None

    def assert_process_dead(self, pid: int) -> None:
        for _ in range(20):
            try:
                os.kill(pid, 0)
            except OSError:
                return
            time.sleep(0.05)
        self.fail(f"process {pid} still alive")

    def lock_files(self) -> list[Path]:
        lock_dir = self.state_dir / "locks"
        return sorted(lock_dir.glob("*.lock")) if lock_dir.exists() else []

    def test_question_answer_returns_to_original_session(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "ask_question"}}})
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "需要产品选择",
                "acceptance": ["回答后完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "waiting_question", snap)
            q = snap.get("question") or {}
            self.assertEqual(q.get("method"), "select")
            self.assertIn("产品选择", q.get("title", ""))
            self.assertTrue(len(q.get("options") or []) >= 2)
            self.assertEqual(snap["progress"]["classification"], "waiting_user")
            session_before = snap["session_id"]
            starts_before = len(self.fake_starts())
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": "B 方案"})
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["result"], "ANSWER:B 方案")
            self.assertEqual(snap["session_id"], session_before, "回答必须回到原 Pi 会话")
            self.assertEqual(len(self.fake_starts()), starts_before, "回答不应启动新执行器")
            self.assertEqual(len(self.fake_prompts()), 1, "回答不应重复下发原任务 prompt")
        finally:
            client.close()

    def test_cancel_revokes_approval_and_late_approval_is_ignored(self) -> None:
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
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "修复 add", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "bugfix", "model": "deepseek-v4.1-flash", "verify_command": "true",
                "allowed_scope": ["src/app.py"],
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["decision"]["reason"], "scope_expansion_required")
            approval = snap["decision"].get("approval") or {}
            self.assertEqual(approval.get("operation"), "expand_scope")
            self.assertEqual(approval.get("task_id"), snap["task_id"])
            self.assertIn("README.md", approval.get("scope") or [])
            self.assertGreater(approval.get("expires_at", 0), time.time())
            starts_before = len(self.fake_starts())
            snap = client.call({"action": "cancel", "task_id": snap["task_id"]})
            self.assertEqual(snap["status"], "cancelled", snap)
            self.assertEqual(snap["pending_approval"], None)
            history = snap.get("approval_history") or []
            self.assertEqual(history[-1]["status"], "revoked")
            self.assertEqual(self.lock_files(), [])
            # 取消后迟到的批准必须无效且不触发任何执行
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": "allow_scope_expansion"})
            self.assertEqual(snap["status"], "cancelled", snap)
            self.assertEqual(len(self.fake_starts()), starts_before)
            self.assertEqual(len(self.fake_prompts()), 1)
        finally:
            client.close()

    def test_expired_approval_is_rejected(self) -> None:
        self.seed_hub("both_available")
        self.update_config(approval_ttl_sec=0.2)
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n",
                                 "README.md": "# fixture\nchanged\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "修复 add", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "bugfix", "model": "deepseek-v4.1-flash", "verify_command": "true",
                "allowed_scope": ["src/app.py"],
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["decision"]["reason"], "scope_expansion_required")
            starts_before = len(self.fake_starts())
            time.sleep(0.35)
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": "allow_scope_expansion"})
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "scope_expansion_required")
            self.assertIn("过期", snap["decision"].get("reply_error", ""))
            self.assertEqual((snap.get("approval_history") or [])[-1]["status"], "expired")
            self.assertEqual(len(self.fake_starts()), starts_before, "过期批准不得触发审查/执行")
            self.assertNotIn("final_brief", snap)
        finally:
            client.close()

    def test_quiet_long_tool_not_misclassified_or_killed(self) -> None:
        self.seed_hub("both_available")
        self.update_config(stall_after_sec=0.2)
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "long_tool", "duration": 1.1,
                                                              "final_text": "LONG_OK"}}})
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "长测试",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            time.sleep(0.35)
            mid = client.call({"action": "wait", "task_id": tid, "timeout_sec": 0.1})
            self.assertEqual(mid["status"], "running", mid)
            self.assertEqual(mid["progress"]["classification"], "long_tool")
            self.assertIn("bash", mid["progress"].get("active_tools") or [])
            self.assertFalse(mid["progress"]["should_stop"])
            self.assertTrue(mid["progress"]["can_continue"])
            self.assertEqual(len(self.fake_starts()), 1, "安静长测试不得被误杀重启")
            snap = self.wait_until(client, tid, timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["result"], "LONG_OK")
            self.assertEqual(len(self.fake_starts()), 1)
        finally:
            client.close()

    def test_model_retry_and_stalled_progress_classification(self) -> None:
        self.seed_hub("both_available")
        self.update_config(stall_after_sec=0.2)
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "model_retry", "duration": 1.0,
                                                              "final_text": "RETRY_DONE"}}})
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "模型重试",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            time.sleep(0.35)
            mid = client.call({"action": "wait", "task_id": tid, "timeout_sec": 0.1})
            self.assertEqual(mid["progress"]["classification"], "model_retry")
            snap = self.wait_until(client, tid, timeout=15)
            self.assertEqual(snap["result"], "RETRY_DONE")
        finally:
            client.close()
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "hang_silent", "duration": 0.9,
                                                              "final_text": "SILENT_DONE"}}})
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "静默等待",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            time.sleep(0.4)
            mid = client.call({"action": "wait", "task_id": tid, "timeout_sec": 0.1})
            self.assertEqual(mid["status"], "running", mid)
            self.assertEqual(mid["progress"]["classification"], "stalled")
            self.assertTrue(mid["progress"]["should_stop"])
            snap = self.wait_until(client, tid, timeout=15)
            self.assertEqual(snap["result"], "SILENT_DONE")
        finally:
            client.close()

    def test_repeated_same_tool_failure_without_changes_pauses(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "repeat_failing_tool"}}})
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "反复失败任务",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            snap = self.wait_until(client, tid, timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "repeated_failure_no_progress")
            attempts = snap["decision"].get("attempts") or []
            self.assertGreaterEqual(len(attempts), 2)
            self.assertEqual(attempts[0]["args"], attempts[1]["args"])
            self.assertEqual(attempts[0]["error"], attempts[1]["error"])
            self.assertEqual(snap["decision"]["options"][0]["id"], "stop_task")
            self.assertEqual(snap["progress"]["classification"], "waiting_user")
            self.assertEqual(len(self.fake_starts()), 1, "重复失败不得重启新执行器")
            self.assertEqual(self.lock_files(), [], "暂停前应已停止执行器并释放写入锁")
            pid = self.last_fake_pid()
            if pid is not None:
                self.assert_process_dead(pid)
        finally:
            client.close()

    def test_cancel_stops_executor_before_releasing_write_lock_and_blocks_second_writer(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "providers": {
                "workbuddy-global": {"behavior": "ask_question"},
                "workbuddy": {"behavior": "success", "final_text": "SECOND_DONE"},
            }
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            first = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "任务一",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            first = self.wait_until(client, first["task_id"], timeout=15)
            self.assertEqual(first["status"], "waiting_question", first)
            self.assertEqual(len(self.lock_files()), 1, "执行器运行时必须持有仓库写入锁")
            pid = self.last_fake_pid()
            self.assertIsNotNone(pid)
            second = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "任务二",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            self.assertEqual(second["status"], "blocked_needs_decision", second)
            self.assertEqual(second["decision"]["reason"], "repo_locked")
            self.assertEqual(len(self.fake_starts()), 1, "写入锁被占用时第二个任务不得启动执行器")
            cancelled = client.call({"action": "cancel", "task_id": first["task_id"]})
            self.assertEqual(cancelled["status"], "cancelled", cancelled)
            self.assertEqual(self.lock_files(), [], "确认执行器停止后才释放写入锁")
            self.assert_process_dead(pid)
            snap = client.call({"action": "reply", "task_id": first["task_id"], "answer": "B 方案"})
            self.assertEqual(snap["status"], "cancelled", snap)
            self.assertEqual(len(self.fake_starts()), 1)
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
