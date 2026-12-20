#!/usr/bin/env python3
"""P4 acceptance tests: questions, approvals/expiry/late-approval, progress states, repeated failure pause, cancel+lock."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from test_p2_scheduler import McpClient, P2TestBase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "agent_dispatch"))
from scheduler import Scheduler, SchedulerConfig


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
            allow_id = next(opt["id"] for opt in snap["decision"]["options"]
                            if opt["id"].startswith("allow_scope_expansion:"))
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": allow_id})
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
            allow_id = next(opt["id"] for opt in snap["decision"]["options"]
                            if opt["id"].startswith("allow_scope_expansion:"))
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": allow_id})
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


    def test_out_of_scope_writes_blocked_before_approval_and_stop_option_works(self) -> None:
        self.seed_hub("both_available")
        (self.project / "src").mkdir()
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (self.project / "README.md").write_text("# fixture\noriginal\n", encoding="utf-8")
        original_app = (self.project / "src" / "app.py").read_text(encoding="utf-8")
        original_readme = (self.project / "README.md").read_text(encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n",
                                 "README.md": "# fixture\nchanged before approval\n"}, "final_text": "修复完成"},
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
            self.assertEqual(snap["decision"]["reason"], "scope_expansion_required", snap)
            # 未批准前真实项目零改动：允许范围内外都只存在于隔离工作副本
            self.assertEqual((self.project / "src" / "app.py").read_text(encoding="utf-8"), original_app)
            self.assertEqual((self.project / "README.md").read_text(encoding="utf-8"), original_readme)
            self.assertNotIn("final_brief", snap)
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": "stop_task"})
            self.assertEqual(snap["status"], "cancelled", snap)
            self.assertEqual((self.project / "src" / "app.py").read_text(encoding="utf-8"), original_app)
            self.assertEqual((self.project / "README.md").read_text(encoding="utf-8"), original_readme)
            self.assertEqual(self.lock_files(), [])
        finally:
            client.close()

    def test_old_scope_approval_id_cannot_authorize_next_round(self) -> None:
        self.seed_hub("both_available")
        (self.project / "src").mkdir()
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # v1\n",
                                 "README.md": "# fixture\nv1\n"}, "final_text": "修复 v1"},
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # v2\n",
                                 "README.md": "# fixture\nv2\n",
                                 "docs/other.md": "unsafe out of scope\n"}, "final_text": "修复 v2"},
            ],
            "p3_reviews": [
                {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 需要继续修复"},
                {"text": "REVIEW_VERDICT: PASS"},
            ],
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
            self.assertEqual(snap["decision"]["reason"], "scope_expansion_required", snap)
            old_opt = next(opt["id"] for opt in snap["decision"]["options"]
                           if opt["id"].startswith("allow_scope_expansion:"))
            old_approval = snap["decision"]["approval"]["approval_id"]
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": old_opt})
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["decision"]["reason"], "scope_expansion_required", snap)
            self.assertIn("docs/other.md", snap["decision"].get("out_of_scope") or [])
            self.assertTrue((self.project / "README.md").exists())
            # 第二轮越界暂停生成新的唯一审批编号
            self.assertNotEqual(snap["decision"]["approval"]["approval_id"], old_approval)
            new_opt = next(opt["id"] for opt in snap["decision"]["options"]
                           if opt["id"].startswith("allow_scope_expansion:"))
            starts_before = len(self.fake_starts())
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": old_opt})
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            error = snap["decision"].get("reply_error", "")
            self.assertTrue("旧审批" in error or "不匹配" in error or "无效" in error, error)
            self.assertEqual(len(self.fake_starts()), starts_before)
            self.assertFalse((self.project / "docs" / "other.md").exists())
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": new_opt})
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertTrue((self.project / "docs" / "other.md").exists())
        finally:
            client.close()

    def test_old_paid_approval_id_cannot_authorize_new_task(self) -> None:
        self.seed_hub("all_unavailable")
        catalog = json.loads(self.fake_catalog.read_text(encoding="utf-8"))
        catalog["deepseek-v4.1-flash"] = [
            ["workbuddy-global", "deepseek-v4.1-flash"],
            ["workbuddy", "deepseek-v4.1-flash"],
        ]
        self.fake_catalog.write_text(json.dumps(catalog), encoding="utf-8")
        self.set_scenario({"providers": {"deepseek": {"behavior": "success", "final_text": "付费渠道完成"}}})
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            first = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "任务一", "acceptance": ["完成"], "model": "deepseek-v4.1-flash",
            })
            self.assertEqual(first["status"], "blocked_needs_decision", first)
            old_opt = next(opt["id"] for opt in first["decision"]["options"]
                           if opt["id"].startswith("authorize_paid:"))
            second = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "任务二", "acceptance": ["完成"], "model": "deepseek-v4.1-flash",
            })
            self.assertEqual(second["status"], "blocked_needs_decision", second)
            self.assertNotEqual(first["decision"]["approval"]["approval_id"],
                                second["decision"]["approval"]["approval_id"])
            new_opt = next(opt["id"] for opt in second["decision"]["options"]
                           if opt["id"].startswith("authorize_paid:"))
            got = client.call({"action": "reply", "task_id": second["task_id"], "answer": old_opt})
            self.assertEqual(got["status"], "blocked_needs_decision", got)
            self.assertTrue(got["decision"].get("reply_error"))
            self.assertEqual(self.fake_starts(), [], "旧审批编号不得触发任何付费渠道调用")
            got = client.call({"action": "reply", "task_id": second["task_id"], "answer": new_opt})
            got = self.wait_until(client, got["task_id"], timeout=15)
            self.assertEqual(got["status"], "completed", got)
            self.assertEqual(got["actual_provider"], "deepseek")
            self.assertEqual(len(self.fake_starts()), 1)
            client.call({"action": "cancel", "task_id": first["task_id"]})
        finally:
            client.close()

    def test_executor_lost_during_question_preserves_answer_and_never_completes(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "ask_then_exit"}}})
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "提问后崩溃",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            # 不依赖调用 wait/get：后台监视线程应主动识别执行器失联并保留问题
            deadline = time.time() + 5
            raw = {}
            while time.time() < deadline:
                raw = json.loads((self.state_dir / f"{tid}.json").read_text(encoding="utf-8"))
                if "status" not in raw:
                    continue
                if raw.get("status") == "blocked_needs_decision":
                    break
                time.sleep(0.1)
            self.assertEqual(raw.get("status"), "blocked_needs_decision", raw)
            self.assertEqual(raw["decision"]["reason"], "question_executor_lost")
            self.assertTrue(raw.get("question"))
            self.assertEqual(self.lock_files(), [], "执行器失联后必须确认已停止再释放锁")
            starts_before = len(self.fake_starts())
            snap = client.call({"action": "reply", "task_id": tid, "answer": "B 方案"})
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "question_executor_lost")
            self.assertEqual(snap.get("question_answer", {}).get("answer"), "B 方案")
            self.assertEqual(snap["decision"].get("answer"), "B 方案")
            self.assertNotIn("final_brief", snap)
            self.assertEqual(len(self.fake_starts()), starts_before, "丢失问答不得自动切换 Provider")
            snap = client.call({"action": "reply", "task_id": tid, "answer": "stop_task"})
            self.assertEqual(snap["status"], "cancelled", snap)
        finally:
            client.close()

    def test_alternating_failures_do_not_count_as_consecutive(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "alternating_fail"}}})
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "交替失败",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            history = snap.get("failure_history") or []
            self.assertEqual(len(history), 3)
            self.assertEqual([item.get("attempt") for item in history], [1, 1, 1])
            self.assertFalse(snap.get("decision"))
        finally:
            client.close()

    def test_delayed_repeated_failure_auto_pauses_without_polling_and_stop_option_works(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "delayed_repeat_fail",
                                                              "delay": 0.2, "duration": 6.0}}})
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "延迟连续失败",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            pid = self.last_fake_pid()
            self.assertIsNotNone(pid)
            # 完全不做 wait/get：后台监视线程必须主动停止执行器、暂停并释放锁
            deadline = time.time() + 5
            raw = {}
            while time.time() < deadline:
                raw = json.loads((self.state_dir / f"{tid}.json").read_text(encoding="utf-8"))
                if "status" not in raw:
                    continue
                if raw.get("status") == "blocked_needs_decision":
                    break
                time.sleep(0.1)
            self.assertEqual(raw.get("status"), "blocked_needs_decision", raw)
            self.assertEqual(raw["decision"]["reason"], "repeated_failure_no_progress")
            self.assert_process_dead(pid)
            self.assertEqual(self.lock_files(), [])
            snap = client.call({"action": "reply", "task_id": tid, "answer": "stop_task"})
            self.assertEqual(snap["status"], "cancelled", snap)
        finally:
            client.close()

    def test_cross_process_cancel_stops_executor_before_releasing_lock(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "ask_question"}}})
        client_a = McpClient(self.env, self.state_dir, self.config_path)
        client_b = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client_a.call({
                "action": "dispatch", "project": str(self.project), "user_request": "任务A",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            snap = self.wait_until(client_a, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "waiting_question", snap)
            pid = self.last_fake_pid()
            self.assertEqual(len(self.lock_files()), 1)
            cancelled = client_b.call({"action": "cancel", "task_id": snap["task_id"]})
            self.assertEqual(cancelled["status"], "cancelled", cancelled)
            self.assert_process_dead(pid)
            self.assertEqual(self.lock_files(), [], "跨进程取消也必须先确认原执行器停止再释放锁")
            # 锁释放后可正常启动新任务（旧执行器不能仍活着占写）
            second = client_b.call({
                "action": "dispatch", "project": str(self.project), "user_request": "任务B",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            second = self.wait_until(client_b, second["task_id"], timeout=15)
            self.assertEqual(second["status"], "waiting_question", second)
            self.assertEqual(len(self.lock_files()), 1)
            client_b.call({"action": "cancel", "task_id": second["task_id"]})
        finally:
            client_a.close()
            client_b.close()

    def test_git_root_and_subdir_share_same_write_lock_and_repo_locked_stop_option_works(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "ask_question"}}})
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True, timeout=10)
        subdir = self.project / "sub"
        subdir.mkdir()
        (subdir / "note.txt").write_text("x\n", encoding="utf-8")
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            first = client.call({
                "action": "dispatch", "project": str(subdir), "user_request": "子目录任务",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            first = self.wait_until(client, first["task_id"], timeout=15)
            self.assertEqual(first["status"], "waiting_question", first)
            self.assertEqual(len(self.lock_files()), 1)
            second = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "根目录任务",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            self.assertEqual(second["status"], "blocked_needs_decision", second)
            self.assertEqual(second["decision"]["reason"], "repo_locked")
            self.assertEqual([o["id"] for o in second["decision"]["options"]], ["stop_task"])
            self.assertEqual(len(self.fake_starts()), 1, "同一 Git 仓库根目录与子目录必须共用写入锁")
            stopped = client.call({"action": "reply", "task_id": second["task_id"], "answer": "stop_task"})
            self.assertEqual(stopped["status"], "cancelled", stopped)
            client.call({"action": "cancel", "task_id": first["task_id"]})
        finally:
            client.close()

    def test_release_write_lock_refuses_live_executor_pid(self) -> None:
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        sched = Scheduler(cfg)
        task = {"id": "unit-lock-task", "project": str(self.project)}
        self.assertIsNone(sched._acquire_write_lock(task))
        task["executor_pid"] = os.getpid()
        lock = Path(task["write_lock"])
        self.assertFalse(sched._release_write_lock(task), "执行器仍存活时必须拒绝释放写入锁")
        self.assertTrue(lock.exists(), "拒绝释放后锁文件必须保留")
        task["executor_pid"] = 99999999
        self.assertTrue(sched._release_write_lock(task))
        self.assertFalse(lock.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
