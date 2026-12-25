"""决策日志：让每一次 Chat / Clarify / Goal 都能被回放和归因。

## 为什么决策日志是 P0

没有它，线上答错时只能问「是不是模型不行」；有了它，才能回答：

    是第 1 层规则短路错了？
    是第 2 层置信度低于阈值？
    还是 policy 把 R2 当成 R1 自动执行了？

事件里因此同时记录：输入哈希（不存原文）、信号、级联轨迹、
决定、置信度、风险等级、policy 版本、延迟。

## 隐私边界

默认**只存哈希和截断预览**，不存完整原文。预览会先过一遍
secret redaction —— `.env`、API key、token 不应该因为一次调试
进入日志。要完整回放，需要显式开启（当前未实现），并且日志本身
应有访问控制。

## 失败策略

写日志失败绝不能影响用户对话。`resolve_goal` 会吞掉 recorder 的异常；
这里的 `JsonlRecorder` 只负责写，不负责重试。
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

SCHEMA_VERSION = 1

_SECRET_PATTERNS = (
    re.compile(r"\b(?:sk|pk|ghp|gho|ghu|ghs|glpat|xox[baprs])[-_][A-Za-z0-9_-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(
        r"(?i)\b(?:api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?[^\s'\"]{6,}"
    ),
)


def redact(text: str) -> str:
    """把常见密钥形态替换掉。宁可多遮，不可漏。"""
    result = text or ""
    for pattern in _SECRET_PATTERNS:
        result = pattern.sub("[REDACTED]", result)
    return result


def input_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def append_jsonl(path: str | Path, payload: dict[str, Any]) -> None:
    """追加一行 JSON。调用方负责决定失败时是否吞掉异常。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


@dataclass(frozen=True)
class DecisionEvent:
    schema_version: int
    decision_id: str
    trace_id: str
    ts: float
    transport: str
    session_id: str

    input_hash: str
    input_preview: str
    input_chars: int
    cwd: str

    signals: dict[str, Any]
    trail: list[dict[str, str]]
    settled_by: str

    decision: str
    reason_code: str
    confidence: float | None
    risk_tier: str
    policy_version: str
    requires_confirmation: bool
    spec: dict[str, Any] | None

    latency_ms: float
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class DecisionRecorder(Protocol):
    def record(self, event: DecisionEvent) -> None: ...


class NullRecorder:
    """测试和「不想要日志」的调用方用。"""

    def record(self, event: DecisionEvent) -> None:
        return None


class JsonlRecorder:
    """线程安全的 JSONL 追加器。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def record(self, event: DecisionEvent) -> None:
        line = json.dumps(event.to_dict(), ensure_ascii=False, sort_keys=True)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")


def build_event(
    text: str,
    cascade: Any,
    resolution: Any,
    *,
    cwd: str | Path,
    transport: str,
    session_id: str,
    decision_id: str,
    latency_ms: float,
    error: str = "",
) -> DecisionEvent:
    """从级联结果和最终决定构造事件。**不导入 goal_resolver**，避免循环依赖。"""
    signals = getattr(cascade, "signals", None)
    spec = getattr(resolution, "spec", None)
    decision = _decision_kind(resolution)

    return DecisionEvent(
        schema_version=SCHEMA_VERSION,
        decision_id=decision_id,
        trace_id=decision_id,
        ts=time.time(),
        transport=transport,
        session_id=session_id,
        input_hash=input_hash(text),
        input_preview=redact((text or "")[:240]),
        input_chars=len(text or ""),
        cwd=str(cwd),
        signals=_signals_dict(signals),
        trail=[
            {"layer": layer, "outcome": outcome}
            for layer, outcome in (getattr(cascade, "trail", None) or [])
        ],
        settled_by=getattr(cascade, "settled_by", "") or "",
        decision=decision,
        reason_code=getattr(resolution, "reason", "") or "",
        confidence=_confidence(signals, resolution),
        risk_tier=_risk_tier(spec, resolution),
        policy_version=_policy_version(spec, resolution),
        requires_confirmation=bool(getattr(resolution, "requires_confirmation", False)),
        spec=_spec_dict(spec),
        latency_ms=round(latency_ms, 3),
        error=error,
    )


def _decision_kind(resolution: Any) -> str:
    return {
        "Goal": "goal",
        "Clarify": "clarify",
        "Chat": "chat",
    }.get(type(resolution).__name__, "unknown")


def _signals_dict(signals: Any) -> dict[str, Any]:
    if signals is None:
        return {}
    mentions = getattr(signals, "mentions", None) or []
    return {
        "has_code": getattr(signals, "has_code", False),
        "code_kind": getattr(signals, "code_kind", ""),
        "action": getattr(signals, "action", ""),
        "operation": getattr(signals, "operation", ""),
        "has_question": getattr(signals, "has_question", False),
        "undetermined": getattr(signals, "undetermined", False),
        "negated": getattr(signals, "negated", False),
        "hypothetical": getattr(signals, "hypothetical", False),
        "quoted_only": getattr(signals, "quoted_only", False),
        "weak_action": getattr(signals, "weak_action", False),
        "confidence": getattr(signals, "confidence", None),
        "scope_markers": list(getattr(signals, "scope_markers", None) or []),
        "matched": list(getattr(signals, "matched", None) or [])[:8],
        "mentions": [
            {
                "kind": mention.kind,
                "word": mention.word,
                "negated": mention.negated,
            }
            for mention in mentions[:8]
        ],
    }


def _spec_dict(spec: Any) -> dict[str, Any] | None:
    if spec is None:
        return None
    return {
        # objective 本质上是用户原文，不能整段落盘 —— 与 input_preview
        # 同样只留脱敏后的截断预览。
        "objective": redact(spec.objective)[:240],
        "objective_chars": len(spec.objective),
        "action": spec.action,
        "operation": getattr(spec, "operation", ""),
        "workspace_root": str(spec.workspace_root),
        "scope": list(spec.scope),
        "acceptance": spec.acceptance,
        "read_scope": list(spec.read_scope),
        "write_scope": list(spec.write_scope),
        "plan": spec.plan.to_dict() if spec.plan else None,
        "source": spec.source,
        "risk_tier": getattr(spec, "risk_tier", ""),
        "policy_version": getattr(spec, "policy_version", ""),
    }


def _confidence(signals: Any, resolution: Any) -> float | None:
    value = getattr(signals, "confidence", None) if signals is not None else None
    if value is None:
        value = getattr(resolution, "confidence", None)
    return value


def _risk_tier(spec: Any, resolution: Any) -> str:
    return getattr(spec, "risk_tier", "") or getattr(resolution, "risk_tier", "") or ""


def _policy_version(spec: Any, resolution: Any) -> str:
    return (
        getattr(resolution, "policy_version", "")
        or getattr(spec, "policy_version", "")
        or ""
    )
