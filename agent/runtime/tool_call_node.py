"""Execute one ReAct tool batch and record its results."""
from __future__ import annotations

import uuid
from typing import Any, Tuple

from agent.runtime.automatic_closeout import _finish_verified_goal, _review_test_conflict
from agent.runtime.exploration_guard import EXPLORATION_NUDGE_NOTE
from agent.verification.closeout_guard import CLOSEOUT_NUDGE_NOTE
from core.context import RuntimeContext, get_context
from core.node import Node


class ToolCallNode(Node):
    """执行 LLM 返回的 tool_calls。规则已在 system prompt 中常驻，无需额外注入。

    可选循环防护：若 ctx 里有 metrics_collector（鸭子类型，不 import evals），
    则在每次工具调用后记录 (tool, args, 结果指纹)，并按 loop_level 分级响应：
      L1 软提醒 / L2 强制收敛 / L3 硬断（返回 loop_break 终止本轮）。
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
        return self._context if self._context is not None else get_context()

    def exec(self, payload: Any) -> Tuple[str, Any]:
        response = payload
        conv_mem = self.ctx["conv_mem"]
        executor = self.ctx["tool_executor"]
        mc = self.ctx.get("metrics_collector")
        goal_state = self.ctx.get("goal")
        goal_was_active = bool(getattr(goal_state, "active", False))
        progress = getattr(goal_state, "progress", None)
        previous_step = progress.index if progress is not None else None

        tool_calls = executor.parse_tool_calls(response)
        # 记账必须在执行**之前**：跑挂了 / 超时了，副作用也已经发生了。
        ledger = self.ctx.get("verify_ledger")
        if ledger is not None and getattr(executor, "before_execute", None) is None:
            for tc in tool_calls:
                ledger.note_mutation(tc.name, tc.arguments)
        results = executor.execute_all(tool_calls)

        for tc, result in zip(tool_calls, results):
            # bash 跑测试成功 = 验证过了。不认这条的话，agent 明明验证过，
            # 收工闸门却会说「你还没验证」—— 一条说谎的系统消息。
            if ledger is not None and tc.name == "bash" and not result.is_error:
                ledger.note_bash_result(
                    str(tc.arguments.get("command", "")), result.content
                )

            # 结果预览按需截断：正常结果给足上下文，报错结果截得更短
            # （报错往往前面一大段是栈，关键在最后一行）
            limit = 400 if result.is_error else 600
            print(f"  [Tool] 执行: {tc.name}({tc.arguments})")
            print(f"  [Tool] 结果: {result.content[:limit]}...")
            conv_mem.add_message(result.to_message())

            if mc is not None:
                mc.record_tool_call(
                    tc.name,
                    tc.arguments,
                    result.is_error,
                    tool_exists=(tc.name in executor.tool_map),
                    result_content=result.content,
                )
                # 挂到当前这一步。ChatNode 每轮必定先 begin_step，
                # ToolCallNode 紧接着跑，所以 _pending 就是本步 ——
                # 不要再靠 trace[-1] 反推：那会和 _pending 的收步状态打架，
                # 导致工具调用被拆到错误的步、甚至整个丢失（实测 6214
                # 丢了 13 次调用 / 3 次 search 错误）。
                if hasattr(mc, "record_tool_result"):
                    mc.record_tool_result_step(
                        name=tc.name,
                        arguments=mc._canonical_args(tc.arguments),
                        is_error=result.is_error,
                        exists=tc.name in executor.tool_map,
                        preview=mc._preview(result.content, limit),
                        # 结构化事实（exit_code / file_effect）与耗时：
                        # 前者让「测试跑了但失败」区别于 is_error，
                        # 后者能回答「时间花在模型还是工具上」。
                        metadata=getattr(result, "metadata", None),
                        duration_ms=getattr(result, "duration_ms", 0.0),
                        result_tail=result.content[-400:],
                    )

        # Decide after the entire batch so a later check or mutation can invalidate green.
        if goal_was_active and any(
            (call.name == "run_tests" and result.metadata.get("test_ok") is True)
            or (call.name == "run_project_command" and result.metadata.get("build_ok") is True)
            or (call.name == "run_project" and result.metadata.get("script_runtime", {}).get("status") == "passed")
            or (call.name == "complete_task" and result.metadata.get("step_receipt")
                and not result.metadata.get("idempotent"))
            for call, result in zip(tool_calls, results) if not result.is_error
        ):
            _finish_verified_goal(self.ctx, tool_calls[-1].id, trigger="verified_plan")

        if goal_was_active and goal_state.active:
            _review_test_conflict(self.ctx, tool_calls[-1].id if tool_calls else uuid.uuid4().hex)

        terminal = (goal_was_active and not goal_state.active
                    and goal_state.outcome in ("done", "done_unverified", "blocked"))
        nudge = (goal_state.exploration.observe(goal_state, previous_step, tool_calls, results)
                 if goal_was_active and previous_step is not None else None)
        closeout = (goal_state.closeout.observe(goal_state, ledger, tool_calls)
                    if goal_was_active and previous_step is not None else None)
        note = CLOSEOUT_NUDGE_NOTE if closeout else EXPLORATION_NUDGE_NOTE if nudge else ""
        nudge = closeout or nudge
        if nudge:
            conv_mem.add_message({"role": "system", "content": nudge})
        if mc is not None:
            level = mc.note_turn()
            if hasattr(mc, "end_step"):
                mc.end_step(loop_level=level, note=note)
            if terminal:
                return "goal_done", None
            if level >= 3:
                print("[LoopGuard] 检测到死循环（无进展或持续重复），硬断本轮。")
                return "loop_break", None
            # Keep a test-writing reminder actionable in the next model context.
            directed_reminder = closeout or (nudge and progress.current.workflow == "test_generation")
            if level == 2 and not directed_reminder:
                conv_mem.add_message({
                    "role": "system",
                    "content": (
                        "[系统提示] 你已连续多轮重复相同操作，疑似陷入循环。"
                        "请立即停止调用工具，直接给出最终答复。"
                    ),
                })
            elif level == 1 and not directed_reminder:
                conv_mem.add_message({
                    "role": "system",
                    "content": (
                        "[系统提示] 检测到你最近几轮在重复相似操作，可能陷入循环。"
                        "请换一种策略，或直接给出结论。"
                    ),
                })

        return ("goal_done", None) if terminal else ("chat", None)
