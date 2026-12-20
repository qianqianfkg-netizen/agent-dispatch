#!/usr/bin/env python3
"""Deterministic fake DSH headless CLI for P5 scheduler tests (no model calls)."""
import json
import os
import sys
import time
import uuid
from pathlib import Path


def out(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


args = sys.argv[1:]
patch_path = None
profile = None
session_resume = None
permission_mode = None
approval_policy = None
task_arg = None
i = 0
while i < len(args):
    a = args[i]
    if a == "--patch":
        patch_path = args[i + 1] if i + 1 < len(args) else None
        i += 2
    elif a == "--profile":
        profile = args[i + 1] if i + 1 < len(args) else None
        i += 2
    elif a == "--session-id":
        session_resume = args[i + 1] if i + 1 < len(args) else None
        i += 2
    elif a == "--permission-mode":
        permission_mode = args[i + 1] if i + 1 < len(args) else None
        i += 2
    elif a == "--approval-policy":
        approval_policy = args[i + 1] if i + 1 < len(args) else None
        i += 2
    elif a == "--json":
        i += 1
    elif a == "-":
        task_arg = "-"
        i += 1
    else:
        task_arg = a if task_arg is None else task_arg + " " + a
        i += 1

if task_arg == "-" or task_arg is None:
    prompt = sys.stdin.read()
else:
    prompt = task_arg

scenario_path = os.environ.get("FAKE_DSH_SCENARIO")
scenario = json.loads(Path(scenario_path).read_text(encoding="utf-8")) if scenario_path and Path(scenario_path).exists() else {}
state_dir = Path(os.environ.get("FAKE_PI_STATE_DIR", "/tmp/fake-dsh-state"))
state_dir.mkdir(parents=True, exist_ok=True)
project = os.getcwd()
patch_text = ""
if patch_path and Path(patch_path).exists():
    patch_text = Path(patch_path).read_text(encoding="utf-8")
log_path = os.environ.get("FAKE_DSH_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "event": "start", "argv": args, "cwd": project, "profile": profile,
            "permission_mode": permission_mode, "approval_policy": approval_policy,
            "session_resume": session_resume, "patch": patch_text, "prompt": prompt,
        }, ensure_ascii=False) + "\n")

sessions_path = state_dir / "dsh_sessions.json"
sessions = json.loads(sessions_path.read_text(encoding="utf-8")) if sessions_path.exists() else {}
is_rework = "[Agent Dispatch 返工]" in prompt
if session_resume:
    if session_resume not in sessions:
        out({"type": "error", "message": f"unknown session id: {session_resume}"})
        sys.exit(1)
    sid = session_resume
else:
    sid = str(scenario.get("fixed_sid") or f"fake-dsh-{uuid.uuid4().hex[:8]}")

out({"type": "session", "sessionId": sid, "cwd": project})
sessions[sid] = {"cwd": project, "updated_at": time.time()}
sessions_path.write_text(json.dumps(sessions), encoding="utf-8")

behavior = scenario.get("rework_behavior" if is_rework else "behavior", scenario.get("behavior", "success"))
final_text = scenario.get("rework_final_text" if is_rework else "final_text", scenario.get("final_text", "DSH_DONE"))
write_files = scenario.get("rework_write_files" if is_rework else "write_files")
if write_files is None:
    write_files = scenario.get("write_files") or {}
usage = scenario.get("usage")

out({"type": "status", "phase": "turn_start", "turn": 1})
out({"type": "status", "phase": "step_start", "turn": 1, "step": 1})
if behavior == "question":
    out({"type": "tool_call", "callId": "q-call-1", "tool": "ask_user_question",
         "input": {"questions": [{"id": "q1", "question": "choose?"}]}})
    time.sleep(float(scenario.get("sleep", 5.0)))
    sys.exit(0)
if behavior == "approval_error":
    out({"type": "tool_call", "callId": "a-call-1", "tool": "bash", "input": {"command": "rm -rf x"}})
    out({"type": "tool_result", "callId": "a-call-1", "status": "error",
         "result": "approval required for tool bash"})
    time.sleep(float(scenario.get("sleep", 5.0)))
    sys.exit(0)
if behavior == "error":
    out({"type": "error", "message": scenario.get("error_message", "DSH scenario failure")})
    sys.exit(1)
if behavior == "no_final":
    out({"type": "text", "text": "partial output"})
    sys.exit(0)
if behavior == "exit_ok_no_settle":
    sys.exit(0)

if isinstance(write_files, dict):
    for rel, content in write_files.items():
        path = Path(project) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(content), encoding="utf-8")
        out({"type": "tool_call", "callId": f"w-{rel}", "tool": "write", "input": {"path": str(path)}})
        out({"type": "tool_result", "callId": f"w-{rel}", "status": "completed", "result": "ok"})
out({"type": "thinking", "text": "working"})
out({"type": "text", "text": final_text})
if isinstance(usage, dict):
    out({"type": "status", "phase": "step_end", "turn": 1, "step": 1, "usage": usage})
else:
    out({"type": "status", "phase": "step_end", "turn": 1, "step": 1})
out({"type": "status", "phase": "turn_end", "turn": 1, "reason": {"kind": "completed"}})
out({"type": "final", "sessionId": sid, "reason": {"kind": "completed"}, "text": final_text})
