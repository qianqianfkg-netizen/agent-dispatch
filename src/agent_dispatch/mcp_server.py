#!/usr/bin/env python3
"""MCP stdio entry for the P2 agent-dispatch scheduler.

Exposes one tool `agent_dispatch` with actions: dispatch, wait, reply, get, cancel.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

try:
    from .p3_scheduler import P3Scheduler as Scheduler
    from .scheduler import SchedulerConfig
except ImportError:  # run as a script
    from p3_scheduler import P3Scheduler as Scheduler
    from scheduler import SchedulerConfig

TOOL_SPEC = {
    "name": "agent_dispatch",
    "description": (
        "Local agent dispatcher. A calls this once per task. Actions: "
        "dispatch (fields project, user_request, acceptance, task_type?, allowed_scope?, "
        "executor?, model?, provider?, provider_order?); "
        "wait (task_id, timeout_sec) wait for key events/completion/question/decision; "
        "reply (task_id, answer) answer a Pi question or a blocked decision option; "
        "get (task_id) read status; cancel (task_id) abort. Always returns JSON text."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["dispatch", "wait", "reply", "get", "cancel"]},
            "task_id": {"type": "string"},
            "timeout_sec": {"type": "number"},
            "answer": {"type": "string"},
            "project": {"type": "string"},
            "user_request": {"type": "string"},
            "verify_command": {"type": "string"},
            "acceptance": {"type": ["string", "array"], "items": {"type": "string"}},
            "task_type": {"type": "string"},
            "allowed_scope": {
                "type": ["string", "array"], "items": {"type": "string"}, "minItems": 1,
                "description": "Allowed relative paths or globs. Prefer an array, e.g. [src/app.py, tests/**]. "
                               "Omit for the entire project. Do not include exclusions or prose.",
            },
            "executor": {"type": "string"},
            "model": {"type": "string"},
            "provider": {"type": "string"},
            "provider_order": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["action"],
    },
}


def send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def call(scheduler: Scheduler, args: dict) -> dict:
    action = args.get("action")
    try:
        if action == "dispatch":
            snap = scheduler.dispatch(args)
        elif action == "wait":
            snap = scheduler.wait(str(args.get("task_id") or ""), float(args.get("timeout_sec") or 30))
        elif action == "reply":
            snap = scheduler.reply(str(args.get("task_id") or ""), str(args.get("answer") or ""))
        elif action == "get":
            snap = scheduler.get(str(args.get("task_id") or ""))
        elif action == "cancel":
            snap = scheduler.cancel(str(args.get("task_id") or ""))
        else:
            raise ValueError(f"unknown action: {action}")
        return {"content": [{"type": "text", "text": json.dumps(snap, ensure_ascii=False)}], "isError": False}
    except Exception as exc:  # noqa: BLE001
        return {"content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                "isError": True}


def handle(scheduler: Scheduler, msg: dict) -> None:
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        params = msg.get("params") or {}
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": params.get("protocolVersion") or "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "agent_dispatch", "version": "0.2.0-p2"}}})
    elif method == "notifications/initialized":
        return
    elif method == "ping":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [TOOL_SPEC]}})
    elif method == "tools/call":
        params = msg.get("params") or {}
        if params.get("name") == "agent_dispatch":
            send({"jsonrpc": "2.0", "id": mid, "result": call(scheduler, params.get("arguments") or {})})
        else:
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": json.dumps({"error": "unknown tool"})}], "isError": True}})
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--config", default=None)
    args = ap.parse_args()
    import os
    state_dir = args.state_dir or os.environ.get("AGENT_DISPATCH_STATE_DIR") or os.path.expanduser(
        "~/.local/state/agent-dispatch")
    cfg = SchedulerConfig.load(Path(state_dir), args.config)
    scheduler = Scheduler(cfg)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        handle(scheduler, msg)
    for task_id in list(scheduler._rpcs):
        task = scheduler._load(task_id)
        if task is not None and task.get("status") in ("completed", "failed", "cancelled"):
            rpc = scheduler._rpcs.pop(task_id, None)
            if rpc is not None:
                rpc.close()
            continue
        scheduler.cancel(task_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
