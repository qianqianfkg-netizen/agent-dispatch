#!/usr/bin/env python3
"""P5 tests: Pi-only executor, cross-host takeover via shared daemon, queued writer/restart, stats."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

from test_p2_scheduler import MCP_SERVER, PY, McpClient, P2TestBase

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src" / "agent_dispatch") not in sys.path:
    sys.path.insert(0, str(ROOT / "src" / "agent_dispatch"))


class P5TestBase(P2TestBase):
    def setUp(self) -> None:
        super().setUp()
        # 默认短空闲退出，避免测试遗留 daemon 进程；需要长空闲的用例会自行覆盖
        self.env["AGENT_DISPATCH_DAEMON_IDLE_SEC"] = "0.5"

    def pi_starts(self) -> list[dict]:
        return self.fake_starts()

    def make_pi_project(self, body: str = "def add(a, b):\n    return a - b\n") -> Path:
        (self.project / "src").mkdir(exist_ok=True)
        target = self.project / "src" / "app.py"
        target.write_text(body, encoding="utf-8")
        return target

    def daemon_ping(self, timeout: float = 0.5) -> dict | None:
        import daemon as daemon_mod
        import mcp_server as mcp_mod

        sock = daemon_mod.daemon_socket_path(self.state_dir)
        return mcp_mod._ping_response(sock, timeout)

    def shutdown_daemon(self) -> None:
        import daemon as daemon_mod
        import mcp_server as mcp_mod

        sock = daemon_mod.daemon_socket_path(self.state_dir)
        try:
            mcp_mod._send_daemon_request(sock, "__shutdown_if_idle", {}, 2.0)
        except Exception:
            return
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if self.daemon_ping(0.2) is None:
                return
            time.sleep(0.05)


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
            taken = client_b.call({"action": "takeover", "task_id": tid})
            self.assertNotEqual(taken.get("controller"), got.get("controller"))
            self.assertEqual(len(taken.get("controller_history") or []), 2)
            self.assertEqual(len(self.fake_starts()), 1, "takeover 不得启动新的 Pi")
            self.assertEqual(len(self.fake_prompts()), 1, "takeover 不得重发原 prompt")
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
                "controller": "shared-concurrent-controller",
            })
            tid = snap["task_id"]
            snap = self.wait_until(client_a, tid, timeout=15)
            self.assertEqual(snap["status"], "waiting_question", snap)
            results: list[dict] = []
            lock = threading.Lock()

            def do_reply(client: McpClient, answer: str) -> None:
                res = client.call({"action": "reply", "task_id": tid, "answer": answer,
                                   "controller": "shared-concurrent-controller"})
                with lock:
                    results.append(res)

            t1 = threading.Thread(target=do_reply, args=(client_a, "A 方案"))
            t2 = threading.Thread(target=do_reply, args=(client_b, "B 方案"))
            t1.start(); t2.start(); t1.join(15); t2.join(15)
            self.assertFalse(t1.is_alive() or t2.is_alive())
            accepted = [r for r in results if not r.get("rejected") and not r.get("error")]
            rejected = [r for r in results if r.get("rejected")]
            self.assertEqual(len(accepted), 1, f"并发回答必须恰有 1 个成功: {results}")
            self.assertEqual(len(rejected), 1, f"后到回答必须明确被拒绝: {results}")
            self.assertIn("不可回答", rejected[0].get("error", ""))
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
            self.assertTrue(second.get("queued_at"))
            self.assertTrue(second.get("queued_lock_root"))
            raw_second = json.loads((self.state_dir / f"{second['task_id']}.json").read_text(encoding="utf-8"))
            self.assertIsInstance(raw_second.get("queued_args"), dict, "排队态必须持久化原始派活参数")
            self.assertFalse((self.state_dir / "work" / second["task_id"]).exists(),
                             "获锁前不得提前复制隔离副本与基线")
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
            # 非当前控制方直接取消被拒绝；先取消排队任务再接管取消持锁任务
            refused = client_b.call({"action": "cancel", "task_id": first_id})
            self.assertTrue(refused.get("rejected"), refused)
            self.assertIn("任务控制权归属于", refused.get("error", ""))
            client_b.call({"action": "takeover", "task_id": second_id})
            cancelled_second = client_b.call({"action": "cancel", "task_id": second_id})
            self.assertEqual(cancelled_second["status"], "cancelled", cancelled_second)
            client_b.call({"action": "takeover", "task_id": first_id})
            cancelled_first = client_b.call({"action": "cancel", "task_id": first_id})
            self.assertEqual(cancelled_first["status"], "cancelled", cancelled_first)
        finally:
            client_b.close()


    def test_single_controller_takeover_rejects_other_host(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "ask_question"}},
                           "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}]})
        client_a = McpClient(self.env, self.state_dir, self.config_path)
        client_b = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client_a.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "单控制方接管", "acceptance": ["回答后完成"],
                "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            snap = self.wait_until(client_a, tid, timeout=15)
            self.assertEqual(snap["status"], "waiting_question", snap)
            controller_a = snap.get("controller")
            self.assertTrue(controller_a)
            self.assertEqual(len(snap.get("controller_history") or []), 1)
            # 非当前控制方直接 reply / cancel 必须明确拒绝
            for action, extra in (("reply", {"answer": "B 方案"}), ("cancel", {})):
                refused = client_b.call({"action": action, "task_id": tid, **extra})
                self.assertTrue(refused.get("rejected"), refused)
                self.assertIn("任务控制权归属于", refused.get("error", ""))
                self.assertIn("takeover", refused.get("error", ""))
            still = client_a.call({"action": "get", "task_id": tid})
            self.assertEqual(still["status"], "waiting_question", still)
            self.assertEqual(len(self.fake_starts()), 1, "拒绝期间不得启动/重启执行器")
            # 显式 takeover：切换 controller、不重发 prompt、不另起 Pi
            taken = client_b.call({"action": "takeover", "task_id": tid})
            self.assertNotEqual(taken.get("controller"), controller_a)
            controller_b = taken.get("controller")
            self.assertEqual(len(taken.get("controller_history") or []), 2)
            self.assertEqual(taken["controller_history"][-1].get("action"), "takeover")
            self.assertEqual(taken["status"], "waiting_question", taken)
            self.assertEqual(len(self.fake_starts()), 1)
            self.assertEqual(len(self.fake_prompts()), 1)
            answered = client_b.call({"action": "reply", "task_id": tid, "answer": "B 方案"})
            self.assertFalse(answered.get("rejected"), answered)
            snap = self.wait_until(client_b, tid, timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["result"], "ANSWER:B 方案")
            self.assertEqual(snap.get("controller"), controller_b)
            self.assertEqual(len(self.fake_starts()), 1, "接管后回答不得再启动一个 B1")
            self.assertEqual(len(self.fake_prompts()), 1, "接管不得重发原任务 prompt")
            # 接管后原宿主 A 再 cancel / reply 必须被明确拒绝
            for action, extra in (("cancel", {}), ("reply", {"answer": "A 方案"})):
                refused = client_a.call({"action": action, "task_id": tid, **extra})
                self.assertTrue(refused.get("rejected"), refused)
                self.assertIn("任务控制权归属于", refused.get("error", ""))
                self.assertIn(str(controller_b), refused.get("error", ""))
            final = client_b.call({"action": "get", "task_id": tid})
            self.assertEqual(final["status"], "completed", final)
            self.assertEqual(len(self.fake_starts()), 1)
        finally:
            client_a.close()
            client_b.close()


    def test_reply_and_cancel_accept_explicit_takeover_flag(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({"providers": {"workbuddy-global": {"behavior": "ask_question"}},
                           "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}]})
        client_a = McpClient(self.env, self.state_dir, self.config_path)
        client_b = McpClient(self.env, self.state_dir, self.config_path)
        try:
            first = client_a.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "takeover flag 回答", "acceptance": ["完成"],
                "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            first_id = first["task_id"]
            first = self.wait_until(client_a, first_id, timeout=15)
            self.assertEqual(first["status"], "waiting_question", first)
            answered = client_b.call({"action": "reply", "task_id": first_id,
                                      "answer": "B 方案", "takeover": True})
            self.assertFalse(answered.get("rejected"), answered)
            self.assertNotEqual(answered.get("controller"), first.get("controller"))
            self.assertEqual(answered["controller_history"][-1].get("action"), "takeover_reply")
            snap = self.wait_until(client_b, first_id, timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["result"], "ANSWER:B 方案")
            self.assertEqual(len(self.fake_starts()), 1)
            self.assertEqual(len(self.fake_prompts()), 1)
            second = client_a.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "takeover flag 取消", "acceptance": ["取消"],
                "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            second_id = second["task_id"]
            second = self.wait_until(client_a, second_id, timeout=15)
            self.assertEqual(second["status"], "waiting_question", second)
            cancelled = client_b.call({"action": "cancel", "task_id": second_id, "takeover": True})
            self.assertEqual(cancelled["status"], "cancelled", cancelled)
            self.assertEqual(cancelled["controller_history"][-1].get("action"), "takeover_cancel")
            self.assertEqual(len(self.fake_starts()), 2)
        finally:
            client_a.close()
            client_b.close()

    def test_queued_writer_auto_dequeues_after_holder_completes_with_latest_repo(self) -> None:
        self.env["AGENT_DISPATCH_DAEMON_IDLE_SEC"] = "30"
        self.seed_hub("both_available")
        self.set_scenario({
            "p3_b1_steps": [
                {"sleep": 0.8, "write_files": {"t1.txt": "from-t1\n"}, "final_text": "T1_DONE"},
                {"write_files": {"t2.txt": "from-t2\n"}, "final_text": "T2_DONE"},
            ],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client_a = McpClient(self.env, self.state_dir, self.config_path)
        try:
            first = client_a.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "持锁写任务 T1", "acceptance": ["生成 t1.txt"],
                "task_type": "general", "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            self.assertEqual(first["status"], "running", first)
            second = client_a.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "排队写任务 T2", "acceptance": ["生成 t2.txt"],
                "task_type": "general", "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            first_id, second_id = first["task_id"], second["task_id"]
            self.assertEqual(second["status"], "blocked_needs_decision", second)
            self.assertEqual(second["decision"]["reason"], "repo_locked")
            self.assertEqual(second["progress"]["classification"], "queued")
            self.assertTrue(second.get("queued_at"))
            self.assertTrue(second.get("queued_lock_root"))
            raw_second = json.loads((self.state_dir / f"{second_id}.json").read_text(encoding="utf-8"))
            self.assertIsInstance(raw_second.get("queued_args"), dict)
            self.assertFalse((self.state_dir / "work" / second_id).exists(),
                             "排队期间不得提前复制 T2 隔离副本/基线")
            self.assertEqual(len(self.fake_starts()), 1, "T1 持锁时不得启动第二个 Pi")
        finally:
            client_a.close()
        # 派发方离线、不调用 wait/get：后台 watcher 必须推进 T1 结算、释放锁并自动出队 T2
        deadline = time.time() + 25
        first_raw: dict = {}
        second_raw: dict = {}
        while time.time() < deadline:
            try:
                first_raw = json.loads((self.state_dir / f"{first_id}.json").read_text(encoding="utf-8"))
                second_raw = json.loads((self.state_dir / f"{second_id}.json").read_text(encoding="utf-8"))
            except Exception:
                time.sleep(0.1)
                continue
            if first_raw.get("status") == "completed" and second_raw.get("status") == "completed":
                break
            time.sleep(0.1)
        else:
            self.fail(f"排队任务未自动出队完成: T1={first_raw.get('status')} T2={second_raw.get('status')}")
        self.assertEqual((self.project / "t1.txt").read_text(encoding="utf-8"), "from-t1\n")
        self.assertEqual((self.project / "t2.txt").read_text(encoding="utf-8"), "from-t2\n")
        # T2 必须基于 T1 落盘后的最新仓库建立基线，不把 T1 的 t1.txt 算进 T2 改动
        self.assertEqual(second_raw.get("changes", {}).get("added"), ["t2.txt"], second_raw.get("changes"))
        self.assertNotIn("t1.txt", second_raw.get("changes", {}).get("files") or [])
        self.assertTrue(second_raw.get("dequeued_at"))
        starts = self.fake_starts()
        self.assertEqual(len(starts), 4, f"T1/T2 各 B1+审查: {starts}")
        prompts = self.fake_prompts()
        self.assertEqual(len(prompts), 4, f"T1/T2 各 B1+审查 prompt: {prompts}")
        self.assertNotEqual(prompts[0].get("session"), prompts[2].get("session"), "T2 必须是新的 B1 会话")
        client_b = McpClient(self.env, self.state_dir, self.config_path)
        try:
            q1 = client_b.call({"action": "get", "task_id": first_id})
            q2 = client_b.call({"action": "get", "task_id": second_id})
            self.assertEqual(q1["status"], "completed", q1)
            self.assertEqual(q2["status"], "completed", q2)
            self.assertEqual(q2.get("controller"), second_raw.get("controller"))
        finally:
            client_b.close()
            self.shutdown_daemon()


    def test_queued_writer_auto_dequeues_after_holder_cancel(self) -> None:
        self.env["AGENT_DISPATCH_DAEMON_IDLE_SEC"] = "30"
        self.seed_hub("both_available")
        self.set_scenario({
            "providers": {
                "workbuddy-global": {"behavior": "ask_question"},
                "workbuddy": {"behavior": "success", "final_text": "T2_DONE", "write_file": "t2.txt"},
            },
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client_a = McpClient(self.env, self.state_dir, self.config_path)
        try:
            first = client_a.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "持锁等待回答 T1", "acceptance": ["等待回答"],
                "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            first_id = first["task_id"]
            first = self.wait_until(client_a, first_id, timeout=15)
            self.assertEqual(first["status"], "waiting_question", first)
            second = client_a.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "取消后出队 T2", "acceptance": ["生成 t2.txt"],
                "task_type": "general", "model": "deepseek-v4.1-flash",
                "provider": "workbuddy", "verify_command": "true",
            })
            second_id = second["task_id"]
            self.assertEqual(second["status"], "blocked_needs_decision", second)
            self.assertEqual(second["decision"]["reason"], "repo_locked")
            self.assertEqual(second["progress"]["classification"], "queued")
            self.assertFalse((self.state_dir / "work" / second_id).exists())
            self.assertEqual(len(self.fake_starts()), 1)
            cancelled = client_a.call({"action": "cancel", "task_id": first_id})
            self.assertEqual(cancelled["status"], "cancelled", cancelled)
        finally:
            client_a.close()
        deadline = time.time() + 20
        second_raw: dict = {}
        while time.time() < deadline:
            try:
                second_raw = json.loads((self.state_dir / f"{second_id}.json").read_text(encoding="utf-8"))
            except Exception:
                second_raw = {}
            if second_raw.get("status") == "completed":
                break
            time.sleep(0.1)
        else:
            self.fail(f"取消持锁任务后排队任务未自动出队完成: {second_raw.get('status')}")
        self.assertEqual((self.project / "t2.txt").read_text(encoding="utf-8").splitlines(), ["write"])
        self.assertEqual(second_raw.get("changes", {}).get("added"), ["t2.txt"], second_raw.get("changes"))
        starts = self.fake_starts()
        self.assertEqual(len(starts), 3, f"T1 已取消（仅 B1）+ T2 B1+审查: {starts}")
        self.shutdown_daemon()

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

    def test_daemon_auto_reconnects_after_idle_exit(self) -> None:
        self.env["AGENT_DISPATCH_DAEMON_IDLE_SEC"] = "0.3"
        self.seed_hub("both_available")
        self.set_scenario({
            "providers": {"workbuddy-global": {"behavior": "ask_question"}},
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "空闲退出前的提问任务", "acceptance": ["回答后完成"],
                "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            snap = self.wait_until(client, tid, timeout=15)
            self.assertEqual(snap["status"], "waiting_question", snap)
            first = self.daemon_ping()
            self.assertTrue(first and first.get("ok"), first)
            self.assertEqual(first.get("config_fingerprint") is not None, True, first)
            pid_before = first["pid"]
            cancelled = client.call({"action": "cancel", "task_id": tid})
            self.assertEqual(cancelled["status"], "cancelled", cancelled)
            # 无存活 Pi 进程后，daemon 应在短 idle 超时后自行退出
            # 注意：用 socket 文件是否存在判断，不要用 ping 轮询（ping 会刷新 last_activity）
            import daemon as daemon_mod

            sock = daemon_mod.daemon_socket_path(self.state_dir)
            deadline = time.time() + 10
            while time.time() < deadline:
                if not sock.exists():
                    break
                time.sleep(0.05)
            else:
                self.fail("daemon 未在 AGENT_DISPATCH_DAEMON_IDLE_SEC 超时后退出")
            self.assertIsNone(self.daemon_ping(0.2), "daemon socket 应已随进程退出而不可连接")
            # 1) get 自动重新拉起 daemon 并返回原任务状态
            got = client.call({"action": "get", "task_id": tid})
            self.assertEqual(got["status"], "cancelled", got)
            second = self.daemon_ping()
            self.assertTrue(second and second.get("ok"), second)
            self.assertNotEqual(second["pid"], pid_before, "应由新拉起的 daemon 进程提供服务")
            # 2) dispatch 也自动重连并完成新任务
            self.set_scenario({
                "write_file": "write-target.txt",
                "providers": {"workbuddy-global": {"behavior": "success", "final_text": "RECONNECTED"}},
                "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
            })
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "重连后新建任务", "acceptance": ["write-target.txt"],
                "task_type": "general", "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["result"], "RECONNECTED")
            self.assertTrue((self.project / "write-target.txt").exists())
        finally:
            client.close()

    def test_daemon_idle_check_counts_in_flight_and_drive_workers(self) -> None:
        import daemon as daemon_mod

        server = daemon_mod.DaemonServer(self.tmp / "idle-state", str(self.config_path))
        try:
            server.idle_timeout = 0.2
            server.last_activity = time.time() - 1.0
            with server.scheduler._registry_lock:
                server.scheduler._in_flight["queued-task"] = 1
            self.assertTrue(server._has_live_rpc())
            self.assertFalse(server._is_idle(), "存在 _in_flight 时不得判定空闲")
            self.assertFalse(server._shutdown_if_idle(), "存在 _in_flight 时不得触发空闲退出")
            self.assertFalse(server.stop_event.is_set())
            with server.scheduler._registry_lock:
                server.scheduler._in_flight.clear()
                server.scheduler._drive_workers.add("review-task")
            self.assertTrue(server._has_live_rpc())
            self.assertFalse(server._is_idle(), "存在 _drive_workers 时不得判定空闲")
            self.assertFalse(server._shutdown_if_idle(), "存在 _drive_workers 时不得触发空闲退出")
            self.assertFalse(server.stop_event.is_set())
            with server.scheduler._registry_lock:
                server.scheduler._drive_workers.clear()
            self.assertTrue(server._is_idle(), "无 RPC/in_flight/drive_workers 时应可空闲退出")
            self.assertTrue(server._shutdown_if_idle())
            self.assertTrue(server.stop_event.is_set())
        finally:
            server.scheduler._watch_stop.set()

    def test_queued_seq_sort_keeps_nanosecond_precision(self) -> None:
        import p3_scheduler as p3_mod
        from scheduler import SchedulerConfig

        state = self.tmp / "queued-seq-state"
        state.mkdir()
        sched = p3_mod.P3Scheduler(SchedulerConfig.load(state, str(self.config_path)))
        sched._watch_stop.set()
        sched._prepare_task = lambda task, args: None
        root = str(self.project.resolve())
        base = 1_700_000_000_000_000_000
        seq_early = base + 1
        seq_late = base + 2
        self.assertEqual(float(seq_early), float(seq_late),
                         "测试前提：两个纳秒序列号在 float64 下不可区分")
        for tid, seq in (("task-late", seq_late), ("task-early", seq_early)):
            (state / f"{tid}.json").write_text(json.dumps({
                "id": tid, "project": str(self.project),
                "status": "blocked_needs_decision",
                "decision": {"reason": "repo_locked"},
                "queued_at": 1700000000.123456,
                "queued_seq": seq,
                "queued_lock_root": root,
                "queued_args": {"project": str(self.project)},
                "created_at": 1700000000.0,
            }, ensure_ascii=False), encoding="utf-8")
        claimed = sched._claim_next_queued(root)
        self.assertIsNotNone(claimed)
        task, _ = claimed
        self.assertEqual(task["id"], "task-early", "queued_seq 必须按整数纳秒排序，不丢精度")
        sched._release_write_lock(task)

    def test_host_a_exit_does_not_stop_shared_daemon_for_host_b(self) -> None:
        self.env["AGENT_DISPATCH_DAEMON_IDLE_SEC"] = "30"
        self.seed_hub("both_available")
        self.set_scenario({
            "providers": {"workbuddy-global": {"behavior": "ask_question"}},
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client_a = McpClient(self.env, self.state_dir, self.config_path)
        client_b = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client_a.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "宿主 A 退出后的接管任务", "acceptance": ["回答后完成"],
                "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            snap = self.wait_until(client_a, tid, timeout=15)
            self.assertEqual(snap["status"], "waiting_question", snap)
            session_before = snap["session_id"]
            ping_before = self.daemon_ping()
            self.assertTrue(ping_before and ping_before.get("ok"), ping_before)
            pid_before = ping_before["pid"]
            client_a.close()
            client_a = None  # type: ignore[assignment]
            # 宿主 A 退出后共享 daemon 必须继续存活，宿主 B 仍能查询和操作
            ping_after = self.daemon_ping()
            self.assertTrue(ping_after and ping_after.get("ok"), "宿主 A 退出不得关闭共享 daemon")
            self.assertEqual(ping_after["pid"], pid_before, "共享 daemon 不应被重启替代")
            got = client_b.call({"action": "get", "task_id": tid})
            self.assertEqual(got["status"], "waiting_question", got)
            self.assertEqual(got["session_id"], session_before)
            client_b.call({"action": "takeover", "task_id": tid})
            snap = client_b.call({"action": "reply", "task_id": tid, "answer": "B 方案"})
            snap = self.wait_until(client_b, tid, timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["result"], "ANSWER:B 方案")
            self.assertEqual(len(self.fake_starts()), 1, "宿主 B 接管不得重复启动执行器")
            self.assertEqual(len(self.fake_prompts()), 1, "宿主 B 接管不得重发原任务 prompt")
        finally:
            if client_a is not None:
                client_a.close()
            client_b.close()
            self.shutdown_daemon()

    def test_same_state_dir_different_config_is_rejected(self) -> None:
        self.env["AGENT_DISPATCH_DAEMON_IDLE_SEC"] = "30"
        self.seed_hub("both_available")
        self.set_scenario({})
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            ping_before = self.daemon_ping()
            self.assertTrue(ping_before and ping_before.get("ok"), ping_before)
            pid_before = ping_before["pid"]
            other_config = self.tmp / "config-other.json"
            cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
            cfg["session_dir"] = str(self.tmp / "sessions-other")
            other_config.write_text(json.dumps(cfg), encoding="utf-8")
            # 第二个宿主使用不同 --config 连接同一 state_dir：必须明确报错退出，而非静默复用
            proc = subprocess.run(
                [PY, str(MCP_SERVER), "--state-dir", str(self.state_dir), "--config", str(other_config)],
                input="", capture_output=True, text=True, env=self.env, timeout=15,
            )
            self.assertNotEqual(proc.returncode, 0, f"不同配置同 state_dir 必须拒绝: stdout={proc.stdout}")
            self.assertIn("不同配置", proc.stderr)
            self.assertIn("不静默复用", proc.stderr)
            ping_after = self.daemon_ping()
            self.assertTrue(ping_after and ping_after.get("ok"), ping_after)
            self.assertEqual(ping_after["pid"], pid_before, "配置冲突不得替换或重启原 daemon")
            self.assertEqual(ping_after.get("config_fingerprint"), ping_before.get("config_fingerprint"))
        finally:
            client.close()
            self.shutdown_daemon()

    def test_task_a_long_verify_does_not_block_task_b_get(self) -> None:
        self.env["AGENT_DISPATCH_DAEMON_IDLE_SEC"] = "2"
        self.seed_hub("both_available")
        self.set_scenario({})
        client_b = McpClient(self.env, self.state_dir, self.config_path)
        client_a = McpClient(self.env, self.state_dir, self.config_path)
        try:
            task_b = client_b.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "立即失败的任务 B", "acceptance": ["x"],
                "task_type": "general", "model": "deepseek-v4.1-flash", "executor": "dsh",
            })
            self.assertEqual(task_b["status"], "failed", task_b)
            task_b_id = task_b["task_id"]
            self.make_pi_project()
            self.set_scenario({
                "p3_b1_steps": [{
                    "write_files": {"src/app.py": "def add(a, b):\n    return a + b\n"},
                    "final_text": "FIXED",
                }],
                "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
            })
            holder: dict = {}

            def drive_a() -> None:
                snap = client_a.call({
                    "action": "dispatch", "project": str(self.project),
                    "user_request": "长阻塞验证任务 A", "acceptance": ["src/app.py 返回 a+b"],
                    "task_type": "general", "model": "deepseek-v4.1-flash",
                    "verify_command": "sleep 3", "allowed_scope": ["src/app.py"],
                })
                holder["task_id"] = snap["task_id"]
                holder["snap"] = self.wait_until(client_a, snap["task_id"], timeout=25)

            worker = threading.Thread(target=drive_a, daemon=True)
            worker.start()
            deadline = time.time() + 15
            while time.time() < deadline and "task_id" not in holder:
                time.sleep(0.02)
            self.assertIn("task_id", holder, "任务 A 未成功派发")
            task_a_id = holder["task_id"]
            task_a_path = self.state_dir / f"{task_a_id}.json"
            in_verify = False
            cur: dict = {}
            while time.time() < deadline:
                try:
                    cur = json.loads(task_a_path.read_text(encoding="utf-8"))
                except Exception:
                    cur = {}
                if cur.get("status") == "reviewing" and cur.get("verification") is None:
                    in_verify = True
                    break
                time.sleep(0.03)
            self.assertTrue(in_verify, f"任务 A 未进入长阻塞验证阶段: {cur}")
            # 任务 A 在隔离验证（sleep 3）期间，任务 B 的 get 必须快速返回
            started = time.monotonic()
            got_b = client_b.call({"action": "get", "task_id": task_b_id})
            elapsed_b = time.monotonic() - started
            self.assertEqual(got_b["status"], "failed", got_b)
            self.assertLess(elapsed_b, 1.5, f"任务 B 的 get 被任务 A 长阻塞（{elapsed_b:.2f}s）")
            still = json.loads(task_a_path.read_text(encoding="utf-8"))
            self.assertEqual(still.get("status"), "reviewing")
            self.assertIsNone(still.get("verification"), "任务 A 应仍在验证中，证明与 B 的 get 重叠")
            # 同时 cancel 任务 A 也能及时生效（不被长阻塞卡住；先 takeover 接管控制权）
            taken = client_b.call({"action": "takeover", "task_id": task_a_id})
            self.assertEqual(taken["task_id"], task_a_id, taken)
            started = time.monotonic()
            cancelled = client_b.call({"action": "cancel", "task_id": task_a_id})
            elapsed_cancel = time.monotonic() - started
            self.assertEqual(cancelled["status"], "cancelled", cancelled)
            self.assertLess(elapsed_cancel, 1.5, f"cancel 被长阻塞卡住（{elapsed_cancel:.2f}s）")
            worker.join(15)
            self.assertFalse(worker.is_alive(), "任务 A 驱动线程未在验证结束后退出")
            self.assertEqual(holder["snap"].get("status"), "cancelled", holder["snap"])
        finally:
            client_a.close()
            client_b.close()
            self.shutdown_daemon()


if __name__ == "__main__":
    unittest.main(verbosity=2)
