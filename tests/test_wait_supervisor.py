#!/usr/bin/env python3
"""Regression tests for wait limits/compaction, supervisor hints, display hint and long results.

Runs entirely against an isolated state dir under a short prefix in the current TMPDIR
and a deterministic fake Pi; never touches ~/.local/state/agent-dispatch or real models.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "agent_dispatch"))

from scheduler import (  # noqa: E402
    DEFAULT_B1_RETREAT_SEC, DEFAULT_MAX_WAIT_SEC, Scheduler, SchedulerConfig,
    b1_retreat_sec, max_result_chars, max_wait_sec,
)
import mcp_server  # noqa: E402
import daemon as daemon_mod  # noqa: E402

FAKE_PI = ROOT / "tests" / "fake_pi.py"
PY = sys.executable


class WaitSupervisorBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="w"))
        self.project = self.tmp / "project"
        self.project.mkdir()
        self.state_dir = self.tmp / "s"
        self.fake_state = self.tmp / "fake-state"
        self.fake_state.mkdir(parents=True, exist_ok=True)
        self.scenario_path = self.tmp / "scenario.json"
        self.catalog_path = self.tmp / "catalog.json"
        self.catalog_path.write_text(json.dumps({
            "deepseek-v4.1-flash": [["deepseek", "deepseek-v4.1-flash"]],
        }), encoding="utf-8")
        self.scenario_path.write_text("{}", encoding="utf-8")
        self.pi_wrapper = self.tmp / "pi-wrapper.sh"
        self.pi_wrapper.write_text(f'#!/bin/sh\nexec {PY} {FAKE_PI} "$@"\n', encoding="utf-8")
        self.pi_wrapper.chmod(0o755)
        self.config_path = self.tmp / "config.json"
        self.config_path.write_text(json.dumps({
            "pi_bin": str(self.pi_wrapper),
            "session_dir": str(self.tmp / "sessions"),
            "routes": {"deepseek-v4.1-flash": [["deepseek", "deepseek-v4.1-flash"]]},
            "paid_fallbacks": {},
            "paid_providers": [],
            "stall_after_sec": 300.0,
        }), encoding="utf-8")
        self.env = dict(os.environ)
        self.env.update({
            "FAKE_PI_STATE_DIR": str(self.fake_state),
            "FAKE_PI_SCENARIO": str(self.scenario_path),
            "FAKE_PI_CATALOG": str(self.catalog_path),
            "WORKBUDDY_PLUGIN_DATA_DIR": str(self.tmp / "hub-data"),
            "PI_CODING_AGENT_DIR": str(self.tmp / "hub-agent"),
        })
        self._env_patch = mock.patch.dict(os.environ, self.env, clear=False)
        self._env_patch.start()
        self.schedulers: list[Scheduler] = []

    def tearDown(self) -> None:
        for sched in self.schedulers:
            try:
                sched._watch_stop.set()
                with sched._registry_lock:
                    rpcs = list(sched._rpcs.items())
                for tid, rpc in rpcs:
                    task = sched._load(tid)
                    if task is not None and task.get("executor_pid"):
                        try:
                            sched._stop_external_executor(task)
                        except Exception:
                            pass
                    try:
                        rpc.close(timeout=1.0)
                    except Exception:
                        pass
            except Exception:
                pass
        self._env_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_scenario(self, scenario: dict) -> None:
        self.scenario_path.write_text(json.dumps(scenario), encoding="utf-8")

    def make_scheduler(self, **cfg_overrides) -> Scheduler:
        cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))
        for key, value in cfg_overrides.items():
            setattr(cfg, key, value)
        sched = Scheduler(cfg)
        self.schedulers.append(sched)
        return sched

    def dispatch_running(self, sched: Scheduler, **extra) -> str:
        args = {
            "project": str(self.project),
            "user_request": "隔离测试任务 " + "请求" * 120,
            "acceptance": ["验收一", "验收二"],
            "task_type": "general",
            "model": "deepseek-v4.1-flash",
        }
        args.update(extra)
        snap = sched.dispatch(args)
        self.assertIn(snap.get("status"), ("running", "waiting_question"), snap)
        return snap["task_id"]

    def write_task(self, task: dict) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / f"{task['id']}.json").write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")

    def base_task(self, task_id: str, status: str, **extra) -> dict:
        task = {
            "id": task_id, "status": status, "project": str(self.project),
            "user_request": "很长请求" * 500, "acceptance": ["a"],
            "executor": "pi", "model": "deepseek-v4.1-flash",
            "current_provider": "deepseek", "current_model": "deepseek-v4.1-flash",
            "current_step": status, "switch_trail": [], "created_at": time.time() - 10,
            "updated_at": time.time(), "stats": {}, "failure_history": [],
        }
        task.update(extra)
        return task


class WaitSupervisorTests(WaitSupervisorBase):
    def test_dispatch_includes_display_hint_and_keeps_fields(self) -> None:
        self.set_scenario({"providers": {"deepseek": {"behavior": "long_tool", "duration": 0.8,
                                                      "final_text": "HINT_OK"}}})
        sched = self.make_scheduler()
        snap = sched.dispatch({
            "project": str(self.project), "user_request": "提示字段",
            "acceptance": ["完成"], "model": "deepseek-v4.1-flash",
        })
        self.assertEqual(snap["status"], "running", snap)
        hint = snap.get("display_hint") or ""
        self.assertIn(snap["task_id"], hint)
        self.assertIn("第一时间", hint)
        self.assertIn("task_id", hint)
        self.assertIn("wait_hint", snap)
        self.assertNotIn("next_wait_sec", snap["wait_hint"])
        self.assertIn("720s", snap["wait_hint"])
        self.assertIn("retreat", snap["wait_hint"])
        self.assertIn("不用等", snap["wait_hint"])
        self.assertIn("Agent Island", snap["wait_hint"])
        self.assertIn("compact=true", snap["wait_hint"])
        # 既有字段保持兼容
        for key in ("id", "task_id", "status", "project", "user_request", "acceptance", "progress"):
            self.assertIn(key, snap)

    def test_tool_spec_requires_immediate_task_id_and_continue_wait_contract(self) -> None:
        desc = mcp_server.TOOL_SPEC["description"]
        self.assertIn("MUST show that task_id", desc)
        self.assertIn("first user-visible output", desc)
        self.assertIn("supervisor.alive", desc)
        self.assertIn("min(scheduler safety cap 720s, host safety cap)", desc)
        self.assertIn("recommended_action=retreat", desc)
        self.assertIn("12 minutes", desc)
        self.assertIn("Agent Island", desc)
        self.assertIn("不用等", desc)
        self.assertNotIn("next_wait_sec", desc)
        self.assertNotIn("delay_reasons", desc)

    def test_default_wait_cap_is_720_and_configurable(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_DISPATCH_MAX_WAIT_SEC", None)
            self.assertEqual(DEFAULT_MAX_WAIT_SEC, 720.0)
            self.assertEqual(max_wait_sec(), 720.0)
            self.assertEqual(mcp_server._max_wait_sec(), 720.0)
            self.assertEqual(mcp_server._timeout_for("wait", {"timeout_sec": 720}), 750.0)
            self.assertLess(mcp_server._timeout_for("wait", {"timeout_sec": 720}), 780.0)
            self.assertGreaterEqual(mcp_server._timeout_for("wait", {"timeout_sec": 999}),
                                    720.0 + 30.0)
            self.assertLess(mcp_server._timeout_for("wait", {"timeout_sec": 720}), 780.0)
            self.assertGreaterEqual(mcp_server._timeout_for("get", {}), 330.0)
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_MAX_WAIT_SEC": "1200"}):
            self.assertEqual(max_wait_sec(), 1200.0)
            self.assertGreaterEqual(mcp_server._timeout_for("wait", {"timeout_sec": 1200}),
                                    1200.0 + 30.0)
            self.assertGreaterEqual(mcp_server._timeout_for("wait", {"timeout_sec": 5000}),
                                    1200.0 + 30.0)
        server = daemon_mod.DaemonServer(self.tmp / "dstate", None)
        try:
            self.assertGreaterEqual(server._connection_timeout(), 720.0 + 60.0)
            with mock.patch.dict(os.environ, {"AGENT_DISPATCH_MAX_WAIT_SEC": "1200"}):
                self.assertGreaterEqual(server._connection_timeout(), 1200.0 + 30.0)
        finally:
            try:
                server.scheduler._watch_stop.set()
            except Exception:
                pass

    def test_wait_effective_timeout_respects_config_above_120(self) -> None:
        self.set_scenario({"providers": {"deepseek": {"behavior": "hang_silent", "duration": 3.0}}})
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_MAX_WAIT_SEC": "0.5"}):
            sched = self.make_scheduler()
            tid = self.dispatch_running(sched)
            started = time.time()
            snap = sched.wait(tid, 10)
            elapsed = time.time() - started
        self.assertTrue(snap["timed_out"], snap)
        self.assertFalse(snap["attention_required"])
        self.assertAlmostEqual(snap["effective_timeout_sec"], 0.5, delta=0.05)
        self.assertLess(elapsed, 2.0, "应按配置上限 0.5s 返回，而非静默 120s")
        self.assertEqual(snap["status"], "running")
        # 默认上限下请求超过 120s 不会被静默截到 120
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_DISPATCH_MAX_WAIT_SEC", None)
            self.assertEqual(max_wait_sec(), 720.0)
            sched2 = self.make_scheduler()
            self.write_task(self.base_task(
                "t-early", "waiting_question",
                question={"id": "q1", "method": "select", "title": "选择"}, question_at=time.time()))
            early = sched2.wait("t-early", 800)
            self.assertFalse(early["timed_out"])
            self.assertTrue(early["attention_required"])
            self.assertEqual(early["effective_timeout_sec"], 720.0,
                             "请求 800s 应被安全上限 720s 截断")

    def test_timeout_running_returns_compact_snapshot_with_supervisor(self) -> None:
        self.set_scenario({"providers": {"deepseek": {"behavior": "long_tool", "duration": 1.5,
                                                      "final_text": "LONG_OK"}}})
        sched = self.make_scheduler()
        tid = self.dispatch_running(sched)
        time.sleep(0.35)
        snap = sched.wait(tid, 0.2)
        self.assertTrue(snap.get("compact"), snap)
        self.assertTrue(snap["timed_out"])
        self.assertFalse(snap["attention_required"])
        self.assertEqual(snap["task_id"], tid)
        self.assertEqual(snap["status"], "running")
        self.assertEqual(snap["phase"], "running")
        self.assertTrue(snap["alive"])
        self.assertGreaterEqual(snap["waited_sec"], 0)
        self.assertEqual(snap["current_provider"], "deepseek")
        self.assertEqual(snap["switch_count"], 0)
        self.assertGreater(snap["b1_wait_elapsed_sec"], 0)
        self.assertFalse(snap["retreat"])
        self.assertNotIn("next_wait_sec", snap)
        self.assertNotIn("delay_reasons", snap)
        self.assertEqual(snap["recommended_action"], "continue_wait")
        self.assertIn("任务仍在推进", snap["summary"])
        self.assertIn("无需额外调用 get", snap["summary"])
        self.assertEqual(set(snap) - {"last_switch"}, {
            "task_id", "status", "phase", "alive", "waited_sec", "b1_wait_elapsed_sec",
            "retreat", "current_provider", "switch_count", "recommended_action", "summary",
            "timed_out", "effective_timeout_sec", "attention_required", "compact"})
        for omitted in ("id", "project", "current_step", "executor", "model", "current_model",
                        "actual_provider", "actual_model", "session_id", "controller", "created_at",
                        "updated_at", "progress", "supervisor", "last_successful_operation", "stats",
                        "user_request", "acceptance", "question_answer", "last_question_answer",
                        "failure_history", "review_history", "rework_history", "changes",
                        "switch_trail", "full_snapshot_hint"):
            self.assertNotIn(omitted, snap, f"精简快照不应返回字段 {omitted}")
        self.assertLessEqual(len(json.dumps(snap, ensure_ascii=False)), 450,
                             f"精简快照过长: {json.dumps(snap, ensure_ascii=False)}")

        full = sched.get(tid)
        self.assertIn("user_request", full)
        self.assertEqual(full.get("compact"), None)
        self.assertIn("switch_trail", full)
        self.assertIn("supervisor", full)
        sup = full["supervisor"]
        self.assertTrue(sup["alive"], sup)
        self.assertEqual(sup["phase"], "running")
        self.assertEqual(sup["recommended_action"], "continue_wait")
        self.assertFalse(sup["retreat"])
        self.assertNotIn("delay_reasons", sup)
        self.assertNotIn("next_wait_sec", sup)
        self.assertIn("任务仍在推进", sup["summary"])
        final = sched.wait(tid, 5)
        self.assertFalse(final["timed_out"])
        self.assertFalse(final.get("compact"))
        self.assertEqual(final["result"], "LONG_OK")
        self.assertEqual(final["supervisor"]["recommended_action"], "done")
        self.assertFalse(final["supervisor"]["alive"])
        self.assertIn("user_request", final)

    def test_timeout_reviewing_and_switching_return_compact_snapshot(self) -> None:
        sched = self.make_scheduler()
        reviewing = self.base_task("t-reviewing", "reviewing", current_step="reviewing",
                                   p3_stage="reviewing", verification={"status": "passed"},
                                   changes={"files": ["src/app.py"], "added": [], "modified": ["src/app.py"],
                                            "deleted": []},
                                   review_history=[{"round": 1, "verdict": "NEEDS_CHANGES",
                                                    "issues": "x" * 500}])
        self.write_task(reviewing)
        snap = sched.wait("t-reviewing", 0.2)
        self.assertTrue(snap["timed_out"], snap)
        self.assertFalse(snap["attention_required"])
        self.assertTrue(snap.get("compact"), snap)
        self.assertEqual(snap["status"], "reviewing")
        self.assertEqual(snap["phase"], "reviewing")
        self.assertEqual(snap["recommended_action"], "continue_wait")
        for omitted in ("user_request", "acceptance", "review_history", "changes", "verification",
                        "progress", "supervisor", "stats"):
            self.assertNotIn(omitted, snap, f"审查期间超时不应返回大字段 {omitted}")
        self.assertIn("无需额外调用 get", snap.get("summary", ""))
        full = sched.get("t-reviewing")
        self.assertIn("user_request", full)
        self.assertEqual(full["supervisor"]["recommended_action"], "continue_wait")

        switching = self.base_task("t-switching", "switching", current_step="switching_provider",
                                   switch_trail=[{"from_provider": "a", "to_provider": "b",
                                                  "reason": "pool_unavailable", "phase": "b1"}])
        self.write_task(switching)
        snap2 = sched.wait("t-switching", 0.2)
        self.assertTrue(snap2["timed_out"], snap2)
        self.assertTrue(snap2.get("compact"), snap2)
        self.assertEqual(snap2["status"], "switching")
        self.assertEqual(snap2["switch_count"], 1)
        self.assertEqual(snap2["last_switch"]["to_provider"], "b")
        self.assertNotIn("user_request", snap2)

    def test_tool_spec_documents_reply_verify_command_and_compact_states(self) -> None:
        desc = mcp_server.TOOL_SPEC["description"]
        self.assertIn("verify_command", desc)
        self.assertIn("reviewing/switching", desc)
        self.assertIn("verify_command", mcp_server.TOOL_SPEC["inputSchema"]["properties"])
        self.assertIn("thinking", desc)
        self.assertIn("thinking", mcp_server.TOOL_SPEC["inputSchema"]["properties"])
        self.assertEqual(mcp_server.TOOL_SPEC["inputSchema"]["properties"]["thinking"]["enum"],
                         ["off", "minimal", "low", "medium", "high", "xhigh", "max"])

    def test_daemon_socket_path_fast_fails_when_tmp_unwritable_and_path_too_long(self) -> None:
        very_long_state = self.tmp / ("y" * 120)
        with mock.patch.object(daemon_mod, "_private_tmp_dir", side_effect=OSError("tmp readonly")):
            with self.assertRaises(RuntimeError) as ctx:
                daemon_mod.daemon_socket_path(very_long_state)
        self.assertIn("103", str(ctx.exception))

    def test_daemon_removes_chdir_socket_patch_and_keeps_short_path_fallback(self) -> None:
        import inspect
        source = inspect.getsource(daemon_mod)
        self.assertNotIn("os.chdir", source)
        self.assertFalse(hasattr(daemon_mod, "unix_bind"))
        self.assertFalse(hasattr(daemon_mod, "unix_connect"))
        # 使用固定短路径验证默认命名，避免外层 TMPDIR 很长时误走短名回退
        short = daemon_mod.daemon_socket_path(Path("/tmp/adp-short/s"))
        self.assertTrue(str(short).endswith("daemon.sock"))
        long_state = self.tmp / ("x" * 70)
        fallback = daemon_mod.daemon_socket_path(long_state)
        self.assertLess(len(str(fallback).encode("utf-8")), 103)
        self.assertNotEqual(fallback, long_state.resolve() / "daemon.sock")

    def test_wait_early_wakes_on_waiting_question_with_attention_fields(self) -> None:
        import threading
        sched = self.make_scheduler()
        task = self.base_task("t-question", "running", current_step="running")
        self.write_task(task)

        def flip() -> None:
            time.sleep(0.6)
            updated = dict(task, status="waiting_question", current_step="waiting_question",
                           question={"id": "q1", "method": "select", "title": "产品选择",
                                     "options": ["A", "B"]}, question_at=time.time())
            self.write_task(updated)

        threading.Thread(target=flip, daemon=True).start()
        started = time.time()
        snap = sched.wait("t-question", 5)
        elapsed = time.time() - started
        self.assertLess(elapsed, 4.0, "waiting_question 应提前唤醒")
        tid = "t-question"
        self.assertEqual(snap["status"], "waiting_question", snap)
        self.assertFalse(snap["timed_out"])
        self.assertTrue(snap["attention_required"])
        self.assertTrue(snap.get("question_at"))
        self.assertIn("question", snap)
        self.assertIn("user_request", snap, "非超时返回必须是完整快照")
        self.assertFalse(snap.get("compact"))
        sup = snap["supervisor"]
        self.assertFalse(sup["alive"])
        self.assertEqual(sup["phase"], "waiting_question")
        self.assertEqual(sup["recommended_action"], "handle_attention")
        self.assertNotIn("next_wait_sec", sup)
        self.assertNotIn("delay_reasons", sup)
        self.assertIn("等待用户回答", sup["summary"])

    def test_blocked_non_queue_requires_attention_but_queue_keeps_waiting(self) -> None:
        sched = self.make_scheduler()
        blocked = self.base_task("t-blocked", "blocked_needs_decision",
                                 decision={"reason": "no_available_provider", "detail": "无可用"})
        self.write_task(blocked)
        snap = sched.wait("t-blocked", 0.2)
        self.assertFalse(snap["timed_out"])
        self.assertTrue(snap["attention_required"])
        self.assertIn("user_request", snap)
        self.assertEqual(snap["supervisor"]["recommended_action"], "handle_attention")
        self.assertFalse(snap["supervisor"]["alive"])

        queued = self.base_task(
            "t-queued", "blocked_needs_decision",
            decision={"reason": "repo_locked", "detail": "仓库写入锁已被任务 x 持有"},
            queued_at=time.time(), queued_seq=time.time_ns(),
            queued_lock_root=str(self.project.resolve()))
        self.write_task(queued)
        got = sched.get("t-queued")
        self.assertEqual(got["status"], "blocked_needs_decision")
        self.assertEqual(got.get("queue_position"), 1)
        sup = got["supervisor"]
        self.assertTrue(sup["alive"], sup)
        self.assertEqual(sup["phase"], "queued")
        self.assertEqual(sup["recommended_action"], "continue_wait")
        self.assertNotIn("next_wait_sec", sup)
        self.assertNotIn("delay_reasons", sup)
        self.assertIn("排队", sup["summary"])
        self.assertFalse(sched._attention_required_of(queued))

    def test_queued_wait_timeout_returns_compact_with_queue_position(self) -> None:
        sched = self.make_scheduler()
        queued = self.base_task(
            "t-qwait", "blocked_needs_decision",
            decision={"reason": "repo_locked", "detail": "仓库写入锁已被任务 x 持有"},
            queued_at=time.time(), queued_seq=time.time_ns(),
            queued_lock_root=str(self.project.resolve()))
        self.write_task(queued)
        # 进入 repo_locked 的瞬间 wait 提前返回完整快照（含 decision）
        early = sched.wait("t-qwait", 0.3)
        self.assertFalse(early["timed_out"])
        self.assertFalse(early["attention_required"])
        self.assertIn("user_request", early)
        self.assertEqual(early["decision"]["reason"], "repo_locked")
        # 但持续等待超时的路径仍必须给出精简快照 + 监工字段
        task = sched._load("t-qwait")
        snap = sched._wait_snapshot(task, timed_out=True, effective_timeout=0.3)
        self.assertTrue(snap["timed_out"])
        self.assertFalse(snap["attention_required"])
        self.assertTrue(snap.get("compact"), snap)
        self.assertNotIn("user_request", snap)
        self.assertEqual(snap["phase"], "queued")
        self.assertTrue(snap["alive"])
        self.assertEqual(snap["recommended_action"], "continue_wait")
        self.assertNotIn("next_wait_sec", snap)
        self.assertIn("b1_wait_elapsed_sec", snap)
        self.assertFalse(snap["retreat"])

    def test_active_long_task_never_stops_by_total_duration(self) -> None:
        self.set_scenario({"providers": {"deepseek": {"behavior": "long_tool", "duration": 1.2,
                                                      "final_text": "STILL_DONE"}}})
        sched = self.make_scheduler()
        tid = self.dispatch_running(sched)
        time.sleep(0.3)
        with sched._lock_for(tid):
            task = sched._load(tid)
            assert task is not None
            task["created_at"] = time.time() - 2400  # 活跃 40 分钟
            task["failure_history"] = [{"tool": "bash", "at": time.time() - 5, "error": "x"}] * 3
            task["switch_trail"] = [{"from_provider": "a", "to_provider": "b",
                                     "reason": "pool_unavailable", "at": time.time()}]
            task["rework_rounds"] = 1
            sched._save(task)
        snap = sched.wait(tid, 0.2)
        self.assertTrue(snap["timed_out"])
        self.assertTrue(snap.get("compact"))
        self.assertTrue(snap["alive"], snap)
        self.assertEqual(snap["recommended_action"], "continue_wait")
        self.assertNotIn("next_wait_sec", snap)
        self.assertFalse(snap["retreat"])
        self.assertIn("无需额外调用 get", snap["summary"])
        full = sched.get(tid)
        sup = full["supervisor"]
        self.assertTrue(sup["alive"], sup)
        self.assertNotIn("delay_reasons", sup)
        self.assertNotIn("next_wait_sec", sup)
        self.assertEqual(sup["recommended_action"], "continue_wait")
        final = sched.wait(tid, 5)
        self.assertEqual(final["result"], "STILL_DONE")

    def test_stalled_or_disconnected_supervisor_recommends_notify_user(self) -> None:
        self.set_scenario({"providers": {"deepseek": {"behavior": "hang_silent", "duration": 1.0}}})
        sched = self.make_scheduler(stall_after_sec=0.2)
        tid = self.dispatch_running(sched)
        time.sleep(0.45)
        snap = sched.wait(tid, 0.1)
        self.assertEqual(snap["status"], "running", snap)
        self.assertFalse(snap.get("compact"), "非活跃任务返回完整快照便于诊断")
        self.assertEqual(snap["progress"]["classification"], "stalled")
        sup = snap["supervisor"]
        self.assertFalse(sup["alive"])
        self.assertEqual(sup["recommended_action"], "notify_user")
        self.assertNotIn("next_wait_sec", sup)
        self.assertNotIn("delay_reasons", sup)
        self.assertIn("静默", sup["summary"])

    def test_b1_retreat_threshold_default_and_configurable(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_DISPATCH_B1_RETREAT_SEC", None)
            self.assertEqual(DEFAULT_B1_RETREAT_SEC, 720.0)
            self.assertEqual(b1_retreat_sec(), 720.0)
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_B1_RETREAT_SEC": "0.5"}):
            self.assertEqual(b1_retreat_sec(), 0.5)
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_B1_RETREAT_SEC": "-1"}):
            self.assertEqual(b1_retreat_sec(), 720.0)
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_B1_RETREAT_SEC": "bad"}):
            self.assertEqual(b1_retreat_sec(), 720.0)

    def test_b1_active_under_threshold_continue_wait_then_retreat_over_threshold(self) -> None:
        self.set_scenario({"providers": {"deepseek": {"behavior": "long_tool", "duration": 3.0,
                                                      "final_text": "B1_DONE"}}})
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_B1_RETREAT_SEC": "5"}):
            sched = self.make_scheduler()
            tid = self.dispatch_running(sched)
            time.sleep(0.3)
            under = sched.wait(tid, 0.2)
            self.assertTrue(under["timed_out"], under)
            self.assertTrue(under["compact"])
            self.assertEqual(under["recommended_action"], "continue_wait")
            self.assertFalse(under["retreat"])
            self.assertTrue(under["alive"])
            self.assertLess(under["b1_wait_elapsed_sec"], 5.0)
            # 把本轮起点拨到阈值之前，模拟 B1 连续活跃满阈值
            with sched._lock_for(tid):
                task = sched._load(tid)
                assert task is not None
                task["wait_cycle_started_at"] = time.time() - 10.0
                sched._save(task)
            over = sched.wait(tid, 0.2)
            self.assertTrue(over["timed_out"], over)
            self.assertTrue(over["compact"], over)
            self.assertEqual(over["recommended_action"], "retreat")
            self.assertTrue(over["retreat"])
            self.assertTrue(over["alive"])
            self.assertGreaterEqual(over["b1_wait_elapsed_sec"], 5.0)
            self.assertNotIn("next_wait_sec", over)
            self.assertNotIn("delay_reasons", over)
            self.assertIn("Agent Island", over["summary"])
            self.assertIn("task_id", over["summary"])
            full = sched.get(tid)
            self.assertEqual(full["supervisor"]["recommended_action"], "retreat")
            self.assertTrue(full["supervisor"]["retreat"])

    def test_reply_resets_wait_cycle_and_does_not_false_retreat(self) -> None:
        self.set_scenario({"providers": {"deepseek": {"behavior": "ask_question"}}})
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_B1_RETREAT_SEC": "5"}):
            sched = self.make_scheduler()
            snap = sched.dispatch({
                "project": str(self.project), "user_request": "提问后恢复",
                "acceptance": ["完成"], "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            self.assertEqual(snap["status"], "waiting_question", snap)
            with sched._lock_for(tid):
                task = sched._load(tid)
                assert task is not None
                task["wait_cycle_started_at"] = time.time() - 100.0
                sched._save(task)
            # 等待提问状态下不应误判撤退
            sup_before = sched.get(tid)["supervisor"]
            self.assertEqual(sup_before["recommended_action"], "handle_attention")
            self.assertFalse(sup_before["retreat"])
            before_reply = time.time()
            replied = sched.reply(tid, "A 方案")
            self.assertNotEqual(replied.get("status"), "waiting_question", replied)
            task = sched._load(tid)
            assert task is not None
            self.assertGreaterEqual(task["wait_cycle_started_at"], before_reply - 0.01)
            if task.get("status") == "running":
                sup_after = sched._supervisor_of(task)
                self.assertEqual(sup_after["recommended_action"], "continue_wait")
                self.assertFalse(sup_after["retreat"])

    def test_b2_reviewing_over_threshold_does_not_retreat(self) -> None:
        sched = self.make_scheduler()
        reviewing = self.base_task(
            "t-review-old", "reviewing", current_step="reviewing", p3_stage="reviewing",
            wait_cycle_started_at=time.time() - 8000.0,
            verification={"status": "passed"},
            changes={"files": ["src/app.py"], "added": [], "modified": ["src/app.py"], "deleted": []},
            review_history=[{"round": 1, "verdict": "NEEDS_CHANGES", "issues": "x"}])
        self.write_task(reviewing)
        snap = sched.wait("t-review-old", 0.2)
        self.assertTrue(snap["timed_out"], snap)
        self.assertTrue(snap["compact"])
        self.assertEqual(snap["phase"], "reviewing")
        self.assertTrue(snap["alive"])
        self.assertEqual(snap["recommended_action"], "continue_wait")
        self.assertFalse(snap["retreat"])
        self.assertGreater(snap["b1_wait_elapsed_sec"], 720.0)

    def test_history_task_missing_wait_cycle_uses_fallback_order(self) -> None:
        sched = self.make_scheduler()
        now = time.time()
        task = self.base_task("t-legacy", "running", created_at=now - 500,
                              stats={"actual_started_at": now - 300},
                              question_answer={"at": now - 200},
                              last_question_answer={"at": now - 50})
        elapsed = sched._supervisor_of(task)["b1_wait_elapsed_sec"]
        self.assertGreaterEqual(elapsed, 49.0)
        self.assertLess(elapsed, 60.0)
        task2 = self.base_task("t-legacy2", "running", created_at=now - 500,
                               stats={"actual_started_at": now - 300},
                               question_answer={"at": now - 200})
        elapsed2 = sched._supervisor_of(task2)["b1_wait_elapsed_sec"]
        self.assertGreaterEqual(elapsed2, 199.0)
        self.assertLess(elapsed2, 210.0)

    def test_long_result_over_10000_chars_is_complete(self) -> None:
        long_text = "".join(f"第{i:04d}段报告内容 " + "详" * 20 + "\n" for i in range(700))
        self.assertGreater(len(long_text), 10000)
        self.set_scenario({"providers": {"deepseek": {"behavior": "success", "final_text": long_text}}})
        sched = self.make_scheduler()
        tid = self.dispatch_running(sched)
        snap = sched.wait(tid, 10)
        self.assertEqual(snap["status"], "completed", snap)
        self.assertEqual(len(snap["result"]), len(long_text), ">10000 字符 result 不得被截断")
        self.assertEqual(snap["result"], long_text)
        self.assertNotIn("truncated", snap)
        disk = json.loads((self.state_dir / f"{tid}.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["result"], long_text)

    def test_extreme_result_cap_marks_truncation_and_saves_full_file(self) -> None:
        long_text = "".join(f"行{i:05d} " + "x" * 20 + "\n" for i in range(400))
        self.assertGreater(len(long_text), 5000)
        self.set_scenario({"providers": {"deepseek": {"behavior": "success", "final_text": long_text}}})
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_MAX_RESULT_CHARS": "1000"}):
            self.assertEqual(max_result_chars(), 1000)
            sched = self.make_scheduler()
            tid = self.dispatch_running(sched)
            snap = sched.wait(tid, 10)
        self.assertEqual(snap["status"], "completed", snap)
        self.assertTrue(snap.get("result_truncated"))
        self.assertEqual(snap.get("result_original_chars"), len(long_text))
        path = Path(snap["result_full_path"])
        self.assertTrue(path.is_file(), path)
        self.assertEqual(path.read_text(encoding="utf-8"), long_text)
        self.assertIn("结果过长已截断", snap["result"])
        self.assertIn(str(path), snap["result"])
        self.assertTrue(snap["result"].startswith(long_text[:1000]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
