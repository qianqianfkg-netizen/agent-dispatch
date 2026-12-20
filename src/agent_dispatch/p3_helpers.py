#!/usr/bin/env python3
"""P3 helpers: git baseline/delta, isolated quick verification, skill hashing, review helpers."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

OIL_BUG_FIX_SKILL = "/Users/qianqian/Workspace/skills/oil-bug-fix/SKILL.md"
OIL_CODE_REVIEW_SKILL = "/Users/qianqian/Workspace/skills/oil-code-review/SKILL.md"
MAX_DIFF_CHARS = 4000
MAX_OUTPUT_CHARS = 1500
IGNORED_DIRS = {
    ".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache",
    ".next", ".tooling", ".mypy_cache", "dist", "build", ".build", "coverage",
}


def file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except Exception:
        return None


def skill_info(path: str) -> dict[str, Any]:
    p = Path(path)
    exists = p.is_file()
    sha = file_sha256(p) if exists else None
    return {"path": str(p), "exists": exists, "readable": bool(exists and sha is not None), "sha256": sha}


def _git(repo: Path, *args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, timeout=30)
        return proc.returncode, proc.stdout
    except Exception:
        return 1, ""


def _safe_rel(rel: str) -> bool:
    if not rel:
        return False
    p = Path(rel)
    return not p.is_absolute() and ".." not in p.parts


def _file_exists_inside(repo: Path, rel: str) -> bool:
    if not _safe_rel(rel):
        return False
    fp = repo / rel
    try:
        if fp.is_symlink():
            return True
        root = repo.resolve()
        return fp.resolve().is_relative_to(root) and fp.exists()
    except Exception:
        return False


def _entry_of(repo: Path, rel: str, status: str) -> dict[str, Any] | None:
    """记录文件指纹；符号链接只记录链接目标文本，绝不读取/哈希项目外目标。"""
    if not _safe_rel(rel):
        return None
    fp = repo / rel
    try:
        if fp.is_symlink():
            link = os.readlink(fp)
            return {
                "status": status, "exists": True, "symlink": True,
                "hash": hashlib.sha256(("symlink:" + link).encode("utf-8")).hexdigest(),
            }
    except Exception:
        pass
    try:
        root = repo.resolve()
        resolved = fp.resolve()
        if not resolved.is_relative_to(root) or not fp.is_file():
            return {"status": status, "exists": False, "symlink": False, "hash": None}
        return {"status": status, "exists": True, "symlink": False, "hash": file_sha256(fp)}
    except Exception:
        return {"status": status, "exists": False, "symlink": False, "hash": None}


def _filesystem_snapshot(repo: Path) -> dict[str, Any]:
    entries: dict[str, dict[str, Any]] = {}
    for current, dirs, files in os.walk(repo, followlinks=False):
        base = Path(current)
        kept_dirs: list[str] = []
        for d in dirs:
            dp = base / d
            if d in IGNORED_DIRS:
                continue
            if dp.is_symlink():
                rel = str(dp.relative_to(repo))
                entry = _entry_of(repo, rel, "??")
                if entry is not None:
                    entries[rel] = entry
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs
        for f in files:
            fp = base / f
            rel = str(fp.relative_to(repo))
            if fp.is_symlink() or fp.is_file():
                entry = _entry_of(repo, rel, "??")
                if entry is not None:
                    entries[rel] = entry
    return {"is_git": False, "head": None, "entries": entries}


def git_snapshot(repo: Path) -> dict[str, Any]:
    rc, out = _git(repo, "rev-parse", "--is-inside-work-tree")
    if rc != 0 or out.strip() != "true":
        return _filesystem_snapshot(repo)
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
                entry = _entry_of(repo, path, status_code)
                if entry is not None:
                    entries[path] = entry
            i += 1
    return {"is_git": True, "head": head.strip() or None, "entries": entries}


def _current_content_hash(repo: Path, rel: str) -> str:
    if not _file_exists_inside(repo, rel):
        return "deleted"
    entry = _entry_of(repo, rel, "")
    return str((entry or {}).get("hash") or "missing")


def git_delta(baseline: dict[str, Any], current: dict[str, Any], repo: Path) -> dict[str, Any]:
    base_entries = baseline.get("entries") or {}
    cur_entries = current.get("entries") or {}
    added: set[str] = set()
    modified: set[str] = set()
    deleted: set[str] = set()
    all_paths = set(base_entries) | set(cur_entries)
    for path in sorted(all_paths):
        if not _safe_rel(path):
            continue
        b = base_entries.get(path)
        c = cur_entries.get(path)
        exists_now = _file_exists_inside(repo, path)
        if c is not None and (not c.get("exists") or "D" in str(c.get("status", ""))) and not exists_now:
            deleted.add(path)
            continue
        if b is None and c is not None:
            rc, _ = _git(repo, "cat-file", "-e", f"HEAD:{path}")
            if rc == 0:
                modified.add(path)
            else:
                added.add(path)
        elif b is not None and c is None:
            if exists_now:
                if b.get("hash") != _current_content_hash(repo, path):
                    modified.add(path)
            else:
                deleted.add(path)
        elif b is not None and c is not None:
            cur_hash = _current_content_hash(repo, path)
            if b.get("hash") != c.get("hash") or b.get("exists") != c.get("exists") or b.get("symlink") != c.get("symlink"):
                if not exists_now:
                    deleted.add(path)
                else:
                    modified.add(path)
            elif c.get("exists") is False or cur_hash == "deleted":
                deleted.add(path)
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
                if not _safe_rel(path):
                    continue
                if code.startswith("A"):
                    added.add(path)
                    modified.discard(path)
                    deleted.discard(path)
                elif code.startswith("D"):
                    deleted.add(path)
                    modified.discard(path)
                    added.discard(path)
                else:
                    modified.add(path)
                    added.discard(path)
                    deleted.discard(path)
        _, committed_diff = _git(repo, "diff", f"{head_before}..{head_after}")
    content_hashes = {
        path: _current_content_hash(repo, path)
        for path in sorted(added | modified | deleted)
    }
    return {
        "head_before": head_before,
        "head_after": head_after,
        "added": sorted(added),
        "modified": sorted(modified),
        "deleted": sorted(deleted),
        "files": sorted(added | modified | deleted),
        "contentHashes": content_hashes,
        "committed_diff": committed_diff[:MAX_DIFF_CHARS],
    }


def changes_fingerprint(changes: dict[str, Any]) -> str:
    hashes = changes.get("contentHashes") or {}
    paths = sorted(set(changes.get("added", [])) | set(changes.get("modified", [])) | set(changes.get("deleted", [])))
    basis = json.dumps({path: hashes.get(path, "listed") for path in paths}, sort_keys=True)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def changes_summary(changes: dict[str, Any]) -> str:
    parts = []
    for key, label in (("added", "新增"), ("modified", "修改"), ("deleted", "删除")):
        items = changes.get(key) or []
        if items:
            parts.append(f"{label}: {', '.join(items)}")
    return "；".join(parts) if parts else "无代码改动"


def scope_allows(allowed_scope: str | None, rel_path: str, approved: list[str] | None = None) -> bool:
    """判断改动文件是否在允许范围内；默认「项目目录内」放行整个项目。"""
    if not _safe_rel(rel_path):
        return False
    if rel_path in (approved or []):
        return True
    scope = (allowed_scope or "").strip()
    if scope == "" or scope in ("*", "all", "project") or "项目目录" in scope or "全项目" in scope:
        return True
    cleaned = scope
    for word in ("仅允许修改", "只允许修改", "允许修改", "仅允许", "只允许", "允许", "修改范围", "范围", "仅限", "只限"):
        cleaned = cleaned.replace(word, " ")
    patterns: list[str] = []
    for tok in re.split(r"[,，;；\s]+", cleaned):
        t = tok.strip().strip("`\"'")
        if not t:
            continue
        if t in ("*", "全部", "所有", "所有文件"):
            return True
        if t.startswith("./"):
            t = t[2:]
        t = t.rstrip("/")
        if t:
            patterns.append(t)
    if not patterns:
        return False
    for pat in patterns:
        if any(ch in pat for ch in "*?["):
            if fnmatch.fnmatch(rel_path, pat) or fnmatch.fnmatch(rel_path, pat + "/*"):
                return True
        elif rel_path == pat or rel_path.startswith(pat + "/"):
            return True
    return False


def safe_read_text(repo: Path, rel: str, limit: int = 1500) -> tuple[str | None, str]:
    """只在项目根内读取普通文件；拒绝绝对路径、`..`、符号链接与逃逸路径。"""
    if not _safe_rel(rel):
        return None, "非法路径"
    fp = repo / rel
    try:
        if fp.is_symlink():
            return None, "符号链接，跳过读取"
        root = repo.resolve()
        resolved = fp.resolve()
        if not resolved.is_relative_to(root):
            return None, "路径逃出项目目录，跳过读取"
        if not fp.is_file():
            return None, "非普通文件，跳过读取"
        return fp.read_text(encoding="utf-8", errors="replace")[:limit], ""
    except Exception as exc:
        return None, f"读取失败: {exc}"


def diff_evidence_text(repo: Path, changes: dict[str, Any]) -> str:
    chunks: list[str] = []
    tracked = [p for p in (changes.get("modified") or []) + (changes.get("deleted") or []) if _safe_rel(p)]
    if tracked:
        rc, out = _git(repo, "diff", "-U2", "--", *tracked)
        if rc == 0 and out.strip():
            chunks.append("已跟踪文件差异:\n" + out)
    for path in changes.get("added") or []:
        if not _safe_rel(path):
            chunks.append(f"新增文件 {path}: (非法路径，跳过)")
            continue
        text, reason = safe_read_text(repo, path, 1500)
        if text is None:
            chunks.append(f"新增文件 {path}: ({reason})")
        else:
            chunks.append(f"新增文件 {path}:\n{text}")
    if changes.get("committed_diff"):
        chunks.append("任务期间提交差异:\n" + str(changes["committed_diff"]))
    text = "\n\n".join(chunks)
    return text[:MAX_DIFF_CHARS]


def _copy_isolated(project: Path, dest: Path) -> None:
    def ignore(directory: str, names: list[str]) -> list[str]:
        base = Path(directory)
        ignored: list[str] = []
        for name in names:
            if name in IGNORED_DIRS:
                ignored.append(name)
                continue
            if (base / name).is_symlink():
                ignored.append(name)
        return ignored

    shutil.copytree(project, dest, ignore=ignore, symlinks=False)


def _sandbox_command(temp_root: Path, command: str) -> list[str] | None:
    if sys.platform != "darwin":
        return None
    sb = shutil.which("sandbox-exec") or ("/usr/bin/sandbox-exec" if Path("/usr/bin/sandbox-exec").exists() else None)
    if not sb:
        return None
    real = str(temp_root.resolve()).replace("\\", "\\\\").replace('"', '\\"')
    profile = (
        '(version 1)(allow default)(deny file-write*)'
        f'(allow file-write* (subpath "{real}"))'
        '(allow file-write* (literal "/dev/null"))'
        '(allow file-write* (literal "/dev/zero"))'
    )
    return [sb, "-p", profile, "/bin/sh", "-c", command]


def run_verify(project: Path, command: str | None, timeout_sec: int = 120) -> dict[str, Any]:
    """在项目副本（临时目录）里执行快验；macOS 下用 sandbox-exec 禁止写入副本外路径。"""
    if not command:
        return {"command": None, "ran": False, "exit_code": None, "output": "", "note": "未配置验证命令",
                "isolated": True, "sandboxed": False}
    temp_root = Path(tempfile.mkdtemp(prefix="adp-verify-"))
    work = temp_root / "work"
    started = time.time()
    try:
        _copy_isolated(project, work)
        tmpdir = temp_root / "tmp"
        tmpdir.mkdir(exist_ok=True)
        env = dict(os.environ, TMPDIR=str(tmpdir), TMP=str(tmpdir), TEMP=str(tmpdir))
        sandbox_cmd = _sandbox_command(temp_root, command)
        if sandbox_cmd is None and str(project.resolve()) in command:
            return {
                "command": command, "ran": False, "exit_code": None,
                "output": "验证隔离失败：当前环境无沙箱且命令引用了原项目绝对路径",
                "duration_sec": round(time.time() - started, 2), "isolated": True, "sandboxed": False,
            }
        if sandbox_cmd is not None:
            proc = subprocess.run(sandbox_cmd, cwd=str(work), capture_output=True, text=True,
                                  timeout=timeout_sec, env=env)
        else:
            proc = subprocess.run(command, shell=True, cwd=str(work), capture_output=True, text=True,
                                  timeout=timeout_sec, env=env)
        output = (proc.stdout + proc.stderr).strip()
        return {
            "command": command, "ran": True, "exit_code": proc.returncode,
            "output": output[-MAX_OUTPUT_CHARS:], "duration_sec": round(time.time() - started, 2),
            "isolated": True, "sandboxed": sandbox_cmd is not None, "workdir": "temp-copy",
        }
    except subprocess.TimeoutExpired:
        return {"command": command, "ran": True, "exit_code": None, "output": "TIMEOUT",
                "duration_sec": timeout_sec, "isolated": True, "sandboxed": False}
    except Exception as exc:
        return {"command": command, "ran": False, "exit_code": None, "output": f"验证隔离执行失败: {exc}",
                "duration_sec": round(time.time() - started, 2), "isolated": True, "sandboxed": False}
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def verification_passed(verification: dict[str, Any] | None) -> bool:
    return bool(verification and verification.get("ran") is True and verification.get("exit_code") == 0)


def parse_review_verdict(text: str) -> tuple[str | None, str]:
    """严格解析审查结论：必须首行精确匹配；冲突/多行/前后多余内容/空 NEEDS_CHANGES 均视为无效。"""
    raw = text or ""
    lines = raw.splitlines()
    nonempty = [(idx, line.strip()) for idx, line in enumerate(lines) if line.strip()]
    if not nonempty:
        return None, ""
    first_idx, first = nonempty[0]
    match = re.fullmatch(r"REVIEW_VERDICT:\s*(PASS|NEEDS_CHANGES|CANNOT_VERIFY)\s*", first)
    if match is None:
        return None, ""
    verdict = match.group(1)
    verdict_lines = [line for line in lines if "REVIEW_VERDICT:" in line]
    if len(verdict_lines) != 1:
        return None, ""
    issues = "\n".join(lines[first_idx + 1:]).strip()
    if verdict == "NEEDS_CHANGES" and not issues:
        return None, ""
    return verdict, issues
