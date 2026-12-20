#!/usr/bin/env python3
"""Shared local scheduler daemon for agent-dispatch (per state directory).

MCP server processes are thin clients: they connect over a Unix domain socket so
tasks survive host/MCP restarts and any host can take over by task id.  The
daemon exits when idle and no live executor process remains.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

try:
    from .p3_scheduler import P3Scheduler as Scheduler
    from .scheduler import SchedulerConfig
except ImportError:  # run as a script
    from p3_scheduler import P3Scheduler as Scheduler
    from scheduler import SchedulerConfig


def daemon_socket_path(state_dir: str | Path) -> Path:
    state = Path(state_dir).expanduser().resolve()
    candidate = state / "daemon.sock"
    if len(str(candidate).encode("utf-8")) < 95:
        return candidate
    digest = hashlib.sha256(str(state).encode("utf-8")).hexdigest()[:16]
    return Path("/tmp") / f"agent-dispatch-{digest}.sock"


def _dispatch_action(scheduler: Scheduler, action: str, args: dict) -> object:
    if action == "dispatch":
        return scheduler.dispatch(args)
    if action == "wait":
        return scheduler.wait(str(args.get("task_id") or ""), float(args.get("timeout_sec") or 30))
    if action == "reply":
        return scheduler.reply(str(args.get("task_id") or ""), str(args.get("answer") or ""))
    if action == "get":
        return scheduler.get(str(args.get("task_id") or ""))
    if action == "cancel":
        return scheduler.cancel(str(args.get("task_id") or ""))
    raise ValueError(f"unknown action: {action}")


class DaemonServer:
    def __init__(self, state_dir: Path, config_path: str | None):
        self.state_dir = state_dir
        self.config_path = config_path
        state_dir.mkdir(parents=True, exist_ok=True)
        cfg = SchedulerConfig.load(state_dir, config_path)
        self.scheduler = Scheduler(cfg)
        self.socket_path = daemon_socket_path(state_dir)
        self.active_requests = 0
        self.active_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.last_activity = time.time()
        self.idle_timeout = float(os.environ.get("AGENT_DISPATCH_DAEMON_IDLE_SEC", "2.0"))
        self.server: socket.socket | None = None

    def _is_idle(self) -> bool:
        with self.active_lock:
            active = self.active_requests
        # active request currently checking is included
        return active <= 1 and not self.scheduler._rpcs

    def _handle_connection(self, conn: socket.socket) -> None:
        shutdown_after = False
        with self.active_lock:
            self.active_requests += 1
        try:
            conn.settimeout(330.0)
            data = b""
            while b"\n" not in data and len(data) < 2 * 1024 * 1024:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            if not data.strip():
                return
            req = json.loads(data.split(b"\n", 1)[0].decode("utf-8"))
            action = str(req.get("action") or "")
            args = req.get("args") if isinstance(req.get("args"), dict) else {}
            if action == "ping":
                resp: dict = {"ok": True, "pid": os.getpid()}
            elif action == "__shutdown_if_idle":
                idle = self._is_idle()
                resp = {"ok": True, "shutdown": idle}
                shutdown_after = idle
            else:
                try:
                    result = _dispatch_action(self.scheduler, action, args)
                    resp = {"ok": True, "result": result}
                except Exception as exc:  # noqa: BLE001
                    resp = {"ok": False, "error": str(exc)}
            conn.sendall(json.dumps(resp, ensure_ascii=False).encode("utf-8") + b"\n")
            if shutdown_after:
                self.stop_event.set()
        except Exception:
            pass
        finally:
            with self.active_lock:
                self.active_requests -= 1
            self.last_activity = time.time()
            try:
                conn.close()
            except Exception:
                pass

    def run(self) -> int:
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError:
                pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server = server
        server.bind(str(self.socket_path))
        try:
            os.chmod(self.socket_path, 0o600)
        except OSError:
            pass
        server.listen(64)
        server.settimeout(0.05)

        def _stop(_signum, _frame):
            self.stop_event.set()

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)

        try:
            while not self.stop_event.is_set():
                try:
                    conn, _ = server.accept()
                except socket.timeout:
                    conn = None
                except OSError:
                    if self.stop_event.is_set():
                        break
                    time.sleep(0.05)
                    conn = None
                if conn is not None:
                    threading.Thread(target=self._handle_connection, args=(conn,), daemon=True).start()
                with self.active_lock:
                    active = self.active_requests
                if active == 0 and not self.scheduler._rpcs and (
                        time.time() - self.last_activity > self.idle_timeout):
                    self.stop_event.set()
        finally:
            try:
                server.close()
            except Exception:
                pass
            try:
                if self.socket_path.exists():
                    self.socket_path.unlink()
            except Exception:
                pass
            self.scheduler._watch_stop.set()
        return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--state-dir", required=True)
    ap.add_argument("--config", default=None)
    args = ap.parse_args()
    config_path = str(Path(args.config).expanduser().resolve()) if args.config else None
    return DaemonServer(Path(args.state_dir).expanduser().resolve(), config_path).run()


if __name__ == "__main__":
    raise SystemExit(main())
