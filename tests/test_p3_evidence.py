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
        self.assertNotIn("-x520", evidence, "diff 仍应只覆盖本次实际改动，不展开整文件")
        with self.assertRaises(evidence_api.EvidenceUnavailable):
            h.diff_evidence_text(self.project, delta, before, {})

    def test_diff_evidence_includes_three_context_lines(self):
        before = h.git_snapshot(self.project)
        self.file.write_text(self.original.replace("x10 = 10", "x10 = 101"))
        delta = h.git_delta(before, h.git_snapshot(self.project), self.project)
        evidence = h.diff_evidence_text(self.project, delta, before)
        # n=3：改动行前后各 3 行上下文都应出现，但更远的行不应出现
        for line_no in (7, 8, 9, 11, 12, 13):
            self.assertIn(f"x{line_no} = {line_no}", evidence)
        self.assertNotIn("x6 = 6", evidence)
        self.assertNotIn("x14 = 14", evidence)
        self.assertIn("-x10 = 10", evidence)
        self.assertIn("+x10 = 101", evidence)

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

    def test_sensitive_paths_allow_sample_env_templates(self):
        for name in (".env", ".env.local", ".env.production", "src/.env.secret"):
            self.assertTrue(evidence_api.sensitive_path(name), name)
        for name in (".env.example", ".env.sample", ".env.template", "src/config/.env.example"):
            self.assertFalse(evidence_api.sensitive_path(name), name)
        (self.src / ".env.example").write_text("API_KEY=placeholder\n", encoding="utf-8")
        (self.src / ".env").write_text("API_KEY=real-secret\n", encoding="utf-8")
        dest = self.tmp / "copy-tpl"
        h._copy_isolated(self.project, dest)
        self.assertTrue((dest / "src" / ".env.example").is_file(), "样例模板应进入隔离副本")
        self.assertFalse((dest / "src" / ".env").exists(), "真实 .env 仍必须排除在隔离副本之外")

    def test_isolated_copy_links_venv_and_node_modules_readonly(self):
        venv = self.project / ".venv"
        (venv / "bin").mkdir(parents=True)
        tool = venv / "bin" / "check"
        tool.write_text("#!/bin/sh\necho VENV_TOOL_OK\n", encoding="utf-8")
        tool.chmod(0o755)
        modules = self.project / "web" / "node_modules"
        modules.mkdir(parents=True)
        (modules / "pkg.js").write_text("module.exports = 1\n", encoding="utf-8")
        dest = self.tmp / "copy-deps"
        h._copy_isolated(self.project, dest)
        self.assertTrue((dest / ".venv").is_symlink(), "顶层 .venv 应为只读链接而非复制")
        self.assertTrue((dest / "web" / "node_modules").is_symlink(), "子目录 node_modules 也应复用")
        self.assertEqual((dest / ".venv").resolve(), venv.resolve())
        # 快照 / 改动检测 / 指纹 / manifest 都不把依赖目录算入
        snapshot = h.git_snapshot(dest)
        self.assertFalse([p for p in snapshot["entries"] if p.startswith(".venv") or "node_modules" in p])
        delta = h.git_delta(h.git_snapshot(self.project), snapshot, dest)
        self.assertFalse([p for p in delta["files"] if p.startswith(".venv") or "node_modules" in p])
        self.assertTrue(h.ignored_rel(".venv/bin/python"))
        self.assertTrue(h.ignored_rel("web/node_modules/pkg/index.js"))
        # 环境变量：临时目录与各工具缓存均落在隔离根内
        root = self.tmp / "env-root"
        env = h.isolated_env(root)
        self.assertTrue(env["TMPDIR"].startswith(str(root)))
        self.assertTrue(env["PYTHONPYCACHEPREFIX"].startswith(str(root)))
        for key in ("XDG_CACHE_HOME", "RUFF_CACHE_DIR", "MYPY_CACHE_DIR", "PYTEST_CACHE_DIR",
                    "PIP_CACHE_DIR", "UV_CACHE_DIR", "NPM_CONFIG_CACHE", "PNPM_STORE_DIR",
                    "CLANG_MODULE_CACHE_PATH", "SWIFT_MODULECACHE_PATH"):
            self.assertIn(key, env)
            self.assertTrue(env[key].startswith(str(root)), f"{key} 应落在隔离根内")
            self.assertTrue(Path(env[key]).is_dir(), f"{key} 指向目录应已创建")

    def test_isolated_copy_apfs_clone_and_cross_volume_fallback(self):
        (self.project / ".env").write_text("SECRET", encoding="utf-8")
        (self.project / "node_modules").mkdir()
        (self.project / "node_modules" / "pkg.js").write_text("x=1\n", encoding="utf-8")
        (self.src / "extra.py").write_text("VALUE = 2\n", encoding="utf-8")
        if sys.platform == "darwin":
            with patch.object(h, "_copy_isolated_apfs", wraps=h._copy_isolated_apfs) as spy:
                dest = self.tmp / "copy-apfs"
                h._copy_isolated(self.project, dest)
            self.assertTrue(spy.called, "macOS 应优先走 APFS 克隆路径")
            self.assertEqual((dest / "src" / "extra.py").read_text(), "VALUE = 2\n")
            self.assertTrue((dest / "node_modules").is_symlink())
            self.assertFalse((dest / ".env").exists())
        # 模拟跨卷/不支持克隆：自动回退 copytree 且规则一致
        with patch.object(h, "_copy_isolated_apfs", side_effect=RuntimeError("cross-device clone unsupported")):
            dest2 = self.tmp / "copy-fallback"
            h._copy_isolated(self.project, dest2)
        self.assertEqual((dest2 / "src" / "extra.py").read_text(), "VALUE = 2\n")
        self.assertTrue((dest2 / "node_modules").is_symlink())
        self.assertFalse((dest2 / ".env").exists())

    def test_apfs_copy_handles_dash_names_batches_and_never_follows_external_symlinks(self):
        outside_file = self.tmp / "outside-secret.txt"
        outside_file.write_text("OUTSIDE_SECRET", encoding="utf-8")
        outside_dir = self.tmp / "outside-dir"
        outside_dir.mkdir()
        (outside_dir / "leak.txt").write_text("OUTSIDE_DIR_SECRET", encoding="utf-8")
        (self.project / "-dash-file.txt").write_text("dash ok\n", encoding="utf-8")
        (self.project / "external-link.txt").symlink_to(outside_file)
        (self.project / "external-dir").symlink_to(outside_dir)
        # 超过单批 200 个文件，验证分批克隆
        batch_dir = self.project / "batch"
        batch_dir.mkdir()
        for i in range(205):
            (batch_dir / f"f{i:03d}.txt").write_text(str(i), encoding="utf-8")
        dest = self.tmp / "copy-apfs-safety"
        h._copy_isolated(self.project, dest)
        self.assertEqual((dest / "-dash-file.txt").read_text(), "dash ok\n")
        self.assertFalse((dest / "external-link.txt").exists())
        self.assertFalse((dest / "external-dir").exists())
        self.assertFalse((dest / "external-link.txt").is_symlink())
        self.assertEqual(len(list((dest / "batch").iterdir())), 205)
        leaked = "".join(p.read_text(errors="ignore") for p in dest.rglob("*") if p.is_file())
        self.assertNotIn("OUTSIDE_SECRET", leaked)
        self.assertNotIn("OUTSIDE_DIR_SECRET", leaked)

    def test_verify_reuses_task_cache_dir_within_sandbox(self):
        task_root = self.tmp / "work" / "t-cache"
        cache_dir = task_root / "cache"
        pycache_dir = task_root / "pycache"
        first = h.run_verify(
            self.project,
            "mkdir -p \"$XDG_CACHE_HOME\" && echo warm > \"$XDG_CACHE_HOME/marker\" "
            "&& echo pyc > \"$PYTHONPYCACHEPREFIX/a.pyc\"",
            cache_dir=cache_dir, pycache_dir=pycache_dir)
        self.assertEqual(first["status"], "passed", first)
        second = h.run_verify(
            self.project,
            "test -f \"$XDG_CACHE_HOME/marker\" && test -f \"$PYTHONPYCACHEPREFIX/a.pyc\"",
            cache_dir=cache_dir, pycache_dir=pycache_dir)
        self.assertEqual(second["status"], "passed", second)
        self.assertTrue((cache_dir / "xdg" / "marker").is_file(), "缓存不得套成 cache/cache/")
        self.assertFalse((cache_dir / "cache").exists())
        self.assertTrue((pycache_dir / "a.pyc").is_file())
        # 单次验证临时目录必须清理干净，不落盘到任务缓存根
        self.assertEqual([p.name for p in task_root.iterdir() if p.name.startswith("adp-verify")], [])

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
