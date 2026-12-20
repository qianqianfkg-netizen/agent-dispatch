#!/usr/bin/env python3
"""MCP stdio entry for the P2 agent-dispatch scheduler.

Exposes one tool `agent_dispatch` with actions: dispatch, wait, reply, get, cancel.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
try:
    from .daemon import daemon_socket_path
except ImportError:  # run as a script
    from daemon import daemon_socket_path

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


def _send_daemon_request(socket_path: Path, action: str, arguments: dict, timeout: float) -> dict:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(socket_path))
        payload = json.dumps({"action": action, "args": arguments}, ensure_ascii=False).encode("utf-8") + b"\n"
        sock.sendall(payload)
        data = b""
        while b"\n" not in data:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
        if not data:
            raise RuntimeError("daemon closed connection without response")
        return json.loads(data.split(b"\n", 1)[0].decode("utf-8"))
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _ping(socket_path: Path, timeout: float = 0.5) -> bool:
    if not socket_path.exists():
        return False
    try:
        resp = _send_daemon_request(socket_path, "ping", {}, timeout)
        return bool(resp.get("ok"))
    except Exception:
        return False


def ensure_daemon(state_dir: Path, config_path: str | None) -> Path:
    state_dir = state_dir.expanduser().resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    socket_path = daemon_socket_path(state_dir)
    if _ping(socket_path):
        return socket_path
    lock_path = state_dir / "daemon.start.lock"
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            if _ping(socket_path):
                return socket_path
            if socket_path.exists():
                try:
                    socket_path.unlink()
                except OSError:
                    pass
            cmd = [sys.executable, str(HERE / "daemon.py"), "--state-dir", str(state_dir)]
            if config_path:
                cmd.extend(["--config", str(Path(config_path).expanduser().resolve())])
            log_path = state_dir / "daemon.log"
            with open(log_path, "ab") as log_file:
                env = dict(os.environ)
                env["PYTHONUNBUFFERED"] = "1"
                subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=log_file, stderr=log_file,
                    start_new_session=True, env=env, close_fds=True,
                )
            deadline = time.time() + 15.0
            while time.time() < deadline:
                if _ping(socket_path):
                    return socket_path
                time.sleep(0.05)
            raise RuntimeError(f"调度器进程启动超时，详见 {state_dir / 'daemon.log'}")
        finally:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass


def call(scheduler, args: dict) -> dict:
    """Proxy one action to the shared daemon (scheduler arg kept for backward compatibility)."""
    state_dir = Path(os.environ.get("AGENT_DISPATCH_STATE_DIR") or os.path.expanduser(
        "~/.local/state/agent-dispatch")).expanduser().resolve()
    config_path = None
    if scheduler is not None and getattr(scheduler, "cfg", None) is not None:
        state_dir = Path(scheduler.cfg.state_dir).resolve()
    socket_path = ensure_daemon(state_dir, config_path)
    action = str(args.get("action") or "")
    timeout = 330.0
    if action == "wait":
        timeout = max(30.0, float(args.get("timeout_sec") or 30) + 30.0)
    try:
        resp = _send_daemon_request(socket_path, action, args, timeout)
    except Exception as exc:  # noqa: BLE001
        return {"content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                "isError": True}
    if not resp.get("ok"):
        return {"content": [{"type": "text", "text": json.dumps({"error": resp.get("error") or "daemon error"},
                                                                 ensure_ascii=False)}],
                "isError": True}
    return {"content": [{"type": "text", "text": json.dumps(resp.get("result"), ensure_ascii=False)}],
            "isError": False}


def _daemon_call(socket_path: Path, args: dict) -> dict:
    action = str(args.get("action") or "")
    timeout = 330.0
    if action == "wait":
        timeout = max(30.0, float(args.get("timeout_sec") or 30) + 30.0)
    try:
        resp = _send_daemon_request(socket_path, action, args, timeout)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(str(exc)) from exc
    if not resp.get("ok"):
        raise RuntimeError(str(resp.get("error") or "daemon error"))
    return resp.get("result")


def handle(socket_path: Path, msg: dict) -> None:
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
            arguments = params.get("arguments") or {}
            try:
                result = {"content": [{"type": "text", "text": json.dumps(
                    _daemon_call(socket_path, arguments), ensure_ascii=False)}], "isError": False}
            except Exception as exc:  # noqa: BLE001
                result = {"content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                          "isError": True}
            send({"jsonrpc": "2.0", "id": mid, "result": result})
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
    state_dir = Path(args.state_dir or os.environ.get("AGENT_DISPATCH_STATE_DIR")
                     or os.path.expanduser("~/.local/state/agent-dispatch")).expanduser().resolve()
    config_path = str(Path(args.config).expanduser().resolve()) if args.config else None
    try:
        socket_path = ensure_daemon(state_dir, config_path)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"agent-dispatch daemon unavailable: {exc}\n")
        return 1
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        handle(socket_path, msg)
    try:
        resp = _send_daemon_request(socket_path, "__shutdown_if_idle", {}, 2.0)
        if resp.get("shutdown"):
            deadline = time.time() + 2.0
            while time.time() < deadline:
                if not socket_path.exists() or not _ping(socket_path, 0.2):
                    break
                time.sleep(0.03)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
