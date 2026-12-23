#!/usr/bin/env python3
"""P2 local scheduler: one dispatch -> provider selection -> Pi RPC with session-preserving switch.

Standard library only. Persists task summaries under the state dir; Pi processes live
inside this scheduler process (MCP server), one active RPC per task.
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if __package__:
    from . import stats as stats_mod
    from . import failover as fo
else:
    import stats as stats_mod
    import failover as fo

PI_BIN = "/Users/qianqian/.local/bin/pi"
NODE_BIN = "node"
HUB_QUERY_SCRIPT = "/Users/qianqian/Workspace/plugins/pi-workbuddy-hub/bin/pool-status.mjs"
HUB_PROVIDERS = {"workbuddy", "workbuddy-global"}

DEFAULT_ROUTES: dict[str, list[list[str]]] = {
    "deepseek-v4.1-flash": [
        ["workbuddy-global", "deepseek-v4.1-flash"],
        ["workbuddy", "deepseek-v4.1-flash"],
        ["opencode-go", "deepseek-v4.1-flash"],
    ],
    "deepseek-v4-pro": [
        ["workbuddy", "deepseek-v4-pro"],
        ["opencode-go", "deepseek-v4-pro"],
    ],
    "hy4flash-free": [
        ["workbuddy-global", "hy4flash-free"],
        ["workbuddy", "hy4flash-free"],
    ],
    "gpt-6.3-astra": [["openai-codex", "gpt-6.3-astra"]],
}
DEFAULT_PAID_FALLBACKS: dict[str, list[list[str]]] = {
    "deepseek-v4.1-flash": [["deepseek", "deepseek-flash"]],
    "deepseek-v4-pro": [["deepseek", "deepseek-pro"]],
}
DEFAULT_REVIEW_MODELS: list[list[str]] = fo.DEFAULT_REVIEW_MODELS
COMPLETED_STATUSES = {"completed", "failed", "blocked_needs_decision", "cancelled", "waiting_question"}
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
DEFAULT_MAX_WAIT_SEC = 240.0
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
DEFAULT_MAX_RESULT_CHARS = 1_000_000

def max_wait_sec() -> float:
    """单次 wait 的安全上限；默认 240s（避开客户端 300s 硬超时），可用环境变量覆盖。"""
    raw = os.environ.get("AGENT_DISPATCH_MAX_WAIT_SEC")
    if raw not in (None, ""):
        try:
            value = float(raw)
            if value > 0:
                return max(0.1, value)
        except (TypeError, ValueError):
            pass
    return DEFAULT_MAX_WAIT_SEC


def max_result_chars() -> int:
    """result 完整返回的字符上限（默认 1,000,000，远高于正常长报告）；仅防极端超大输出。"""
    raw = os.environ.get("AGENT_DISPATCH_MAX_RESULT_CHARS")
    if raw not in (None, ""):
        try:
            value = int(float(raw))
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass
    return DEFAULT_MAX_RESULT_CHARS


def validate_thinking(value: Any, label: str = "thinking") -> str:
    level = str(value or "").strip().lower()
    if level not in THINKING_LEVELS:
        raise ValueError(f"{label} 非法：{value!r}（仅支持 {' / '.join(THINKING_LEVELS)}）")
    return level


def validate_positive_timeout(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
        raise ValueError(f"{label} 必须为正数：{value!r}")
    return float(value)


@dataclass
class SchedulerConfig:
    state_dir: Path
    pi_bin: str = PI_BIN
    node_bin: str = NODE_BIN
    hub_query_script: str = HUB_QUERY_SCRIPT
    session_dir: str | None = None
    default_model: str = "deepseek-v4.1-flash"
    default_thinking: str = "low"
    review_thinking: str = "low"
    review_idle_timeout_sec: float = 120.0
    review_total_timeout_sec: float = 1200.0
    bugfix_skill_path: str = "/Users/qianqian/Workspace/skills/oil-bug-fix/SKILL.md"
    review_skill_path: str = "/Users/qianqian/Workspace/skills/oil-code-review/SKILL.md"
    approval_ttl_sec: float = 300.0
    stall_after_sec: float = 300.0
    config_path: str | None = None
    routes: dict[str, list[list[str]]] = field(default_factory=lambda: copy.deepcopy(DEFAULT_ROUTES))
    paid_fallbacks: dict[str, list[list[str]]] = field(default_factory=lambda: copy.deepcopy(DEFAULT_PAID_FALLBACKS))
    routes_configured: bool = False
    provider_aliases: dict[str, str] = field(default_factory=lambda: dict(fo.DEFAULT_PROVIDER_ALIASES))
    provider_order: list[str] = field(default_factory=lambda: list(fo.DEFAULT_PROVIDER_ORDER))
    provider_order_configured: bool = False
    paid_providers: list[str] = field(default_factory=lambda: list(fo.DEFAULT_PAID_PROVIDERS))
    model_shortcuts: dict[str, str] = field(default_factory=lambda: dict(fo.DEFAULT_MODEL_SHORTCUTS))
    model_equivalents: dict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: copy.deepcopy(fo.DEFAULT_MODEL_EQUIVALENTS))
    models_store_path: str | None = None
    review_models: list[list[str]] = field(
        default_factory=lambda: copy.deepcopy(fo.DEFAULT_REVIEW_MODELS))

    def __post_init__(self) -> None:
        validate_thinking(self.default_thinking, "default_thinking")
        validate_thinking(self.review_thinking, "review_thinking")
        validate_positive_timeout(self.review_idle_timeout_sec, "review_idle_timeout_sec")
        validate_positive_timeout(self.review_total_timeout_sec, "review_total_timeout_sec")
        # 允许构造时传简写/字符串/列表形式，统一规范化并拒绝非法格式
        self.review_models = fo.normalize_review_models(self.review_models, self.provider_aliases)

    @classmethod
    def load(cls, state_dir: str | Path, config_path: str | None = None) -> "SchedulerConfig":
        cfg = cls(state_dir=Path(state_dir))
        if config_path:
            cfg.config_path = str(Path(config_path).expanduser().resolve())
            data = json.loads(Path(config_path).read_text(encoding="utf-8"))
            for key in ("pi_bin", "node_bin", "hub_query_script", "session_dir", "default_model",
                        "default_thinking", "review_thinking",
                        "review_idle_timeout_sec", "review_total_timeout_sec",
                        "bugfix_skill_path", "review_skill_path", "approval_ttl_sec", "stall_after_sec",
                        "models_store_path"):
                if key in data and data[key] is not None:
                    setattr(cfg, key, data[key])
            validate_thinking(cfg.default_thinking, "default_thinking")
            validate_thinking(cfg.review_thinking, "review_thinking")
            validate_positive_timeout(cfg.review_idle_timeout_sec, "review_idle_timeout_sec")
            validate_positive_timeout(cfg.review_total_timeout_sec, "review_total_timeout_sec")
            if "routes" in data:
                cfg.routes = data["routes"]
                cfg.routes_configured = True
            if "paid_fallbacks" in data:
                cfg.paid_fallbacks = data["paid_fallbacks"]
            if isinstance(data.get("provider_aliases"), dict):
                merged = dict(fo.DEFAULT_PROVIDER_ALIASES)
                merged.update({str(k): str(v) for k, v in data["provider_aliases"].items() if k and v})
                cfg.provider_aliases = merged
            if isinstance(data.get("provider_order"), (list, tuple)):
                resolved: list[str] = []
                for item in data["provider_order"]:
                    provider = fo.resolve_alias(item, cfg.provider_aliases)
                    if provider and provider not in resolved:
                        resolved.append(provider)
                if resolved:
                    cfg.provider_order = resolved
                    cfg.provider_order_configured = True
            if isinstance(data.get("paid_providers"), (list, tuple)):
                resolved_paid: list[str] = []
                for item in data["paid_providers"]:
                    provider = fo.resolve_alias(item, cfg.provider_aliases)
                    if provider and provider not in resolved_paid:
                        resolved_paid.append(provider)
                cfg.paid_providers = resolved_paid
            if isinstance(data.get("model_shortcuts"), dict):
                merged_shortcuts = dict(fo.DEFAULT_MODEL_SHORTCUTS)
                merged_shortcuts.update({str(k): str(v) for k, v in data["model_shortcuts"].items() if k and v})
                cfg.model_shortcuts = merged_shortcuts
            if isinstance(data.get("model_equivalents"), dict):
                merged_equiv = copy.deepcopy(fo.DEFAULT_MODEL_EQUIVALENTS)
                for key, value in data["model_equivalents"].items():
                    merged_equiv[str(key)] = value if isinstance(value, list) else []
                cfg.model_equivalents = merged_equiv
            if "review_models" in data and data["review_models"] is not None:
                cfg.review_models = fo.normalize_review_models(data["review_models"], cfg.provider_aliases)
        return cfg


class PiRpc:
    def __init__(self, args: list[str], cwd: str, env: dict[str, str] | None = None):
        self.proc = subprocess.Popen(args, cwd=cwd, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     start_new_session=True, env=env)
        self.records: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self) -> None:
        assert self.proc.stdout is not None
        while True:
            raw = self.proc.stdout.readline()
            if not raw:
                break
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                continue
            if isinstance(obj, dict):
                obj["_received_at"] = time.monotonic()
            with self.lock:
                self.records.append(obj)

    def send(self, obj: dict[str, Any]) -> bool:
        if self.proc.stdin is None:
            return False
        try:
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")
            self.proc.stdin.flush()
            return True
        except Exception:
            return False

    def snapshot(self, start: int) -> tuple[list[dict[str, Any]], int]:
        with self.lock:
            return list(self.records[start:]), len(self.records)

    def close(self, timeout: float = 5.0) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=timeout)
        except Exception:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            try:
                self.proc.wait(timeout=2)
            except Exception:
                pass
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass


def _now() -> float:
    return round(time.time(), 3)


def _compose_prompt(task: dict[str, Any]) -> str:
    acceptance = task.get("acceptance") or []
    acc_lines = "\n".join(f"- {item}" for item in acceptance) if isinstance(acceptance, list) else f"- {acceptance}"
    return (
        f"[Agent Dispatch 任务] 任务号: {task['id']}\n"
        f"项目目录: {task.get('executor_workdir') or task.get('project')}\n"
        f"用户原话: {task.get('user_request')}\n"
        f"验收标准:\n{acc_lines or '- 完成用户要求'}\n"
        f"任务类型: {task.get('task_type') or 'general'}\n"
        f"允许范围: {task.get('allowed_scope') or '项目目录内'}\n"
        "固定规则: 遵守项目 AGENTS.md 与 ~/Workspace/RULES.md；不要执行 git add/commit/push；"
        "不要修改允许范围之外的文件；遇需要决定时提出。完成后给出简明结果与验证证据。"
        "读文件/搜索代码优先使用原生 read/grep/find 并尽量合并读取，减少零碎 bash 往返。"
    )


def _compose_continuation(task: dict[str, Any], prev_provider: str, new_provider: str, reason: str) -> str:
    last_op = task.get("last_successful_operation")
    last_text = json.dumps(last_op, ensure_ascii=False) if last_op else "无"
    acc = task.get("acceptance") or []
    acc_text = "；".join(str(item) for item in acc) if isinstance(acc, list) else str(acc)
    return (
        f"[Agent Dispatch 续接] 任务号: {task['id']}\n"
        f"上一轮在 provider={prev_provider} 中断（原因: {reason}）。当前已切换 provider={new_provider}，"
        f"模型保持 {task.get('model')}。\n"
        f"最近一次成功操作记录: {last_text}\n"
        f"请先检查项目目录中已落盘的改动和上次工具执行结果，不要重复已完成的操作"
        f"（尤其不要重复写入、删除、提交或外部调用），然后继续完成原任务。\n"
        f"验收标准: {acc_text or '完成用户要求'}"
    )


class Scheduler:
    def __init__(self, config: SchedulerConfig):
        self.cfg = config
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        self._rpcs: dict[str, PiRpc] = {}
        self._runtime: dict[str, dict[str, Any]] = {}
        self._active_tasks: dict[str, dict[str, Any]] = {}
        self._task_guard_depth: dict[str, int] = {}
        self._catalog_cache: dict[str, tuple[float, set[tuple[str, str]]]] = {}
        # _registry_lock 仅保护上述全局映射字典；不用于包裹任何业务调用或阻塞步骤
        self._registry_lock = threading.RLock()
        # _task_locks：每个任务一把可重入锁，同一任务的状态操作串行化（防跨任务卡死 -> 按任务分锁）
        self._task_locks: dict[str, threading.RLock] = {}
        self._task_guard_locks: dict[str, threading.Lock] = {}
        # 每任务 in_flight 计数：长耗时阻塞步骤执行期间计数>0，防止重入 _drive
        self._in_flight: dict[str, int] = {}
        # 活跃阻塞步骤（如 verify / B2 审查）的可停止句柄
        self._active_blockers: dict[str, dict[str, Any]] = {}
        self._drive_workers: set[str] = set()
        self._watch_stop = threading.Event()
        self._watcher = threading.Thread(target=self._watch_loop, daemon=True)
        self._watcher.start()

    # ------------------------------------------------------------------ locks
    def _lock_for(self, task_id: str) -> threading.RLock:
        with self._registry_lock:
            lock = self._task_locks.get(task_id)
            if lock is None:
                lock = threading.RLock()
                self._task_locks[task_id] = lock
            return lock

    def _mark_in_flight(self, task_id: str) -> None:
        with self._registry_lock:
            self._in_flight[task_id] = self._in_flight.get(task_id, 0) + 1

    def _unmark_in_flight(self, task_id: str) -> None:
        with self._registry_lock:
            left = self._in_flight.get(task_id, 0) - 1
            if left > 0:
                self._in_flight[task_id] = left
            else:
                self._in_flight.pop(task_id, None)

    def _is_in_flight(self, task_id: str) -> bool:
        with self._registry_lock:
            return self._in_flight.get(task_id, 0) > 0

    def _register_blocker(self, task_id: str, blocker: dict[str, Any]) -> None:
        with self._registry_lock:
            self._active_blockers.setdefault(task_id, {})[blocker["id"]] = blocker

    def _unregister_blocker(self, task_id: str, blocker: dict[str, Any]) -> None:
        with self._registry_lock:
            bucket = self._active_blockers.get(task_id)
            if bucket is not None:
                bucket.pop(blocker["id"], None)
                if not bucket:
                    self._active_blockers.pop(task_id, None)

    def _request_cancel(self, task_id: str) -> dict[str, Any] | None:
        """置 cancel_requested 并停止该任务当前的阻塞进程（verify / B2 审查）。"""
        with self._registry_lock:
            task = self._active_tasks.get(task_id)
            if task is not None:
                task["cancel_requested"] = True
            blockers = list((self._active_blockers.get(task_id) or {}).values())
        for blocker in blockers:
            try:
                proc = blocker.get("proc")
                if proc is not None and proc.poll() is None:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    except Exception:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
            except Exception:
                pass
        return task

    def _cancel_requested(self, task: dict[str, Any]) -> bool:
        if task.get("cancel_requested"):
            return True
        if self._cancelled_on_disk(task):
            task["cancel_requested"] = True
            return True
        return False

    # ------------------------------------------------------------------ storage
    def _task_path(self, task_id: str) -> Path:
        return self.cfg.state_dir / f"{task_id}.json"

    # ---- statistics live in stats.py; thin delegates keep the scheduler API stable
    _new_role_stats = staticmethod(stats_mod.new_role_stats)
    _normalize_usage = staticmethod(stats_mod.normalize_usage)
    _refresh_role_stats = staticmethod(stats_mod.refresh_role_stats)

    def _init_stats(self, task: dict[str, Any], accepted_at: float | None = None) -> None:
        stats_mod.init_stats(task, accepted_at)

    def _ensure_stats(self, task: dict[str, Any]) -> dict[str, Any]:
        return stats_mod.ensure_stats(task)

    def _add_role_usage(self, task: dict[str, Any], role_name: str, usage: Any) -> None:
        stats_mod.add_role_usage(task, role_name, usage)

    def _mark_role_usage_unknown(self, task: dict[str, Any], role_name: str) -> None:
        stats_mod.mark_role_usage_unknown(task, role_name)

    def _add_role_duration(self, task: dict[str, Any], role_name: str, seconds: float) -> None:
        stats_mod.add_role_duration(task, role_name, seconds)

    def _mark_actual_start(self, task: dict[str, Any]) -> None:
        stats_mod.mark_actual_start(task)

    def _record_model_wait(self, task: dict[str, Any], rt: dict[str, Any], received_monotonic: float | None) -> bool:
        return stats_mod.record_model_wait(task, rt, received_monotonic)

    def _record_switch_stats(self, task: dict[str, Any], prev_provider: Any, new_provider: Any,
                             model: Any, reason: str, started_at: float) -> None:
        stats_mod.record_switch_stats(task, prev_provider, new_provider, model, reason, started_at)

    def _finalize_run_stats(self, task: dict[str, Any], rt: dict[str, Any]) -> None:
        stats_mod.finalize_run_stats(task, rt)

    @contextmanager
    def _task_guard(self, task_id: str):
        """跨进程任务级互斥锁（同进程可重入）。

        同进程内的互斥锁必须是 RLock：_stop_task 持有 guard 时会在
        _stop_task_locked 里调用 _save，而 _save 会再次进入 _task_guard，
        非重入锁会造成同线程自死锁（cancel 卡死）。
        """
        with self._registry_lock:
            lock = self._task_guard_locks.get(task_id)
            if lock is None:
                lock = threading.RLock()
                self._task_guard_locks[task_id] = lock
        with lock:
            depth = self._task_guard_depth.get(task_id, 0)
            if depth > 0:
                self._task_guard_depth[task_id] = depth + 1
                try:
                    yield
                finally:
                    self._task_guard_depth[task_id] = depth
                return
            lock_dir = self.cfg.state_dir / "task_locks"
            lock_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lock_dir / f"{task_id}.lock"), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                self._task_guard_depth[task_id] = 1
                try:
                    yield
                finally:
                    self._task_guard_depth[task_id] = 0
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except Exception:
                        pass
            finally:
                os.close(fd)

    def _cancelled_on_disk(self, task: dict[str, Any]) -> bool:
        disk = self._load_disk(task["id"])
        if disk is not None and disk.get("status") == "cancelled":
            task.clear()
            task.update(disk)
            with self._registry_lock:
                self._active_tasks[task["id"]] = task
            return True
        return False

    def _save(self, task: dict[str, Any]) -> bool:
        with self._lock_for(task["id"]):
            with self._task_guard(task["id"]):
                stats = self._ensure_stats(task)
                if task.get("status") in ("completed", "failed", "cancelled") and stats.get("completed_at") is None:
                    stats["completed_at"] = _now()
                    accepted = stats.get("accepted_at") or task.get("created_at") or time.time()
                    stats["durations"]["total_sec"] = round(max(0.0, time.time() - float(accepted)), 3)
                disk_path = self._task_path(task["id"])
                disk = self._load_disk(task["id"])
                # 终端状态（completed/failed/cancelled）一旦落盘不得被旧的 running/reviewing 覆盖：
                # 旧进程/旧内存副本晚到时必须让位，而不是回滚终态。
                if (disk is not None and self._is_terminal_status(disk.get("status"))
                        and not self._is_terminal_status(task.get("status"))):
                    task.clear()
                    task.update(disk)
                    with self._registry_lock:
                        self._active_tasks[task["id"]] = task
                    return False
                if (disk is not None and disk.get("status") == "cancelled"
                        and task.get("status") != "cancelled"):
                    task.clear()
                    task.update(disk)
                    with self._registry_lock:
                        self._active_tasks[task["id"]] = task
                    return False
                with self._registry_lock:
                    self._active_tasks[task["id"]] = task
                task["updated_at"] = _now()
                tmp = disk_path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, disk_path)
                return True

    @staticmethod
    def _is_terminal_status(status: Any) -> bool:
        return status in TERMINAL_STATUSES

    def _load_disk(self, task_id: str) -> dict[str, Any] | None:
        path = self._task_path(task_id)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _load(self, task_id: str) -> dict[str, Any] | None:
        with self._lock_for(task_id):
            disk = self._load_disk(task_id)
            with self._registry_lock:
                active = self._active_tasks.get(task_id)
            if disk is None:
                return active
            if active is None:
                with self._registry_lock:
                    self._active_tasks[task_id] = disk
                return disk
            if active is not disk:
                # 不得用磁盘旧状态（如 reviewing）回退正在推进或已终态的内存状态。
                if self._is_terminal_status(active.get("status")):
                    return active
                if (self._is_terminal_status(disk.get("status"))
                        or float(disk.get("updated_at") or 0) >= float(active.get("updated_at") or 0)):
                    active.clear()
                    active.update(disk)
            return active

    @staticmethod
    def _is_queued_task(task: dict[str, Any]) -> bool:
        decision = task.get("decision") if isinstance(task.get("decision"), dict) else {}
        return (task.get("status") == "blocked_needs_decision"
                and decision.get("reason") == "repo_locked")

    def _queue_position_of(self, task: dict[str, Any]) -> int | None:
        """同仓库排队任务中的 1-based 顺位（仅本地观测，不触发模型调用）。"""
        if not self._is_queued_task(task):
            return None
        root = task.get("queued_lock_root")
        try:
            me_at = float(task.get("queued_at") or 0.0)
            me_seq = int(task.get("queued_seq") or 0)
            me_created = float(task.get("created_at") or 0.0)
        except Exception:
            return 1
        earlier = 0
        try:
            paths = list(self.cfg.state_dir.glob("*.json"))
        except Exception:
            paths = []
        for path in paths:
            if path.stem == task.get("id"):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict) or not self._is_queued_task(data):
                continue
            if data.get("queued_lock_root") != root:
                continue
            try:
                other = (float(data.get("queued_at") or 0.0), int(data.get("queued_seq") or 0),
                         float(data.get("created_at") or 0.0), str(data.get("id") or ""))
            except Exception:
                continue
            if other < (me_at, me_seq, me_created, str(task.get("id") or "")):
                earlier += 1
        return earlier + 1

    def _supervisor_of(self, task: dict[str, Any], progress: dict[str, Any] | None = None) -> dict[str, Any]:
        """零模型 Token 消耗的本地监工摘要：只基于已有任务字段与运行期观测推断。"""
        now = time.time()
        progress = progress if progress is not None else self._progress_of(task, now)
        status = str(task.get("status") or "")
        queued = self._is_queued_task(task)
        decision = task.get("decision") if isinstance(task.get("decision"), dict) else {}
        classification = str(progress.get("classification") or "")
        should_stop = bool(progress.get("should_stop"))
        limit = max_wait_sec()
        waited = float(progress.get("waited_sec") or 0.0)
        quiet = float(progress.get("quiet_sec") or 0.0)
        p3_stage = str(task.get("p3_stage") or "")
        current_step = str(task.get("current_step") or "")
        with self._registry_lock:
            rt = dict(self._runtime.get(task.get("id") or "", {}) or {})
        active_tools = rt.get("active_tools") or {}

        # phase
        if status in ("completed", "failed", "cancelled"):
            phase = status
        elif queued:
            phase = "queued"
        elif status == "waiting_question":
            phase = "waiting_question"
        elif status == "blocked_needs_decision":
            phase = "blocked_needs_decision"
        elif status == "reviewing":
            phase = "verifying" if task.get("verification") is None else "reviewing"
        elif p3_stage == "reworking" or current_step == "reworking":
            phase = "reworking"
        elif current_step == "verifying":
            phase = "verifying"
        elif current_step == "switching_provider" or status == "switching":
            phase = "running"
        elif status in ("running", "created"):
            phase = "running"
        else:
            phase = status or "running"

        # alive
        if status in TERMINAL_STATUSES:
            alive = False
        elif status in ("waiting_question",) or (status == "blocked_needs_decision" and not queued):
            alive = False
        elif should_stop or classification in ("stalled", "disconnected"):
            alive = False
        elif status == "running" or queued or status in ("reviewing", "switching", "created"):
            alive = True
        else:
            alive = False

        attention_required = bool(status == "waiting_question" or (status == "blocked_needs_decision" and not queued))

        # delay_reasons：只写真实观测到的数据，不编造
        reasons: list[str] = []
        if queued:
            pos = self._queue_position_of(task)
            detail = decision.get("detail") or "等待同仓库写入锁"
            pos_text = f"（当前排第 {pos} 位）" if pos else ""
            reasons.append(f"正在排队等待同仓写入锁{pos_text}：{detail}")
        if active_tools:
            names = sorted({str(v.get("toolName")) for v in active_tools.values() if v.get("toolName")})
            started = [float(v.get("start_received_at") or 0.0) for v in active_tools.values()]
            span = ""
            if started:
                span = f"，已持续约 {int(max(0.0, time.monotonic() - min(started)))}s"
            reasons.append(f"工具运行中: {', '.join(names) if names else '未知工具'}{span}")
        if rt.get("retrying"):
            reasons.append("模型请求自动重试中")
        last_op = task.get("last_successful_operation")
        if isinstance(last_op, dict) and last_op.get("tool"):
            at = last_op.get("at")
            age = ""
            if isinstance(at, (int, float)):
                age = f"，距今约 {int(max(0.0, now - float(at)))}s"
            reasons.append(f"最近成功操作: {last_op.get('tool')}{age}")
        history = task.get("failure_history") if isinstance(task.get("failure_history"), list) else []
        if history:
            recent = [item for item in history[-50:]
                      if isinstance(item, dict) and isinstance(item.get("at"), (int, float))
                      and now - float(item.get("at")) <= 300]
            count = len(recent) if recent else len(history)
            tool = (history[-1] or {}).get("tool") if isinstance(history[-1], dict) else None
            reasons.append(f"近期发生 {count} 次工具失败并重试" + (f"（最近: {tool}）" if tool else ""))
        trail = task.get("switch_trail") if isinstance(task.get("switch_trail"), list) else []
        real_switches = fo.count_real_switches(trail)
        if real_switches:
            last = trail[-1] if isinstance(trail[-1], dict) else {}
            reason_kind = last.get("reason") or "未知原因"
            reasons.append(f"已发生 {real_switches} 次渠道切换（最近原因: {reason_kind}）")
        review_rounds = sum(1 for r in (task.get("review_history") or [])
                            if isinstance(r, dict) and int(r.get("round") or 0) > 0)
        if review_rounds:
            reasons.append(f"已进入独立审查（第 {review_rounds} 轮）")
        rework_rounds = int(task.get("rework_rounds") or 0)
        if rework_rounds:
            reasons.append(f"已进入第 {rework_rounds} 轮返工")
        if status == "waiting_question":
            title = (task.get("question") or {}).get("title") if isinstance(task.get("question"), dict) else None
            reasons.append("等待用户回答 Pi 的提问" + (f"：{title}" if title else ""))
        elif status == "blocked_needs_decision" and not queued:
            detail = decision.get("detail") or decision.get("reason") or "需要 A 决策"
            reasons.append(f"任务已暂停等待决策：{detail}")
        elif status == "reviewing":
            if phase == "verifying":
                reasons.append("B1 已完成，正在隔离副本执行快验（或写回前校验）")
            else:
                reasons.append("快验已通过，正在独立只读审查中")
        elif status == "running" and not queued:
            if classification == "model_retry":
                reasons.append("模型请求重试中")
            elif classification == "stalled":
                reasons.append(f"已静默 {quiet}s，无新事件/工具输出，疑似僵死")
            elif classification == "disconnected":
                reasons.append(f"执行器进程已退出且无新事件（静默 {quiet}s）")
            elif classification == "waiting_model" and not reasons:
                reasons.append("等待模型响应或事件")
            elif classification == "long_tool" and not any("工具运行中" in r for r in reasons):
                reasons.append("长工具运行中")
        if status in TERMINAL_STATUSES:
            reasons = []
        elif not reasons:
            reasons.append("任务刚起步，等待模型或执行器响应" if waited < 120 else "任务持续推进中")

        # recommended_action / next_wait_sec
        if status in TERMINAL_STATUSES:
            action = "done"
            next_wait = 0
        elif attention_required:
            action = "handle_attention"
            next_wait = 0
        elif not alive:
            action = "notify_user"
            next_wait = 0
        else:
            action = "continue_wait"
            if queued:
                next_wait = 60 if waited < 60 else 120
            elif phase == "running" and waited < 120:
                next_wait = 150
            else:
                next_wait = 240
            next_wait = int(min(float(next_wait), float(limit)))
            next_wait = max(1, next_wait) if limit >= 1 else 1
            if phase in ("verifying", "reviewing", "reworking"):
                next_wait = max(1, int(min(240.0, float(limit))))

        # summary
        pretty = {
            "queued": "排队等待同仓写入锁", "running": "执行中", "verifying": "快验中",
            "reviewing": "独立审查中", "reworking": "返工中", "waiting_question": "等待用户回答",
            "blocked_needs_decision": "等待 A 决策", "completed": "已完成", "failed": "已失败",
            "cancelled": "已取消",
        }.get(phase, phase)
        if status in TERMINAL_STATUSES:
            summary = f"任务{pretty}，无需继续等待。"
        elif attention_required:
            summary = f"任务{pretty}（{reasons[0] if reasons else '需要人工介入'}），请处理后再继续。"
        elif not alive:
            summary = f"任务疑似异常（{reasons[0] if reasons else '无进展'}），建议通知用户并核实，不建议继续空等。"
        else:
            tail = "；".join(reasons[:3])
            summary = f"任务仍在推进（{pretty}，已耗时约 {int(waited)}s）：{tail}；建议继续 wait 约 {next_wait}s。"

        return {
            "alive": bool(alive),
            "phase": phase,
            "delay_reasons": reasons,
            "next_wait_sec": int(next_wait),
            "recommended_action": action,
            "summary": summary,
        }

    def _bounded_result_text(self, task: dict[str, Any], field: str, text: Any) -> Any:
        """完整保留长文本；仅在极端超大输出时显式标记截断并落盘完整文件（绝不静默截断）。"""
        if not isinstance(text, str):
            return text
        limit = max_result_chars()
        if len(text) <= limit:
            if not task.get(f"{field}_truncated"):
                task.pop(f"{field}_truncated", None)
                task.pop(f"{field}_full_path", None)
                task.pop(f"{field}_original_chars", None)
            return text
        results_dir = self.cfg.state_dir / "results"
        results_dir.mkdir(parents=True, exist_ok=True)
        full_path = results_dir / f"{task['id']}-{field}.txt"
        full_path.write_text(text, encoding="utf-8")
        try:
            os.chmod(full_path, 0o600)
        except Exception:
            pass
        task[f"{field}_truncated"] = True
        task[f"{field}_full_path"] = str(full_path)
        task[f"{field}_original_chars"] = len(text)
        marker = (f"\n\n[结果过长已截断：原文 {len(text)} 字符，仅保留前 {limit} 字符；"
                  f"完整输出已保存到文件 {full_path}]")
        return text[:limit] + marker

    def _snapshot(self, task: dict[str, Any]) -> dict[str, Any]:
        fields = (
            "id", "status", "project", "model", "executor", "current_provider", "current_model",
            "actual_provider", "actual_model", "session_id", "result", "error", "question",
            "decision", "switch_trail", "last_successful_operation", "current_step",
            "question_answer", "last_question_answer", "question_send_failed", "stats",
            "acceptance", "user_request", "task_type", "allowed_scope", "created_at", "updated_at",
            "controller", "controller_history", "queued_at", "queued_lock_root", "dequeued_at",
            "result_truncated", "result_full_path", "result_original_chars",
        )
        snap = {key: task.get(key) for key in fields if key in task}
        snap["task_id"] = task["id"]
        status = task.get("status")
        if task.get("question_at") is not None and status == "waiting_question":
            snap["question_at"] = task.get("question_at")
        snap["progress"] = self._progress_of(task)
        snap["supervisor"] = self._supervisor_of(task, snap["progress"])
        queue_position = self._queue_position_of(task)
        if queue_position is not None:
            snap["queue_position"] = queue_position
        if isinstance(task.get("stats"), dict):
            snap["stats"] = stats_mod.strip_internal_stats(task["stats"])
        for key in ("pending_approval", "approval_history", "failure_history"):
            if key in task:
                snap[key] = task[key]
        # P6 轻量反馈：模型解析锁定版本、起止渠道与已知恢复时间（仅当真存在时展示）
        resolution = task.get("model_resolution")
        if isinstance(resolution, dict) and resolution.get("canonical"):
            snap["model_version"] = {"canonical": resolution.get("canonical"),
                                     "version": resolution.get("version"),
                                     "dynamic": bool(resolution.get("dynamic")),
                                     "family": resolution.get("family"),
                                     "start_provider": resolution.get("start_provider")}
        trail = task.get("switch_trail") or []
        snap["switch_count"] = fo.count_real_switches(trail)
        return snap

    # ------------------------------------------------------------------ probes
    def _catalog_rows(self, model_request: str) -> set[tuple[str, str]]:
        """Pi 可用目录（带缓存）。

        成功结果缓存 60s；空/失败结果只做 5s 短路缓存（避免频繁拉起子进程，
        同时不会把短暂异常/瞬间空目录锁死整个任务）。
        """
        cache_key = str(model_request)
        now = time.time()
        with self._registry_lock:
            cached = self._catalog_cache.get(cache_key)
        if cached is not None:
            ttl = 60 if cached[1] else 5
            if now - cached[0] < ttl:
                return cached[1]
        env = dict(os.environ, PI_OFFLINE="1")
        try:
            args = [self.cfg.pi_bin, "--list-models"]
            if cache_key:
                args.append(cache_key)
            proc = subprocess.run(args, capture_output=True, text=True, timeout=30, env=env)
            rows: set[tuple[str, str]] = set()
            for line in proc.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0] != "provider":
                    rows.add((parts[0], parts[1]))
        except Exception:
            rows = set()
        with self._registry_lock:
            self._catalog_cache[cache_key] = (now, rows)
        return rows

    def _catalog(self, model_request: str) -> set[tuple[str, str]]:
        return self._catalog_rows(model_request)

    def _catalog_all(self) -> set[tuple[str, str]]:
        """全目录：空搜索一次拉取（真 Pi 与 fake Pi 均支持），不再循环拉起子进程兜底。"""
        return self._catalog_rows("")

    def _model_names(self) -> dict[str, str]:
        """读取 Pi 本地目录显示名（models-store.json），用于核实可信等价映射。"""
        candidates: list[Path] = []
        if self.cfg.models_store_path:
            candidates.append(Path(self.cfg.models_store_path).expanduser())
        agent_dir = os.environ.get("PI_CODING_AGENT_DIR")
        if agent_dir:
            # 显式指定了 agent 目录（含测试隔离目录）时不再回退到真实 home 目录
            candidates.append(Path(agent_dir).expanduser() / "models-store.json")
        else:
            candidates.append(Path.home() / ".pi" / "agent" / "models-store.json")
        for path in candidates:
            try:
                if not path.is_file():
                    continue
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            names: dict[str, str] = {}
            if isinstance(data, dict):
                for provider, info in data.items():
                    models = info.get("models") if isinstance(info, dict) else None
                    if not isinstance(models, list):
                        continue
                    for item in models:
                        if not isinstance(item, dict) or not item.get("id"):
                            continue
                        model_id = str(item["id"])
                        name = item.get("name") or item.get("displayName")
                        if name:
                            names[f"{provider}/{model_id}"] = str(name)
                            names.setdefault(model_id, str(name))
            if names:
                return names
        return {}

    def _catalog_models_for(self, provider: str) -> list[str]:
        rows = self._catalog_all()
        return sorted({m for p, m in rows if p == provider})

    def _resolve_model_spec(self, task: dict[str, Any]) -> dict[str, Any]:
        """解析任务请求的模型：固定简写 / 动态家族（flash/pro/hy）+ 起始渠道。"""
        raw = str(task.get("model") or "")
        shortcuts = self.cfg.model_shortcuts or {}
        spec = str(shortcuts.get(raw, raw)).strip()
        # 动态家族：动态从起始渠道的 Pi 可用目录按数字版本选最新稳定精确型号
        if spec.startswith("dynamic:"):
            family = spec.split(":", 1)[1].strip().lower()
            return self._resolve_dynamic_family(task, family)
        # 固定模型简写（配置里映射到具体 canonical 型号）
        canonical = spec
        versions = fo.parse_version(canonical)
        return {"status": "resolved", "canonical": canonical, "version": ".".join(map(str, versions)) if versions else None,
                "channel_model": canonical, "dynamic": False}

    def _resolve_dynamic_family(self, task: dict[str, Any], family: str) -> dict[str, Any]:
        if family not in fo.FAMILY_ID_PATTERNS:
            return {"status": "unknown_family", "family": family}
        start = task.get("locked_provider") or task.get("start_provider")
        if not start:
            order = task.get("provider_order") or self.cfg.provider_order or []
            start = order[0] if order else None
        if not start:
            return {"status": "no_start_provider", "family": family}
        # 从起始渠道的 Pi 可用目录选最新稳定精确型号
        provider_models = self._catalog_models_for(start)
        names = self._model_names()
        provider_names = {m: names.get(f"{start}/{m}", "") for m in provider_models}
        resolved = fo.resolve_dynamic_model(family, provider_models, provider_names)
        if resolved.get("status") != "resolved":
            resolved["start_provider"] = start
            return resolved
        # 锁定版本 canonical；跨渠道只能精确同款或可信等价映射
        resolved.update({"dynamic": True, "family": family, "start_provider": start,
                         "canonical": resolved["canonical"], "version": resolved["version"]})
        return resolved

    def _hub_query(self, provider: str, model: str) -> dict[str, Any]:
        try:
            script = Path(self.cfg.hub_query_script)
            if not script.exists():
                return {"status": "error"}
            proc = subprocess.run([self.cfg.node_bin, str(script), provider, model], capture_output=True,
                                  text=True, timeout=15)
            if proc.returncode != 0:
                return {"status": "error"}
            data = json.loads(proc.stdout)
            return {
                "status": data.get("status"),
                "earliestRetryAtMs": data.get("earliestRetryAtMs"),
                "reasons": data.get("reasons"),
                "tryableAccounts": data.get("tryableAccounts"),
                "totalAccounts": data.get("totalAccounts"),
            }
        except Exception:
            return {"status": "error"}

    def _provider_candidates(self, task: dict[str, Any]) -> tuple[str, str | None, list[str], list[dict[str, Any]]]:
        """为任务算出锁定型号与合法渠道顺序（不管当前是否可用）。

        返回 (canonical_model, dynamic_start_provider, ordered_providers, skipped)。
        优先级：显式锁定 provider（不回退） > 任务 provider_order > 配置默认顺序。
        """
        skipped: list[dict[str, Any]] = []
        aliases = self.cfg.provider_aliases
        locked = task.get("locked_provider")
        if isinstance(locked, str) and locked:
            resolved_locked = fo.resolve_alias(locked, aliases) or locked
            locked = resolved_locked
            task["locked_provider"] = resolved_locked
        model_spec = task.get("model_resolution")
        if not isinstance(model_spec, dict) or model_spec.get("request") != task.get("model"):
            model_spec = self._resolve_model_spec(task)
            model_spec["request"] = task.get("model")
            task["model_resolution"] = model_spec
        if model_spec.get("status") != "resolved":
            return "", None, [], [{"provider": None, "reason": model_spec.get("status") or "model_unresolved",
                                   "detail": model_spec}]
        canonical = str(model_spec["canonical"])
        dynamic = bool(model_spec.get("dynamic"))
        start = model_spec.get("start_provider") if dynamic else task.get("start_provider")

        # 旧式显式 routes（含不显式 provider_order 的静态旧配置）兼容：显式配置了 routes
        # 且未配置 provider_order 时，仍按 routes[model] 的 provider 顺序优先。
        route_order: list[str] = []
        if self.cfg.routes_configured and not self.cfg.provider_order_configured:
            entries = (self.cfg.routes or {}).get(canonical) or (self.cfg.routes or {}).get(str(task.get("model"))) or []
            for entry in entries:
                if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                    provider = fo.resolve_alias(entry[0], aliases) or str(entry[0])
                    if provider not in route_order:
                        route_order.append(provider)

        if locked:
            ordered = [locked]
        else:
            raw_order: list[Any] = []
            task_order = task.get("provider_order")
            if task_order:
                raw_order = list(task_order)
            elif route_order:
                raw_order = list(route_order)
            elif self.cfg.provider_order:
                raw_order = list(self.cfg.provider_order)
            ordered, alias_skipped = fo.normalize_provider_list(raw_order, aliases)
            skipped.extend(alias_skipped)
            # 指定为起点（动态或固定模型均适用）：起点渠道排首位，失效后按许可顺序继续
            if start and not locked:
                ordered = [start] + [p for p in ordered if p != start]
        return canonical, start, ordered, skipped

    def _channel_model(self, provider: str, canonical: str) -> tuple[str | None, str]:
        rows = self._catalog_all()
        if not rows:
            # 目录不可读取：绝不能假定授权存在；返回空让上游按 not_authorized 处理
            return None, "not_authorized_or_model_missing"
        return fo.channel_model_for(provider, canonical, rows, self.cfg.model_equivalents, self._model_names())

    def _hub_skip_entry(self, provider: str, channel_model: str) -> dict[str, Any] | None:
        if provider not in HUB_PROVIDERS:
            return None
        hub = self._hub_query(provider, channel_model)
        if hub.get("status") != "unavailable":
            return None
        entry: dict[str, Any] = {"provider": provider, "reason": "pool_unavailable"}
        for key in ("earliestRetryAtMs",):
            if hub.get(key):
                entry[key] = hub.get(key)
        if hub.get("reasons"):
            entry["reasons"] = hub.get("reasons")
        if hub.get("totalAccounts") is not None:
            entry["tryableAccounts"] = hub.get("tryableAccounts")
            entry["totalAccounts"] = hub.get("totalAccounts")
        return entry

    def _switch_candidate_order(self, task: dict[str, Any]) -> list[str]:
        plan = [str(entry[0]) for entry in (task.get("provider_plan") or [])
                if isinstance(entry, (list, tuple)) and entry]
        entries, _ = self._candidate_entries(task)
        order = list(plan)
        for entry in entries:
            if str(entry[0]) not in order:
                order.append(str(entry[0]))
        return order

    @staticmethod
    def _append_switch_trail(task: dict[str, Any], from_provider: Any, to_provider: Any,
                             model: Any, reason: str, *, phase: str | None = None,
                             status: str = "started", extra: dict[str, Any] | None = None) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "from_provider": from_provider, "to_provider": to_provider,
            "model": model, "reason": reason, "at": _now(),
        }
        if phase is not None:
            entry["phase"] = phase
        entry["status"] = status
        if extra:
            entry.update(extra)
        task.setdefault("switch_trail", []).append(entry)
        return entry

    def _requires_write_lock(self, task: dict[str, Any]) -> bool:
        return True

    def _next_channel_candidate(self, task: dict[str, Any], tried: list[str], skipped: list[dict[str, Any]],
                                *, order: list[str], resolve_model, provider_allowed) -> tuple[str, str] | None:
        for candidate in order:
            if candidate in tried:
                continue
            candidate_model, match = resolve_model(candidate)
            if not candidate_model:
                if match:
                    skipped.append({"provider": candidate, "reason": match})
                continue
            if not provider_allowed(candidate, candidate_model):
                skipped.append({"provider": candidate, "reason": "paid_approval_required",
                                "model": candidate_model})
                continue
            hub_skip = self._hub_skip_entry(candidate, candidate_model)
            if hub_skip is not None:
                skipped.append(hub_skip)
                continue
            return candidate, candidate_model
        return None

    def _candidate_entries(self, task: dict[str, Any]) -> tuple[list[list[Any]], list[dict[str, Any]]]:
        """把所有合法渠道解析成 [provider, channel_model, canonical_model, match, paid] 列表。

        旧 routes 只决定候选顺序，不构成付费授权；配置的付费渠道始终标记 paid=True，
        必须在具体调用前由当前任务的 channel + 精确版本审批放行。
        """
        canonical, _start, ordered, skipped = self._provider_candidates(task)
        if canonical == "":
            return [], skipped
        paid_set = set(self.cfg.paid_providers or [])
        entries: list[list[Any]] = []
        for provider in ordered:
            channel_model, match = self._channel_model(provider, canonical)
            if not channel_model:
                skipped.append({"provider": provider, "reason": match})
                continue
            paid = provider in paid_set
            entries.append([provider, channel_model, canonical, match, paid])
        return entries, skipped

    def _resolve_providers(self, task: dict[str, Any]) -> tuple[list[list[str]], list[dict[str, Any]]]:
        """返回当前可用的免费 [[provider, channel_model], ...]（保持顺序，不循环）与跳过原因。

        付费渠道不进入自动可用列表：只有用户明确批准后才由审批流程单独启动。
        """
        entries, skipped = self._candidate_entries(task)
        if not entries and not skipped:
            return [], []
        # 用户直接指定的起点/锁定渠道就是付费渠道：先请求明确授权，不能先跑其他免费渠道。
        if entries and bool(entries[0][4]):
            skipped = list(skipped) + [{"provider": entries[0][0], "reason": "paid_approval_required"}]
            return [], skipped
        usable: list[list[str]] = []
        for entry in entries:
            provider, channel_model, paid = entry[0], entry[1], bool(entry[4])
            if paid:
                # 付费渠道只作为审批选项，绝不在未批准前自动调用
                continue
            hub_skip = self._hub_skip_entry(provider, channel_model)
            if hub_skip is not None:
                skipped.append(hub_skip)
                continue
            usable.append([provider, channel_model])
        return usable, skipped

    def _filter_candidates(self, model: str, candidates: list[list[str]], skipped: list[dict[str, Any]],
                           locked: bool) -> tuple[list[list[str]], list[dict[str, Any]]]:
        """兼容旧调用：按精确 model 过滤候选。"""
        rows = self._catalog_rows(model) or self._catalog_all()
        usable: list[list[str]] = []
        for provider, exact_model in candidates:
            if exact_model != model:
                skipped.append({"provider": provider, "reason": "model_mismatch_not_same"})
                continue
            if (provider, exact_model) not in rows:
                skipped.append({"provider": provider, "reason": "not_authorized_or_model_missing"})
                continue
            hub_skip = self._hub_skip_entry(provider, exact_model)
            if hub_skip is not None:
                skipped.append(hub_skip)
                continue
            usable.append([provider, exact_model])
        return usable, skipped

    def _decision(self, task: dict[str, Any], skipped: list[dict[str, Any]], reason: str, locked: bool) -> dict[str, Any]:
        options: list[dict[str, Any]] = []
        retries = [item["earliestRetryAtMs"] for item in skipped if isinstance(item.get("earliestRetryAtMs"), (int, float))]
        if retries:
            options.append({
                "id": "wait_recovery", "label": "等待恢复",
                "earliestRetryAtMs": min(retries),
                "description": "等相关 Provider 账号冷却/额度恢复后再派发，期间不调用模型、不扣费。",
            })
        choices = sorted(set(self.cfg.routes.keys()) | set(self.cfg.model_shortcuts.keys()))
        options.append({
            "id": "change_model", "label": "改选模型",
            "choices": choices,
            "description": "换一个已有授权的模型重新派发。",
        })
        # 付费渠道：显式配置的 paid_fallbacks + 同款型号解析到付费渠道的候选（如动态 flash -> ds）
        paid_entries: list[tuple[str, str]] = []
        if not locked:
            for provider, exact_model in self.cfg.paid_fallbacks.get(task["model"], []):
                rows = self._catalog_all()
                if (provider, exact_model) in rows:
                    paid_entries.append((provider, exact_model))
        try:
            entries, _ = self._candidate_entries(task)
            for entry in entries:
                provider, channel_model, _canonical, _match, paid = entry[0], entry[1], entry[2], entry[3], entry[4]
                if paid and (provider, channel_model) not in paid_entries:
                    paid_entries.append((provider, channel_model))
        except Exception:
            pass
        approval = None
        if paid_entries:
            approval = self._create_approval(
                task, "authorize_paid",
                [f"{provider}:{exact_model}" for provider, exact_model in paid_entries],
                risk="可能产生付费渠道费用",
                consequence_if_denied="不调用付费渠道，任务保持暂停",
            )
            for provider, exact_model in paid_entries:
                options.append({
                    "id": f"authorize_paid:{provider}:{exact_model}:{approval['approval_id']}",
                    "label": "授权付费切换", "provider": provider, "model": exact_model,
                    "approval_id": approval["approval_id"],
                    "description": "需你明确授权后才使用该付费渠道；未经授权不会调用。",
                })
        safe_skipped = [
            {key: item.get(key) for key in ("provider", "reason", "earliestRetryAtMs", "reasons", "tryableAccounts", "totalAccounts")
             if item.get(key) is not None}
            for item in skipped
        ]
        decision: dict[str, Any] = {"reason": reason, "locked": locked, "skipped": safe_skipped, "options": options}
        if approval is not None:
            decision["approval"] = {k: approval[k] for k in (
                "approval_id", "task_id", "operation", "scope", "risk", "consequence_if_denied",
                "created_at", "expires_at", "status")}
        return decision

    # ------------------------------------------------------------------ Pi RPC run loop
    def _runtime_of(self, task: dict[str, Any]) -> dict[str, Any]:
        with self._registry_lock:
            rt = self._runtime.get(task["id"])
            if rt is None:
                rt = self._runtime.setdefault(task["id"], {
                    "cursor": 0, "settled": False, "aborted": False, "last_error": None, "final_text": "",
                    "model_mismatch": None, "process_exited": False,
                    "session_expected": None, "session_mismatch": None,
                    "last_event_at": None, "process_started_at": None, "active_tools": {}, "pending_tools": {},
                    "retrying": False, "abort_for_repeat": False,
                })
            return rt

    def _get_rpc(self, task_id: str) -> PiRpc | None:
        with self._registry_lock:
            return self._rpcs.get(task_id)

    def _pop_rpc(self, task_id: str) -> PiRpc | None:
        with self._registry_lock:
            return self._rpcs.pop(task_id, None)

    def _set_rpc(self, task_id: str, rpc: PiRpc) -> None:
        with self._registry_lock:
            self._rpcs[task_id] = rpc

    def _current_change_fingerprint(self, task: dict[str, Any]) -> str:
        return ""

    def _lock_root_for(self, project: str) -> str:
        try:
            proc = subprocess.run(["git", "-C", str(project), "rev-parse", "--show-toplevel"],
                                  capture_output=True, text=True, timeout=10)
            if proc.returncode == 0 and proc.stdout.strip():
                return str(Path(proc.stdout.strip()).resolve())
        except Exception:
            pass
        return str(Path(project).resolve())

    def _lock_path_for(self, project: str) -> Path:
        digest = hashlib.sha256(self._lock_root_for(project).encode("utf-8")).hexdigest()[:16]
        lock_dir = self.cfg.state_dir / "locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        return lock_dir / f"{digest}.lock"

    def _update_lock_file(self, task: dict[str, Any]) -> None:
        path = task.get("write_lock")
        if not path:
            return
        try:
            Path(path).write_text(json.dumps({
                "task_id": task["id"], "project": task["project"],
                "lock_root": self._lock_root_for(task["project"]),
                "executor_pid": task.get("executor_pid"), "at": _now(),
            }, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _pid_alive(self, pid: Any) -> bool:
        try:
            pid_int = int(pid)
        except Exception:
            return False
        if pid_int <= 0:
            return False
        try:
            os.kill(pid_int, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except Exception:
            return False
        try:
            stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid_int)],
                                  capture_output=True, text=True, timeout=5).stdout.strip()
            if not stat or stat.startswith("Z"):
                return False
        except Exception:
            pass
        return True

    def _acquire_write_lock(self, task: dict[str, Any]) -> str | None:
        path = self._lock_path_for(task["project"])
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(fd, json.dumps({
                "task_id": task["id"], "project": task["project"],
                "lock_root": self._lock_root_for(task["project"]),
                "executor_pid": task.get("executor_pid"), "at": _now(),
            }, ensure_ascii=False).encode("utf-8"))
            os.close(fd)
            task["write_lock"] = str(path)
            return None
        except FileExistsError:
            try:
                holder = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                holder = {}
            if holder.get("task_id") == task["id"]:
                task["write_lock"] = str(path)
                return None
            return f"仓库写入锁已被任务 {holder.get('task_id', '未知')} 持有"
        except Exception as exc:
            return f"无法获取仓库写入锁: {exc}"

    def _release_write_lock(self, task: dict[str, Any]) -> bool:
        path = task.get("write_lock")
        if not path:
            return True
        pid = task.get("executor_pid")
        if pid and self._pid_alive(pid):
            # 无法确认原执行器已停止时禁止释放写入锁
            return False
        try:
            p = Path(path)
            if p.exists():
                try:
                    holder = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    holder = {}
                if holder.get("task_id") in (None, task["id"]):
                    p.unlink()
        except Exception:
            return False
        task.pop("write_lock", None)
        task.pop("executor_pid", None)
        return True

    def _stop_external_executor(self, task: dict[str, Any]) -> bool:
        pid = task.get("executor_pid")
        if not pid:
            return True
        if not self._pid_alive(pid):
            return True
        try:
            os.killpg(os.getpgid(int(pid)), signal.SIGTERM)
        except Exception:
            try:
                os.kill(int(pid), signal.SIGTERM)
            except Exception:
                pass
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if not self._pid_alive(pid):
                return True
            time.sleep(0.05)
        try:
            os.killpg(os.getpgid(int(pid)), signal.SIGKILL)
        except Exception:
            try:
                os.kill(int(pid), signal.SIGKILL)
            except Exception:
                pass
        deadline = time.time() + 2.0
        while time.time() < deadline:
            if not self._pid_alive(pid):
                return True
            time.sleep(0.05)
        return not self._pid_alive(pid)

    def _create_approval(self, task: dict[str, Any], operation: str, scope: Any, risk: str,
                         consequence_if_denied: str, ttl_sec: float | None = None) -> dict[str, Any]:
        if task.get("pending_approval") is not None:
            self._resolve_approval(task, "superseded", "新的审批请求已创建")
        now = time.time()
        ttl = self.cfg.approval_ttl_sec if ttl_sec is None else ttl_sec
        expires = now + max(0.05, float(ttl))
        approval = {
            "approval_id": "apr-" + secrets.token_hex(5), "task_id": task["id"],
            "operation": operation, "scope": scope, "risk": risk,
            "consequence_if_denied": consequence_if_denied,
            "created_at": _now(), "expires_at": expires, "status": "pending",
        }
        task["pending_approval"] = approval
        task.setdefault("approval_history", []).append(dict(approval))
        return approval

    def _resolve_approval(self, task: dict[str, Any], status: str, note: str | None = None) -> None:
        approval = task.get("pending_approval")
        if approval is None:
            return
        history = task.get("approval_history") or []
        for item in history:
            if item.get("approval_id") == approval.get("approval_id"):
                item.update({"status": status, "resolved_at": _now()})
                if note:
                    item["note"] = note
                break
        task["pending_approval"] = None

    def _validate_approval(self, task: dict[str, Any], operation: str, approval_id: str | None = None,
                           now: float | None = None) -> str | None:
        if task.get("status") == "cancelled":
            self._resolve_approval(task, "revoked", "任务已取消")
            return "任务已取消，迟到的批准无效"
        approval = task.get("pending_approval")
        if approval is None:
            return "没有待处理的审批请求"
        if approval_id is not None and approval.get("approval_id") != approval_id:
            return "审批编号不匹配或已失效，旧审批不能授权新操作"
        if approval.get("operation") != operation:
            return "批准的操作与请求不匹配"
        if approval.get("status") != "pending":
            return "审批请求已失效"
        now = time.time() if now is None else now
        if now >= float(approval.get("expires_at") or 0):
            self._resolve_approval(task, "expired", "超过有效期")
            return "批准已过期，请重新发起请求"
        return None

    def _progress_of(self, task: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        with self._registry_lock:
            rt = self._runtime.get(task["id"], {})
        status = task.get("status")
        created = task.get("created_at") or now
        waited = round(max(0.0, now - float(created)), 2)
        last_event = rt.get("last_event_at") or rt.get("process_started_at") or created
        quiet = round(max(0.0, now - float(last_event)), 2)
        base = {"status": status, "waited_sec": waited, "quiet_sec": quiet}
        if status in ("completed", "failed", "cancelled"):
            return {**base, "classification": status, "can_continue": False, "should_stop": False,
                    "last_activity": "任务已结束"}
        if status == "waiting_question":
            return {**base, "classification": "waiting_user", "can_continue": True, "should_stop": False,
                    "last_activity": "等待用户回答 Pi 的提问"}
        if status == "blocked_needs_decision":
            decision = task.get("decision") or {}
            if decision.get("reason") == "repo_locked":
                return {**base, "classification": "queued", "can_continue": True, "should_stop": False,
                        "last_activity": "仓库写入锁被占用，任务排队等待"}
            return {**base, "classification": "waiting_user", "can_continue": True, "should_stop": False,
                    "last_activity": "等待 A 决策或审批"}
        if status == "running":
            active = rt.get("active_tools") or {}
            if active:
                names = sorted({str(v.get("toolName")) for v in active.values() if v.get("toolName")})
                return {**base, "classification": "long_tool", "can_continue": True, "should_stop": False,
                        "active_tools": names, "last_activity": "工具运行中: " + ",".join(names)}
            if rt.get("retrying"):
                return {**base, "classification": "model_retry", "can_continue": True, "should_stop": False,
                        "last_activity": "模型请求重试中"}
            if quiet >= float(self.cfg.stall_after_sec):
                rpc = self._get_rpc(task["id"])
                alive = rpc is not None and rpc.proc.poll() is None
                return {**base, "classification": "stalled" if alive else "disconnected",
                        "can_continue": bool(alive), "should_stop": True,
                        "last_activity": f"已静默 {quiet}s，无新事件/工具输出"}
            return {**base, "classification": "waiting_model", "can_continue": True, "should_stop": False,
                    "last_activity": "等待模型响应或事件"}
        return {**base, "classification": status or "unknown", "can_continue": False, "should_stop": False,
                "last_activity": "状态未知"}

    def _prepare_task(self, task: dict[str, Any], args: dict[str, Any]) -> None:
        pass

    def _preflight(self, task: dict[str, Any]) -> None:
        pass

    def _acquire_dispatch_lock(self, task: dict[str, Any], args: dict[str, Any]) -> str | None:
        """P3 在 preflight 拷贝隔离副本前先取仓库写入锁；锁被占用时保存排队态。"""
        return None

    def _release_dispatch_lock(self, task: dict[str, Any]) -> None:
        """派发失败/暂停时释放预取的写入锁。"""
        pass

    def _queue_notify_released(self, task: dict[str, Any]) -> None:
        """任务释放写入锁后通知排队器尝试 FIFO 出队。"""
        pass

    def _watch_extra(self) -> None:
        """后台监视线程每轮额外执行的钩子（队列出队等）。"""
        pass

    def _initial_prompt(self, task: dict[str, Any]) -> str:
        return _compose_prompt(task)

    def _extra_pi_args(self, task: dict[str, Any]) -> list[str]:
        return []

    def _on_pi_session_ready(self, task: dict[str, Any], extra_args: list[str]) -> None:
        pass

    def _pre_start_skill_check(self, task: dict[str, Any]) -> str | None:
        return None

    def _wrap_pi_command(self, task: dict[str, Any], args: list[str]) -> list[str]:
        return args

    def _pi_env(self, task: dict[str, Any]) -> dict[str, str] | None:
        return None

    def _handle_success(self, task: dict[str, Any], rt: dict[str, Any]) -> bool:
        return False

    def _capture_pause_state(self, task: dict[str, Any], reason: str) -> None:
        """阻塞/暂停前保存必要现场（P3 保存阶段与隔离副本指纹）。"""
        return None

    def _resume_after_paid(self, task: dict[str, Any], provider: str, model: str) -> bool:
        """付费审批通过后从正确阶段续接（P3 覆盖）；返回 True 表示已接管。"""
        if task.get("p3_enabled"):
            return False
        if not task.get("session_id"):
            return False
        prev_provider = task.get("current_provider")
        if prev_provider and prev_provider != provider:
            self._append_switch_trail(task, prev_provider, provider, model,
                                      "paid_approved", phase="b1")
        task["status"] = "switching"
        task["current_step"] = "switching_provider"
        self._save(task)
        prompt = _compose_continuation(task, str(prev_provider or ""), provider, "provider_unavailable")
        switch_started = time.time()
        self._start_pi(task, provider, model, prompt, resume=True)
        if prev_provider != provider:
            self._record_switch_stats(task, prev_provider, provider, model, "paid_approved", switch_started)
        self._save(task)
        return True

    def _wait_for_pi_session(self, task: dict[str, Any], rpc: PiRpc, rt: dict[str, Any],
                             timeout: float = 15.0) -> tuple[str | None, str | None]:
        """发送任务前先等 get_state 并校验会话身份；失败时绝不发送 prompt。"""
        expected = rt.get("session_expected")
        deadline = time.time() + timeout
        while time.time() < deadline:
            recs, rt["cursor"] = rpc.snapshot(rt["cursor"])
            for rec in recs:
                if rec.get("type") == "response" and rec.get("command") == "get_state":
                    if not rec.get("success"):
                        return None, "会话身份校验失败：get_state 返回失败，未发送任务"
                    data = rec.get("data") or {}
                    sid = data.get("sessionId") or data.get("session_id")
                    if not sid:
                        return None, "会话身份校验失败：get_state 未返回会话号，未发送任务"
                    if expected and sid != expected:
                        rt["session_mismatch"] = {"expected": expected, "actual": sid}
                        return None, f"会话身份校验失败（期望 {expected}，实际 {sid}），未发送任务"
                    task["session_id"] = sid
                    return sid, None
            if rpc.proc.poll() is not None:
                return None, "会话身份校验失败：Pi 进程在发送任务前退出，未发送任务"
            time.sleep(0.05)
        return None, "会话身份校验失败：等待 get_state 响应超时，未发送任务"

    def _start_pi(self, task: dict[str, Any], provider: str, exact_model: str, prompt: str, resume: bool) -> None:
        with self._lock_for(task["id"]):
            self._start_pi_locked(task, provider, exact_model, prompt, resume)

    def _block_for_paid_approval(self, task: dict[str, Any], provider: str, exact_model: str) -> None:
        self._capture_pause_state(task, "paid_approval_required")
        decision = self._decision(task, [{"provider": provider, "reason": "paid_approval_required"}],
                                  "paid_approval_required", locked=bool(task.get("locked_provider")))
        decision["detail"] = "调用付费渠道前需要当前任务、渠道与准确版本的明确授权；未授权前不会调用"
        task["status"] = "blocked_needs_decision"
        task["current_step"] = "blocked_needs_decision"
        task["decision"] = decision
        task["error"] = None
        self._save(task)
        self._queue_notify_released(task)

    def _start_pi_locked(self, task: dict[str, Any], provider: str, exact_model: str, prompt: str, resume: bool) -> None:
        if task.get("status") == "cancelled" or self._cancelled_on_disk(task):
            return
        locked = task.get("locked_provider")
        if locked and provider != locked:
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = f"已锁定 Provider={locked}，拒绝跨渠道切换到 {provider}"
            self._save(task)
            return
        if provider in set(self.cfg.paid_providers or []):
            canonical = str((task.get("model_resolution") or {}).get("canonical") or task.get("model") or "")
            if not fo.has_valid_paid_approval(task, provider, canonical, exact_model):
                self._block_for_paid_approval(task, provider, exact_model)
                return
        skill_error = self._pre_start_skill_check(task)
        if skill_error is not None:
            if task.get("status") == "blocked_needs_decision":
                self._save(task)
                return
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = skill_error
            self._save(task)
            return
        extra_args = self._extra_pi_args(task)
        thinking = validate_thinking(task.get("thinking") or self.cfg.default_thinking)
        args = [self.cfg.pi_bin, "--mode", "rpc", "--provider", provider, "--model", exact_model,
                "--thinking", thinking, *extra_args]
        if self.cfg.session_dir:
            args.extend(["--session-dir", self.cfg.session_dir])
        expected_session = task.get("session_id") if resume else None
        if resume:
            if not expected_session:
                task["status"] = "failed"
                task["current_step"] = "failed"
                task["error"] = "无法续接：缺少原 Pi 会话号，不静默新开会话"
                self._save(task)
                return
            args.extend(["--session", expected_session])
        lock_error = self._acquire_write_lock(task) if self._requires_write_lock(task) else None
        if lock_error is not None:
            task["status"] = "blocked_needs_decision"
            task["current_step"] = "blocked_needs_decision"
            task["decision"] = {"reason": "repo_locked", "detail": lock_error, "locked": False, "skipped": [],
                                "options": [{"id": "stop_task", "label": "停止并交 A 处理"}]}
            self._save(task)
            return
        task["current_provider"] = provider
        task["current_model"] = exact_model
        task["current_step"] = "running"
        task["status"] = "running"
        task["question"] = None
        task["error"] = None
        workdir = task.get("executor_workdir") or task["project"]
        argv = self._wrap_pi_command(task, args)
        rpc = PiRpc(argv, str(Path(workdir)), env=self._pi_env(task))
        task["executor_pid"] = rpc.proc.pid
        self._update_lock_file(task)
        self._set_rpc(task["id"], rpc)
        started_at = time.time()
        with self._registry_lock:
            self._runtime[task["id"]] = {
                "cursor": 0, "settled": False, "aborted": False, "last_error": None, "final_text": "",
                "model_mismatch": None, "process_exited": False,
                "session_expected": expected_session, "session_mismatch": None,
                "last_event_at": started_at, "process_started_at": started_at,
                "active_tools": {}, "pending_tools": {}, "retrying": False, "abort_for_repeat": False,
                "stats_role": "B1", "prompt_sent_monotonic": None, "executor": "pi",
                "pending_usage": None,
            }
        self._mark_actual_start(task)
        rpc.send({"id": "state", "type": "get_state"})
        sid, session_error = self._wait_for_pi_session(task, rpc, self._runtime_of(task))
        if session_error is not None:
            rpc.close()
            self._pop_rpc(task["id"])
            self._release_write_lock(task)
            task.pop("executor_pid", None)
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = session_error
            self._save(task)
            self._queue_notify_released(task)
            return
        self._on_pi_session_ready(task, extra_args)
        # 握手完成后才开始计模型等待，避免把 _wait_for_pi_session 算进 model_wait_sec
        self._runtime_of(task)["prompt_sent_monotonic"] = time.monotonic()
        rpc.send({"id": f"prompt-{task['id']}", "type": "prompt", "message": prompt})
        self._save(task)
        self._pump(task)

    def _pump(self, task: dict[str, Any]) -> None:
        with self._lock_for(task["id"]):
            self._pump_locked(task)

    def _pump_locked(self, task: dict[str, Any]) -> None:
        rpc = self._get_rpc(task["id"])
        if rpc is None:
            return
        rt = self._runtime_of(task)
        records, rt["cursor"] = rpc.snapshot(rt["cursor"])
        if records:
            rt["last_event_at"] = time.time()
        changed = False
        failure_sample = None
        for rec in records:
            rtype = rec.get("type")
            model_event = rtype in ("message_update", "tool_execution_start", "auto_retry_start")
            if rtype in ("message_start", "message_end"):
                msg = rec.get("message")
                model_event = isinstance(msg, dict) and msg.get("role") == "assistant"
            if model_event and self._record_model_wait(task, rt, rec.get("_received_at")):
                changed = True
            if rtype == "message_update":
                usage = rec.get("usage")
                if isinstance(usage, dict):
                    rt["pending_usage"] = usage
                changed = True
            elif rtype == "extension_ui_request" and rec.get("method") in ("select", "input", "confirm", "editor"):
                task["question"] = {k: rec.get(k) for k in ("id", "method", "title", "message", "options")}
                task["question_at"] = _now()
                task["status"] = "waiting_question"
                task["current_step"] = "waiting_question"
                changed = True
            elif rtype == "response" and rec.get("command") == "get_state" and rec.get("success"):
                data = rec.get("data") or {}
                sid = data.get("sessionId") or data.get("session_id")
                if sid:
                    expected = rt.get("session_expected")
                    if expected and sid != expected:
                        rt["session_mismatch"] = {"expected": expected, "actual": sid}
                        changed = True
                    else:
                        task["session_id"] = sid
                        changed = True
            elif rtype == "message_end":
                msg = rec.get("message") or {}
                if msg.get("role") == "assistant":
                    parts = [c.get("text", "") for c in msg.get("content") or [] if c.get("type") == "text"]
                    if parts:
                        rt["final_text"] = "".join(parts)
                    expected_provider = task.get("current_provider")
                    expected_model = task.get("current_model")
                    actual_provider = msg.get("provider")
                    actual_model = msg.get("model")
                    if actual_provider:
                        task["actual_provider"] = actual_provider
                    if actual_model:
                        task["actual_model"] = actual_model
                    if (actual_provider and actual_provider != expected_provider) or (
                            actual_model and actual_model != expected_model):
                        rt["model_mismatch"] = {
                            "expected_provider": expected_provider, "expected_model": expected_model,
                            "actual_provider": actual_provider, "actual_model": actual_model,
                        }
                    if msg.get("stopReason") == "error":
                        rt["last_error"] = msg.get("errorMessage") or "assistant error"
                    else:
                        # 先断连/自动重试后最终正常 stop：必须清除前一次错误，不能丢失有效结果；
                        # 若最终仍是 error 会在上面重新写入，取消/模型/会话不符优先于 last_error。
                        rt["last_error"] = None
                    usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else rec.get("usage")
                    if not isinstance(usage, dict):
                        usage = rt.get("pending_usage")
                    if isinstance(usage, dict):
                        self._add_role_usage(task, str(rt.get("stats_role") or "B1"), usage)
                    else:
                        # 缺少 usage 的助手回复不能当作 0：整角色 Token/费用标为未知
                        self._mark_role_usage_unknown(task, str(rt.get("stats_role") or "B1"))
                    rt["pending_usage"] = None
                    changed = True
            elif rtype == "tool_execution_start":
                tool_id = str(rec.get("toolCallId") or "")
                info = {"toolName": rec.get("toolName"), "args": rec.get("args"), "started_at": _now(),
                        "start_received_at": rec.get("_received_at")}
                rt.setdefault("active_tools", {})[tool_id] = info
                rt.setdefault("pending_tools", {})[tool_id] = info
                changed = True
            elif rtype == "tool_execution_end":
                tool_id = str(rec.get("toolCallId") or "")
                info = (rt.get("pending_tools") or {}).pop(tool_id, None) or {}
                (rt.get("active_tools") or {}).pop(tool_id, None)
                is_error = bool(rec.get("isError"))
                if not is_error:
                    task["last_successful_operation"] = {
                        "tool": rec.get("toolName"), "tool_call_id": rec.get("toolCallId"),
                        "is_error": False, "at": _now(),
                    }
                    rt["last_failure_sig"] = None
                else:
                    # 同批事件只能观察一次代码状态。采样时已经启动的工具不算下一轮。
                    if failure_sample is None:
                        failure_sample = (self._current_change_fingerprint(task), time.monotonic())
                    self._note_tool_failure(task, rt, rec, info, *failure_sample)
                    if rt.get("abort_for_repeat"):
                        changed = True
                        break
                changed = True
            elif rtype == "auto_retry_start":
                rt["retrying"] = True
                changed = True
            elif rtype == "auto_retry_end":
                rt["retrying"] = False
                changed = True
            elif rtype == "agent_settled":
                rt["settled"] = True
                rt["aborted"] = bool(rec.get("aborted"))
                rt["retrying"] = False
                changed = True
        if rpc.proc.poll() is not None and not rt["settled"]:
            rt["process_exited"] = True
            rt["retrying"] = False
            changed = True
        if task.get("status") == "waiting_question" and (rt.get("process_exited") or rpc.proc.poll() is not None):
            question = task.get("question")
            task["question"] = question
            task["status"] = "blocked_needs_decision"
            task["current_step"] = "blocked_needs_decision"
            task["decision"] = {
                "reason": "question_executor_lost",
                "detail": "执行器在等待回答期间失联；已保留问题与回答，不会自动切换 Provider 或报告完成",
                "question": question,
                "answer": None,
                "locked": False, "skipped": [],
                "options": [{"id": "stop_task", "label": "停止并交 A 处理"}],
            }
            rt["cleanup_executor"] = True
            changed = True
        if changed:
            self._save(task)

    def _note_tool_failure(self, task: dict[str, Any], rt: dict[str, Any], rec: dict[str, Any],
                           info: dict[str, Any], changes_fp: str, sampled_at: float) -> None:
        tool_name = rec.get("toolName") or info.get("toolName")
        args = info.get("args")
        result = rec.get("result")
        try:
            error_text = json.dumps(result, ensure_ascii=False)
        except Exception:
            error_text = str(result)
        error_excerpt = error_text[:300]
        args_summary = json.dumps(args, ensure_ascii=False)[:200] if args is not None else ""
        signature = hashlib.sha256(json.dumps({
            "tool": tool_name, "args": args, "error": error_excerpt, "changes_fp": changes_fp,
        }, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
        history = task.setdefault("failure_history", [])
        if rt.get("last_failure_sig") != signature:
            rt["last_failure_sig"] = signature
            rt["first_failure_sample_at"] = sampled_at
        # 同一签名保留第一次采样时间，快速连续输出也能跨采样识别无进展。
        first_sample = rt["first_failure_sample_at"]
        started = info.get("start_received_at")
        attempt = 2 if changes_fp and started is not None and first_sample < started <= sampled_at else 1
        history.append({
            "signature": signature, "tool": tool_name, "args_summary": args_summary,
            "error": error_excerpt[:200], "changes_fp": changes_fp, "attempt": attempt, "at": _now(),
        })
        if len(history) > 50:
            task["failure_history"] = history[-50:]
        if attempt >= 2 and task.get("status") not in ("completed", "failed", "cancelled", "blocked_needs_decision"):
            attempts = [{"tool": item.get("tool"), "args": item.get("args_summary"), "error": item.get("error"),
                         "changes_fp": item.get("changes_fp"), "attempt": item.get("attempt")}
                        for item in history[-attempt:]]
            task["status"] = "blocked_needs_decision"
            task["current_step"] = "blocked_needs_decision"
            task["decision"] = {
                "reason": "repeated_failure_no_progress",
                "detail": f"同一命令与错误连续 {attempt} 轮且代码变化指纹未变（{changes_fp or '无'}），已暂停",
                "attempts": attempts,
                "suggestion": "请检查剩余问题：调整假设、缩小范围或人工处理",
                "locked": False, "skipped": [],
                "options": [{"id": "stop_task", "label": "停止并交 A 处理",
                             "description": "暂停自动流程，由 A 判断下一步。"}],
            }
            rt["abort_for_repeat"] = True

    def _failure_kind_of(self, task: dict[str, Any]) -> str | None:
        rt = self._runtime_of(task)
        if not rt["settled"] and not rt["process_exited"]:
            return None
        if rt["aborted"]:
            return "cancelled"
        if rt["model_mismatch"]:
            return "model_mismatch"
        if rt.get("session_mismatch"):
            return "session_mismatch"
        if rt["last_error"]:
            return fo.classify_provider_error(rt["last_error"])
        if not rt["settled"]:
            return "interrupted"
        if not rt["final_text"].strip():
            return "empty_result"
        return None

    def _finish_failure(self, task: dict[str, Any], kind: str) -> None:
        prev_provider = task.get("current_provider")
        rt_now = self._runtime_of(task)
        self._finalize_run_stats(task, rt_now)
        old_rpc = self._pop_rpc(task["id"])
        if old_rpc is not None:
            old_rpc.close()
        if not self._release_write_lock(task):
            task["status"] = "blocked_needs_decision"
            task["current_step"] = "blocked_needs_decision"
            task["decision"] = {
                "reason": "executor_stop_unconfirmed",
                "detail": "无法确认旧执行器已停止，写入锁保持不释放；禁止启动新执行器",
                "locked": False, "skipped": [],
                "options": [{"id": "stop_task", "label": "停止并交 A 处理"}],
            }
            self._save(task)
            return
        if kind == "cancelled":
            task["status"] = "cancelled"
            task["current_step"] = "cancelled"
            task["switch_trail"].append({"from_provider": prev_provider, "to_provider": None, "reason": kind, "at": _now()})
            self._save(task)
            self._queue_notify_released(task)
            return
        if kind == "model_mismatch":
            task["status"] = "failed"
            task["error"] = "实际 Provider/模型与要求的组合不一致，已停止（不静默换模型）"
            task["current_step"] = "failed"
            self._save(task)
            self._queue_notify_released(task)
            return
        if kind == "session_mismatch":
            mismatch = self._runtime_of(task).get("session_mismatch") or {}
            task["status"] = "failed"
            task["error"] = (
                f"续接会话身份不一致，已停止（期望 {mismatch.get('expected')}，实际 {mismatch.get('actual')}），不静默新开会话"
            )
            task["current_step"] = "failed"
            self._save(task)
            self._queue_notify_released(task)
            return
        if kind in fo.NON_SWITCH_KINDS:
            # 业务/工具错误、策略权限拒绝、上下文可能丢失等不得误切 Provider
            task.setdefault("non_switch_failures", []).append(
                {"provider": prev_provider, "reason": kind, "at": _now()})
            decision = self._decision(task, [], kind, locked=bool(task.get("locked_provider")))
            decision["detail"] = f"执行失败（{kind}），属于不可自动切换的错误类型；已停止等待 A 决策"
            task["status"] = "blocked_needs_decision"
            task["decision"] = decision
            task["current_step"] = "blocked_needs_decision"
            task["error"] = None
            self._save(task)
            self._queue_notify_released(task)
            return
        # 运行期自动切换：按许可顺序取下一家未试过的免费渠道（每家仅一次，不循环）。
        # tried 按阶段隔离：B1 开发 / 返工 / 独立审查各自独立尝试，不因上一阶段失败锁死下一阶段。
        phase = str(task.get("p3_stage") or "b1")
        tried_map = task.get("tried_by_phase")
        tried_map = tried_map if isinstance(tried_map, dict) else {}
        # 每轮返工/审查独立重试渠道：不同轮次按 round 隔离；首轮 B1 兼容旧 tried_providers
        if phase == "reworking":
            phase_key = f"reworking:{int(task.get('rework_rounds') or 0) + 1}"
        elif phase == "reviewing":
            phase_key = f"reviewing:{int(task.get('review_round') or 0) + 1}"
        else:
            phase_key = phase
        tried = set(tried_map.get(phase_key) or [])
        if not tried and phase == "b1":
            tried = set(task.get("tried_providers") or [])
        if prev_provider:
            tried.add(prev_provider)
        entries, _entry_skipped = self._candidate_entries(task)
        # 以 plan 为优先（已解析的可用顺序），plan 为空时回退到当前配置顺序
        order = self._switch_candidate_order(task)
        entry_by_provider = {str(entry[0]): entry for entry in entries}
        nxt: list[Any] | None = None
        skipped_runtime: list[dict[str, Any]] = []
        for provider in order:
            if provider in tried:
                continue
            info = entry_by_provider.get(provider)
            if info is not None and bool(info[4]):
                # 付费渠道：不自动切，留给审批选项
                continue
            if info is None:
                channel_model, match = self._channel_model(provider, str((task.get("model_resolution") or {}).get("canonical") or task.get("model")))
                if not channel_model:
                    tried.add(provider)
                    skipped_runtime.append({"provider": provider, "reason": match})
                    continue
            else:
                channel_model = str(info[1])
            hub_skip = self._hub_skip_entry(provider, channel_model)
            if hub_skip is not None:
                tried.add(provider)
                skipped_runtime.append(hub_skip)
                continue
            nxt = [provider, channel_model]
            break
        task["tried_providers"] = sorted(set(task.get("tried_providers") or []) | tried)
        tried_map[phase_key] = sorted(tried)
        task["tried_by_phase"] = tried_map
        if skipped_runtime:
            task.setdefault("runtime_skipped", []).extend(skipped_runtime)
        # 明确锁定 Provider（旧语义）绝不自动回退
        if nxt is not None and not task.get("locked_provider"):
            new_provider, exact_model = nxt
            self._append_switch_trail(
                task, prev_provider, new_provider, exact_model, kind,
                phase=task.get("p3_stage") or "b1", extra={"session_id": task.get("session_id")})
            task["status"] = "switching"
            task["current_step"] = "switching_provider"
            self._save(task)
            resume = bool(task.get("session_id"))
            prompt = (_compose_continuation(task, str(prev_provider), new_provider, kind)
                      if resume else self._initial_prompt(task))
            switch_started = time.time()
            self._start_pi(task, new_provider, exact_model, prompt, resume)
            if task.get("status") == "running" and self._get_rpc(task["id"]):
                task["switch_trail"][-1]["status"] = "started"
                task["switch_trail"][-1]["result"] = "started"
            self._record_switch_stats(task, prev_provider, new_provider, exact_model, kind, switch_started)
            self._save(task)
            return
        # 所有自动渠道用尽 -> 暂停（不循环）
        skipped = list(task.get("runtime_skipped") or [])
        skipped.extend({"provider": p, "reason": "failed_tried"} for p in sorted(tried))
        decision = self._decision(task, skipped, kind, locked=bool(task.get("locked_provider")))
        task["status"] = "blocked_needs_decision"
        task["decision"] = decision
        task["current_step"] = "blocked_needs_decision"
        task["error"] = None
        self._save(task)
        self._queue_notify_released(task)

    def _watch_loop(self) -> None:
        while not self._watch_stop.wait(0.15):
            try:
                with self._registry_lock:
                    task_ids = list(self._rpcs)
                for task_id in task_ids:
                    # 单个任务持其自己的 task_lock：只与同任务的 wait/reply/cancel 串行，
                    # 不阻塞其他任务，也避免与 wait/reply 并发抢读 cursor 或重复触发 B2 审查
                    should_drive = False
                    with self._lock_for(task_id):
                        rpc = self._get_rpc(task_id)
                        if rpc is None:
                            continue
                        task = self._load(task_id)
                        if task is None:
                            continue
                        try:
                            terminal = task.get("status") in ("cancelled", "failed", "completed")
                            if not terminal and not self._is_in_flight(task_id):
                                try:
                                    self._pump_locked(task)
                                except Exception:
                                    pass
                            rt = self._runtime_of(task)
                            terminal = task.get("status") in ("cancelled", "failed", "completed")
                            if rt.get("abort_for_repeat") or rt.get("cleanup_executor") or terminal:
                                self._finalize_run_stats(task, rt)
                                rpc = self._pop_rpc(task_id)
                                if rpc is not None:
                                    rpc.close(timeout=0.5)
                                self._release_write_lock(task)
                                rt["abort_for_repeat"] = False
                                rt["cleanup_executor"] = False
                                self._save(task)
                                self._queue_notify_released(task)
                            elif (not self._is_in_flight(task_id)
                                  and task.get("status") not in ("waiting_question", "blocked_needs_decision")
                                  and (rt.get("settled") or rt.get("process_exited"))):
                                # 派发方离线不调 wait/get 时，由后台安全推进结算与释放锁
                                should_drive = True
                        except Exception:
                            continue
                    if should_drive:
                        self._spawn_background_drive(task_id)
            except Exception:
                continue
            try:
                self._watch_extra()
            except Exception:
                continue

    def _spawn_background_drive(self, task_id: str) -> None:
        with self._registry_lock:
            if task_id in self._drive_workers:
                return
            self._drive_workers.add(task_id)

        def worker() -> None:
            try:
                task = self._load(task_id)
                if task is not None and task.get("status") not in ("cancelled", "failed", "completed"):
                    self._drive(task)
            except Exception:
                pass
            finally:
                with self._registry_lock:
                    self._drive_workers.discard(task_id)

        threading.Thread(target=worker, daemon=True).start()

    def _drive(self, task: dict[str, Any]) -> None:
        """Pump until terminal/question/blocked or needs wait."""
        with self._lock_for(task["id"]):
            if self._is_in_flight(task["id"]):
                # 同任务已有阻塞步骤在运行：不重入，不并发抢读 cursor/重复触发审查
                return
            self._drive_locked(task)

    def _pre_drive_check(self, task: dict[str, Any]) -> None:
        return

    def _call_blocking(self, task: dict[str, Any], fn, proc_getter=None):
        """执行长耗时阻塞步骤（verify / B2 审查 等）。

        调用方持 task_lock；本方法释放它并在结束时重新取锁，使同任务的 cancel
        能及时置 cancel_requested 并停止阻塞进程（例如 kill 审查 Pi）。
        """
        task_id = task["id"]
        blocker: dict[str, Any] = {"id": f"block-{threading.get_ident()}-{time.time_ns()}", "proc": None}
        self._mark_in_flight(task_id)
        self._register_blocker(task_id, blocker)
        lock = self._lock_for(task_id)
        # RLock 可能被同一线程嵌套持有（wait/reply/dispatch 外层再次进入 _lock_for）；
        # 必须整体释放到 0 层，cancel 才能及时拿到 task_lock 生效。
        saved_depth = None
        if hasattr(lock, "_release_save"):
            saved_depth = lock._release_save()
        else:  # pragma: no cover - 非 CPython 回退
            lock.release()
        try:
            return fn()
        finally:
            self._unregister_blocker(task_id, blocker)
            # 必须先恢复 task_lock 才清 in_flight 计数，避免出现无锁且不可重入的短暂窗口
            if saved_depth is not None:
                lock._acquire_restore(saved_depth)
            else:  # pragma: no cover
                lock.acquire()
            self._unmark_in_flight(task_id)

    def _set_blocker_proc(self, task_id: str, proc) -> None:
        with self._registry_lock:
            for blocker in (self._active_blockers.get(task_id) or {}).values():
                blocker["proc"] = proc

    def _drive_locked(self, task: dict[str, Any]) -> None:
        self._pre_drive_check(task)
        for _ in range(20):
            self._pump_locked(task)
            rt = self._runtime_of(task)
            if rt.get("abort_for_repeat") or rt.get("cleanup_executor"):
                self._finalize_run_stats(task, rt)
                rpc = self._pop_rpc(task["id"])
                if rpc is not None:
                    rpc.close(timeout=0.5)
                self._release_write_lock(task)
                rt["abort_for_repeat"] = False
                rt["cleanup_executor"] = False
                self._save(task)
                self._queue_notify_released(task)
                return
            if task["status"] in ("waiting_question", "blocked_needs_decision", "cancelled", "failed", "completed"):
                return
            if not rt["settled"] and not rt["process_exited"]:
                return
            kind = self._failure_kind_of(task)
            if kind is None:
                self._finalize_run_stats(task, rt)
                done_rpc = self._pop_rpc(task["id"])
                if done_rpc is not None:
                    done_rpc.close()
                self._release_write_lock(task)
                # 标记本轮结算已被消费，避免同一轮被二次重入 _handle_success
                rt["settled"] = False
                rt["process_exited"] = False
                if self._handle_success(task, rt):
                    return
                # 只有 settled、未中止、有非空最终回复且实际模型校验通过才算完成
                task["status"] = "completed"
                task["result"] = self._bounded_result_text(task, "result", rt["final_text"])
                task["current_step"] = "completed"
                task["error"] = None
                self._save(task)
                self._queue_notify_released(task)
                return
            self._finish_failure(task, kind)
            if task["status"] in ("blocked_needs_decision", "cancelled", "failed"):
                return

    # ------------------------------------------------------------------ public api
    def dispatch(self, args: dict[str, Any]) -> dict[str, Any]:
        snap = self._dispatch_locked(args)
        if isinstance(snap, dict) and snap.get("task_id"):
            task_id = str(snap["task_id"])
            snap["display_hint"] = (
                f"任务已受理，task_id={task_id}。请第一时间在给用户的首条可见输出"
                f"（进度更新、提问或最终简报）中显式展示 task_id={task_id}，方便跨宿主查询或 takeover。"
            )
            if snap.get("status") not in ("completed", "failed", "cancelled"):
                sup = snap.get("supervisor") or {}
                snap["wait_hint"] = (
                    "wait 超时返回时：若 compact=true，这是扁平精简快照，直接读顶层 alive / next_wait_sec / "
                    "recommended_action；完整快照才读 supervisor。活跃任务按顶层 next_wait_sec（完整快照按 "
                    "supervisor.next_wait_sec）继续 wait，不要按固定总时长放弃活跃长任务。"
                )
                if sup.get("recommended_action") == "handle_attention":
                    snap["wait_hint"] += " 当前已需人工介入（waiting_question / blocked_needs_decision），请先处理。"
        return snap

    def _dispatch_locked(self, args: dict[str, Any]) -> dict[str, Any]:
        project = str(Path(str(args.get("project") or ".")).expanduser().resolve())
        task_id = "p2-" + secrets.token_hex(4)
        executor = str(args.get("executor") or "pi")
        aliases = self.cfg.provider_aliases
        model_request = str(args.get("model") or self.cfg.default_model).strip()
        # 支持 wb-flash / wb/flash 或分开传 provider + model：渠道指为起始渠道，失效后按许可顺序继续
        shorthand_alias, model_rest = fo.split_model_shorthand(model_request, aliases)
        model = model_rest or model_request
        explicit_provider = args.get("provider") or None
        if isinstance(explicit_provider, str) and explicit_provider.strip():
            explicit_provider = fo.resolve_alias(explicit_provider, aliases) or explicit_provider.strip()
        else:
            explicit_provider = None
        start_alias = fo.resolve_alias(shorthand_alias, aliases) if shorthand_alias else None
        order_raw = args.get("provider_order")
        order_resolved: list[str] | None = None
        if order_raw:
            order_resolved, _order_skipped = fo.normalize_provider_list(order_raw, aliases)
            order_resolved = order_resolved or None
        start_raw = args.get("start_provider")
        start_arg = fo.resolve_alias(start_raw, aliases) if isinstance(start_raw, str) and start_raw.strip() else None
        # 「指定为起点」语义：简写前缀 / provider+简写模型（分开传参）/ provider+provider_order /
        # 新 start_provider 入口；失效后允许在许可顺序内切。
        # 旧 API：仅 provider + 普通模型 id → 仍锁定不回退。
        is_shortcut = model in (self.cfg.model_shortcuts or {})
        start_only = False
        locked_provider = explicit_provider
        start_provider: str | None = None
        if start_arg:
            start_only = True
            start_provider = start_arg
            locked_provider = None
            if order_resolved:
                order_resolved = [start_arg] + [p for p in order_resolved if p != start_arg]
            else:
                order_resolved = [start_arg] + [p for p in self.cfg.provider_order if p != start_arg]
        elif start_alias:
            start_only = True
            start_provider = start_alias
            locked_provider = None
            if order_resolved:
                order_resolved = [start_alias] + [p for p in order_resolved if p != start_alias]
        elif explicit_provider and (order_resolved or is_shortcut):
            start_only = True
            start_provider = explicit_provider
            locked_provider = None
            if order_resolved:
                order_resolved = [explicit_provider] + [p for p in order_resolved if p != explicit_provider]
            else:
                order_resolved = [explicit_provider] + [p for p in self.cfg.provider_order if p != explicit_provider]
        acceptance = args.get("acceptance")
        if isinstance(acceptance, str):
            acceptance = [acceptance]
        controller = str(args.get("controller") or "local")
        raw_thinking = args.get("thinking")
        has_thinking_override = raw_thinking not in (None, "")
        try:
            thinking = validate_thinking(raw_thinking if has_thinking_override else self.cfg.default_thinking)
            thinking_error = None
        except ValueError as exc:
            thinking = self.cfg.default_thinking
            thinking_error = str(exc)
        raw_review_model = args.get("review_model")
        raw_review_models = args.get("review_models")
        has_review_model_arg = raw_review_model not in (None, "")
        try:
            if has_review_model_arg and raw_review_models is not None:
                raise ValueError("review_model 与 review_models 不能同时指定")
            if has_review_model_arg:
                review_models = fo.normalize_review_model(raw_review_model, aliases)
            elif raw_review_models is not None:
                review_models = fo.normalize_review_models(raw_review_models, aliases)
            else:
                review_models = copy.deepcopy(self.cfg.review_models)
            review_models_error = None
        except ValueError as exc:
            review_models = copy.deepcopy(self.cfg.review_models)
            review_models_error = str(exc)
        task: dict[str, Any] = {
            "id": task_id, "status": "created", "project": project,
            "user_request": str(args.get("user_request") or ""),
            "acceptance": acceptance or [], "task_type": args.get("task_type") or "general",
            "allowed_scope": args.get("allowed_scope", "项目目录内"), "executor": executor,
            "model": model, "thinking": thinking if has_thinking_override else None,
            "review_models": review_models,
            "locked_provider": locked_provider,
            "start_provider": start_provider if start_only else None,
            "provider_order": order_resolved,
            "current_provider": None, "current_model": None, "actual_provider": None, "actual_model": None,
            "session_id": None, "result": "", "error": None, "question": None, "decision": None,
            "controller": controller,
            "controller_history": [{"controller": controller, "action": "dispatch", "at": _now()}],
            "switch_trail": [], "tried_providers": [], "provider_plan": [],
            "last_successful_operation": None, "current_step": "resolving_provider",
            "created_at": _now(), "updated_at": _now(),
        }
        self._init_stats(task)
        if thinking_error is not None:
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = thinking_error
            self._save(task)
            return self._snapshot(task)
        if review_models_error is not None:
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = review_models_error
            self._save(task)
            return self._snapshot(task)
        # 先校验执行器与项目目录，再准备隔离副本（避免非法执行器/不存在目录触发无谓拷贝）
        if task["executor"] != "pi":
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = (f"不支持的执行器：{task['executor']}（仅支持 pi；"
                             "不会静默改用 pi）")
            self._save(task)
            return self._snapshot(task)
        if not Path(project).is_dir():
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = f"项目目录不存在：{project}"
            self._save(task)
            return self._snapshot(task)
        self._prepare_task(task, args)
        # 整仓拷贝（_preflight）是长耗时阻塞步骤：先释放该任务的 task_lock，
        # 不持 registry 锁，也不阻塞其他任务
        with self._lock_for(task_id):
            lock_error = self._acquire_dispatch_lock(task, args)
            if lock_error is not None:
                self._save(task)
                return self._snapshot(task)
            self._call_blocking(task, lambda: self._preflight(task))
            self._save(task)
            if task.get("status") in ("failed", "blocked_needs_decision"):
                self._release_dispatch_lock(task)
                self._save(task)
                return self._snapshot(task)
            usable, skipped = self._resolve_providers(task)
            task["provider_plan"] = usable
            if not usable:
                resolution = task.get("model_resolution") or {}
                decision_reason = "model_resolution_failed" if resolution.get("status") != "resolved" else "no_available_provider"
                task["status"] = "blocked_needs_decision"
                task["decision"] = self._decision(task, skipped, decision_reason, locked=bool(task.get("locked_provider")))
                if decision_reason == "model_resolution_failed":
                    task["decision"]["detail"] = self._resolution_failure_detail(resolution, skipped)
                task["current_step"] = "blocked_needs_decision"
                self._release_dispatch_lock(task)
                self._save(task)
                return self._snapshot(task)
            provider, exact_model = usable[0]
            self._start_pi(task, provider, exact_model, self._initial_prompt(task), resume=False)
            if task.get("status") != "running" or not self._get_rpc(task_id):
                self._release_dispatch_lock(task)
            self._save(task)
            return self._snapshot(task)

    @staticmethod
    def _resolution_failure_detail(resolution: dict[str, Any], skipped: list[dict[str, Any]]) -> str:
        status = resolution.get("status")
        family = resolution.get("family")
        start = resolution.get("start_provider")
        if status == "ambiguous":
            return (f"无法确定 {family} 的最新稳定型号（候选: {resolution.get('candidates')}）；"
                    "存在多个同版本号模型，停止并等待明确指定")
        if status == "none":
            return (f"渠道 {start} 的 Pi 可用目录中没有可识别的稳定 {family} 型号；"
                    "未知或不支持，停止并等待明确指定")
        if status == "unknown_family":
            return f"未知的动态模型家族: {family}；停止并等待明确指定"
        if status == "no_start_provider":
            return "动态模型缺少起始渠道；请指定 provider 或 provider_order"
        return f"模型解析失败: {status} {resolution}" if not skipped else f"模型/渠道不可用: {skipped}"

    def wait(self, task_id: str, timeout_sec: float = 30.0) -> dict[str, Any]:
        task = self._load(task_id)
        if task is None:
            return {"task_id": task_id, "status": "not_found", "error": "unknown task_id"}
        limit = max_wait_sec()
        effective_timeout = max(0.1, min(float(timeout_sec), limit))
        deadline = time.time() + effective_timeout
        while True:
            with self._lock_for(task_id):
                refreshed = self._load(task_id)
                if refreshed is not None:
                    task = refreshed
                self._drive(task)
                if task["status"] in COMPLETED_STATUSES:
                    return self._wait_snapshot(task, timed_out=False,
                                               effective_timeout=effective_timeout)
                if time.time() >= deadline:
                    return self._wait_snapshot(task, timed_out=True,
                                               effective_timeout=effective_timeout)
            time.sleep(0.2)

    def _attention_required_of(self, task: dict[str, Any]) -> bool:
        if self._is_queued_task(task):
            # 同仓写锁排队不是需人工拍板的异常：仍按活跃排队由监工续等
            return False
        return task.get("status") in ("waiting_question", "blocked_needs_decision")

    def _wait_snapshot(self, task: dict[str, Any], *, timed_out: bool,
                       effective_timeout: float) -> dict[str, Any]:
        snap = self._snapshot(task)
        attention = self._attention_required_of(task)
        timed_out_flag = bool(timed_out)
        snap["timed_out"] = timed_out_flag
        snap["effective_timeout_sec"] = round(float(effective_timeout), 3)
        snap["attention_required"] = attention
        if snap.get("status") == "waiting_question" and task.get("question_at") is not None:
            snap["question_at"] = task.get("question_at")
        queued = self._is_queued_task(task)
        sup = snap.get("supervisor") or {}
        if (timed_out_flag and not attention and bool(sup.get("alive"))
                and (snap.get("status") in ("running", "reviewing", "switching") or queued)):
            # 超时且任务仍活跃：极简扁平静态快照，直接省 Token；无需再调用 get
            progress = snap.get("progress") or {}
            compact: dict[str, Any] = {
                "task_id": task["id"],
                "status": snap.get("status"),
                "phase": sup.get("phase"),
                "alive": bool(sup.get("alive")),
                "waited_sec": progress.get("waited_sec"),
                "current_provider": snap.get("current_provider"),
                "switch_count": snap.get("switch_count", 0),
                "next_wait_sec": sup.get("next_wait_sec"),
                "recommended_action": sup.get("recommended_action"),
                "summary": "任务正常推进中，请按 next_wait_sec 续等，无需额外调用 get",
                "timed_out": True,
                "effective_timeout_sec": round(float(effective_timeout), 3),
                "attention_required": False,
                "compact": True,
            }
            trail = snap.get("switch_trail")
            if isinstance(trail, list):
                real = [item for item in trail if isinstance(item, dict)
                        and item.get("from_provider") and item.get("to_provider")
                        and item.get("from_provider") != item.get("to_provider")]
                if real:
                    last = real[-1]
                    compact["last_switch"] = {k: last.get(k) for k in
                                              ("from_provider", "to_provider", "reason", "phase")
                                              if last.get(k) is not None}
            return compact
        snap["compact"] = False
        return snap

    def _mark_question_executor_lost(self, task: dict[str, Any], answer: str | None = None,
                                     detail: str | None = None) -> None:
        previous = task.get("decision")
        previous = previous if isinstance(previous, dict) else {}
        question = task.get("question") or previous.get("question")
        task["question"] = question
        task["question_send_failed"] = detail is not None
        if answer is not None:
            task["question_answer"] = {"question": question, "answer": answer, "at": _now()}
        decision = previous if previous.get("reason") == "question_executor_lost" else {}
        task["decision"] = {
            "reason": "question_executor_lost",
            "detail": detail or "执行器在等待回答期间失联；已保留问题与回答，不会自动切换 Provider 或报告完成",
            "question": question,
            "answer": answer if answer is not None else decision.get("answer"),
            "options": [{"id": "stop_task", "label": "停止并交 A 处理"}],
            "locked": False, "skipped": [],
        }
        task["status"] = "blocked_needs_decision"
        task["current_step"] = "blocked_needs_decision"
        self._save(task)

    @staticmethod
    def _controller_of(task: dict[str, Any]) -> str:
        return str(task.get("controller") or "local")

    def _apply_controller_change(self, task: dict[str, Any], controller: str, trigger: str) -> bool:
        previous = self._controller_of(task)
        if controller == previous:
            return False
        task["controller"] = controller
        task.setdefault("controller_history", []).append({
            "controller": controller, "previous": previous, "action": trigger, "at": _now(),
        })
        return True

    def _rejected_controller(self, task_id: str, task: dict[str, Any] | None, owner: str | None) -> dict[str, Any]:
        error = f"任务控制权归属于 {owner}，请先 takeover 接管"
        return {
            "task_id": task_id, "status": task.get("status") if task else None,
            "controller": owner, "error": error, "rejected": True,
        }

    def _reply_rejected(self, task_id: str, task: dict[str, Any], detail: str | None = None) -> dict[str, Any]:
        error = detail or f"任务当前状态 {task.get('status')} 不可回答（问题已答复或已离开待答状态）"
        return {
            "task_id": task_id, "status": task.get("status"),
            "controller": self._controller_of(task), "error": error, "rejected": True,
        }

    def reply(self, task_id: str, answer: str, controller: str | None = None,
              takeover: bool = False, verify_command: str | None = None) -> dict[str, Any]:
        controller = str(controller or "local")
        with self._lock_for(task_id):
            return self._reply_locked(task_id, answer, controller=controller, takeover=takeover,
                                      verify_command=verify_command)

    def _reply_locked(self, task_id: str, answer: str, controller: str = "local",
                      takeover: bool = False, verify_command: str | None = None) -> dict[str, Any]:
        task = self._load(task_id)
        if task is None:
            return {"task_id": task_id, "status": "not_found", "error": "unknown task_id"}
        owner = self._controller_of(task)
        if controller != owner and not takeover:
            return self._rejected_controller(task_id, task, owner)
        answerable = ((task.get("status") == "waiting_question" and task.get("question"))
                      or task.get("status") == "blocked_needs_decision")
        if not answerable:
            return self._reply_rejected(task_id, task)
        if controller != owner:
            self._apply_controller_change(task, controller, "takeover_reply")
            self._save(task)
        if task["status"] == "waiting_question" and task.get("question"):
            rpc = self._get_rpc(task_id)
            rt = self._runtime_of(task)
            alive = (rpc is not None and rpc.proc.poll() is None
                     and not rt.get("process_exited") and not rt.get("settled"))
            if not alive:
                self._mark_question_executor_lost(task, answer)
                self._pop_rpc(task_id)
                if rpc is not None:
                    rpc.close(timeout=0.5)
                self._release_write_lock(task)
                self._save(task)
                self._queue_notify_released(task)
                return self._snapshot(task)
            qid = task["question"]["id"]
            method = task["question"].get("method")
            if method == "confirm":
                payload = {"type": "extension_ui_response", "id": qid,
                           "confirmed": str(answer).lower() in ("true", "yes", "1", "ok")}
            else:
                payload = {"type": "extension_ui_response", "id": qid, "value": answer}
            sent = rpc.send(payload)
            if not sent:
                self._mark_question_executor_lost(
                    task, answer,
                    detail="回答发送失败：执行器接收通道已关闭或失联；已保留问题与回答，不自动切换 Provider 或报告完成")
                self._pop_rpc(task_id)
                rpc.close(timeout=0.5)
                self._release_write_lock(task)
                self._save(task)
                self._queue_notify_released(task)
                return self._snapshot(task)
            answered_question = task.get("question")
            task["question"] = None
            answered = {"question": answered_question, "answer": answer, "at": _now()}
            task["question_answer"] = answered
            task["last_question_answer"] = answered
            task["status"] = "running"
            task["current_step"] = "running"
            self._save(task)
            self._drive(task)
            return self._snapshot(task)
        if task["status"] == "blocked_needs_decision":
            return self._handle_decision(task, str(answer), verify_command=verify_command)
        return self._reply_rejected(task_id, task)

    def _handle_decision(self, task: dict[str, Any], answer: str,
                         verify_command: str | None = None) -> dict[str, Any]:
        decision = task.get("decision") or {}
        options = [opt for opt in decision.get("options", []) if isinstance(opt, dict)]
        ids = {opt.get("id") for opt in options}
        if answer == "stop_task" and "stop_task" in ids:
            self._stop_task(task, reason="cancelled", approval_status="denied")
            return self._snapshot(task)
        if decision.get("reason") == "question_executor_lost":
            self._mark_question_executor_lost(task, answer)
            return self._snapshot(task)
        if answer in ("wait_recovery",) and "wait_recovery" in ids:
            opt = next(opt for opt in options if opt.get("id") == "wait_recovery")
            decision["reply"] = "wait_recovery"
            decision["waitUntilMs"] = opt.get("earliestRetryAtMs")
            task["decision"] = decision
            task["status"] = "blocked_needs_decision"
            self._save(task)
            return self._snapshot(task)
        if answer.startswith("authorize_paid:") and answer not in ids:
            parts = answer.split(":", 3)
            if len(parts) == 4:
                approval_error = self._validate_approval(task, "authorize_paid", parts[3])
                if approval_error is not None:
                    task["decision"] = {**decision, "reply_error": approval_error}
                    self._save(task)
                    return self._snapshot(task)
        if answer.startswith("authorize_paid:") and answer in ids:
            parts = answer.split(":", 3)
            if len(parts) == 4:
                provider, model, approval_id = parts[1], parts[2], parts[3]
                approval_error = self._validate_approval(task, "authorize_paid", approval_id)
                if approval_error is not None:
                    task["decision"] = {**decision, "reply_error": approval_error}
                    self._save(task)
                    return self._snapshot(task)
                canonical = str((task.get("model_resolution") or {}).get("canonical") or task.get("model") or "")
                expected_model, match = self._channel_model(provider, canonical)
                approval = task.get("pending_approval") or {}
                scope = approval.get("scope") or []
                if expected_model != model or f"{provider}:{model}" not in scope:
                    task["decision"] = {**decision, "reply_error": "批准选项与当前任务锁定的渠道/准确版本不一致，已拒绝"}
                    self._save(task)
                    return self._snapshot(task)
                self._resolve_approval(task, "approved")
                # 只对“本任务的该渠道+准确锁定版本”生效；不改写任务请求/锁定版本，保证同款锁定。
                task["approved_paid"] = {"task_id": task["id"], "provider": provider, "model": model,
                                          "approval_id": approval_id, "canonical": canonical,
                                          "at": _now()}
                task["locked_provider"] = provider
                task["provider_order"] = [provider]
                task.pop("start_provider", None)
                task["provider_plan"] = []
                task["decision"] = None
                rows = self._catalog_all()
                usable, skipped = ([[provider, model]], []) if (provider, model) in rows else ([], [
                    {"provider": provider, "reason": "not_authorized_or_model_missing"}])
                task["provider_plan"] = usable
                if not usable:
                    task["status"] = "blocked_needs_decision"
                    task["decision"] = self._decision(task, skipped, "no_available_provider", True)
                    self._save(task)
                    return self._snapshot(task)
                # 从正确阶段续接：有进度/会话（开发、返工、审查任一阶段）则续原会话，不重放原任务
                if self._resume_after_paid(task, provider, model):
                    return self._snapshot(task)
                task["status"] = "created"
                self._save(task)
                provider, exact_model = usable[0]
                self._start_pi(task, provider, exact_model, self._initial_prompt(task), resume=False)
                self._drive(task)
                return self._snapshot(task)
        if answer.startswith("change_model:"):
            model = answer.split(":", 1)[1]
            change_opt = next((opt for opt in options if opt.get("id") == "change_model"), None)
            choices = change_opt.get("choices") if isinstance(change_opt, dict) else None
            known_models = set(self.cfg.routes.keys()) | set(self.cfg.model_shortcuts.keys())
            allowed = answer in ids or (change_opt is not None and isinstance(choices, list) and model in choices)
            if allowed and model in known_models:
                task["model"] = model
                task.pop("model_resolution", None)
                task.pop("approved_paid", None)
                self._resolve_approval(task, "revoked", "模型已切换，旧付费批准失效")
                task["locked_provider"] = None
                task.pop("start_provider", None)
                task["provider_plan"] = []
                task["decision"] = None
                task["status"] = "created"
                self._save(task)
                usable, skipped = self._resolve_providers(task)
                task["provider_plan"] = usable
                if not usable:
                    task["status"] = "blocked_needs_decision"
                    resolution = task.get("model_resolution") or {}
                    dr = "model_resolution_failed" if resolution.get("status") != "resolved" else "no_available_provider"
                    task["decision"] = self._decision(task, skipped, dr, False)
                    if dr == "model_resolution_failed":
                        task["decision"]["detail"] = self._resolution_failure_detail(resolution, skipped)
                    self._save(task)
                    return self._snapshot(task)
                provider, exact_model = usable[0]
                self._start_pi(task, provider, exact_model, self._initial_prompt(task), resume=False)
                self._drive(task)
                return self._snapshot(task)
        task["decision"] = {**decision, "reply_error": "无效的选择"}
        self._save(task)
        return self._snapshot(task)

    def get(self, task_id: str) -> dict[str, Any]:
        with self._lock_for(task_id):
            task = self._load(task_id)
            if task is None:
                return {"task_id": task_id, "status": "not_found", "error": "unknown task_id"}
            self._drive(task)
            return self._snapshot(task)

    def _stop_task(self, task: dict[str, Any], reason: str = "cancelled", approval_status: str = "revoked") -> bool:
        with self._lock_for(task["id"]):
            with self._task_guard(task["id"]):
                disk = self._load_disk(task["id"])
                if disk is not None:
                    if disk.get("status") in ("completed", "failed", "cancelled"):
                        if disk.get("status") != task.get("status") or disk.get("updated_at", 0) > task.get("updated_at", 0):
                            task.clear()
                            task.update(disk)
                            with self._registry_lock:
                                self._active_tasks[task["id"]] = task
                        return True
                    if float(disk.get("updated_at") or 0) > float(task.get("updated_at") or 0):
                        task.clear()
                        task.update(disk)
                        with self._registry_lock:
                            self._active_tasks[task["id"]] = task
                return self._stop_task_locked(task, reason, approval_status)

    def _stop_task_locked(self, task: dict[str, Any], reason: str = "cancelled", approval_status: str = "revoked") -> bool:
        # 保留 _rpcs 中的句柄直到终止握手完成，否则 _pump 取不到 rpc，
        # 会空等 10 秒超时（cancel 卡顿、daemon 无法及时空闲退出）。
        rpc = self._get_rpc(task["id"])
        stopped = True
        if rpc is not None:
            if getattr(rpc, "supports_abort", True):
                rpc.send({"id": "abort", "type": "abort"})
                deadline = time.time() + 10
                while time.time() < deadline:
                    self._pump(task)
                    if self._runtime_of(task)["settled"] or self._runtime_of(task)["process_exited"]:
                        break
                    if rpc.proc.poll() is not None:
                        break
                    time.sleep(0.1)
            rpc.close(timeout=0.5)
            self._pop_rpc(task["id"])
            if rpc.proc.poll() is None:
                try:
                    rpc.proc.kill()
                    rpc.proc.wait(timeout=2)
                except Exception:
                    pass
            if self._pid_alive(task.get("executor_pid")):
                stopped = self._stop_external_executor(task)
        elif task.get("executor_pid") and self._pid_alive(task.get("executor_pid")):
            stopped = self._stop_external_executor(task)
        if not stopped:
            task["cancel_requested"] = True
            task["error"] = "无法确认执行器已停止，写入锁保持不释放"
            self._save(task)
            return False
        self._finalize_run_stats(task, self._runtime_of(task))
        self._release_write_lock(task)
        self._resolve_approval(task, approval_status, "任务已取消" if reason == "cancelled" else "任务已停止")
        task["status"] = reason
        task["current_step"] = reason
        task["question"] = None
        self._save(task)
        self._queue_notify_released(task)
        return True

    def takeover(self, task_id: str, controller: str | None = None) -> dict[str, Any]:
        controller = str(controller or "local")
        with self._lock_for(task_id):
            task = self._load(task_id)
            if task is None:
                return {"task_id": task_id, "status": "not_found", "error": "unknown task_id", "rejected": True}
            if self._apply_controller_change(task, controller, "takeover"):
                self._save(task)
            return self._snapshot(task)

    def cancel(self, task_id: str, controller: str | None = None,
               takeover: bool = False) -> dict[str, Any]:
        controller = str(controller or "local")
        # 先校验控制权再置 cancel_requested；持 task_lock 串行化控制权变更，
        # 阻塞步骤（verify / B2 审查）已释放 task_lock，cancel 仍能及时生效。
        with self._lock_for(task_id):
            task = self._load(task_id)
            if task is None:
                return {"task_id": task_id, "status": "not_found", "error": "unknown task_id"}
            owner = self._controller_of(task)
            if controller != owner:
                if not takeover:
                    return self._rejected_controller(task_id, task, owner)
                self._apply_controller_change(task, controller, "takeover_cancel")
                self._save(task)
            if task.get("status") in ("completed", "failed", "cancelled"):
                return self._snapshot(task)
            self._request_cancel(task_id)
            self._stop_task(task, reason="cancelled", approval_status="revoked")
            return self._snapshot(task)
