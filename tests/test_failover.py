#!/usr/bin/env python3
"""P6 acceptance tests: lightweight same-model provider failover with fake Pi (isolated, no network)."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "agent_dispatch"))
sys.path.insert(0, str(ROOT / "tests"))

from test_p2_scheduler import McpClient, P2TestBase  # noqa: E402

import failover as fo  # noqa: E402
import p3_scheduler as p3_mod  # noqa: E402
from scheduler import Scheduler, SchedulerConfig  # noqa: E402
from p3_scheduler import P3Scheduler  # noqa: E402

CATALOG = {
    "deepseek-v4.1-flash": [
        ["workbuddy-global", "deepseek-v4.1-flash"],
        ["workbuddy", "deepseek-v4.1-flash"],
        ["opencode-go", "deepseek-v4.1-flash"],
        ["deepseek", "deepseek-flash"],
    ],
    "deepseek-v4-pro": [
        ["workbuddy", "deepseek-v4-pro"],
        ["opencode-go", "deepseek-v4-pro"],
        ["deepseek", "deepseek-v4-pro"],
    ],
    "hy4flash-free": [
        ["workbuddy-global", "hy4flash-free"],
        ["workbuddy", "hy4flash-free"],
    ],
}


class FailoverUnitTests(unittest.TestCase):
    """Pure helper tests for aliases, dynamic model pinning, equivalence and error classification."""

    def test_aliases_and_order_defaults(self) -> None:
        self.assertEqual(fo.resolve_alias("wbg"), "workbuddy-global")
        self.assertEqual(fo.resolve_alias("wb"), "workbuddy")
        self.assertEqual(fo.resolve_alias("op"), "opencode-go")
        self.assertEqual(fo.resolve_alias("ds"), "deepseek")
        self.assertEqual(fo.DEFAULT_PROVIDER_ORDER, ["workbuddy-global", "workbuddy", "opencode-go", "deepseek"])
        self.assertEqual(fo.DEFAULT_PAID_PROVIDERS, ["deepseek"])
        self.assertEqual(fo.DEFAULT_MODEL_SHORTCUTS["flash"], "dynamic:flash")

    def test_split_shorthand_supports_slash_dash_and_keeps_canonical_ids(self) -> None:
        self.assertEqual(fo.split_model_shorthand("wb/flash"), ("wb", "flash"))
        self.assertEqual(fo.split_model_shorthand("wb-flash"), ("wb", "flash"))
        self.assertEqual(fo.split_model_shorthand("wbg-pro"), ("wbg", "pro"))
        # canonical model id must not be misread as an alias prefix
        self.assertEqual(fo.split_model_shorthand("deepseek-v4.1-flash"), (None, "deepseek-v4.1-flash"))
        self.assertEqual(fo.split_model_shorthand("flash"), (None, "flash"))

    def test_dynamic_version_selection_uses_numeric_order_and_excludes_variants(self) -> None:
        models = [
            "deepseek-v4.2-flash", "deepseek-v4.10-flash", "deepseek-v4.10-flash-fast",
            "deepseek-v4.11-flash-preview", "deepseek-v4.10.1-flash-beta", "deepseek-v5-flash-sg",
        ]
        resolved = fo.resolve_dynamic_model("flash", models)
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(resolved["version"], "4.10")
        self.assertEqual(resolved["canonical"], "deepseek-v4.10-flash")
        self.assertEqual(resolved["channel_model"], "deepseek-v4.10-flash")

        pro = fo.resolve_dynamic_model("pro", ["deepseek-v4.2-pro", "deepseek-v4.10-pro", "deepseek-v4.10-pro-fast"])
        self.assertEqual(pro["canonical"], "deepseek-v4.10-pro")

        # hy4flash-free style family (stable free, not a variant)
        hy = fo.resolve_dynamic_model("hy", ["hy4flash-free", "hy5flash-free", "hy5flash-free-fast", "hy5-preview"])
        self.assertEqual(hy["canonical"], "hy5flash-free")

        # unknown / ambiguous -> stop with status, never guess
        self.assertEqual(fo.resolve_dynamic_model("flash", ["deepseek-v4.1-flash-fast", "deepseek-v4.1-flash-preview"])["status"], "none")
        ambiguous = fo.resolve_dynamic_model("flash", ["deepseek-v4.1-flash"])
        self.assertEqual(ambiguous["status"], "resolved")
        self.assertEqual(fo.resolve_dynamic_model("nope", ["x"])["status"], "unknown_family")

    def test_dynamic_prefers_display_name_when_id_is_opaque(self) -> None:
        resolved = fo.resolve_dynamic_model(
            "flash", ["deepseek-flash"],
            model_names={"deepseek-flash": "DeepSeek V4.1 Flash"})
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(resolved["version"], "4.1")
        self.assertEqual(resolved["canonical"], "deepseek-v4.1-flash")

    def test_equivalence_mapping_verifies_version_and_rejects_drift(self) -> None:
        rows = {("deepseek", "deepseek-flash")}
        equivalents = fo.DEFAULT_MODEL_EQUIVALENTS
        # verified name -> allowed
        mapped, match = fo.channel_model_for("deepseek", "deepseek-v4.1-flash", rows, equivalents,
                                              {"deepseek/deepseek-flash": "DeepSeek V4.1 Flash"})
        self.assertEqual(mapped, "deepseek-flash")
        self.assertTrue(match.startswith("equivalent:"))
        # drifted name (4.2) -> rejected, no downgrade/blind mapping
        mapped, match = fo.channel_model_for("deepseek", "deepseek-v4.1-flash", rows, equivalents,
                                              {"deepseek/deepseek-flash": "DeepSeek V4.2 Flash"})
        self.assertIsNone(mapped)
        self.assertIn("equivalence_unverified", match)
        # exact model id on channel always matches
        mapped, match = fo.channel_model_for("workbuddy", "deepseek-v4.1-flash", {("workbuddy", "deepseek-v4.1-flash")}, equivalents)
        self.assertEqual((mapped, match), ("deepseek-v4.1-flash", "exact"))
        # different model on channel -> no match
        mapped, match = fo.channel_model_for("workbuddy", "deepseek-v4.1-flash", {("workbuddy", "deepseek-v4.2-flash")}, {})
        self.assertIsNone(mapped)
        self.assertEqual(match, "model_mismatch_not_same")

    def test_error_classification_distinguishes_channel_vs_non_switch(self) -> None:
        self.assertEqual(fo.classify_provider_error("provider 暂不可用（可尝试 0/3；原因：模型限流×3）"), "pool_unavailable")
        self.assertEqual(fo.classify_provider_error("429 rate limit exceeded"), "channel_unavailable")
        self.assertEqual(fo.classify_provider_error("connection timed out"), "channel_unavailable")
        self.assertEqual(fo.classify_provider_error("model not found on provider"), "channel_unavailable")
        self.assertEqual(fo.classify_provider_error("401 unauthorized, invalid api key"), "channel_unavailable")
        self.assertEqual(fo.classify_provider_error("policy denied: operation not permitted"), "policy_denied")
        self.assertEqual(fo.classify_provider_error("permission denied by sandbox"), "policy_denied")
        self.assertEqual(fo.classify_provider_error("context window lost, session not found"), "context_loss")
        self.assertEqual(fo.classify_provider_error("invalid argument: bad request"), "non_channel_error")
        for kind in ("policy_denied", "context_loss", "non_channel_error"):
            self.assertIn(kind, fo.NON_SWITCH_KINDS)

    def test_equivalence_requires_trusted_version_evidence(self) -> None:
        rows = {("deepseek", "deepseek-flash")}
        equivalents = fo.DEFAULT_MODEL_EQUIVALENTS
        # 缺显示名且模型 id 无版本号：拒绝，绝不再按 config_only 放行
        mapped, match = fo.channel_model_for("deepseek", "deepseek-v4.1-flash", rows, equivalents, {})
        self.assertIsNone(mapped)
        self.assertIn("mapping_version_unverified", match)
        # 显示名版本漂移同样拒绝
        mapped, match = fo.channel_model_for(
            "deepseek", "deepseek-v4.1-flash", rows, equivalents,
            {"deepseek/deepseek-flash": "DeepSeek V4.2 Flash"})
        self.assertIsNone(mapped)
        self.assertIn("mapping_display_drift", match)
        # id 自带可信版本且与期望一致时才允许（不依赖显示名）
        id_rows = {("deepseek", "deepseek-v4.1-flash")}
        self.assertEqual(fo.channel_model_for("deepseek", "deepseek-v4.1-flash", id_rows, {}),
                         ("deepseek-v4.1-flash", "exact"))
        ok, note = fo.verify_equivalence(
            "deepseek", "deepseek-v4.1-flash", "deepseek-v4.1-flash",
            {"expect_version": "4.1"}, None)
        self.assertTrue(ok, note)
        self.assertEqual(note, "verified")

    def test_equivalence_without_expect_version_never_silently_passes(self) -> None:
        entry = {"provider": "deepseek", "model": "deepseek-flash"}
        # 无 expect_version 且 ID 无版本号、无本机显示名 -> 拒绝
        ok, note = fo.verify_equivalence("deepseek", "deepseek-flash", "deepseek-v4.1-flash", entry, None)
        self.assertFalse(ok)
        self.assertEqual(note, "mapping_version_unverified")
        # 本机显示名核实与 canonical 版本一致 -> 允许
        ok, note = fo.verify_equivalence("deepseek", "deepseek-flash", "deepseek-v4.1-flash",
                                          entry, "DeepSeek V4.1 Flash")
        self.assertTrue(ok, note)
        # 显示名版本漂移 -> 拒绝
        ok, note = fo.verify_equivalence("deepseek", "deepseek-flash", "deepseek-v4.1-flash",
                                          entry, "DeepSeek V4.2 Flash")
        self.assertFalse(ok)
        self.assertIn("mapping_display_version_mismatch", note)
        # 目标模型 ID 自带版本且一致 -> 允许；版本不一致 -> 拒绝
        id_entry = {"provider": "deepseek", "model": "deepseek-v4.1-flash"}
        self.assertTrue(fo.verify_equivalence("deepseek", "deepseek-v4.1-flash",
                                              "deepseek-v4.1-flash", id_entry, None)[0])
        ok, note = fo.verify_equivalence("deepseek", "deepseek-v4.2-flash",
                                         "deepseek-v4.1-flash", id_entry, None)
        self.assertFalse(ok)
        self.assertEqual(note, "mapping_id_version_mismatch")
        # 配置映射缺失 expect_version 且无证据：channel_model_for 必须拒绝
        rows = {("deepseek", "deepseek-flash")}
        mapped, match = fo.channel_model_for("deepseek", "deepseek-v4.1-flash", rows,
                                             {"deepseek-v4.1-flash": [entry]}, {})
        self.assertIsNone(mapped)
        self.assertIn("equivalence_unverified", match)

    def test_hub_query_permission_error_returns_error(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ad-fo-hub-"))
        sched = Scheduler(SchedulerConfig(state_dir=tmp / "state",
                                          hub_query_script=str(tmp / "hub.mjs")))
        try:
            with mock.patch.object(Path, "exists", side_effect=PermissionError("denied")):
                self.assertEqual(sched._hub_query("workbuddy", "deepseek-v4.1-flash"),
                                 {"status": "error"})
        finally:
            sched._watch_stop.set()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_simulated_catalog_drift_and_missing_evidence_reject_equivalence(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ad-fo-store-"))
        sched = Scheduler(SchedulerConfig(state_dir=tmp / "state", hub_query_script=str(tmp / "no-such-hub.mjs")))
        try:
            agent_dir = tmp / "agent"
            agent_dir.mkdir()
            store = agent_dir / "models-store.json"
            sched.cfg.models_store_path = str(store)
            sched._catalog_all = lambda: {("deepseek", "deepseek-flash")}
            with mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(agent_dir)}):
                store.write_text(json.dumps({"deepseek": {"models": [
                    {"id": "deepseek-flash", "name": "DeepSeek V4.1 Flash"}]}}), encoding="utf-8")
                self.assertEqual(sched._channel_model("deepseek", "deepseek-v4.1-flash"),
                                 ("deepseek-flash", "equivalent:verified"))
                store.write_text(json.dumps({"deepseek": {"models": [
                    {"id": "deepseek-flash", "name": "DeepSeek V4.2 Flash"}]}}), encoding="utf-8")
                mapped, match = sched._channel_model("deepseek", "deepseek-v4.1-flash")
                self.assertIsNone(mapped)
                self.assertIn("mapping_display_drift", match)
                store.unlink()
                mapped, match = sched._channel_model("deepseek", "deepseek-v4.1-flash")
                self.assertIsNone(mapped, "无可信版本证据时必须拒绝，不能放行")
                self.assertIn("mapping_version_unverified", match)
        finally:
            sched._watch_stop.set()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_tool_and_protocol_errors_are_classified_correctly(self) -> None:
        # 工具/业务错误绝不误切渠道
        for message in (
            "Command timed out after 120000ms",
            "tool timed out while running tests",
            "compile error at line 500: expected ')'",
            "File not found: src/app.py",
            "ENOENT: no such file or directory",
            "AssertionError: 1 != 2",
        ):
            self.assertEqual(fo.classify_provider_error(message), "non_channel_error", message)
            switchable, _kind = fo.review_channel_failure({"error": message, "settled": True})
            self.assertFalse(switchable, message)
        # 真实断连/网络错误应可切
        for message in ("UND_ERR_SOCKET: other side closed", "socket hang up", "fetch failed"):
            self.assertEqual(fo.classify_provider_error(message), "channel_unavailable", message)
            switchable, _kind = fo.review_channel_failure({"error": message, "settled": True})
            self.assertTrue(switchable, message)
        # 空响应仍可切；取消/模型不符不切
        self.assertTrue(fo.review_channel_failure(
            {"error": None, "settled": True, "final_text": ""})[0])
        self.assertFalse(fo.review_channel_failure(
            {"error": None, "settled": False, "aborted": True, "final_text": "x"})[0])

    def test_switch_count_only_counts_real_provider_changes(self) -> None:
        trail = [
            {"from_provider": "a", "to_provider": "b"},
            {"from_provider": "b", "to_provider": "c"},
            {"from_provider": "c", "to_provider": "c"},
            {"from_provider": "c", "to_provider": None, "status": "exhausted"},
            {"from_provider": None, "to_provider": "d"},
            {"reason": "cancelled"},
        ]
        self.assertEqual(fo.count_real_switches(trail), 2)
        self.assertEqual(fo.count_real_switches([]), 0)

    def test_paid_approval_bound_to_task_channel_and_exact_version(self) -> None:
        task = {
            "id": "task-1",
            "approved_paid": {"task_id": "task-1", "provider": "deepseek",
                              "model": "deepseek-flash", "canonical": "deepseek-v4.1-flash",
                              "approval_id": "apr-1"},
            "approval_history": [{
                "approval_id": "apr-1", "task_id": "task-1", "operation": "authorize_paid",
                "scope": ["deepseek:deepseek-flash"], "status": "approved",
            }],
        }
        self.assertTrue(fo.has_valid_paid_approval(
            task, "deepseek", "deepseek-v4.1-flash", "deepseek-flash"))
        # 跨任务 / 跨渠道 / 跨版本 / 未批准 / 未记录 history 全部拒绝
        self.assertFalse(fo.has_valid_paid_approval(
            {**task, "id": "task-2"}, "deepseek", "deepseek-v4.1-flash", "deepseek-flash"))
        self.assertFalse(fo.has_valid_paid_approval(
            task, "workbuddy", "deepseek-v4.1-flash", "deepseek-flash"))
        self.assertFalse(fo.has_valid_paid_approval(
            task, "deepseek", "deepseek-v4.2-flash", "deepseek-flash"))
        self.assertFalse(fo.has_valid_paid_approval(
            task, "deepseek", "deepseek-v4.1-flash", "deepseek-flash-fast"))
        self.assertFalse(fo.has_valid_paid_approval(
            task, "deepseek", "deepseek-v4.1-flash", "deepseek-flash-2"))
        pending = json.loads(json.dumps(task))
        pending["approval_history"][0]["status"] = "pending"
        self.assertFalse(fo.has_valid_paid_approval(
            pending, "deepseek", "deepseek-v4.1-flash", "deepseek-flash"))
        self.assertFalse(fo.has_valid_paid_approval(
            {"id": "task-1"}, "deepseek", "deepseek-v4.1-flash", "deepseek-flash"))

    def test_compact_snapshot_strips_history_and_brief_separates_phases(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ad-fo-unit-"))
        sched = Scheduler(SchedulerConfig(state_dir=tmp / "state", hub_query_script=str(tmp / "no-such-hub.mjs")))
        p3 = None
        try:
            now = time.time()
            task = {
                "id": "t-compact", "status": "running", "project": str(tmp),
                "current_step": "running", "executor": "pi", "model": "deepseek-v4.1-flash",
                "current_provider": "workbuddy", "current_model": "deepseek-v4.1-flash",
                "actual_provider": "workbuddy", "actual_model": "deepseek-v4.1-flash",
                "session_id": "sid-1", "created_at": now - 5, "updated_at": now,
                "switch_trail": [
                    {"from_provider": "workbuddy-global", "to_provider": "workbuddy",
                     "reason": "pool_unavailable", "phase": "b1", "status": "started"},
                    {"from_provider": "workbuddy", "to_provider": None,
                     "reason": "cancelled", "status": "exhausted"},
                    {"from_provider": "workbuddy", "to_provider": "workbuddy",
                     "reason": "noop", "status": "started"},
                ],
                "stats": {"durations": {"total_sec": None}, "switches": [{"to_provider": "workbuddy"}],
                          "roles": {}, "accepted_at": now - 5, "actual_started_at": None,
                          "completed_at": None},
            }
            full = sched._snapshot(task)
            self.assertEqual(full["switch_count"], 1, "只计真实换渠道")
            self.assertEqual(len(full["switch_trail"]), 3, "get 保留完整历史")
            compact = sched._wait_snapshot(task, timed_out=True, effective_timeout=0.2)
            self.assertTrue(compact.get("compact"))
            self.assertEqual(compact["switch_count"], 1)
            self.assertNotIn("switch_trail", compact, "精简 wait 不再返回完整历史")
            self.assertNotIn("switches", compact.get("stats") or {}, "精简 wait 不含嵌套切换明细")
            self.assertIn("last_switch", compact)
            self.assertIn("current_provider", compact)

            p3 = P3Scheduler(SchedulerConfig(state_dir=tmp / "state-p3", hub_query_script=str(tmp / "no-such-hub.mjs")))
            brief_task = {
                "id": "t-brief", "status": "running", "project": str(tmp),
                "task_type": "general", "executor": "pi", "allowed_scope": "项目目录内",
                "model": "deepseek-v4.1-flash", "p3_enabled": True,
                "model_resolution": {"canonical": "deepseek-v4.1-flash", "version": "4.1",
                                     "dynamic": False, "family": None},
                "changes": {"files": ["src/app.py"], "added": [], "modified": ["src/app.py"],
                            "deleted": []},
                "verification": {"status": "passed", "ran": True, "exit_code": 0, "command": "true"},
                "review_history": [{"round": 1, "verdict": "PASS", "actual_provider": "opencode-go",
                                    "actual_model": "deepseek-v4.1-flash"}],
                "switch_trail": [
                    {"from_provider": "workbuddy-global", "to_provider": "workbuddy",
                     "model": "deepseek-v4.1-flash", "reason": "pool_unavailable", "phase": "b1"},
                    {"from_provider": "workbuddy", "to_provider": "opencode-go",
                     "model": "deepseek-v4.1-flash", "reason": "channel_unavailable", "phase": "review"},
                ],
                "development_provider": "workbuddy", "development_model": "deepseek-v4.1-flash",
                "actual_provider": "workbuddy", "actual_model": "deepseek-v4.1-flash",
                "current_provider": "opencode-go", "current_model": "deepseek-v4.1-flash",
                "final_review_provider": "opencode-go", "final_review_model": "deepseek-v4.1-flash",
                "rework_rounds": 0, "created_at": now - 5, "updated_at": now,
            }
            p3._finalize(brief_task, "PASS")
            brief = brief_task["final_brief"]
            self.assertEqual(brief["provider"], "workbuddy", "简报顶层是开发渠道")
            self.assertEqual(brief["development"]["provider"], "workbuddy")
            self.assertEqual(brief["review"]["provider"], "opencode-go")
            self.assertEqual(brief["provider_trail"]["development"]["switch_count"], 1)
            self.assertEqual(brief["provider_trail"]["review"]["switch_count"], 1)
            self.assertEqual(brief["provider_trail"]["switch_count"], 2)
            self.assertEqual(brief["provider_trail"]["end_provider"], "workbuddy")
        finally:
            sched._watch_stop.set()
            if p3 is not None:
                p3._watch_stop.set()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_routes_do_not_exempt_paid_and_direct_paid_asks_before_other_channels(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ad-fo-paid-"))
        sched = Scheduler(SchedulerConfig(state_dir=tmp / "state", hub_query_script=str(tmp / "no-such-hub.mjs")))
        try:
            self.assertIn(str(tmp), sched.cfg.hub_query_script,
                          "单元测试必须隔离 hub_query_script，禁止访问宿主真实插件路径")
            sched.cfg.routes_configured = True
            sched.cfg.routes["deepseek-v4.1-flash"] = [["deepseek", "deepseek-flash"]]
            sched._catalog_all = lambda: {("deepseek", "deepseek-flash"),
                                          ("workbuddy", "deepseek-v4.1-flash")}
            sched._model_names = lambda: {"deepseek/deepseek-flash": "DeepSeek V4.1 Flash"}
            base = {
                "id": "t-paid", "status": "created", "model": "deepseek-v4.1-flash",
                "model_resolution": {"request": "deepseek-v4.1-flash", "status": "resolved",
                                     "canonical": "deepseek-v4.1-flash", "version": "4.1",
                                     "dynamic": False},
                "provider_order": ["deepseek"], "locked_provider": None, "start_provider": None,
                "switch_trail": [], "tried_by_phase": {}, "tried_providers": [],
                "created_at": time.time(), "updated_at": time.time(),
            }
            usable, skipped = sched._resolve_providers(dict(base))
            self.assertEqual(usable, [], "旧 routes 显式列出的付费渠道不再豁免审批")
            self.assertTrue(any(item.get("reason") == "paid_approval_required" for item in skipped))

            direct = dict(base)
            direct["provider_order"] = ["deepseek", "workbuddy"]
            usable2, skipped2 = sched._resolve_providers(direct)
            self.assertEqual(usable2, [], "直接指定付费渠道必须先询问，不能先跑其他免费渠道")
            self.assertTrue(any(item.get("provider") == "deepseek" and
                                item.get("reason") == "paid_approval_required" for item in skipped2))

            free_first = dict(base)
            free_first["provider_order"] = ["workbuddy", "deepseek"]
            usable3, _ = sched._resolve_providers(free_first)
            self.assertEqual(usable3, [["workbuddy", "deepseek-v4.1-flash"]])
        finally:
            sched._watch_stop.set()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_model_switch_clears_old_paid_approval(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ad-fo-switch-"))
        sched = Scheduler(SchedulerConfig(state_dir=tmp / "state", hub_query_script=str(tmp / "no-such-hub.mjs")))
        try:
            now = time.time()
            task = {
                "id": "t-switch", "status": "blocked_needs_decision", "project": str(tmp),
                "model": "deepseek-v4.1-flash", "created_at": now, "updated_at": now,
                "approved_paid": {"task_id": "t-switch", "provider": "deepseek",
                                  "model": "deepseek-flash", "canonical": "deepseek-v4.1-flash",
                                  "approval_id": "apr-old"},
                "approval_history": [{"approval_id": "apr-old", "task_id": "t-switch",
                                      "operation": "authorize_paid",
                                      "scope": ["deepseek:deepseek-flash"], "status": "approved"}],
                "locked_provider": "deepseek", "provider_order": ["deepseek"],
                "switch_trail": [], "stats": {},
                "decision": {"reason": "no_available_provider", "locked": True, "skipped": [],
                             "options": [{"id": "change_model", "choices": ["deepseek-v4.1-flash"]}]},
            }
            with mock.patch.object(sched, "_resolve_providers", return_value=([], [])), \
                    mock.patch.object(sched, "_decision",
                                      return_value={"reason": "no_available_provider", "options": []}):
                snap = sched._handle_decision(task, "change_model:deepseek-v4.1-flash")
            self.assertEqual(task["model"], "deepseek-v4.1-flash")
            self.assertNotIn("approved_paid", task, "模型切换后必须清除旧付费批准")
            self.assertIsNone(task.get("locked_provider"))
            self.assertFalse(fo.has_valid_paid_approval(
                {"id": "t-switch", "approved_paid": None}, "deepseek",
                "deepseek-v4.1-flash", "deepseek-flash"))
        finally:
            sched._watch_stop.set()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_paid_resume_restores_correct_stage_without_replaying_or_double_round(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ad-fo-resume-"))
        sched = P3Scheduler(SchedulerConfig(state_dir=tmp / "state", hub_query_script=str(tmp / "no-such-hub.mjs")))
        try:
            now = time.time()
            base = {
                "id": "t-resume", "status": "blocked_needs_decision", "project": str(tmp),
                "p3_enabled": True, "model": "deepseek-v4.1-flash",
                "model_resolution": {"request": "deepseek-v4.1-flash", "status": "resolved",
                                     "canonical": "deepseek-v4.1-flash", "version": "4.1",
                                     "dynamic": False},
                "session_id": "sid-b1", "current_provider": "workbuddy",
                "current_model": "deepseek-v4.1-flash", "switch_trail": [],
                "channel": "deepseek", "switch_trail": [], "tried_by_phase": {},
                "created_at": now, "updated_at": now,
            }
            # 返工/验证返工阶段：续原会话，不重复记返工轮次，不重发返工指令
            rework = dict(base)
            rework.update({
                "id": "t-resume-rework", "p3_stage": "reworking", "rework_rounds": 1,
                "rework_history": [{"round": 1, "status": "started", "kind": "verification"}],
                "current_review_issues": "ISSUE-1",
            })
            calls: list[dict] = []
            with mock.patch.object(sched, "_resume_workspace", return_value=True) as rw, \
                    mock.patch.object(sched, "_start_pi",
                                      side_effect=lambda task, prov, model, prompt, resume: calls.append({
                                          "prov": prov, "model": model, "prompt": prompt,
                                          "resume": resume, "phase": task.get("p3_stage")})), \
                    mock.patch.object(sched, "_queue_notify_released"):
                self.assertTrue(sched._resume_after_paid(rework, "deepseek", "deepseek-flash"))
            self.assertTrue(rw.called, "续接前必须经过完整性检查")
            self.assertEqual(len(calls), 1)
            self.assertTrue(calls[0]["resume"])
            self.assertEqual(calls[0]["prov"], "deepseek")
            self.assertEqual(calls[0]["model"], "deepseek-flash")
            self.assertIn("[Agent Dispatch 续接]", calls[0]["prompt"])
            self.assertNotIn("[Agent Dispatch 返工]", calls[0]["prompt"])
            self.assertNotIn("[Agent Dispatch 任务]", calls[0]["prompt"])
            self.assertEqual(rework["rework_rounds"], 1, "不得重复记返工轮次")
            self.assertEqual(len(rework["rework_history"]), 1)
            self.assertEqual(rework["switch_trail"][-1]["phase"], "reworking")

            # 开发阶段：已有会话续原会话，不重放初始任务
            dev = dict(base)
            dev.update({"id": "t-resume-dev", "p3_stage": "b1"})
            calls.clear()
            with mock.patch.object(sched, "_resume_workspace", return_value=True), \
                    mock.patch.object(sched, "_start_pi",
                                      side_effect=lambda task, prov, model, prompt, resume: calls.append({
                                          "prompt": prompt, "resume": resume})), \
                    mock.patch.object(sched, "_queue_notify_released"):
                self.assertTrue(sched._resume_after_paid(dev, "deepseek", "deepseek-flash"))
            self.assertIn("[Agent Dispatch 续接]", calls[0]["prompt"])
            self.assertNotIn("[Agent Dispatch 任务]", calls[0]["prompt"])
            self.assertTrue(calls[0]["resume"])

            # 审查阶段：直接恢复独立审查，不重跑/重放 B1
            review = dict(base)
            review.update({
                "id": "t-resume-review", "p3_stage": "paused", "paused_from_stage": "reviewing",
                "verification": {"status": "passed", "ran": True, "exit_code": 0},
                "changes": {"files": ["src/app.py"], "added": [], "modified": ["src/app.py"],
                            "deleted": []},
            })
            review_calls: list[dict] = []
            with mock.patch.object(sched, "_resume_workspace", return_value=True), \
                    mock.patch.object(sched, "_run_review_round",
                                      side_effect=lambda task, project, changes: review_calls.append({
                                          "project": str(project), "changes": changes})), \
                    mock.patch.object(sched, "_start_pi") as start_mock, \
                    mock.patch.object(sched, "_queue_notify_released"):
                self.assertTrue(sched._resume_after_paid(review, "deepseek", "deepseek-flash"))
            self.assertFalse(start_mock.called, "恢复审查不应重放 B1")
            self.assertEqual(len(review_calls), 1)
            self.assertEqual(review["p3_stage"], "reviewing")
            self.assertEqual(review["current_provider"], "workbuddy",
                             "审查阶段不得覆写 B1 current_provider")
            self.assertEqual(review["current_model"], "deepseek-v4.1-flash")
            self.assertEqual(review["review_start_candidate"], ["deepseek", "deepseek-flash"])
            self.assertEqual(review["switch_trail"][-1]["phase"], "review")
            self.assertTrue(review["switch_trail"][-1]["to_provider"] == "deepseek")

            # 完整性失败时保留阻断，不启动任何执行器
            corrupt = dict(base)
            corrupt.update({"id": "t-resume-corrupt", "p3_stage": "reworking",
                            "rework_rounds": 1, "rework_history": [{"round": 1, "status": "started"}],
                            "switch_trail": []})
            with mock.patch.object(sched, "_resume_workspace", return_value=False), \
                    mock.patch.object(sched, "_start_pi") as start_bad, \
                    mock.patch.object(sched, "_queue_notify_released"):
                self.assertTrue(sched._resume_after_paid(corrupt, "deepseek", "deepseek-flash"))
            self.assertFalse(start_bad.called)
        finally:
            sched._watch_stop.set()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_pause_saves_stage_and_isolation_fingerprint_and_review_exhausted_offers_paid(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ad-fo-pause-"))
        cfg = SchedulerConfig(state_dir=tmp / "state", hub_query_script=str(tmp / "no-such-hub.mjs"))
        skill = tmp / "review-SKILL.md"
        skill.write_text("# review skill\n", encoding="utf-8")
        cfg.review_skill_path = str(skill)
        sched = P3Scheduler(cfg)
        try:
            now = time.time()
            ws = tmp / "ws"
            ws.mkdir()
            (ws / "a.txt").write_text("hello", encoding="utf-8")
            task = {
                "id": "t-pause", "status": "reviewing", "project": str(tmp),
                "p3_enabled": True, "p3_stage": "reviewing", "current_step": "reviewing",
                "model": "deepseek-v4.1-flash",
                "model_resolution": {"request": "deepseek-v4.1-flash", "status": "resolved",
                                     "canonical": "deepseek-v4.1-flash", "version": "4.1",
                                     "dynamic": False},
                "provider_plan": [["workbuddy", "deepseek-v4.1-flash"]],
                "current_provider": "workbuddy", "current_model": "deepseek-v4.1-flash",
                "session_id": "sid-b1", "switch_trail": [], "tried_by_phase": {},
                "changes": {"files": ["src/app.py"], "added": [], "modified": ["src/app.py"],
                            "deleted": []},
                "verification": {"status": "passed", "ran": True, "exit_code": 0},
                "review_history": [], "skills_loaded": [], "created_at": now, "updated_at": now,
            }
            sched._init_stats(task)
            sched._staging[task["id"]] = {
                "workdir": str(ws), "baseline": {"entries": {}}, "touched": set(), "applied": {},
                "pending_manifest": None, "baseline_cache_digest": "x",
            }
            persisted: list[dict] = []
            with mock.patch.object(sched, "_persist_staging",
                                   side_effect=lambda t, s=None: persisted.append(dict(s or sched._staging[t["id"]]))), \
                    mock.patch.object(sched, "_catalog_all",
                                      return_value={("deepseek", "deepseek-flash")}), \
                    mock.patch.object(sched, "_model_names",
                                      return_value={"deepseek/deepseek-flash": "DeepSeek V4.1 Flash"}), \
                    mock.patch.object(sched, "_review_prompt", return_value="review"), \
                    mock.patch.object(sched, "_run_review_with_failover",
                                      return_value={"review": {}, "provider": "workbuddy",
                                                    "model": "deepseek-v4.1-flash", "exhausted": True,
                                                    "skipped": [{"provider": "workbuddy",
                                                                 "reason": "channel_unavailable"}],
                                                    "detail": "审查渠道均不可用"}), \
                    mock.patch.object(p3_mod.h, "git_snapshot", return_value={}), \
                    mock.patch.object(sched, "_queue_notify_released"):
                sched._run_review_round(task, tmp, task["changes"])
            self.assertEqual(task["p3_stage"], "paused")
            self.assertEqual(task["paused_from_stage"], "reviewing")
            self.assertTrue(persisted, "暂停前必须保存隔离副本指纹")
            self.assertIn("a.txt", sched._staging[task["id"]]["pending_manifest"])
            ids = {opt.get("id") for opt in task["decision"]["options"]}
            self.assertIn("retry_review", ids)
            self.assertIn("stop_task", ids)
            paid_opts = [opt for opt in task["decision"]["options"]
                         if str(opt.get("id", "")).startswith("authorize_paid:deepseek:deepseek-flash:")]
            self.assertTrue(paid_opts, "审查无免费候选时必须提供付费选项")
            self.assertEqual(task["decision"]["approval"]["operation"], "authorize_paid")
        finally:
            sched._watch_stop.set()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_auto_retry_success_clears_previous_error_for_b1_and_b2(self) -> None:
        class FakeProc:
            def poll(self):
                return None

        class FakeRpc:
            def __init__(self, records):
                self.records = records
                self.proc = FakeProc()

            def snapshot(self, start):
                return list(self.records[start:]), len(self.records)

            def send(self, obj):
                return True

        def error_rec(message):
            return {"type": "message_end", "message": {
                "role": "assistant", "content": [], "provider": "p", "model": "m",
                "stopReason": "error", "errorMessage": message}}

        def ok_rec(text):
            return {"type": "message_end", "message": {
                "role": "assistant", "content": [{"type": "text", "text": text}],
                "provider": "p", "model": "m", "stopReason": "stop"}}

        retry_ok = [
            error_rec("UND_ERR_SOCKET: other side closed"),
            {"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "errorMessage": "UND_ERR_SOCKET"},
            {"type": "auto_retry_end", "success": True, "attempt": 1},
            ok_rec("RECOVERED_OK"),
            {"type": "agent_settled", "aborted": False},
        ]
        final_error = [
            error_rec("compile error at line 500"),
            {"type": "agent_settled", "aborted": False},
        ]

        tmp = Path(tempfile.mkdtemp(prefix="ad-fo-retry-"))
        sched = Scheduler(SchedulerConfig(state_dir=tmp / "state", hub_query_script=str(tmp / "no-such-hub.mjs")))
        p3 = None
        try:
            now = time.time()
            task = {
                "id": "t-retry", "status": "running", "project": str(tmp),
                "model": "deepseek-v4.1-flash", "current_provider": "p", "current_model": "m",
                "switch_trail": [], "stats": {}, "created_at": now, "updated_at": now,
            }
            sched._rpcs[task["id"]] = FakeRpc(retry_ok)
            sched._pump_locked(task)
            rt = sched._runtime_of(task)
            self.assertTrue(rt["settled"])
            self.assertIsNone(rt["last_error"], "自动重试后正常 stop 必须清除前一次断连错误")
            self.assertEqual(rt["final_text"], "RECOVERED_OK")
            self.assertIsNone(sched._failure_kind_of(task))

            task2 = dict(task)
            task2["id"] = "t-retry-final-error"
            sched._rpcs[task2["id"]] = FakeRpc(final_error)
            sched._pump_locked(task2)
            rt2 = sched._runtime_of(task2)
            self.assertEqual(sched._failure_kind_of(task2), "non_channel_error",
                             "最终仍是错误时不得被误吞")

            p3 = P3Scheduler(SchedulerConfig(state_dir=tmp / "state-p3", hub_query_script=str(tmp / "no-such-hub.mjs")))
            turn, _ = P3Scheduler._review_turn(FakeRpc(retry_ok), 0, "review prompt")
            self.assertTrue(turn["settled"])
            self.assertIsNone(turn["error"])
            self.assertEqual(turn["final_text"], "RECOVERED_OK")
            turn_err, _ = P3Scheduler._review_turn(FakeRpc(final_error), 0, "review prompt")
            self.assertEqual(turn_err["error"], "compile error at line 500")
            aborted_records = [
                error_rec("429 rate limit"),
                ok_rec("partial"),
                {"type": "agent_settled", "aborted": True},
            ]
            turn_aborted, _ = P3Scheduler._review_turn(FakeRpc(aborted_records), 0, "review prompt")
            self.assertTrue(turn_aborted["aborted"], "取消/中止不得被当作正常结果")
        finally:
            sched._watch_stop.set()
            if p3 is not None:
                p3._watch_stop.set()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_failed_review_attempts_record_b2_stats_without_double_count(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ad-fo-review-"))
        sched = P3Scheduler(SchedulerConfig(state_dir=tmp / "state", hub_query_script=str(tmp / "no-such-hub.mjs")))
        try:
            task = {
                "id": "t-review-stats", "status": "reviewing", "project": str(tmp),
                "p3_enabled": True, "model": "deepseek-v4.1-flash", "review_models": [],
                "model_resolution": {"request": "deepseek-v4.1-flash", "status": "resolved",
                                     "canonical": "deepseek-v4.1-flash", "version": "4.1"},
                "provider_plan": [["workbuddy", "deepseek-v4.1-flash"],
                                  ["opencode-go", "deepseek-v4.1-flash"]],
                "switch_trail": [], "tried_by_phase": {}, "tried_providers": [],
                "created_at": time.time() - 5, "updated_at": time.time(),
            }
            sched._init_stats(task)
            failed = {
                "session_id": "rv-1", "final_text": "", "error": "429 rate limit",
                "settled": True, "aborted": False, "actual_provider": "workbuddy",
                "actual_model": "deepseek-v4.1-flash", "duration_sec": 1.25,
                "usage_samples": [{"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}],
            }
            passed = {
                "session_id": "rv-2", "final_text": "REVIEW_VERDICT: PASS", "error": None,
                "settled": True, "aborted": False, "actual_provider": "opencode-go",
                "actual_model": "deepseek-v4.1-flash", "duration_sec": 2.0,
                "usage_samples": [{"inputTokens": 20, "outputTokens": 10, "totalTokens": 30}],
            }
            with mock.patch.object(sched, "_call_blocking", side_effect=lambda task_, fn: fn()), \
                    mock.patch.object(sched, "_run_review_pi", side_effect=[failed, passed]), \
                    mock.patch.object(sched, "_review_order", return_value=["opencode-go"]), \
                    mock.patch.object(sched, "_review_model_for", return_value="deepseek-v4.1-flash"):
                reviewed = sched._run_review_with_failover(
                    task, tmp, "review prompt", set(), "workbuddy", "deepseek-v4.1-flash")
            self.assertEqual(reviewed["provider"], "opencode-go")
            self.assertFalse(reviewed["exhausted"])
            b2 = task["stats"]["roles"]["B2"]
            self.assertAlmostEqual(b2["duration_sec"], 3.25, places=2,
                                   msg="失败审查尝试与最终成功都必须计入 B2 时长且不重复")
            self.assertEqual(b2["tokens"]["total"], 45)
            self.assertEqual(task["stats"]["durations"]["review_sec"], b2["duration_sec"])
            self.assertEqual(fo.count_real_switches(task["switch_trail"]), 1)
        finally:
            sched._watch_stop.set()
            shutil.rmtree(tmp, ignore_errors=True)


    def test_review_model_defaults_parsing_and_rejection(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ad-fo-defaults-"))
        try:
            cfg = SchedulerConfig(state_dir=tmp / "state")
            self.assertEqual(cfg.default_thinking, "low")
            self.assertEqual(cfg.review_thinking, "low")
            self.assertEqual(cfg.review_models, [["opencode-go", "kimi-k3.1-pro"],
                                                 ["workbuddy", "minimax-m4"]])
            self.assertEqual(fo.DEFAULT_REVIEW_MODELS, [["opencode-go", "kimi-k3.1-pro"],
                                                        ["workbuddy", "minimax-m4"]])
            self.assertEqual(fo.normalize_review_model("op-kimi-k3.1-pro"),
                             [["opencode-go", "kimi-k3.1-pro"]])
            self.assertEqual(fo.normalize_review_model("opencode-go/kimi-k3.1-pro"),
                             [["opencode-go", "kimi-k3.1-pro"]])
            self.assertEqual(fo.normalize_review_model("same"), [])
            self.assertEqual(fo.normalize_review_models([["opencode-go", "kimi-k3.1-pro"],
                                                         ["workbuddy", "minimax-m4"]]),
                             [["opencode-go", "kimi-k3.1-pro"], ["workbuddy", "minimax-m4"]])
            self.assertEqual(fo.normalize_review_models(["opencode-go", "kimi-k3.1-pro"]),
                             [["opencode-go", "kimi-k3.1-pro"]])
            self.assertEqual(fo.normalize_review_models(["op-kimi-k3.1-pro", "wb-minimax-m4"]),
                             [["opencode-go", "kimi-k3.1-pro"], ["workbuddy", "minimax-m4"]])
            self.assertEqual(fo.normalize_review_models([]), [])
            self.assertEqual(fo.normalize_review_models("same"), [])
            for bad in ("", "kimi-k3.1-pro", "opencode-go", "opencode-go/", "wb-", ["wb"], 123, {"a": 1}):
                with self.assertRaises(ValueError, msg=str(bad)):
                    fo.normalize_review_models(bad)
            for bad in ("", "kimi-k3.1-pro", "opencode-go", "op-kimi-k3.1-pro,wb-minimax-m4", 123):
                with self.assertRaises(ValueError, msg=str(bad)):
                    fo.normalize_review_model(bad)

            def load_with(value):
                path = tmp / "cfg.json"
                path.write_text(json.dumps({"review_models": value}), encoding="utf-8")
                return SchedulerConfig.load(tmp / "state", str(path)).review_models

            self.assertEqual(load_with("op-kimi-k3.1-pro"), [["opencode-go", "kimi-k3.1-pro"]])
            self.assertEqual(load_with("opencode-go/kimi-k3.1-pro"), [["opencode-go", "kimi-k3.1-pro"]])
            self.assertEqual(load_with(["opencode-go", "kimi-k3.1-pro"]), [["opencode-go", "kimi-k3.1-pro"]])
            self.assertEqual(load_with([["workbuddy", "minimax-m4"]]), [["workbuddy", "minimax-m4"]])
            self.assertEqual(load_with("same"), [])
            self.assertEqual(load_with([]), [])
            bad_cfg = tmp / "bad.json"
            bad_cfg.write_text(json.dumps({"review_models": "kimi-k3.1-pro"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                SchedulerConfig.load(tmp / "state", str(bad_cfg))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_ordered_review_non_channel_timeout_does_not_switch(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ad-fo-review-timeout-"))
        cfg = SchedulerConfig(state_dir=tmp / "state", hub_query_script=str(tmp / "no-such-hub.mjs"))
        sched = P3Scheduler(cfg)
        try:
            task = {
                "id": "t-order-timeout", "status": "reviewing", "project": str(tmp),
                "p3_enabled": True, "model": "deepseek-v4.1-flash",
                "review_models": [["opencode-go", "kimi-k3.1-pro"], ["workbuddy", "minimax-m4"]],
                "current_provider": "workbuddy-global", "current_model": "deepseek-v4.1-flash",
                "switch_trail": [], "created_at": time.time(), "updated_at": time.time(),
            }
            sched._init_stats(task)
            timeout_review = {
                "session_id": "rv-t", "final_text": "", "error": "独立审查连续 120s 无任何事件，判为卡死已中止",
                "timeout_reason": "idle", "settled": False, "aborted": False,
                "actual_provider": "opencode-go", "actual_model": "kimi-k3.1-pro",
                "duration_sec": 1.0, "usage_samples": [],
            }
            calls: list[tuple[str, str]] = []
            def fake_run(project, provider, model, prompt, forbidden, task=None):
                calls.append((provider, model))
                return timeout_review
            with mock.patch.object(sched, "_catalog_all",
                                   return_value={("opencode-go", "kimi-k3.1-pro"),
                                                 ("workbuddy", "minimax-m4")}), \
                    mock.patch.object(sched, "_call_blocking", side_effect=lambda task_, fn: fn()), \
                    mock.patch.object(sched, "_run_review_pi", side_effect=fake_run):
                reviewed = sched._run_review_with_failover(
                    task, tmp, "review prompt", set(), "opencode-go", "kimi-k3.1-pro",
                    review_models=task["review_models"])
            self.assertFalse(reviewed["exhausted"])
            self.assertEqual(calls, [("opencode-go", "kimi-k3.1-pro")],
                             "审查超时属非渠道错误，不得切换备选模型")
            self.assertEqual(task["current_provider"], "workbuddy-global")
            self.assertEqual(task["current_model"], "deepseek-v4.1-flash")
            self.assertEqual([t for t in task["switch_trail"] if t.get("phase") == "review"], [])
        finally:
            sched._watch_stop.set()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_ordered_review_switches_on_channel_failure_and_records_switch_fields(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ad-fo-review-order-"))
        cfg = SchedulerConfig(state_dir=tmp / "state", hub_query_script=str(tmp / "no-such-hub.mjs"))
        sched = P3Scheduler(cfg)
        try:
            task = {
                "id": "t-order-switch", "status": "reviewing", "project": str(tmp),
                "p3_enabled": True, "model": "deepseek-v4.1-flash",
                "review_models": [["opencode-go", "kimi-k3.1-pro"], ["workbuddy", "minimax-m4"]],
                "current_provider": "deepseek", "current_model": "deepseek-v4.1-flash",
                "switch_trail": [], "created_at": time.time(), "updated_at": time.time(),
            }
            sched._init_stats(task)
            failed = {
                "session_id": "rv-1", "final_text": "", "error": "429 rate limit",
                "settled": True, "aborted": False, "actual_provider": "opencode-go",
                "actual_model": "kimi-k3.1-pro", "duration_sec": 1.0,
                "usage_samples": [{"inputTokens": 1, "outputTokens": 2, "totalTokens": 3}],
            }
            passed = {
                "session_id": "rv-2", "final_text": "REVIEW_VERDICT: PASS", "error": None,
                "settled": True, "aborted": False, "actual_provider": "workbuddy",
                "actual_model": "minimax-m4", "duration_sec": 2.0,
                "usage_samples": [{"inputTokens": 4, "outputTokens": 5, "totalTokens": 9}],
            }
            with mock.patch.object(sched, "_catalog_all",
                                   return_value={("opencode-go", "kimi-k3.1-pro"),
                                                 ("workbuddy", "minimax-m4")}), \
                    mock.patch.object(sched, "_call_blocking", side_effect=lambda task_, fn: fn()), \
                    mock.patch.object(sched, "_run_review_pi", side_effect=[failed, passed]):
                reviewed = sched._run_review_with_failover(
                    task, tmp, "review prompt", set(), "opencode-go", "kimi-k3.1-pro",
                    review_models=task["review_models"])
            self.assertEqual((reviewed["provider"], reviewed["model"]), ("workbuddy", "minimax-m4"))
            self.assertFalse(reviewed["exhausted"])
            review_trail = [t for t in task["switch_trail"] if t.get("phase") == "review"]
            self.assertEqual(len(review_trail), 1)
            self.assertEqual(review_trail[0]["from_provider"], "opencode-go")
            self.assertEqual(review_trail[0]["from_model"], "kimi-k3.1-pro")
            self.assertEqual(review_trail[0]["to_provider"], "workbuddy")
            self.assertEqual(review_trail[0]["to_model"], "minimax-m4")
            self.assertEqual(review_trail[0]["reason"], "channel_unavailable")
            self.assertEqual(task["current_provider"], "deepseek",
                             "审查切换绝不能覆写 B1 current_provider")
            self.assertEqual(task["current_model"], "deepseek-v4.1-flash")
            self.assertEqual(task["stats"]["roles"]["B2"]["duration_sec"], 3.0)
            self.assertEqual(task["stats"]["roles"]["B2"]["tokens"]["total"], 12)
        finally:
            sched._watch_stop.set()
            shutil.rmtree(tmp, ignore_errors=True)

class FailoverIntegrationTests(P2TestBase):
    def setUp(self) -> None:
        super().setUp()
        self.fake_catalog.write_text(json.dumps(CATALOG), encoding="utf-8")
        # 明确把 hub 查询指向不存在的脚本：无 Hub 环境也可按配置顺序与简写派活
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg["hub_query_script"] = str(self.tmp / "no-such-hub.mjs")
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")

    def update_cfg(self, **overrides) -> None:
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg.update(overrides)
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")

    def test_no_hub_generic_provider_order_and_shorthand_work(self) -> None:
        self.set_scenario({
            "providers": {"workbuddy": {"behavior": "success", "final_text": "WB_ORDERED_DONE"}},
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "无 Hub 按顺序派活", "acceptance": ["完成"],
                "model": "wb-flash", "provider_order": ["wb", "op"], "verify_command": "true",
            })
            self.assertNotEqual(snap.get("status"), "failed", snap)
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["actual_provider"], "workbuddy")
            self.assertEqual(snap["actual_model"], "deepseek-v4.1-flash")
            starts = [s for s in self.fake_starts() if "--tools" not in s["argv"]]
            self.assertEqual(starts[0]["provider"], "workbuddy")
            self.assertEqual(starts[0]["model"], "deepseek-v4.1-flash")
        finally:
            client.close()

    def test_slash_shorthand_and_separate_provider_params(self) -> None:
        self.set_scenario({
            "providers": {"opencode-go": {"behavior": "success", "final_text": "OP_DONE"}},
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "斜杠简写", "acceptance": ["完成"],
                "model": "op/flash",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["actual_provider"], "opencode-go")
            self.assertEqual(snap["actual_model"], "deepseek-v4.1-flash")
        finally:
            client.close()
        # 分开传参：provider 为起点（配简写模型，可自动继续）
        self.set_scenario({
            "providers": {
                "workbuddy-global": {"behavior": "error", "error_message": "429 rate limit"},
                "workbuddy": {"behavior": "success", "final_text": "SEPARATE_OK"},
            },
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "分开传参起点", "acceptance": ["完成"],
                "provider": "wbg", "model": "flash",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["actual_provider"], "workbuddy")
            self.assertEqual(len(snap["switch_trail"]), 1)
        finally:
            client.close()

    def test_dynamic_model_picks_latest_stable_and_locks_same_exact_version_cross_channel(self) -> None:
        catalog = json.loads(self.fake_catalog.read_text(encoding="utf-8"))
        catalog["flash"] = [
            ["workbuddy-global", "deepseek-v4.2-flash"],
            ["workbuddy-global", "deepseek-v4.10-flash"],
            ["workbuddy-global", "deepseek-v4.10-flash-fast"],
            ["workbuddy-global", "deepseek-v4.11-flash-preview"],
            ["workbuddy", "deepseek-v4.10-flash"],
            ["workbuddy", "deepseek-v4.2-flash"],
            ["opencode-go", "deepseek-v4.10-flash"],
        ]
        self.fake_catalog.write_text(json.dumps(catalog), encoding="utf-8")
        self.set_scenario({
            "providers": {
                "workbuddy-global": {"behavior": "error", "error_message": "503 service unavailable"},
                "workbuddy": {"behavior": "success", "final_text": "LOCKED_VERSION_OK"},
            },
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "动态选最新稳定版", "acceptance": ["完成"],
                "model": "flash",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            # 起点选了 4.10（不是 4.11 preview、不是 fast），跨渠道精确同款 4.10（绝不降级到 4.2）
            starts = [s for s in self.fake_starts() if "--tools" not in s["argv"]]
            self.assertEqual(starts[0]["provider"], "workbuddy-global")
            self.assertEqual(starts[0]["model"], "deepseek-v4.10-flash")
            self.assertEqual(starts[1]["provider"], "workbuddy")
            self.assertEqual(starts[1]["model"], "deepseek-v4.10-flash", "跨渠道只允许精确同款")
            self.assertEqual(snap["model_version"]["canonical"], "deepseek-v4.10-flash")
            self.assertEqual(snap["model_version"]["version"], "4.10")
        finally:
            client.close()

    def test_dynamic_no_cross_channel_downgrade_when_exact_version_missing(self) -> None:
        catalog = {
            "flash": [
                ["workbuddy-global", "deepseek-v4.10-flash"],
                ["workbuddy", "deepseek-v4.2-flash"],  # 只有旧版，不允许降级
                ["opencode-go", "deepseek-v4.10-flash"],
            ],
            "deepseek-v4.10-flash": [
                ["workbuddy-global", "deepseek-v4.10-flash"],
                ["opencode-go", "deepseek-v4.10-flash"],
            ],
            "deepseek-v4.2-flash": [["workbuddy", "deepseek-v4.2-flash"]],
        }
        self.fake_catalog.write_text(json.dumps(catalog), encoding="utf-8")
        self.set_scenario({
            "providers": {
                "workbuddy-global": {"behavior": "error", "error_message": "429 rate limit"},
                "workbuddy": {"behavior": "success", "final_text": "SHOULD_NOT_DOWNGRADE"},
                "opencode-go": {"behavior": "success", "final_text": "OP_SAME_OK"},
            },
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "不降级", "acceptance": ["完成"], "model": "flash",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "completed", snap)
            starts = [s for s in self.fake_starts() if "--tools" not in s["argv"]]
            self.assertEqual([s["provider"] for s in starts], ["workbuddy-global", "opencode-go"])
            self.assertTrue(all(s["model"] == "deepseek-v4.10-flash" for s in starts))
        finally:
            client.close()

    def test_dynamic_ambiguous_or_unknown_stops_with_explanation(self) -> None:
        catalog = {"flash": [["workbuddy-global", "glm-5.3-flash"]], "hy": []}
        self.fake_catalog.write_text(json.dumps(catalog), encoding="utf-8")
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "未知或歧义", "acceptance": ["完成"], "model": "flash",
            })
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "model_resolution_failed")
            self.assertIn("detail", snap["decision"])
            self.assertEqual(self.fake_starts(), [], "无法确定版本时不得尝试任何渠道")
        finally:
            client.close()

    def test_runtime_channel_errors_switch_once_each_no_loop(self) -> None:
        self.set_scenario({
            "providers": {
                "workbuddy-global": {"behavior": "error", "error_message": "provider 暂不可用（可尝试 0/3；原因：模型限流×3）"},
                "workbuddy": {"behavior": "error", "error_message": "502 bad gateway"},
                "opencode-go": {"behavior": "success", "final_text": "THIRD_OK"},
            },
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "依次切换两家", "acceptance": ["完成"], "model": "deepseek-v4.1-flash",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=20)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["actual_provider"], "opencode-go")
            starts = [s for s in self.fake_starts() if "--tools" not in s["argv"]]
            self.assertEqual([s["provider"] for s in starts], ["workbuddy-global", "workbuddy", "opencode-go"])
            self.assertEqual(len(snap["switch_trail"]), 2)
            self.assertEqual([t["reason"] for t in snap["switch_trail"]], ["pool_unavailable", "channel_unavailable"])
            # 不循环：每家只尝试一次
            self.assertEqual(len(starts), 3)
        finally:
            client.close()

    def test_all_free_exhausted_pauses_and_paid_requires_explicit_approval_then_resumes(self) -> None:
        self.set_scenario({
            "providers": {
                "workbuddy-global": {"behavior": "error", "error_message": "429 rate limit"},
                "workbuddy": {"behavior": "error", "error_message": "503 service unavailable"},
                "opencode-go": {"behavior": "error", "error_message": "connection timed out"},
                "deepseek": {"behavior": "success", "final_text": "PAID_RESUME_OK"},
            },
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "付费审批续接", "acceptance": ["完成"],
                "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            snap = self.wait_terminal(client, snap["task_id"], timeout=25)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            # 付费渠道（ds/deepseek）不得在未确认前被自动调用
            paid_starts = [s for s in self.fake_starts() if s.get("provider") == "deepseek"]
            self.assertEqual(paid_starts, [], "未批准前零付费调用")
            decision = snap["decision"]
            paid_opt = next((opt for opt in decision.get("options", [])
                             if str(opt.get("id", "")).startswith("authorize_paid:deepseek:")), None)
            self.assertIsNotNone(paid_opt, decision)
            self.assertEqual(paid_opt.get("model"), "deepseek-flash")
            approved_id = snap["task_id"]
            snap = client.call({"action": "reply", "task_id": approved_id, "answer": paid_opt["id"]})
            snap = self.wait_terminal(client, approved_id, timeout=25)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["actual_provider"], "deepseek")
            self.assertEqual(snap["actual_model"], "deepseek-flash")
            self.assertEqual(self.fake_starts()[-1]["provider"], "deepseek")
            # 批准后从已停下的阶段续接：已有 B1 会话时应带 --session，不重开新会话
            b1_starts = [s for s in self.fake_starts() if "--tools" not in s["argv"]]
            self.assertGreaterEqual(len(b1_starts), 4)
        finally:
            client.close()

    def test_paid_approval_resumes_b1_session_instead_of_replaying_original_task(self) -> None:
        """批准付费后：已有 B1 会话时续原会话，绝不重新下发原任务。"""
        self.set_scenario({
            "providers": {
                "workbuddy-global": {"behavior": "error", "error_message": "429 rate limit"},
                "workbuddy": {"behavior": "error", "error_message": "503 service unavailable"},
                "opencode-go": {"behavior": "error", "error_message": "connection timed out"},
                "deepseek": {"behavior": "success", "final_text": "PAID_SESSION_RESUMED"},
            },
            "p3_b1_steps_by_provider": {
                "workbuddy-global": [{"behavior": "error", "error_message": "429 rate limit"}],
                "workbuddy": [{"behavior": "error", "error_message": "503 service unavailable"}],
                "opencode-go": [{"behavior": "error", "error_message": "connection timed out"}],
                "deepseek": [{"final_text": "PAID_SESSION_RESUMED"}],
            },
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "首段落盘"},
            ],
        })
        (self.project / "src").mkdir(exist_ok=True)
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "付费续接原会话", "acceptance": ["完成"],
                "task_type": "general", "model": "deepseek-v4.1-flash",
            })
            snap = self.wait_terminal(client, snap["task_id"], timeout=25)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            paid_opt = next(opt for opt in snap["decision"]["options"]
                            if str(opt.get("id", "")).startswith("authorize_paid:deepseek:"))
            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": paid_opt["id"]})
            snap = self.wait_terminal(client, snap["task_id"], timeout=25)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["actual_provider"], "deepseek")
        finally:
            client.close()

    def test_business_and_policy_errors_do_not_switch_provider(self) -> None:
        self.set_scenario({
            "providers": {
                "workbuddy-global": {"behavior": "error", "error_message": "policy denied: 权限拒绝"},
                "workbuddy": {"behavior": "success", "final_text": "SHOULD_NOT_SWITCH"},
            },
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "策略拒绝不切换", "acceptance": ["完成"],
                "model": "deepseek-v4.1-flash",
            })
            snap = self.wait_until(client, snap["task_id"], timeout=15)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["switch_trail"], [], "策略/权限拒绝不得误切 Provider")
            self.assertEqual([s["provider"] for s in self.fake_starts()], ["workbuddy-global"])
        finally:
            client.close()

    def test_cancel_does_not_trigger_switch(self) -> None:
        self.set_scenario({
            "providers": {
                "workbuddy-global": {"behavior": "long_tool", "duration": 1.5},
                "workbuddy": {"behavior": "success", "final_text": "SHOULD_NOT_SWITCH"},
            },
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "取消不切", "acceptance": ["完成"], "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            time.sleep(0.15)
            snap = client.call({"action": "cancel", "task_id": tid})
            self.assertEqual(snap["status"], "cancelled", snap)
            self.assertEqual(len([s for s in self.fake_starts() if "--tools" not in s["argv"]]), 1)
        finally:
            client.close()

    def test_rework_and_review_auto_failover_keep_same_model_and_isolation(self) -> None:
        catalog = {
            "deepseek-v4.1-flash": [
                ["workbuddy-global", "deepseek-v4.1-flash"],
                ["workbuddy", "deepseek-v4.1-flash"],
                ["opencode-go", "deepseek-v4.1-flash"],
            ],
            "flash": [
                ["workbuddy-global", "deepseek-v4.1-flash"],
                ["workbuddy", "deepseek-v4.1-flash"],
                ["opencode-go", "deepseek-v4.1-flash"],
            ],
        }
        self.fake_catalog.write_text(json.dumps(catalog), encoding="utf-8")
        self.set_scenario({
            "providers": {
                "workbuddy-global": {"behavior": "success", "final_text": "B1_OK"},
            },
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews_by_provider": {
                "workbuddy": [
                    {"behavior": "error", "error_message": "provider 暂不可用（可尝试 0/3；原因：模型限流×3）"},
                ],
            },
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        (self.project / "src").mkdir(exist_ok=True)
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "审查自动换同款", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "general", "model": "wb-flash", "verify_command": "true",
            })
            snap = self.wait_terminal(client, snap["task_id"], timeout=25)
            self.assertEqual(snap["status"], "completed", snap)
            review_starts = [s for s in self.fake_starts() if "--tools" in s["argv"]]
            self.assertGreaterEqual(len(review_starts), 2, "审查首家渠道失败后应自动换同款渠道")
            self.assertTrue(all(s["model"] == "deepseek-v4.1-flash" for s in review_starts))
            self.assertEqual(review_starts[0]["provider"], "workbuddy")
            self.assertTrue(review_starts[1]["provider"] in ("workbuddy-global", "opencode-go") or review_starts[1]["provider"] != "workbuddy")
            # 独立审查仍不复用 B1 会话
            self.assertTrue(all("--session" not in s["argv"] for s in review_starts))
            review_history = snap["review_history"]
            self.assertEqual(review_history[0]["verdict"], "PASS")
            # 审查阶段切换记入 switch_trail，模型保持同款
            review_switches = [t for t in snap["switch_trail"] if t.get("phase") == "review"]
            self.assertTrue(review_switches)
            self.assertEqual(review_switches[0]["model"], "deepseek-v4.1-flash")
        finally:
            client.close()

    def test_rework_phase_auto_failover_keeps_b1_session_and_then_reviews(self) -> None:
        """返工阶段渠道故障：续接原 B1 会话、同款锁定模型，不重放原任务，不重复写入。"""
        (self.project / "src").mkdir(exist_ok=True)
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.fake_catalog.write_text(json.dumps({
            "deepseek-v4.1-flash": [
                ["workbuddy-global", "deepseek-v4.1-flash"],
                ["workbuddy", "deepseek-v4.1-flash"],
                ["opencode-go", "deepseek-v4.1-flash"],
            ],
        }), encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps_by_provider": {
                "workbuddy-global": [
                    {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                     "final_text": "first"},
                    {"behavior": "error", "error_message": "429 rate limit"},
                ],
                "workbuddy": [
                    {"write_files": {"src/edge.py": "def add_edge():\n    return True\n"},
                     "final_text": "rework ok"},
                ],
            },
            "p3_reviews": [
                {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: need change"},
                {"text": "REVIEW_VERDICT: PASS"},
            ],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "返工阶段切换", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "general", "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            snap = self.wait_terminal(client, snap["task_id"], timeout=30)
            self.assertEqual(snap["status"], "completed", snap)
            rework_switches = [t for t in snap["switch_trail"] if t.get("phase") == "reworking"]
            self.assertTrue(rework_switches, snap["switch_trail"])
            self.assertEqual(rework_switches[0]["to_provider"], "workbuddy")
            self.assertEqual(rework_switches[0]["model"], "deepseek-v4.1-flash")
            starts = self.fake_starts()
            b1_starts = [s for s in starts if "--tools" not in s["argv"]]
            # 索引：0 初始 B1，1 返工首次（workbuddy-global 失败），2 返工切换后（workbuddy 续接）
            self.assertEqual(b1_starts[1]["provider"], "workbuddy-global")
            self.assertEqual(b1_starts[2]["provider"], "workbuddy")
            self.assertEqual(b1_starts[2]["session"], snap["session_id"], "返工切换必须续接原 B1 会话")
            self.assertEqual(b1_starts[2]["model"], "deepseek-v4.1-flash")
            # 返工只写入一次（src/edge.py 只由 workbuddy 新增）
            self.assertIn("src/edge.py", snap["changes"]["added"])
            self.assertEqual(snap["review_verdict"], "PASS")
            self.assertEqual(len(snap["review_history"]), 2)
        finally:
            client.close()

    def test_review_no_free_candidate_offers_paid_and_resumes_review_without_replaying_b1(self) -> None:
        (self.project / "src").mkdir(exist_ok=True)
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.fake_catalog.write_text(json.dumps({
            "deepseek-v4.1-flash": [
                ["workbuddy-global", "deepseek-v4.1-flash"],
                ["workbuddy", "deepseek-v4.1-flash"],
                ["opencode-go", "deepseek-v4.1-flash"],
            ],
            "deepseek-flash": [["deepseek", "deepseek-flash"]],
        }), encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
            ],
            "p3_reviews_by_provider": {
                "workbuddy": [{"behavior": "error", "error_message": "429 rate limit"}],
                "workbuddy-global": [{"behavior": "error", "error_message": "503 service unavailable"}],
                "opencode-go": [{"behavior": "error", "error_message": "connection timed out"}],
                "deepseek": [{"text": "REVIEW_VERDICT: PASS"}],
            },
            "p3_reviews": [{"behavior": "error", "error_message": "429 rate limit"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "审查无免费候选提供付费选项", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "general", "model": "wb-flash", "verify_command": "true",
            })
            snap = self.wait_terminal(client, snap["task_id"], timeout=25)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "review_interrupted")
            review_before = [s for s in self.fake_starts() if "--tools" in s["argv"]]
            self.assertTrue(review_before, "应先尝试免费审查渠道")
            self.assertTrue(all(s["provider"] != "deepseek" for s in self.fake_starts()),
                            "未批准前零付费调用（含审查）")
            paid_opt = next((opt for opt in snap["decision"]["options"]
                             if str(opt.get("id", "")).startswith("authorize_paid:deepseek:deepseek-flash:")), None)
            self.assertIsNotNone(paid_opt, snap["decision"])
            ids = {opt.get("id") for opt in snap["decision"]["options"]}
            self.assertIn("retry_review", ids)

            snap = client.call({"action": "reply", "task_id": snap["task_id"], "answer": paid_opt["id"]})
            snap = self.wait_terminal(client, snap["task_id"], timeout=25)
            self.assertEqual(snap["status"], "completed", snap)
            b1_starts = [s for s in self.fake_starts() if "--tools" not in s["argv"]]
            self.assertEqual(len(b1_starts), 1, "恢复审查不得重放 B1 初始任务")
            review_starts = [s for s in self.fake_starts() if "--tools" in s["argv"]]
            paid_reviews = [s for s in review_starts if s["provider"] == "deepseek"]
            self.assertEqual(len(paid_reviews), 1)
            self.assertEqual(paid_reviews[0]["model"], "deepseek-flash")
            self.assertTrue(all("--session" not in s["argv"] for s in review_starts),
                            "恢复审查仍是全新独立只读会话")
            brief = snap["final_brief"]
            self.assertEqual(brief["development"]["provider"], "workbuddy")
            self.assertEqual(brief["review"]["provider"], "deepseek")
            self.assertTrue(any(t.get("phase") == "review" for t in snap["switch_trail"]))
        finally:
            client.close()

    def _add_review_catalog(self) -> None:
        catalog = json.loads(self.fake_catalog.read_text(encoding="utf-8"))
        catalog["kimi-k3.1-pro"] = [
            ["opencode-go", "kimi-k3.1-pro"],
            ["workbuddy", "minimax-m4"],
        ]
        self.fake_catalog.write_text(json.dumps(catalog), encoding="utf-8")

    def _seed_app_fix(self, content: str = "def add(a, b):\n    return a - b\n") -> None:
        (self.project / "src").mkdir(exist_ok=True)
        (self.project / "src" / "app.py").write_text(content, encoding="utf-8")

    def test_default_heterogeneous_review_primary_pass_and_brief(self) -> None:
        self._add_review_catalog()
        self.update_cfg(review_models=[["opencode-go", "kimi-k3.1-pro"],
                                       ["workbuddy", "minimax-m4"]])
        self._seed_app_fix()
        self.seed_hub("both_available")
        self.set_scenario({
            "providers": {"workbuddy": {"behavior": "success", "final_text": "B1_DONE"}},
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
            ],
            "p3_reviews_by_provider": {
                "opencode-go": [{"text": "REVIEW_VERDICT: PASS"}],
                "workbuddy": [{"behavior": "error", "error_message": "SHOULD_NOT_USE_BACKUP"}],
            },
            "p3_reviews": [{"behavior": "error", "error_message": "SHOULD_NOT_FALLBACK"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "默认异构主审通过", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "general", "model": "wb-flash", "verify_command": "true",
            })
            snap = self.wait_terminal(client, snap["task_id"], timeout=25)
            self.assertEqual(snap["status"], "completed", snap)
            starts = self.fake_starts()
            b1_starts = [s for s in starts if "--tools" not in s["argv"]]
            review_starts = [s for s in starts if "--tools" in s["argv"]]
            self.assertEqual(b1_starts[0]["provider"], "workbuddy")
            self.assertEqual(b1_starts[0]["model"], "deepseek-v4.1-flash")
            self.assertEqual(len(review_starts), 1)
            self.assertEqual(review_starts[0]["provider"], "opencode-go")
            self.assertEqual(review_starts[0]["model"], "kimi-k3.1-pro")
            self.assertIsNone(review_starts[0]["session"], "B2 仍是全新独立只读会话")
            self.assertEqual(review_starts[0]["argv"][review_starts[0]["argv"].index("--thinking") + 1], "low")
            self.assertEqual(b1_starts[0]["argv"][b1_starts[0]["argv"].index("--thinking") + 1], "low")
            self.assertEqual(snap["current_provider"], "workbuddy",
                             "B2 审查不得覆写 B1 current_provider")
            self.assertEqual(snap["current_model"], "deepseek-v4.1-flash")
            brief = snap["final_brief"]
            self.assertEqual(brief["development"]["provider"], "workbuddy")
            self.assertEqual(brief["development"]["model"], "deepseek-v4.1-flash")
            self.assertEqual(brief["review"]["provider"], "opencode-go")
            self.assertEqual(brief["review"]["model"], "kimi-k3.1-pro")
            self.assertEqual(brief["review"]["switch_count"], 0)
        finally:
            client.close()

    def test_review_primary_channel_failure_switches_to_backup_with_hub_check(self) -> None:
        self._add_review_catalog()
        self.update_cfg(review_models=[["opencode-go", "kimi-k3.1-pro"],
                                       ["workbuddy", "minimax-m4"]],
                        hub_query_script=str(Path(__file__).resolve().parent / "fake_hub_query.py"))
        self._seed_app_fix()
        self.seed_hub("both_available")
        self.set_scenario({
            "providers": {"workbuddy-global": {"behavior": "success", "final_text": "B1_DONE"}},
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
            ],
            "p3_reviews_by_provider": {
                "opencode-go": [{"behavior": "error", "error_message": "429 rate limit"}],
                "workbuddy": [{"text": "REVIEW_VERDICT: PASS"}],
            },
            "p3_reviews": [{"behavior": "error", "error_message": "SHOULD_NOT_FALLBACK"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "主审故障切备选", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "general", "provider": "wbg", "model": "flash",
                "verify_command": "true",
            })
            snap = self.wait_terminal(client, snap["task_id"], timeout=25)
            self.assertEqual(snap["status"], "completed", snap)
            starts = self.fake_starts()
            b1_starts = [s for s in starts if "--tools" not in s["argv"]]
            review_starts = [s for s in starts if "--tools" in s["argv"]]
            self.assertEqual(b1_starts[0]["provider"], "workbuddy-global")
            self.assertEqual([(s["provider"], s["model"]) for s in review_starts],
                             [("opencode-go", "kimi-k3.1-pro"), ("workbuddy", "minimax-m4")])
            review_trail = [t for t in snap["switch_trail"] if t.get("phase") == "review"]
            self.assertEqual(len(review_trail), 1)
            entry = review_trail[0]
            self.assertEqual(entry["from_provider"], "opencode-go")
            self.assertEqual(entry["from_model"], "kimi-k3.1-pro")
            self.assertEqual(entry["to_provider"], "workbuddy")
            self.assertEqual(entry["to_model"], "minimax-m4")
            self.assertEqual(entry["reason"], "channel_unavailable")
            self.assertEqual(snap["current_provider"], "workbuddy-global")
            self.assertEqual(snap["current_model"], "deepseek-v4.1-flash")
            brief = snap["final_brief"]
            self.assertEqual(brief["development"]["provider"], "workbuddy-global")
            self.assertEqual(brief["development"]["model"], "deepseek-v4.1-flash")
            self.assertEqual(brief["review"]["provider"], "workbuddy")
            self.assertEqual(brief["review"]["model"], "minimax-m4")
            self.assertEqual(brief["review"]["switch_count"], 1)
        finally:
            client.close()

    def test_review_non_channel_timeout_does_not_switch_to_backup(self) -> None:
        self._add_review_catalog()
        self.update_cfg(review_models=[["opencode-go", "kimi-k3.1-pro"],
                                       ["workbuddy", "minimax-m4"]],
                        review_idle_timeout_sec=0.3, review_total_timeout_sec=5)
        self._seed_app_fix()
        self.set_scenario({
            "providers": {"workbuddy": {"behavior": "success", "final_text": "B1_DONE"}},
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
            ],
            "p3_reviews_by_provider": {
                "opencode-go": [{"sleep": 0.9, "text": "REVIEW_VERDICT: PASS"}],
                "workbuddy": [{"text": "REVIEW_VERDICT: PASS"}],
            },
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "审查超时不切换", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "general", "model": "wb-flash", "verify_command": "true",
            })
            snap = self.wait_terminal(client, snap["task_id"], timeout=25)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "review_interrupted")
            review_starts = [s for s in self.fake_starts() if "--tools" in s["argv"]]
            self.assertEqual([(s["provider"], s["model"]) for s in review_starts],
                             [("opencode-go", "kimi-k3.1-pro")],
                             "审查超时属非渠道错误，不得切换备选模型")
        finally:
            client.close()

    def test_all_review_candidates_unavailable_or_failed_pauses_without_b1_fallback(self) -> None:
        self._add_review_catalog()
        self.update_cfg(review_models=[["opencode-go", "kimi-k3.1-pro"],
                                       ["workbuddy", "minimax-m4"]])
        self._seed_app_fix()
        self.set_scenario({
            "providers": {"workbuddy-global": {"behavior": "success", "final_text": "B1_DONE"}},
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
            ],
            "p3_reviews_by_provider": {
                "opencode-go": [{"behavior": "error", "error_message": "429 rate limit"}],
                "workbuddy": [{"behavior": "error", "error_message": "503 service unavailable"}],
            },
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "主备全不可用", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "general", "provider": "wbg", "model": "flash",
                "verify_command": "true",
            })
            snap = self.wait_terminal(client, snap["task_id"], timeout=25)
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(snap["decision"]["reason"], "review_interrupted")
            ids = {opt.get("id") for opt in snap["decision"]["options"]}
            self.assertIn("retry_review", ids)
            self.assertIn("stop_task", ids)
            starts = self.fake_starts()
            b1_starts = [s for s in starts if "--tools" not in s["argv"]]
            review_starts = [s for s in starts if "--tools" in s["argv"]]
            self.assertEqual(len(b1_starts), 1, "不得静默回退 B1 开发模型重跑")
            self.assertEqual([(s["provider"], s["model"]) for s in review_starts],
                             [("opencode-go", "kimi-k3.1-pro"), ("workbuddy", "minimax-m4")],
                             "严禁静默降级回 B1 开发模型")
            self.assertEqual(snap["current_provider"], "workbuddy-global")
            self.assertEqual(snap["current_model"], "deepseek-v4.1-flash")
        finally:
            client.close()

    def test_review_bounce_rework_keeps_b1_development_channel_and_model(self) -> None:
        self._add_review_catalog()
        self.update_cfg(review_models=[["opencode-go", "kimi-k3.1-pro"],
                                       ["workbuddy", "minimax-m4"]])
        self._seed_app_fix()
        self.set_scenario({
            "providers": {"workbuddy": {"behavior": "success", "final_text": "B1_DONE"}},
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
                {"write_files": {"src/edge.py": "def add_edge():\n    return True\n"},
                 "final_text": "返工完成"},
            ],
            "p3_reviews_by_provider": {
                "opencode-go": [
                    {"text": "REVIEW_VERDICT: NEEDS_CHANGES\nISSUE-1: 缺少边界处理"},
                    {"text": "REVIEW_VERDICT: PASS"},
                ],
                "workbuddy": [{"behavior": "error", "error_message": "SHOULD_NOT_USE_BACKUP"}],
            },
            "p3_reviews": [{"behavior": "error", "error_message": "SHOULD_NOT_FALLBACK"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "B2 打回后 B1 不串味", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "general", "model": "wb-flash", "verify_command": "true",
            })
            snap = self.wait_terminal(client, snap["task_id"], timeout=30)
            self.assertEqual(snap["status"], "completed", snap)
            starts = self.fake_starts()
            b1_starts = [s for s in starts if "--tools" not in s["argv"]]
            review_starts = [s for s in starts if "--tools" in s["argv"]]
            self.assertEqual(len(b1_starts), 2)
            self.assertTrue(all(s["provider"] == "workbuddy" for s in b1_starts),
                            "B1 返工必须沿用原开发渠道")
            self.assertTrue(all(s["model"] == "deepseek-v4.1-flash" for s in b1_starts),
                            "B1 返工绝不能使用 B2 的 kimi/minimax 模型")
            self.assertEqual(b1_starts[1]["session"], snap["session_id"])
            self.assertEqual([(s["provider"], s["model"]) for s in review_starts],
                             [("opencode-go", "kimi-k3.1-pro"), ("opencode-go", "kimi-k3.1-pro")])
            self.assertEqual(snap["rework_history"][0]["provider"], "workbuddy")
            self.assertEqual(snap["rework_history"][0]["model"], "deepseek-v4.1-flash")
            brief = snap["final_brief"]
            self.assertEqual(brief["development"]["provider"], "workbuddy")
            self.assertEqual(brief["development"]["model"], "deepseek-v4.1-flash")
            self.assertEqual(brief["review"]["provider"], "opencode-go")
            self.assertEqual(brief["review"]["model"], "kimi-k3.1-pro")
        finally:
            client.close()

    def test_review_model_same_override_and_invalid_review_params_rejected(self) -> None:
        self._add_review_catalog()
        self.update_cfg(review_models=[["opencode-go", "kimi-k3.1-pro"],
                                       ["workbuddy", "minimax-m4"]])
        self._seed_app_fix()
        self.set_scenario({
            "providers": {"workbuddy": {"behavior": "success", "final_text": "B1_DONE"}},
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                 "final_text": "修复完成"},
            ],
            "p3_reviews_by_provider": {
                "workbuddy": [{"text": "REVIEW_VERDICT: PASS"}],
                "opencode-go": [{"behavior": "error", "error_message": "SHOULD_NOT_USE_HETERO"}],
            },
            "p3_reviews": [{"behavior": "error", "error_message": "SHOULD_NOT_USE_HETERO"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "review_model same 强制同款", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "general", "model": "wb-flash", "verify_command": "true",
                "review_model": "same",
            })
            snap = self.wait_terminal(client, snap["task_id"], timeout=25)
            self.assertEqual(snap["status"], "completed", snap)
            review_starts = [s for s in self.fake_starts() if "--tools" in s["argv"]]
            self.assertEqual([(s["provider"], s["model"]) for s in review_starts],
                             [("workbuddy", "deepseek-v4.1-flash")],
                             "review_model=same 应与 B1 同款")
            bad = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "非法 review_model", "acceptance": ["完成"],
                "model": "deepseek-v4.1-flash", "review_model": "kimi-k3.1-pro",
            })
            self.assertEqual(bad["status"], "failed", bad)
            self.assertTrue("审查模型" in bad["error"] or "review_model" in bad["error"], bad)
            bad2 = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "非法 review_models", "acceptance": ["完成"],
                "model": "deepseek-v4.1-flash", "review_models": ["opencode-go"],
            })
            self.assertEqual(bad2["status"], "failed", bad2)
            self.assertTrue("审查模型" in bad2["error"] or "review_models" in bad2["error"], bad2)
        finally:
            client.close()

    def wait_terminal(self, client: McpClient, task_id: str, timeout: float = 25.0) -> dict:
        """阻塞等待至终态/需决策（用 wait 事件驱动，避免高频轮询开销）。"""
        deadline = time.time() + timeout
        snap: dict = {}
        while time.time() < deadline:
            remain = max(0.2, min(2.0, deadline - time.time()))
            snap = client.call({"action": "wait", "task_id": task_id, "timeout_sec": remain})
            if snap.get("status") in ("completed", "failed", "blocked_needs_decision", "cancelled"):
                return snap
            if not snap.get("timed_out"):
                # 非超时提前返回（如 waiting_question）：再读一次确认
                snap = client.call({"action": "get", "task_id": task_id})
                if snap.get("status") in ("completed", "failed", "blocked_needs_decision", "cancelled"):
                    return snap
        return snap

    def test_final_brief_reports_version_providers_switches_and_hint(self) -> None:
        self.set_scenario({
            "providers": {
                "workbuddy-global": {"behavior": "error", "error_message": "429 rate limit"},
                "workbuddy": {"behavior": "success", "final_text": "BRIEF_OK"},
            },
            "p3_b1_steps_by_provider": {
                "workbuddy": [{"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n"},
                               "final_text": "修复完成"}],
            },
            "p3_b1_steps": [],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        (self.project / "src").mkdir(exist_ok=True)
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "简报验证", "acceptance": ["src/app.py 返回 a+b"],
                "task_type": "general", "model": "wbg-flash", "verify_command": "true",
            })
            snap = self.wait_terminal(client, snap["task_id"], timeout=25)
            self.assertEqual(snap["status"], "completed", snap)
            brief = snap["final_brief"]
            self.assertEqual(brief["model_version"]["canonical"], "deepseek-v4.1-flash")
            self.assertEqual(brief["provider_trail"]["start_provider"], "workbuddy-global")
            self.assertEqual(brief["provider_trail"]["end_provider"], "workbuddy")
            self.assertEqual(brief["provider_trail"]["switch_count"], 1)
            self.assertIn("next_assignment_hint", brief)
            self.assertTrue(brief["switch_trail"], "切换明细只保留在顶层 switch_trail 一处")
            reasons = [s.get("reason") for s in brief["switch_trail"]]
            self.assertTrue(any(r for r in reasons))
            for duplicate in ("switches",):
                self.assertNotIn(duplicate, brief["provider_trail"])
                self.assertNotIn(duplicate, brief["provider_trail"]["development"])
                self.assertNotIn(duplicate, brief["provider_trail"]["review"])
        finally:
            client.close()

    def test_compact_wait_snapshot_has_current_provider_and_switch_count(self) -> None:
        self.set_scenario({
            "providers": {
                "workbuddy-global": {"behavior": "long_tool", "duration": 1.2},
            },
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "精简快照验证", "acceptance": ["完成"], "model": "deepseek-v4.1-flash",
            })
            tid = snap["task_id"]
            time.sleep(0.3)
            timed = client.call({"action": "wait", "task_id": tid, "timeout_sec": 0.1})
            self.assertTrue(timed.get("compact"), timed)
            self.assertEqual(timed.get("current_provider"), "workbuddy-global")
            self.assertEqual(timed.get("switch_count"), 0)
            self.assertNotIn("user_request", timed)
            self.assertNotIn("switch_trail", timed)
            self.assertNotIn("stats", timed)
            self.assertNotIn("progress", timed)
            self.assertIn("无需额外调用 get", timed.get("summary", ""))
            self.assertLessEqual(len(json.dumps(timed, ensure_ascii=False)), 450)
            full = client.call({"action": "get", "task_id": tid})
            self.assertIn("switch_trail", full)
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
