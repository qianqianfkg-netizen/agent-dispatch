#!/usr/bin/env python3
"""P5 tests: DSH executor, cross-host takeover via shared daemon, queued writer/restart, stats."""
from __future__ import annotations

import json
import threading
import time
import unittest
from pathlib import Path

from test_p2_scheduler import McpClient, P2TestBase

ROOT = Path(__file__).resolve().parent.parent
FAKE_DSH = ROOT / "tests" / "fake_dsh.py"


class P5TestBase(P2TestBase):
    def setUp(self) -> None:
        super().setUp()
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg.update({
            "dsh_bin": str(FAKE_DSH),
            "dsh_provider": "deepseek-official",
            "dsh_models": ["deepseek-flash"],
            "dsh_default_model": "deepseek-flash",
            "dsh_profile": "headless",
            "review_provider": "workbuddy-global",
            "review_model": "deepseek-v4.1-flash",
        })
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")
        self.dsh_log = self.fake_state / "dsh.log"
        self.env["FAKE_DSH_SCENARIO"] = str(self.fake_scenario)
        self.env["FAKE_DSH_LOG"] = str(self.dsh_log)

    def dsh_entries(self) -> list[dict]:
        if not self.dsh_log.exists():
            return []
        return [json.loads(line) for line in self.dsh_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def pi_starts(self) -> list[dict]:
        return self.fake_starts()

    def make_pi_project(self, body: str = "def add(a, b):\n    return a - b\n") -> Path:
        (self.project / "src").mkdir(exist_ok=True)
        target = self.project / "src" / "app.py"
        target.write_text(body, encoding="utf-8")
        return target


class P5Tests(P5TestBase):
    def test_dsh_executor_write_review_and_stats(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "behavior": "success",
            "write_files": {"src/app.py": "def add(a, b):\n    return a + b  # dsh fixed\n"},
            "final_text": "DSH_FIXED",
            "usage": {"inputTokens": 11, "outputTokens": 7, "totalTokens": 18},
            "role_usage": {"B2": {"input": 5, "output": 3, "totalTokens": 8, "cost": {"total": 0.002}}},
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "用 DSH 修复 add", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "general", "executor": "dsh", "model": "deepseek-flash",
                "verify_command": "true",
            })
            self.assertEqual(snap["executor"], "dsh", snap)
            snap = self.wait_until(client, snap["task_id"], timeout=20)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["result"], "DSH_FIXED")
            self.assertEqual(snap["executor"], "dsh")
            self.assertEqual(snap["actual_provider"], "deepseek-official")
            self.assertEqual(snap["actual_model"], "deepseek-flash")
            self.assertTrue(str(snap.get("session_id") or "").startswith("fake-dsh-"))
            self.assertIn("dsh fixed", (self.project / "src" / "app.py").read_text(encoding="utf-8"))
            starts = self.dsh_entries()
            self.assertEqual(len(starts), 1)
            entry = starts[0]
            self.assertEqual(entry["profile"], "headless")
            self.assertEqual(entry["permission_mode"], "workspace-write")
            self.assertEqual(entry["approval_policy"], "never")
            self.assertIn("--json", entry["argv"])
            self.assertIn("-", entry["argv"])
            self.assertIn("provider: deepseek-official", entry["patch"])
            self.assertIn("model: deepseek-flash", entry["patch"])
            pi_starts = [s for s in self.pi_starts() if s["argv"][0] == "--mode"]
            self.assertEqual([s for s in pi_starts if "--tools" not in s["argv"]], [],
                             "executor=dsh 不得静默改用 Pi 作为 B1")
            self.assertEqual(len([s for s in pi_starts if "--tools" in s["argv"]]), 1,
                             "B2 独立审查仍走只读 Pi 会话")
            stats = snap["stats"]
            self.assertIsNotNone(stats["accepted_at"])
            self.assertIsNotNone(stats["actual_started_at"])
            self.assertIsNotNone(stats["completed_at"])
            for key in ("accept_to_start_sec", "model_wait_sec", "development_sec", "review_sec", "total_sec"):
                self.assertIsInstance(stats["durations"][key], (int, float), f"{key} 应记录耗时")
            self.assertEqual(stats["roles"]["A"]["tokens"], None)
            self.assertEqual(stats["roles"]["A"]["cost"], None)
            self.assertEqual(stats["roles"]["A"]["tokens_status"], "unknown")
            self.assertEqual(stats["roles"]["B1"]["tokens"],
                             {"input": 11, "output": 7, "total": 18, "cacheRead": 0, "cacheWrite": 0})
            self.assertEqual(stats["roles"]["B1"]["tokens_status"], "known")
            self.assertIsNone(stats["roles"]["B1"]["cost"])
            self.assertEqual(stats["roles"]["B1"]["cost_status"], "unknown")
            self.assertEqual(stats["roles"]["B2"]["tokens"],
                             {"input": 5, "output": 3, "total": 8, "cacheRead": 0, "cacheWrite": 0})
            self.assertEqual(stats["roles"]["B2"]["cost"], 0.002)
            self.assertEqual(stats["roles"]["B2"]["cost_status"], "known")
        finally:
            client.close()

    def test_dsh_rework_resumes_same_session_without_pi_fallback(self) -> None:
        self.seed_hub("both_available")
        self.make_pi_project()
        self.set_scenario({
            "behavior": "success",
            "write_files": {"src/app.py": "def add(a, b):\n    return a + b  # dsh fixed v1\n"},
            "final_text": "DSH_B1",
            "rework_write_files": {"src/edge.py": "def add_edge():\n    return True\n"},
            "rework_final_text": "DSH_REWORK",
            "p3_reviews": [
                {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 需要补充边界"},
                {"text": "REVIEW_VERDICT: PASS"},
            ],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "DSH 修复并返工", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "general", "executor": "dsh", "model": "deepseek-flash",
                "verify_command": "true",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=20)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["rework_rounds"], 1)
            self.assertEqual(snap["review_verdict"], "PASS")
            self.assertTrue((self.project / "src" / "edge.py").exists())
            invocations = self.dsh_entries()
            self.assertEqual(len(invocations), 2)
            first_sid = invocations[0].get("session_resume")
            self.assertIsNone(first_sid)
            self.assertEqual(invocations[1]["session_resume"], snap["session_id"],
                             "返工必须用 --session-id 续接同一 DSH 会话")
            self.assertTrue(all(e["approval_policy"] == "never" for e in invocations))
            pi_b1 = [s for s in self.pi_starts() if s["argv"][0] == "--mode" and "--tools" not in s["argv"]]
            self.assertEqual(pi_b1, [], "返工不得改用 Pi")
            b2 = [s for s in self.pi_starts() if s["argv"][0] == "--mode" and "--tools" in s["argv"]]
            self.assertEqual(len(b2), 2)
        finally:
            client.close()

    def test_dsh_unsupported_model_and_options_explicit_no_silent_fallback(self) -> None:
        self.seed_hub("both_available")
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            unsupported = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "不支持的模型", "acceptance": ["x"],
                "task_type": "general", "executor": "dsh", "model": "deepseek-v4.1-flash",
            })
            self.assertEqual(unsupported["status"], "failed", unsupported)
            error = unsupported.get("error", "")
            self.assertIn("DSH 不支持模型", error)
            self.assertIn("不会静默改用 Pi", error)
            bad_provider = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "不支持的 provider", "acceptance": ["x"],
                "task_type": "general", "executor": "dsh", "model": "deepseek-flash",
                "provider": "workbuddy",
            })
            self.assertEqual(bad_provider["status"], "failed", bad_provider)
            self.assertIn("不支持 provider", bad_provider.get("error", ""))
            bad_order = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "不支持的顺序选项", "acceptance": ["x"],
                "task_type": "general", "executor": "dsh", "model": "deepseek-flash",
                "provider_order": ["deepseek-official"],
            })
            self.assertEqual(bad_order["status"], "failed", bad_order)
            self.assertIn("provider_order", bad_order.get("error", ""))
            # bugfix 需要 Pi 的 --skill 选项，DSH 必须明确拒绝而不是静默换 Pi
            skill_case = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "bugfix with skill", "acceptance": ["x"],
                "task_type": "bugfix", "executor": "dsh", "model": "deepseek-flash",
            })
            self.assertEqual(skill_case["status"], "failed", skill_case)
            self.assertIn("不支持 Pi 扩展参数", skill_case.get("error", ""))
            self.assertEqual(self.dsh_entries(), [], "不支持选项不得启动 DSH")
            self.assertEqual(self.pi_starts(), [], "不支持选项不得静默改用 Pi")
        finally:
            client.close()

    def test_dsh_question_and_approval_are_explicitly_unsupported(self) -> None:
        self.seed_hub("both_available")
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            self.set_scenario({"behavior": "question", "sleep": 5.0})
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "需要交互提问", "acceptance": ["x"],
                "task_type": "general", "executor": "dsh", "model": "deepseek-flash",
                "verify_command": "true",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "failed", snap)
            self.assertIn("不支持交互提问", snap.get("error", ""))
            self.assertEqual(snap.get("switch_trail"), [])
            self.assertEqual(len(self.dsh_entries()), 1, "不得改用 Pi/其他模型重试")
            self.assertEqual([s for s in self.pi_starts() if "--tools" not in s["argv"]], [])

            self.set_scenario({"behavior": "approval_error", "sleep": 5.0})
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "需要实时审批", "acceptance": ["x"],
                "task_type": "general", "executor": "dsh", "model": "deepseek-flash",
                "verify_command": "true",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "failed", snap)
            self.assertIn("不支持实时审批", snap.get("error", ""))
            self.assertEqual(len(self.dsh_entries()), 2)
            self.assertEqual([s for s in self.pi_starts() if "--tools" not in s["argv"]], [])

            self.set_scenario({"behavior": "no_final"})
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "异常退出", "acceptance": ["x"],
                "task_type": "general", "executor": "dsh", "model": "deepseek-flash",
                "verify_command": "true",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "failed", snap)
            self.assertIn("DSH", snap.get("error", ""))
        finally:
            client.close()

    def test_cross_host_takeover_answers_question_single_executor(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "ask_question"}}})
        client_a = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client_a.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "需要跨宿主接管的问题", "acceptance": ["回答后完成"],
                "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            snap = self.wait_until(client_a, tid, timeout=15)
            self.assertEqual(snap["status"], "waiting_question", snap)
            self.assertIn("产品选择", (snap.get("question") or {}).get("title", ""))
            session_before = snap["session_id"]
        finally:
            client_a.close()
        # 原 MCP 进程退出后，共享调度器仍持有原 B 会话；另一个宿主按任务号接管回答
        client_b = McpClient(self.env, self.state_dir, self.config_path)
        try:
            got = client_b.call({"action": "get", "task_id": tid})
            self.assertEqual(got["status"], "waiting_question", got)
            self.assertEqual(got.get("user_request"), "需要跨宿主接管的问题")
            self.assertEqual(got.get("session_id"), session_before)
            self.assertTrue(got.get("question"))
            snap = client_b.call({"action": "reply", "task_id": tid, "answer": "B 方案"})
            snap = self.wait_until(client_b, tid, timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["result"], "ANSWER:B 方案")
            self.assertEqual(snap["session_id"], session_before)
            self.assertEqual(len(self.fake_starts()), 1, "跨宿主接管不得再启动一个 B")
            self.assertEqual(len(self.fake_prompts()), 1, "接管回答不得重发原任务 prompt")
            self.assertEqual(snap.get("question_answer", {}).get("answer"), "B 方案")
        finally:
            client_b.close()

    def test_concurrent_takeover_replies_deliver_only_one_answer(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "ask_question"}},
                           "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}]})
        client_a = McpClient(self.env, self.state_dir, self.config_path)
        client_b = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client_a.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "并发接管回答", "acceptance": ["完成"],
                "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            snap = self.wait_until(client_a, tid, timeout=15)
            self.assertEqual(snap["status"], "waiting_question", snap)
            results: list[dict] = []
            lock = threading.Lock()

            def do_reply(client: McpClient, answer: str) -> None:
                res = client.call({"action": "reply", "task_id": tid, "answer": answer})
                with lock:
                    results.append(res)

            t1 = threading.Thread(target=do_reply, args=(client_a, "A 方案"))
            t2 = threading.Thread(target=do_reply, args=(client_b, "B 方案"))
            t1.start(); t2.start(); t1.join(15); t2.join(15)
            self.assertFalse(t1.is_alive() or t2.is_alive())
            snap = self.wait_until(client_a, tid, timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertIn(snap["result"], ("ANSWER:A 方案", "ANSWER:B 方案"))
            self.assertEqual(len(self.fake_starts()), 1)
            self.assertEqual(len(self.fake_prompts()), 1)
        finally:
            client_a.close()
            client_b.close()

    def test_queued_second_writer_survives_mcp_restart_and_reports_progress(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "ask_question"}}})
        client_a = McpClient(self.env, self.state_dir, self.config_path)
        try:
            first = client_a.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "持锁任务", "acceptance": ["x"],
                "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            first = self.wait_until(client_a, first["task_id"], timeout=15)
            self.assertEqual(first["status"], "waiting_question", first)
            second = client_a.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "排队写任务", "acceptance": ["y"],
                "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            self.assertEqual(second["status"], "blocked_needs_decision", second)
            self.assertEqual(second["decision"]["reason"], "repo_locked")
            self.assertEqual(second["progress"]["classification"], "queued")
            first_id, second_id = first["task_id"], second["task_id"]
            self.assertEqual(len(self.fake_starts()), 1)
        finally:
            client_a.close()
        # 原宿主 MCP 退出/重启后，另一个进程按任务号可查排队进度
        client_b = McpClient(self.env, self.state_dir, self.config_path)
        try:
            q = client_b.call({"action": "get", "task_id": second_id})
            self.assertEqual(q["status"], "blocked_needs_decision", q)
            self.assertEqual(q["decision"]["reason"], "repo_locked")
            self.assertEqual(q["progress"]["classification"], "queued")
            running = client_b.call({"action": "get", "task_id": first_id})
            self.assertEqual(running["status"], "waiting_question", running)
            self.assertEqual(len(self.fake_starts()), 1, "同一仓库同一时间只能有一个写入者")
            client_b.call({"action": "cancel", "task_id": first_id})
            client_b.call({"action": "cancel", "task_id": second_id})
        finally:
            client_b.close()

    def test_stats_unknown_are_none_not_zero_without_usage(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "write_file": "write-target.txt",
            "providers": {"workbuddy-global": {"behavior": "success", "final_text": "NO_USAGE_DONE"}},
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "无用量数据", "acceptance": ["完成"],
                "task_type": "general", "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            stats = snap["stats"]
            for role in ("A", "B1", "B2"):
                self.assertIsNone(stats["roles"][role]["tokens"], role)
                self.assertIsNone(stats["roles"][role]["cost"], role)
                self.assertEqual(stats["roles"][role]["tokens_status"], "unknown")
                self.assertEqual(stats["roles"][role]["cost_status"], "unknown")
            self.assertIsInstance(stats["durations"]["total_sec"], (int, float))
            self.assertIsInstance(stats["durations"]["development_sec"], (int, float))
            self.assertIsInstance(stats["durations"]["review_sec"], (int, float))
        finally:
            client.close()

    def test_stats_switch_and_pi_usage_cost(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "write_file": "write-target.txt",
            "role_usage": {
                "B1": {"input": 20, "output": 10, "totalTokens": 30,
                       "cost": {"input": 0.001, "output": 0.002, "total": 0.003}},
                "B2": {"input": 6, "output": 4, "totalTokens": 10, "cost": {"total": 0.0005}},
            },
            "providers": {
                "workbuddy-global": {"behavior": "write_then_fail"},
                "workbuddy": {"behavior": "success", "final_text": "SWITCHED_DONE"},
            },
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "切换并统计", "acceptance": ["write-target.txt"],
                "task_type": "general", "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(len(snap["switch_trail"]), 1)
            stats = snap["stats"]
            self.assertEqual(len(stats["switches"]), 1)
            self.assertIsInstance(stats["durations"]["switch_sec"], (int, float))
            self.assertEqual(stats["roles"]["B1"]["tokens"],
                             {"input": 20, "output": 10, "total": 30, "cacheRead": 0, "cacheWrite": 0})
            self.assertAlmostEqual(stats["roles"]["B1"]["cost"], 0.003, places=6)
            self.assertEqual(stats["roles"]["B2"]["tokens"],
                             {"input": 6, "output": 4, "total": 10, "cacheRead": 0, "cacheWrite": 0})
            self.assertAlmostEqual(stats["roles"]["B2"]["cost"], 0.0005, places=6)
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
