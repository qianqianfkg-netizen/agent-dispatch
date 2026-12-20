"""Regression checks for P3 scope, in-memory baselines and actual review diffs."""
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from test_p2_scheduler import McpClient, P2TestBase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "agent_dispatch"))
import p3_helpers as h
import p3_evidence as evidence_api
from p3_scheduler import P3Scheduler, SchedulerConfig


class EvidenceTests(P2TestBase):
    def setUp(self):
        super().setUp()
        self.src = self.project / "src"
        self.src.mkdir()
        self.file = self.src / "app.py"
        self.original = "".join(f"x{i} = {i}\n" for i in range(650)) + "answer = 3\n"
        self.file.write_text(self.original)
        self.git("init", "-q")
        self.git("add", "src/app.py")
        self.git("-c", "user.name=Fixture", "-c", "user.email=test@example.com", "commit", "-qm", "baseline")
        self.cfg = SchedulerConfig.load(self.state_dir, str(self.config_path))

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.project, check=True, timeout=10)

    def test_explicit_scope_and_legacy_scope(self):
        self.assertTrue(h.scope_allows(["项目 文件/入口.py"], "项目 文件/入口.py"))
        self.assertTrue(h.scope_allows(["src/app.py", "tests/**"], "tests/unit/test_app.py"))
        self.assertTrue(h.scope_allows("src/app.py, tests/*.py", "tests/test_app.py"))
        self.assertTrue(h.scope_allows("仅修改 src/app.py，项目目录内其他文件不要动", "src/app.py"))
        self.assertFalse(h.scope_allows(["src/*.py"], "src/sub/app.py"))
        self.assertFalse(h.scope_allows(["src"], "src2/app.py"))
        self.assertFalse(h.scope_allows("仅允许修改 src/app.py，禁止修改 README.md", "README.md"))
        self.assertFalse(h.scope_allows("项目目录内仅允许修改 src/app.py", "README.md"))

    def test_ambiguous_scope_rejected_by_mcp_before_start(self):
        client = McpClient(self.env, self.state_dir, self.config_path)
        self.addCleanup(client.close)
        for scope in ("仅允许修改 src/app.py，禁止修改 README.md", [], "", ["../outside"], ["src", ""]):
            snap = client.call({"action": "dispatch", "project": str(self.project),
                                "allowed_scope": scope, "verify_command": "true"})
            self.assertEqual(snap["decision"]["reason"], "invalid_scope")
            self.assertIsNone(snap["verification"])
        self.assertEqual(self.fake_starts(), [])

    def test_scope_array_blocks_before_verify_or_review(self):
        self.seed_hub("both_available")
        self.set_scenario({"p3_b1_steps": [{"write_files": {"README.md": "extra"}}]})
        client = McpClient(self.env, self.state_dir, self.config_path)
        self.addCleanup(client.close)
        task = client.call({"action": "dispatch", "project": str(self.project),
                            "allowed_scope": ["src/app.py"], "verify_command": "true"})
        snap = self.wait_until(client, task["task_id"])
        self.assertEqual(snap["decision"]["out_of_scope"], ["README.md"])
        self.assertIsNone(snap["verification"])
        self.assertEqual(len(self.fake_starts()), 1)

    def test_clean_file_edit_beyond_4000_uses_dispatch_commit(self):
        before = h.git_snapshot(self.project)
        self.file.write_text(self.original.replace("answer = 3", "answer = 5"))
        delta = h.git_delta(before, h.git_snapshot(self.project), self.project)
        evidence = h.diff_evidence_text(self.project, delta, before)
        self.assertIn("-answer = 3\n+answer = 5", evidence)
        self.assertNotIn("+x0", evidence)

    def test_dirty_file_only_shows_task_changes_and_no_phantom_deletions(self):
        self.file.write_text("# existing user edit\n" + self.original)
        before = h.git_snapshot(self.project)
        cache = evidence_api.capture_baseline(self.project, before, ["src"])
        self.file.write_text(self.file.read_text().replace("x0 = 0", "x0 = 1").replace("answer = 3", "answer = 5"))
        delta = h.git_delta(before, h.git_snapshot(self.project), self.project)
        evidence = h.diff_evidence_text(self.project, delta, before, cache)
        self.assertIn("-answer = 3\n+answer = 5", evidence)
        self.assertIn("-x0 = 0\n+x0 = 1", evidence)
        self.assertNotIn("existing user edit", evidence)
        self.assertNotIn("-x520", evidence)
        with self.assertRaises(evidence_api.EvidenceUnavailable):
            h.diff_evidence_text(self.project, delta, before, {})

    def test_preflight_failure_creates_no_content_copy(self):
        (self.project / ".env").write_text("SYNTHETIC_PRIVATE_VALUE")
        self.cfg.bugfix_skill_path = str(self.tmp / "missing")
        sched = P3Scheduler(self.cfg)
        snap = sched.dispatch({"project": str(self.project), "task_type": "bugfix",
                               "allowed_scope": ["src/app.py"]})
        self.assertEqual(snap["status"], "failed")
        self.assertEqual(sched._baselines, {})
        self.assertFalse((self.state_dir / "baselines").exists())
        self.assertNotIn("SYNTHETIC_PRIVATE_VALUE", sched._task_path(snap["task_id"]).read_text())

    def test_sensitive_paths_excluded_from_baseline_and_verify_copy(self):
        for name in (".env", ".env.local", "credentials.json", "test.pem"):
            (self.src / name).write_text("SYNTHETIC_PRIVATE_VALUE")
        (self.project / "personal.txt").write_text("OUTSIDE_SCOPE")
        self.file.write_text("# local\n" + self.original)
        snap = h.git_snapshot(self.project)
        cache = evidence_api.capture_baseline(self.project, snap, ["src"])
        self.assertEqual(set(cache), {"src/app.py"})
        dest = self.tmp / "copy"
        h._copy_isolated(self.project, dest)
        self.assertEqual([p.name for p in (dest / "src").iterdir()], ["app.py"])

    def test_fake_pi_exact_review_evidence_and_cleanup(self):
        self.seed_hub("both_available")
        (self.project / ".env").write_text("SYNTHETIC_PRIVATE_VALUE")
        self.file.write_text("# existing user edit\n" + self.original)
        self.set_scenario({"p3_b1_steps": [{"write_files": {
            "src/app.py": self.file.read_text().replace("answer = 3", "answer = 5")}}],
            "p3_reviews": [{"text": "REVIEW_VERDICT: PASS"}]})
        sched = P3Scheduler(self.cfg)
        verified = {"status": "passed", "ran": True, "exit_code": 0, "output": "synthetic"}
        with patch.dict(os.environ, self.env), patch.object(h, "run_verify", return_value=verified):
            task = sched.dispatch({"project": str(self.project), "allowed_scope": ["src/app.py"],
                                   "verify_command": "fixture-only"})
            task_id = task["task_id"]
            self.assertEqual(set(sched._baselines[task_id]), {"src/app.py"})
            result = sched.wait(task_id, 10)
        self.assertEqual(result["review_verdict"], "PASS")
        self.assertFalse(sched._baselines)
        self.assertFalse((self.state_dir / "baselines").exists())
        prompt = self.fake_prompts()[-1]["message"]
        self.assertIn("-answer = 3\n+answer = 5", prompt)
        for marker in ("existing user edit", "SYNTHETIC_PRIVATE_VALUE"):
            self.assertNotIn(marker, prompt)
            self.assertNotIn(marker, sched._task_path(task_id).read_text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
