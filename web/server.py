"""Web 入口：预览结构化意图和任务契约。

这里刻意**不执行 agent**：
  - 不调用工具、不写文件、不跑 ReAct；
  - 只回答「这句话被判成了什么，为什么」。
这样网页端可以安全地给意图识别做人工回归，也不会把一次误判
直接变成对仓库的修改。

生产形态下这一层应该是 transport adapter 之一（web / slack / feishu），
核心消费带类型的 span。当前第一步先做「整段文本 + 多行粘贴」，
至少把 CLI 逐行 input() 的输入损失消掉。
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, replace
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Literal

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from agent.goal_resolver import Chat, Clarify, Goal  # noqa: E402
from agent.policy import risk_label  # noqa: E402
from agent.structured_turn import StructuredSession as WebSession  # noqa: E402
from agent.structured_turn import resolve_structured_turn as _resolve_structured_turn  # noqa: E402
from agent.structured_turn import semantic_client  # noqa: E402
from intent.taxonomy import operation_label  # noqa: E402
from telemetry.decision_log import (  # noqa: E402
    JsonlRecorder,
    append_jsonl,
    build_event,
    redact,
)

_WEB_DIR = Path(__file__).resolve().parent
_STATIC_DIR = _WEB_DIR / "static"
_DEFAULT_CWD = _PROJECT_ROOT
_DATA_DIR = _PROJECT_ROOT / ".openclaw"
_DECISIONS_PATH = _DATA_DIR / "decisions.jsonl"
_FEEDBACK_PATH = _DATA_DIR / "feedback.jsonl"

# 决策日志与反馈默认落盘到项目下的 .openclaw/（已 gitignore）。
# 测试可以把它替换成 NullRecorder，避免污染真实日志。
RECORDER = JsonlRecorder(_DECISIONS_PATH)

app = FastAPI(title="OpenClaw Intent Console", version="0.1.0")
app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")


# ---------------------------------------------------------------------------
# 会话状态
# ---------------------------------------------------------------------------


class SessionStore:
    """每个浏览器标签页一个 StructuredSession。

    只存在内存里：这是调试台，不是多租户服务。重启丢状态是可接受的，
    也避免把「跨轮澄清」误做成持久化的用户画像。
    """

    def __init__(self) -> None:
        self._sessions: dict[str, WebSession] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def get(self, session_id: str) -> tuple[WebSession, threading.Lock]:
        with self._guard:
            if session_id not in self._sessions:
                self._sessions[session_id] = WebSession()
                self._locks[session_id] = threading.Lock()
            return self._sessions[session_id], self._locks[session_id]

    def reset(self, session_id: str) -> None:
        with self._guard:
            session = self._sessions.get(session_id)
            lock = self._locks.get(session_id)
        if session is not None:
            with lock:
                session.clear(forget_task=True)
                session.cwd = None

    def count(self) -> int:
        with self._guard:
            return len(self._sessions)


SESSIONS = SessionStore()
_FEEDBACK: list[dict[str, Any]] = []
_FEEDBACK_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 请求 / 响应
# ---------------------------------------------------------------------------


class AnalyzeRequest(BaseModel):
    router: Literal["structured"] = "structured"
    session_id: str = Field(default="", max_length=128)
    text: str = Field(default="", max_length=200_000)
    cwd: str = Field(default="", max_length=4096)


class ResetRequest(BaseModel):
    session_id: str = Field(max_length=128)


class FeedbackRequest(BaseModel):
    session_id: str = Field(default="", max_length=128)
    decision_id: str = Field(default="", max_length=64)
    action: str = Field(max_length=16)
    edited_text: str = Field(default="", max_length=200_000)


def _resolve_cwd(raw: str) -> tuple[Path, bool]:
    try:
        candidate = Path(raw).expanduser() if raw.strip() else _DEFAULT_CWD
        if not candidate.is_absolute():
            candidate = _DEFAULT_CWD / candidate
        candidate = candidate.resolve()
        return candidate, candidate.is_dir()
    except (OSError, RuntimeError, ValueError):
        return _DEFAULT_CWD, False


def _spec_payload(spec: Any) -> dict[str, Any]:
    return {
        "objective": spec.objective,
        "action": spec.action,
        "operation": spec.operation,
        "operation_label": operation_label(spec.operation),
        "workspace_root": str(spec.workspace_root),
        "scope": list(spec.scope),
        "acceptance": spec.acceptance,
        "acceptance_label": spec.acceptance_label,
        "source": spec.source,
        "proposal": spec.proposal(),
        "risk_tier": spec.risk_tier,
        "risk_label": risk_label(spec.risk_tier),
        "policy_version": spec.policy_version,
        "plan": spec.plan.to_dict() if spec.plan else None,
        "read_scope": list(spec.read_scope),
        "write_scope": list(spec.write_scope),
        "protected_files": list(spec.protected_files),
        "commit_policy": spec.commit_policy,
        "requirement_checks": [check.to_dict() for check in spec.requirement_checks],
        **({"runtime_profile": spec.runtime_profile.to_dict()} if spec.runtime_profile else {}),
    }


def _decision_payload(resolved: Any) -> dict[str, Any]:
    common = {
        "reason": resolved.reason,
        "decision_id": getattr(resolved, "decision_id", ""),
        "operation": getattr(resolved, "operation", ""),
        "operation_label": operation_label(
            getattr(resolved, "operation", "")),
        "confidence": getattr(resolved, "confidence", None),
        "risk_tier": resolved.risk_tier,
        "risk_label": risk_label(resolved.risk_tier),
        "policy_version": getattr(resolved, "policy_version", ""),
        "requires_confirmation": getattr(resolved, "requires_confirmation", False),
    }
    if isinstance(resolved, Goal):
        return {"kind": "goal", **common, "spec": _spec_payload(resolved.spec)}
    if isinstance(resolved, Clarify):
        return {
            "kind": "clarify",
            **common,
            "question": resolved.question,
        }
    # Chat：resolved 一定是 Chat；这里不 isinstance 是为了让
    # 「未来新增决定类型」时退化成最小信息，而不是 500。
    return {
        "kind": "chat",
        **common,
        "hint": getattr(resolved, "hint", ""),
    }


@app.get("/")
def index() -> FileResponse:
    return FileResponse(_STATIC_DIR / "index.html")


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "cwd": str(_DEFAULT_CWD),
        "sessions": SESSIONS.count(),
        "feedback": len(_FEEDBACK),
    }


def resolve_structured_turn(text, cwd, session, *, cwd_exists=True, client_factory=None,
                            requirement_checks=(), runtime_profile=None):
    return _resolve_structured_turn(
        text, cwd, session, cwd_exists=cwd_exists,
        client_factory=client_factory or semantic_client,
        requirement_checks=requirement_checks, runtime_profile=runtime_profile,
    )


def analyze_structured(text, cwd, session, session_id, *, cwd_exists=True):
    started = time.perf_counter()
    # 先取得类型化决策并更新会话，再用同一个 decision_id 关联日志和前端响应。
    result, resolved = resolve_structured_turn(text, cwd, session, cwd_exists=cwd_exists)
    decision_id = resolved.decision_id
    elapsed = round((time.perf_counter() - started) * 1000, 2)
    try:
        event = build_event(text, None, resolved, cwd=cwd, transport="web_structured",
                            session_id=session_id, decision_id=decision_id, latency_ms=elapsed)
        RECORDER.record(replace(event, settled_by=result.source, error=result.reason))
    except Exception:  # 决策日志写入失败时，前端仍能收到分析结果。
        pass
    # 前端的 pending 用来展示追问，下一轮实际绑定读取的是 session 中的状态。
    return {"decision_id": decision_id, "elapsed_ms": elapsed, "decision": _decision_payload(resolved),
            "interpretation": asdict(result),
            "pending": {"kind": resolved.reason, "original_text": text} if isinstance(resolved, Clarify) else None}


@app.post("/api/analyze")
def analyze(request: AnalyzeRequest) -> dict[str, Any]:
    session_id = request.session_id.strip() or uuid.uuid4().hex
    cwd, cwd_exists = _resolve_cwd(request.cwd)
    session, lock = SESSIONS.get(session_id)
    # 同一 session 串行：StructuredSession 不是线程安全的，而跨轮澄清
    # 恰恰要求「上一轮的 pending」在下一轮之前稳定可见。
    with lock:
        # 追问只在同一个工作目录下延续。
        if session.cwd != cwd:
            session.clear(forget_task=True)
            session.cwd = cwd
        payload = analyze_structured(request.text, cwd, session, session_id, cwd_exists=cwd_exists)
        payload["router"] = "structured"
    payload["session_id"] = session_id
    payload["cwd"] = str(cwd)
    payload["cwd_exists"] = cwd_exists
    return payload


@app.post("/api/reset")
def reset(request: ResetRequest) -> dict[str, Any]:
    SESSIONS.reset(request.session_id)
    return {"ok": True, "session_id": request.session_id, "pending": None}


@app.post("/api/feedback")
def feedback(request: FeedbackRequest) -> dict[str, Any]:
    if request.action not in {"accept", "decline", "edit"}:
        raise HTTPException(status_code=400, detail="action must be accept/decline/edit")
    entry = {
        "ts": time.time(),
        "session_id": request.session_id,
        "decision_id": request.decision_id,
        "action": request.action,
        # 用户可能把整段代码贴进「改成什么」里 —— 落盘前先脱敏。
        "edited_text": redact(request.edited_text),
    }
    with _FEEDBACK_LOCK:
        _FEEDBACK.append(entry)
        try:
            append_jsonl(_FEEDBACK_PATH, entry)
        except OSError:
            # 反馈端点不该因为磁盘问题失败；内存里仍然保留了这一条。
            pass
    return {"ok": True, "recorded": len(_FEEDBACK)}


@app.get("/api/feedback")
def list_feedback() -> dict[str, Any]:
    with _FEEDBACK_LOCK:
        return {"count": len(_FEEDBACK), "items": list(_FEEDBACK)}


def main() -> None:
    parser = argparse.ArgumentParser(description="OpenClaw 意图调试台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
