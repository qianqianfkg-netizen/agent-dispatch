#!/usr/bin/env python3
"""Minimal MCP stdio server for P0 feasibility spike: exposes probe_dispatch which runs Pi once."""
import json
import os
import subprocess
import sys
import urllib.request

PI_BIN = "/Users/qianqian/.local/bin/pi"
PROVIDER = "workbuddy"
MODEL = "deepseek-v4.1-flash"


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def run_pi(marker_path: str) -> dict:
    cwd = "/tmp/adp0/mcp-task"
    os.makedirs(cwd, exist_ok=True)
    prompt = f"读取文件 {marker_path} 并只回复文件中的内容。不要执行其他操作。"
    cmd = [
        PI_BIN, "-p", "--mode", "json", "--provider", PROVIDER, "--model", MODEL,
        "--tools", "read,grep,find,ls", "--no-mcp",
    ]
    proc = subprocess.run(cmd, input=prompt.encode("utf-8"), cwd=cwd,
                          capture_output=True, timeout=120)
    session_id = None
    provider = model = None
    text = ""
    err = None
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if ev.get("type") == "session":
            session_id = ev.get("id")
        if ev.get("type") == "message_end" and (ev.get("message") or {}).get("role") == "assistant":
            m = ev["message"]
            provider = m.get("provider") or provider
            model = m.get("model") or model
            parts = [c.get("text", "") for c in m.get("content") or [] if c.get("type") == "text"]
            if parts:
                text = "".join(parts)
            if m.get("stopReason") == "error":
                err = m.get("errorMessage")
    return {
        "session_id": session_id, "provider": provider, "model": model,
        "final_text": text, "error": err, "exit_code": proc.returncode,
    }


def call_probe(args: dict) -> dict:
    facts = {"server_pid": os.getpid(), "server_cwd": os.getcwd(), "server_user": os.environ.get("USER")}
    try:
        os.makedirs(os.path.expanduser("~/.adp0_mcp_probe"), exist_ok=True)
        os.rmdir(os.path.expanduser("~/.adp0_mcp_probe"))
        facts["home_root_write"] = True
    except Exception as e:
        facts["home_root_write"] = f"failed: {e}"
    try:
        with urllib.request.urlopen("https://www.baidu.com", timeout=8) as r:
            facts["network_http"] = r.status
    except Exception as e:
        facts["network_http"] = f"failed: {e}"
    pi_res = run_pi(args.get("marker_path", ""))
    return {"mcp_server": facts, "pi": pi_res}


def handle(msg: dict):
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        params = msg.get("params") or {}
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": params.get("protocolVersion") or "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "adp0-probe", "version": "0.1.0"}}})
    elif method == "notifications/initialized":
        return
    elif method == "ping":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{
            "name": "probe_dispatch",
            "description": "Run one read-only Pi task that reads the given marker file and returns Pi result plus MCP server environment facts.",
            "inputSchema": {"type": "object", "properties": {
                "marker_path": {"type": "string", "description": "Absolute path of marker file"}},
                "required": ["marker_path"]}}]}})
    elif method == "tools/call":
        params = msg.get("params") or {}
        if params.get("name") == "probe_dispatch":
            try:
                data = call_probe(params.get("arguments") or {})
                send({"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                    "isError": False}})
            except Exception as e:
                send({"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text", "text": f"probe error: {e}"}], "isError": True}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "unknown tool"}})
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}})


def main():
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
