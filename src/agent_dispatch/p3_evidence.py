"""P3 task scope and review evidence. Never serialize the working-file cache."""
from __future__ import annotations

import difflib
import fnmatch
import hashlib
import re
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

MAX_DIFF_CHARS = 4000
MAX_FILE_BYTES = 4_000_000
MAX_CACHE_BYTES = 20_000_000
WHOLE_PROJECT = {"项目目录内", "项目目录", "全项目", "*", "all", "project"}


class EvidenceUnavailable(Exception):
    """The exact task delta cannot be reconstructed safely."""


def safe_rel(rel: str) -> bool:
    return bool(rel and not Path(rel).is_absolute() and ".." not in Path(rel).parts)


def scope_patterns(scope: str | list[str] | None) -> tuple[str, ...]:
    """Empty means invalid. Only the whole legacy value can mean all files."""
    if isinstance(scope, str):
        value = scope.strip()
        if value in WHOLE_PROJECT:
            return ("**",)
        # Preserve the old single positive instruction, never mine paths from prose.
        value = re.sub(r"^(?:项目目录内)?(?:仅允许修改|只允许修改|仅修改|只修改|仅限)\s*", "", value)
        value = re.sub(r"[,，]\s*(?:项目目录内)?其他文件不要动[。.]?$", "", value)
        items = [s.strip() for s in re.split(r"[,，;；]", value)]
        # Legacy strings are restricted to simple path expressions. Pass arbitrary
        # path names (including spaces and Unicode) as separate array elements.
        if any(not re.fullmatch(r"[A-Za-z0-9@_./*?+\[\]-]+", s) for s in items):
            return ()
    elif isinstance(scope, list):
        items = scope
    else:
        return ()
    result = []
    for item in items:
        if not isinstance(item, str) or not item.strip() or item.startswith("/") or any(c in item for c in "\n\r\x00\\"):
            return ()
        pattern = item.removeprefix("./").removesuffix("/")
        if not safe_rel(pattern) or any(p in ("", ".") for p in pattern.split("/")):
            return ()
        result.append(pattern)
    return tuple(result)


def _matches(pattern: str, rel: str) -> bool:
    if not any(c in pattern for c in "*?["):
        return rel == pattern or rel.startswith(pattern + "/")
    parts, path = pattern.split("/"), rel.split("/")

    @lru_cache(maxsize=None)
    def match(i: int, j: int) -> bool:
        if i == len(parts):
            return j == len(path)
        if parts[i] == "**":
            return match(i + 1, j) or (j < len(path) and match(i, j + 1))
        return j < len(path) and fnmatch.fnmatchcase(path[j], parts[i]) and match(i + 1, j + 1)

    return match(0, 0)


def scope_allows(allowed_scope: str | list[str] | None, rel_path: str,
                 approved: list[str] | None = None) -> bool:
    return safe_rel(rel_path) and (
        rel_path in (approved or []) or any(_matches(p, rel_path) for p in scope_patterns(allowed_scope))
    )


SENSITIVE_ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template")


def sensitive_path(rel: str) -> bool:
    for name in Path(rel.lower()).parts:
        # 明确的样例/模板 env（.env.example 等）不是真实凭据，允许参与验证与审查
        if name.startswith(".env") and name.endswith(SENSITIVE_ENV_TEMPLATE_SUFFIXES):
            continue
        if (name in {".ssh", ".aws", ".gnupg", ".netrc", ".npmrc", ".pypirc", "auth.json",
                     "credentials", "credentials.json", "secrets", ".secrets", "id_rsa", "id_ed25519"}
                or name.startswith((".env", "credentials.", "secrets.", "id_ecdsa"))
                or name.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".env", ".keystore"))):
            return True
    return False


def _read(repo: Path, rel: str) -> bytes | None:
    fp = repo / rel
    try:
        if not safe_rel(rel) or sensitive_path(rel) or fp.is_symlink():
            return None
        if not fp.resolve().is_relative_to(repo.resolve()) or not fp.is_file():
            return None
        with fp.open("rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
        if len(data) <= MAX_FILE_BYTES and not _private(data):
            return data
    except (OSError, RuntimeError):
        pass
    return None


def _private(data: bytes) -> bool:
    return bool(re.search(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", data))


def capture_baseline(repo: Path, snapshot: dict[str, Any], scope: str | list[str]) -> dict[str, bytes]:
    """Only pre-existing edits need memory. Never save a prefix as a complete file."""
    cache: dict[str, bytes] = {}
    remaining = MAX_CACHE_BYTES
    for rel, entry in snapshot["entries"].items():
        if not entry.get("exists") or entry.get("symlink") or not scope_allows(scope, rel):
            continue
        data = _read(repo, rel)
        if data is not None and len(data) <= remaining and hashlib.sha256(data).hexdigest() == entry.get("hash"):
            cache[rel] = data
            remaining -= len(data)
    return cache


def _original(repo: Path, rel: str, changes: dict, baseline: dict, cache: dict[str, bytes]) -> bytes:
    entry = baseline.get("entries", {}).get(rel)
    if entry is not None:
        if not entry.get("exists"):
            return b""
        if rel not in cache:
            raise EvidenceUnavailable(f"{rel} 缺少派活前的完整内容，无法确认本次差异")
        return cache[rel]
    if rel in changes["added"]:
        return b""
    head = baseline.get("head") or changes.get("head_before")
    if head and re.fullmatch(r"[0-9a-f]{40,64}", head):
        try:
            data = subprocess.run(["git", "cat-file", "blob", f"{head}:{rel}"], cwd=repo,
                                  capture_output=True, check=True, timeout=30).stdout
            if len(data) <= MAX_FILE_BYTES and not _private(data):
                return data
        except (OSError, subprocess.SubprocessError):
            pass
    raise EvidenceUnavailable(f"{rel} 无法读取派活时的 Git 文件版本")


def diff_evidence_text(repo: Path, changes: dict, baseline: dict | None = None,
                       cache: dict[str, bytes] | None = None) -> str:
    """Compute the complete delta first. Limit only what is shown to B2."""
    chunks = []
    for rel in changes["files"]:
        if not safe_rel(rel) or sensitive_path(rel):
            raise EvidenceUnavailable(f"{rel} 不允许生成正文证据")
        if (repo / rel).is_symlink():
            chunks.append(f"文件 {rel}: (符号链接，跳过读取)")
            continue
        before = _original(repo, rel, changes, baseline or {}, cache or {})
        after = b"" if rel in changes["deleted"] else _read(repo, rel)
        if after is None or b"\0" in before or b"\0" in after:
            raise EvidenceUnavailable(f"{rel} 无法安全取得完整文本差异")
        try:
            old, new = before.decode("utf-8"), after.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise EvidenceUnavailable(f"{rel} 不是可审查的 UTF-8 文本") from exc
        lines = difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                     fromfile=rel + " (baseline)", tofile=rel + " (now)", n=3)
        delta = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                        for line in lines)
        if not delta:
            delta = f"文件 {rel} 正文相同或为空，请核对文件状态。\n"
        chunks.append(delta)
    full = "\n".join(chunks)
    if len(full) > MAX_DIFF_CHARS:
        return full[:MAX_DIFF_CHARS] + "\n[仅展示部分差异，请逐文件核实，证据不足返回 CANNOT_VERIFY]"
    return full
