"""Restart and retry cases for the P4 scheduler acceptance suite."""
import json
import os
from pathlib import Path

from test_p2_scheduler import McpClient


class RecoveryCases:
    def _seed_scope_pause_task(self, client: McpClient, verify="true", reviews=None) -> tuple[dict, Path, str]:
        (self.project / "src").mkdir(exist_ok=True)
        (self.project / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.set_scenario({
            "p3_b1_steps": [
                {"write_files": {"src/app.py": "def add(a, b):\n    return a + b  # fixed\n",
                                 "README.md": "# out of scope\n"}, "final_text": "修复完成"},
            ],
            "p3_reviews": reviews or [{"text": "REVIEW_VERDICT: PASS"}],
        })
        snap = client.call({
            "action": "dispatch", "project": str(self.project),
            "user_request": "修复 add", "acceptance": ["src/app.py 返回 a+b"],
            "task_type": "bugfix", "model": "deepseek-v4.1-flash", "verify_command": verify,
            "allowed_scope": ["src/app.py"],
        })
        tid = snap["task_id"]
        snap = self.wait_until(client, tid, timeout=15)
        self.assertEqual(snap["decision"]["reason"], "scope_expansion_required", snap)
        allow_id = next(opt["id"] for opt in snap["decision"]["options"]
                        if opt["id"].startswith("allow_scope_expansion:"))
        return snap, self.state_dir / "work" / tid, allow_id

    def test_missing_manifest_cannot_authorize_deletion(self) -> None:
        self.seed_hub("both_available")
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            snap, root, approval = self._seed_scope_pause_task(client)
        finally:
            client.close()
        meta = root / "staging.json"
        data = json.loads(meta.read_text())
        del data["pending_manifest"]
        meta.write_text(json.dumps(data))
        (root / "workspace/src/app.py").unlink()
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            client.call({"action": "takeover", "task_id": snap["task_id"]})
            result = client.call({"action": "reply", "task_id": snap["task_id"], "answer": approval})
            self.assertEqual((result.get("decision") or {}).get("reason"), "isolation_recovery_failed")
            self.assertIn("a - b", (self.project / "src/app.py").read_text())
            self.assertFalse((self.project / "README.md").exists())
            self.assertIsNone(result.get("pending_approval"))
        finally:
            client.close()

    def _retry_after_restart(self, action: str, damage: str) -> None:
        self.seed_hub("both_available")
        client = McpClient(self.env, self.state_dir, self.config_path)
        reviewing = action == "retry_review"
        try:
            snap, root, approval = self._seed_scope_pause_task(
                client, "true" if reviewing else "exit 7",
                [{"behavior": "exit_no_settle"}, {"text": "REVIEW_VERDICT: PASS"}])
            tid = snap["task_id"]
            paused = client.call({"action": "reply", "task_id": tid, "answer": approval})
            if reviewing:
                self.assertEqual(paused["decision"]["reason"], "review_interrupted")
            else:
                # 快验失败先自动送回 B1 原会话返工一轮；无新进展后自动暂停交 A 决策
                self.assertEqual(paused["verification"]["exit_code"], 7)
                paused = self.wait_until(client, tid, timeout=15)
                self.assertEqual(paused["decision"]["reason"], "verification_failed", paused)
                self.assertEqual(paused["verification"]["exit_code"], 7)
                # 后续重试阶段的验证返工也只能产出无新改动，不得重写项目文件
                scenario = json.loads(self.fake_scenario.read_text(encoding="utf-8"))
                scenario["p3_b1_steps"] = [
                    {"write_files": {"README.md": "# out of scope\n"}, "final_text": "无新改动"},
                    {"write_files": {}, "final_text": "仍无新改动"},
                ]
                self.set_scenario(scenario)
        finally:
            client.close()
        target = self.project / "src/app.py"
        self.assertIn(b"fixed", target.read_bytes())
        if damage == "external":
            target.write_text("user edit")
        elif damage == "lost_tracking":
            meta = root / "staging.json"
            data = json.loads(meta.read_text())
            del data["touched"]
            meta.write_text(json.dumps(data))
            target.write_text("user edit")
        elif damage == "new_scope":
            (self.project / "extra.txt").write_text("user file")
        original = target.read_bytes()
        os.utime(target, (1000000000, 1000000000))
        before = target.stat().st_mtime_ns
        copy = root / "workspace/src/app.py"
        if damage == "missing":
            copy.unlink()
        elif damage == "changed":
            copy.write_text("damaged")
        client = McpClient(self.env, self.state_dir, self.config_path)
        try:
            client.call({"action": "takeover", "task_id": tid})
            result = client.call({"action": "reply", "task_id": tid, "answer": action})
            if damage == "new_scope":
                self.assertEqual(result["decision"]["reason"], "scope_expansion_required")
                allow = next(opt["id"] for opt in result["decision"]["options"] if opt.get("approval_id"))
                result = client.call({"action": "reply", "task_id": tid, "answer": allow})
                self.assertEqual((self.project / "extra.txt").read_text(), "user file")
                if not reviewing:
                    # 快验仍失败：先自动返工一轮，无进展后再暂停交 A
                    result = self.wait_until(client, tid, timeout=15)
            self.assertTrue(target.is_file())
            self.assertEqual(target.read_bytes(), original)
            self.assertEqual(target.stat().st_mtime_ns, before, "重试不得重写相同内容")
            if damage == "external":
                self.assertEqual(result["decision"]["reason"], "writeback_conflict")
                self.assertIn("src/app.py", result["decision"]["conflicts"])
            elif damage in ("missing", "changed", "lost_tracking"):
                self.assertEqual(result["decision"]["reason"], "isolation_recovery_failed")
                self.assertNotIn("final_brief", result)
                self.assertEqual(len(self.fake_starts()), 2)
            elif reviewing:
                self.assertEqual(result["review_verdict"], "PASS")
            else:
                self.assertEqual(result["decision"]["reason"], "verification_failed")
            return result
        finally:
            client.close()

    def test_retry_verification_never_replays_deletion(self) -> None:
        self.assertIsNotNone(self._retry_after_restart("retry_verification", "missing"))

    def test_retry_review_rejects_changed_copy(self) -> None:
        self.assertIsNotNone(self._retry_after_restart("retry_review", "changed"))

    def test_retry_verification_does_not_rewrite_project(self) -> None:
        self.assertIsNotNone(self._retry_after_restart("retry_verification", ""))

    def test_retry_review_does_not_rewrite_project(self) -> None:
        self.assertIsNotNone(self._retry_after_restart("retry_review", ""))

    def test_retry_keeps_external_edit_and_reports_conflict(self) -> None:
        self.assertIsNotNone(self._retry_after_restart("retry_verification", "external"))

    def test_retry_rejects_missing_writeback_record(self) -> None:
        self.assertIsNotNone(self._retry_after_restart("retry_review", "lost_tracking"))

    def test_approval_during_verification_retry_does_not_replay_writeback(self) -> None:
        self.assertIsNotNone(self._retry_after_restart("retry_verification", "new_scope"))
