#!/usr/bin/env python3
"""P3 helpers: git baseline/delta, quick verification, skill hashing, review verdict parsing."""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path
from typing import Any

OIL_BUG_FIX_SKILL = "/Users/qianqian/Workspace/skills/oil-bug-fix/SKILL.md"
OIL_CODE_REVIEW_SKILL = "/Users/qianqian/Workspace/skills/oil-code-review/SKILL.md"
MAX_DIFF_CHARS = 4000
MAX_OUTPUT_CHARS = 1500


def file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except Exception:
        return None


def skill_info(path: str) -> dict[str, Any]:
    p = Path(path)
    return {"path": str(p), "exists": p.is_file(), "sha256": file_sha256(p) if p.is_file() else None}


def _git(repo: Path, *args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, timeout=30)
        return proc.returncode, proc.stdout
    except Exception:
        return 1, ""


def git_snapshot(repo: Path) -> dict[str, Any]:
    rc, out = _git(repo, "rev-parse", "--is-inside-work-tree")
    if rc != 0 or out.strip() != "true":
        return {"is_git": False, "head": None, "entries": {}}
    _, head = _git(repo, "rev-parse", "HEAD")
    rc_s, status = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    entries: dict[str, dict[str, Any]] = {}
    if rc_s == 0 and status:
        items = status.split("\0")
        i = 0
        while i < len(items):
            item = items[i]
            if not item:
                i += 1
                continue
            status_code = item[:2]
            path = item[3:] if len(item) > 3 else ""
            if status_code[0] in ("R", "C"):
                i += 1  # skip rename source path
            if path:
                fp = repo / path
                entries[path] = {
                    "status": status_code,
                    "exists": fp.is_file(),
                    "hash": file_sha256(fp) if fp.is_file() else None,
                }
            i += 1
    return {"is_git": True, "head": head.strip() or None, "entries": entries}


def git_delta(baseline: dict[str, Any], current: dict[str, Any], repo: Path) -> dict[str, Any]:
    base_entries = baseline.get("entries") or {}
    cur_entries = current.get("entries") or {}
    added: set[str] = set()
    modified: set[str] = set()
    deleted: set[str] = set()
    all_paths = set(base_entries) | set(cur_entries)
    for path in sorted(all_paths):
        b = base_entries.get(path)
        c = cur_entries.get(path)
        if b is None and c is not None:
            # tracked clean before, now dirty → modified; untracked new → added
            rc, _ = _git(repo, "cat-file", "-e", f"HEAD:{path}")
            if rc == 0:
                modified.add(path)
            else:
                added.add(path)
        elif b is not None and c is None:
            fp = repo / path
            if fp.is_file():
                # was dirty at baseline and now clean (reverted/committed)
                if baseline.get("head") != current.get("head"):
                    continue
                modified.add(path)
            else:
                deleted.add(path)
        elif b is not None and c is not None:
            if b.get("hash") != c.get("hash") or b.get("exists") != c.get("exists"):
                modified.add(path)
            elif b.get("status") != c.get("status") and b.get("hash") is None:
                modified.add(path)
    head_before = baseline.get("head")
    head_after = current.get("head")
    committed_diff = ""
    if head_before and head_after and head_before != head_after:
        rc, names = _git(repo, "diff", "--name-status", f"{head_before}..{head_after}")
        if rc == 0:
            for line in names.splitlines():
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                code, path = parts[0], parts[-1]
                if code.startswith("A"):
                    added.add(path)
                    modified.discard(path)
                elif code.startswith("D"):
                    deleted.add(path)
                    modified.discard(path)
                else:
                    modified.add(path)
                    added.discard(path)
        _, committed_diff = _git(repo, "diff", f"{head_before}..{head_after}")
    return {
        "head_before": head_before,
        "head_after": head_after,
        "added": sorted(added),
        "modified": sorted(modified),
        "deleted": sorted(deleted),
        "files": sorted(added | modified | deleted),
        "committed_diff": committed_diff[:MAX_DIFF_CHARS],
    }


def changes_fingerprint(changes: dict[str, Any]) -> str:
    basis = json.dumps({
        "added": changes.get("added", []),
        "modified": changes.get("modified", []),
        "deleted": changes.get("deleted", []),
    }, sort_keys=True)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def changes_summary(changes: dict[str, Any]) -> str:
    parts = []
    for key, label in (("added", "新增"), ("modified", "修改"), ("deleted", "删除")):
        items = changes.get(key) or []
        if items:
            parts.append(f"{label}: {', '.join(items)}")
    return "；".join(parts) if parts else "无代码改动"


def diff_evidence_text(repo: Path, changes: dict[str, Any]) -> str:
    chunks: list[str] = []
    tracked = [p for p in (changes.get("modified") or []) + (changes.get("deleted") or [])]
    if tracked:
        rc, out = _git(repo, "diff", "-U2", "--", *tracked)
        if rc == 0 and out.strip():
            chunks.append("已跟踪文件差异:\n" + out)
    for path in changes.get("added") or []:
        fp = repo / path
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
            chunks.append(f"新增文件 {path}:\n{text[:1500]}")
        except Exception:
            chunks.append(f"新增文件 {path}: (无法读取)")
    if changes.get("committed_diff"):
        chunks.append("任务期间提交差异:\n" + str(changes["committed_diff"]))
    text = "\n\n".join(chunks)
    return text[:MAX_DIFF_CHARS]


def run_verify(project: Path, command: str | None, timeout_sec: int = 120) -> dict[str, Any]:
    if not command:
        return {"command": None, "ran": False, "exit_code": None, "output": "", "note": "未配置验证命令"}
    started = time.time()
    try:
        proc = subprocess.run(command, shell=True, cwd=str(project), capture_output=True, text=True, timeout=timeout_sec)
        output = (proc.stdout + proc.stderr).strip()
        return {
            "command": command, "ran": True, "exit_code": proc.returncode,
            "output": output[-MAX_OUTPUT_CHARS:], "duration_sec": round(time.time() - started, 2),
        }
    except subprocess.TimeoutExpired:
        return {"command": command, "ran": True, "exit_code": None, "output": "TIMEOUT", "duration_sec": timeout_sec}


def parse_review_verdict(text: str) -> tuple[str | None, str]:
    """Parse first REVIEW_VERDICT line; returns (verdict, issues text)."""
    verdict = None
    issue_lines: list[str] = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if verdict is None and "REVIEW_VERDICT:" in stripped:
            token = stripped.split("REVIEW_VERDICT:", 1)[1].strip().split()[0].upper()
            if token in ("PASS", "NEEDS_CHANGES", "CANNOT_VERIFY"):
                verdict = token
                continue
        if verdict is not None:
            issue_lines.append(line)
    issues = "\n".join(issue_lines).strip()
    return verdict, issues
