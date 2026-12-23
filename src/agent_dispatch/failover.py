#!/usr/bin/env python3
"""P6 lightweight same-model provider failover helpers (standard library only).

Pure helpers used by the scheduler:
- provider alias/order normalisation
- dynamic model shortcut resolution (flash/pro/hy) with numeric version comparison
- cross-channel exact-model matching + explicit verified equivalence mappings
- provider error classification (channel unavailable vs. policy/business/context errors)
"""
from __future__ import annotations

import re
from typing import Any

DEFAULT_PROVIDER_ALIASES: dict[str, str] = {
    "wbg": "workbuddy-global",
    "wb": "workbuddy",
    "op": "opencode-go",
    "ds": "deepseek",
}
# 默认优先级；ds 默认属于付费渠道（见 DEFAULT_PAID_PROVIDERS），自动切换会停在它之前，
# 只有用户明确确认后才调用。
DEFAULT_PROVIDER_ORDER: list[str] = [
    "workbuddy-global", "workbuddy", "opencode-go", "deepseek",
]
DEFAULT_PAID_PROVIDERS: list[str] = ["deepseek"]

DEFAULT_MODEL_SHORTCUTS: dict[str, str] = {
    "flash": "dynamic:flash",
    "pro": "dynamic:pro",
    "hy": "dynamic:hy",
}

# B2 独立只读审查默认使用异构模型主备路由（按顺序尝试，渠道故障才切换）。
# 显式配置 [] 或任务传 review_model="same" 时回退为与 B1 同款锁定模型。
DEFAULT_REVIEW_MODELS: list[list[str]] = [
    ["opencode-go", "kimi-k3.1-pro"],
    ["workbuddy", "minimax-m4"],
]

# Pi 本机目录：ds 的 deepseek-flash 显示名是 DeepSeek V4.1 Flash，因此仅在显示名
# 核实为 4.1 时允许作为 deepseek-v4.1-flash 的可信等价；显示名漂移（如未来 4.2）
# 会被拒绝，避免盲目映射导致降级/错配。
DEFAULT_MODEL_EQUIVALENTS: dict[str, list[dict[str, Any]]] = {
    "deepseek-v4.1-flash": [
        {"provider": "deepseek", "model": "deepseek-flash",
         "expect_version": "4.1", "expect_name": "DeepSeek V4.1 Flash"},
    ],
}

# 严格锚定：排除 fast/preview/beta/rc/sg/highspeed 等变体。
FAMILY_ID_PATTERNS: dict[str, re.Pattern[str]] = {
    "flash": re.compile(r"^deepseek-v(\d+(?:\.\d+)*)-flash$", re.I),
    "pro": re.compile(r"^deepseek-v(\d+(?:\.\d+)*)-pro$", re.I),
    "hy": re.compile(r"^hy-?(\d+(?:\.\d+)*)-?flash-free$", re.I),
}
# 仅当 Pi 模型元数据（models-store.json 的显示名）明确给出稳定系列与版本时才使用。
FAMILY_NAME_PATTERNS: dict[str, re.Pattern[str]] = {
    "flash": re.compile(r"^deepseek\s+v?(\d+(?:\.\d+)*)\s+flash$", re.I),
    "pro": re.compile(r"^deepseek\s+v?(\d+(?:\.\d+)*)\s+pro$", re.I),
    "hy": re.compile(r"^hy\s*(\d+(?:\.\d+)*)\s*flash[\s-]*free$", re.I),
}
UNSTABLE_NAME_MARKERS = (
    "fast", "preview", "beta", "alpha", "rc", "dev", "exp", "experimental",
    "tiny", "mini", "lite", "nano", "vision", "vl", "audio", "highspeed",
    "thinking", "think", "sg",
)

PAID_APPROVAL_PREFIX = "authorize_paid:"


def resolve_alias(name: Any, aliases: dict[str, str] | None = None) -> str | None:
    """把别名解析成 Pi 的 canonical provider id；未知返回 None。"""
    if not isinstance(name, str):
        return None
    key = name.strip()
    if not key:
        return None
    table = aliases if isinstance(aliases, dict) else DEFAULT_PROVIDER_ALIASES
    if key in table:
        return str(table[key])
    lowered = key.lower()
    if lowered in table:
        return str(table[lowered])
    # 已是 canonical provider id（包括配置自定义的 provider）直接保留
    if re.match(r"^[A-Za-z0-9._-]+$", key):
        return key
    return None


def normalize_provider_list(values: Any, aliases: dict[str, str] | None = None) -> tuple[list[str], list[dict[str, Any]]]:
    known: list[str] = []
    skipped: list[dict[str, Any]] = []
    if isinstance(values, str):
        values = [part for part in re.split(r"[\s,]+", values.strip()) if part]
    if not isinstance(values, (list, tuple)):
        return known, skipped
    for item in values:
        provider = resolve_alias(item, aliases)
        if provider is None:
            skipped.append({"provider": str(item), "reason": "unknown_provider_alias"})
            continue
        if provider not in known:
            known.append(provider)
    return known, skipped


_REVIEW_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


def _known_provider_token(value: str, aliases: dict[str, str] | None = None) -> bool:
    table = aliases if isinstance(aliases, dict) else DEFAULT_PROVIDER_ALIASES
    key = value.strip()
    if not key:
        return False
    lowered = key.lower()
    return key in table or lowered in {str(k).lower() for k in table} or key in table.values() \
        or lowered in {str(v).lower() for v in table.values()}


def _validate_review_model_name(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError(f"审查模型非法：{value!r}（需要非空模型 id）")
    model = value.strip()
    if not model or model.lower() == "same" or not _REVIEW_MODEL_RE.match(model):
        raise ValueError(f"审查模型非法：{value!r}（需要明确的模型 id）")
    return model


def _parse_review_model_entry(entry: Any, aliases: dict[str, str] | None = None) -> list[str]:
    """解析单个审查候选：`op-kimi-k3.1-pro`、`opencode-go/kimi-k3.1-pro` 或 [provider, model]。"""
    table = aliases if isinstance(aliases, dict) else DEFAULT_PROVIDER_ALIASES
    if isinstance(entry, (list, tuple)):
        if len(entry) != 2 or not all(isinstance(item, str) and item.strip() for item in entry):
            raise ValueError(f"审查模型候选非法：{entry!r}（需要 [provider, model] 两个非空字符串）")
        provider_raw, model_raw = entry[0].strip(), entry[1].strip()
        provider = resolve_alias(provider_raw, table)
        if provider is None or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", provider):
            raise ValueError(f"审查模型渠道非法：{provider_raw!r}")
        model = _validate_review_model_name(model_raw)
        return [provider, model]
    if not isinstance(entry, str):
        raise ValueError(f"审查模型候选非法：{entry!r}（需要字符串或 [provider, model]）")
    raw = entry.strip()
    if not raw:
        raise ValueError("审查模型候选不能为空")
    if raw.lower() == "same" or _known_provider_token(raw, table):
        # provider-only（或 same）不是完整的渠道+模型候选
        raise ValueError(f"审查模型候选非法：{entry!r}（需要 渠道+模型，例如 op-kimi-k3.1-pro 或 opencode-go/kimi-k3.1-pro）")
    head, tail = split_model_shorthand(raw, table)
    if head is None:
        lowered_values = {str(v).lower(): str(v) for v in table.values()}
        for provider in sorted(set(table.values()), key=len, reverse=True):
            for sep in ("/", "-"):
                prefix = provider + sep
                if raw.lower().startswith(prefix.lower()) and len(raw) > len(prefix):
                    head, tail = provider, raw[len(prefix):]
                    break
            if head is not None:
                break
        if head is None and raw.split("/", 1)[0].lower() in lowered_values and "/" in raw:
            head = lowered_values[raw.split("/", 1)[0].lower()]
            tail = raw.split("/", 1)[1]
    if head is None:
        raise ValueError(f"审查模型候选非法：{entry!r}（必须带渠道前缀或 [provider, model]）")
    provider = resolve_alias(head, table)
    if provider is None or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", provider):
        raise ValueError(f"审查模型渠道非法：{head!r}")
    model = _validate_review_model_name(tail)
    return [provider, model]


def _looks_like_review_pair(value: Any, aliases: dict[str, str] | None = None) -> bool:
    return (isinstance(value, (list, tuple)) and len(value) == 2
            and all(isinstance(item, str) and item.strip() for item in value)
            and _known_provider_token(value[0], aliases))


def normalize_review_models(value: Any,
                            aliases: dict[str, str] | None = None) -> list[list[str]]:
    """把 review_models 配置/参数规范化为有序 [[provider, model], ...]；[] 表示沿用 B1 同款。"""
    if value is None:
        return []
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("review_models 不能为空字符串（沿用 B1 同款请显式使用 [] 或 same）")
        if raw.lower() == "same":
            return []
        parts = [part.strip() for part in raw.split(",")]
        if any(not part for part in parts):
            raise ValueError(f"review_models 非法：{value!r}")
        return [_parse_review_model_entry(part, aliases) for part in parts]
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"review_models 非法：{value!r}（需要数组）")
    if len(value) == 0:
        return []
    if all(isinstance(item, str) and item.strip().lower() == "same" for item in value):
        if len(value) == 1:
            return []
        raise ValueError(f"review_models 非法：{value!r}")
    if _looks_like_review_pair(value, aliases):
        return [_parse_review_model_entry(list(value), aliases)]
    normalized: list[list[str]] = []
    for item in value:
        if isinstance(item, str) and item.strip().lower() == "same":
            raise ValueError("review_models 中不能混用 same 与其他候选")
        if isinstance(item, str) and "," in item:
            raise ValueError(f"review_models 单个候选不能包含逗号：{item!r}")
        normalized.append(_parse_review_model_entry(item, aliases))
    return normalized


def normalize_review_model(value: Any, aliases: dict[str, str] | None = None) -> list[list[str]]:
    """解析任务级单个 review_model；`same` 返回 [] 表示强制与开发同款。"""
    if not isinstance(value, str):
        raise ValueError(f"review_model 非法：{value!r}（需要字符串）")
    raw = value.strip()
    if not raw:
        raise ValueError("review_model 不能为空字符串")
    if raw.lower() == "same":
        return []
    if "," in raw:
        raise ValueError("review_model 只接受单个渠道+模型；多个备选请用 review_models")
    return [_parse_review_model_entry(raw, aliases)]


def split_model_shorthand(model_request: Any,
                          aliases: dict[str, str] | None = None) -> tuple[str | None, str]:
    """支持 `wb/flash`、`wb-flash`（前缀为已知 provider 别名），返回 (start_alias, rest)。

    连字符形式只匹配别名键（wb wbg op ds 等），避免把 canonical provider 前缀的
    模型 id（如 `deepseek-v4.1-flash`）误拆成渠道前缀。
    """
    if not isinstance(model_request, str):
        return None, ""
    raw = model_request.strip()
    if not raw:
        return None, ""
    table = aliases if isinstance(aliases, dict) else DEFAULT_PROVIDER_ALIASES
    if "/" in raw:
        head, tail = raw.split("/", 1)
        if head in table or head in table.values():
            return head, tail.strip()
    for name in sorted(table.keys(), key=len, reverse=True):
        prefix = name + "-"
        if raw.startswith(prefix) and len(raw) > len(prefix):
            return name, raw[len(prefix):].strip()
    return None, raw


def parse_version(text: Any) -> tuple[int, ...] | None:
    if not isinstance(text, str):
        return None
    match = re.search(r"(\d+(?:\.\d+)*)", text)
    if not match:
        return None
    try:
        return tuple(int(part) for part in match.group(1).split("."))
    except ValueError:
        return None


def version_key(text: Any) -> tuple[int, ...] | None:
    """补零比较 4.10 > 4.2；返回固定长度 tuple 方便比较。"""
    parsed = parse_version(text)
    if parsed is None:
        return None
    return parsed + (0,) * max(0, 6 - len(parsed))


def canonical_model_id(family: str, version: str) -> str:
    if family == "flash":
        return f"deepseek-v{version}-flash"
    if family == "pro":
        return f"deepseek-v{version}-pro"
    if family == "hy":
        return f"hy{version}flash-free"
    return ""


def has_unstable_marker(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in UNSTABLE_NAME_MARKERS)


def resolve_dynamic_model(family: str, provider_models: list[str],
                          model_names: dict[str, str] | None = None) -> dict[str, Any]:
    """从单个渠道的 Pi 目录里按数字版本选最新稳定精确型号。

    provider_models: 该渠道在 Pi 目录中的 model id 列表。
    model_names: 该渠道的显示名映射 model_id -> display name（可选）。
    返回 status=resolved / none / ambiguous，附带 canonical 与 channel_model。
    """
    names = model_names or {}
    id_pattern = FAMILY_ID_PATTERNS.get(family)
    name_pattern = FAMILY_NAME_PATTERNS.get(family)
    if id_pattern is None:
        return {"status": "unknown_family", "family": family}
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for model_id in provider_models:
        match = id_pattern.match(model_id)
        if match:
            version = match.group(1)
            key = version_key(version)
            if key is None:
                continue
            canonical = canonical_model_id(family, version)
            if (model_id, canonical) not in seen:
                seen.add((model_id, canonical))
                candidates.append({"version": version, "key": key, "canonical": canonical,
                                   "channel_model": model_id, "source": "id"})
            continue
        display = names.get(model_id)
        if display and not has_unstable_marker(display):
            name_match = name_pattern.match(display.strip())
            if name_match:
                version = name_match.group(1)
                key = version_key(version)
                if key is None:
                    continue
                canonical = canonical_model_id(family, version)
                if (model_id, canonical) not in seen:
                    seen.add((model_id, canonical))
                    candidates.append({"version": version, "key": key, "canonical": canonical,
                                       "channel_model": model_id, "source": "name"})
    if not candidates:
        return {"status": "none", "family": family}
    best_key = max(item["key"] for item in candidates)
    top = [item for item in candidates if item["key"] == best_key]
    canonicals = {item["canonical"] for item in top}
    if len(canonicals) > 1 or len(top) > 1:
        return {
            "status": "ambiguous", "family": family,
            "candidates": [item["canonical"] for item in top],
            "models": [item["channel_model"] for item in top],
        }
    chosen = top[0]
    return {"status": "resolved", "family": family, "version": chosen["version"],
            "canonical": chosen["canonical"], "channel_model": chosen["channel_model"],
            "source": chosen["source"]}


def _normalize_name(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip()).lower()


def verify_equivalence(provider: str, mapped_model: str, canonical: str,
                       entry: dict[str, Any], display_name: str | None) -> tuple[bool, str]:
    """核实显式可信等价映射的版本；没有可信版本证据时拒绝，绝不按配置放行。"""
    expect_version = entry.get("expect_version")
    expect_name = entry.get("expect_name")
    canonical_version = parse_version(canonical) if any(ch.isdigit() for ch in canonical) else None
    if not expect_version:
        if canonical_version is None:
            return False, "mapping_expect_version_missing"
        expect_version = ".".join(map(str, canonical_version))
    elif canonical_version is not None:
        if version_key(".".join(map(str, canonical_version))) != version_key(str(expect_version)):
            return False, "mapping_canonical_version_mismatch"
    id_version = parse_version(mapped_model) if any(ch.isdigit() for ch in mapped_model) else None
    name_version = parse_version(display_name) if display_name and any(ch.isdigit() for ch in display_name) else None
    expect_key = version_key(str(expect_version))
    id_ok = id_version is not None and version_key(".".join(map(str, id_version))) == expect_key
    name_ok = name_version is not None and version_key(".".join(map(str, name_version))) == expect_key
    # 若映射后的 model id 自带版本号，必须与期望版本一致
    if id_version is not None and not id_ok:
        return False, "mapping_id_version_mismatch"
    # 有显示名元数据时严格核对显示名版本/名称与稳定性
    if display_name:
        normalized = _normalize_name(display_name)
        if has_unstable_marker(display_name):
            if not (expect_name and normalized == _normalize_name(expect_name)):
                return False, "mapping_display_unstable"
        if expect_name and normalized != _normalize_name(expect_name):
            return False, "mapping_display_drift"
        if name_version is not None:
            if not name_ok:
                return False, "mapping_display_version_mismatch"
        else:
            return False, "mapping_display_version_unknown"
    elif id_version is None or not id_ok:
        # 既无显示名证据、id 也不带可信版本：无法确认别名当前指向哪个版本，必须拒绝。
        return False, "mapping_version_unverified"
    return True, "verified"

def channel_model_for(provider: str, canonical: str, rows: set[tuple[str, str]],
                      equivalents: dict[str, list[dict[str, Any]]] | None,
                      model_names: dict[str, str] | None = None) -> tuple[str | None, str]:
    """给定锁定的 canonical 型号，返回该渠道应使用的精确 model id 与匹配方式。"""
    if (provider, canonical) in rows:
        return canonical, "exact"
    table = equivalents if isinstance(equivalents, dict) else {}
    entries = table.get(canonical) or []
    if not isinstance(entries, list):
        return None, "model_mismatch_not_same"
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("provider") != provider:
            continue
        mapped = str(entry.get("model") or "")
        if not mapped or (provider, mapped) not in rows:
            continue
        display = None
        if isinstance(model_names, dict):
            display = model_names.get(f"{provider}/{mapped}") or model_names.get(mapped)
        ok, note = verify_equivalence(provider, mapped, canonical, entry, display)
        if ok:
            return mapped, f"equivalent:{note}"
        return None, f"equivalence_unverified:{note}"
    return None, "model_mismatch_not_same"


def count_real_switches(trail: Any) -> int:
    """只统计真实发生的跨渠道切换；开始、取消、枯竭（to_provider 为空）与同渠道不计。"""
    if not isinstance(trail, list):
        return 0
    count = 0
    for item in trail:
        if not isinstance(item, dict):
            continue
        from_provider = item.get("from_provider")
        to_provider = item.get("to_provider")
        if from_provider and to_provider and from_provider != to_provider:
            count += 1
    return count


def has_valid_paid_approval(task: dict[str, Any], provider: str, canonical: str,
                            channel_model: str) -> bool:
    """校验付费批准只对当前任务、该渠道与准确锁定版本生效。"""
    if not isinstance(task, dict):
        return False
    approved = task.get("approved_paid")
    if not isinstance(approved, dict):
        return False
    task_id = task.get("id")
    if not task_id or approved.get("task_id") != task_id:
        return False
    if approved.get("provider") != provider:
        return False
    if not canonical or approved.get("canonical") != canonical:
        return False
    if not channel_model or approved.get("model") != channel_model:
        return False
    approval_id = approved.get("approval_id")
    if not approval_id:
        return False
    history = task.get("approval_history") or []
    entry = next((item for item in history
                  if isinstance(item, dict) and item.get("approval_id") == approval_id), None)
    if entry is None:
        return False
    if entry.get("task_id") != task_id or entry.get("operation") != "authorize_paid":
        return False
    if entry.get("status") != "approved":
        return False
    scope = entry.get("scope") or []
    if not isinstance(scope, (list, tuple)) or f"{provider}:{channel_model}" not in scope:
        return False
    return True


# --------------------------------------------------------------------- errors
_CHANNEL_ERROR_MARKERS = (
    "可尝试 0/", "无可用账号", "pool_unavailable", "暂不可用（可尝试 0", "暂不可用(可尝试 0",
    "pool unavailable", "no available account", "quota", "额度", "out-of-credit", "out of credit",
    "insufficient", "rate limit", "rate_limit", "ratelimit", "限流", "too many requests",
    "429", "overloaded", "529", "503", "502", "500", "504", "service unavailable",
    "server error", "internal error", "bad gateway", "timeout", "timed out", "超时",
    "etimedout", "econnrefused", "econnreset", "econnaborted", "enotfound", "esockettimedout",
    "und_err_socket", "und_err_", "other side closed", "socket disconnected", "socket closed",
    "disconnect", "fetch failed", "socket hang up", "network error", "connection reset",
    "connection refused", "connection timeout", "stream error", "stream interrupted", "broken pipe",
    "401", "unauthorized", "authentication", "认证", "登录失效", "invalid api key",
    "model not found", "model_not_found", "模型不存在", "模型下架", "model_unavailable",
    "deprecated", "disabled model", "rate_limit_exceeded", "temporarily unavailable",
    "provider_error", "upstream", "服务异常", "provider 暂不可用",
)
_POLICY_DENIED_MARKERS = (
    "policy denied", "policy_denied", "permission denied", "permission_denied",
    "not allowed", "forbidden by policy", "sandbox", "approval denied", "access denied",
    "策略拒绝", "权限拒绝", "无权限", "权限不足", "安全策略", "拒绝访问", "禁止访问",
    "operation not permitted", "denied by policy",
)
_CONTEXT_ERROR_MARKERS = (
    "session not found", "no such session", "context lost", "context window",
    "上下文丢失", "会话不存在", "会话丢失", "无法恢复会话", "conversation not found",
)
_BUSINESS_ERROR_MARKERS = (
    "invalid tool", "tool execution failed", "tool execution error", "tool error",
    "tool timeout", "tool timed out", "bash timed out", "shell timed out", "command timed out",
    "command timeout", "command failed", "process timed out", "execution timed out",
    "execution timeout", "工具超时", "命令超时", "工具执行超时",
    "参数错误", "invalid argument", "invalid request", "业务错误", "business error",
    "syntax error", "syntaxerror", "compile error", "compilation failed", "typeerror",
    "nameerror", "referenceerror", "modulenotfounderror", "importerror", "traceback",
    "assertionerror", "exit code", "exit status", "non-zero exit", "process exited",
    "file not found", "file does not exist", "no such file", "no such file or directory",
    "enoent", "cannot find file", "路径不存在", "文件不存在",
    "unprocessable", "bad request", "400",
)


def classify_provider_error(message: Any) -> str:
    """把 Pi 报告的错误分类；只有渠道类失败才允许自动切换 Provider。"""
    text = str(message or "").lower()
    if not text:
        return "provider_error"
    if any(marker in text for marker in _POLICY_DENIED_MARKERS):
        return "policy_denied"
    if any(marker in text for marker in _CONTEXT_ERROR_MARKERS):
        return "context_loss"
    # 业务/工具错误优先于宽泛的渠道标记（例如编译错误里的行号 500、工具命令超时、
    # 文件不存在里的 not found），绝不能被误判为渠道类故障。
    if any(marker in text for marker in _BUSINESS_ERROR_MARKERS):
        return "non_channel_error"
    if any(marker in text for marker in _CHANNEL_ERROR_MARKERS):
        return "pool_unavailable" if ("可尝试 0/" in text or "无可用账号" in text
                                      or "pool_unavailable" in text or "暂不可用（可尝试 0" in text
                                      or "暂不可用(可尝试 0" in text) else "channel_unavailable"
    return "provider_error"


SWITCHABLE_KINDS = {"pool_unavailable", "channel_unavailable", "provider_error", "empty_result", "interrupted"}
NON_SWITCH_KINDS = {"cancelled", "model_mismatch", "session_mismatch", "policy_denied",
                    "context_loss", "non_channel_error", "executor_stop_unconfirmed"}


def review_channel_failure(review: dict[str, Any]) -> tuple[bool, str]:
    """独立只读审查：仅渠道类错误/空响应允许换同款 Provider；中断/越权/会话无效不切换。"""
    if not isinstance(review, dict):
        return False, ""
    if (review.get("session_invalid") or review.get("skill_invalid") or review.get("aborted")
            or review.get("timeout_reason")):
        return False, ""
    error = review.get("error")
    if error:
        kind = classify_provider_error(error)
        if kind in SWITCHABLE_KINDS:
            return True, kind
        return False, kind
    if review.get("settled") and not str(review.get("final_text") or "").strip():
        return True, "empty_result"
    return False, ""
