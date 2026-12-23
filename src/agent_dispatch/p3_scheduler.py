#!/usr/bin/env python3
"""P3 scheduler extension: baseline/diff + isolated verify + independent read-only review + rework loop."""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any

if __package__:
    from . import p3_helpers as h, p3_evidence as evidence
    from . import failover as fo
    from .scheduler import (PiRpc, Scheduler, SchedulerConfig, HUB_PROVIDERS,
                                _compose_continuation, _now, validate_thinking)
else:
    import p3_helpers as h
    import p3_evidence as evidence
    import failover as fo
    from scheduler import (PiRpc, Scheduler, SchedulerConfig, HUB_PROVIDERS,
                       _compose_continuation, _now, validate_thinking)

BUGFIX_TYPES = {"bugfix", "bug_fix", "bug"}
DEFAULT_REVIEW_IDLE_TIMEOUT_SEC = 120.0
DEFAULT_REVIEW_TOTAL_TIMEOUT_SEC = 1200.0
PAUSE_REASONS = {
    "verification_failed", "verification_missing", "verification_environment_error", "review_skill_missing",
    "review_interrupted", "review_unparseable_verdict", "review_cannot_verify",
    "review_session_not_independent", "review_mutated_worktree", "review_no_progress",
    "session_missing", "scope_expansion_required", "rework_no_changes",
    "verification_isolation_unavailable", "verification_unavailable",
    "invalid_scope", "evidence_unavailable",
    "isolation_recovery_failed", "writeback_conflict", "repo_locked",
}


class P3Scheduler(Scheduler):
    def __init__(self, config: SchedulerConfig):
        super().__init__(config)
        self._baselines: dict[str, dict[str, bytes]] = {}
        self._staging: dict[str, dict[str, Any]] = {}
        self._queue_notify_lock = threading.Lock()
        self._queue_pending_roots: set[str] = set()
        self._queue_processing: set[str] = set()

    # ------------------------------------------------------------------ write queue
    def _requires_write_lock(self, task: dict[str, Any]) -> bool:
        return not task.get("readonly_research")

    def _acquire_dispatch_lock(self, task: dict[str, Any], args: dict[str, Any]) -> str | None:
        """在 preflight 拷贝隔离副本前先取仓库写入锁；被占用时保存排队态，不提前拷贝。"""
        if task.get("readonly_research"):
            return None
        lock_error = self._acquire_write_lock(task)
        if lock_error is None:
            return None
        task["status"] = "blocked_needs_decision"
        task["current_step"] = "blocked_needs_decision"
        task["decision"] = {
            "reason": "repo_locked", "detail": lock_error, "locked": False, "skipped": [],
            "options": [{"id": "stop_task", "label": "停止并交 A 处理"}],
        }
        task["queued_at"] = round(time.time(), 6)
        task["queued_seq"] = time.time_ns()
        task["queued_lock_root"] = self._lock_root_for(task["project"])
        task["queued_args"] = copy.deepcopy(dict(args or {}))
        return lock_error

    def _release_dispatch_lock(self, task: dict[str, Any]) -> None:
        if task.get("write_lock"):
            self._release_write_lock(task)
        self._queue_notify_released(task)

    def _enqueue_queue_root(self, root: str) -> None:
        if not root:
            return
        with self._queue_notify_lock:
            self._queue_pending_roots.add(root)

    def _queue_notify_released(self, task: dict[str, Any]) -> None:
        if task.get("write_lock"):
            return
        project = task.get("project")
        if not project:
            return
        try:
            root = self._lock_root_for(str(project))
        except Exception:
            return
        self._enqueue_queue_root(root)

    def _watch_extra(self) -> None:
        with self._queue_notify_lock:
            roots = list(self._queue_pending_roots)
            self._queue_pending_roots.clear()
        for root in roots:
            with self._queue_notify_lock:
                if root in self._queue_processing:
                    self._queue_pending_roots.add(root)
                    continue
                self._queue_processing.add(root)
            threading.Thread(target=self._run_queue_root, args=(root,), daemon=True).start()

    def _run_queue_root(self, root: str) -> None:
        try:
            claimed = self._claim_next_queued(root)
            if claimed is not None:
                task, args = claimed
                self._run_queued_task(task, args)
        except Exception:
            pass
        finally:
            with self._queue_notify_lock:
                self._queue_processing.discard(root)

    def _claim_next_queued(self, root: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        candidates: list[tuple[float, int, float, str]] = []
        try:
            paths = list(self.cfg.state_dir.glob("*.json"))
        except Exception:
            paths = []
        for path in paths:
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            decision = data.get("decision") if isinstance(data.get("decision"), dict) else {}
            if (data.get("status") == "blocked_needs_decision"
                    and decision.get("reason") == "repo_locked"
                    and isinstance(data.get("queued_args"), dict)
                    and data.get("queued_lock_root") == root
                    and isinstance(data.get("id"), str)):
                candidates.append((float(data.get("queued_at") or 0.0),
                                   int(data.get("queued_seq") or 0),
                                   float(data.get("created_at") or 0.0), data["id"]))
        candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        for _, _, _, tid in candidates:
            with self._lock_for(tid):
                with self._task_guard(tid):
                    task = self._load(tid)
                    if task is None:
                        continue
                    decision = task.get("decision") if isinstance(task.get("decision"), dict) else {}
                    if (task.get("status") != "blocked_needs_decision"
                            or decision.get("reason") != "repo_locked"
                            or not isinstance(task.get("queued_args"), dict)
                            or task.get("queued_lock_root") != root
                            or self._cancelled_on_disk(task)):
                        continue
                    lock_error = self._acquire_write_lock(task)
                    if lock_error is not None:
                        # 其他任务已接走锁：保持排队，等下一次释放通知；不重复启动
                        return None
                    args = copy.deepcopy(task.pop("queued_args"))
                    task["dequeued_at"] = _now()
                    task["wait_cycle_started_at"] = _now()
                    task["decision"] = None
                    task["status"] = "created"
                    task["current_step"] = "resolving_provider"
                    task["error"] = None
                    self._prepare_task(task, args)
                    if not self._save(task):
                        self._release_write_lock(task)
                        continue
                    return task, args
        return None

    def _run_queued_task(self, task: dict[str, Any], args: dict[str, Any]) -> None:
        tid = task["id"]
        with self._lock_for(tid):
            if self._cancelled_on_disk(task) or task.get("status") in ("cancelled", "failed", "completed"):
                if task.get("write_lock"):
                    self._release_write_lock(task)
                self._save(task)
                self._queue_notify_released(task)
                return
            try:
                self._call_blocking(task, lambda: self._preflight(task))
            except Exception as exc:  # noqa: BLE001
                task["status"] = "failed"
                task["current_step"] = "failed"
                task["error"] = f"排队出队预检失败: {exc}"
                if task.get("write_lock"):
                    self._release_write_lock(task)
                self._save(task)
                self._queue_notify_released(task)
                return
            if self._cancelled_on_disk(task) or task.get("cancel_requested") or task.get("status") == "cancelled":
                if task.get("write_lock"):
                    self._release_write_lock(task)
                self._save(task)
                self._queue_notify_released(task)
                return
            self._save(task)
            if task.get("status") in ("failed", "blocked_needs_decision"):
                if task.get("write_lock"):
                    self._release_write_lock(task)
                self._save(task)
                self._queue_notify_released(task)
                return
            usable, skipped = self._resolve_providers(task)
            task["provider_plan"] = usable
            if not usable:
                if task.get("write_lock"):
                    self._release_write_lock(task)
                task["status"] = "blocked_needs_decision"
                task["decision"] = self._decision(task, skipped, "no_available_provider",
                                                  locked=bool(task.get("locked_provider")))
                task["current_step"] = "blocked_needs_decision"
                self._save(task)
                self._queue_notify_released(task)
                return
            provider, exact_model = usable[0]
            self._start_pi(task, provider, exact_model, self._initial_prompt(task), resume=False)
            self._save(task)
            if task.get("status") != "running" or not self._get_rpc(tid):
                if task.get("write_lock"):
                    self._release_write_lock(task)
                self._save(task)
                self._queue_notify_released(task)

    def _save(self, task: dict[str, Any]) -> bool:
        saved = super()._save(task)
        if saved and task["status"] in ("failed", "cancelled", "completed"):
            # 先确认终态已成功落盘，再清理隔离副本与基线；被取消/并发覆盖时不清理。
            self._baselines.pop(task["id"], None)
            staging = self._staging.pop(task["id"], None)
            if staging:
                shutil.rmtree(Path(staging["workdir"]).parent, ignore_errors=True)
            elif task.get("readonly_research"):
                shutil.rmtree(self.cfg.state_dir / "work" / task["id"], ignore_errors=True)
        return saved

    def _needs_bugfix_skill(self, task: dict[str, Any]) -> bool:
        return task.get("task_type") in BUGFIX_TYPES

    def _pre_drive_check(self, task: dict[str, Any]) -> None:
        if task.get("status") != "blocked_needs_decision":
            return
        decision = task.get("decision") or {}
        options = {opt.get("id") for opt in decision.get("options", []) if isinstance(opt, dict)}
        if (decision.get("reason") == "scope_expansion_required"
                or options.intersection({"retry_verification", "retry_review", "continue_rework"})):
            self._resume_workspace(task)

    def _resume_workspace(self, task: dict[str, Any]) -> bool:
        if task.get("readonly_research"):
            return True
        # 即使进程未重启也重读持久化证据，避免内存副本掩盖元数据丢失。
        staging, error = self._recover_staging(task, require_manifest=True)
        if error is not None:
            self._pause(task, "isolation_recovery_failed", error)
            return False
        return staging is not None

    # ------------------------------------------------------------------ hooks
    @staticmethod
    def _sandbox_executable() -> str | None:
        if sys.platform != "darwin":
            return None
        return shutil.which("sandbox-exec") or ("/usr/bin/sandbox-exec" if Path("/usr/bin/sandbox-exec").exists() else None)

    def _prepare_task(self, task: dict[str, Any], args: dict[str, Any]) -> None:
        task["readonly_research"] = (task.get("task_type") == "research"
                                     and self._sandbox_executable() is not None)
        task["review_skill"] = h.skill_info(self.cfg.review_skill_path)
        if self._needs_bugfix_skill(task):
            task["bugfix_skill"] = h.skill_info(self.cfg.bugfix_skill_path)
        task["verify_command"] = args.get("verify_command")
        task["p3_enabled"] = True
        task["p3_finalized"] = False
        task["p3_stage"] = "b1"
        task["review_history"] = []
        task["rework_rounds"] = 0
        task["review_round"] = 0
        task["changes"] = None
        task["verification"] = None
        task["skills_loaded"] = []
        task["scope_approved_files"] = []
        task["had_code_changes"] = False
        task["max_rework_rounds"] = 2
        task["continue_rework_used"] = False
        task["rework_history"] = []

    def _workspace_manifest(self, workdir: str | Path) -> dict[str, dict[str, str]]:
        root = Path(workdir).resolve()
        manifest: dict[str, dict[str, str]] = {}
        if not root.is_dir():
            return manifest
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            base = Path(dirpath)
            for name in list(dirnames):
                p = base / name
                rel = str(p.relative_to(root))
                if name in h.IGNORED_DIRS:
                    dirnames.remove(name)
                    continue
                if p.is_symlink():
                    try:
                        target = os.readlink(p)
                    except OSError:
                        target = "<unreadable>"
                    manifest[rel] = {"kind": "symlink",
                                     "hash": hashlib.sha256(("symlink:" + target).encode("utf-8")).hexdigest()}
                    dirnames.remove(name)
            for name in filenames:
                p = base / name
                rel = str(p.relative_to(root))
                if h.ignored_rel(rel):
                    continue
                try:
                    if p.is_symlink():
                        target = os.readlink(p)
                        manifest[rel] = {"kind": "symlink",
                                         "hash": hashlib.sha256(("symlink:" + target).encode("utf-8")).hexdigest()}
                    elif p.is_file():
                        digest = hashlib.sha256()
                        with open(p, "rb") as fh:
                            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                                digest.update(chunk)
                        manifest[rel] = {"kind": "file", "hash": digest.hexdigest()}
                    else:
                        manifest[rel] = {"kind": "other", "hash": ""}
                except OSError:
                    manifest[rel] = {"kind": "unreadable", "hash": ""}
        return manifest

    def _baseline_cache_digest(self, cache: dict[str, bytes]) -> str:
        items = [{"rel": rel, "sha256": hashlib.sha256(content).hexdigest()}
                 for rel, content in sorted(cache.items())]
        return hashlib.sha256(json.dumps(items, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()

    def _baseline_cache_entries_error(self, staging: dict[str, Any], cache: dict[str, bytes]) -> str | None:
        entries = (staging.get("baseline") or {}).get("entries") or {}
        for rel, content in cache.items():
            if not evidence.safe_rel(rel) or evidence.sensitive_path(rel):
                return f"基线缓存包含非法路径: {rel}"
            entry = entries.get(rel)
            if entry is not None and entry.get("exists") and not entry.get("symlink"):
                expected = entry.get("hash")
                if expected and hashlib.sha256(content).hexdigest() != expected:
                    return f"基线缓存内容与基线快照不一致: {rel}"
        return None

    def _verify_baseline_cache(self, task: dict[str, Any], staging: dict[str, Any]) -> str | None:
        expected_digest = staging.get("baseline_cache_digest")
        if not isinstance(expected_digest, str) or not expected_digest:
            return "基线缓存缺少完整性校验信息，无法安全继续"
        cache = self._baselines.get(task["id"])
        if cache is None:
            return "基线缓存缺失，无法安全继续"
        if self._baseline_cache_digest(cache) != expected_digest:
            return "基线缓存内容损坏（内存校验失败）"
        workroot = self.cfg.state_dir / "work" / task["id"]
        path = workroot / "baseline_cache.json"
        if not path.is_file():
            return "基线缓存文件缺失，无法安全继续"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("格式错误")
            disk_cache: dict[str, bytes] = {}
            for rel, encoded in raw.items():
                if not isinstance(rel, str) or not isinstance(encoded, str):
                    raise ValueError("格式错误")
                disk_cache[rel] = base64.b64decode(encoded.encode("ascii"), validate=True)
        except Exception:
            return "基线缓存文件损坏（格式或编码无效）"
        if self._baseline_cache_digest(disk_cache) != expected_digest:
            return "基线缓存文件内容损坏（完整性校验失败）"
        return self._baseline_cache_entries_error(staging, cache)

    def _verify_isolation_integrity(self, task: dict[str, Any], staging: dict[str, Any]) -> str | None:
        for baseline_ref in (task.get("baseline"), staging.get("baseline")):
            external_error = self._external_baseline_error(task, baseline_ref)
            if external_error:
                return external_error
        error = self._verify_baseline_cache(task, staging)
        if error:
            return error
        pending = staging.get("pending_manifest")
        if not isinstance(pending, dict):
            return "缺少执行结束时的工作副本指纹，禁止写回"
        workdir = Path(staging["workdir"])
        if not workdir.is_dir() or self._workspace_manifest(workdir) != pending:
            return "隔离工作副本与执行结束时的指纹不一致，禁止写回"
        return None

    def _persist_baseline_cache(self, task: dict[str, Any]) -> None:
        workroot = self.cfg.state_dir / "work" / task["id"]
        if not workroot.is_dir():
            return
        cache = self._baselines.get(task["id"]) or {}
        data = {rel: base64.b64encode(content).decode("ascii") for rel, content in cache.items()}
        path = workroot / "baseline_cache.json"
        tmp = path.with_suffix(f".{os.getpid()}.{time.time_ns()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, path)

    def _persist_staging(self, task: dict[str, Any], staging: dict[str, Any] | None = None) -> None:
        staging = staging or self._staging.get(task["id"])
        if staging is None:
            return
        workroot = self.cfg.state_dir / "work" / task["id"]
        if not workroot.is_dir():
            return
        meta = {
            "schema": 1, "task_id": task["id"], "workdir": staging["workdir"],
            "baseline": staging["baseline"], "touched": sorted(staging.get("touched") or []),
            "applied": staging.get("applied") or {},
            "pending_manifest": staging.get("pending_manifest"),
            "baseline_cache_digest": staging.get("baseline_cache_digest"),
            "updated_at": _now(),
        }
        path = workroot / "staging.json"
        tmp = path.with_suffix(f".{os.getpid()}.{time.time_ns()}.tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, path)

    @staticmethod
    def _valid_writeback_record(touched: Any, applied: Any) -> bool:
        if not isinstance(touched, list) or not isinstance(applied, dict):
            return False
        if not all(isinstance(p, str) and evidence.safe_rel(p) for p in touched):
            return False
        if len(touched) != len(applied) or set(touched) != applied.keys():
            return False
        for entry in applied.values():
            if (not isinstance(entry, dict) or not isinstance(entry.get("exists"), bool)
                    or not isinstance(entry.get("symlink"), bool) or "hash" not in entry):
                return False
            digest = entry["hash"]
            if entry["exists"]:
                if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                    return False
            elif digest is not None or entry["symlink"]:
                return False
        return True

    def _recover_staging(
        self, task: dict[str, Any], *, require_manifest: bool = False,
    ) -> tuple[dict[str, Any] | None, str | None]:
        workroot = self.cfg.state_dir / "work" / task["id"]
        workdir = workroot / "workspace"
        meta_path = workroot / "staging.json"
        cache_path = workroot / "baseline_cache.json"
        if not meta_path.is_file():
            return None, "隔离副本元数据缺失，无法恢复"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return None, f"隔离副本元数据损坏，无法恢复: {exc}"
        if not isinstance(meta, dict) or meta.get("task_id") != task["id"]:
            return None, "隔离副本元数据与任务不匹配，无法恢复"
        if not workdir.is_dir():
            return None, "隔离工作副本缺失，无法恢复"
        try:
            if Path(str(meta.get("workdir") or "")).resolve() != workdir.resolve():
                return None, "隔离工作副本路径不一致，无法恢复"
        except Exception:
            return None, "隔离工作副本路径无效，无法恢复"
        external_error = self._external_baseline_error(task, task.get("baseline"))
        if external_error:
            return None, f"{external_error}，无法恢复"
        baseline = meta.get("baseline")
        if isinstance(baseline, dict) and baseline.get("external_path"):
            loaded_baseline, external_error = self._load_external_baseline(task, baseline)
            if external_error:
                return None, f"{external_error}，无法恢复"
            baseline = loaded_baseline
        if not isinstance(baseline, dict) or not isinstance(baseline.get("entries"), dict):
            return None, "隔离基线信息缺失或损坏，无法恢复"
        if not cache_path.is_file():
            return None, "基线缓存缺失，无法恢复"
        try:
            raw_cache = json.loads(cache_path.read_text(encoding="utf-8"))
            if not isinstance(raw_cache, dict):
                raise ValueError("基线缓存格式错误")
            cache: dict[str, bytes] = {}
            for rel, encoded in raw_cache.items():
                if not isinstance(rel, str) or not isinstance(encoded, str):
                    raise ValueError("基线缓存格式错误")
                cache[rel] = base64.b64decode(encoded.encode("ascii"), validate=True)
        except Exception as exc:
            return None, f"基线缓存损坏，无法恢复: {exc}"
        expected_digest = meta.get("baseline_cache_digest")
        if not isinstance(expected_digest, str) or not expected_digest:
            return None, "基线缓存缺少完整性校验信息，无法恢复"
        if self._baseline_cache_digest(cache) != expected_digest:
            return None, "基线缓存内容损坏（完整性校验失败），无法恢复"
        cache_error = self._baseline_cache_entries_error({"baseline": baseline}, cache)
        if cache_error:
            return None, f"{cache_error}，无法恢复"
        pending = meta.get("pending_manifest")
        if require_manifest or pending is not None:
            if not isinstance(pending, dict):
                return None, "工作副本指纹缺失或损坏，无法恢复"
            if not workdir.is_dir() or self._workspace_manifest(workdir) != pending:
                return None, "隔离工作副本与执行结束时的指纹不一致，无法恢复"
        touched, applied = meta.get("touched"), meta.get("applied")
        if not self._valid_writeback_record(touched, applied):
            return None, "已写回文件清单或内容指纹缺失、损坏，无法恢复"
        staging = {
            "workdir": str(workdir), "baseline": baseline,
            "touched": set(touched), "applied": applied,
            "pending_manifest": pending,
            "baseline_cache_digest": expected_digest,
        }
        self._baselines[task["id"]] = cache
        self._staging[task["id"]] = staging
        task["executor_workdir"] = str(workdir)
        return staging, None

    @staticmethod
    def _store_baseline(task: dict[str, Any], workroot: Path, baseline: dict[str, Any]) -> dict[str, Any]:
        """非 Git 大快照外置落盘，主任务 JSON 只保留路径与摘要，避免单任务 JSON 膨胀。"""
        entries = baseline.get("entries") if isinstance(baseline.get("entries"), dict) else {}
        serialized = json.dumps(baseline, ensure_ascii=False)
        payload = serialized.encode("utf-8")
        if not baseline.get("is_git") and (len(entries) > 200 or len(payload) > 64 * 1024):
            workroot.mkdir(parents=True, exist_ok=True)
            path = workroot / "baseline.json"
            tmp = path.with_suffix(f".{os.getpid()}.{time.time_ns()}.tmp")
            tmp.write_text(serialized, encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            os.replace(tmp, path)
            task["baseline"] = {
                "is_git": False, "head": baseline.get("head"), "external_path": str(path),
                "entry_count": len(entries), "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "summary": f"non-git baseline externalized: {len(entries)} entries / {len(payload)} bytes",
            }
        else:
            task["baseline"] = baseline
        return baseline

    def _load_external_baseline(self, task: dict[str, Any], baseline: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        task_id = str(task.get("id") or "")
        workroot = (self.cfg.state_dir / "work" / task_id).resolve()
        raw_path = baseline.get("external_path")
        if not task_id or not isinstance(raw_path, str) or not raw_path:
            return None, "外置基线缺少有效任务标识或路径记录"
        try:
            path = Path(raw_path).expanduser().resolve()
        except Exception as exc:
            return None, f"外置基线路径无效: {exc}"
        if not path.is_relative_to(workroot):
            return None, f"外置基线路径不在当前任务隔离目录内: {path}"
        if not path.is_file():
            return None, f"外置基线文件缺失: {path}"
        expected = baseline.get("sha256")
        if not isinstance(expected, str) or len(expected) != 64:
            return None, "外置基线缺少 sha256 完整性记录"
        try:
            payload = path.read_bytes()
        except OSError as exc:
            return None, f"外置基线无法读取: {exc}"
        actual = hashlib.sha256(payload).hexdigest()
        if actual != expected:
            return None, "外置基线内容 sha256 与主任务记录不一致"
        try:
            data = json.loads(payload.decode("utf-8"))
        except Exception as exc:
            return None, f"外置基线文件损坏: {exc}"
        if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
            return None, "外置基线内容格式错误"
        return data, None

    def _baseline_of(self, task: dict[str, Any]) -> dict[str, Any]:
        baseline = task.get("baseline")
        if not isinstance(baseline, dict):
            return {}
        if baseline.get("external_path"):
            data, error = self._load_external_baseline(task, baseline)
            if error:
                raise RuntimeError(error)
            return data or {}
        return baseline

    def _external_baseline_error(self, task: dict[str, Any], baseline: Any) -> str | None:
        if isinstance(baseline, dict) and baseline.get("external_path"):
            _data, error = self._load_external_baseline(task, baseline)
            return error
        return None

    def _ensure_workspace(self, task: dict[str, Any], allow_create: bool = True) -> str | None:
        project = Path(task["project"])
        workroot = self.cfg.state_dir / "work" / task["id"]
        if task.get("readonly_research"):
            if not allow_create and not workroot.is_dir():
                return "缺少只读调研隔离临时目录"
            workroot.mkdir(parents=True, exist_ok=True)
            for sub in ("tmp", "cache", "pycache"):
                (workroot / sub).mkdir(parents=True, exist_ok=True)
            if task.get("baseline") is None:
                baseline = h.git_snapshot(project)
                self._store_baseline(task, workroot, baseline)
            return None
        if task["id"] in self._staging:
            return None
        if task.get("baseline") is not None or task.get("executor_workdir") or workroot.exists():
            _, error = self._recover_staging(task)
            return error
        if not allow_create:
            return "缺少隔离工作副本与基线信息，无法恢复"
        baseline = h.git_snapshot(project)
        self._store_baseline(task, workroot, baseline)
        self._baselines[task["id"]] = evidence.capture_baseline(project, baseline, task["allowed_scope"])
        workdir = workroot / "workspace"
        workroot.mkdir(parents=True, exist_ok=True)
        h._copy_isolated(project, workdir)
        staging_baseline = h.git_snapshot(workdir)
        task["executor_workdir"] = str(workdir)
        cache = self._baselines.get(task["id"]) or {}
        self._staging[task["id"]] = {
            "workdir": str(workdir), "baseline": staging_baseline, "touched": set(), "applied": {},
            "pending_manifest": None,
            "baseline_cache_digest": self._baseline_cache_digest(cache),
        }
        self._persist_baseline_cache(task)
        self._persist_staging(task)
        return None

    def _preflight(self, task: dict[str, Any]) -> None:
        if not evidence.scope_patterns(task["allowed_scope"]):
            self._pause(task, "invalid_scope", "允许范围无法明确解析，请用相对路径数组重新派活")
            return
        if self._needs_bugfix_skill(task):
            skill = task.get("bugfix_skill") or {}
            if not (skill.get("exists") and skill.get("readable") and skill.get("sha256")):
                task["status"] = "failed"
                task["current_step"] = "failed"
                task["error"] = "oil-bug-fix Skill 缺失或不可读，禁止执行"
                return
        review = task.get("review_skill") or {}
        if not (review.get("exists") and review.get("readable") and review.get("sha256")):
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = "oil-code-review Skill 缺失或不可读，禁止执行"
            return
        error = self._ensure_workspace(task)
        if error:
            self._pause(task, "isolation_recovery_failed", error)

    def _initial_prompt(self, task: dict[str, Any]) -> str:
        prompt = super()._initial_prompt(task)
        if self._needs_bugfix_skill(task):
            skill = task.get("bugfix_skill") or {}
            if skill.get("exists") and skill.get("readable") and skill.get("sha256"):
                prompt += (
                    f"\n[bugfix Skill] 本轮通过 --skill 加载 oil-bug-fix（{skill.get('path')}，sha256={skill.get('sha256')}）。"
                    "最终报告必须明确写出：复现步骤/现象、根因、同类影响、修复前后证据、回归检查；"
                    "无法复现时说明依据与不确定性。不要执行 git add/commit/push。"
                )
        return prompt

    def _pre_start_skill_check(self, task: dict[str, Any]) -> str | None:
        if self._needs_bugfix_skill(task):
            skill = h.skill_info(self.cfg.bugfix_skill_path)
            task["bugfix_skill"] = skill
            if not (skill.get("exists") and skill.get("readable") and skill.get("sha256")):
                return "oil-bug-fix Skill 缺失或不可读，禁止启动执行器"
        review = h.skill_info(self.cfg.review_skill_path)
        task["review_skill"] = review
        if not (review.get("exists") and review.get("readable") and review.get("sha256")):
            return "oil-code-review Skill 缺失或不可读，禁止启动执行器"
        error = self._ensure_workspace(task, allow_create=False)
        if error:
            self._pause(task, "isolation_recovery_failed", error)
            return error
        return None

    def _readonly_root(self, task: dict[str, Any]) -> Path:
        root = (self.cfg.state_dir / "work" / task["id"]).resolve()
        for sub in ("tmp", "cache", "pycache"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        return root

    def _wrap_pi_command(self, task: dict[str, Any], args: list[str]) -> list[str]:
        sb = self._sandbox_executable()
        if not sb:
            return args
        st = self._staging.get(task["id"])
        if st:
            workdir = Path(st["workdir"]).resolve()
            for sub in ("tmp", "cache", "pycache"):
                (workdir.parent / sub).mkdir(parents=True, exist_ok=True)
            allowed = {str(workdir), str(workdir.parent / "tmp"),
                       str(workdir.parent / "cache"), str(workdir.parent / "pycache")}
        elif task.get("readonly_research"):
            root = self._readonly_root(task)
            # 纯只读调研：沙箱只允许任务隔离临时目录，绝不放行原仓写权限
            allowed = {str(root / "tmp"), str(root / "cache"), str(root / "pycache")}
        else:
            return args
        if self.cfg.session_dir:
            allowed.add(str(Path(self.cfg.session_dir).resolve()))
        pi_agent = Path(os.environ.get("PI_CODING_AGENT_DIR") or (Path.home() / ".pi" / "agent"))
        allowed.add(str(pi_agent.resolve()))
        # 测试替身目录由环境显式指定时才放行，生产环境为空；不再放行整个 /tmp 或 state_dir
        fake_state = os.environ.get("FAKE_PI_STATE_DIR")
        if fake_state:
            allowed.add(str(Path(fake_state).resolve()))
        rules = []
        for path in sorted(allowed):
            real = path.replace("\\", "/").replace('"', '\\"')
            rules.append(f'(allow file-write* (subpath "{real}"))')
        for dev in ("/dev/null", "/dev/zero"):
            rules.append(f'(allow file-write* (literal "{dev}"))')
        profile = "(version 1)(allow default)(deny file-write*)" + "".join(rules)
        return [sb, "-p", profile, *args]

    def _pi_env(self, task: dict[str, Any]) -> dict[str, str] | None:
        st = self._staging.get(task["id"])
        if st:
            return h.isolated_env(Path(st["workdir"]).parent)
        if task.get("readonly_research"):
            return h.isolated_env(self._readonly_root(task))
        return None

    def _extra_pi_args(self, task: dict[str, Any]) -> list[str]:
        args: list[str] = []
        if task.get("readonly_research"):
            args.extend(["--tools", "read,grep,find,ls", "--no-mcp"])
        if self._needs_bugfix_skill(task):
            skill = task.get("bugfix_skill") or {}
            if skill.get("exists") and skill.get("readable") and skill.get("sha256"):
                args.extend(["--skill", str(skill["path"])])
        return args

    def _on_pi_session_ready(self, task: dict[str, Any], extra_args: list[str]) -> None:
        if not self._needs_bugfix_skill(task):
            return
        skill = task.get("bugfix_skill") or {}
        if "--skill" in extra_args and skill.get("sha256"):
            if not any(item.get("role") == "b1" for item in task.get("skills_loaded", [])):
                task.setdefault("skills_loaded", []).append({"role": "b1", "skill": "oil-bug-fix", **skill})

    def _current_change_fingerprint(self, task: dict[str, Any]) -> str:
        try:
            staging = self._staging.get(task["id"])
            if staging is None and task.get("executor_workdir"):
                staging, _ = self._recover_staging(task)
            if staging is not None:
                workdir = Path(staging["workdir"])
                return h.changes_fingerprint(h.git_delta(staging["baseline"], h.git_snapshot(workdir), workdir))
            baseline = self._baseline_of(task)
            if not baseline:
                return ""
            project = Path(task["project"])
            return h.changes_fingerprint(h.git_delta(baseline, h.git_snapshot(project), project))
        except Exception:
            return ""

    def _capture_pending_manifest(self, task: dict[str, Any]) -> None:
        """保存当前隔离工作副本指纹，供暂停后完整性校验与安全续接使用。"""
        staging = self._staging.get(task["id"])
        if staging is None:
            return
        workdir = Path(staging["workdir"])
        if not workdir.is_dir():
            return
        staging["pending_manifest"] = self._workspace_manifest(workdir)
        self._persist_staging(task, staging)

    def _capture_pause_state(self, task: dict[str, Any], reason: str) -> None:
        if task.get("p3_enabled") and task.get("p3_stage") not in (None, "paused"):
            if not task.get("paused_from_stage"):
                task["paused_from_stage"] = task.get("p3_stage")
        if reason != "isolation_recovery_failed":
            self._capture_pending_manifest(task)

    def _finish_failure(self, task: dict[str, Any], kind: str) -> None:
        # 渠道故障/暂停前先保存隔离副本指纹，避免续接时因缺少指纹被误判完整性失败。
        if task.get("p3_enabled") and kind not in ("cancelled", "model_mismatch", "session_mismatch"):
            self._capture_pending_manifest(task)
        super()._finish_failure(task, kind)

    def _handle_success(self, task: dict[str, Any], rt: dict[str, Any]) -> bool:
        if not task.get("p3_enabled") or task.get("p3_finalized"):
            return False
        bounded = self._bounded_result_text(task, "result", rt["final_text"])
        task["result"] = bounded
        task["b1_result"] = bounded
        task["development_provider"] = task.get("actual_provider") or task.get("current_provider")
        task["development_model"] = task.get("actual_model") or task.get("current_model")
        # 只有执行器真正完成一轮后才能更新指纹。审批、快验、审查都沿用这一份。
        if task.get("readonly_research"):
            self._after_b1(task)
            return True
        staging = self._staging.get(task["id"])
        if staging is None or not Path(staging["workdir"]).is_dir():
            self._pause(task, "isolation_recovery_failed", "执行结束时隔离工作副本缺失")
            return True
        staging["pending_manifest"] = self._workspace_manifest(staging["workdir"])
        self._persist_staging(task, staging)
        self._after_b1(task)
        return True

    def _snapshot(self, task: dict[str, Any]) -> dict[str, Any]:
        snap = super()._snapshot(task)
        for key in ("final_brief", "changes", "verification", "review_history", "rework_history",
                    "skills_loaded", "review_verdict", "rework_rounds", "out_of_scope", "scope_approved_files"):
            if key in task:
                snap[key] = task[key]
        return snap

    def _sync_staging_to_project(self, task: dict[str, Any], staging: dict[str, Any], touched: set[str]) -> None:
        workdir = Path(staging["workdir"]).resolve()
        project = Path(task["project"]).resolve()
        for rel in sorted(touched):
            if not evidence.safe_rel(rel) or h.ignored_rel(rel):
                continue
            src = workdir / rel
            dst = project / rel
            if src.is_symlink():
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.is_symlink() or dst.is_file():
                    dst.unlink()
                try:
                    os.symlink(os.readlink(src), dst)
                except Exception:
                    pass
                continue
            if src.exists() and src.is_file() and src.resolve().is_relative_to(workdir):
                dst.parent.mkdir(parents=True, exist_ok=True)
                data = src.read_bytes()
                if not dst.is_symlink() and dst.is_file() and dst.read_bytes() == data:
                    # 内容完全一致时不重写，避免无意义地刷新修改时间
                    continue
                if dst.is_symlink():
                    dst.unlink()
                dst.write_bytes(data)
            else:
                if dst.is_symlink() or dst.is_file():
                    dst.unlink()

    def _writeback_conflicts(self, task: dict[str, Any], staging: dict[str, Any], touched: set[str]) -> list[str]:
        project = Path(task["project"]).resolve()
        entries = (staging.get("baseline") or {}).get("entries") or {}
        applied = staging.get("applied") or {}
        conflicts: list[str] = []
        for rel in sorted(touched):
            if not evidence.safe_rel(rel) or h.ignored_rel(rel):
                continue
            path = project / rel
            expected = applied.get(rel) if rel in applied else entries.get(rel)
            expected_exists = bool(expected and expected.get("exists"))
            current_exists = path.is_symlink() or path.exists()
            if not expected_exists:
                if current_exists:
                    conflicts.append(rel)
                continue
            current = h._entry_of(project, rel, "")
            if (not current or not current.get("exists")
                    or current.get("hash") != expected.get("hash")
                    or bool(current.get("symlink")) != bool(expected.get("symlink"))):
                conflicts.append(rel)
        return conflicts

    # ------------------------------------------------------------------ P3 stages
    @staticmethod
    def _scope_out_of_scope(task: dict[str, Any], files: list[str]) -> list[str]:
        approved = task.get("scope_approved_files") or []
        return sorted(p for p in files
                      if not evidence.scope_allows(task.get("allowed_scope"), p, approved))

    @staticmethod
    def _enter_reviewing(task: dict[str, Any], changes: dict[str, Any],
                         record_rework=None, extra_updates: dict[str, Any] | None = None) -> None:
        task["changes"] = changes
        if extra_updates:
            task.update(extra_updates)
        if record_rework is not None:
            record_rework(changes)
        task["p3_stage"] = "reviewing"
        task["status"] = "reviewing"
        task["current_step"] = "reviewing"

    @staticmethod
    def _attach_verification(task: dict[str, Any], verification: dict[str, Any]) -> None:
        task["verification"] = verification
        if task.get("rework_history"):
            entry = task["rework_history"][-1]
            if entry.get("status") == "b1_completed":
                entry["verification_after"] = {
                    "status": verification.get("status"),
                    "exit_code": verification.get("exit_code"),
                }

    def _readonly_changes(self, task: dict[str, Any]) -> dict[str, Any]:
        baseline = self._baseline_of(task)
        head = baseline.get("head") if isinstance(baseline, dict) else None
        return {
            "head_before": head, "head_after": head,
            "added": [], "modified": [], "deleted": [], "files": [],
            "contentHashes": {}, "committed_diff": "",
        }

    def _after_b1(self, task: dict[str, Any]) -> None:
        project = Path(task["project"])
        try:
            baseline = self._baseline_of(task)
        except Exception as exc:
            self._save(task)
            self._pause(task, "isolation_recovery_failed", str(exc))
            return
        baseline = baseline or h.git_snapshot(project)

        def record_rework(delta: dict[str, Any]) -> None:
            if task.get("p3_stage") == "reworking" and task.get("rework_history"):
                entry = task["rework_history"][-1]
                if entry.get("status") == "started":
                    entry.update({
                        "status": "b1_completed",
                        "completed_at": _now(),
                        "changes_after": h.changes_fingerprint(delta),
                        "changes_after_summary": h.changes_summary(delta),
                        "b1_result": task.get("b1_result"),
                    })

        if task.get("readonly_research"):
            # 纯只读调研：共享原仓可能被并发写任务/外部编辑改动，绝不属于本次调研
            changes = self._readonly_changes(task)
            self._verify_project(task, project, changes)
            return
        staging = self._staging.get(task["id"])
        if staging is None:
            self._pause(task, "isolation_recovery_failed", "隔离工作副本不可用，无法继续")
            return
        integrity_error = self._verify_isolation_integrity(task, staging)
        if integrity_error is not None:
            self._save(task)
            self._pause(task, "isolation_recovery_failed", integrity_error)
            return
        if staging:
            workdir = Path(staging["workdir"])
            staged_current = h.git_snapshot(workdir)
            staged_changes = h.git_delta(staging["baseline"], staged_current, workdir)
            changed_paths = set(staged_changes["files"])
            # 越界/敏感文件在同步回真实项目之前拦截：未批准前真实项目零改动
            out_of_scope = self._scope_out_of_scope(task, list(changed_paths))
            if out_of_scope:
                self._enter_reviewing(task, staged_changes, record_rework,
                                      {"out_of_scope": out_of_scope})
                self._save(task)
                self._pause(task, "scope_expansion_required",
                            f"改动超出允许范围: {', '.join(out_of_scope)}", extra={"out_of_scope": out_of_scope})
                return
            sensitive = sorted(p for p in changed_paths if evidence.sensitive_path(p))
            if sensitive:
                self._enter_reviewing(task, staged_changes, record_rework)
                self._save(task)
                self._pause(task, "evidence_unavailable", "改动包含敏感文件，已暂停快验和审查")
                return
            touched = set(staging.get("touched") or set()) | changed_paths
            if touched:
                # 写回前与跨进程取消互斥；重新校验隔离副本/基线指纹，再获取仓库锁并做冲突检查
                with self._task_guard(task["id"]):
                    if self._cancelled_on_disk(task):
                        return
                    lock_error = self._acquire_write_lock(task)
                    if lock_error is not None:
                        self._enter_reviewing(task, staged_changes, record_rework)
                        self._save(task)
                        self._pause(task, "repo_locked", lock_error)
                        return
                    conflicts: list[str] = []
                    integrity_failure: str | None = None
                    try:
                        integrity_failure = self._verify_isolation_integrity(task, staging)
                        if integrity_failure is None:
                            conflicts = self._writeback_conflicts(task, staging, touched)
                        if integrity_failure is None and not conflicts:
                            self._sync_staging_to_project(task, staging, touched)
                            workdir = Path(staging["workdir"])
                            applied = staging.setdefault("applied", {})
                            for rel in touched:
                                if not evidence.safe_rel(rel):
                                    continue
                                entry = h._entry_of(workdir, rel, "")
                                applied[rel] = {
                                    "exists": bool(entry and entry.get("exists")),
                                    "symlink": bool(entry and entry.get("symlink")),
                                    "hash": (entry or {}).get("hash"),
                                }
                            staging["touched"] = touched
                            self._persist_staging(task, staging)
                    finally:
                        self._release_write_lock(task)
                if integrity_failure is not None:
                    self._enter_reviewing(task, staged_changes, record_rework)
                    self._save(task)
                    self._pause(task, "isolation_recovery_failed", integrity_failure)
                    return
                if conflicts:
                    self._enter_reviewing(task, staged_changes, record_rework,
                                          {"writeback_conflicts": conflicts})
                    self._save(task)
                    self._pause(task, "writeback_conflict",
                                f"写回前发现目标文件已被修改: {', '.join(conflicts)}",
                                extra={"conflicts": conflicts})
                    return
                if self._cancelled_on_disk(task):
                    return

        current = h.git_snapshot(project)
        changes = h.git_delta(baseline, current, project)
        record_rework(changes)
        self._verify_project(task, project, changes)

    def _retry_checks(self, task: dict[str, Any]) -> None:
        """重试只检查项目现状，不再把隔离副本同步到项目。"""
        project = Path(task["project"])
        if task.get("readonly_research"):
            try:
                changes = self._readonly_changes(task)
            except Exception as exc:
                self._save(task)
                self._pause(task, "isolation_recovery_failed", str(exc))
                return
            self._verify_project(task, project, changes)
            return
        staging = self._staging.get(task["id"])
        if staging is None:
            self._save(task)
            self._pause(task, "isolation_recovery_failed", "隔离工作副本不可用，无法重试")
            return
        conflicts = self._writeback_conflicts(task, staging, staging["touched"])
        if conflicts:
            self._pause(task, "writeback_conflict", "已写回文件发生变化，无法沿用此前的验证范围",
                        extra={"conflicts": conflicts})
            return
        try:
            baseline = self._baseline_of(task)
        except Exception as exc:
            self._save(task)
            self._pause(task, "isolation_recovery_failed", str(exc))
            return
        changes = h.git_delta(baseline, h.git_snapshot(project), project)
        self._verify_project(task, project, changes)

    def _run_verify(self, task: dict[str, Any], project: Path) -> dict[str, Any]:
        """释放 task_lock 执行快验，避免阻塞其他任务与同任务的 cancel。"""
        staging = self._staging.get(task["id"])
        if staging:
            shared_root = Path(staging["workdir"]).parent
        elif task.get("readonly_research"):
            shared_root = self._readonly_root(task)
        else:
            shared_root = None
        cache_dir = shared_root / "cache" if shared_root is not None else None
        pycache_dir = shared_root / "pycache" if shared_root is not None else None
        return self._call_blocking(
            task, lambda: h.run_verify(project, task.get("verify_command"),
                                       cache_dir=cache_dir, pycache_dir=pycache_dir))

    def _verify_failure_signature(self, verification: dict[str, Any]) -> str:
        basis = json.dumps({
            "command": verification.get("command"),
            "exit_code": verification.get("exit_code"),
            "output": str(verification.get("output") or "")[-800:],
        }, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]

    def _start_verify_rework(self, task: dict[str, Any], verification: dict[str, Any],
                             changes: dict[str, Any]) -> bool:
        """快验失败但仍有返工预算时，自动送回 B1 原会话修复并重新快验。"""
        if task.get("readonly_research"):
            return False
        if task.get("status") == "cancelled" or self._cancelled_on_disk(task):
            return False
        provider, model = self._development_identity(task)
        if not task.get("session_id") or not provider or not model:
            return False
        if not self._resume_workspace(task):
            return False
        task["p3_stage"] = "reworking"
        task["status"] = "running"
        task["current_step"] = "reworking"
        output_tail = str(verification.get("output") or "")[-1200:]
        rework_prompt = (
            f"[Agent Dispatch 验证返工] 任务号: {task['id']}\n"
            f"原始需求: {task.get('user_request')}\n"
            f"验收标准: {json.dumps(task.get('acceptance') or [], ensure_ascii=False)}\n"
            f"允许范围: {task.get('allowed_scope')}\n"
            f"已批准范围外文件: {json.dumps(task.get('scope_approved_files') or [], ensure_ascii=False)}\n"
            f"隔离快验失败: command={verification.get('command')} exit={verification.get('exit_code')}\n"
            f"验证输出摘要:\n{output_tail}\n"
            f"当前改动: {h.changes_summary(changes)}\n"
            "请在原会话中根据上述验证输出直接修复问题并重新自测；"
            "不得越出允许范围、不得执行 git add/commit/push；完成后报告修复内容与验证结果。"
        )
        return self._start_rework_session(
            task, provider, model, rework_prompt, changes, verification,
            issues=f"快验失败 exit={verification.get('exit_code')}\n{output_tail}",
            kind="verification", extra_verification={"command": verification.get("command")})

    def _handle_verify_failure(self, task: dict[str, Any], verification: dict[str, Any],
                               changes: dict[str, Any]) -> None:
        """失败分流：有进展且还有轮次则自动返工；无进展/超限/无法启动才暂停交 A。"""
        status = verification.get("status")
        if status == "isolation_unavailable":
            self._save(task)
            self._pause(task, "verification_isolation_unavailable",
                        verification.get("output") or "当前宿主缺少有效沙箱隔离能力，未执行快验")
            return
        if status == "cannot_start":
            self._save(task)
            self._pause(task, "verification_unavailable", verification.get("output") or "快验无法启动")
            return
        if status != "failed":
            self._save(task)
            self._pause(task, "verification_failed",
                        f"快验失败（exit={verification.get('exit_code')}）: {verification.get('output', '')[-500:]}")
            return
        env_error = h.detect_verify_environment_error(verification)
        if env_error:
            self._save(task)
            self._pause(
                task, "verification_environment_error",
                f"快验环境受限（非代码缺陷，已暂停交 A 处理）：{env_error}；"
                "可 reply 传入修正后的 verify_command 原地重跑。",
                extra={"environment_error": env_error})
            return
        signature = self._verify_failure_signature(verification)
        changes_fp = h.changes_fingerprint(changes)
        previous = task.get("previous_verify_failure") or {}
        no_progress = (previous.get("signature") == signature
                       and previous.get("changes_fp") == changes_fp)
        task["previous_verify_failure"] = {
            "signature": signature, "changes_fp": changes_fp,
            "exit_code": verification.get("exit_code"), "at": _now(),
        }
        max_rounds = int(task.get("max_rework_rounds", 2))
        can_rework = (not task.get("readonly_research") and bool(task.get("session_id"))
                      and not no_progress and int(task.get("rework_rounds", 0)) < max_rounds)
        if can_rework:
            self._save(task)
            if self._cancelled_on_disk(task):
                return
            if self._start_verify_rework(task, verification, changes):
                return
            # 返工启动失败（如隔离副本完整性失败、repo_locked、执行器失败）已自行落盘终态/暂停态，不得覆盖
            if task.get("status") in ("failed", "cancelled", "blocked_needs_decision"):
                return
        detail = (f"快验失败（exit={verification.get('exit_code')}）: {verification.get('output', '')[-500:]}")
        if no_progress:
            detail = "连续两轮同一验证失败且无代码进展；" + detail
        elif int(task.get("rework_rounds", 0)) >= max_rounds:
            detail = f"已达最大返工轮次（{max_rounds}）；" + detail
        self._save(task)
        self._pause(task, "verification_failed", detail)

    def _verify_project(self, task: dict[str, Any], project: Path, changes: dict[str, Any]) -> None:
        task["changes"] = changes
        task["p3_stage"] = "reviewing"
        task["status"] = "reviewing"
        task["current_step"] = "reviewing"
        self._save(task)
        if self._cancelled_on_disk(task):
            return
        has_rework = task.get("rework_rounds", 0) > 0

        if not changes["files"]:
            verification = self._run_verify(task, project)
            self._attach_verification(task, verification)
            status = verification.get("status")
            if self._cancel_requested(task):
                return
            if status not in ("unconfigured", "passed"):
                self._handle_verify_failure(task, verification, changes)
                return
            self._save(task)
            if self._cancelled_on_disk(task):
                return
            if has_rework or task.get("had_code_changes"):
                self._pause(task, "rework_no_changes",
                            "返工后相对基线无代码改动（可能恢复原始缺陷或撤销改动），不得标记完成")
                return
            task["review_history"].append({
                "round": 0, "verdict": "SKIPPED_NO_CODE_CHANGES", "issues": "",
                "session_id": None, "worktree_unchanged": True, "changes_fp": h.changes_fingerprint(changes),
            })
            self._finalize(task, "NO_CODE_CHANGES")
            return
        task["had_code_changes"] = True
        # 1) 先检查允许范围，越界时不得执行快验或审查
        out_of_scope = self._scope_out_of_scope(task, changes["files"])
        if out_of_scope:
            task["out_of_scope"] = out_of_scope
            self._pause(task, "scope_expansion_required",
                        f"改动超出允许范围: {', '.join(out_of_scope)}",
                        extra={"out_of_scope": out_of_scope, "verify_only": True})
            return
        task["out_of_scope"] = None
        if any(evidence.sensitive_path(path) for path in changes["files"]):
            self._pause(task, "evidence_unavailable", "改动包含敏感文件，已暂停快验和审查")
            return
        # 2) 再进行隔离快验
        verification = self._run_verify(task, project)
        self._attach_verification(task, verification)
        if self._cancel_requested(task):
            return
        status = verification.get("status")
        if status == "unconfigured":
            self._save(task)
            self._pause(task, "verification_missing", "未配置快验，不能放行代码改动，请通过 verify_command 补齐后重试")
            return
        if status != "passed":
            self._handle_verify_failure(task, verification, changes)
            return
        review_skill = h.skill_info(self.cfg.review_skill_path)
        task["review_skill"] = review_skill
        if not (review_skill.get("exists") and review_skill.get("readable") and review_skill.get("sha256")):
            self._save(task)
            self._pause(task, "review_skill_missing", "oil-code-review Skill 缺失或不可读，无法启动独立审查")
            return
        self._save(task)
        if self._cancelled_on_disk(task):
            return
        self._run_review_round(task, project, changes)

    @staticmethod
    def _is_low_risk_change(task: dict[str, Any], changes: dict[str, Any], diff_text: str) -> bool:
        if not h.verification_passed(task.get("verification")):
            return False
        if changes.get("deleted") or "[仅展示部分差异" in diff_text or len(diff_text) > evidence.MAX_DIFF_CHARS:
            return False
        files = [str(p) for p in (changes.get("files") or [])]
        if not files:
            return False
        project = task.get("project")
        baseline_entries = (task.get("baseline") or {}).get("entries") if isinstance(task.get("baseline"), dict) else {}
        for rel in files:
            if isinstance(baseline_entries, dict):
                entry = baseline_entries.get(rel)
                if isinstance(entry, dict) and entry.get("symlink"):
                    return False
            if isinstance(project, str):
                try:
                    if (Path(project) / rel).is_symlink():
                        return False
                except OSError:
                    return False

        def is_test_or_doc(path: str) -> bool:
            lower = path.lower()
            name = Path(lower).name
            return (lower.startswith(("tests/", "docs/")) or "/tests/" in lower or "/docs/" in lower
                    or name.startswith("test_") or lower.endswith((".md", ".rst", ".txt")))

        if all(is_test_or_doc(path) for path in files):
            return True
        changed_lines = sum(
            1 for line in diff_text.splitlines()
            if (line.startswith("+") and not line.startswith("+++"))
            or (line.startswith("-") and not line.startswith("---")))
        return len(files) <= 2 and changed_lines <= 30

    def _review_prompt(self, task: dict[str, Any], project: Path, changes: dict[str, Any],
                       previous_issues: str | None) -> str:
        verification = task.get("verification") or {}
        verify_text = json.dumps({
            "command": verification.get("command"), "ran": verification.get("ran"),
            "exit_code": verification.get("exit_code"), "isolated": verification.get("isolated"),
            "sandboxed": verification.get("sandboxed"), "output": verification.get("output", "")[-800:],
        }, ensure_ascii=False)
        diff_text = evidence.diff_evidence_text(
            project, changes, self._baseline_of(task), self._baselines.get(task["id"]))
        parts = [
            "[Agent Dispatch 复核审查]",
            f"任务号: {task['id']}",
            f"原始需求: {task.get('user_request')}",
            f"允许范围: {task.get('allowed_scope')}",
            f"已批准范围外文件: {json.dumps(task.get('scope_approved_files') or [], ensure_ascii=False)}",
            f"验收标准: {json.dumps(task.get('acceptance') or [], ensure_ascii=False)}",
            f"真实改动: {h.changes_summary(changes)}",
            f"改动文件: {json.dumps(changes.get('files') or [], ensure_ascii=False)}",
            f"验证证据: {verify_text}",
            "差异/证据片段:\n" + diff_text,
        ]
        if self._is_low_risk_change(task, changes, diff_text):
            parts.append(
                "【低风险聚焦快审】本次改动极小或仅涉及测试/文档，且隔离快验已通过："
                "请紧扣验收标准与上方 diff 本身做聚焦快审，无需全仓深度扫描；"
                "仍需独立核实是否有遗漏、越界或与验收标准冲突之处。")
        if previous_issues:
            parts.append("上一轮审查问题（复审聚焦相关改动及关联风险）:\n" + previous_issues[:2000])
        parts.append(
            "你是独立只读审查者（全新会话，不继承执行者聊天记录）。已通过 --skill 加载 oil-code-review，"
            "只能读取/搜索当前项目目录内且在允许范围内的文件；不得读取项目外路径、符号链接目标或与任务无关的敏感文件；"
            "不得修改仓库或执行写操作。\n"
            "请逐条核对验收标准：任一验收项未满足、未被验证或与任务说明冲突，必须返回 NEEDS_CHANGES 并写明，"
            "不得以首轮限制、用户未要求等理由豁免验收标准。\n"
            "最终回复第一行必须严格为以下之一（不得有多余前缀或第二个 VERDICT 行）：\n"
            "REVIEW_VERDICT: PASS\nREVIEW_VERDICT: NEEDS_CHANGES\nREVIEW_VERDICT: CANNOT_VERIFY\n"
            "若 NEEDS_CHANGES，每条问题写清：位置、影响、证据、验证办法；证据不足或未运行验证不得报 PASS。"
        )
        return "\n".join(parts)

    @staticmethod
    def _review_handshake(rpc: PiRpc) -> str | None:
        session_id = None
        cursor = 0
        rpc.send({"id": "state", "type": "get_state"})
        deadline = time.time() + 15
        while time.time() < deadline:
            recs, cursor = rpc.snapshot(cursor)
            for rec in recs:
                if rec.get("type") == "response" and rec.get("command") == "get_state" and rec.get("success"):
                    data = rec.get("data") or {}
                    session_id = data.get("sessionId") or data.get("session_id") or session_id
            if session_id is not None or rpc.proc.poll() is not None:
                break
            time.sleep(0.05)
        return session_id

    @staticmethod
    def _review_turn(rpc: PiRpc, cursor: int, prompt: str,
                     idle_timeout: float = DEFAULT_REVIEW_IDLE_TIMEOUT_SEC,
                     total_timeout: float = DEFAULT_REVIEW_TOTAL_TIMEOUT_SEC) -> tuple[dict[str, Any], int]:
        turn: dict[str, Any] = {
            "final_text": "", "error": None, "actual_provider": None, "actual_model": None,
            "settled": False, "aborted": False, "usage_samples": [], "timeout_reason": None,
        }
        pending_usage: dict[str, Any] | None = None
        rpc.send({"id": f"prompt-review-{time.time_ns()}", "type": "prompt", "message": prompt})
        started = time.monotonic()
        last_activity = started
        while True:
            now = time.monotonic()
            if now - last_activity >= max(0.01, float(idle_timeout)):
                turn["timeout_reason"] = "idle"
                turn["error"] = f"独立审查连续 {int(float(idle_timeout))}s 无任何事件，判为卡死已中止"
                break
            if now - started >= max(0.01, float(total_timeout)):
                turn["timeout_reason"] = "total"
                turn["error"] = f"独立审查总时长达到上限 {int(float(total_timeout))}s，已中止"
                break
            recs, cursor = rpc.snapshot(cursor)
            if recs:
                last_activity = time.monotonic()
            for rec in recs:
                rtype = rec.get("type")
                if rtype == "message_update":
                    usage = rec.get("usage")
                    if isinstance(usage, dict):
                        pending_usage = usage
                elif rtype == "message_end":
                    msg = rec.get("message") or {}
                    if msg.get("role") == "assistant":
                        turn["actual_provider"] = msg.get("provider") or turn["actual_provider"]
                        turn["actual_model"] = msg.get("model") or turn["actual_model"]
                        parts = [c.get("text", "") for c in msg.get("content") or [] if c.get("type") == "text"]
                        if parts:
                            turn["final_text"] = "".join(parts)
                        if msg.get("stopReason") == "error":
                            turn["error"] = msg.get("errorMessage") or "assistant error"
                        else:
                            # 先断连/自动重试后最终正常 stop：清除前一次错误，保留有效结果；
                            # 最终仍为 error 时会重新写入，取消/模型不符由其它分支单独判断。
                            turn["error"] = None
                        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else rec.get("usage")
                        if not isinstance(usage, dict):
                            usage = pending_usage
                        turn["usage_samples"].append(usage if isinstance(usage, dict) else None)
                        pending_usage = None
                elif rtype == "agent_settled":
                    turn["settled"] = True
                    turn["aborted"] = bool(rec.get("aborted"))
            if turn["settled"]:
                break
            if rpc.proc.poll() is not None:
                time.sleep(0.1)
                recs, cursor = rpc.snapshot(cursor)
                for rec in recs:
                    if rec.get("type") == "agent_settled":
                        turn["settled"] = True
                break
            time.sleep(0.1)
        if pending_usage is not None:
            turn["usage_samples"].append(pending_usage)
        return turn, cursor

    def _run_review_pi(self, project: Path, provider: str, model: str, prompt: str,
                       forbidden_sessions: set[str], task: dict[str, Any] | None = None) -> dict[str, Any]:
        started_at = time.time()
        skill = self.cfg.review_skill_path
        skill_now = h.skill_info(skill)
        if not (skill_now.get("exists") and skill_now.get("readable") and skill_now.get("sha256")):
            return {"session_id": None, "final_text": "", "error": "oil-code-review Skill 缺失或不可读",
                    "actual_provider": None, "actual_model": None, "settled": False, "aborted": False,
                    "prompt_sent": False, "session_invalid": False, "skill_invalid": True,
                    "duration_sec": 0.0, "usage_samples": []}
        review_level = (task.get("thinking") if task is not None and task.get("thinking")
                        else self.cfg.review_thinking)
        thinking = validate_thinking(review_level, "review_thinking")
        args = [self.cfg.pi_bin, "--mode", "rpc", "--provider", provider, "--model", model,
                "--thinking", thinking, "--tools", "read,grep,find,ls", "--no-mcp", "--skill", skill]
        if self.cfg.session_dir:
            args.extend(["--session-dir", self.cfg.session_dir])
        rpc = PiRpc(args, str(project))
        if task is not None:
            self._set_blocker_proc(task["id"], rpc.proc)
        try:
            session_id = self._review_handshake(rpc)
            if not session_id or session_id in forbidden_sessions:
                return {"session_id": session_id, "final_text": "", "error": "审查会话身份无效或复用了已有会话",
                        "actual_provider": None, "actual_model": None, "settled": False, "aborted": False,
                        "prompt_sent": False, "session_invalid": True,
                        "duration_sec": round(max(0.0, time.time() - started_at), 3),
                        "usage_samples": []}
            turn_started = time.monotonic()
            turn, cursor = self._review_turn(
                rpc, 0, prompt,
                idle_timeout=self.cfg.review_idle_timeout_sec,
                total_timeout=self.cfg.review_total_timeout_sec)
            review: dict[str, Any] = {
                "session_id": session_id, "final_text": turn["final_text"], "error": turn["error"],
                "actual_provider": turn["actual_provider"], "actual_model": turn["actual_model"],
                "settled": turn["settled"], "aborted": turn["aborted"], "prompt_sent": True,
                "session_invalid": False, "skill_invalid": False,
                "usage_samples": list(turn["usage_samples"]), "format_follow_up": False,
                "timeout_reason": turn.get("timeout_reason"),
            }
            # 仅当首轮格式解析失败时，在关闭同一个只读 B2 会话前自动追问一次格式纠正；仍不猜结论。
            first_verdict, _ = h.parse_review_verdict(str(turn["final_text"]))
            healthy = (first_verdict is None and turn["settled"] and not turn["aborted"]
                       and not turn["error"] and str(turn["final_text"]).strip()
                       and (turn["actual_provider"] in (None, provider))
                       and (turn["actual_model"] in (None, model))
                       and (task is None or not self._cancel_requested(task)))
            if healthy:
                review["format_follow_up"] = True
                remaining_total = max(
                    0.01, float(self.cfg.review_total_timeout_sec) - (time.monotonic() - turn_started))
                retry, cursor = self._review_turn(
                    rpc, cursor, h.REVIEW_FORMAT_FIX_PROMPT,
                    idle_timeout=min(float(self.cfg.review_idle_timeout_sec), remaining_total),
                    total_timeout=remaining_total)
                review["usage_samples"].extend(retry["usage_samples"])
                if retry.get("timeout_reason") and not review.get("timeout_reason"):
                    review["timeout_reason"] = retry["timeout_reason"]
                # 追问轮次的失败态（error/aborted/未结算）必须同步，不能因 text 为空而静默吞错
                if retry["actual_provider"]:
                    review["actual_provider"] = retry["actual_provider"]
                if retry["actual_model"]:
                    review["actual_model"] = retry["actual_model"]
                if str(retry["final_text"]).strip():
                    review["final_text"] = retry["final_text"]
                if retry["error"] or retry["aborted"] or not retry["settled"]:
                    review["settled"] = retry["settled"]
                    review["aborted"] = retry["aborted"]
                    review["error"] = retry["error"]
            review["duration_sec"] = round(max(0.0, time.time() - started_at), 3)
            return review
        finally:
            rpc.close()

    def _record_b2_usage(self, task: dict[str, Any], review: dict[str, Any]) -> None:
        self._add_role_duration(task, "B2", float(review.get("duration_sec") or 0.0))
        samples = review.get("usage_samples") or []
        if samples:
            for sample in samples:
                if sample is None:
                    # 助手回复缺少 usage：不能按 0 计，整角色标未知
                    self._mark_role_usage_unknown(task, "B2")
                else:
                    self._add_role_usage(task, "B2", sample)
        else:
            self._mark_role_usage_unknown(task, "B2")

    def _effective_review_models(self, task: dict[str, Any]) -> list[list[str]]:
        """任务有效审查候选；[] 表示沿用 B1 同款锁定模型（向后兼容）。"""
        raw = task.get("review_models") if "review_models" in task else self.cfg.review_models
        return fo.normalize_review_models(raw, self.cfg.provider_aliases)

    @staticmethod
    def _development_identity(task: dict[str, Any]) -> tuple[str, str]:
        provider = str(task.get("development_provider") or task.get("current_provider")
                       or task.get("actual_provider") or "")
        model = str(task.get("development_model") or task.get("current_model")
                    or task.get("actual_model") or "")
        return provider, model

    def _review_paid_allowed(self, task: dict[str, Any], provider: str, model: str) -> bool:
        if provider not in set(self.cfg.paid_providers or []):
            return True
        if fo.has_valid_paid_approval(task, provider, model, model):
            return True
        review_entry = task.get("review_approved_paid")
        if isinstance(review_entry, dict) and review_entry.get("provider") == provider \
                and review_entry.get("model") == model and review_entry.get("task_id") == task.get("id"):
            pseudo = {**task, "approved_paid": review_entry}
            if fo.has_valid_paid_approval(pseudo, provider, model, model):
                return True
        locked = self._locked_canonical(task)
        if locked and fo.has_valid_paid_approval(task, provider, locked, model):
            return True
        return False

    def _review_candidate_precheck(self, task: dict[str, Any], provider: str,
                                   model: str) -> dict[str, Any] | None:
        rows = self._catalog_all()
        if not rows or (provider, model) not in rows:
            return {"provider": provider, "model": model, "reason": "not_authorized_or_model_missing"}
        if not self._review_paid_allowed(task, provider, model):
            return {"provider": provider, "model": model, "reason": "paid_approval_required"}
        hub_skip = self._hub_skip_entry(provider, model)
        if hub_skip is not None:
            return {**hub_skip, "model": model}
        return None

    def _augment_review_paid_options(self, task: dict[str, Any], decision: dict[str, Any],
                                     review_models: list[list[str]]) -> None:
        if not review_models:
            return
        rows = self._catalog_all()
        review_paid: list[tuple[str, str]] = []
        for provider, model in review_models:
            if provider not in set(self.cfg.paid_providers or []):
                continue
            if (provider, model) not in rows:
                continue
            if self._review_paid_allowed(task, provider, model):
                continue
            if (provider, model) not in review_paid:
                review_paid.append((provider, model))
        if not review_paid:
            return
        options = list(decision.get("options") or [])
        existing_paid: list[tuple[str, str]] = []
        for opt in options:
            if not isinstance(opt, dict) or not str(opt.get("id", "")).startswith("authorize_paid:"):
                continue
            provider = opt.get("provider")
            model = opt.get("model")
            if not (provider and model):
                parts = str(opt.get("id", "")).split(":", 3)
                if len(parts) == 4:
                    provider, model = parts[1], parts[2]
            if provider and model and (str(provider), str(model)) not in existing_paid:
                existing_paid.append((str(provider), str(model)))
        all_paid = list(existing_paid)
        for pair in review_paid:
            if pair not in all_paid:
                all_paid.append(pair)
        decision["options"] = [
            opt for opt in options
            if not (isinstance(opt, dict) and str(opt.get("id", "")).startswith("authorize_paid:"))
        ]
        approval = self._create_approval(
            task, "authorize_paid", [f"{provider}:{model}" for provider, model in all_paid],
            risk="可能产生付费渠道费用",
            consequence_if_denied="不调用付费渠道，任务保持暂停")
        decision["approval"] = {k: approval[k] for k in (
            "approval_id", "task_id", "operation", "scope", "risk", "consequence_if_denied",
            "created_at", "expires_at", "status")}
        for provider, model in all_paid:
            is_review = (provider, model) in review_paid
            opt: dict[str, Any] = {
                "id": f"authorize_paid:{provider}:{model}:{approval['approval_id']}",
                "label": "授权付费审查模型" if is_review else "授权付费切换",
                "provider": provider, "model": model,
                "approval_id": approval["approval_id"],
                "description": ("需你明确授权后才使用该付费渠道做独立审查；未经授权不会调用。"
                                if is_review else "需你明确授权后才使用该付费渠道；未经授权不会调用。"),
            }
            if is_review:
                opt["review_approval"] = True
            decision.setdefault("options", []).append(opt)

    def _run_review_round(self, task: dict[str, Any], project: Path, changes: dict[str, Any]) -> None:
        """只把真正阻塞的 B2 进程调用放进 _call_blocking；状态判定与落盘重新持锁后原子执行。"""
        review_skill = h.skill_info(self.cfg.review_skill_path)
        task["review_skill"] = review_skill
        if not (review_skill.get("exists") and review_skill.get("readable") and review_skill.get("sha256")):
            self._pause(task, "review_skill_missing", "oil-code-review Skill 缺失或不可读，未启动审查")
            return
        b1_provider = task.get("current_provider") or task.get("actual_provider")
        b1_model = task.get("current_model") or task.get("actual_model")
        if not b1_provider or not b1_model:
            self._pause(task, "review_interrupted", "缺少可用的 Provider/模型，无法启动独立审查")
            return
        effective_models = self._effective_review_models(task)
        approved_start = task.pop("review_start_candidate", None)
        if effective_models:
            if approved_start:
                pair = [str(approved_start[0]), str(approved_start[1])]
                if pair not in effective_models:
                    effective_models = [pair] + effective_models
                else:
                    effective_models = [pair] + [item for item in effective_models if item != pair]
            review_provider, review_model = str(effective_models[0][0]), str(effective_models[0][1])
        elif approved_start:
            review_provider, review_model = str(approved_start[0]), str(approved_start[1])
        else:
            review_provider = str(b1_provider)
            review_model = str(b1_model)
        task["review_provider"] = review_provider
        task["review_model"] = review_model
        previous_issues = task.get("current_review_issues")
        before = h.git_snapshot(project)
        b1_session = task.get("session_id")
        prior_sessions = {r.get("session_id") for r in task.get("review_history", []) if r.get("session_id")}
        forbidden = set(prior_sessions)
        if b1_session:
            forbidden.add(str(b1_session))
        try:
            prompt = self._review_prompt(task, project, changes, previous_issues)
        except evidence.EvidenceUnavailable as error:
            self._pause(task, "evidence_unavailable", str(error))
            return
        except RuntimeError as error:
            self._pause(task, "isolation_recovery_failed", str(error))
            return
        reviewed = self._run_review_with_failover(task, project, prompt, forbidden,
                                                  review_provider, review_model,
                                                  review_models=effective_models)
        if self._cancel_requested(task):
            return
        review = reviewed["review"]
        review_provider = reviewed["provider"]
        review_model = reviewed["model"]
        if reviewed.get("exhausted"):
            skipped = list(reviewed.get("skipped") or [])
            decision = self._decision(task, skipped, "review_interrupted", locked=bool(task.get("locked_provider")))
            decision["detail"] = reviewed.get("detail") or "审查渠道均不可用"
            self._augment_review_paid_options(task, decision, effective_models)
            opts = decision.setdefault("options", [])
            if not any(isinstance(o, dict) and o.get("id") == "retry_review" for o in opts):
                opts.insert(0, {"id": "retry_review", "label": "重新独立审查",
                                "description": "重新开启全新只读 B2 会话复审。"})
            if not any(isinstance(o, dict) and o.get("id") == "stop_task" for o in opts):
                opts.append({"id": "stop_task", "label": "停止并交 A 处理",
                             "description": "暂停自动流程，由 A 判断下一步。"})
            self._save(task)
            self._pause(task, "review_interrupted", decision["detail"], decision_override=decision)
            return
        # 重新持锁后直接从磁盘重读最新任务，避免把旧内存态（如 reviewing）覆盖到已推进的状态上
        task = self._load(task["id"]) or task
        self._finish_review_round(task, project, changes, review, before, b1_session,
                                  prior_sessions, review_provider, review_model)

    def _locked_canonical(self, task: dict[str, Any]) -> str:
        return str((task.get("model_resolution") or {}).get("canonical") or
                   task.get("actual_model") or task.get("current_model") or "")

    def _review_model_for(self, task: dict[str, Any], provider: str) -> str | None:
        """审查必须与开发同款锁定模型：精确同款或已核实可信等价映射。"""
        canonical = self._locked_canonical(task)
        if not canonical:
            return None
        channel_model, _match = self._channel_model(provider, canonical)
        return channel_model

    def _review_provider_allowed(self, task: dict[str, Any], provider: str, model: str) -> bool:
        if provider not in set(self.cfg.paid_providers or []):
            return True
        return fo.has_valid_paid_approval(task, provider, self._locked_canonical(task), model)

    def _review_order(self, task: dict[str, Any], start_provider: str) -> list[str]:
        # 审查阶段独立计量：不复用 B1/返工阶段的 tried，允许审查重新尝试同款渠道；
        # 同一审查轮内由 _run_review_with_failover 的 tries 保证每家仅一次。
        return [provider for provider in self._switch_candidate_order(task)
                if provider != start_provider]

    def _run_ordered_review(self, task: dict[str, Any], project: Path, prompt: str,
                            forbidden: set[str], review_models: list[list[str]]) -> dict[str, Any]:
        """按配置顺序尝试异构审查模型；仅渠道类故障/不可用切到下一个，每个候选每轮最多一次。"""
        tried: set[tuple[str, str]] = set()
        skipped: list[dict[str, Any]] = []
        last_review: dict[str, Any] = {}
        prev: tuple[str, str, str] | None = None
        last_attempted: tuple[str, str] | None = None
        for provider, model in review_models:
            pair = (str(provider), str(model))
            if pair in tried:
                continue
            if self._cancel_requested(task):
                provider, model = last_attempted or pair
                return {"review": last_review or {}, "provider": provider, "model": model,
                        "exhausted": False, "skipped": skipped}
            skip = self._review_candidate_precheck(task, pair[0], pair[1])
            if skip is not None:
                skipped.append(skip)
                prev = (pair[0], pair[1], str(skip.get("reason") or "unavailable"))
                continue
            if prev is not None and (prev[0], prev[1]) != pair:
                self._append_switch_trail(
                    task, prev[0], pair[0], pair[1], prev[2], phase="review",
                    extra={"from_model": prev[1], "to_model": pair[1]})
                self._save(task)
            review = self._call_blocking(
                task, lambda p=pair[0], m=pair[1]: self._run_review_pi(
                    project, p, m, prompt, forbidden, task=task))
            # 每次尝试（含失败/被切换的）都计入 B2 统计，最终成功不重复记录。
            self._record_b2_usage(task, review)
            self._save(task)
            last_review = review
            last_attempted = pair
            if self._cancel_requested(task):
                return {"review": review, "provider": pair[0], "model": pair[1],
                        "exhausted": False, "skipped": skipped}
            switchable, kind = fo.review_channel_failure(review)
            if not switchable:
                return {"review": review, "provider": pair[0], "model": pair[1],
                        "exhausted": False, "skipped": skipped}
            tried.add(pair)
            skipped.append({"provider": pair[0], "model": pair[1], "reason": kind})
            prev = (pair[0], pair[1], kind)
        if prev is not None:
            self._append_switch_trail(
                task, prev[0], None, prev[1], prev[2], phase="review", status="exhausted",
                extra={"from_model": prev[1], "to_model": None})
            self._save(task)
        if last_attempted is not None:
            provider, model = last_attempted
        elif review_models:
            provider, model = str(review_models[-1][0]), str(review_models[-1][1])
        else:
            provider, model = "", ""
        reason_text = "；".join(
            f"{item.get('provider')}/{item.get('model', '')}:{item.get('reason')}" for item in skipped)
        return {"review": last_review, "provider": provider, "model": model, "exhausted": True,
                "skipped": skipped,
                "detail": f"配置的审查候选均不可用或失败（{reason_text or 'unavailable'}），"
                          "已停止等待 A 决策，不静默回退 B1 开发模型"}

    def _run_review_with_failover(self, task: dict[str, Any], project: Path, prompt: str,
                                  forbidden: set[str], start_provider: str, start_model: str,
                                  review_models: list[list[str]] | None = None) -> dict[str, Any]:
        if review_models is None:
            review_models = self._effective_review_models(task)
        if review_models:
            return self._run_ordered_review(task, project, prompt, forbidden, review_models)
        # 兼容模式：review_models=[] / review_model="same" -> 与 B1 同款锁定模型 + 同款跨渠道切换
        provider = start_provider
        model = start_model
        tried: list[str] = []
        skipped: list[dict[str, Any]] = []
        last_review: dict[str, Any] = {}
        while True:
            if self._cancel_requested(task):
                return {"review": last_review or {}, "provider": provider, "model": model,
                        "exhausted": False, "skipped": skipped}
            if not self._review_provider_allowed(task, provider, model):
                skipped.append({"provider": provider, "reason": "paid_approval_required", "model": model})
                return {"review": last_review, "provider": provider, "model": model, "exhausted": True,
                        "skipped": skipped,
                        "detail": f"付费渠道 {provider}/{model} 需要当前任务+渠道+准确版本审批，已停止等待 A 决策"}
            review = self._call_blocking(
                task, lambda p=provider, m=model: self._run_review_pi(project, p, m, prompt, forbidden, task=task))
            # 每次审查尝试（含失败/被切换的）都计入 B2 统计，最终成功不重复记录。
            self._record_b2_usage(task, review)
            self._save(task)
            last_review = review
            if self._cancel_requested(task):
                return {"review": review, "provider": provider, "model": model,
                        "exhausted": False, "skipped": skipped}
            switchable, kind = fo.review_channel_failure(review)
            should_switch = (switchable and not task.get("locked_provider")
                             and not self._cancel_requested(task))
            if not should_switch:
                return {"review": review, "provider": provider, "model": model,
                        "exhausted": False, "skipped": skipped}
            tried.append(provider)
            skipped.append({"provider": provider, "reason": kind})
            nxt = self._next_channel_candidate(
                task, tried, skipped,
                order=self._review_order(task, provider),
                resolve_model=lambda candidate: (self._review_model_for(task, candidate)
                                                 or "", "not_authorized_or_model_missing"),
                provider_allowed=lambda candidate, candidate_model: self._review_provider_allowed(
                    task, candidate, candidate_model))
            if nxt is None:
                self._append_switch_trail(task, provider, None, model, kind,
                                          phase="review", status="exhausted",
                                          extra={"from_model": model, "to_model": None})
                self._save(task)
                return {"review": review, "provider": provider, "model": model, "exhausted": True,
                        "skipped": skipped,
                        "detail": f"审查渠道均不可用或需授权（{kind}），已停止等待 A 决策"}
            new_provider, new_model = nxt
            self._append_switch_trail(task, provider, new_provider, new_model, kind, phase="review",
                                      extra={"from_model": model, "to_model": new_model})
            # 关键：审查阶段独立维护 review_provider/review_model，绝不覆写 B1 的 current_provider/current_model
            self._save(task)
            provider, model = new_provider, new_model

    def _finish_review_round(self, task: dict[str, Any], project: Path, changes: dict[str, Any],
                             review: dict[str, Any], before: dict[str, Any], b1_session: Any,
                             prior_sessions: set, review_provider: str, review_model: str) -> None:
        task["final_review_provider"] = review.get("actual_provider") or review_provider
        task["final_review_model"] = review.get("actual_model") or review_model
        if self._cancel_requested(task):
            return
        if review.get("skill_invalid"):
            self._save(task)
            self._pause(task, "review_skill_missing", "oil-code-review Skill 缺失或不可读，未启动审查")
            return
        if review.get("prompt_sent"):
            task["skills_loaded"].append({"role": "b2", "skill": "oil-code-review", **(task.get("review_skill") or {})})
        after = h.git_snapshot(project)
        worktree_unchanged = before == after
        task["review_round"] = task.get("review_round", 0) + 1
        record: dict[str, Any] = {
            "round": task["review_round"], "session_id": review.get("session_id"),
            "actual_provider": review.get("actual_provider"), "actual_model": review.get("actual_model"),
            "worktree_unchanged": worktree_unchanged, "changes_fp": h.changes_fingerprint(changes),
            "at": _now(),
        }
        task["review_history"].append(record)
        if review.get("session_invalid"):
            record["verdict"] = "SESSION_INVALID"
            record["error"] = review.get("error") or "审查会话身份无效或复用了已有会话"
            self._save(task)
            self._pause(task, "review_session_not_independent",
                        "B2 必须是全新独立会话（不能缺失会话号，也不能复用 B1 或此前审查会话）；未发送任务")
            return
        if not worktree_unchanged:
            record["verdict"] = "MUTATED_WORKTREE"
            self._save(task)
            self._pause(task, "review_mutated_worktree", "B2 审查期间工作树被改写，已暂停")
            return
        if (not review.get("settled") or review.get("aborted") or review.get("error")
                or not str(review.get("final_text") or "").strip()):
            record["verdict"] = "INTERRUPTED"
            record["error"] = review.get("error") or "审查中断或没有最终回复"
            self._save(task)
            self._pause(task, "review_interrupted", str(record["error"]))
            return
        if review.get("actual_provider") != review_provider or review.get("actual_model") != review_model:
            record["verdict"] = "MODEL_MISMATCH"
            self._save(task)
            self._pause(task, "review_interrupted", "审查会话实际 Provider/模型与要求不一致")
            return
        review_session = review.get("session_id")
        if not review_session or review_session == b1_session or review_session in prior_sessions:
            record["verdict"] = "SESSION_INVALID"
            record["error"] = "审查会话身份无效或复用了已有会话"
            self._save(task)
            self._pause(task, "review_session_not_independent",
                        "B2 必须是全新独立会话（不能缺失会话号，也不能复用 B1 或此前审查会话）")
            return
        verdict, issues = h.parse_review_verdict(str(review.get("final_text")))
        record["verdict"] = verdict or "UNPARSEABLE"
        record["issues"] = issues
        if review.get("format_follow_up"):
            record["format_follow_up"] = True
        if verdict is None:
            self._save(task)
            self._pause(task, "review_unparseable_verdict",
                        "审查回复未按严格格式给出唯一 REVIEW_VERDICT（已自动追问格式一次仍无法解析）")
            return
        if verdict == "CANNOT_VERIFY":
            self._save(task)
            self._pause(task, "review_cannot_verify", issues or "审查表示证据不足无法验收")
            return
        if verdict == "PASS":
            if not h.verification_passed(task.get("verification")):
                self._save(task)
                self._pause(task, "verification_failed", "快验未通过/未运行，审查 PASS 不得放行")
                return
            out_of_scope = self._scope_out_of_scope(task, changes["files"])
            if out_of_scope:
                task["out_of_scope"] = out_of_scope
                self._save(task)
                self._pause(task, "scope_expansion_required",
                            f"改动超出允许范围: {', '.join(out_of_scope)}",
                            extra={"out_of_scope": out_of_scope, "verify_only": True})
                return
            self._save(task)
            self._finalize(task, "PASS")
            return
        issue_signature = hashlib.sha256(issues.strip().encode("utf-8")).hexdigest()[:16]
        current_fp = h.changes_fingerprint(changes)
        previous_sig = task.get("previous_issue_signature")
        previous_fp = task.get("last_review_changes_fp")
        task["current_review_issues"] = issues
        task["previous_issue_signature"] = issue_signature
        task["last_review_changes_fp"] = current_fp
        max_rounds = int(task.get("max_rework_rounds", 2))
        if (previous_sig is not None and issue_signature == previous_sig and previous_fp is not None
                and current_fp == previous_fp) or task.get("rework_rounds", 0) >= max_rounds:
            self._save(task)
            self._pause(task, "review_no_progress",
                        f"同一问题连续两轮无新证据/无进展（已返工 {task.get('rework_rounds', 0)} 轮）")
            return
        dev_provider, dev_model = self._development_identity(task)
        self._start_rework(task, dev_provider, dev_model, issues, changes,
                           task.get("verification") or {})

    def _start_rework_session(self, task: dict[str, Any], provider: str, model: str, prompt: str,
                              changes: dict[str, Any], verification: dict[str, Any], *,
                              issues: str, kind: str | None = None,
                              extra_verification: dict[str, Any] | None = None) -> bool:
        self._start_pi(task, provider, model, prompt, resume=True)
        # 只有真正拿到写入锁并启动执行器后，才清理旧指纹并递增返工轮次
        if task.get("status") != "running" or not self._rpcs.get(task["id"]):
            return False
        staging = self._staging.get(task["id"])
        if staging is not None:
            staging["pending_manifest"] = None
            self._persist_staging(task)
        task["rework_rounds"] = task.get("rework_rounds", 0) + 1
        verification_before = {"status": verification.get("status"), "exit_code": verification.get("exit_code")}
        if extra_verification:
            verification_before.update(extra_verification)
        entry = {
            "round": task["rework_rounds"], "at": _now(), "issues": issues,
            "changes_before": h.changes_fingerprint(changes), "changes_before_summary": h.changes_summary(changes),
            "verification_before": verification_before,
            "session_id": task.get("session_id"), "provider": provider, "model": model, "status": "started",
        }
        if kind:
            entry["kind"] = kind
        task.setdefault("rework_history", []).append(entry)
        self._save(task)
        return True

    def _start_rework(self, task: dict[str, Any], provider: str, model: str, issues: str,
                      changes: dict[str, Any], verification: dict[str, Any]) -> None:
        if task.get("status") == "cancelled" or self._cancelled_on_disk(task):
            return
        if not task.get("session_id"):
            self._pause(task, "session_missing", "缺少 B1 原会话号，无法续接返工")
            return
        if not self._resume_workspace(task):
            return
        task["p3_stage"] = "reworking"
        task["status"] = "running"
        task["current_step"] = "reworking"
        rework_prompt = (
            f"[Agent Dispatch 返工] 任务号: {task['id']}\n"
            f"原始需求: {task.get('user_request')}\n"
            f"验收标准: {json.dumps(task.get('acceptance') or [], ensure_ascii=False)}\n"
            f"允许范围: {task.get('allowed_scope')}\n"
            f"已批准范围外文件: {json.dumps(task.get('scope_approved_files') or [], ensure_ascii=False)}\n"
            f"独立审查问题:\n{issues[:2500]}\n"
            f"当前改动: {h.changes_summary(changes)}\n"
            f"上次验证: command={verification.get('command')} exit={verification.get('exit_code')}\n"
            "请在原会话中核实这些问题，直接修复并重新自测；本轮按审查问题可修改验收所需的相关文件，"
            "但不得越出允许范围、不得执行 git add/commit/push；完成后报告修复内容、验证结果与未验证风险。"
        )
        self._start_rework_session(task, provider, model, rework_prompt, changes, verification,
                                   issues=issues)

    def _pause(self, task: dict[str, Any], reason: str, detail: str,
               extra: dict[str, Any] | None = None,
               decision_override: dict[str, Any] | None = None) -> None:
        self._capture_pause_state(task, reason)
        task["status"] = "blocked_needs_decision"
        task["p3_stage"] = "paused"
        task["current_step"] = "blocked_needs_decision"
        if reason == "isolation_recovery_failed":
            self._resolve_approval(task, "revoked", "隔离副本/基线完整性校验失败")
        approval = None
        if decision_override is not None:
            decision = dict(decision_override)
            decision["reason"] = reason
            decision["detail"] = detail
            options = [opt for opt in (decision.get("options") or []) if isinstance(opt, dict)]
        else:
            options = []
            if reason in ("verification_failed", "verification_isolation_unavailable", "verification_unavailable",
                          "verification_missing", "verification_environment_error"):
                options.append({"id": "retry_verification", "label": "重新执行快验",
                                "description": "在隔离副本重新跑验证；可在 reply 时传入 verify_command 原地修正命令。"})
            if reason in ("review_interrupted", "review_unparseable_verdict", "review_cannot_verify",
                          "review_session_not_independent"):
                options.append({"id": "retry_review", "label": "重新独立审查", "description": "重新开启全新只读 B2 会话复审。"})
            if reason == "review_no_progress" and not task.get("continue_rework_used"):
                options.append({"id": "continue_rework", "label": "继续让 B1 返工", "description": "仅允许额外一轮返工与复审。"})
            if reason == "scope_expansion_required":
                scope = task.get("out_of_scope") or (extra or {}).get("out_of_scope") or []
                approval = self._create_approval(
                    task, "expand_scope", scope,
                    risk="批准后允许修改允许范围外的文件并继续快验与独立审查",
                    consequence_if_denied="保持暂停，不执行快验/审查，也不修改范围外文件",
                )
                options.append({"id": f"allow_scope_expansion:{approval['approval_id']}",
                                "label": "允许扩大允许范围", "approval_id": approval["approval_id"],
                                "description": "批准本次越界文件并继续验证与审查。"})
            decision = {"reason": reason, "detail": detail, "locked": False, "skipped": [], "options": options}
        if not any(opt.get("id") == "stop_task" for opt in options):
            options.append({"id": "stop_task", "label": "停止并交 A 处理", "description": "暂停自动流程，由 A 判断下一步。"})
        decision["options"] = options
        if decision_override is None:
            decision.setdefault("locked", False)
            decision.setdefault("skipped", [])
        if extra:
            decision.update(extra)
        if approval is not None:
            decision["approval"] = {k: approval[k] for k in (
                "approval_id", "task_id", "operation", "scope", "risk", "consequence_if_denied",
                "created_at", "expires_at", "status")}
        task["decision"] = decision
        self._save(task)
        self._queue_notify_released(task)

    def _handle_decision(self, task: dict[str, Any], answer: str,
                         verify_command: str | None = None) -> dict[str, Any]:
        decision = task.get("decision") or {}
        options = [opt for opt in decision.get("options", []) if isinstance(opt, dict)]
        ids = {opt.get("id") for opt in options}
        # 付费授权在 P3 任何暂停态（开发/返工/验证/审查）都必须走统一精确校验与阶段续接
        if answer.startswith("authorize_paid:"):
            if task.get("p3_enabled") and decision.get("reason") == "review_interrupted" and answer in ids:
                selected = next((opt for opt in options if opt.get("id") == answer), None)
                if isinstance(selected, dict) and selected.get("review_approval"):
                    parts = answer.split(":", 3)
                    if len(parts) == 4:
                        provider, model, approval_id = parts[1], parts[2], parts[3]
                        approval_error = self._validate_approval(task, "authorize_paid", approval_id)
                        if approval_error is not None:
                            task["decision"] = {**decision, "reply_error": approval_error}
                            self._save(task)
                            return self._snapshot(task)
                        scope = (task.get("pending_approval") or {}).get("scope") or []
                        if f"{provider}:{model}" not in scope:
                            task["decision"] = {**decision, "reply_error": "批准选项与审查候选不一致，已拒绝"}
                            self._save(task)
                            return self._snapshot(task)
                        self._resolve_approval(task, "approved")
                        task["review_approved_paid"] = {
                            "task_id": task["id"], "provider": provider, "model": model,
                            "approval_id": approval_id, "canonical": model, "at": _now(),
                        }
                        task["review_start_candidate"] = [provider, model]
                        task["decision"] = None
                        if not self._resume_workspace(task):
                            return self._snapshot(task)
                        self._save(task)
                        self._retry_checks(task)
                        return self._snapshot(task)
            return super()._handle_decision(task, answer, verify_command=verify_command)
        if task.get("p3_enabled") and decision.get("reason") in PAUSE_REASONS:
            updated_command = False
            verify_pause = decision.get("reason") in (
                "verification_failed", "verification_missing", "verification_unavailable",
                "verification_environment_error")
            # 仅当 A 未选择其他选项（空或明确 retry_verification）且处于验证暂停时，才应用新的验证命令；
            # 绝不覆盖 stop_task 等显式选择，空命令也不得破坏原配置。
            wants_verify = answer in ("", "retry_verification") and "retry_verification" in ids
            if verify_pause and wants_verify:
                if isinstance(verify_command, str):
                    new_command = verify_command.strip()
                    if not new_command:
                        task["decision"] = {**decision, "reply_error": "verify_command 不能为空，请提供要执行的验证命令"}
                        self._save(task)
                        return self._snapshot(task)
                    # 原地修正验证命令重跑快验：不取消任务、不丢隔离改动，仍严格走隔离沙箱。
                    task["verify_command"] = new_command
                    task["previous_verify_failure"] = None
                    updated_command = True
                    answer = "retry_verification"
            if answer not in ids:
                if answer.startswith("allow_scope_expansion:"):
                    approval_error = self._validate_approval(task, "expand_scope", answer.split(":", 1)[1])
                    if approval_error is not None:
                        task["decision"] = {**decision, "reply_error": approval_error}
                        self._save(task)
                        return self._snapshot(task)
                task["decision"] = {**decision, "reply_error": "无效的选择（仅允许已提供的选项）"}
                self._save(task)
                return self._snapshot(task)
            if answer == "stop_task":
                self._stop_task(task, reason="cancelled", approval_status="denied")
                task["decision"] = {**decision, "reply": "stop_task"}
                self._save(task)
                return self._snapshot(task)
            if answer in ("retry_verification", "retry_review"):
                if not self._resume_workspace(task):
                    return self._snapshot(task)
                task["decision"] = None
                if updated_command:
                    task["previous_verify_failure"] = None
                self._save(task)
                self._retry_checks(task)
                return self._snapshot(task)
            if answer.startswith("allow_scope_expansion:"):
                approval_id = answer.split(":", 1)[1]
                approval_error = self._validate_approval(task, "expand_scope", approval_id)
                if approval_error is not None:
                    task["decision"] = {**decision, "reply_error": approval_error}
                    self._save(task)
                    return self._snapshot(task)
                if not self._resume_workspace(task):
                    return self._snapshot(task)
                self._resolve_approval(task, "approved")
                extra = list(task.get("scope_approved_files") or [])
                for p in decision.get("out_of_scope") or task.get("out_of_scope") or []:
                    if isinstance(p, str) and p not in extra:
                        extra.append(p)
                task["scope_approved_files"] = extra
                task["out_of_scope"] = None
                task["decision"] = None
                task["p3_stage"] = "b1"
                self._save(task)
                if decision.get("verify_only"):
                    self._retry_checks(task)
                else:
                    self._after_b1(task)
                return self._snapshot(task)
            if answer == "continue_rework":
                issues = str(task.get("current_review_issues") or decision.get("detail") or "")
                task["decision"] = None
                task["continue_rework_used"] = True
                task["max_rework_rounds"] = int(task.get("rework_rounds", 0)) + 1
                task["previous_issue_signature"] = None
                task["last_review_changes_fp"] = None
                self._save(task)
                provider, model = self._development_identity(task)
                self._start_rework(task, provider, model, issues, task.get("changes") or {},
                                   task.get("verification") or {})
                return self._snapshot(task)
            return self._snapshot(task)
        return super()._handle_decision(task, answer)

    def _append_paid_switch(self, task: dict[str, Any], provider: str, model: str, phase: str) -> Any:
        prev_provider = task.get("current_provider")
        if prev_provider and prev_provider != provider:
            self._append_switch_trail(task, prev_provider, provider, model, "paid_approved", phase=phase)
        return prev_provider

    def _start_paid_resumed_session(self, task: dict[str, Any], provider: str, model: str,
                                    prompt: str, phase: str) -> None:
        prev_provider = self._append_paid_switch(task, provider, model, phase)
        task["status"] = "switching"
        task["current_step"] = "switching_provider"
        self._save(task)
        switch_started = time.time()
        self._start_pi(task, provider, model, prompt, resume=True)
        if prev_provider and prev_provider != provider:
            self._record_switch_stats(task, prev_provider, provider, model,
                                      "paid_approved", switch_started)
        self._save(task)

    def _resume_session_stage(self, task: dict[str, Any], provider: str, model: str, stage: str) -> None:
        if stage == "reworking":
            task["status"] = "running"
            task["current_step"] = "reworking"
        task["p3_stage"] = stage
        task["decision"] = None
        self._save(task)
        prompt = _compose_continuation(
            task, str(task.get("current_provider") or ""), provider, "provider_unavailable")
        self._start_paid_resumed_session(task, provider, model, prompt, stage)

    def _resume_after_paid(self, task: dict[str, Any], provider: str, model: str) -> bool:
        """付费审批通过后按真实暂停阶段续接，保留完整性检查且不重复写入/返工轮次。"""
        if not task.get("p3_enabled"):
            return super()._resume_after_paid(task, provider, model)
        origin = task.get("paused_from_stage") if task.get("p3_stage") == "paused" else task.get("p3_stage")
        if not origin:
            origin = task.get("paused_from_stage")
        task.pop("paused_from_stage", None)
        if origin in (None, "b1"):
            if not task.get("session_id"):
                return False
            if not self._resume_workspace(task):
                return True
            self._resume_session_stage(task, provider, model, "b1")
            return True
        if origin == "reworking":
            if not task.get("session_id"):
                task["decision"] = None
                self._save(task)
                self._pause(task, "session_missing", "缺少 B1 原会话号，无法续接返工")
                return True
            if not self._resume_workspace(task):
                return True
            self._resume_session_stage(task, provider, model, "reworking")
            return True
        if origin == "reviewing":
            changes = task.get("changes")
            if h.verification_passed(task.get("verification")) and isinstance(changes, dict) and changes.get("files"):
                if not self._resume_workspace(task):
                    return True
                self._append_paid_switch(task, provider, model, "review")
                # 审查阶段不覆写 B1 current_provider/current_model；付费审查候选单独传递
                task["review_start_candidate"] = [provider, model]
                task["p3_stage"] = "reviewing"
                task["status"] = "reviewing"
                task["current_step"] = "reviewing"
                task["decision"] = None
                self._save(task)
                self._run_review_round(task, Path(task["project"]), changes)
                return True
            if not self._resume_workspace(task):
                return True
            task["decision"] = None
            self._save(task)
            self._retry_checks(task)
            return True
        if task.get("session_id") and task.get("changes") is None and task.get("verification") is None:
            if not self._resume_workspace(task):
                return True
            self._resume_session_stage(task, provider, model, "b1")
            return True
        if task.get("verification") is not None and task.get("changes") is not None:
            if not self._resume_workspace(task):
                return True
            task["decision"] = None
            self._save(task)
            self._retry_checks(task)
            return True
        return False

    def _finalize(self, task: dict[str, Any], verdict: str) -> None:
        if task.get("status") == "cancelled" or self._cancelled_on_disk(task):
            return
        changes = task.get("changes") or {}
        verification = task.get("verification") or {}
        if verdict == "NO_CODE_CHANGES" and (task.get("rework_rounds", 0) > 0 or task.get("had_code_changes")):
            self._pause(task, "rework_no_changes", "返工后无代码改动，不得标记完成")
            return
        if changes.get("files") and not h.verification_passed(verification):
            self._pause(task, "verification_failed", "快验未通过/未运行，禁止标记完成")
            return
        if changes.get("files"):
            out_of_scope = self._scope_out_of_scope(task, changes["files"])
            if out_of_scope:
                task["out_of_scope"] = out_of_scope
                self._pause(task, "scope_expansion_required",
                            f"改动超出允许范围: {', '.join(out_of_scope)}",
                            extra={"out_of_scope": out_of_scope, "verify_only": True})
                return
        resolution = task.get("model_resolution") or {}
        trail = task.get("switch_trail") or []
        trail_summary = []
        for item in trail:
            if not isinstance(item, dict):
                continue
            entry = {k: item.get(k) for k in
                     ("from_provider", "to_provider", "model", "reason", "status", "result", "phase", "at")
                     if item.get(k) is not None}
            trail_summary.append(entry)

        def _real_switches(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [item for item in entries if item.get("from_provider") and item.get("to_provider")
                    and item.get("from_provider") != item.get("to_provider")]

        dev_switch_count = len(_real_switches(
            [item for item in trail_summary if not str(item.get("phase") or "").startswith("review")]))
        review_switch_count = len(_real_switches(
            [item for item in trail_summary if str(item.get("phase") or "").startswith("review")]))
        dev_provider = task.get("development_provider") or task.get("actual_provider") or task.get("current_provider")
        dev_model = task.get("development_model") or task.get("actual_model") or task.get("current_model")
        last_review = next((r for r in reversed(task.get("review_history") or [])
                            if isinstance(r, dict) and r.get("round", 0) > 0), {})
        review_provider = (task.get("final_review_provider") or last_review.get("actual_provider")
                           or (task.get("current_provider") if last_review else None))
        review_model = (task.get("final_review_model") or last_review.get("actual_model")
                        or (task.get("current_model") if last_review else None))
        # 已知恢复时间：仅当 Hub 确实给出了最早重试时间时才展示
        recoveries = []
        for item in (task.get("runtime_skipped") or []) + list((task.get("decision") or {}).get("skipped") or []):
            if isinstance(item, dict) and isinstance(item.get("earliestRetryAtMs"), (int, float)):
                recoveries.append({"provider": item.get("provider"),
                                   "earliestRetryAtMs": item.get("earliestRetryAtMs")})
        brief = {
            "task_id": task["id"],
            "status": "completed",
            "task_type": task.get("task_type"),
            "executor": task.get("executor") or "pi",
            "provider": dev_provider,
            "model": dev_model,
            "model_version": {"canonical": resolution.get("canonical") or dev_model,
                              "version": resolution.get("version"),
                              "dynamic": bool(resolution.get("dynamic")),
                              "family": resolution.get("family")},
            "development": {"provider": dev_provider, "model": dev_model,
                            "switch_count": dev_switch_count},
            "session_id": task.get("session_id"),
            "changes": {k: changes.get(k) or [] for k in ("added", "modified", "deleted")},
            "verification": {"command": verification.get("command"), "exit_code": verification.get("exit_code")},
            "review": {
                "rounds": sum(1 for r in (task.get("review_history") or []) if isinstance(r, dict) and r.get("round", 0) > 0),
                "final_verdict": verdict,
                "rework_rounds": task.get("rework_rounds", 0),
                "provider": review_provider, "model": review_model,
                "switch_count": review_switch_count,
            },
            "switch_trail": trail_summary,
            "provider_trail": {
                "start_provider": (task.get("start_provider") or resolution.get("start_provider")
                                   or (trail_summary[0].get("from_provider") if trail_summary else None)
                                   or dev_provider),
                "end_provider": dev_provider,
                "switch_count": fo.count_real_switches(trail_summary),
                "development": {"switch_count": dev_switch_count},
                "review": {"switch_count": review_switch_count},
            },
            "next_assignment_hint": (
                f"本次实际使用 {dev_provider}/{dev_model}；下次可直接沿用相同模型简写或该渠道"
            ),
            "stats": {
                "durations": dict((task.get("stats") or {}).get("durations") or {}),
            },
            "notes": "风险提示: 独立审查基于当前改动列表与验证证据；业务目标外风险未覆盖。",
        }
        if recoveries:
            brief["known_recoveries"] = recoveries
        task["final_brief"] = brief
        task["review_verdict"] = verdict
        task["p3_finalized"] = True
        task["p3_stage"] = "final"
        task["status"] = "completed"
        task["current_step"] = "completed"
        task["result"] = task.get("b1_result") or (
            f"完成（审查 {verdict}，返工 {task.get('rework_rounds', 0)} 轮）；"
            + h.changes_summary(changes)
            + f"；验证 exit={verification.get('exit_code')}"
        )
        self._save(task)
        self._queue_notify_released(task)
