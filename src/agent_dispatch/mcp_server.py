#!/usr/bin/env python3
"""MCP stdio entry for the P2 agent-dispatch scheduler.

Exposes one tool `agent_dispatch` with actions: dispatch, wait, reply, get, cancel.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
try:
    from .daemon import config_fingerprint, daemon_socket_path
except ImportError:  # run as a script
    from daemon import config_fingerprint, daemon_socket_path

CONNECTION_ERRORS = (FileNotFoundError, ConnectionRefusedError, BrokenPipeError,
                     ConnectionResetError, TimeoutError)
PROCESS_CONTROLLER = f"mcp-{os.getpid()}-{secrets.token_hex(4)}"


class DaemonConfigMismatch(RuntimeError):
    """同一 state_dir 上已有 daemon 使用了不同的 --config。"""

TOOL_SPEC = {
    "name": "agent_dispatch",
    "description": (
        "Local agent dispatcher. A calls this once per task. Actions: "
        "dispatch (fields project, user_request, acceptance, task_type?, allowed_scope?, "
        "executor?, model?, provider?, provider_order?, start_provider?, thinking?, "
        "review_model?, review_models?); "
        "thinking sets the Pi reasoning level (off/minimal/low/medium/high/xhigh/max), default low "
        "(极简规则：平时发 low，疑难排查/复杂架构/高风险改动发 high); "
        "review_model/review_models optionally override B2 independent review models: review_model accepts a "
        "channel+model shorthand such as `op-kimi-k3.1-pro` or `same` to force the same model as B1; "
        "review_models is an ordered list of channel+model candidates (string shorthand or [provider, model]). "
        "Default review routing is opencode-go/kimi-k3.1-pro then workbuddy/minimax-m4; `[]` or `same` keeps "
        "the legacy same-model review. Invalid review_model/review_models formats are rejected, never ignored. "
        "model accepts exact ids, fixed shortcuts (configured) or dynamic family shortcuts "
        "flash/pro/hy which resolve to the newest stable exact model from the start channel's Pi catalog "
        "and lock that version for the whole task. Composing provider + model is supported: "
        "`wb-flash`, `wb/flash` or provider + model separately; the provider is the START point and "
        "failover continues in the allowed order. The separate provider field keeps the legacy "
        "lock-without-fallback semantics; use start_provider or provider_order for ordered failover. "
        "provider aliases default: wbg=workbuddy-global, wb=workbuddy, op=opencode-go, ds=deepseek; "
        "default order wbg wb op ds (ds is paid and requires explicit user approval per task/version). "
        "If the host has no clear user choice for model/provider/combination, ask the user first before dispatch. "
        "Omitting model or combination still works for legacy callers. "
        "wait (task_id, timeout_sec) wait for key events/completion/question/decision; "
        "reply (task_id, answer, takeover?, verify_command?) answer a Pi question or a blocked decision option; "
        "when paused on verification_failed/missing/unavailable, pass a corrected verify_command to re-run the "
        "isolated verification in place without cancelling the task; "
        "get (task_id) read status; cancel (task_id, takeover?) abort; "
        "takeover (task_id) switch the single controller for this task without restarting Pi. "
        "REQUIRED: as soon as dispatch returns a task_id, the caller MUST show that task_id "
        "explicitly in its very first user-visible output (progress update, question, or final brief) "
        "so the user can query or take over from another host. "
        "WAIT CONTRACT: wait returns timed_out, effective_timeout_sec and attention_required. "
        "Actual single wait duration = min(scheduler safety cap 720s, host safety cap); there is no "
        "scheduler dynamic wait tuning. When timed_out=true for a still active running/reviewing/"
        "switching/queued task, the result is a flat compact snapshot (compact=true): read top-level "
        "alive / phase / b1_wait_elapsed_sec / retreat / recommended_action / summary directly; "
        "otherwise the result is a full snapshot with supervisor{alive,phase,b1_wait_elapsed_sec,"
        "retreat,recommended_action,summary}. When supervisor.alive is true the task is still "
        "progressing; with compact=true do not call get while it is still progressing. Two cases where A stops waiting and retreats: "
        "(1) if the user explicitly said not to wait when dispatching (e.g. 不用等 / 派完先撤 / 后台跑), "
        "after dispatch returns task_id, show task_id to the user immediately and end the turn, skipping wait; "
        "(2) after a normal dispatch, wait by the safety cap (e.g. 720s); if wait times out with "
        "recommended_action=retreat (B1 continuously active over 12 minutes), keep task_id and a brief "
        "progress note, end waiting, and hand off to the user via Agent Island; if phase=reviewing "
        "(B2 independent review wrap-up), keep waiting for the final brief instead of retreating. "
        "Handle recommended_action=handle_attention or notify_user immediately. "
        "Optional controller identifies the calling host; defaults to a unique id per MCP process. "
        "Always returns JSON text."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["dispatch", "wait", "reply", "get", "cancel", "takeover"]},
            "task_id": {"type": "string"},
            "timeout_sec": {"type": "number"},
            "answer": {"type": "string"},
            "takeover": {"type": "boolean"},
            "controller": {"type": "string"},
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
            "start_provider": {"type": "string"},
            "thinking": {"type": "string",
                         "enum": ["off", "minimal", "low", "medium", "high", "xhigh", "max"],
                         "description": "Pi reasoning level; default low（极简规则：平时发 low，"
                                        "疑难排查/复杂架构/高风险改动发 high）."},
            "review_model": {"type": "string",
                             "description": "Optional single B2 review model override: channel+model shorthand "
                                            "like `op-kimi-k3.1-pro` or `opencode-go/kimi-k3.1-pro`, or `same` "
                                            "to force the same model as B1 development."},
            "review_models": {"type": "array",
                              "items": {"anyOf": [
                                  {"type": "string"},
                                  {"type": "array", "items": {"type": "string"},
                                   "minItems": 2, "maxItems": 2},
                              ]},
                              "description": "Optional ordered B2 review model candidates (default "
                                             "opencode-go/kimi-k3.1-pro then workbuddy/minimax-m4); "
                                             "[] forces same-model review as B1."},
        },
        "required": ["action"],
    },
}


def send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _check_socket_owner(socket_path: Path) -> None:
    """拒绝连接非本用户所有的 socket。"""
    st = os.stat(socket_path)
    if st.st_uid != os.getuid():
        raise PermissionError(f"拒绝连接到非本用户所有的调度器 socket: {socket_path} (uid={st.st_uid})")


def _send_daemon_request(socket_path: Path, action: str, arguments: dict, timeout: float) -> dict:
    _check_socket_owner(socket_path)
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
            # daemon 无响应就关闭连接：视为连接失败，交给上层重连
            raise ConnectionResetError("daemon closed connection without response")
        return json.loads(data.split(b"\n", 1)[0].decode("utf-8"))
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _ping_response(socket_path: Path, timeout: float = 0.5) -> dict | None:
    if not socket_path.exists():
        return None
    try:
        resp = _send_daemon_request(socket_path, "ping", {}, timeout)
        return resp if isinstance(resp, dict) else None
    except Exception:
        return None


def _ping(socket_path: Path, timeout: float = 0.5) -> bool:
    resp = _ping_response(socket_path, timeout)
    return bool(resp and resp.get("ok"))


def _fingerprint_status(socket_path: Path, config_path: str | None) -> str:
    """返回 ok / replace / stale；配置不一致且有活跃宿主或任务时直接抛错。"""
    expected = config_fingerprint(config_path)
    resp = _ping_response(socket_path)
    if not resp or not resp.get("ok"):
        return "stale"
    actual = resp.get("config_fingerprint")
    if actual is None:
        # 旧版 daemon 没有指纹：拒绝在未知配置上复用
        raise DaemonConfigMismatch(
            f"已有共享调度器缺少配置指纹，无法确认配置一致；请重启调度器后重试 (socket={socket_path})")
    if actual == expected:
        return "ok"
    hosts = int(resp.get("active_hosts") or 0)
    live_tasks = int(resp.get("live_tasks") or 0)
    if hosts == 0 and live_tasks == 0:
        # 无任何活跃宿主且无活动执行器：可安全替换空闲 daemon，绝不静默复用旧配置
        return "replace"
    raise DaemonConfigMismatch(
        f"同一 state_dir 已有调度器使用了不同配置：已有指纹 {actual}，当前 {expected}；"
        "请为不同 --config 使用不同 state_dir，或先关闭旧调度器（不静默复用旧 daemon 配置）")


def _ensure_fingerprint(socket_path: Path, config_path: str | None) -> None:
    status = _fingerprint_status(socket_path, config_path)
    if status != "ok":
        raise DaemonConfigMismatch(
            f"共享调度器配置指纹校验未通过（state={status}, socket={socket_path}），拒绝静默复用旧 daemon 配置")


def _start_daemon(state_dir: Path, config_path: str | None, socket_path: Path) -> None:
    if socket_path.exists() or socket_path.is_symlink():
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
            return
        time.sleep(0.05)
    raise RuntimeError(f"调度器进程启动超时，详见 {state_dir / 'daemon.log'}")


def ensure_daemon(state_dir: Path, config_path: str | None) -> Path:
    state_dir = state_dir.expanduser().resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    socket_path = daemon_socket_path(state_dir)
    lock_path = state_dir / "daemon.start.lock"
    for _ in range(3):
        status = _fingerprint_status(socket_path, config_path)
        if status == "ok":
            return socket_path
        if status == "replace":
            # 旧 daemon 空闲且无活跃宿主：请求其退出并等 socket 消失（不持 start.lock，
            # 旧 daemon 退出清理需要拿 start.lock 比对 inode 后 unlink）
            try:
                _send_daemon_request(socket_path, "__shutdown_if_idle", {}, 2.0)
            except Exception:
                pass
            deadline = time.time() + 6.0
            while time.time() < deadline and socket_path.exists():
                time.sleep(0.05)
            continue
        with open(lock_path, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                status2 = _fingerprint_status(socket_path, config_path)
                if status2 == "ok":
                    return socket_path
                if status2 == "stale":
                    _start_daemon(state_dir, config_path, socket_path)
                    if _fingerprint_status(socket_path, config_path) != "ok":
                        raise DaemonConfigMismatch(
                            f"同一 state_dir 已有调度器使用了不同配置（socket={socket_path}），"
                            "拒绝静默复用旧 daemon 配置")
                    return socket_path
                # status2 == "replace"：释放锁后由外层循环安全替换旧 daemon
            finally:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
    raise DaemonConfigMismatch(
        f"同一 state_dir 的共享调度器配置不一致且无法安全替换（已重试） (socket={socket_path})")


def _register_host(socket_path: Path) -> str | None:
    host_id = f"{os.getpid()}-{time.time_ns()}"
    try:
        resp = _send_daemon_request(socket_path, "__register_host",
                                    {"host_id": host_id, "pid": os.getpid()}, 2.0)
        return host_id if resp.get("ok") else None
    except Exception:
        return None


def _unregister_host(socket_path: Path, host_id: str | None) -> None:
    if not host_id:
        return
    try:
        _send_daemon_request(socket_path, "__unregister_host", {"host_id": host_id}, 2.0)
    except Exception:
        pass


def _max_wait_sec() -> float:
    """与 scheduler.max_wait_sec 保持一致（兼容旧 daemon 时也不低于默认上限）。"""
    raw = os.environ.get("AGENT_DISPATCH_MAX_WAIT_SEC")
    if raw not in (None, ""):
        try:
            value = float(raw)
            if value > 0:
                return max(0.1, value)
        except (TypeError, ValueError):
            pass
    return 720.0


def _timeout_for(action: str, args: dict) -> float:
    if action == "wait":
        requested = float(args.get("timeout_sec") or 30)
        # daemon 会按 max_wait_sec 截到上限；socket 留足 effective + 30s 余量
        effective = max(0.1, min(requested, _max_wait_sec()))
        return max(30.0, effective + 30.0)
    # dispatch/reply/get/cancel/takeover 可能包含阻塞步骤（preflight/审查/停止执行器），留足余量
    return max(330.0, _max_wait_sec() + 60.0)


def _daemon_call(state_dir: Path, config_path: str | None, args: dict) -> dict:
    """向共享 daemon 发请求；连接失败（含空闲退出的 daemon）自动拉起并重试一次。"""
    action = str(args.get("action") or "")
    timeout = _timeout_for(action, args)
    socket_path = ensure_daemon(state_dir, config_path)
    try:
        resp = _send_daemon_request(socket_path, action, args, timeout)
    except CONNECTION_ERRORS:
        socket_path = ensure_daemon(state_dir, config_path)
        try:
            resp = _send_daemon_request(socket_path, action, args, timeout)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(str(exc)) from exc
    if not resp.get("ok"):
        raise RuntimeError(str(resp.get("error") or "daemon error"))
    return resp.get("result")


def _state_and_config(scheduler) -> tuple[Path, str | None]:
    state_dir = Path(os.environ.get("AGENT_DISPATCH_STATE_DIR") or os.path.expanduser(
        "~/.local/state/agent-dispatch")).expanduser().resolve()
    config_path = None
    if scheduler is not None and getattr(scheduler, "cfg", None) is not None:
        state_dir = Path(scheduler.cfg.state_dir).resolve()
        config_path = getattr(scheduler.cfg, "config_path", None)
    return state_dir, config_path


def call(scheduler, args: dict) -> dict:
    """Proxy one action to the shared daemon (scheduler arg kept for backward compatibility)."""
    state_dir, config_path = _state_and_config(scheduler)
    try:
        result = _daemon_call(state_dir, config_path, args)
    except Exception as exc:  # noqa: BLE001
        return {"content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                "isError": True}
    is_error = isinstance(result, dict) and bool(result.get("rejected"))
    return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
            "isError": is_error}


def handle(socket_path: Path, msg: dict, state_dir: Path | None = None,
           config_path: str | None = None, default_controller: str | None = None) -> None:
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
            arguments = dict(params.get("arguments") or {})
            if not arguments.get("controller"):
                arguments["controller"] = default_controller or PROCESS_CONTROLLER
            try:
                target_state = state_dir
                if target_state is None:
                    target_state = Path(os.environ.get("AGENT_DISPATCH_STATE_DIR") or os.path.expanduser(
                        "~/.local/state/agent-dispatch")).expanduser().resolve()
                result_value = _daemon_call(target_state, config_path, arguments)
                is_error = isinstance(result_value, dict) and bool(result_value.get("rejected"))
                result = {"content": [{"type": "text", "text": json.dumps(
                    result_value, ensure_ascii=False)}], "isError": is_error}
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
    ap.add_argument("--controller", default=None)
    args = ap.parse_args()
    default_controller = args.controller or PROCESS_CONTROLLER
    state_dir = Path(args.state_dir or os.environ.get("AGENT_DISPATCH_STATE_DIR")
                     or os.path.expanduser("~/.local/state/agent-dispatch")).expanduser().resolve()
    config_path = str(Path(args.config).expanduser().resolve()) if args.config else None
    try:
        socket_path = ensure_daemon(state_dir, config_path)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"agent-dispatch daemon unavailable: {exc}\n")
        return 1
    host_id = _register_host(socket_path)
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            handle(socket_path, msg, state_dir=state_dir, config_path=config_path,
                   default_controller=default_controller)
    finally:
        # 仅注销宿主存在标记；单个 MCP 宿主退出不得关闭共享 daemon
        # （daemon 由空闲超时自行退出，__shutdown_if_idle 仅作显式运维/替换用）。
        _unregister_host(socket_path, host_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
