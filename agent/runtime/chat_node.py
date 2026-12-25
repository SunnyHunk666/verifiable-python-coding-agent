"""Build a ReAct model request and route the response."""
from __future__ import annotations

import uuid
from typing import Any, Tuple

from openai import APIConnectionError, APITimeoutError, InternalServerError, RateLimitError

from agent.planning.decisions import Chat
from agent.runtime.automatic_closeout import (
    _close_test_conflict_after_model_failure,
    _finish_verified_goal,
    _review_test_conflict,
)
from agent.runtime.goal_messages import _current_requirements
from agent.verification.closeout_guard import record_after_model_timeout
from core.context import RuntimeContext, get_context
from core.llm import call_llm
from core.node import Node


class ChatNode(Node):
    """调用 LLM，打印 assistant content，并按 tool_calls 决定 agent loop 是否继续。

    通过 ctx["conv_mem"] 的 ConversationMemory 管理消息，
    自动享受持久化和上下文压缩。
    """

    def __init__(
        self,
        context: RuntimeContext | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._context = context

    @property
    def ctx(self) -> RuntimeContext:
        """显式注入的上下文优先；没有才回退到全局当前上下文。

        这正是多 runtime 隔离的基础：即使全局指针被另一个 agent 切走，
        持有 ctx 的节点仍然只读写自己那份状态。
        """
        return self._context if self._context is not None else get_context()

    def exec(self, payload: Any) -> Tuple[str, Any]:
        conv_mem = self.ctx["conv_mem"]

        # 回合开始前才检查上下文：此时上一批工具结果已全部落地，消息列表
        # 是完整的。放在 add_message 里会切在 assistant(tool_calls) 与它的
        # tool 结果之间（见 core/memory.py:maybe_compress）。
        conv_mem.maybe_compress(self.ctx["system_prompt"])

        # 组装消息列表，将记忆索引作为独立 system 消息插到 system 之后、历史之前。
        # system prompt 保持完全静态（不含索引/摘要），prompt cache 前缀永远命中；
        # 索引是低频变化的稳定内容，靠前放置，避免拼到末条 user 消息末尾污染缓存。
        messages = conv_mem.build_context(self.ctx["system_prompt"])
        _get_index = self.ctx.get("_get_memory_index")
        if _get_index is not None and messages:
            injection = _get_index()
            messages = list(messages)
            messages.insert(1, {"role": "system", "content": injection.strip()})

        snippet_reply = isinstance(payload, Chat) and payload.snippet_reply
        if snippet_reply:
            messages.insert(-1, {"role": "system", "content": payload.hint})
        # The plan can advance inside Flow.run, without a new outer goal
        # message. Refresh the active step's requirements for the next call.
        goal = self.ctx.get("goal")
        if goal is not None and (requirements := _current_requirements(goal)):
            messages = [*messages, {"role": "user", "content": requirements}]
        try:
            assistant_message = call_llm(messages=messages, tools=None if snippet_reply else self.ctx["tools"])
            if snippet_reply and assistant_message.get("tool_calls"):
                raise ValueError("片段解读只接受文本回复，模型返回了工具请求。")
        except (TimeoutError, APITimeoutError, APIConnectionError, InternalServerError, RateLimitError) as exc:
            goal = self.ctx.get("goal")
            if goal is None or not goal.active:
                raise
            call_id = uuid.uuid4().hex
            if _close_test_conflict_after_model_failure(self.ctx, call_id, type(exc).__name__):
                return "goal_done", None
            rejection = record_after_model_timeout(self.ctx, call_id)
            collector = self.ctx.get("metrics_collector")
            if collector is not None and hasattr(collector, "record_runtime_event_step"):
                collector.record_runtime_event_step({"kind": "model_failure_closeout", "error_type": type(exc).__name__,
                    "tool_call_id": call_id, "status": "rejected" if rejection else "ready", "reason": rejection})
            if rejection:
                print(f"  [Runtime] Automatic closeout skipped: {rejection}")
                if not goal.active and goal.recovery_uncertain:
                    return "goal_done", None
                raise
            trigger = ("verified_plan_after_model_timeout" if isinstance(exc, (TimeoutError, APITimeoutError))
                       else "verified_plan_after_model_failure")
            if _finish_verified_goal(self.ctx, call_id, trigger=trigger):
                return "goal_done", None
            raise
        conv_mem.add_message(assistant_message)

        content = assistant_message["content"]
        tool_calls = assistant_message.get("tool_calls")

        if content:
            print(f"\n[Assistant]: {content}\n")

        _mc = self.ctx.get("metrics_collector")
        if _mc is not None:
            _mc.begin_step(
                iteration=self.ctx.get("_goal_iteration", 0),
                content=content or "",
                reasoning=assistant_message.get("reasoning_content") or "",
            )
            # 用 provider 返回的 usage 做**按步归因**。不要用全局 total_tokens()
            # 前后相减：记忆提取等 utility 调用也走同一个 client，差值会串账。
            _usage = assistant_message.get("usage") or {}
            if hasattr(_mc, "note_step_usage"):
                _mc.note_step_usage(
                    _usage.get("prompt_tokens", 0),
                    _usage.get("completion_tokens", 0),
                )

        if tool_calls:
            return "tool_call", assistant_message

        terminal = _review_test_conflict(self.ctx, uuid.uuid4().hex)
        if _mc is not None:
            _mc.end_step()      # 没走工具，这一步到此结束

        if terminal:
            return "goal_done", None
        return "done", assistant_message
