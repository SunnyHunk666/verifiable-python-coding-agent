"""Configure the runtime checks and bookkeeping that precede tool execution."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from agent.runtime.goal_state import GoalState
from core.context import RuntimeContext
from memory import MemoryManager
from tools.executor import ToolExecutor
from tools.verification.run_tests import VerifyLedger


def configure_tool_dispatch(
    executor: ToolExecutor,
    goal: GoalState,
    ledger: VerifyLedger,
    get_runtime_context: Callable[[], RuntimeContext],
    memory_manager: MemoryManager,
) -> None:
    """Use the current goal for authorization, write baselines, and dispatch order."""
    # ---- 只读边界：没有 active goal 时拒绝一切写操作 ----
    # 判断函数放在 tools/mutation.py，这里只做接线。用 lambda 而不是
    # 在创建时固定一个布尔值：同一个 runtime 会先聊天、再 /goal、
    # 再回到聊天，边界必须跟着 goal.active 动态变化。
    from tools.mutation import blocked_mutation_message
    def _dispatch_guard(tc):
        if not goal.active:
            return blocked_mutation_message(tc.name, tc.arguments)
        if getattr(goal.spec, "plan", None) is not None:
            from agent.planning.task_plan import requires_changed_artifact
            from agent.safety.tool_guard import tool_guard
            rejected = tool_guard(goal.spec, goal.progress, tc)
            if rejected:
                return rejected
            if (tc.name in ("write", "edit") and goal.progress.current is not None
                    and requires_changed_artifact(goal.progress.current)):
                try:
                    from agent.runtime.script_runtime import requires_runtime
                    if requires_runtime(goal.spec) and not goal.changed_files:
                        from tools.verification.verification_cache import fingerprint, runtime_excludes
                        baseline = goal.progress.runtime_baseline or {}
                        if not baseline.get("workspace") or fingerprint(goal.spec.workspace_root, bounded=True, exclude=runtime_excludes(get_runtime_context(), memory_manager)) != baseline.get("workspace"):
                            return "[scope] Workspace changed after script diagnosis; restart against a fresh baseline."
                    from agent.verification.structured_pairs import requires_structured_pairs
                    goal.progress.remember_artifact(Path(goal.spec.workspace_root).resolve(), Path(tc.arguments["path"]),
                                                    capture_implementation=requires_structured_pairs(goal.spec))
                except (OSError, ValueError) as exc:
                    return f"[scope] Could not record the original file baseline: {exc}"
        return None
    executor.mutation_guard = _dispatch_guard
    executor.before_execute = lambda tc: ledger.note_mutation(tc.name, tc.arguments)
    executor.serial_dispatch = lambda: getattr(goal.spec, "plan", None) is not None
