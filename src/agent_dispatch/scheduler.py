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
COMPLETED_STATUSES = {"completed", "failed", "blocked_needs_decision", "cancelled", "waiting_question"}


@dataclass
class SchedulerConfig:
    state_dir: Path
    pi_bin: str = PI_BIN
    node_bin: str = NODE_BIN
    hub_query_script: str = HUB_QUERY_SCRIPT
    session_dir: str | None = None
    default_model: str = "deepseek-v4.1-flash"
    bugfix_skill_path: str = "/Users/qianqian/Workspace/skills/oil-bug-fix/SKILL.md"
    review_skill_path: str = "/Users/qianqian/Workspace/skills/oil-code-review/SKILL.md"
    approval_ttl_sec: float = 300.0
    stall_after_sec: float = 300.0
    dsh_bin: str = "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
    dsh_provider: str = "deepseek-official"
    dsh_models: list[str] = field(default_factory=lambda: ["deepseek-flash"])
    dsh_default_model: str = "deepseek-flash"
    dsh_profile: str = "headless"
    review_provider: str = "workbuddy-global"
    review_model: str = "deepseek-v4.1-flash"
    routes: dict[str, list[list[str]]] = field(default_factory=lambda: copy.deepcopy(DEFAULT_ROUTES))
    paid_fallbacks: dict[str, list[list[str]]] = field(default_factory=lambda: copy.deepcopy(DEFAULT_PAID_FALLBACKS))

    @classmethod
    def load(cls, state_dir: str | Path, config_path: str | None = None) -> "SchedulerConfig":
        cfg = cls(state_dir=Path(state_dir))
        if config_path:
            data = json.loads(Path(config_path).read_text(encoding="utf-8"))
            for key in ("pi_bin", "node_bin", "hub_query_script", "session_dir", "default_model",
                        "bugfix_skill_path", "review_skill_path", "approval_ttl_sec", "stall_after_sec",
                        "dsh_bin", "dsh_provider", "dsh_default_model", "dsh_profile",
                        "review_provider", "review_model"):
                if key in data and data[key] is not None:
                    setattr(cfg, key, data[key])
            if "routes" in data:
                cfg.routes = data["routes"]
            if "paid_fallbacks" in data:
                cfg.paid_fallbacks = data["paid_fallbacks"]
            if "dsh_models" in data:
                cfg.dsh_models = [str(x) for x in (data["dsh_models"] or [])]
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


class DshRpc:
    """One-shot DSH headless process mapped onto the Pi-like record interface."""

    QUESTION_TOOLS = {"ask_user_question", "ask-user-question", "user_question", "question"}
    APPROVAL_MARKERS = ("approval required", "needs approval", "approval denied", "approval rejected",
                        "approval unavailable", "需要审批", "审批被拒绝")

    def __init__(self, args: list[str], cwd: str, env: dict[str, str] | None,
                 prompt: str, provider: str, model: str, expected_session: str | None):
        self.provider = provider
        self.model = model
        self.expected_session = expected_session
        self.session_id: str | None = None
        self.unsupported_reason: str | None = None
        self.error_text: str | None = None
        self.final_seen = False
        self.supports_abort = False
        self.records: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.tool_names: dict[str, str] = {}
        self.usage_complete = True
        self.stderr_tail = ""
        self.proc = subprocess.Popen(
            args, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True, env=env,
        )
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write(prompt.encode("utf-8"))
            self.proc.stdin.flush()
            self.proc.stdin.close()
        except Exception:
            pass
        threading.Thread(target=self._stdout_reader, daemon=True).start()
        threading.Thread(target=self._stderr_reader, daemon=True).start()

    def _append(self, obj: dict[str, Any]) -> None:
        obj["_received_at"] = time.monotonic()
        with self.lock:
            self.records.append(obj)

    def _kill(self) -> None:
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass

    def _stdout_reader(self) -> None:
        assert self.proc.stdout is not None
        for raw in iter(self.proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if isinstance(obj, dict):
                self._map_event(obj)
        # EOF: if no final/error emitted yet, surface an explicit error
        if not self.final_seen and self.error_text is None and self.unsupported_reason is None:
            tail = self.stderr_tail.strip()
            msg = "DSH 进程退出但未返回 final 完成事件"
            if tail:
                msg += f"：{tail[-500:]}"
            self.error_text = msg
            self._append({"type": "dsh_error", "message": msg})

    def _stderr_reader(self) -> None:
        assert self.proc.stderr is not None
        chunks: list[str] = []
        total = 0
        for raw in iter(self.proc.stderr.readline, b""):
            text = raw.decode("utf-8", "replace")
            if total < 8192:
                chunks.append(text)
                total += len(text)
        self.stderr_tail = "".join(chunks)[-4000:]

    def _map_event(self, obj: dict[str, Any]) -> None:
        rtype = obj.get("type")
        if rtype == "session":
            sid = obj.get("sessionId") or obj.get("session_id")
            self.session_id = str(sid) if sid else None
            rec: dict[str, Any] = {"type": "dsh_session", "session_id": self.session_id}
            if self.expected_session and self.session_id != self.expected_session:
                rec["expected"] = self.expected_session
                rec["mismatch"] = True
            self._append(rec)
        elif rtype in ("thinking", "text"):
            self._append({"type": "dsh_activity", "kind": rtype})
        elif rtype == "tool_call":
            call_id = str(obj.get("callId") or "")
            tool = str(obj.get("tool") or "")
            self.tool_names[call_id] = tool
            self._append({"type": "tool_execution_start", "toolCallId": call_id,
                          "toolName": tool, "args": obj.get("input")})
            if tool.lower() in self.QUESTION_TOOLS or "ask_user" in tool.lower() or "question" in tool.lower():
                reason = f"DSH headless 不支持交互提问（工具 {tool} 需要实时回答），不会改用 Pi 或其他模型"
                self.unsupported_reason = reason
                self._append({"type": "dsh_unsupported", "message": reason})
                self._kill()
        elif rtype == "tool_result":
            call_id = str(obj.get("callId") or "")
            tool = self.tool_names.get(call_id, "dsh_tool")
            status = str(obj.get("status") or "completed")
            text = str(obj.get("result") or obj.get("error") or "")
            self._append({"type": "tool_execution_end", "toolCallId": call_id, "toolName": tool,
                          "result": {"content": [{"type": "text", "text": text}]},
                          "isError": status == "error"})
            low = text.lower()
            if status == "error":
                if any(marker.lower() in low for marker in self.APPROVAL_MARKERS) or "approval" in low:
                    reason = f"DSH headless 不支持实时审批响应（--approval-policy never 已拒绝 {tool}：{text[:200]}），不会改用 Pi 或其他模型"
                    self.unsupported_reason = reason
                    self._append({"type": "dsh_unsupported", "message": reason})
                    self._kill()
        elif rtype == "error":
            msg = str(obj.get("message") or obj.get("error") or "DSH 返回错误事件")
            self.error_text = msg
            low = msg.lower()
            if any(marker.lower() in low for marker in self.APPROVAL_MARKERS) or "approval" in low:
                msg = f"DSH headless 不支持实时审批响应：{msg}；不会改用 Pi 或其他模型"
                self.unsupported_reason = msg
                self.error_text = msg
            self._append({"type": "dsh_error", "message": msg})
            self._kill()
        elif rtype == "status":
            phase = obj.get("phase")
            if phase == "step_end":
                usage = obj.get("usage")
                if isinstance(usage, dict):
                    self._append({"type": "usage", "usage": usage})
                else:
                    self.usage_complete = False
                    self._append({"type": "usage_missing"})
            self._append({"type": "dsh_activity", "kind": f"status:{phase}"})
        elif rtype == "final":
            self.final_seen = True
            sid = obj.get("sessionId") or obj.get("session_id")
            if sid:
                self.session_id = str(sid)
            text = str(obj.get("text") or "")
            reason = obj.get("reason")
            error = None
            if self.unsupported_reason:
                error = self.unsupported_reason
            elif self.error_text:
                error = self.error_text
            elif self.expected_session and self.session_id != self.expected_session:
                error = f"DSH 续接会话身份不一致（期望 {self.expected_session}，实际 {self.session_id}）"
            elif not isinstance(reason, dict) or reason.get("kind") != "completed":
                if isinstance(reason, dict):
                    error = str(reason.get("message") or reason.get("kind") or "DSH final reason 不是 completed")
                else:
                    error = "DSH 未返回 completed 终态"
            if error:
                self._append({"type": "message_end", "message": {
                    "role": "assistant", "content": [{"type": "text", "text": ""}],
                    "provider": self.provider, "model": self.model,
                    "stopReason": "error", "errorMessage": error}})
            else:
                self._append({"type": "message_end", "message": {
                    "role": "assistant", "content": [{"type": "text", "text": text}],
                    "provider": self.provider, "model": self.model, "stopReason": "stop"}})
                self._append({"type": "agent_settled", "aborted": False})

    def send(self, obj: dict[str, Any]) -> bool:
        return False

    def snapshot(self, start: int) -> tuple[list[dict[str, Any]], int]:
        with self.lock:
            return list(self.records[start:]), len(self.records)

    def close(self, timeout: float = 5.0) -> None:
        try:
            if self.proc.poll() is None:
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                except Exception:
                    try:
                        self.proc.terminate()
                    except Exception:
                        pass
                try:
                    self.proc.wait(timeout=timeout)
                except Exception:
                    self._kill()
                    try:
                        self.proc.wait(timeout=2)
                    except Exception:
                        pass
        finally:
            for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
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
        self._watch_lock = threading.RLock()
        self._watch_stop = threading.Event()
        self._watcher = threading.Thread(target=self._watch_loop, daemon=True)
        self._watcher.start()

    # ------------------------------------------------------------------ storage
    def _task_path(self, task_id: str) -> Path:
        return self.cfg.state_dir / f"{task_id}.json"

    @staticmethod
    def _new_role_stats() -> dict[str, Any]:
        return {
            "tokens": None, "cost": None,
            "tokens_status": "unknown", "cost_status": "unknown",
            "duration_sec": None,
            "_in": 0, "_out": 0, "_total": 0, "_cache_read": 0, "_cache_write": 0,
            "_seen": False, "_missing": False,
            "_cost": 0.0, "_cost_seen": False, "_cost_missing": False,
        }

    def _init_stats(self, task: dict[str, Any], accepted_at: float | None = None) -> None:
        if isinstance(task.get("stats"), dict):
            return
        accepted = _now() if accepted_at is None else accepted_at
        task["stats"] = {
            "accepted_at": accepted,
            "actual_started_at": None,
            "completed_at": None,
            "durations": {
                "accept_to_start_sec": None, "model_wait_sec": None,
                "switch_sec": 0.0, "development_sec": None, "review_sec": None,
                "total_sec": None,
            },
            "switches": [],
            "roles": {
                "A": self._new_role_stats(),
                "B1": self._new_role_stats(),
                "B2": self._new_role_stats(),
            },
        }

    def _ensure_stats(self, task: dict[str, Any]) -> dict[str, Any]:
        self._init_stats(task, accepted_at=task.get("created_at"))
        stats = task["stats"]
        roles = stats.setdefault("roles", {})
        for role in ("A", "B1", "B2"):
            if not isinstance(roles.get(role), dict):
                roles[role] = self._new_role_stats()
        stats.setdefault("durations", {})
        stats.setdefault("switches", [])
        return stats

    @staticmethod
    def _normalize_usage(usage: Any) -> dict[str, Any] | None:
        if not isinstance(usage, dict):
            return None
        def num(key: str) -> float | None:
            value = usage.get(key)
            return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
        input_tokens = num("inputTokens") if num("inputTokens") is not None else num("input")
        output_tokens = num("outputTokens") if num("outputTokens") is not None else num("output")
        total_tokens = num("totalTokens") if num("totalTokens") is not None else num("total")
        if input_tokens is None and output_tokens is None and total_tokens is None:
            return None
        cache_read = num("cacheReadTokens") if num("cacheReadTokens") is not None else num("cacheRead")
        cache_write = num("cacheWriteTokens") if num("cacheWriteTokens") is not None else num("cacheWrite")
        if total_tokens is None and input_tokens is not None and output_tokens is not None:
            total_tokens = input_tokens + output_tokens
        cost_value: float | None = None
        cost = usage.get("cost")
        if isinstance(cost, dict):
            total_cost = cost.get("total")
            if isinstance(total_cost, (int, float)) and not isinstance(total_cost, bool):
                cost_value = float(total_cost)
        elif isinstance(cost, (int, float)) and not isinstance(cost, bool):
            cost_value = float(cost)
        return {
            "input": input_tokens, "output": output_tokens, "total": total_tokens,
            "cacheRead": cache_read, "cacheWrite": cache_write, "cost": cost_value,
        }

    def _refresh_role_stats(self, role: dict[str, Any]) -> None:
        if role.get("_missing") or not role.get("_seen"):
            role["tokens"] = None
            role["tokens_status"] = "unknown"
        else:
            role["tokens"] = {
                "input": int(role.get("_in", 0)), "output": int(role.get("_out", 0)),
                "total": int(role.get("_total", 0)),
                "cacheRead": int(role.get("_cache_read", 0)), "cacheWrite": int(role.get("_cache_write", 0)),
            }
            role["tokens_status"] = "known"
        if role.get("_missing") or role.get("_cost_missing") or not role.get("_cost_seen"):
            role["cost"] = None
            role["cost_status"] = "unknown"
        else:
            role["cost"] = round(float(role.get("_cost", 0.0)), 8)
            role["cost_status"] = "known"

    def _add_role_usage(self, task: dict[str, Any], role_name: str, usage: Any) -> None:
        stats = self._ensure_stats(task)
        role = stats["roles"].setdefault(role_name, self._new_role_stats())
        normalized = self._normalize_usage(usage)
        if normalized is None:
            role["_missing"] = True
            role["_cost_missing"] = True
            self._refresh_role_stats(role)
            return
        if normalized.get("input") is None or normalized.get("output") is None or normalized.get("total") is None:
            role["_missing"] = True
        else:
            role["_in"] = int(role.get("_in", 0)) + int(normalized["input"])
            role["_out"] = int(role.get("_out", 0)) + int(normalized["output"])
            role["_total"] = int(role.get("_total", 0)) + int(normalized["total"])
            role["_cache_read"] = int(role.get("_cache_read", 0)) + int(normalized.get("cacheRead") or 0)
            role["_cache_write"] = int(role.get("_cache_write", 0)) + int(normalized.get("cacheWrite") or 0)
            role["_seen"] = True
        if normalized.get("cost") is None:
            role["_cost_missing"] = True
        else:
            role["_cost"] = float(role.get("_cost", 0.0)) + float(normalized["cost"])
            role["_cost_seen"] = True
        self._refresh_role_stats(role)

    def _mark_role_usage_unknown(self, task: dict[str, Any], role_name: str) -> None:
        stats = self._ensure_stats(task)
        role = stats["roles"].setdefault(role_name, self._new_role_stats())
        role["_missing"] = True
        role["_cost_missing"] = True
        self._refresh_role_stats(role)

    def _add_role_duration(self, task: dict[str, Any], role_name: str, seconds: float) -> None:
        stats = self._ensure_stats(task)
        duration = max(0.0, float(seconds))
        role = stats["roles"].setdefault(role_name, self._new_role_stats())
        current = role.get("duration_sec")
        role["duration_sec"] = round((float(current) if isinstance(current, (int, float)) else 0.0) + duration, 3)
        key = "development_sec" if role_name == "B1" else ("review_sec" if role_name == "B2" else "a_sec")
        durations = stats["durations"]
        cur = durations.get(key)
        durations[key] = round((float(cur) if isinstance(cur, (int, float)) else 0.0) + duration, 3)

    def _mark_actual_start(self, task: dict[str, Any]) -> None:
        stats = self._ensure_stats(task)
        if stats.get("actual_started_at") is None:
            stats["actual_started_at"] = _now()
            accepted = stats.get("accepted_at") or task.get("created_at") or time.time()
            stats["durations"]["accept_to_start_sec"] = round(max(0.0, time.time() - float(accepted)), 3)

    def _record_model_wait(self, task: dict[str, Any], rt: dict[str, Any], received_monotonic: float | None) -> None:
        if rt.get("first_model_event_monotonic") is not None:
            return
        prompt_monotonic = rt.get("prompt_sent_monotonic")
        if prompt_monotonic is None:
            return
        value = received_monotonic if isinstance(received_monotonic, (int, float)) else time.monotonic()
        wait = max(0.0, float(value) - float(prompt_monotonic))
        rt["first_model_event_monotonic"] = float(value)
        stats = self._ensure_stats(task)
        current = stats["durations"].get("model_wait_sec")
        stats["durations"]["model_wait_sec"] = round(
            (float(current) if isinstance(current, (int, float)) else 0.0) + wait, 3)

    def _record_switch_stats(self, task: dict[str, Any], prev_provider: Any, new_provider: Any,
                             model: Any, reason: str, started_at: float) -> None:
        stats = self._ensure_stats(task)
        elapsed = max(0.0, time.time() - started_at)
        cur = stats["durations"].get("switch_sec")
        stats["durations"]["switch_sec"] = round((float(cur) if isinstance(cur, (int, float)) else 0.0) + elapsed, 3)
        stats["switches"].append({
            "from_provider": prev_provider, "to_provider": new_provider, "model": model,
            "reason": reason, "at": _now(), "duration_sec": round(elapsed, 3),
        })

    def _finalize_run_stats(self, task: dict[str, Any], rt: dict[str, Any]) -> None:
        if rt.get("stats_finalized"):
            return
        rt["stats_finalized"] = True
        role_name = str(rt.get("stats_role") or "B1")
        started = rt.get("process_started_at")
        if isinstance(started, (int, float)):
            self._add_role_duration(task, role_name, max(0.0, time.time() - float(started)))
        if rt.get("pending_usage") is not None:
            self._add_role_usage(task, role_name, rt.get("pending_usage"))
            rt["pending_usage"] = None

    @contextmanager
    def _task_guard(self, task_id: str):
        """跨进程任务级互斥锁（同进程可重入）。"""
        with self._watch_lock:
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
            self._active_tasks[task["id"]] = task
            return True
        return False

    def _save(self, task: dict[str, Any]) -> bool:
        with self._watch_lock:
            with self._task_guard(task["id"]):
                stats = self._ensure_stats(task)
                if task.get("status") in ("completed", "failed", "cancelled") and stats.get("completed_at") is None:
                    stats["completed_at"] = _now()
                    accepted = stats.get("accepted_at") or task.get("created_at") or time.time()
                    stats["durations"]["total_sec"] = round(max(0.0, time.time() - float(accepted)), 3)
                # 其他进程已取消：禁止旧进程覆盖 cancelled 状态
                disk = self._load_disk(task["id"])
                if disk is not None and disk.get("status") == "cancelled" and task.get("status") != "cancelled":
                    task.clear()
                    task.update(disk)
                    self._active_tasks[task["id"]] = task
                    return False
                self._active_tasks[task["id"]] = task
                task["updated_at"] = _now()
                path = self._task_path(task["id"])
                tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, path)
                return True

    def _load_disk(self, task_id: str) -> dict[str, Any] | None:
        path = self._task_path(task_id)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _load(self, task_id: str) -> dict[str, Any] | None:
        with self._watch_lock:
            disk = self._load_disk(task_id)
            active = self._active_tasks.get(task_id)
            if disk is None:
                return active
            if active is None:
                self._active_tasks[task_id] = disk
                return disk
            if active is not disk:
                active.clear()
                active.update(disk)
            return active

    def _snapshot(self, task: dict[str, Any]) -> dict[str, Any]:
        fields = (
            "id", "status", "project", "model", "executor", "current_provider", "current_model",
            "actual_provider", "actual_model", "session_id", "result", "error", "question",
            "decision", "switch_trail", "last_successful_operation", "current_step",
            "question_answer", "last_question_answer", "question_send_failed", "stats", "executor", "dsh_provider", "dsh_model",
            "acceptance", "user_request", "task_type", "allowed_scope", "created_at", "updated_at",
        )
        snap = {key: task.get(key) for key in fields if key in task}
        snap["task_id"] = task["id"]
        snap["progress"] = self._progress_of(task)
        if isinstance(task.get("stats"), dict):
            stats_copy = copy.deepcopy(task["stats"])
            roles = stats_copy.get("roles")
            if isinstance(roles, dict):
                for role in roles.values():
                    if isinstance(role, dict):
                        for key in [k for k in role if str(k).startswith("_")]:
                            role.pop(key, None)
            snap["stats"] = stats_copy
        for key in ("pending_approval", "approval_history", "failure_history"):
            if key in task:
                snap[key] = task[key]
        return snap

    # ------------------------------------------------------------------ probes
    def _catalog(self, model_request: str) -> set[tuple[str, str]]:
        cached = self._catalog_cache.get(model_request)
        if cached is not None and time.time() - cached[0] < 60:
            return cached[1]
        env = dict(os.environ, PI_OFFLINE="1")
        try:
            proc = subprocess.run([self.cfg.pi_bin, "--list-models", model_request], capture_output=True,
                                  text=True, timeout=30, env=env)
            rows: set[tuple[str, str]] = set()
            for line in proc.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0] != "provider":
                    rows.add((parts[0], parts[1]))
        except Exception:
            rows = set()
        self._catalog_cache[model_request] = (time.time(), rows)
        return rows

    def _hub_query(self, provider: str, model: str) -> dict[str, Any]:
        script = Path(self.cfg.hub_query_script)
        if not script.exists():
            return {"status": "error"}
        try:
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

    def _resolve_providers(self, task: dict[str, Any]) -> tuple[list[list[str]], list[dict[str, Any]]]:
        model = task["model"]
        route = {provider: exact for provider, exact in self.cfg.routes.get(model, [])}
        candidates: list[list[str]] = []
        skipped: list[dict[str, Any]] = []
        locked = task.get("locked_provider")
        if locked:
            if locked in route:
                candidates.append([locked, route[locked]])
            else:
                skipped.append({"provider": locked, "reason": "model_not_configured"})
            return self._filter_candidates(model, candidates, skipped, locked=True)
        order = task.get("provider_order")
        if order:
            for provider in order:
                if provider in route:
                    candidates.append([provider, route[provider]])
                else:
                    skipped.append({"provider": provider, "reason": "model_not_configured"})
        else:
            candidates = [[provider, exact] for provider, exact in self.cfg.routes.get(model, [])]
        return self._filter_candidates(model, candidates, skipped, locked=False)

    def _filter_candidates(self, model: str, candidates: list[list[str]], skipped: list[dict[str, Any]],
                           locked: bool) -> tuple[list[list[str]], list[dict[str, Any]]]:
        rows = self._catalog(model)
        usable: list[list[str]] = []
        for provider, exact_model in candidates:
            if exact_model != model:
                skipped.append({"provider": provider, "reason": "model_mismatch_not_same"})
                continue
            if (provider, exact_model) not in rows:
                skipped.append({"provider": provider, "reason": "not_authorized_or_model_missing"})
                continue
            if provider in HUB_PROVIDERS:
                hub = self._hub_query(provider, exact_model)
                if hub.get("status") == "unavailable":
                    skipped.append({
                        "provider": provider, "reason": "pool_unavailable",
                        **({"earliestRetryAtMs": hub.get("earliestRetryAtMs")} if hub.get("earliestRetryAtMs") else {}),
                        **({"reasons": hub.get("reasons")} if hub.get("reasons") else {}),
                        **({"tryableAccounts": hub.get("tryableAccounts"), "totalAccounts": hub.get("totalAccounts")}
                           if hub.get("totalAccounts") is not None else {}),
                    })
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
        options.append({
            "id": "change_model", "label": "改选模型",
            "choices": sorted(self.cfg.routes.keys()),
            "description": "换一个已有授权的模型重新派发。",
        })
        paid_entries: list[tuple[str, str]] = []
        if not locked:
            for provider, exact_model in self.cfg.paid_fallbacks.get(task["model"], []):
                rows = self._catalog(exact_model)
                if (provider, exact_model) in rows:
                    paid_entries.append((provider, exact_model))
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
        return self._runtime.setdefault(task["id"], {
            "cursor": 0, "settled": False, "aborted": False, "last_error": None, "final_text": "",
            "model_mismatch": None, "process_exited": False,
            "session_expected": None, "session_mismatch": None,
            "last_event_at": None, "process_started_at": None, "active_tools": {}, "pending_tools": {},
            "retrying": False, "abort_for_repeat": False,
        })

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
                rpc = self._rpcs.get(task["id"])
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
        with self._watch_lock:
            self._start_pi_locked(task, provider, exact_model, prompt, resume)

    def _write_dsh_patch(self, task: dict[str, Any], provider: str, model: str) -> Path:
        workdir = task.get("executor_workdir")
        if workdir:
            workroot = Path(workdir).resolve().parent
        else:
            workroot = self.cfg.state_dir / "dsh" / task["id"]
        workroot.mkdir(parents=True, exist_ok=True)
        patch = workroot / "dsh-model.yml"
        content = (
            "- id: agent-default-model\n"
            "  config:\n"
            f"    provider: {provider}\n"
            f"    model: {model}\n"
        )
        patch.write_text(content, encoding="utf-8")
        try:
            os.chmod(patch, 0o600)
        except OSError:
            pass
        return patch

    def _start_dsh_locked(self, task: dict[str, Any], provider: str, exact_model: str,
                          prompt: str, resume: bool, extra_args: list[str]) -> None:
        if extra_args:
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = (f"DSH 执行器不支持 Pi 扩展参数/选项 {extra_args}（例如 --skill）；"
                             "不会静默改用 Pi 或其他模型")
            self._save(task)
            return
        if task.get("dsh_provider") not in (None, provider) or task.get("dsh_model") not in (None, exact_model):
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = "DSH 模型/Provider 与派活要求不一致，已停止（不静默换模型）"
            self._save(task)
            return
        dsh_provider = str(task.get("dsh_provider") or self.cfg.dsh_provider)
        dsh_model = str(task.get("dsh_model") or exact_model)
        if dsh_model not in self.cfg.dsh_models or dsh_provider != self.cfg.dsh_provider or exact_model != task.get("model"):
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = (f"DSH 不支持该模型/Provider 组合（model={task.get('model')!r}, "
                             f"provider={dsh_provider!r}）；不会改用 Pi 或其他模型")
            self._save(task)
            return
        expected_session = task.get("session_id") if resume else None
        if resume and not expected_session:
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = "无法续接：缺少原 DSH 会话号，不静默新开会话"
            self._save(task)
            return
        lock_error = self._acquire_write_lock(task)
        if lock_error is not None:
            task["status"] = "blocked_needs_decision"
            task["current_step"] = "blocked_needs_decision"
            task["decision"] = {"reason": "repo_locked", "detail": lock_error, "locked": False, "skipped": [],
                                "options": [{"id": "stop_task", "label": "停止并交 A 处理"}]}
            self._save(task)
            return
        patch = self._write_dsh_patch(task, dsh_provider, dsh_model)
        args = [self.cfg.dsh_bin, "--patch", str(patch), "--profile", self.cfg.dsh_profile,
                "--json", "--permission-mode", "workspace-write", "--approval-policy", "never"]
        if expected_session:
            args.extend(["--session-id", expected_session])
        args.append("-")
        workdir = task.get("executor_workdir") or task["project"]
        task["current_provider"] = provider
        task["current_model"] = exact_model
        task["current_step"] = "running"
        task["status"] = "running"
        task["question"] = None
        task["error"] = None
        self._mark_actual_start(task)
        self._save(task)
        try:
            rpc = DshRpc(args, str(Path(workdir)), self._pi_env(task), prompt,
                         provider, exact_model, expected_session)
        except Exception as exc:  # noqa: BLE001
            self._release_write_lock(task)
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = f"DSH 执行器无法启动：{exc}"
            self._save(task)
            return
        task["executor_pid"] = rpc.proc.pid
        self._update_lock_file(task)
        self._rpcs[task["id"]] = rpc
        started_at = time.time()
        self._runtime[task["id"]] = {
            "cursor": 0, "settled": False, "aborted": False, "last_error": None, "final_text": "",
            "model_mismatch": None, "process_exited": False,
            "session_expected": expected_session, "session_mismatch": None,
            "last_event_at": started_at, "process_started_at": started_at,
            "active_tools": {}, "pending_tools": {}, "retrying": False, "abort_for_repeat": False,
            "stats_role": "B1", "prompt_sent_monotonic": time.monotonic(), "executor": "dsh",
            "pending_usage": None,
        }
        # 等待 DSH 返回 opening session（或进程提前失败），不发送任何 prompt 命令
        deadline = time.time() + 15.0
        while time.time() < deadline:
            if rpc.session_id or rpc.error_text or rpc.unsupported_reason or rpc.proc.poll() is not None:
                break
            time.sleep(0.05)
        sid = rpc.session_id
        startup_error: str | None = None
        if rpc.unsupported_reason:
            startup_error = rpc.unsupported_reason
        elif rpc.error_text:
            startup_error = rpc.error_text
        elif expected_session and sid and sid != expected_session:
            startup_error = f"DSH 续接会话身份不一致（期望 {expected_session}，实际 {sid}），不静默新开会话"
        elif not sid:
            startup_error = "DSH 启动失败：未返回会话号（进程可能提前退出）"
        if startup_error is not None:
            rpc.close(timeout=0.5)
            self._rpcs.pop(task["id"], None)
            self._release_write_lock(task)
            task.pop("executor_pid", None)
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = startup_error
            self._save(task)
            return
        task["session_id"] = sid
        self._save(task)
        self._pump(task)

    def _start_pi_locked(self, task: dict[str, Any], provider: str, exact_model: str, prompt: str, resume: bool) -> None:
        if task.get("status") == "cancelled" or self._cancelled_on_disk(task):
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
        if task.get("executor") == "dsh":
            self._start_dsh_locked(task, provider, exact_model, prompt, resume, extra_args)
            return
        args = [self.cfg.pi_bin, "--mode", "rpc", "--provider", provider, "--model", exact_model, *extra_args]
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
        lock_error = self._acquire_write_lock(task)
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
        self._rpcs[task["id"]] = rpc
        started_at = time.time()
        self._runtime[task["id"]] = {
            "cursor": 0, "settled": False, "aborted": False, "last_error": None, "final_text": "",
            "model_mismatch": None, "process_exited": False,
            "session_expected": expected_session, "session_mismatch": None,
            "last_event_at": started_at, "process_started_at": started_at,
            "active_tools": {}, "pending_tools": {}, "retrying": False, "abort_for_repeat": False,
            "stats_role": "B1", "prompt_sent_monotonic": time.monotonic(), "executor": "pi",
            "pending_usage": None,
        }
        self._mark_actual_start(task)
        rpc.send({"id": "state", "type": "get_state"})
        sid, session_error = self._wait_for_pi_session(task, rpc, self._runtime[task["id"]])
        if session_error is not None:
            rpc.close()
            self._rpcs.pop(task["id"], None)
            self._release_write_lock(task)
            task.pop("executor_pid", None)
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = session_error
            self._save(task)
            return
        self._on_pi_session_ready(task, extra_args)
        rpc.send({"id": f"prompt-{task['id']}", "type": "prompt", "message": prompt})
        self._save(task)
        self._pump(task)

    def _pump(self, task: dict[str, Any]) -> None:
        rpc = self._rpcs.get(task["id"])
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
            if rtype in ("message_update", "message_end", "tool_execution_start", "auto_retry_start",
                         "dsh_activity", "usage"):
                kind = rec.get("kind")
                if rtype != "dsh_activity" or kind in ("thinking", "text"):
                    self._record_model_wait(task, rt, rec.get("_received_at"))
            if rtype == "dsh_session":
                sid = rec.get("session_id")
                expected = rt.get("session_expected")
                if sid:
                    if expected and sid != expected:
                        rt["session_mismatch"] = {"expected": expected, "actual": sid}
                    else:
                        task["session_id"] = sid
                    changed = True
            elif rtype == "dsh_activity":
                changed = True
            elif rtype == "dsh_error":
                rt["last_error"] = str(rec.get("message") or "DSH 返回错误")
                changed = True
            elif rtype == "dsh_unsupported":
                rt["last_error"] = str(rec.get("message") or "DSH 不支持的交互/审批选项")
                rt["settled"] = True
                changed = True
            elif rtype == "usage":
                self._add_role_usage(task, str(rt.get("stats_role") or "B1"), rec.get("usage"))
                changed = True
            elif rtype == "usage_missing":
                self._mark_role_usage_unknown(task, str(rt.get("stats_role") or "B1"))
                changed = True
            elif rtype == "message_update":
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
                    usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else rec.get("usage")
                    if not isinstance(usage, dict):
                        usage = rt.get("pending_usage")
                    if isinstance(usage, dict):
                        self._add_role_usage(task, str(rt.get("stats_role") or "B1"), usage)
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
            msg = str(rt["last_error"])
            if any(marker in msg for marker in ("可尝试 0/", "无可用账号", "POOL_UNAVAILABLE", "暂不可用（可尝试 0")):
                return "pool_unavailable"
            return "provider_error"
        if not rt["settled"]:
            return "interrupted"
        if not rt["final_text"].strip():
            return "empty_result"
        return None

    def _finish_failure(self, task: dict[str, Any], kind: str) -> None:
        prev_provider = task.get("current_provider")
        rt_now = self._runtime_of(task)
        self._finalize_run_stats(task, rt_now)
        old_rpc = self._rpcs.pop(task["id"], None)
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
            return
        if kind == "model_mismatch":
            task["status"] = "failed"
            task["error"] = "实际 Provider/模型与要求的组合不一致，已停止（不静默换模型）"
            task["current_step"] = "failed"
            self._save(task)
            return
        if kind == "session_mismatch":
            mismatch = self._runtime_of(task).get("session_mismatch") or {}
            task["status"] = "failed"
            task["error"] = (
                f"续接会话身份不一致，已停止（期望 {mismatch.get('expected')}，实际 {mismatch.get('actual')}），不静默新开会话"
            )
            task["current_step"] = "failed"
            self._save(task)
            return
        if task.get("executor") == "dsh":
            rt = self._runtime_of(task)
            err = rt.get("last_error")
            if not err:
                err = {
                    "interrupted": "DSH 执行器异常中断（未返回 final 完成事件）",
                    "empty_result": "DSH 返回空结果",
                    "pool_unavailable": "DSH Provider 不可用",
                }.get(kind, f"DSH 执行失败（{kind}）")
            task["status"] = "failed"
            task["current_step"] = "failed"
            task["error"] = str(err)
            self._save(task)
            return
        # switch to next untried pre-resolved provider (each provider once)
        plan = task.get("provider_plan") or []
        tried = set(task.get("tried_providers") or [])
        if prev_provider:
            tried.add(prev_provider)
        nxt: list[str] | None = None
        for entry in plan:
            provider, exact_model = entry[0], entry[1]
            if provider in tried:
                continue
            if provider in HUB_PROVIDERS:
                hub = self._hub_query(provider, exact_model)
                if hub.get("status") == "unavailable":
                    tried.add(provider)
                    task.setdefault("runtime_skipped", []).append({"provider": provider, "reason": "pool_unavailable",
                                                                    **({"earliestRetryAtMs": hub.get("earliestRetryAtMs")} if hub.get("earliestRetryAtMs") else {})})
                    continue
            nxt = [provider, exact_model]
            break
        task["tried_providers"] = sorted(tried)
        if nxt is not None and not task.get("locked_provider"):
            new_provider, exact_model = nxt
            task["switch_trail"].append({
                "from_provider": prev_provider, "to_provider": new_provider,
                "model": exact_model, "reason": kind, "at": _now(),
                "session_id": task.get("session_id"),
            })
            task["status"] = "switching"
            task["current_step"] = "switching_provider"
            self._save(task)
            resume = bool(task.get("session_id"))
            prompt = (_compose_continuation(task, str(prev_provider), new_provider, kind)
                      if resume else self._initial_prompt(task))
            switch_started = time.time()
            self._start_pi(task, new_provider, exact_model, prompt, resume)
            self._record_switch_stats(task, prev_provider, new_provider, exact_model, kind, switch_started)
            self._save(task)
            return
        # no provider left -> block with options (do not loop)
        skipped = list(task.get("runtime_skipped") or [])
        skipped.extend({"provider": p, "reason": "failed_tried"} for p in sorted(tried))
        decision = self._decision(task, skipped, kind, locked=bool(task.get("locked_provider")))
        task["status"] = "blocked_needs_decision"
        task["decision"] = decision
        task["current_step"] = "blocked_needs_decision"
        task["error"] = None
        self._save(task)

    def _watch_loop(self) -> None:
        while not self._watch_stop.wait(0.15):
            try:
                with self._watch_lock:
                    for task_id in list(self._rpcs):
                        task = self._load(task_id)
                        if task is None:
                            continue
                        terminal = task.get("status") in ("cancelled", "failed", "completed")
                        if not terminal:
                            try:
                                self._pump(task)
                            except Exception:
                                continue
                        rt = self._runtime.get(task_id) or {}
                        terminal = task.get("status") in ("cancelled", "failed", "completed")
                        if rt.get("abort_for_repeat") or rt.get("cleanup_executor") or terminal:
                            rpc = self._rpcs.pop(task_id, None)
                            if rpc is not None:
                                rpc.close(timeout=0.5)
                            self._release_write_lock(task)
                            rt["abort_for_repeat"] = False
                            rt["cleanup_executor"] = False
                            self._save(task)
            except Exception:
                continue

    def _drive(self, task: dict[str, Any]) -> None:
        """Pump until terminal/question/blocked or needs wait."""
        with self._watch_lock:
            self._drive_locked(task)

    def _pre_drive_check(self, task: dict[str, Any]) -> None:
        return

    def _drive_locked(self, task: dict[str, Any]) -> None:
        self._pre_drive_check(task)
        for _ in range(20):
            self._pump(task)
            rt = self._runtime_of(task)
            if rt.get("abort_for_repeat") or rt.get("cleanup_executor"):
                self._finalize_run_stats(task, rt)
                rpc = self._rpcs.pop(task["id"], None)
                if rpc is not None:
                    rpc.close(timeout=0.5)
                self._release_write_lock(task)
                rt["abort_for_repeat"] = False
                rt["cleanup_executor"] = False
                return
            if task["status"] in ("waiting_question", "blocked_needs_decision", "cancelled", "failed", "completed"):
                return
            if not rt["settled"] and not rt["process_exited"]:
                return
            kind = self._failure_kind_of(task)
            if kind is None:
                self._finalize_run_stats(task, rt)
                done_rpc = self._rpcs.pop(task["id"], None)
                if done_rpc is not None:
                    done_rpc.close()
                self._release_write_lock(task)
                if self._handle_success(task, rt):
                    return
                # 只有 settled、未中止、有非空最终回复且实际模型校验通过才算完成
                task["status"] = "completed"
                task["result"] = rt["final_text"]
                task["current_step"] = "completed"
                task["error"] = None
                self._save(task)
                return
            self._finish_failure(task, kind)
            if task["status"] in ("blocked_needs_decision", "cancelled", "failed"):
                return

    # ------------------------------------------------------------------ public api
    def dispatch(self, args: dict[str, Any]) -> dict[str, Any]:
        with self._watch_lock:
            return self._dispatch_locked(args)

    def _validate_dsh_options(self, task: dict[str, Any], args: dict[str, Any]) -> str | None:
        model = task.get("model")
        if model not in self.cfg.dsh_models:
            return (f"DSH 不支持模型 {model!r}（支持: {', '.join(self.cfg.dsh_models) or '无'}）；"
                    "不会静默改用 Pi 或其他模型")
        requested_provider = args.get("provider")
        if requested_provider and str(requested_provider) != self.cfg.dsh_provider:
            return (f"DSH 不支持 provider={requested_provider!r}（固定使用 {self.cfg.dsh_provider!r}）；"
                    "不会静默改用 Pi 或其他 Provider")
        if args.get("provider_order"):
            return "DSH 不支持 provider_order 选项（无多路 Provider 切换）；不会静默改用 Pi 或其他模型"
        return None

    def _dispatch_locked(self, args: dict[str, Any]) -> dict[str, Any]:
        project = str(Path(str(args.get("project") or ".")).expanduser().resolve())
        task_id = "p2-" + secrets.token_hex(4)
        executor = str(args.get("executor") or "pi")
        model = str(args.get("model") or (self.cfg.dsh_default_model if executor == "dsh" else self.cfg.default_model))
        acceptance = args.get("acceptance")
        if isinstance(acceptance, str):
            acceptance = [acceptance]
        task: dict[str, Any] = {
            "id": task_id, "status": "created", "project": project,
            "user_request": str(args.get("user_request") or ""),
            "acceptance": acceptance or [], "task_type": args.get("task_type") or "general",
            "allowed_scope": args.get("allowed_scope", "项目目录内"), "executor": executor,
            "model": model, "locked_provider": args.get("provider") or None,
            "provider_order": args.get("provider_order"),
            "current_provider": None, "current_model": None, "actual_provider": None, "actual_model": None,
            "session_id": None, "result": "", "error": None, "question": None, "decision": None,
            "switch_trail": [], "tried_providers": [], "provider_plan": [],
            "last_successful_operation": None, "current_step": "resolving_provider",
            "created_at": _now(), "updated_at": _now(),
        }
        self._init_stats(task)
        self._prepare_task(task, args)
        self._preflight(task)
        self._save(task)
        if task.get("status") in ("failed", "blocked_needs_decision"):
            return self._snapshot(task)
        if task["executor"] not in ("pi", "dsh"):
            task["status"] = "failed"
            task["error"] = f"不支持的执行器：{task['executor']}（支持: pi, dsh）"
            self._save(task)
            return self._snapshot(task)
        if not Path(project).is_dir():
            task["status"] = "failed"
            task["error"] = f"项目目录不存在：{project}"
            self._save(task)
            return self._snapshot(task)
        if task["executor"] == "dsh":
            dsh_error = self._validate_dsh_options(task, args)
            if dsh_error is not None:
                task["status"] = "failed"
                task["current_step"] = "failed"
                task["error"] = dsh_error
                self._save(task)
                return self._snapshot(task)
            task["dsh_provider"] = self.cfg.dsh_provider
            task["dsh_model"] = task["model"]
            provider = self.cfg.dsh_provider
            exact_model = task["model"]
            task["provider_plan"] = [[provider, exact_model]]
            self._start_pi(task, provider, exact_model, self._initial_prompt(task), resume=False)
            self._save(task)
            return self._snapshot(task)
        usable, skipped = self._resolve_providers(task)
        task["provider_plan"] = usable
        if not usable:
            task["status"] = "blocked_needs_decision"
            task["decision"] = self._decision(task, skipped, "no_available_provider", locked=bool(task.get("locked_provider")))
            task["current_step"] = "blocked_needs_decision"
            self._save(task)
            return self._snapshot(task)
        provider, exact_model = usable[0]
        self._start_pi(task, provider, exact_model, self._initial_prompt(task), resume=False)
        self._save(task)
        return self._snapshot(task)

    def wait(self, task_id: str, timeout_sec: float = 30.0) -> dict[str, Any]:
        task = self._load(task_id)
        if task is None:
            return {"task_id": task_id, "status": "not_found", "error": "unknown task_id"}
        deadline = time.time() + max(0.1, min(float(timeout_sec), 120.0))
        while True:
            with self._watch_lock:
                refreshed = self._load(task_id)
                if refreshed is not None:
                    task = refreshed
                self._drive(task)
                if task["status"] in COMPLETED_STATUSES:
                    return self._snapshot(task)
                if time.time() >= deadline:
                    return self._snapshot(task)
            time.sleep(0.2)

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

    def reply(self, task_id: str, answer: str) -> dict[str, Any]:
        with self._watch_lock:
            return self._reply_locked(task_id, answer)

    def _reply_locked(self, task_id: str, answer: str) -> dict[str, Any]:
        task = self._load(task_id)
        if task is None:
            return {"task_id": task_id, "status": "not_found", "error": "unknown task_id"}
        if task["status"] == "waiting_question" and task.get("question"):
            rpc = self._rpcs.get(task_id)
            rt = self._runtime_of(task)
            alive = (rpc is not None and rpc.proc.poll() is None
                     and not rt.get("process_exited") and not rt.get("settled"))
            if not alive:
                self._mark_question_executor_lost(task, answer)
                self._rpcs.pop(task_id, None)
                if rpc is not None:
                    rpc.close(timeout=0.5)
                self._release_write_lock(task)
                self._save(task)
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
                self._rpcs.pop(task_id, None)
                rpc.close(timeout=0.5)
                self._release_write_lock(task)
                self._save(task)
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
            return self._handle_decision(task, str(answer))
        return self._snapshot(task)

    def _handle_decision(self, task: dict[str, Any], answer: str) -> dict[str, Any]:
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
                self._resolve_approval(task, "approved")
                task["model"] = model
                task["locked_provider"] = provider
                task["provider_order"] = [provider]
                task["provider_plan"] = []
                task["decision"] = None
                task["status"] = "created"
                self._save(task)
                usable, skipped = ([[provider, model]], []) if (provider, model) in self._catalog(model) else ([], [
                    {"provider": provider, "reason": "not_authorized_or_model_missing"}])
                task["provider_plan"] = usable
                if not usable:
                    task["status"] = "blocked_needs_decision"
                    task["decision"] = self._decision(task, skipped, "no_available_provider", True)
                    self._save(task)
                    return self._snapshot(task)
                provider, exact_model = usable[0]
                self._start_pi(task, provider, exact_model, self._initial_prompt(task), resume=False)
                self._drive(task)
                return self._snapshot(task)
        if answer.startswith("change_model:"):
            model = answer.split(":", 1)[1]
            change_opt = next((opt for opt in options if opt.get("id") == "change_model"), None)
            choices = change_opt.get("choices") if isinstance(change_opt, dict) else None
            allowed = answer in ids or (change_opt is not None and isinstance(choices, list) and model in choices)
            if allowed and model in self.cfg.routes:
                task["model"] = model
                task["locked_provider"] = None
                task["provider_plan"] = []
                task["decision"] = None
                task["status"] = "created"
                self._save(task)
                usable, skipped = self._resolve_providers(task)
                task["provider_plan"] = usable
                if not usable:
                    task["status"] = "blocked_needs_decision"
                    task["decision"] = self._decision(task, skipped, "no_available_provider", False)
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
        with self._watch_lock:
            task = self._load(task_id)
            if task is None:
                return {"task_id": task_id, "status": "not_found", "error": "unknown task_id"}
            self._drive(task)
            return self._snapshot(task)

    def _stop_task(self, task: dict[str, Any], reason: str = "cancelled", approval_status: str = "revoked") -> bool:
        with self._watch_lock:
            with self._task_guard(task["id"]):
                disk = self._load_disk(task["id"])
                if disk is not None:
                    if disk.get("status") in ("completed", "failed", "cancelled"):
                        if disk.get("status") != task.get("status") or disk.get("updated_at", 0) > task.get("updated_at", 0):
                            task.clear()
                            task.update(disk)
                            self._active_tasks[task["id"]] = task
                        return True
                    if float(disk.get("updated_at") or 0) > float(task.get("updated_at") or 0):
                        task.clear()
                        task.update(disk)
                        self._active_tasks[task["id"]] = task
                return self._stop_task_locked(task, reason, approval_status)

    def _stop_task_locked(self, task: dict[str, Any], reason: str = "cancelled", approval_status: str = "revoked") -> bool:
        rpc = self._rpcs.pop(task["id"], None)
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
        self._release_write_lock(task)
        self._resolve_approval(task, approval_status, "任务已取消" if reason == "cancelled" else "任务已停止")
        task["status"] = reason
        task["current_step"] = reason
        task["question"] = None
        self._save(task)
        return True

    def cancel(self, task_id: str) -> dict[str, Any]:
        with self._watch_lock:
            task = self._load(task_id)
            if task is None:
                return {"task_id": task_id, "status": "not_found", "error": "unknown task_id"}
            if task.get("status") in ("completed", "failed", "cancelled"):
                return self._snapshot(task)
            self._stop_task(task, reason="cancelled", approval_status="revoked")
            return self._snapshot(task)
