#!/usr/bin/env python3
"""P4 acceptance tests: questions, approvals/expiry/late-approval, progress states, repeated failure pause, cancel+lock."""
from __future__ import annotations

import json
import os
import base64
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from test_p2_scheduler import McpClient, P2TestBase
from p4_recovery_cases import RecoveryCases

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "agent_dispatch"))
from scheduler import PiRpc, Scheduler, SchedulerConfig
from p3_scheduler import P3Scheduler
import p3_scheduler as p3_mod
import p3_helpers as p3_helpers


class P4SchedulerTests(RecoveryCases, P2TestBase):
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
            self.assertTrue(mid.get("compact"), mid)
            self.assertEqual(mid["status"], "running", mid)
            self.assertEqual(mid["phase"], "running")
            full = client.call({"action": "get", "task_id": tid})
            self.assertEqual(full["progress"]["classification"], "long_tool")
            self.assertIn("bash", full["progress"].get("active_tools") or [])
            self.assertFalse(full["progress"]["should_stop"])
            self.assertTrue(full["progress"]["can_continue"])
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
            self.assertTrue(mid.get("compact"), mid)
            full = client.call({"action": "get", "task_id": tid})
            self.assertEqual(full["progress"]["classification"], "model_retry")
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
            second_id = second["task_id"]
            cancelled = client.call({"action": "cancel", "task_id": first["task_id"]})
            self.assertEqual(cancelled["status"], "cancelled", cancelled)
            self.assertEqual(self.lock_files(), [], "确认执行器停止后才释放写入锁")
            self.assert_process_dead(pid)
            snap = client.call({"action": "reply", "task_id": first["task_id"], "answer": "B 方案"})
            self.assertEqual(snap["status"], "cancelled", snap)
            # T1 取消释放锁后，排队的 T2 必须自动 FIFO 出队启动（同一时间仍只有一个写入者）
            deadline = time.time() + 15
            second_now: dict = {}
            while time.time() < deadline:
                try:
                    second_now = json.loads((self.state_dir / f"{second_id}.json").read_text(encoding="utf-8"))
                except Exception:
                    second_now = {}
                if second_now.get("status") == "waiting_question":
                    break
                time.sleep(0.05)
            self.assertEqual(second_now.get("status"), "waiting_question", second_now)
            self.assertEqual(len(self.fake_starts()), 2, "T2 应在 T1 释放锁后自动出队启动")
            running_second = client.call({"action": "get", "task_id": second_id})
            self.assertEqual(running_second["status"], "waiting_question", running_second)
            client.call({"action": "cancel", "task_id": second_id})
            self.assertEqual(self.lock_files(), [])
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
            taken = client_b.call({"action": "takeover", "task_id": snap["task_id"]})
            self.assertEqual(taken["task_id"], snap["task_id"], taken)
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

    def test_rererework_repo_locked_keeps_pending_manifest_and_rework_rounds(self) -> None:
        self.seed_hub("both_available")
        cfg_path = self.config_path
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        (self.project / "src").mkdir(exist_ok=True)
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [{"write_files": {"src/app.py": "def add(a, b):\n    return a + b\n"},
                             "final_text": "FIXED"}],
            "p3_reviews": [{"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 需要返工"}],
        })
        sched = P3Scheduler(SchedulerConfig.load(self.state_dir, str(cfg_path)))
        sched._watch_stop.set()
        task = {"id": "rework-lock", "project": str(self.project), "allowed_scope": "项目目录内",
                "status": "running", "current_provider": "workbuddy", "current_model": "deepseek-v4.1-flash",
                "session_id": "sid-x", "rework_rounds": 0, "rework_history": [], "p3_enabled": True}
        sched._prepare_task(task, {})
        self.assertIsNone(sched._ensure_workspace(task))
        staging = sched._staging[task["id"]]
        staging["pending_manifest"] = sched._workspace_manifest(staging["workdir"])
        sched._persist_staging(task, staging)
        pending_before = dict(staging["pending_manifest"])
        holder = {"id": "other-task", "project": str(self.project)}
        self.assertIsNone(sched._acquire_write_lock(holder))
        sched._start_rework(task, "workbuddy", "deepseek-v4.1-flash", "ISSUE-1",
                            {"added": [], "modified": ["src/app.py"], "deleted": [], "files": ["src/app.py"]}, {})
        self.assertEqual(task["status"], "blocked_needs_decision", task)
        self.assertEqual(task["decision"]["reason"], "repo_locked", task)
        self.assertEqual(task.get("rework_rounds", 0), 0, "未拿到写入锁时不得递增返工轮次")
        self.assertEqual(task.get("rework_history"), [], "未拿到写入锁时不得新增返工记录")
        self.assertEqual(sched._staging[task["id"]]["pending_manifest"], pending_before,
                         "未拿到写入锁时必须保留原工作副本指纹")
        sched._release_write_lock(holder)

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


    def test_writeback_pauses_on_external_file_conflict_and_keeps_external_change(self) -> None:
        self.seed_hub("both_available")
        (self.project / "src").mkdir()
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (self.project / "README.md").write_text("# original\n", encoding="utf-8")
        original_app = (self.project / "src" / "app.py").read_text(encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n",
                                 "README.md": "# changed by task\n"}, "final_text": "修复完成"},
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
            starts_before = len(self.fake_starts())
            # 暂停期间真实项目文件被其他任务/用户改动
            (self.project / "README.md").write_text("# external change\n", encoding="utf-8")
            allow_id = next(opt["id"] for opt in snap["decision"]["options"]
                            if opt["id"].startswith("allow_scope_expansion:"))
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": allow_id})
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "writeback_conflict", snap)
            self.assertIn("README.md", snap["decision"].get("conflicts") or [])
            self.assertEqual((self.project / "README.md").read_text(encoding="utf-8"), "# external change\n")
            self.assertEqual((self.project / "src" / "app.py").read_text(encoding="utf-8"), original_app)
            self.assertEqual(len(self.fake_starts()), starts_before, "写回冲突不得进入审查")
            self.assertNotIn("final_brief", snap)
            self.assertEqual(self.lock_files(), [])
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": "stop_task"})
            self.assertEqual(snap["status"], "cancelled", snap)
        finally:
            client.close()

    def test_writeback_reacquires_repo_lock_and_pauses_when_other_task_holds_it(self) -> None:
        self.seed_hub("both_available")
        (self.project / "src").mkdir()
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        original_app = (self.project / "src" / "app.py").read_text(encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n",
                                 "README.md": "# out of scope\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            first = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "修复 add", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "bugfix", "model": "deepseek-v4.1-flash", "verify_command": "true",
                "allowed_scope": ["src/app.py"],
            })
            first = self.wait_until(client, first["task_id"], timeout=15)
            self.assertEqual(first["decision"]["reason"], "scope_expansion_required", first)
            # 暂停期间另一个任务取得同一仓库写入锁
            self.set_scenario({"providers": {"workbuddy-global": {"behavior": "ask_question"}}})
            second = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "占用写入锁",
                "acceptance": ["等待回答"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            second = self.wait_until(client, second["task_id"], timeout=15)
            self.assertEqual(second["status"], "waiting_question", second)
            self.assertEqual(len(self.lock_files()), 1)
            allow_id = next(opt["id"] for opt in first["decision"]["options"]
                            if opt["id"].startswith("allow_scope_expansion:"))
            first = client.call({"action": "reply", "task_id": first["task_id"], "answer": allow_id})
            first = self.wait_until(client, first["task_id"], timeout=15)
            self.assertEqual(first["status"], "blocked_needs_decision", first)
            self.assertEqual(first["decision"]["reason"], "repo_locked", first)
            self.assertEqual((self.project / "src" / "app.py").read_text(encoding="utf-8"), original_app)
            self.assertEqual(len(self.lock_files()), 1, "写入锁仍归第二个任务持有")
            still = client.call({"action": "get", "task_id": second["task_id"]})
            self.assertEqual(still["status"], "waiting_question", still)
            client.call({"action": "cancel", "task_id": second["task_id"]})
            client.call({"action": "cancel", "task_id": first["task_id"]})
        finally:
            client.close()

    def test_restart_recovers_persisted_staging_and_baseline(self) -> None:
        self.seed_hub("both_available")
        (self.project / "src").mkdir()
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n",
                                 "README.md": "# out of scope\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client1 = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client1.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "修复 add", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "bugfix", "model": "deepseek-v4.1-flash", "verify_command": "true",
                "allowed_scope": ["src/app.py"],
            })
            tid = snap["task_id"]
            snap = self.wait_until(client1, tid, timeout=15)
            self.assertEqual(snap["decision"]["reason"], "scope_expansion_required", snap)
            workroot = self.state_dir / "work" / tid
            self.assertTrue((workroot / "staging.json").is_file())
            self.assertTrue((workroot / "baseline_cache.json").is_file())
            allow_id = next(opt["id"] for opt in snap["decision"]["options"]
                            if opt["id"].startswith("allow_scope_expansion:"))
        finally:
            client1.close()
        # 新 MCP 进程/调度器恢复隔离副本与基线后继续
        client2 = McpClient(self.env, self.state_dir, self.config_path)
        try:
            client2.call({"action": "takeover", "task_id": tid})
            snap = client2.call({"action": "reply", "task_id": tid, "answer": allow_id})
            snap = self.wait_until(client2, tid, timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["review_verdict"], "PASS")
            self.assertIn("src/app.py", snap["changes"]["modified"])
            self.assertTrue((self.project / "README.md").exists())
            self.assertFalse(workroot.exists(), "完成清理隔离副本")
        finally:
            client2.close()

    def test_restart_with_missing_staging_pauses_not_fake_complete(self) -> None:
        self.seed_hub("both_available")
        client1 = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap, workroot, allow_id = self._seed_scope_pause_task(client1)
            tid = snap["task_id"]
        finally:
            client1.close()
        shutil.rmtree(workroot / "workspace")
        client2 = McpClient(self.env, self.state_dir, self.config_path)
        try:
            client2.call({"action": "takeover", "task_id": tid})
            snap = client2.call({"action": "reply", "task_id": tid, "answer": allow_id})
            snap = self.wait_until(client2, tid, timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "isolation_recovery_failed", snap)
            self.assertNotIn("final_brief", snap)
            self.assertEqual((self.project / "src" / "app.py").read_text(encoding="utf-8"),
                             "def add(a, b):\n    return a - b\n")
            self.assertFalse((self.project / "README.md").exists())
            self.assertEqual(len(self.fake_starts()), 1, "恢复失败不得启动审查/执行")
            self.assertEqual(self.lock_files(), [])
            snap = client2.call({"action": "reply", "task_id": tid, "answer": "stop_task"})
            self.assertEqual(snap["status"], "cancelled", snap)
        finally:
            client2.close()

    def test_restart_with_missing_staging_metadata_pauses(self) -> None:
        self.seed_hub("both_available")
        client1 = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap, workroot, allow_id = self._seed_scope_pause_task(client1)
            tid = snap["task_id"]
        finally:
            client1.close()
        (workroot / "staging.json").unlink()
        client2 = McpClient(self.env, self.state_dir, self.config_path)
        try:
            client2.call({"action": "takeover", "task_id": tid})
            snap = client2.call({"action": "reply", "task_id": tid, "answer": allow_id})
            snap = self.wait_until(client2, tid, timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "isolation_recovery_failed", snap)
            self.assertNotIn("final_brief", snap)
            self.assertFalse((self.project / "README.md").exists())
        finally:
            client2.close()



    def test_restart_with_missing_baseline_cache_pauses(self) -> None:
        self.seed_hub("both_available")
        client1 = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap, workroot, allow_id = self._seed_scope_pause_task(client1)
            tid = snap["task_id"]
        finally:
            client1.close()
        (workroot / "baseline_cache.json").unlink()
        client2 = McpClient(self.env, self.state_dir, self.config_path)
        try:
            client2.call({"action": "takeover", "task_id": tid})
            snap = client2.call({"action": "reply", "task_id": tid, "answer": allow_id})
            snap = self.wait_until(client2, tid, timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "isolation_recovery_failed", snap)
            self.assertNotIn("final_brief", snap)
            self.assertFalse((self.project / "README.md").exists())
        finally:
            client2.close()

    def test_question_lost_reply_when_decision_is_none_has_no_null_exception(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "ask_then_exit", "exit_delay": 0.4}}})
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        sched = P3Scheduler(cfg)
        sched._watch_stop.set()
        with mock.patch.dict(os.environ, self.env):
            snap = sched.dispatch({
                "project": str(self.project), "user_request": "提问后立即退出",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            task = sched._load(tid)
            # 等待 fake Pi 发出提问但仍未退出
            deadline = time.time() + 3
            while time.time() < deadline:
                sched._pump(task)
                sched._save(task)
                if task.get("status") == "waiting_question":
                    break
                time.sleep(0.05)
            self.assertEqual(task.get("status"), "waiting_question")
            self.assertIsNone(task.get("decision"))
            time.sleep(0.6)  # 执行器此刻已失联，后台 watcher 已停，decision 仍为 None
            snap = sched.reply(tid, "B 方案")
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "question_executor_lost", snap)
            self.assertEqual(snap.get("question_answer", {}).get("answer"), "B 方案")
            self.assertTrue(snap.get("question"))
            snap = sched.reply(tid, "stop_task")
            self.assertEqual(snap["status"], "cancelled", snap)

    def test_change_fingerprint_uses_executor_workspace(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "providers": {"workbuddy-global": {"behavior": "fail_with_changes"}},
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "失败但已改动隔离副本",
                "acceptance": ["修复 add"], "task_type": "general", "model": "deepseek-v4.1-flash",
                "verify_command": "true",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            history = snap.get("failure_history") or []
            self.assertEqual([item.get("attempt") for item in history], [1, 1])
            self.assertNotEqual(history[0].get("changes_fp"), history[1].get("changes_fp"),
                                "指纹必须随执行器工作副本内容变化")
            self.assertIn("staged fix", (self.project / "src" / "app.py").read_text(encoding="utf-8"))
        finally:
            client.close()

    def test_wait_and_background_watcher_share_task_state(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "delayed_repeat_fail",
                                                              "delay": 0.2, "duration": 6.0}}})
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "等待与后台并发",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            pid = self.last_fake_pid()
            # 前台 wait 与后台 watcher 同时工作，不能互相覆盖状态或等到虚假完成
            snap = client.call({"action": "wait", "task_id": tid, "timeout_sec": 10})
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "repeated_failure_no_progress", snap)
            self.assert_process_dead(pid)
            self.assertEqual(self.lock_files(), [])
            disk = json.loads((self.state_dir / f"{tid}.json").read_text(encoding="utf-8"))
            self.assertEqual(disk["status"], "blocked_needs_decision")
            self.assertEqual(disk["decision"]["reason"], "repeated_failure_no_progress")
            snap = client.call({"action": "reply", "task_id": tid, "answer": "stop_task"})
            self.assertEqual(snap["status"], "cancelled", snap)
        finally:
            client.close()

    def test_sandbox_write_roots_narrowed_to_task_temp_and_agent_dirs(self) -> None:
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        sched = P3Scheduler(cfg)
        sched._watch_stop.set()
        task = {"id": "sandbox-unit", "project": str(self.project), "allowed_scope": "项目目录内"}
        self.assertIsNone(sched._ensure_workspace(task))
        wrapped = sched._wrap_pi_command(task, ["/bin/true"])
        self.assertEqual(Path(wrapped[0]).name, "sandbox-exec")
        profile = wrapped[2]
        workdir = Path(sched._staging[task["id"]]["workdir"]).resolve()
        self.assertIn(str(workdir), profile)
        self.assertIn(str(workdir.parent / "tmp"), profile)
        self.assertNotIn('(subpath "/tmp")', profile)
        self.assertNotIn('(subpath "/private/tmp")', profile)
        self.assertNotIn('(literal "/dev/tty")', profile)
        state_root = str(self.state_dir.resolve())
        self.assertNotIn(f'(subpath "{state_root}")', profile)


    def test_isolation_file_loss_pauses_before_writeback_and_keeps_original(self) -> None:
        self.seed_hub("both_available")
        (self.project / "src").mkdir()
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (self.project / "README.md").write_text("# original\n", encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n",
                                 "README.md": "# changed\n"}, "final_text": "修复完成"},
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
            tid = snap["task_id"]
            snap = self.wait_until(client, tid, timeout=15)
            self.assertEqual(snap["decision"]["reason"], "scope_expansion_required", snap)
            allow_id = next(opt["id"] for opt in snap["decision"]["options"]
                            if opt["id"].startswith("allow_scope_expansion:"))
            # 等待审批期间隔离副本文件意外丢失
            (self.state_dir / "work" / tid / "workspace" / "README.md").unlink()
            snap = client.call({"action": "reply", "task_id": tid, "answer": allow_id})
            snap = self.wait_until(client, tid, timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "isolation_recovery_failed", snap)
            self.assertEqual((self.project / "README.md").read_text(encoding="utf-8"), "# original\n")
            self.assertEqual((self.project / "src" / "app.py").read_text(encoding="utf-8"),
                             "def add(a, b):\n    return a - b\n")
            self.assertEqual(len(self.fake_starts()), 1, "隔离副本损坏不得进入审查")
            self.assertNotIn("final_brief", snap)
            self.assertEqual(self.lock_files(), [])
        finally:
            client.close()

    def test_all_staging_changes_lost_across_restart_pauses_not_no_changes_complete(self) -> None:
        self.seed_hub("both_available")
        (self.project / "src").mkdir()
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n",
                                 "README.md": "# changed\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client1 = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client1.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "修复 add", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "bugfix", "model": "deepseek-v4.1-flash", "verify_command": "true",
                "allowed_scope": ["src/app.py"],
            })
            tid = snap["task_id"]
            snap = self.wait_until(client1, tid, timeout=15)
            self.assertEqual(snap["decision"]["reason"], "scope_expansion_required", snap)
            allow_id = next(opt["id"] for opt in snap["decision"]["options"]
                            if opt["id"].startswith("allow_scope_expansion:"))
        finally:
            client1.close()
        # 模拟隔离副本改动全部丢失（回到原始文件内容）
        workdir = self.state_dir / "work" / tid / "workspace"
        shutil.rmtree(workdir)
        shutil.copytree(self.project, workdir)
        client2 = McpClient(self.env, self.state_dir, self.config_path)
        try:
            client2.call({"action": "takeover", "task_id": tid})
            snap = client2.call({"action": "reply", "task_id": tid, "answer": allow_id})
            snap = self.wait_until(client2, tid, timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "isolation_recovery_failed", snap)
            self.assertNotIn("final_brief", snap)
            self.assertEqual((self.project / "src" / "app.py").read_text(encoding="utf-8"),
                             "def add(a, b):\n    return a - b\n")
        finally:
            client2.close()

    def test_corrupted_valid_baseline_cache_pauses_before_writeback(self) -> None:
        self.seed_hub("both_available")
        (self.project / "src").mkdir()
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n",
                                 "README.md": "# changed\n"}, "final_text": "修复完成"},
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
            tid = snap["task_id"]
            snap = self.wait_until(client, tid, timeout=15)
            self.assertEqual(snap["decision"]["reason"], "scope_expansion_required", snap)
            allow_id = next(opt["id"] for opt in snap["decision"]["options"]
                            if opt["id"].startswith("allow_scope_expansion:"))
            cache_path = self.state_dir / "work" / tid / "baseline_cache.json"
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertTrue(data)
            rel = sorted(data)[0]
            raw = bytearray(base64.b64decode(data[rel]))
            raw[0] = ord('X') if raw[0] != ord('X') else ord('Y')
            data[rel] = base64.b64encode(bytes(raw)).decode("ascii")
            cache_path.write_text(json.dumps(data), encoding="utf-8")
            snap = client.call({"action": "reply", "task_id": tid, "answer": allow_id})
            snap = self.wait_until(client, tid, timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "isolation_recovery_failed", snap)
            self.assertEqual((self.project / "src" / "app.py").read_text(encoding="utf-8"),
                             "def add(a, b):\n    return a - b\n")
            self.assertFalse((self.project / "README.md").exists())
            self.assertEqual(len(self.fake_starts()), 1)
        finally:
            client.close()

    def test_stale_process_cannot_write_or_overwrite_after_cross_process_cancel(self) -> None:
        self.seed_hub("both_available")
        (self.project / "src").mkdir()
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n",
                                 "README.md": "# changed\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        sched1 = P3Scheduler(cfg)
        sched2 = P3Scheduler(cfg)
        try:
            with mock.patch.dict(os.environ, self.env):
                snap = sched1.dispatch({
                    "project": str(self.project), "user_request": "修复 add",
                    "acceptance": ["src/app.py 返回 a+b"], "task_type": "bugfix",
                    "model": "deepseek-v4.1-flash", "verify_command": "true",
                    "allowed_scope": ["src/app.py"],
                })
                tid = snap["task_id"]
                snap = sched1.wait(tid, 15)
                self.assertEqual(snap["decision"]["reason"], "scope_expansion_required", snap)
                allow_id = next(opt["id"] for opt in snap["decision"]["options"]
                                if opt["id"].startswith("allow_scope_expansion:"))
                workdir = (self.state_dir / "work" / tid / "workspace").resolve()
                entered = threading.Event()
                release = threading.Event()
                original_snapshot = p3_mod.h.git_snapshot

                def delayed_snapshot(repo):
                    try:
                        if Path(repo).resolve() == workdir and not entered.is_set():
                            entered.set()
                            release.wait(5)
                    except Exception:
                        pass
                    return original_snapshot(repo)

                result_holder: dict = {}

                def run_reply():
                    result_holder["snap"] = sched1.reply(tid, allow_id)

                with mock.patch.object(p3_mod.h, "git_snapshot", side_effect=delayed_snapshot):
                    thread = threading.Thread(target=run_reply, daemon=True)
                    thread.start()
                    self.assertTrue(entered.wait(5), "未进入写回前计算阶段")
                    cancelled = sched2.cancel(tid)
                    self.assertEqual(cancelled["status"], "cancelled", cancelled)
                    # 取消返回时项目尚未被写
                    self.assertEqual((self.project / "src" / "app.py").read_text(encoding="utf-8"),
                                     "def add(a, b):\n    return a - b\n")
                    self.assertFalse((self.project / "README.md").exists())
                    release.set()
                    thread.join(10)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result_holder["snap"]["status"], "cancelled", result_holder)
                self.assertEqual((self.project / "src" / "app.py").read_text(encoding="utf-8"),
                                 "def add(a, b):\n    return a - b\n",
                                 "跨进程取消后旧进程不得继续写回项目")
                self.assertFalse((self.project / "README.md").exists())
                stale = {"id": tid, "status": "reviewing", "updated_at": 0}
                sched2._save(stale)
                disk = sched1._load_disk(tid)
                self.assertEqual(disk["status"], "cancelled", "旧进程保存不得覆盖 cancelled")
        finally:
            sched1._watch_stop.set()
            sched2._watch_stop.set()

    def test_question_answer_send_failure_preserves_question_and_marks_lost(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "ask_then_close_stdin",
                                                              "duration": 4.0}}})
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "提问后关闭接收通道",
                "acceptance": ["完成"], "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            snap = self.wait_until(client, tid, timeout=15)
            self.assertEqual(snap["status"], "waiting_question", snap)
            pid = self.last_fake_pid()
            question = snap.get("question")
            self.assertTrue(question)
            snap = client.call({"action": "reply", "task_id": tid, "answer": "B 方案"})
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "question_executor_lost", snap)
            self.assertTrue(snap.get("question_send_failed"), snap)
            self.assertEqual(snap.get("question"), question, "发送失败必须保留原问题")
            self.assertEqual(snap.get("question_answer", {}).get("answer"), "B 方案")
            self.assertEqual(snap.get("switch_trail"), [], "发送失败不得按普通中断自动切换渠道")
            self.assertEqual(len(self.fake_starts()), 1)
            self.assert_process_dead(pid)
            snap = client.call({"action": "reply", "task_id": tid, "answer": "stop_task"})
            self.assertEqual(snap["status"], "cancelled", snap)
        finally:
            client.close()

    def test_fast_failure_stream_pauses_without_polling(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {
            "behavior": "delayed_repeat_fail", "count": 32, "delay": 0.04, "duration": 4}}})
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({"action": "dispatch", "project": str(self.project),
                                "user_request": "快速连续失败", "acceptance": ["暂停"]})
            path = self.state_dir / (snap["task_id"] + ".json")
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                snap = json.loads(path.read_text())
                if snap["status"] == "blocked_needs_decision" and not self.lock_files():
                    break
                time.sleep(0.05)
            self.assertEqual((snap.get("decision") or {}).get("reason"), "repeated_failure_no_progress")
            self.assertEqual(snap["failure_history"][-1]["attempt"], 2)
            self.assert_process_dead(self.last_fake_pid())
            self.assertEqual(self.lock_files(), [])
        finally:
            client.close()

    def test_one_snapshot_cannot_prove_two_failures_even_if_spaced_apart(self) -> None:
        self._check_failure_batches(split=False)

    def test_tool_already_running_at_first_sample_is_not_a_new_attempt(self) -> None:
        self._check_failure_batches(split=True)

    def _check_failure_batches(self, split: bool) -> None:
        self.set_scenario({"providers": {"fake": {"behavior": "fail_with_changes", "between_delay": 0.11,
                                                   "wait_for_finish": split}}})
        sched = P3Scheduler(SchedulerConfig.load(self.state_dir, str(self.config_path)))
        sched._watch_stop.set()
        task = {"id": "batch", "project": str(self.project), "allowed_scope": "项目目录内",
                "status": "running", "current_provider": "fake", "current_model": "test"}
        self.assertIsNone(sched._ensure_workspace(task))
        before = sched._current_change_fingerprint(task)
        rpc = PiRpc([str(self.pi_wrapper), "--mode", "rpc", "--provider", "fake", "--model", "test"],
                    task["executor_workdir"], env=self.env)
        sched._rpcs[task["id"]] = rpc
        try:
            self.assertTrue(rpc.send({"type": "prompt", "message": "test"}))
            deadline = time.monotonic() + 3
            if split:
                while time.monotonic() < deadline:
                    if any(r.get("toolCallId") == "fc1" for r in rpc.snapshot(0)[0]):
                        break
                    time.sleep(0.01)
                sched._pump(task)
                self.assertIn("fc1", sched._runtime_of(task)["active_tools"])
                self.assertTrue(rpc.send({"type": "finish"}))
            while time.monotonic() < deadline:
                if any(r["type"] == "agent_settled" for r in rpc.snapshot(0)[0]):
                    break
                time.sleep(0.01)
            self.assertNotEqual(before, sched._current_change_fingerprint(task))
            sched._pump(task)
            self.assertEqual([f["attempt"] for f in task["failure_history"]], [1, 1])
            self.assertEqual(task["status"], "running")
        finally:
            rpc.close()

    def test_same_batch_failures_with_code_change_not_mispaused(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "providers": {"workbuddy-global": {"behavior": "fail_with_changes", "between_delay": 0.0}},
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "同批读取的两次失败",
                "acceptance": ["修复 add"], "task_type": "general", "model": "deepseek-v4.1-flash",
                "verify_command": "true",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            history = snap.get("failure_history") or []
            self.assertEqual(len(history), 2)
            self.assertEqual([item.get("attempt") for item in history], [1, 1],
                             "同一批读取无法可靠区分代码状态时不得判连续无进展")
            self.assertFalse(snap.get("decision"))
            self.assertIn("staged fix", (self.project / "src" / "app.py").read_text(encoding="utf-8"))
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
