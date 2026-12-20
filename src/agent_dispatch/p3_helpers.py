#!/usr/bin/env python3
"""P3 helpers: git baseline/delta, isolated quick verification, skill hashing, review helpers."""
from __future__ import annotations

import difflib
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
                old_path = items[i + 1] if i + 1 < len(items) else ""
                i += 1  # consume rename/copy source path
                if status_code[0] == "R" and old_path and _safe_rel(old_path):
                    entries[old_path] = {
                        "status": " D", "exists": False, "symlink": False, "hash": None,
                        "renamed_source": True,
                    }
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
        if not exists_now:
            if b is None:
                if c is not None:
                    deleted.add(path)
                continue
            if not b.get("exists"):
                # 派活前就已删除/不存在：不归属于本任务
                continue
            deleted.add(path)
            continue
        if b is None and c is not None:
            rc, _ = _git(repo, "cat-file", "-e", f"HEAD:{path}")
            if rc == 0:
                modified.add(path)
            else:
                added.add(path)
        elif b is not None and c is None:
            if b.get("hash") != _current_content_hash(repo, path) or not b.get("exists"):
                modified.add(path)
        elif b is not None and c is not None:
            cur_hash = _current_content_hash(repo, path)
            if (b.get("hash") != c.get("hash") or b.get("exists") != c.get("exists")
                    or b.get("symlink") != c.get("symlink") or b.get("status") != c.get("status")):
                if b.get("hash") != cur_hash or not b.get("exists"):
                    modified.add(path)
            elif cur_hash == "deleted":
                deleted.add(path)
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
    """明确匹配允许范围：仅精确全项目标记或显式路径/glob 放行；禁止因包含关键词而扩大授权。"""
    if not _safe_rel(rel_path):
        return False
    if rel_path in (approved or []):
        return True
    scope = (allowed_scope or "").strip()
    if scope in {"项目目录内", "项目目录", "全项目", "*", "all", "project"}:
        return True
    cleaned = scope
    for word in ("仅允许修改", "只允许修改", "允许修改", "仅允许", "只允许", "允许", "修改范围", "范围", "仅限", "只限"):
        cleaned = cleaned.replace(word, " ")
    patterns: list[str] = []
    for tok in re.split(r"[,，;；\s]+", cleaned):
        t = tok.strip().strip("`\"'")
        if not t:
            continue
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


def save_baseline_files(repo: Path, snapshot: dict[str, Any], dest_dir: str | Path) -> int:
    """保存派活前已有脏/未跟踪文件内容，便于产出相对基线的任务专属差异证据。"""
    dest = Path(dest_dir)
    entries = snapshot.get("entries") or {}
    saved = 0
    total = 0
    for rel, entry in entries.items():
        if not _safe_rel(rel) or entry.get("symlink") or not entry.get("exists"):
            continue
        text, _ = safe_read_text(repo, rel, limit=500_000)
        if text is None:
            continue
        size = len(text.encode("utf-8"))
        if total + size > 20_000_000 or saved >= 200:
            continue
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        saved += 1
        total += size
    return saved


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


def diff_evidence_text(repo: Path, changes: dict[str, Any], baseline_dir: str | Path | None = None) -> str:
    chunks: list[str] = []
    base_root = Path(baseline_dir) if baseline_dir else None
    for path in changes.get("files") or []:
        if not _safe_rel(path):
            chunks.append(f"文件 {path}: (非法路径，跳过)")
            continue
        base_text: str | None = None
        has_base = False
        if base_root is not None:
            bp = base_root / path
            try:
                if bp.is_file() and not bp.is_symlink() and bp.resolve().is_relative_to(base_root.resolve()):
                    base_text = bp.read_text(encoding="utf-8", errors="replace")
                    has_base = True
            except Exception:
                has_base = False
        cur_text, reason = safe_read_text(repo, path, 4000)
        if cur_text is None and not has_base and path in (changes.get("deleted") or []):
            rc, out = _git(repo, "show", f"HEAD:{path}")
            if rc == 0:
                base_text = out
                has_base = True
                cur_text = ""
        if cur_text is None and not has_base:
            chunks.append(f"文件 {path}: ({reason or '无法读取'})")
            continue
        if has_base and cur_text is not None and base_text == cur_text:
            continue
        diff_lines = list(difflib.unified_diff(
            (base_text or "").splitlines(),
            (cur_text or "").splitlines(),
            fromfile=f"{path} (baseline)",
            tofile=f"{path} (now)",
            lineterm="",
        ))
        diff_text = "\n".join(diff_lines).strip()
        if diff_text:
            chunks.append(f"文件 {path} 相对基线差异:\n{diff_text[:2500]}")
        elif cur_text is None:
            chunks.append(f"文件 {path}: ({reason or '已删除'})")
    if changes.get("committed_diff"):
        chunks.append("任务期间提交差异:\n" + str(changes["committed_diff"])[:2000])
    return "\n\n".join(chunks)[:MAX_DIFF_CHARS]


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


def _verify_result(status: str, command: str | None, *, ran: bool = False, exit_code: int | None = None,
                   output: str = "", duration_sec: float = 0.0, sandboxed: bool = False,
                   isolated: bool = True, note: str | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "command": command, "status": status, "ran": ran, "exit_code": exit_code,
        "output": output[-MAX_OUTPUT_CHARS:], "duration_sec": round(duration_sec, 2),
        "isolated": isolated, "sandboxed": sandboxed,
    }
    if note:
        data["note"] = note
    return data


def run_verify(project: Path, command: str | None, timeout_sec: int = 120) -> dict[str, Any]:
    """隔离执行快验并明确区分：unconfigured / isolation_unavailable / cannot_start / failed / passed。"""
    if not command or not str(command).strip():
        return _verify_result("unconfigured", command, ran=False, isolated=True, note="未配置验证命令")
    temp_root = Path(tempfile.mkdtemp(prefix="adp-verify-"))
    work = temp_root / "work"
    started = time.time()
    try:
        sandbox_cmd = _sandbox_command(temp_root, command)
        if sandbox_cmd is None:
            return _verify_result(
                "isolation_unavailable", command, ran=False, isolated=False, sandboxed=False,
                output="当前宿主缺少有效沙箱隔离能力，禁止降级执行验证命令", duration_sec=time.time() - started,
            )
        try:
            _copy_isolated(project, work)
        except Exception as exc:
            return _verify_result("cannot_start", command, ran=False, output=f"验证副本创建失败: {exc}",
                                  duration_sec=time.time() - started, isolated=False, sandboxed=True)
        tmpdir = temp_root / "tmp"
        tmpdir.mkdir(exist_ok=True)
        env = dict(os.environ, TMPDIR=str(tmpdir), TMP=str(tmpdir), TEMP=str(tmpdir))
        try:
            proc = subprocess.run(sandbox_cmd, cwd=str(work), capture_output=True, text=True,
                                  timeout=timeout_sec, env=env)
        except subprocess.TimeoutExpired:
            return _verify_result("failed", command, ran=True, exit_code=None, output="TIMEOUT",
                                  duration_sec=timeout_sec, sandboxed=True)
        except Exception as exc:
            return _verify_result("cannot_start", command, ran=False, output=f"验证命令无法启动: {exc}",
                                  duration_sec=time.time() - started, sandboxed=True)
        output = (proc.stdout + proc.stderr).strip()
        status = "passed" if proc.returncode == 0 else "failed"
        return _verify_result(status, command, ran=True, exit_code=proc.returncode, output=output,
                              duration_sec=time.time() - started, sandboxed=True)
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def verification_passed(verification: dict[str, Any] | None) -> bool:
    return bool(verification and verification.get("status") == "passed"
                and verification.get("ran") is True and verification.get("exit_code") == 0)


def parse_review_verdict(text: str) -> tuple[str | None, str]:
    """严格解析审查结论：首行必须精确 canonical；任何大小写/空格/全角冒号等变体或冲突行均判无效。"""
    raw = text or ""
    lines = raw.splitlines()
    nonempty = [(idx, line.strip()) for idx, line in enumerate(lines) if line.strip()]
    if not nonempty:
        return None, ""
    first_idx, first = nonempty[0]
    verdict_like = re.compile(r"review[\s_]*verdict\s*[:：]", re.IGNORECASE)
    verdict_lines = [line for line in lines if verdict_like.search(line)]
    if len(verdict_lines) != 1:
        return None, ""
    match = re.fullmatch(r"REVIEW_VERDICT: (PASS|NEEDS_CHANGES|CANNOT_VERIFY)", first)
    if match is None:
        return None, ""
    verdict = match.group(1)
    issues = "\n".join(lines[first_idx + 1:]).strip()
    if verdict == "NEEDS_CHANGES" and not issues:
        return None, ""
    return verdict, issues
