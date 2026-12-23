#!/usr/bin/env python3
"""Deterministic fake Pi CLI for P2 scheduler tests (never touches network/models)."""
import json
import os
import sys
import time
import uuid
from pathlib import Path


SCENARIO: dict = {}
ACTIVE_PROMPT = ""


def out(obj):
    try:
        if obj.get("type") == "message_end" and isinstance(obj.get("message"), dict):
            msg = obj["message"]
            if msg.get("role") == "assistant" and isinstance(SCENARIO, dict):
                parts = [c.get("text", "") for c in msg.get("content") or [] if isinstance(c, dict) and c.get("type") == "text"]
                has_text = bool("".join(parts).strip())
                if has_text and msg.get("stopReason") != "error":
                    role_usage = SCENARIO.get("role_usage") or {}
                    usage = role_usage.get("B2") if "[Agent Dispatch 复核审查]" in ACTIVE_PROMPT else role_usage.get("B1")
                    if usage is None:
                        usage = SCENARIO.get("usage")
                    if isinstance(usage, dict) and "usage" not in msg:
                        msg["usage"] = usage
    except Exception:
        pass
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def log(entry):
    path = os.environ.get("FAKE_PI_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


args = sys.argv[1:]
if "--list-models" in args:
    idx = args.index("--list-models")
    request = args[idx + 1] if idx + 1 < len(args) else ""
    raw_catalog = os.environ.get("FAKE_PI_CATALOG", "{}")
    if raw_catalog.strip().startswith("{"):
        catalog = json.loads(raw_catalog)
    else:
        catalog = json.loads(Path(raw_catalog).read_text(encoding="utf-8")) if Path(raw_catalog).exists() else {}
    print("provider  model")
    if request:
        rows = catalog.get(request, [])
    else:
        # 与真实 Pi 一致：--list-models 不带搜索词时返回全部目录
        seen = set()
        rows = []
        for entries in catalog.values():
            for row in entries:
                key = (row[0], row[1])
                if key not in seen:
                    seen.add(key)
                    rows.append(row)
    for row in rows:
        print(f"{row[0]}  {row[1]}")
    sys.exit(0)

if "--mode" not in args or args.index("--mode") + 1 >= len(args) or args[args.index("--mode") + 1] != "rpc":
    sys.exit(2)


def arg(name, default=None):
    if name in args:
        i = args.index(name)
        return args[i + 1] if i + 1 < len(args) else default
    return default


provider = arg("--provider")
model = arg("--model")
resume_sid = arg("--session")
project = os.getcwd()
scenario_path = os.environ.get("FAKE_PI_SCENARIO")
scenario = json.loads(Path(scenario_path).read_text(encoding="utf-8")) if scenario_path else {}
SCENARIO = scenario
state_dir = Path(os.environ.get("FAKE_PI_STATE_DIR", "/tmp/fake-pi-state"))
state_dir.mkdir(parents=True, exist_ok=True)
log({"event": "start", "argv": args, "provider": provider, "model": model,
     "session": resume_sid, "cwd": project, "pid": os.getpid()})
if resume_sid and scenario.get("override_resume_sid"):
    sid = str(scenario["override_resume_sid"])
else:
    sid = resume_sid or str(scenario.get("fixed_sid") or f"fake-sid-{uuid.uuid4().hex[:8]}")
state_file = state_dir / f"{sid}.json"
state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {"write_done": False}
provider_cfg = (scenario.get("providers") or {}).get(provider) or {}
pending_question = None
counters_file = state_dir / "p3_counters.json"

def next_index(name, length):
    counters = json.loads(counters_file.read_text(encoding="utf-8")) if counters_file.exists() else {}
    idx = int(counters.get(name, 0))
    counters[name] = idx + 1
    counters_file.write_text(json.dumps(counters), encoding="utf-8")
    return min(idx, max(0, length - 1))


def emit_p3_files(files, symlinks=None, deletes=None, renames=None):
    if isinstance(files, dict):
        for rel, content in files.items():
            path = Path(project) / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(content), encoding="utf-8")
            out({"type": "tool_execution_start", "toolCallId": f"w-{rel}", "toolName": "write",
                 "args": {"path": str(path)}})
            out({"type": "tool_execution_end", "toolCallId": f"w-{rel}", "toolName": "write",
                 "result": {"content": [{"type": "text", "text": "ok"}]}, "isError": False})
    if isinstance(symlinks, dict):
        for rel, target in symlinks.items():
            path = Path(project) / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() or path.is_symlink():
                path.unlink()
            os.symlink(str(target), str(path))
            out({"type": "tool_execution_start", "toolCallId": f"s-{rel}", "toolName": "write",
                 "args": {"path": str(path)}})
            out({"type": "tool_execution_end", "toolCallId": f"s-{rel}", "toolName": "write",
                 "result": {"content": [{"type": "text", "text": "ok"}]}, "isError": False})
    if isinstance(renames, dict):
        for old, new in renames.items():
            src = Path(project) / old
            dst = Path(project) / new
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.exists() or src.is_symlink():
                os.replace(str(src), str(dst))
            out({"type": "tool_execution_start", "toolCallId": f"r-{old}", "toolName": "bash",
                 "args": {"command": f"mv {old} {new}"}})
            out({"type": "tool_execution_end", "toolCallId": f"r-{old}", "toolName": "bash",
                 "result": {"content": [{"type": "text", "text": "renamed"}]}, "isError": False})
    if isinstance(deletes, list):
        for rel in deletes:
            path = Path(project) / rel
            if path.exists() or path.is_symlink():
                path.unlink()
            out({"type": "tool_execution_start", "toolCallId": f"d-{rel}", "toolName": "bash",
                 "args": {"command": f"rm {rel}"}})
            out({"type": "tool_execution_end", "toolCallId": f"d-{rel}", "toolName": "bash",
                 "result": {"content": [{"type": "text", "text": "deleted"}]}, "isError": False})

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        cmd = json.loads(line)
    except Exception:
        continue
    ctype = cmd.get("type")
    if ctype == "extension_ui_response" and pending_question is not None:
        info = pending_question
        pending_question = None
        value = cmd.get("value", cmd.get("confirmed", ""))
        out({"type": "message_end", "message": {
            "role": "assistant", "content": [{"type": "text", "text": f"ANSWER:{value}"}],
            "provider": info["provider"], "model": info["model"], "stopReason": "stop"}})
        out({"type": "agent_settled", "aborted": False})
        continue
    if ctype == "get_state":
        out({"type": "response", "id": cmd.get("id"), "command": "get_state", "success": True,
             "data": {"sessionId": sid}})
    elif ctype == "prompt":
        out({"type": "response", "id": cmd.get("id"), "command": "prompt", "success": True,
             "data": {"disposition": "started"}})
        message = cmd.get("message", "")
        ACTIVE_PROMPT = message
        log({"event": "prompt", "provider": provider, "model": model, "session": sid,
             "message": message})
        # P3 scripted flows: review prompt / rework prompt / B1 bugfix steps
        if "[Agent Dispatch 复核审查]" in message and (scenario.get("p3_reviews") or scenario.get("p3_reviews_by_provider")):
            steps = (scenario.get("p3_reviews_by_provider") or {}).get(provider) or scenario.get("p3_reviews") or []
            counter = f"review:{provider}" if (scenario.get("p3_reviews_by_provider") or {}).get(provider) else "review"
            step = steps[next_index(counter, len(steps))]
            if step.get("sleep"):
                time.sleep(float(step["sleep"]))
            behavior = step.get("behavior", "normal")
            if behavior == "exit_no_settle":
                sys.exit(0)
            if behavior == "error":
                out({"type": "message_end", "message": {
                    "role": "assistant", "content": [], "provider": provider, "model": model,
                    "stopReason": "error", "errorMessage": step.get("error_message", "provider over loaded")}})
                out({"type": "agent_settled", "aborted": False})
            elif behavior == "empty":
                out({"type": "message_end", "message": {
                    "role": "assistant", "content": [], "provider": provider, "model": model,
                    "stopReason": "stop"}})
                out({"type": "agent_settled", "aborted": False})
            else:
                text = step.get("text", "REVIEW_VERDICT: PASS")
                out({"type": "message_end", "message": {
                    "role": "assistant", "content": [{"type": "text", "text": text}],
                    "provider": provider, "model": model, "stopReason": "stop"}})
                out({"type": "agent_settled", "aborted": False})
            continue
        if "第一行必须严格是以下三种之一" in message and (scenario.get("p3_reviews") or scenario.get("p3_reviews_by_provider")):
            # B2 格式纠正追问：使用同一会话的下一步预设回复
            steps = (scenario.get("p3_reviews_by_provider") or {}).get(provider) or scenario.get("p3_reviews") or []
            counter = f"review:{provider}" if (scenario.get("p3_reviews_by_provider") or {}).get(provider) else "review"
            step = steps[next_index(counter, len(steps))]
            text = step.get("text", "REVIEW_VERDICT: PASS")
            out({"type": "message_end", "message": {
                "role": "assistant", "content": [{"type": "text", "text": text}],
                "provider": provider, "model": model, "stopReason": "stop"}})
            out({"type": "agent_settled", "aborted": False})
            continue
        _b1_markers = ("[Agent Dispatch 任务]", "[Agent Dispatch 返工]", "[Agent Dispatch 验证返工]")
        if scenario.get("p3_b1_steps_by_provider"):
            # 按 provider 脚本化时，续接提示也走脚本（用于验证切换后续接不会重放原任务）
            _b1_markers = _b1_markers + ("[Agent Dispatch 续接]",)
        if (scenario.get("p3_b1_steps") or scenario.get("p3_b1_steps_by_provider")) and any(
                marker in message for marker in _b1_markers):
            by_provider = scenario.get("p3_b1_steps_by_provider") or {}
            steps = by_provider.get(provider) or scenario.get("p3_b1_steps") or []
            counter = f"b1:{provider}" if provider in by_provider else "b1"
            if "[Agent Dispatch 续接]" in message and provider in by_provider:
                counter = f"b1:{provider}:resume"
            step = steps[next_index(counter, len(steps))]
            if step.get("sleep"):
                time.sleep(float(step["sleep"]))
            emit_p3_files(step.get("write_files") or {}, step.get("symlinks") or {}, step.get("delete_files") or [], step.get("rename_files") or {})
            do_behavior = step.get("behavior")
            if do_behavior == "error":
                out({"type": "message_end", "message": {
                    "role": "assistant", "content": [], "provider": provider, "model": model,
                    "stopReason": "error", "errorMessage": step.get("error_message", "provider error")}})
                out({"type": "agent_settled", "aborted": False})
                continue
            if do_behavior == "interrupt_exit":
                sys.exit(0)
            if do_behavior == "empty":
                out({"type": "message_end", "message": {
                    "role": "assistant", "content": [], "provider": provider, "model": model,
                    "stopReason": "stop"}})
                out({"type": "agent_settled", "aborted": False})
                continue
            text = step.get("final_text", "已完成修复")
            out({"type": "message_end", "message": {
                "role": "assistant", "content": [{"type": "text", "text": text}],
                "provider": provider, "model": model, "stopReason": "stop"}})
            out({"type": "agent_settled", "aborted": False})
            continue
        behavior = provider_cfg.get("behavior", "success")
        if behavior == "error":
            out({"type": "message_end", "message": {
                "role": "assistant", "content": [], "provider": provider, "model": model,
                "stopReason": "error",
                "errorMessage": provider_cfg.get("error_message", "provider 服务异常")}})
            out({"type": "agent_settled", "aborted": False})
            continue
        if behavior == "interrupt_exit":
            sys.exit(0)
        if behavior == "empty_response":
            out({"type": "message_end", "message": {
                "role": "assistant", "content": [], "provider": provider, "model": model,
                "stopReason": "stop"}})
            out({"type": "agent_settled", "aborted": False})
            continue
        if behavior == "ask_question":
            out({"type": "extension_ui_request", "id": "q-fake-1", "method": "select",
                 "title": "产品选择", "options": ["A 方案 — 推荐", "B 方案"]})
            pending_question = {"provider": provider, "model": model, "sid": sid}
            continue
        if behavior == "ask_then_exit":
            out({"type": "extension_ui_request", "id": "q-fake-lost", "method": "select",
                 "title": "产品选择", "options": ["A 方案 — 推荐", "B 方案"]})
            time.sleep(float(provider_cfg.get("exit_delay", 0.15)))
            sys.exit(0)
        if behavior == "ask_then_close_stdin":
            out({"type": "extension_ui_request", "id": "q-fake-closed", "method": "select",
                 "title": "产品选择", "options": ["A 方案 — 推荐", "B 方案"]})
            try:
                sys.stdin.close()
            except Exception:
                pass
            try:
                os.close(0)
            except OSError:
                pass
            time.sleep(float(provider_cfg.get("duration", 4.0)))
            continue
        if behavior == "alternating_fail":
            for i, (tool, cmd) in enumerate((("bash", "cmd-a"), ("read", "file-b"), ("bash", "cmd-a"))):
                out({"type": "tool_execution_start", "toolCallId": f"af{i}", "toolName": tool,
                     "args": {"command": cmd}})
                out({"type": "tool_execution_end", "toolCallId": f"af{i}", "toolName": tool,
                     "result": {"content": [{"type": "text", "text": f"same-ish error {tool}"}]},
                     "isError": True})
            out({"type": "message_end", "message": {
                "role": "assistant", "content": [{"type": "text", "text": "ALTERNATING_OK"}],
                "provider": provider, "model": model, "stopReason": "stop"}})
            out({"type": "agent_settled", "aborted": False})
            continue
        if behavior == "delayed_repeat_fail":
            for i in range(int(provider_cfg.get("count", 2))):
                if i:
                    time.sleep(float(provider_cfg.get("delay", 0.2)))
                out({"type": "tool_execution_start", "toolCallId": f"dr{i}", "toolName": "bash",
                     "args": {"command": "pytest -q"}})
                out({"type": "tool_execution_end", "toolCallId": f"dr{i}", "toolName": "bash",
                     "result": {"content": [{"type": "text", "text": "AssertionError: same failure"}]},
                     "isError": True})
            time.sleep(float(provider_cfg.get("duration", 6.0)))
            out({"type": "message_end", "message": {
                "role": "assistant", "content": [{"type": "text", "text": "SHOULD_NOT_COMPLETE"}],
                "provider": provider, "model": model, "stopReason": "stop"}})
            out({"type": "agent_settled", "aborted": False})
            continue
        if behavior == "long_tool":
            out({"type": "tool_execution_start", "toolCallId": "lt1", "toolName": "bash",
                 "args": {"command": provider_cfg.get("command", "sleep")}})
            time.sleep(float(provider_cfg.get("duration", 1.0)))
            out({"type": "tool_execution_end", "toolCallId": "lt1", "toolName": "bash",
                 "result": {"content": [{"type": "text", "text": "done"}]}, "isError": False})
            text = provider_cfg.get("final_text") or scenario.get("final_text") or "LONG_DONE"
            out({"type": "message_end", "message": {
                "role": "assistant", "content": [{"type": "text", "text": text}],
                "provider": provider, "model": model, "stopReason": "stop"}})
            out({"type": "agent_settled", "aborted": False})
            continue
        if behavior == "model_retry":
            out({"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3,
                 "delayMs": 500, "errorMessage": "529 overloaded"})
            time.sleep(float(provider_cfg.get("duration", 1.0)))
            out({"type": "auto_retry_end", "success": True, "attempt": 1})
            text = provider_cfg.get("final_text") or scenario.get("final_text") or "RETRY_DONE"
            out({"type": "message_end", "message": {
                "role": "assistant", "content": [{"type": "text", "text": text}],
                "provider": provider, "model": model, "stopReason": "stop"}})
            out({"type": "agent_settled", "aborted": False})
            continue
        if behavior == "user_echo_then_assistant":
            out({"type": "message_start", "message": {
                "role": "user", "content": [{"type": "text", "text": "user prompt echo"}]}})
            out({"type": "message_end", "message": {
                "role": "user", "content": [{"type": "text", "text": "user prompt echo"}],
                "stopReason": "stop"}})
            time.sleep(float(provider_cfg.get("duration", 0.35)))
            text = provider_cfg.get("final_text") or scenario.get("final_text") or "USER_ECHO_DONE"
            out({"type": "message_start", "message": {
                "role": "assistant", "content": []}})
            out({"type": "message_update", "message": {
                "role": "assistant", "content": []}})
            out({"type": "message_end", "message": {
                "role": "assistant", "content": [{"type": "text", "text": text}],
                "provider": provider, "model": model, "stopReason": "stop"}})
            out({"type": "agent_settled", "aborted": False})
            continue
        if behavior == "hang_silent":
            time.sleep(float(provider_cfg.get("duration", 1.0)))
            text = provider_cfg.get("final_text") or scenario.get("final_text") or "SILENT_DONE"
            out({"type": "message_end", "message": {
                "role": "assistant", "content": [{"type": "text", "text": text}],
                "provider": provider, "model": model, "stopReason": "stop"}})
            out({"type": "agent_settled", "aborted": False})
            continue
        if behavior == "fail_with_changes":
            for i in range(2):
                if i == 1:
                    time.sleep(float(provider_cfg.get("between_delay", 0.4)))
                    path = Path(project) / "src" / "app.py"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("def add(a, b):\n    return a + b  # staged fix\n", encoding="utf-8")
                out({"type": "tool_execution_start", "toolCallId": f"fc{i}", "toolName": "bash",
                     "args": {"command": "pytest -q"}})
                if i == 1 and provider_cfg.get("wait_for_finish"):
                    sys.stdin.readline()
                out({"type": "tool_execution_end", "toolCallId": f"fc{i}", "toolName": "bash",
                     "result": {"content": [{"type": "text", "text": "AssertionError: same failure"}]},
                     "isError": True})
            out({"type": "message_end", "message": {
                "role": "assistant", "content": [{"type": "text", "text": "STAGED_FIX_DONE"}],
                "provider": provider, "model": model, "stopReason": "stop"}})
            out({"type": "agent_settled", "aborted": False})
            continue
        if behavior == "repeat_failing_tool":
            for i in range(2):
                if i == 1:
                    time.sleep(0.35)
                out({"type": "tool_execution_start", "toolCallId": f"rf{i}", "toolName": "bash",
                     "args": {"command": "pytest -q"}})
                out({"type": "tool_execution_end", "toolCallId": f"rf{i}", "toolName": "bash",
                     "result": {"content": [{"type": "text", "text": "AssertionError: same failure"}]},
                     "isError": True})
            time.sleep(0.4)
            continue
        wf = provider_cfg.get("write_file") or scenario.get("write_file")
        if wf and not state.get("write_done"):
            path = Path(wf)
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write("write\n")
            state["write_done"] = True
            state_file.write_text(json.dumps(state), encoding="utf-8")
            out({"type": "tool_execution_start", "toolCallId": "t1", "toolName": "write",
                 "args": {"path": wf}})
            out({"type": "tool_execution_end", "toolCallId": "t1", "toolName": "write",
                 "result": {"content": [{"type": "text", "text": "ok"}]}, "isError": False})
        behavior = provider_cfg.get("behavior", "success")
        if behavior == "write_then_fail":
            out({"type": "message_end", "message": {
                "role": "assistant", "content": [{"type": "text", "text": ""}],
                "provider": provider, "model": model, "stopReason": "error",
                "errorMessage": "provider 暂不可用（可尝试 0/3；原因：模型限流×3）"}})
            out({"type": "agent_settled", "aborted": False})
        elif behavior == "empty":
            out({"type": "message_end", "message": {
                "role": "assistant", "content": [], "provider": provider, "model": model,
                "stopReason": "stop"}})
            out({"type": "agent_settled", "aborted": False})
        else:
            text = provider_cfg.get("final_text") or scenario.get("final_text") or "DONE"
            out({"type": "message_end", "message": {
                "role": "assistant", "content": [{"type": "text", "text": text}],
                "provider": provider, "model": model, "stopReason": "stop"}})
            out({"type": "agent_settled", "aborted": False})
    elif ctype == "abort":
        pending_question = None
        out({"type": "response", "id": cmd.get("id"), "command": "abort", "success": True})
        out({"type": "message_end", "message": {
            "role": "assistant", "content": [], "provider": provider, "model": model,
            "stopReason": "aborted"}})
        out({"type": "agent_settled", "aborted": True})
