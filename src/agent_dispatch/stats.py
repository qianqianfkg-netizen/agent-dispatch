#!/usr/bin/env python3
"""Shared task statistics for the agent-dispatch scheduler.

Every helper here treats missing metrics as unknown (``None`` / ``"unknown"``)
and never fills them with ``0``.  Values are accumulated only from explicit
samples that actually carried a numeric value.
"""
from __future__ import annotations

import copy
import time
from typing import Any


def _now() -> float:
    return round(time.time(), 3)


def _number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def new_role_stats() -> dict[str, Any]:
    return {
        "tokens": None, "cost": None,
        "tokens_status": "unknown", "cost_status": "unknown",
        "duration_sec": None,
        "_in": 0, "_out": 0, "_total": 0,
        "_cache_read": 0, "_cache_write": 0,
        "_seen": False, "_missing": False,
        "_cache_read_seen": True, "_cache_write_seen": True,
        "_cache_read_missing": False, "_cache_write_missing": False,
        "_cost": 0.0, "_cost_seen": False, "_cost_missing": False,
    }


def init_stats(task: dict[str, Any], accepted_at: float | None = None) -> None:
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
            "A": new_role_stats(),
            "B1": new_role_stats(),
            "B2": new_role_stats(),
        },
    }


def ensure_stats(task: dict[str, Any]) -> dict[str, Any]:
    init_stats(task, accepted_at=task.get("created_at"))
    stats = task["stats"]
    roles = stats.setdefault("roles", {})
    for role in ("A", "B1", "B2"):
        current = roles.get(role)
        if not isinstance(current, dict):
            roles[role] = new_role_stats()
            continue
        defaults = new_role_stats()
        for key, value in defaults.items():
            current.setdefault(key, value)
    stats.setdefault("durations", {})
    stats.setdefault("switches", [])
    return stats


def normalize_usage(usage: Any) -> dict[str, Any] | None:
    """Normalize a usage payload; absent fields stay ``None`` (never ``0``)."""
    if not isinstance(usage, dict):
        return None
    input_tokens = _number(usage.get("inputTokens"))
    if input_tokens is None:
        input_tokens = _number(usage.get("input"))
    output_tokens = _number(usage.get("outputTokens"))
    if output_tokens is None:
        output_tokens = _number(usage.get("output"))
    total_tokens = _number(usage.get("totalTokens"))
    if total_tokens is None:
        total_tokens = _number(usage.get("total"))
    if input_tokens is None and output_tokens is None and total_tokens is None:
        return None
    cache_read = _number(usage.get("cacheReadTokens"))
    if cache_read is None:
        cache_read = _number(usage.get("cacheRead"))
    cache_write = _number(usage.get("cacheWriteTokens"))
    if cache_write is None:
        cache_write = _number(usage.get("cacheWrite"))
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
    cost_value: float | None = None
    cost = usage.get("cost")
    if isinstance(cost, dict):
        cost_value = _number(cost.get("total"))
    elif cost is not None:
        cost_value = _number(cost)
    return {
        "input": input_tokens, "output": output_tokens, "total": total_tokens,
        "cacheRead": cache_read, "cacheWrite": cache_write, "cost": cost_value,
    }


def refresh_role_stats(role: dict[str, Any]) -> None:
    if role.get("_missing") or not role.get("_seen"):
        role["tokens"] = None
        role["tokens_status"] = "unknown"
    else:
        cache_read: int | None = None
        if not role.get("_cache_read_missing") and role.get("_cache_read_seen", True):
            cache_read = int(role.get("_cache_read", 0))
        cache_write: int | None = None
        if not role.get("_cache_write_missing") and role.get("_cache_write_seen", True):
            cache_write = int(role.get("_cache_write", 0))
        role["tokens"] = {
            "input": int(role.get("_in", 0)),
            "output": int(role.get("_out", 0)),
            "total": int(role.get("_total", 0)),
            "cacheRead": cache_read,
            "cacheWrite": cache_write,
        }
        role["tokens_status"] = "known"
    if role.get("_missing") or role.get("_cost_missing") or not role.get("_cost_seen"):
        role["cost"] = None
        role["cost_status"] = "unknown"
    else:
        role["cost"] = round(float(role.get("_cost", 0.0)), 8)
        role["cost_status"] = "known"


def add_role_usage(task: dict[str, Any], role_name: str, usage: Any) -> None:
    stats = ensure_stats(task)
    role = stats["roles"].setdefault(role_name, new_role_stats())
    normalized = normalize_usage(usage)
    if normalized is None:
        role["_missing"] = True
        role["_cost_missing"] = True
        refresh_role_stats(role)
        return
    for key in ("_cache_read_seen", "_cache_write_seen"):
        if key not in role:
            role[key] = True
    if normalized.get("input") is None or normalized.get("output") is None or normalized.get("total") is None:
        role["_missing"] = True
    else:
        role["_in"] = int(role.get("_in", 0)) + int(normalized["input"])
        role["_out"] = int(role.get("_out", 0)) + int(normalized["output"])
        role["_total"] = int(role.get("_total", 0)) + int(normalized["total"])
        role["_seen"] = True
    cache_read = normalized.get("cacheRead")
    if cache_read is None:
        role["_cache_read_missing"] = True
    else:
        role["_cache_read"] = int(role.get("_cache_read", 0)) + int(cache_read)
        role["_cache_read_seen"] = True
    cache_write = normalized.get("cacheWrite")
    if cache_write is None:
        role["_cache_write_missing"] = True
    else:
        role["_cache_write"] = int(role.get("_cache_write", 0)) + int(cache_write)
        role["_cache_write_seen"] = True
    if normalized.get("cost") is None:
        role["_cost_missing"] = True
    else:
        role["_cost"] = float(role.get("_cost", 0.0)) + float(normalized["cost"])
        role["_cost_seen"] = True
    refresh_role_stats(role)


def mark_role_usage_unknown(task: dict[str, Any], role_name: str) -> None:
    stats = ensure_stats(task)
    role = stats["roles"].setdefault(role_name, new_role_stats())
    role["_missing"] = True
    role["_cost_missing"] = True
    refresh_role_stats(role)


def add_role_duration(task: dict[str, Any], role_name: str, seconds: float) -> None:
    stats = ensure_stats(task)
    duration = max(0.0, float(seconds))
    role = stats["roles"].setdefault(role_name, new_role_stats())
    current = role.get("duration_sec")
    role["duration_sec"] = round((float(current) if isinstance(current, (int, float)) else 0.0) + duration, 3)
    key = "development_sec" if role_name == "B1" else ("review_sec" if role_name == "B2" else "a_sec")
    durations = stats["durations"]
    cur = durations.get(key)
    durations[key] = round((float(cur) if isinstance(cur, (int, float)) else 0.0) + duration, 3)


def mark_actual_start(task: dict[str, Any]) -> None:
    stats = ensure_stats(task)
    if stats.get("actual_started_at") is None:
        stats["actual_started_at"] = _now()
        accepted = stats.get("accepted_at") or task.get("created_at") or time.time()
        stats["durations"]["accept_to_start_sec"] = round(max(0.0, time.time() - float(accepted)), 3)


def record_model_wait(task: dict[str, Any], rt: dict[str, Any], received_monotonic: float | None) -> bool:
    if rt.get("first_model_event_monotonic") is not None:
        return False
    prompt_monotonic = rt.get("prompt_sent_monotonic")
    if not isinstance(prompt_monotonic, (int, float)):
        return False
    value = received_monotonic if isinstance(received_monotonic, (int, float)) else time.monotonic()
    wait = max(0.0, float(value) - float(prompt_monotonic))
    rt["first_model_event_monotonic"] = float(value)
    stats = ensure_stats(task)
    current = stats["durations"].get("model_wait_sec")
    stats["durations"]["model_wait_sec"] = round(
        (float(current) if isinstance(current, (int, float)) else 0.0) + wait, 3)
    return True


def record_switch_stats(task: dict[str, Any], prev_provider: Any, new_provider: Any,
                        model: Any, reason: str, started_at: float) -> None:
    stats = ensure_stats(task)
    elapsed = max(0.0, time.time() - started_at)
    cur = stats["durations"].get("switch_sec")
    stats["durations"]["switch_sec"] = round((float(cur) if isinstance(cur, (int, float)) else 0.0) + elapsed, 3)
    stats["switches"].append({
        "from_provider": prev_provider, "to_provider": new_provider, "model": model,
        "reason": reason, "at": _now(), "duration_sec": round(elapsed, 3),
    })


def finalize_run_stats(task: dict[str, Any], rt: dict[str, Any]) -> None:
    if rt.get("stats_finalized"):
        return
    rt["stats_finalized"] = True
    role_name = str(rt.get("stats_role") or "B1")
    started = rt.get("process_started_at")
    if isinstance(started, (int, float)):
        add_role_duration(task, role_name, max(0.0, time.time() - float(started)))
    if rt.get("pending_usage") is not None:
        add_role_usage(task, role_name, rt.get("pending_usage"))
        rt["pending_usage"] = None


def strip_internal_stats(stats: dict[str, Any]) -> dict[str, Any]:
    """Return a snapshot copy with private ``_`` fields removed from each role."""
    stats_copy = copy.deepcopy(stats)
    roles = stats_copy.get("roles")
    if isinstance(roles, dict):
        for role in roles.values():
            if isinstance(role, dict):
                for key in [k for k in role if str(k).startswith("_")]:
                    role.pop(key, None)
    return stats_copy
