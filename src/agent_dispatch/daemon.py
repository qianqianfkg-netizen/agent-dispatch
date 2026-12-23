#!/usr/bin/env python3
"""Shared local scheduler daemon for agent-dispatch (per state directory).

MCP server processes are thin clients: they connect over a Unix domain socket so
tasks survive host/MCP restarts and any host can take over by task id.  The
daemon exits when idle (default 300s) and no live executor process remains.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import secrets
import signal
import socket
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

try:
    from .p3_scheduler import P3Scheduler as Scheduler
    from .scheduler import SchedulerConfig
except ImportError:  # run as a script
    from p3_scheduler import P3Scheduler as Scheduler
    from scheduler import SchedulerConfig

DEFAULT_IDLE_SEC = "300.0"
PRIVATE_TMP_ROOT = Path("/tmp")


def _private_tmp_dir(uid: int | None = None) -> Path:
    """用户私有的 0o700 子目录（长 socket 路径回退用），创建并校验属主与权限。"""
    uid = os.getuid() if uid is None else uid
    target = PRIVATE_TMP_ROOT / f"agent-dispatch-{uid}"
    if not target.exists():
        try:
            os.mkdir(target, 0o700)
        except FileExistsError:
            pass
    st = os.lstat(target)
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"调度器 socket 目录不是目录: {target}")
    if hasattr(os, "geteuid") and st.st_uid != uid:
        raise RuntimeError(f"调度器 socket 目录属主不安全: {target} (uid={st.st_uid})")
    if st.st_mode & 0o077:
        os.chmod(target, 0o700)
        st = os.lstat(target)
    if st.st_mode & 0o077:
        raise RuntimeError(f"调度器 socket 目录权限不安全: {target} (mode={oct(st.st_mode & 0o777)})")
    return target


def daemon_socket_path(state_dir: str | Path) -> Path:
    """共享 daemon socket 路径。

    优先 state_dir/daemon.sock；若路径接近 AF_UNIX 长度上限（95 字节），
    回退到 state_dir 内的短名（.d/s），既不超出长度也仍属该 state_dir；
    仅当 state_dir 本身过长时才使用用户私有 /tmp 目录；若宿主禁止写 /tmp（嵌套沙箱），
    退回 state_dir 内短名（更长的绝对路径由 bind/connect 的相对路径处理）。
    """
    state = Path(state_dir).expanduser().resolve()
    candidate = state / "daemon.sock"
    if len(str(candidate).encode("utf-8")) < 95:
        return candidate
    short = state / ".d" / "s"
    if len(str(short).encode("utf-8")) < 95:
        return short
    # 极长 state_dir：优先 /tmp 私有目录；若宿主禁止写 /tmp（嵌套沙箱），
    # 退回 state_dir 内的短名（若仍超过长上限，由 bind/connect 用 chdir+相对名绕过）。
    try:
        digest = hashlib.sha256(str(state).encode("utf-8")).hexdigest()[:16]
        return _private_tmp_dir() / f"daemon-{digest}.sock"
    except OSError:
        return short


AF_UNIX_PATH_MAX = 103
_CHDIR_LOCK = threading.Lock()


def unix_bind(server: "socket.socket", socket_path: Path) -> None:
    """绑定 AF_UNIX socket；绝对路径过长时改用 chdir + 相对名绕过 OS 长度上限。"""
    raw = str(socket_path)
    if len(raw.encode("utf-8")) <= AF_UNIX_PATH_MAX:
        server.bind(raw)
        return
    parent = str(Path(socket_path).parent)
    name = Path(socket_path).name
    with _CHDIR_LOCK:
        prev = os.getcwd()
        os.chdir(parent)
        try:
            server.bind(name)
        finally:
            os.chdir(prev)


def unix_connect(sock: "socket.socket", socket_path: Path) -> None:
    """连接 AF_UNIX socket；绝对路径过长时改用 chdir + 相对名。"""
    raw = str(socket_path)
    if len(raw.encode("utf-8")) <= AF_UNIX_PATH_MAX:
        sock.connect(raw)
        return
    parent = str(Path(socket_path).parent)
    name = Path(socket_path).name
    with _CHDIR_LOCK:
        prev = os.getcwd()
        os.chdir(parent)
        try:
            sock.connect(name)
        finally:
            os.chdir(prev)


def config_fingerprint(config_path: str | None) -> str:
    """规范化配置指纹：配置绝对路径 + 内容 SHA-256；未传配置时为 "default"。"""
    if not config_path:
        return "default"
    resolved = Path(config_path).expanduser().resolve()
    try:
        content = resolved.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"无法读取配置文件 {resolved}: {exc}") from exc
    digest = hashlib.sha256(content).hexdigest()
    return f"{digest}:{resolved}"


def _dispatch_action(scheduler: Scheduler, action: str, args: dict) -> object:
    controller = args.get("controller")
    if action == "dispatch":
        return scheduler.dispatch(args)
    if action == "wait":
        return scheduler.wait(str(args.get("task_id") or ""), float(args.get("timeout_sec") or 30))
    if action == "reply":
        verify_command = args.get("verify_command")
        if verify_command is not None and not isinstance(verify_command, str):
            raise ValueError("verify_command 必须是字符串")
        return scheduler.reply(str(args.get("task_id") or ""), str(args.get("answer") or ""),
                               controller=controller, takeover=bool(args.get("takeover")),
                               verify_command=verify_command)
    if action == "get":
        return scheduler.get(str(args.get("task_id") or ""))
    if action == "cancel":
        return scheduler.cancel(str(args.get("task_id") or ""),
                                controller=controller, takeover=bool(args.get("takeover")))
    if action == "takeover":
        return scheduler.takeover(str(args.get("task_id") or ""), controller=controller)
    raise ValueError(f"unknown action: {action}")


class DaemonServer:
    def __init__(self, state_dir: Path, config_path: str | None):
        self.state_dir = state_dir
        self.config_path = config_path
        self.fingerprint = config_fingerprint(config_path)
        state_dir.mkdir(parents=True, exist_ok=True)
        cfg = SchedulerConfig.load(state_dir, config_path)
        self.scheduler = Scheduler(cfg)
        self.socket_path = daemon_socket_path(state_dir)
        self.socket_identity: tuple[int, int] | None = None
        self.active_requests = 0
        self.active_lock = threading.Lock()
        self.hosts: dict[str, dict[str, Any]] = {}
        self.stop_event = threading.Event()
        self.last_activity = time.time()
        self.idle_timeout = float(os.environ.get("AGENT_DISPATCH_DAEMON_IDLE_SEC", DEFAULT_IDLE_SEC))
        self.server: socket.socket | None = None

    def _has_live_rpc(self) -> bool:
        try:
            with self.scheduler._registry_lock:
                return bool(self.scheduler._rpcs
                            or self.scheduler._in_flight
                            or self.scheduler._drive_workers)
        except Exception:
            return bool(self.scheduler._rpcs)

    def _prune_hosts_locked(self) -> int:
        for host_id, info in list(self.hosts.items()):
            pid = info.get("pid")
            if isinstance(pid, int) and pid > 0:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    self.hosts.pop(host_id, None)
                    continue
                except PermissionError:
                    pass
                except Exception:
                    pass
            if time.time() - float(info.get("at") or 0) > 3600:
                self.hosts.pop(host_id, None)
        return len(self.hosts)

    def _active_hosts(self) -> int:
        with self.active_lock:
            return self._prune_hosts_locked()

    def _is_idle(self) -> bool:
        with self.active_lock:
            active = self.active_requests
        # active request currently checking is included
        return active <= 1 and not self._has_live_rpc()

    def _shutdown_if_idle(self) -> bool:
        """检查与设置 stop_event 在同一把锁内原子完成，避免刚受理的连接被截断。

        存在活跃宿主客户端时安全拒绝：只有空闲且无其他 MCP 宿主在用才关闭。
        """
        with self.active_lock:
            hosts = self._prune_hosts_locked()
            idle = self.active_requests <= 1 and not self._has_live_rpc() and hosts == 0
            if idle:
                self.stop_event.set()
            return idle

    def _connection_timeout(self) -> float:
        raw = os.environ.get("AGENT_DISPATCH_MAX_WAIT_SEC")
        limit = 300.0
        if raw not in (None, ""):
            try:
                value = float(raw)
                if value > 0:
                    limit = max(0.1, value)
            except (TypeError, ValueError):
                pass
        return max(330.0, limit + 60.0)

    def _handle_connection(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(self._connection_timeout())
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
            args = dict(req.get("args") or {}) if isinstance(req.get("args"), dict) else {}
            if action in ("dispatch", "reply", "cancel", "takeover") and not args.get("controller"):
                args["controller"] = f"conn-{os.getpid()}-{secrets.token_hex(4)}"
            if action == "ping":
                with self.active_lock:
                    host_count = self._prune_hosts_locked()
                resp: dict = {
                    "ok": True, "pid": os.getpid(), "config_fingerprint": self.fingerprint,
                    "active_hosts": host_count, "live_tasks": len(self.scheduler._rpcs),
                }
            elif action == "__register_host":
                host_id = str(args.get("host_id") or "")
                pid = args.get("pid") if isinstance(args.get("pid"), int) else None
                if host_id:
                    with self.active_lock:
                        self.hosts[host_id] = {"pid": pid, "at": time.time()}
                resp = {"ok": True, "host_id": host_id}
            elif action == "__unregister_host":
                host_id = str(args.get("host_id") or "")
                with self.active_lock:
                    self.hosts.pop(host_id, None)
                resp = {"ok": True}
            elif action == "__shutdown_if_idle":
                idle = self._shutdown_if_idle()
                resp = {"ok": True, "shutdown": idle}
            else:
                try:
                    result = _dispatch_action(self.scheduler, action, args)
                    resp = {"ok": True, "result": result}
                except Exception as exc:  # noqa: BLE001
                    resp = {"ok": False, "error": str(exc)}
            try:
                conn.sendall(json.dumps(resp, ensure_ascii=False).encode("utf-8") + b"\n")
            except OSError:
                pass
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

    def _socket_still_ours(self) -> bool:
        if self.socket_identity is None:
            return False
        try:
            st = os.lstat(self.socket_path)
        except OSError:
            return False
        return (st.st_dev, st.st_ino) == self.socket_identity

    def _unlink_own_socket(self) -> None:
        """仅删除自己绑定的 socket（持 start.lock 并比对 inode），绝不误删新 daemon 的 socket。"""
        lock_path = self.state_dir / "daemon.start.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as lock_file:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            except Exception:
                pass
            try:
                if self._socket_still_ours():
                    try:
                        self.socket_path.unlink()
                    except OSError:
                        pass
            finally:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass

    def _stop_inflight_executors(self, wait_sec: float = 3.0) -> None:
        """等待在途短请求收尾，并受控停止仍存活的 Pi 子进程、释放写入锁，不留孤儿。"""
        deadline = time.time() + max(0.0, wait_sec)
        while time.time() < deadline:
            with self.active_lock:
                active = self.active_requests
            if active <= 0:
                break
            time.sleep(0.05)
        try:
            rpcs = list(self.scheduler._rpcs.items())
        except Exception:
            rpcs = []
        for task_id, rpc in rpcs:
            try:
                try:
                    rpc.send({"id": "abort", "type": "abort"})
                except Exception:
                    pass
                try:
                    rpc.close(timeout=1.0)
                except Exception:
                    pass
                try:
                    task = self.scheduler._active_tasks.get(task_id) or self.scheduler._load_disk(task_id)
                    if task is not None:
                        self.scheduler._release_write_lock(task)
                        if task.get("status") not in ("completed", "failed", "cancelled"):
                            task["status"] = "failed"
                            task["current_step"] = "failed"
                            task["error"] = "共享调度器退出，执行器已受控停止"
                            task.pop("executor_pid", None)
                            self.scheduler._save(task)
                except Exception:
                    pass
            finally:
                try:
                    self.scheduler._rpcs.pop(task_id, None)
                except Exception:
                    pass
        # 兜底：清理仍持有 executor_pid 的活跃任务，避免僵尸 pid 永久占锁
        try:
            for task_id, task in list(self.scheduler._active_tasks.items()):
                pid = task.get("executor_pid")
                if pid and self.scheduler._pid_alive(pid):
                    self.scheduler._stop_external_executor(task)
                    if self.scheduler._release_write_lock(task):
                        if task.get("status") not in ("completed", "failed", "cancelled"):
                            task["status"] = "failed"
                            task["current_step"] = "failed"
                            task["error"] = "共享调度器退出，执行器已受控停止"
                            self.scheduler._save(task)
        except Exception:
            pass

    def _bind_socket(self, server: socket.socket) -> None:
        old_umask = os.umask(0o077)
        try:
            self.socket_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.socket_path.parent, 0o700)
            except OSError:
                pass
            if self.socket_path.exists() or self.socket_path.is_symlink():
                try:
                    self.socket_path.unlink()
                except OSError:
                    pass
            unix_bind(server, self.socket_path)
        finally:
            os.umask(old_umask)
        try:
            os.chmod(self.socket_path, 0o600)
        except OSError:
            pass
        st = os.lstat(self.socket_path)
        self.socket_identity = (st.st_dev, st.st_ino)

    def run(self) -> int:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server = server
        self._bind_socket(server)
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
                    # 启动子线程前先登记活跃计数，避免 __shutdown_if_idle 截断刚受理的连接
                    with self.active_lock:
                        self.active_requests += 1
                    threading.Thread(target=self._handle_connection, args=(conn,), daemon=True).start()
                with self.active_lock:
                    active = self.active_requests
                if active == 0 and not self._has_live_rpc() and (
                        time.time() - self.last_activity > self.idle_timeout):
                    with self.active_lock:
                        if self.active_requests == 0 and not self._has_live_rpc():
                            self.stop_event.set()
        finally:
            try:
                server.close()
            except Exception:
                pass
            self._stop_inflight_executors()
            try:
                self.scheduler._watch_stop.set()
            except Exception:
                pass
            self._unlink_own_socket()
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
