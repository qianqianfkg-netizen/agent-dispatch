#!/usr/bin/env python3
"""Deterministic P2 scheduler acceptance tests (fake Pi + isolated Hub sandbox)."""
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

ROOT = Path(__file__).resolve().parent.parent
HUB = Path("/Users/qianqian/Workspace/plugins/pi-workbuddy-hub")
MCP_SERVER = ROOT / "src" / "agent_dispatch" / "mcp_server.py"
FAKE_PI = ROOT / "tests" / "fake_pi.py"
PY = sys.executable

DEFAULT_CATALOG = {
    "deepseek-v4.1-flash": [
        ["workbuddy-global", "deepseek-v4.1-flash"],
        ["workbuddy", "deepseek-v4.1-flash"],
        ["opencode-go", "deepseek-v4.1-flash"],
    ],
    "deepseek-flash": [["deepseek", "deepseek-flash"]],
    "deepseek-v4-pro": [
        ["workbuddy", "deepseek-v4-pro"],
        ["opencode-go", "deepseek-v4-pro"],
    ],
}


class McpClient:
    def __init__(self, env: dict[str, str], state_dir: Path, config_path: Path):
        self.proc = subprocess.Popen(
            [PY, str(MCP_SERVER), "--state-dir", str(state_dir), "--config", str(config_path)],
            cwd=str(ROOT), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        self.rid = 0
        self.request("initialize", {"protocolVersion": "2024-11-05"})

    def request(self, method: str, params: dict | None = None) -> dict:
        self.rid += 1
        msg = {"jsonrpc": "2.0", "id": self.rid, "method": method, "params": params or {}}
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("MCP server closed stdout")
            obj = json.loads(line)
            if obj.get("id") == self.rid:
                return obj

    def call(self, args: dict) -> dict:
        resp = self.request("tools/call", {"name": "agent_dispatch", "arguments": args})
        result = resp.get("result") or {}
        text = (result.get("content") or [{}])[0].get("text", "")
        return json.loads(text)

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass


class P2TestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="adp2-test-"))
        self.project = self.tmp / "project"
        self.project.mkdir()
        self.state_dir = self.tmp / "state"
        self.sessions_dir = self.tmp / "sessions"
        self.hub_data = self.tmp / "hub-data"
        self.hub_agent = self.tmp / "hub-agent"
        self.fake_dir = self.state_dir / "fake"
        self.fake_state = self.fake_dir / "fake-state"
        self.fake_state.mkdir(parents=True, exist_ok=True)
        self.fake_log = self.fake_state / "fake-pi.log"
        self.fake_scenario = self.tmp / "fake-scenario.json"
        self.fake_catalog = self.tmp / "fake-catalog.json"
        self.pi_wrapper = self.tmp / "pi-wrapper.sh"
        self.pi_wrapper.write_text(f'#!/bin/sh\nexec {PY} {FAKE_PI} "$@"\n', encoding="utf-8")
        self.pi_wrapper.chmod(0o755)
        self.config_path = self.tmp / "config.json"
        self.config_path.write_text(json.dumps({
            "pi_bin": str(self.pi_wrapper),
            "session_dir": str(self.sessions_dir),
        }), encoding="utf-8")
        self.fake_catalog.write_text(json.dumps(DEFAULT_CATALOG), encoding="utf-8")
        self.set_scenario({})
        self.env = dict(os.environ)
        self.env.update({
            "WORKBUDDY_PLUGIN_DATA_DIR": str(self.hub_data),
            "PI_CODING_AGENT_DIR": str(self.hub_agent),
            "WORKBUDDY_AUTH_FILE": str(self.tmp / "no-desktop-auth"),
            "FAKE_PI_LOG": str(self.fake_log),
            "FAKE_PI_STATE_DIR": str(self.fake_state),
            "FAKE_PI_SCENARIO": str(self.fake_scenario),
            "FAKE_PI_CATALOG": str(self.fake_catalog),
        })
        # 模拟 Pi 本地目录显示名（可信版本证据）；缺证据/漂移由专门用例覆盖。
        self.hub_agent.mkdir(parents=True, exist_ok=True)
        (self.hub_agent / "models-store.json").write_text(json.dumps({
            "deepseek": {"models": [{"id": "deepseek-flash", "name": "DeepSeek V4.1 Flash"}]},
        }), encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_scenario(self, scenario: dict) -> None:
        self.fake_scenario.write_text(json.dumps(scenario), encoding="utf-8")

    def seed_hub(self, mode: str) -> None:
        code = f"""
import {{ saveBookAccount }} from '{(HUB / 'src' / 'accounts.ts').as_posix()}'
import {{ recordProbeFailure }} from '{(HUB / 'src' / 'pool-store.ts').as_posix()}'
const mode = {json.dumps(mode)}
const now = Date.now()
const retry = now + 24 * 3600 * 1000
const mk = (uid, domain) => saveBookAccount({{ accessToken: 't-' + uid, refreshToken: 'r-' + uid,
  expiresAtMs: now + 30 * 86400000, domain, uid, nickname: uid }})
const globals = ['g1','g2','g3'].map(u => mk(u, 'www.workbuddy.ai'))
const cns = ['c1','c2','c3'].map(u => mk(u, 'workbuddy.cn'))
if (mode === 'global_unavailable' || mode === 'all_unavailable') {{
  for (const id of globals) recordProbeFailure({{ id, domain: 'www.workbuddy.ai' }},
    {{ scope: 'account', outcome: 'out-of-credit', atMs: now - 1000, retryAtMs: retry, retryBasis: 'upstream' }})
}}
if (mode === 'all_unavailable') {{
  for (const id of cns) recordProbeFailure({{ id, domain: 'workbuddy.cn' }},
    {{ scope: 'account', outcome: 'out-of-credit', atMs: now - 1000, retryAtMs: retry, retryBasis: 'upstream' }})
}}
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", code], cwd=str(self.tmp), env=self.env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, f"seed hub failed: {proc.stderr}")

    def fake_starts(self) -> list[dict]:
        if not self.fake_log.exists():
            return []
        entries = [json.loads(line) for line in self.fake_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [entry for entry in entries if entry.get("event") == "start"]

    def fake_prompts(self) -> list[dict]:
        if not self.fake_log.exists():
            return []
        entries = [json.loads(line) for line in self.fake_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [entry for entry in entries if entry.get("event") == "prompt"]

    def wait_until(self, client: McpClient, task_id: str, timeout: float = 10.0) -> dict:
        deadline = time.time() + timeout
        snap = {}
        while time.time() < deadline:
            snap = client.call({"action": "wait", "task_id": task_id, "timeout_sec": 2})
            if snap.get("status") not in ("running", "switching", "created"):
                return snap
        self.fail(f"task did not settle: {snap}")


class P2SchedulerTests(P2TestBase):
    def test_first_provider_pool_unavailable_second_succeeds_single_dispatch(self) -> None:
        self.seed_hub("global_unavailable")
        self.set_scenario({
            "write_file": "write-target.txt",
            "providers": {"workbuddy": {"behavior": "success", "final_text": "任务完成 P2"}},
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "请写文件并完成任务", "acceptance": ["write-target.txt 有一行 write"],
                "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            self.assertNotEqual(snap.get("status"), "failed", snap)
            task_id = snap["task_id"]
            self.assertIn(task_id, snap.get("display_hint", ""), "dispatch 必须提示第一时间展示 task_id")
            self.assertIn("supervisor", snap)
            snap = self.wait_until(client, task_id)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertFalse(snap["timed_out"])
            self.assertEqual(snap["supervisor"]["recommended_action"], "done")
            self.assertEqual(snap["current_provider"], "workbuddy")
            self.assertEqual(snap["actual_provider"], "workbuddy")
            self.assertEqual(snap["actual_model"], "deepseek-v4.1-flash")
            self.assertEqual(snap["result"], "任务完成 P2")
            self.assertTrue(snap["session_id"])
            starts = self.fake_starts()
            b1_starts = [s for s in starts if "--tools" not in s["argv"]]
            self.assertEqual(len(b1_starts), 1, "A 只派一次，第一家不可用不应启动 Pi")
            self.assertEqual(b1_starts[0]["provider"], "workbuddy")
            self.assertEqual(b1_starts[0]["model"], "deepseek-v4.1-flash")
            self.assertEqual(len(starts), 2, "B1 + 独立只读审查（P3）")
            target = self.project / "write-target.txt"
            self.assertEqual(target.read_text(encoding="utf-8").splitlines(), ["write"])
            self.assertEqual(len(list(self.state_dir.glob("*.json"))), 1)
        finally:
            client.close()

    def test_runtime_switch_keeps_session_model_and_writes_once(self) -> None:
        self.seed_hub("both_available")
        self.set_scenario({
            "write_file": "write-target.txt",
            "providers": {
                "workbuddy-global": {"behavior": "write_then_fail"},
                "workbuddy": {"behavior": "success", "final_text": "续接完成"},
            },
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}],
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "原任务：写文件并完成", "acceptance": ["write-target.txt 有一行 write"],
                "model": "deepseek-v4.1-flash", "verify_command": "true",
            })
            task_id = snap["task_id"]
            snap = self.wait_until(client, task_id)
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["result"], "续接完成")
            self.assertEqual(snap["current_provider"], "workbuddy")
            self.assertEqual(snap["actual_provider"], "workbuddy")
            self.assertEqual(snap["actual_model"], "deepseek-v4.1-flash")
            self.assertEqual(len(snap["switch_trail"]), 1, snap["switch_trail"])
            trail = snap["switch_trail"][0]
            self.assertEqual(trail["from_provider"], "workbuddy-global")
            self.assertEqual(trail["to_provider"], "workbuddy")
            self.assertEqual(trail["model"], "deepseek-v4.1-flash")
            self.assertEqual(trail["session_id"], snap["session_id"])
            self.assertEqual(snap["last_successful_operation"]["tool"], "write")
            starts = self.fake_starts()
            b1_starts = [s for s in starts if "--tools" not in s["argv"]]
            self.assertEqual(len(b1_starts), 2, "只应尝试两家 Provider，不能循环重试")
            self.assertEqual(b1_starts[0]["provider"], "workbuddy-global")
            self.assertIsNone(b1_starts[0]["session"])
            self.assertEqual(b1_starts[1]["provider"], "workbuddy")
            self.assertEqual(b1_starts[1]["session"], snap["session_id"], "切 Provider 必须续接原 Pi 会话")
            self.assertEqual(b1_starts[1]["model"], "deepseek-v4.1-flash", "实际模型保持不变")
            self.assertEqual(b1_starts[0]["model"], "deepseek-v4.1-flash")
            review_starts = [s for s in starts if "--tools" in s["argv"]]
            self.assertEqual(len(review_starts), 1)
            self.assertNotIn("--session", review_starts[0]["argv"])
            prompts = self.fake_prompts()
            self.assertEqual(len(prompts), 3)
            self.assertIn("原任务：写文件并完成", prompts[0]["message"])
            self.assertIn("不要重复已完成的操作", prompts[1]["message"])
            self.assertNotIn("原任务：写文件并完成", prompts[1]["message"])
            target = self.project / "write-target.txt"
            self.assertEqual(target.read_text(encoding="utf-8").splitlines(), ["write"], "已完成写入只能发生一次")
        finally:
            client.close()

    def test_all_authorized_unavailable_returns_options_and_no_charge(self) -> None:
        self.seed_hub("all_unavailable")
        catalog = dict(DEFAULT_CATALOG)
        catalog["deepseek-v4.1-flash"] = [
            ["workbuddy-global", "deepseek-v4.1-flash"],
            ["workbuddy", "deepseek-v4.1-flash"],
        ]
        self.fake_catalog.write_text(json.dumps(catalog), encoding="utf-8")
        self.set_scenario({
            "providers": {"deepseek": {"behavior": "success", "final_text": "付费渠道完成"}},
        })
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project),
                "user_request": "完成任务", "acceptance": ["完成"], "model": "deepseek-v4.1-flash",
            })
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertEqual(self.fake_starts(), [], "全部授权渠道不可用时不得调用任何渠道（不扣费）")
            decision = snap["decision"]
            option_ids = {opt["id"] for opt in decision["options"]}
            self.assertIn("wait_recovery", option_ids)
            self.assertIn("change_model", option_ids)
            paid_opt = next(opt for opt in decision["options"]
                            if opt["id"].startswith("authorize_paid:deepseek:deepseek-flash:"))
            self.assertIn(paid_opt["id"], option_ids)
            self.assertTrue(paid_opt.get("approval_id"))
            skipped_providers = {item["provider"]: item["reason"] for item in decision["skipped"]}
            self.assertEqual(skipped_providers.get("workbuddy-global"), "pool_unavailable")
            self.assertEqual(skipped_providers.get("workbuddy"), "pool_unavailable")
            self.assertTrue(any(isinstance(opt.get("earliestRetryAtMs"), (int, float)) for opt in decision["options"]))
            # 只有 A 明确选择授权付费后，才允许调用付费渠道
            snap = client.call({"action": "reply", "task_id": snap["task_id"],
                                "answer": paid_opt["id"]})
            snap = self.wait_until(client, snap["task_id"])
            self.assertEqual(snap["status"], "completed", snap)
            self.assertEqual(snap["current_provider"], "deepseek")
            self.assertEqual(snap["actual_provider"], "deepseek")
            self.assertEqual(snap["actual_model"], "deepseek-flash")
            self.assertEqual(snap["result"], "付费渠道完成")
            starts = self.fake_starts()
            self.assertEqual(len(starts), 1)
            self.assertEqual(starts[0]["provider"], "deepseek")
        finally:
            client.close()

    def test_locked_provider_unavailable_waits_for_choice_without_fallback(self) -> None:
        self.seed_hub("global_unavailable")
        self.set_scenario({"providers": {"workbuddy": {"behavior": "success", "final_text": "不该被调用"}}})
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap = client.call({
                "action": "dispatch", "project": str(self.project), "user_request": "完成任务",
                "acceptance": ["完成"], "model": "deepseek-v4.1-flash", "provider": "workbuddy-global",
            })
            self.assertEqual(snap["status"], "blocked_needs_decision", snap)
            self.assertTrue(snap["decision"]["locked"])
            self.assertEqual(self.fake_starts(), [], "锁定 Provider 不可用时不能自动换到其他 Provider")
            option_ids = {opt["id"] for opt in snap["decision"]["options"]}
            self.assertIn("wait_recovery", option_ids)
            self.assertFalse([oid for oid in option_ids if str(oid).startswith("authorize_paid:")])
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
