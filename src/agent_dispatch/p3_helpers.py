#!/usr/bin/env python3
"""P3 helpers: git baseline/delta, isolated quick verification, skill hashing, review helpers."""
from __future__ import annotations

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

if __package__:
    from . import p3_evidence as evidence
else:
    import p3_evidence as evidence

# Preserve existing callers of the helper API.
scope_allows = evidence.scope_allows
diff_evidence_text = evidence.diff_evidence_text

OIL_BUG_FIX_SKILL = "/Users/qianqian/Workspace/skills/oil-bug-fix/SKILL.md"
OIL_CODE_REVIEW_SKILL = "/Users/qianqian/Workspace/skills/oil-code-review/SKILL.md"
MAX_OUTPUT_CHARS = 1500
IGNORED_DIRS = {
    ".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache",
    ".next", ".tooling", ".mypy_cache", "dist", "build", ".build", "coverage",
}
# 仅这两个依赖目录在隔离副本中以只读符号链接复用，绝不复制、绝不写回原仓
LINKED_READONLY_DIRS = {".venv", "node_modules"}
# 工具缓存统一引流到隔离临时目录，避免写入只读位置失败
CACHE_ENV_SUBDIRS = {
    "XDG_CACHE_HOME": "cache/xdg",
    "RUFF_CACHE_DIR": "cache/ruff",
    "MYPY_CACHE_DIR": "cache/mypy",
    "PYTEST_CACHE_DIR": "cache/pytest",
    "PIP_CACHE_DIR": "cache/pip",
    "UV_CACHE_DIR": "cache/uv",
    "NPM_CONFIG_CACHE": "cache/npm",
    "PNPM_STORE_DIR": "cache/pnpm-store",
    "CLANG_MODULE_CACHE_PATH": "cache/clang",
    "SWIFT_MODULECACHE_PATH": "cache/swift",
}


def ignored_rel(rel: str) -> bool:
    """快照、manifest 与写回逻辑都严格忽略 IGNORED_DIRS 覆盖的路径。"""
    parts = Path(rel).parts
    return not parts or any(part in IGNORED_DIRS for part in parts)


def isolated_env(temp_root: Path, base: dict[str, str] | None = None, *,
                 cache_dir: Path | None = None, pycache_dir: Path | None = None) -> dict[str, str]:
    """构造隔离环境：临时目录可独立，缓存/字节码目录可直接复用任务共享目录。"""
    env = dict(os.environ if base is None else base)
    tmpdir = temp_root / "tmp"
    tmpdir.mkdir(parents=True, exist_ok=True)
    env.update({"TMPDIR": str(tmpdir), "TMP": str(tmpdir), "TEMP": str(tmpdir)})
    pycache = Path(pycache_dir) if pycache_dir is not None else temp_root / "pycache"
    pycache.mkdir(parents=True, exist_ok=True)
    env["PYTHONPYCACHEPREFIX"] = str(pycache)
    for key, rel in CACHE_ENV_SUBDIRS.items():
        if cache_dir is not None:
            sub = rel.split("/", 1)[1] if rel.startswith("cache/") else rel
            target = Path(cache_dir) / sub
        else:
            target = temp_root / rel
        target.mkdir(parents=True, exist_ok=True)
        env[key] = str(target)
    return env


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


def _file_exists_inside(repo: Path, rel: str) -> bool:
    if not evidence.safe_rel(rel):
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
    if not evidence.safe_rel(rel):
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
            if ignored_rel(rel):
                continue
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
                if status_code[0] == "R" and old_path and evidence.safe_rel(old_path):
                    entries[old_path] = {
                        "status": " D", "exists": False, "symlink": False, "hash": None,
                        "renamed_source": True,
                    }
            if path and evidence.safe_rel(path) and not ignored_rel(path):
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
        if not evidence.safe_rel(path) or ignored_rel(path):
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
    if head_before and head_after and head_before != head_after:
        rc, names = _git(repo, "diff", "--name-status", "--no-renames", f"{head_before}..{head_after}")
        if rc == 0:
            for line in names.splitlines():
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                code, path = parts[0], parts[-1]
                if not evidence.safe_rel(path) or ignored_rel(path):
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
        "committed_diff": "",  # Never persist raw diff text in task state.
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


def _link_readonly_dirs(root: Path, dest: Path, linked: list[str]) -> None:
    for rel in linked:
        src = (root / rel).resolve()
        dst = Path(dest) / rel
        if dst.exists() or dst.is_symlink():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(str(src), str(dst))


def _copy_isolated_copytree(project: Path, dest: Path) -> None:
    """通用回退：逐项忽略依赖/缓存/敏感文件，仅把已有 .venv 与 node_modules 以只读链接复用。"""
    root = Path(project)
    linked: list[str] = []

    def ignore(directory: str, names: list[str]) -> list[str]:
        base = Path(directory)
        ignored: list[str] = []
        for name in names:
            path = base / name
            if (name in LINKED_READONLY_DIRS and not path.is_symlink() and path.is_dir()
                    and not evidence.sensitive_path(name)):
                try:
                    rel = str(path.relative_to(root))
                except ValueError:
                    ignored.append(name)
                    continue
                linked.append(rel)
                ignored.append(name)
                continue
            if name in IGNORED_DIRS or evidence.sensitive_path(name):
                ignored.append(name)
                continue
            if path.is_symlink():
                ignored.append(name)
        return ignored

    shutil.copytree(project, dest, ignore=ignore, symlinks=False)
    _link_readonly_dirs(root, dest, linked)


def _copy_isolated_apfs(project: Path, dest: Path) -> list[str]:
    """macOS APFS 写时复制克隆；严格沿用相同忽略/敏感/只读依赖链接规则。"""
    root = Path(project).resolve()
    dest = Path(dest).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    linked: list[str] = []
    for current, dirs, files in os.walk(root, followlinks=False):
        base = Path(current)
        rel_base = base.relative_to(root)
        target_dir = dest / rel_base
        target_dir.mkdir(parents=True, exist_ok=True)
        kept_dirs: list[str] = []
        for name in dirs:
            path = base / name
            if path.is_symlink():
                continue
            if (name in LINKED_READONLY_DIRS and path.is_dir()
                    and not evidence.sensitive_path(name)):
                linked.append(str(path.relative_to(root)))
                continue
            if name in IGNORED_DIRS or evidence.sensitive_path(name):
                continue
            kept_dirs.append(name)
            (dest / path.relative_to(root)).mkdir(parents=True, exist_ok=True)
        dirs[:] = kept_dirs
        src_files: list[str] = []
        for name in files:
            path = base / name
            if name in IGNORED_DIRS or evidence.sensitive_path(name) or path.is_symlink():
                continue
            if path.is_file():
                src_files.append(str(path))
        for offset in range(0, len(src_files), 200):
            chunk = src_files[offset:offset + 200]
            proc = subprocess.run(["cp", "-c", "-p", "--", *chunk, str(target_dir)],
                                  capture_output=True, text=True, timeout=180)
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr.strip() or "APFS clone failed")
    return linked


def _copy_isolated(project: Path, dest: Path) -> None:
    """复制隔离副本：macOS 优先 APFS 克隆，不支持/跨卷时无缝回退 copytree。"""
    root = Path(project)
    if sys.platform == "darwin" and shutil.which("cp"):
        try:
            linked = _copy_isolated_apfs(root, Path(dest))
            _link_readonly_dirs(root, Path(dest), linked)
            return
        except Exception:
            shutil.rmtree(dest, ignore_errors=True)
    _copy_isolated_copytree(root, Path(dest))


def _sandbox_command(temp_root: Path, command: str,
                     extra_write_roots: list[Path] | None = None) -> list[str] | None:
    if sys.platform != "darwin":
        return None
    sb = shutil.which("sandbox-exec") or ("/usr/bin/sandbox-exec" if Path("/usr/bin/sandbox-exec").exists() else None)
    if not sb:
        return None
    roots = [Path(temp_root).resolve()]
    for root in extra_write_roots or []:
        resolved = Path(root).resolve()
        if resolved not in roots:
            roots.append(resolved)
    rules = []
    for root in roots:
        real = str(root).replace("\\", "\\\\").replace('"', '\\"')
        rules.append(f'(allow file-write* (subpath "{real}"))')
    profile = "(version 1)(allow default)(deny file-write*)" + "".join(rules) + (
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


def run_verify(project: Path, command: str | None, timeout_sec: int = 120,
               cache_dir: Path | None = None, pycache_dir: Path | None = None) -> dict[str, Any]:
    """隔离执行快验并明确区分：unconfigured / isolation_unavailable / cannot_start / failed / passed。

    单次验证使用独立临时目录（work + tmp，finally 清理）；cache_dir/pycache_dir 可选，
    直接复用本次任务隔离根内的热缓存（如 work/<id>/cache/<tool> 与 work/<id>/pycache）。
    """
    if not command or not str(command).strip():
        return _verify_result("unconfigured", command, ran=False, isolated=True, note="未配置验证命令")
    shared_cache: Path | None = None
    shared_pycache: Path | None = None
    if cache_dir is not None:
        shared_cache = Path(cache_dir)
        shared_pycache = (Path(pycache_dir) if pycache_dir is not None
                          else (shared_cache.parent / "pycache" if shared_cache.name == "cache"
                                else shared_cache / "pycache"))
        shared_cache.mkdir(parents=True, exist_ok=True)
        shared_pycache.mkdir(parents=True, exist_ok=True)
    temp_root = Path(tempfile.mkdtemp(prefix="adp-verify-"))
    work = temp_root / "work"
    started = time.time()
    try:
        extra_roots = [r for r in (shared_cache, shared_pycache) if r is not None]
        sandbox_cmd = _sandbox_command(temp_root, command, extra_roots)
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
        env = isolated_env(temp_root, cache_dir=shared_cache, pycache_dir=shared_pycache)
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



_VERIFY_ENV_LINE_PATTERNS = (
    (re.compile(r"^sandbox-exec:\s*", re.I),
     "sandbox-exec 沙箱执行失败，属于宿主环境限制"),
    (re.compile(r"\b(?:OSError|PermissionError)\b"),
     "沙箱/OS 环境报错（OSError/PermissionError），命令可能访问了受限路径或环境资源"),
    (re.compile(r"\berrno\s*(?:1|13|63)\b", re.I),
     "沙箱/OS 环境限制（Errno 1/13/63），命令可能硬写沙箱外路径或超出系统限制"),
    (re.compile(r":\s*operation not permitted\b", re.I),
     "沙箱写权限受限（Operation not permitted），命令可能硬写沙箱外路径（如 /tmp 或原仓）"),
    (re.compile(r"(?:^|:\s*)(?:af_unix path too long|socket filename too long)\b", re.I),
     "AF_UNIX socket 路径过长或系统路径限制，属于宿主环境限制"),
)
_VERIFY_ENV_SKIP_LINE = re.compile(
    r"^(?:assert\b|assertionerror\b|e\s+(?:assert|assertion)|file \"|traceback\b|def\b|class\b|"
    r"raise\b|return\b|(?:fail|error|failed|ok)\b|[A-Za-z_][\w.\[\]]*\s*=|#)", re.I)


def _is_env_error_candidate_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    if "assertionerror" in stripped.lower():
        return False
    if _VERIFY_ENV_SKIP_LINE.match(stripped):
        return False
    if ".py::" in stripped or (stripped.startswith("test_") and " " in stripped):
        return False
    return True


def detect_verify_environment_error(verification: dict[str, Any] | None) -> str | None:
    """按行识别真实 OS/沙箱错误，排除断言/测试名/源码行，避免把测试失败误判为环境错。"""
    if not isinstance(verification, dict) or verification.get("status") != "failed":
        return None
    for raw_line in str(verification.get("output") or "").splitlines():
        if not _is_env_error_candidate_line(raw_line):
            continue
        line = raw_line.strip()
        for pattern, description in _VERIFY_ENV_LINE_PATTERNS:
            if pattern.search(line):
                return description
    return None

REVIEW_FORMAT_FIX_PROMPT = (
    "你的上一条回复无法被严格解析为审查结论。不要重复审查过程，直接给出最终结论：\n"
    "第一行必须严格是以下三种之一（无 Markdown 加粗、无前缀、无多余空格，且全文只能有一个 REVIEW_VERDICT 行）：\n"
    "REVIEW_VERDICT: PASS\n"
    "REVIEW_VERDICT: NEEDS_CHANGES\n"
    "REVIEW_VERDICT: CANNOT_VERIFY\n"
    "若为 NEEDS_CHANGES，从第二行起按“位置/影响/证据/验证办法”列出每条问题；"
    "若为 CANNOT_VERIFY，从第二行起说明证据不足的原因。"
)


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
