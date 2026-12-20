#!/usr/bin/env python3
"""P5 tests: Pi-only executor, cross-host takeover via shared daemon, queued writer/restart, stats."""
from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

from test_p2_scheduler import McpClient, P2TestBase

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src" / "agent_dispatch") not in sys.path:
    sys.path.insert(0, str(ROOT / "src" / "agent_dispatch"))


class P5TestBase(P2TestBase):
    def pi_starts(self) -> list[dict]:
        return self.fake_starts()

    def make_pi_project(self, body: str = "def add(a, b):\n    return a - b\n") -> Path:
        (self.project / "src").mkdir(exist_ok=True)
        target = self.project / "src" / "app.py"
        target.write_text(body, encoding="utf-8")
        return target


class P5StatsUnitTests(unittest.TestCase):
    def test_cache_fields_missing_stay_none_and_known_when_all_samples_have_them(self) -> None:
        import stats as st

        task: dict = {}
        st.add_role_usage(task, "B1", {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15})
        role = task["stats"]["roles"]["B1"]
        self.assertEqual(role["tokens_status"], "known")
        self.assertIsNone(role["tokens"]["cacheRead"], "缺失 cacheRead 不能按 0 计")
        self.assertIsNone(role["tokens"]["cacheWrite"], "缺失 cacheWrite 不能按 0 计")
        self.assertEqual(role["cost_status"], "unknown")
        self.assertIsNone(role["cost"])

        # 之后又收到带 cache/费用 的样本：该角色已见过缺失样本，仍保持 None（不混算）
        st.add_role_usage(task, "B1", {"inputTokens": 2, "outputTokens": 1, "totalTokens": 3,
                                       "cacheReadTokens": 7, "cacheWriteTokens": 1, "cost": {"total": 0.5}})
        self.assertEqual(role["tokens"]["input"], 12)
        self.assertEqual(role["tokens"]["output"], 6)
        self.assertEqual(role["tokens"]["total"], 18)
        self.assertIsNone(role["tokens"]["cacheRead"])
        self.assertIsNone(role["tokens"]["cacheWrite"])
        # 首个样本没有费用：整角色费用未知，不把后一条 0.5 当作已知
        self.assertEqual(role["cost_status"], "unknown")
        self.assertIsNone(role["cost"])

        # 全部样本都带数值时才累计为整数/浮点
        clean: dict = {}
        st.add_role_usage(clean, "B2", {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2,
                                        "cacheReadTokens": 4, "cacheWriteTokens": 3, "cost": {"total": 0.1}})
        st.add_role_usage(clean, "B2", {"inputTokens": 2, "outputTokens": 2, "totalTokens": 4,
                                        "cacheReadTokens": 1, "cacheWriteTokens": 0, "cost": {"total": 0.2}})
        b2 = clean["stats"]["roles"]["B2"]
        self.assertEqual(b2["tokens"], {"input": 3, "output": 3, "total": 6,
                                        "cacheRead": 5, "cacheWrite": 3})
        self.assertAlmostEqual(b2["cost"], 0.3)

        # 一条助手回复没有 usage：整角色标未知，已累计的数值也不能当作已知
        st.mark_role_usage_unknown(clean, "B2")
        self.assertEqual(b2["tokens_status"], "unknown")
        self.assertIsNone(b2["tokens"])
        self.assertEqual(b2["cost_status"], "unknown")
        self.assertIsNone(b2["cost"])


class P5Tests(P5TestBase):
    def test_dsh_executor_is_rejected_without_starting_pi(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "behavior": "success",
            "write_file": "write-target.txt",
            "final_text": "SHOULD_NOT_RUN",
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
            self.assertEqual(snap["status"], "failed", snap)
            self.assertEqual(snap["executor"], "dsh")
            error = snap.get("error", "")
            self.assertIn("不支持的执行器", error)
            self.assertIn("仅支持 pi", error)
            self.assertIn("不会静默改用 pi", error)
            self.assertEqual(self.pi_starts(), [], "executor=dsh 不得启动任何 Pi 进程")
            self.assertFalse((self.project / "write-target.txt").exists())
            self.assertFalse((self.state_dir / "work").exists(), "非法执行器不得触发隔离副本拷贝")
            again = client.call({"action": "get", "task_id": snap["task_id"]})
            self.assertEqual(again["status"], "failed", again)
            self.assertEqual(self.pi_starts(), [])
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

    def test_missing_cache_fields_stay_none_not_zero(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "write_file": "write-target.txt",
            "role_usage": {
                "B1": {"input": 20, "output": 10, "totalTokens": 30,
                       "cost": {"total": 0.003}},
                "B2": {"input": 6, "output": 4, "totalTokens": 10,
                       "cacheRead": 3, "cost": {"total": 0.0005}},
            },
            "providers": {"workbuddy-global": {"behavior": "success", "final_text": "NO_CACHE_DONE"}},
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "缺失缓存字段统计", "acceptance": ["write-target.txt"],
                "task_type": "general", "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            stats = snap["stats"]
            b1 = stats["roles"]["B1"]
            self.assertEqual(b1["tokens_status"], "known")
            self.assertEqual(b1["tokens"]["input"], 20)
            self.assertEqual(b1["tokens"]["output"], 10)
            self.assertEqual(b1["tokens"]["total"], 30)
            self.assertIsNone(b1["tokens"]["cacheRead"], "缺失 cacheRead 必须保持 None，不能按 0 计")
            self.assertIsNone(b1["tokens"]["cacheWrite"], "缺失 cacheWrite 必须保持 None，不能按 0 计")
            self.assertAlmostEqual(b1["cost"], 0.003, places=6)
            b2 = stats["roles"]["B2"]
            self.assertEqual(b2["tokens_status"], "known")
            self.assertEqual(b2["tokens"]["cacheRead"], 3)
            self.assertIsNone(b2["tokens"]["cacheWrite"], "B2 只给了 cacheRead，cacheWrite 仍为 None")
            self.assertAlmostEqual(b2["cost"], 0.0005, places=6)
        finally:
            client.close()

    def test_stats_switch_missing_usage_marks_role_unknown(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "write_file": "write-target.txt",
            "role_usage": {
                "B1": {"input": 20, "output": 10, "totalTokens": 30, "cacheRead": 4, "cacheWrite": 2,
                       "cost": {"input": 0.001, "output": 0.002, "total": 0.003}},
                "B2": {"input": 6, "output": 4, "totalTokens": 10, "cacheRead": 1, "cacheWrite": 0,
                       "cost": {"total": 0.0005}},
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
            # 切换前的 Provider 回复缺少 usage：B1 整角色 Token/费用必须标为未知，
            # 不能只拿切换后那 30 token 当作已知。
            b1 = stats["roles"]["B1"]
            self.assertEqual(b1["tokens_status"], "unknown")
            self.assertIsNone(b1["tokens"])
            self.assertEqual(b1["cost_status"], "unknown")
            self.assertIsNone(b1["cost"])
            b2 = stats["roles"]["B2"]
            self.assertEqual(b2["tokens"],
                             {"input": 6, "output": 4, "total": 10, "cacheRead": 1, "cacheWrite": 0})
            self.assertAlmostEqual(b2["cost"], 0.0005, places=6)
        finally:
            client.close()

    def test_cancel_running_task_records_development_duration(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "providers": {"workbuddy-global": {"behavior": "long_tool", "duration": 4.0}},
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "取消中的任务仍记录耗时", "acceptance": ["完成"],
                "task_type": "general", "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            tid = snap["task_id"]
            deadline = time.time() + 15
            cur: dict = {}
            while time.time() < deadline:
                cur = client.call({"action": "get", "task_id": tid})
                if cur.get("progress", {}).get("classification") == "long_tool":
                    break
                time.sleep(0.1)
            else:
                self.fail(f"task never reached long_tool: {cur}")
            cancelled = client.call({"action": "cancel", "task_id": tid})
            self.assertEqual(cancelled["status"], "cancelled", cancelled)
            stats = cancelled["stats"]
            self.assertIsInstance(stats["durations"]["development_sec"], (int, float))
            self.assertIsInstance(stats["roles"]["B1"]["duration_sec"], (int, float))
            self.assertGreater(stats["durations"]["development_sec"], 0.0)
            self.assertGreater(stats["roles"]["B1"]["duration_sec"], 0.0)
            self.assertIsNotNone(stats["completed_at"])
            self.assertEqual(cancelled.get("write_lock"), None)
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
