#!/usr/bin/env python3
"""Minimal MCP stdio scheduler prototype for P0 supplementary verification.

Exposes one MCP tool `agent_dispatch` with actions: dispatch, wait, reply, resume, cancel, get.
Each task keeps a real Pi RPC process in this MCP server process; summaries persist as JSON
under AGENT_DISPATCH_STATE_DIR. This is a P0 probe, not the P1 scheduler.
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

PI_BIN = "/Users/qianqian/.local/bin/pi"
PROVIDER = "workbuddy"
MODEL = "deepseek-v4.1-flash"
STATE_DIR = Path(os.environ.get("AGENT_DISPATCH_STATE_DIR", os.path.expanduser("~/.local/state/agent-dispatch")))
WORKDIR = Path(os.environ.get("AGENT_DISPATCH_WORKDIR", "/tmp/agent-dispatch-workspace"))
MODE_TOOLS = {
    "read": "read,grep,find,ls",
    "write": "read,write",
    "ask": "read,ask_user_question",
    "bash": "read,bash,write",
}
DIALOG_METHODS = {"select", "input", "confirm", "editor"}


def send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


class Rpc:
    def __init__(self, args: list[str], cwd: str):
        self.proc = subprocess.Popen(args, cwd=cwd, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.records: list[dict] = []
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
            with self.lock:
                self.records.append(obj)

    def send(self, obj: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")
        self.proc.stdin.flush()

    def snapshot(self, start: int) -> tuple[list[dict], int]:
        with self.lock:
            return list(self.records[start:]), len(self.records)

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


def now() -> float:
    return round(time.time(), 3)


class Task:
    def __init__(self, task_id: str, cwd: str, mode: str):
        self.id = task_id
        self.cwd = cwd
        self.mode = mode
        self.rpc: Rpc | None = None
        self.cursor = 0
        self.status = "created"
        self.session_id: str | None = None
        self.provider: str | None = None
        self.model: str | None = None
        self.result = ""
        self.error: str | None = None
        self.question: dict | None = None
        self.aborted: bool | None = None
        self.text = ""
        self.created_at = now()
        self.updated_at = self.created_at
        self.history: list[dict] = []

    def save(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.updated_at = now()
        data = self.snapshot()
        data["cwd"] = self.cwd
        data["mode"] = self.mode
        data["created_at"] = self.created_at
        data["updated_at"] = self.updated_at
        data["history"] = self.history
        tmp = STATE_DIR / f".{self.id}.tmp"
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_DIR / f"{self.id}.json")

    def snapshot(self) -> dict:
        return {
            "task_id": self.id, "status": self.status, "session_id": self.session_id,
            "provider": self.provider, "model": self.model, "result": self.result,
            "error": self.error, "question": self.question, "aborted": self.aborted,
        }

    def start(self, prompt: str, mode: str, session_id: str | None = None) -> None:
        if mode not in MODE_TOOLS:
            raise ValueError(f"unknown mode: {mode}")
        args = [PI_BIN, "--mode", "rpc", "--provider", PROVIDER, "--model", MODEL,
                "--tools", MODE_TOOLS[mode], "--no-mcp"]
        if session_id:
            args.extend(["--session", session_id])
        self.mode = mode
        self.cursor = 0
        self.status = "running"
        self.question = None
        self.error = None
        self.aborted = None
        self.text = ""
        self.history.append({"at": now(), "mode": mode, "resumed": bool(session_id), "prompt": prompt[:200]})
        self.rpc = Rpc(args, self.cwd)
        self.rpc.send({"id": f"p-{self.id}", "type": "prompt", "message": prompt})
        self._request_state()
        self.save()

    def refresh(self) -> None:
        if self.rpc is None:
            return
        recs, self.cursor = self.rpc.snapshot(self.cursor)
        changed = False
        for rec in recs:
            rtype = rec.get("type")
            if rtype == "extension_ui_request" and rec.get("method") in DIALOG_METHODS:
                self.question = {k: rec.get(k) for k in ("id", "method", "title", "message", "options")}
                self.status = "waiting_question"
                changed = True
            elif rtype == "message_end":
                msg = rec.get("message") or {}
                if msg.get("role") == "assistant":
                    self.provider = msg.get("provider") or self.provider
                    self.model = msg.get("model") or self.model
                    parts = [c.get("text", "") for c in msg.get("content") or [] if c.get("type") == "text"]
                    if parts:
                        self.text = "".join(parts)
                    if msg.get("stopReason") == "error":
                        self.error = msg.get("errorMessage") or "assistant error"
                    changed = True
            elif rtype == "response" and rec.get("command") == "get_state" and rec.get("success"):
                data = rec.get("data") or {}
                self.session_id = data.get("sessionId") or data.get("session_id") or self.session_id
                changed = True
            elif rtype == "agent_settled":
                self.aborted = bool(rec.get("aborted"))
                self.result = self.text
                if self.aborted:
                    self.status = "aborted"
                elif self.error:
                    self.status = "error"
                else:
                    self.status = "completed"
                changed = True
                self._request_state()
        if self.status == "running" and self.rpc.proc.poll() is not None:
            self.status = "error"
            self.error = self.error or f"pi exited unexpectedly (code {self.rpc.proc.returncode})"
            changed = True
        if changed:
            self.save()

    def _request_state(self) -> None:
        if self.rpc is not None:
            try:
                self.rpc.send({"id": "state", "type": "get_state"})
            except Exception:
                pass

    def wait(self, timeout: float) -> None:
        deadline = time.time() + timeout
        while True:
            self.refresh()
            if self.status != "running":
                break
            if time.time() >= deadline:
                return
            time.sleep(0.25)
        if self.session_id is None:
            state_deadline = time.time() + 1.5
            while self.session_id is None and time.time() < state_deadline:
                time.sleep(0.1)
                self.refresh()

    def reply(self, answer: str) -> None:
        if not self.question or self.rpc is None:
            raise ValueError("task is not waiting for a question reply")
        qid = self.question["id"]
        method = self.question.get("method")
        if method == "confirm":
            payload = {"type": "extension_ui_response", "id": qid, "confirmed": answer.lower() in ("true", "yes", "1", "ok")}
        else:
            payload = {"type": "extension_ui_response", "id": qid, "value": answer}
        self.rpc.send(payload)
        self.question = None
        self.status = "running"
        self.save()

    def cancel(self) -> None:
        if self.rpc is None:
            return
        try:
            self.rpc.send({"id": "abort", "type": "abort"})
        except Exception:
            pass
        self.wait(15.0)


TASKS: dict[str, Task] = {}


def load_task(task_id: str) -> Task | None:
    if task_id in TASKS:
        return TASKS[task_id]
    path = STATE_DIR / f"{task_id}.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    task = Task(task_id, data.get("cwd", str(WORKDIR)), data.get("mode", "read"))
    task.status = data.get("status", "unknown")
    task.session_id = data.get("session_id")
    task.provider = data.get("provider")
    task.model = data.get("model")
    task.result = data.get("result", "")
    task.error = data.get("error")
    task.question = data.get("question")
    task.aborted = data.get("aborted")
    task.created_at = data.get("created_at", now())
    task.updated_at = data.get("updated_at", task.created_at)
    task.history = data.get("history", [])
    TASKS[task_id] = task
    return task


def snapshot_of(task: Task | None, task_id: str) -> dict:
    if task is None:
        return {"task_id": task_id, "status": "not_found", "error": "unknown task_id"}
    task.refresh()
    return task.snapshot()


def call_tool(name: str, args: dict) -> dict:
    if name != "agent_dispatch":
        return {"content": [{"type": "text", "text": f"unknown tool: {name}"}], "isError": True}
    action = args.get("action")
    try:
        if action == "dispatch":
            task_id = "p0-" + secrets.token_hex(4)
            WORKDIR.mkdir(parents=True, exist_ok=True)
            task = Task(task_id, str(WORKDIR), args.get("mode") or "read")
            TASKS[task_id] = task
            task.start(str(args.get("prompt") or ""), args.get("mode") or "read")
            time.sleep(0.4)
            snap = snapshot_of(task, task_id)
        elif action == "wait":
            task = load_task(str(args.get("task_id") or ""))
            usr_timeout = float(args.get("timeout_sec") or 30)
            if task is not None and task.rpc is not None:
                task.wait(max(0.1, min(usr_timeout, 120.0)))
                snap = task.snapshot()
            else:
                snap = snapshot_of(task, str(args.get("task_id") or ""))
        elif action == "reply":
            task = load_task(str(args.get("task_id") or ""))
            if task is None:
                raise ValueError("unknown task_id")
            task.reply(str(args.get("answer") or ""))
            time.sleep(0.3)
            snap = snapshot_of(task, str(args.get("task_id")))
        elif action == "resume":
            task = load_task(str(args.get("task_id") or ""))
            if task is None:
                raise ValueError("unknown task_id")
            if not task.session_id:
                task.refresh()
            if not task.session_id:
                raise ValueError("task has no session_id to resume")
            mode = args.get("mode") or "read"
            task.start(str(args.get("prompt") or ""), mode, session_id=task.session_id)
            time.sleep(0.3)
            snap = snapshot_of(task, task.id)
        elif action == "cancel":
            task = load_task(str(args.get("task_id") or ""))
            if task is None:
                raise ValueError("unknown task_id")
            task.cancel()
            snap = task.snapshot()
        elif action == "get":
            task = load_task(str(args.get("task_id") or ""))
            snap = snapshot_of(task, str(args.get("task_id") or ""))
        else:
            raise ValueError(f"unknown action: {action}")
        return {"content": [{"type": "text", "text": json.dumps(snap, ensure_ascii=False)}], "isError": False}
    except Exception as exc:
        return {"content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}], "isError": True}


TOOL_SPEC = {
    "name": "agent_dispatch",
    "description": (
        "Local agent dispatcher prototype. Actions: "
        "dispatch (fields prompt, mode) start a Pi task; "
        "wait (task_id, timeout_sec) wait for completion or a question; "
        "reply (task_id, answer) answer Pi's ask_user_question; "
        "resume (task_id, prompt, mode) continue the same Pi session; "
        "cancel (task_id) abort a running task; get (task_id) read task status. "
        "mode is one of read/write/ask/bash. Always returns a JSON text block."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["dispatch", "wait", "reply", "resume", "cancel", "get"]},
            "prompt": {"type": "string"},
            "task_id": {"type": "string"},
            "mode": {"type": "string", "enum": ["read", "write", "ask", "bash"]},
            "answer": {"type": "string"},
            "timeout_sec": {"type": "number"},
        },
        "required": ["action"],
    },
}


def handle(msg: dict) -> None:
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        params = msg.get("params") or {}
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": params.get("protocolVersion") or "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "agent_dispatch", "version": "0.1.0-p0"}}})
    elif method == "notifications/initialized":
        return
    elif method == "ping":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [TOOL_SPEC]}})
    elif method == "tools/call":
        params = msg.get("params") or {}
        result = call_tool(str(params.get("name") or ""), params.get("arguments") or {})
        send({"jsonrpc": "2.0", "id": mid, "result": result})
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}})


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        handle(msg)


if __name__ == "__main__":
    main()
