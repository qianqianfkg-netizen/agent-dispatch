#!/usr/bin/env python3
"""P0 connectivity probe: drive Pi over RPC to verify write/resume, question/reply, cancel."""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

PI_BIN = "/Users/qianqian/.local/bin/pi"


class Rpc:
    def __init__(self, args: list[str], cwd: str):
        self.proc = subprocess.Popen(
            args,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.records: list[dict] = []
        self.stderr_lines: list[str] = []
        self.cond = threading.Condition()
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        while True:
            raw = self.proc.stdout.readline()
            if not raw:
                break
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                obj = {"type": "_non_json", "raw": raw.decode("utf-8", "replace")[:500]}
            with self.cond:
                self.records.append(obj)
                self.cond.notify_all()

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for raw in self.proc.stderr:
            self.stderr_lines.append(raw.decode("utf-8", "replace").rstrip())

    def send(self, obj: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")
        self.proc.stdin.flush()

    def wait(self, pred, start: int = 0, timeout: float = 120.0):
        deadline = time.time() + timeout
        i = start
        with self.cond:
            while True:
                while i < len(self.records):
                    rec = self.records[i]
                    i += 1
                    if pred(rec):
                        return i - 1, rec
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise TimeoutError(f"timeout waiting; last records={self.records[-3:]}")
                self.cond.wait(timeout=min(remaining, 1.0))

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()
        time.sleep(0.2)


def pi_args(provider: str, model: str, session_dir: str, tools: str, session_id: str | None = None):
    args = [PI_BIN, "--mode", "rpc", "--provider", provider, "--model", model,
            "--session-dir", session_dir, "--tools", tools, "--no-mcp"]
    if session_id:
        args.extend(["--session", session_id])
    return args


def final_assistant(records: list[dict], start: int):
    text = ""
    provider = model = None
    error = None
    for rec in records[start:]:
        if rec.get("type") == "message_end":
            msg = rec.get("message") or {}
            if msg.get("role") == "assistant":
                provider = msg.get("provider") or provider
                model = msg.get("model") or model
                parts = [c.get("text", "") for c in msg.get("content") or [] if c.get("type") == "text"]
                if parts:
                    text = "".join(parts)
                if msg.get("stopReason") == "error":
                    error = msg.get("errorMessage") or "assistant error"
    return text, provider, model, error


def get_state(rpc: Rpc, start: int) -> dict:
    rpc.send({"id": "state", "type": "get_state"})
    _, rec = rpc.wait(lambda r: r.get("type") == "response" and r.get("id") == "state", start, 15)
    return (rec.get("data") or {})


def run_write_resume(workdir: str, session_dir: str, task_id: str, provider: str, model: str) -> dict:
    nonce = "P0WRITE-" + secrets.token_hex(4)
    target = Path(workdir) / "write-target.txt"
    if target.exists():
        target.unlink()
    before = sorted(p.name for p in Path(workdir).iterdir())
    rpc = Rpc(pi_args(provider, model, session_dir, "read,write"), workdir)
    try:
        rpc.send({"id": "p1", "type": "prompt", "message":
            f"任务ID: {task_id}。请只在当前目录用 write 工具写入文件 write-target.txt，内容恰好为一行：{nonce} 。"
            f"不要创建或修改任何其他文件。完成后只回复 DONE:{nonce}"})
        rpc.wait(lambda r: r.get("type") == "response" and r.get("id") == "p1", 0, 15)
        i0 = len(rpc.records)
        _, settled = rpc.wait(lambda r: r.get("type") == "agent_settled", i0, 180)
        text, prov, mod, err = final_assistant(rpc.records, i0)
        state = get_state(rpc, len(rpc.records))
        session_id = state.get("sessionId") or state.get("session_id")
        session_file = state.get("sessionFile") or state.get("session_file")
        if not Path(target).exists():
            # some models reply without tool use
            pass
        write_ok = target.exists() and target.read_text(encoding="utf-8").strip() == nonce
    finally:
        rpc.close()
    after = sorted(p.name for p in Path(workdir).iterdir())
    new_files = sorted(set(after) - set(before))

    # resume in the same session
    rpc2 = Rpc(pi_args(provider, model, session_dir, "read", session_id), workdir)
    try:
        rpc2.send({"id": "p2", "type": "prompt", "message":
            f"任务ID: {task_id}。请读取当前目录的 write-target.txt，并只回复文件内容（不要多余文字）。"})
        rpc2.wait(lambda r: r.get("type") == "response" and r.get("id") == "p2", 0, 15)
        i1 = len(rpc2.records)
        _, settled2 = rpc2.wait(lambda r: r.get("type") == "agent_settled", i1, 180)
        text2, prov2, mod2, err2 = final_assistant(rpc2.records, i1)
        state2 = get_state(rpc2, len(rpc2.records))
    finally:
        rpc2.close()
    resume_ok = nonce in (text2 or "") and (state2.get("sessionId") or state2.get("session_id")) == session_id
    return {
        "write": {
            "ok": bool(write_ok), "nonce": nonce, "new_files": new_files,
            "session_id": session_id, "session_file": session_file,
            "provider": prov, "model": mod, "final_text": text, "error": err,
            "settled_aborted": settled.get("aborted"),
        },
        "resume": {
            "ok": bool(resume_ok), "session_id": state2.get("sessionId") or state2.get("session_id"),
            "provider": prov2, "model": mod2, "final_text": text2, "error": err2,
            "settled_aborted": settled2.get("aborted"),
        },
    }


def run_question(workdir: str, session_dir: str, task_id: str, provider: str, model: str) -> dict:
    rpc = Rpc(pi_args(provider, model, session_dir, "read,ask_user_question"), workdir)
    requests = []
    responses = []
    try:
        rpc.send({"id": "q1", "type": "prompt", "message":
            f"任务ID: {task_id}。请调用 ask_user_question 工具问用户一个问题："
            f"question=\"请选择 {task_id} 的演练选项？\"，header=\"演练选择\"，"
            f"options=[{{\"label\":\"Alpha\",\"description\":\"选择 Alpha\"}},{{\"label\":\"Beta\",\"description\":\"选择 Beta\"}}]。"
            f"拿到用户回答后，只回复 \"QREPLY:{task_id}:<用户选择的选项标签>\"。不要调用其他工具。"})
        rpc.wait(lambda r: r.get("type") == "response" and r.get("id") == "q1", 0, 15)
        i0 = len(rpc.records)
        answered = False
        deadline = time.time() + 180
        while time.time() < deadline:
            idx, rec = rpc.wait(lambda r: r.get("type") in ("extension_ui_request", "agent_settled"), i0, 120)
            i0 = idx + 1
            if rec.get("type") == "extension_ui_request":
                req = {k: rec.get(k) for k in ("id", "method", "title", "message", "options")}
                requests.append(req)
                method = rec.get("method")
                rid = rec.get("id")
                if method == "select":
                    reply = {"type": "extension_ui_response", "id": rid, "value": "Beta"}
                elif method == "input":
                    reply = {"type": "extension_ui_response", "id": rid, "value": "Beta"}
                elif method == "confirm":
                    reply = {"type": "extension_ui_response", "id": rid, "confirmed": True}
                else:
                    reply = {"type": "extension_ui_response", "id": rid, "value": "Beta"}
                rpc.send(reply)
                responses.append({"id": rid, "sent": reply})
                answered = True
            else:
                break
        text, prov, mod, err = final_assistant(rpc.records, 0)
        state = get_state(rpc, len(rpc.records))
    finally:
        rpc.close()
    ok = answered and f"QREPLY:{task_id}:Beta" in (text or "")
    return {
        "ok": bool(ok), "requests": requests, "responses": responses,
        "session_id": state.get("sessionId") or state.get("session_id"),
        "provider": prov, "model": mod, "final_text": text, "error": err,
    }


def run_cancel(workdir: str, session_dir: str, task_id: str, provider: str, model: str) -> dict:
    target = Path(workdir) / "cancel-target.txt"
    if target.exists():
        target.unlink()
    rpc = Rpc(pi_args(provider, model, session_dir, "read,bash,write"), workdir)
    try:
        rpc.send({"id": "c1", "type": "prompt", "message":
            f"任务ID: {task_id}。请只运行这一条 bash 命令，等它结束后回复 \"CANCELTEST-DONE:{task_id}\"："
            f"sleep 10; echo after > cancel-target.txt 。不要做其他操作。"})
        rpc.wait(lambda r: r.get("type") == "response" and r.get("id") == "c1", 0, 15)
        i0 = len(rpc.records)
        _, start = rpc.wait(
            lambda r: r.get("type") == "tool_execution_start" and r.get("toolName") == "bash", i0, 120)
        rpc.send({"id": "abort1", "type": "abort"})
        aborted_settled = None
        deadline = time.time() + 60
        idx = i0
        while time.time() < deadline:
            idx, rec = rpc.wait(lambda r: r.get("type") in ("agent_settled", "response"), idx, 30)
            idx += 1
            if rec.get("type") == "agent_settled":
                aborted_settled = rec.get("aborted")
                break
        state = get_state(rpc, len(rpc.records))
        starts = [r for r in rpc.records if r.get("type") == "tool_execution_start"]
        ends = [r for r in rpc.records if r.get("type") == "tool_execution_end"]
    finally:
        rpc.close()
    time.sleep(12)
    return {
        "ok": bool(aborted_settled is True and not target.exists()),
        "tool_started": bool(start), "tool_name": start.get("toolName"),
        "aborted_settled": aborted_settled, "target_exists_after_wait": target.exists(),
        "tool_execution_starts": len(starts), "tool_execution_ends": len(ends),
        "session_id": state.get("sessionId") or state.get("session_id"),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("suite")
    ap.add_argument("--chain", required=True)
    ap.add_argument("--dir", required=True)
    ap.add_argument("--session-dir", required=True)
    ap.add_argument("--task-id", required=True)
    ap.add_argument("--provider", required=True)
    ap.add_argument("--model", required=True)
    a = ap.parse_args()
    os.makedirs(a.dir, exist_ok=True)
    os.makedirs(a.session_dir, exist_ok=True)
    started = time.time()
    result = {"chain": a.chain, "task_id": a.task_id, "provider": a.provider, "model": a.model}
    result["write_resume"] = run_write_resume(a.dir, a.session_dir, a.task_id, a.provider, a.model)
    result["question"] = run_question(a.dir, a.session_dir, a.task_id, a.provider, a.model)
    result["cancel"] = run_cancel(a.dir, a.session_dir, a.task_id, a.provider, a.model)
    result["elapsed_sec"] = round(time.time() - started, 1)
    out = Path(a.dir) / "p0-result.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {
        "chain": a.chain,
        "write_ok": result["write_resume"]["write"]["ok"],
        "resume_ok": result["write_resume"]["resume"]["ok"],
        "question_ok": result["question"]["ok"],
        "cancel_ok": result["cancel"]["ok"],
        "session_ids": {
            "write": result["write_resume"]["write"]["session_id"],
            "question": result["question"]["session_id"],
            "cancel": result["cancel"]["session_id"],
        },
        "model_ok": result["write_resume"]["write"]["provider"] == a.provider
        and result["write_resume"]["write"]["model"] == a.model,
        "elapsed_sec": result["elapsed_sec"],
        "result_file": str(out),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if all([summary["write_ok"], summary["resume_ok"], summary["question_ok"], summary["cancel_ok"], summary["model_ok"]]) else 2


if __name__ == "__main__":
    sys.exit(main())
