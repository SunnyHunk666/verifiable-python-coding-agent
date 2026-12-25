"""Drive an Agent goal to completion or a budget boundary."""
from __future__ import annotations

from pathlib import Path

from agent.runtime.agent_runtime import AgentRuntime
from agent.runtime.goal_messages import goal_message
from agent.runtime.goal_state import GoalState
from core.context import get_context
from core.node import Flow


def run_goal(
    flow: Flow,
    goal: GoalState,
    max_iterations: int = 20,
    runtime: "AgentRuntime | None" = None,
    checkpoint_dir: str | Path | None = None,
    *,
    initial_context: str | None = None,
) -> None:
    """一直运行 agent loop，直到 goal_complete 或超过最大迭代次数。

    Args:
        flow: 编排好的 Flow 实例。
        goal: 当前 Goal 状态。
        max_iterations: 最大外层迭代次数（默认 20），
            每次迭代内 flow.run() 还有自己的 max_steps 限制。
        runtime: 传了才会开启断点续跑（需要它来建快照）。
        checkpoint_dir: 快照落盘目录。None 表示不启用。
    """
    # 状态从本次运行的 ctx 取；没有 runtime 时才回退到当前上下文。
    ctx = (
        runtime.context
        if runtime is not None and runtime.context is not None
        else get_context()
    )

    # 账本按「目标」而不是「进程」计。交互模式下同一个 agent 会接连处理多个
    # goal，上一个目标遗留的「脏」会把新目标一上来就判成未验证。
    ledger = ctx.get("verify_ledger")
    if ledger is not None:
        ledger.dirty = False
        ledger.ever_green = False
        ledger.nudged = False
        # green_evidence 也按目标清空：它记录的是「本次目标里哪次验证
        # 通过了」。不清的话，上一个目标的全量绿会让新目标的 green_scope
        # 虚报成 full —— 评测里这叫跨任务泄漏，比少记一条更误导。
        ledger.green_evidence = []
        ledger.revision = 0
        ledger.verified_revision = None
        ledger.last_verification = None
        ledger.workspace_evidence = None
        ledger.observed_workspace = None
        ledger.current_runs.clear()
        ledger._run_context = None
        ledger.project_build_evidence = None
        ledger.paired_tests = None
        ledger.public_reproduction = None
        ledger._verification_cache.clear()
    # 提问计数同理按目标重置
    _counter = ctx.get("_ask_counter")
    if _counter is not None:
        _counter["count"] = 0

    # 终止分类按「目标」重置，理由同账本：上一个目标留下的 outcome
    # 会让本轮的真实结果被旧值掩盖。
    goal.outcome = None
    goal.block_reason = None

    if runtime is not None and checkpoint_dir is not None:
        runtime.enable_checkpoint(checkpoint_dir)
        from agent.persistence.recovery import resume_pending
        resume_pending(runtime)

    iteration = 0
    while goal.active:
        if iteration >= max_iterations:
            goal.outcome = "max_iterations"
            print(
                f"\n[Goal] 已迭代 {iteration} 次（上限 {max_iterations}），"
                f"目标未完成，强制终止。\n  Goal: {goal.text}"
            )
            goal.text = None
            goal.active = False
            break

        message = goal_message(goal)
        if iteration == 0 and initial_context:
            message["content"] += "\n\n" + initial_context
        ctx["conv_mem"].add_message(message)
        last_action, _ = flow.run(None)

        if not goal.active and goal.outcome in ("done", "done_unverified", "blocked"):
            break

        # flow 超限 / 异常 / 死循环硬断 → 目标终止
        if last_action in ("max_steps", "error", "loop_break"):
            goal.outcome = last_action
            print(
                f"\n[Goal] Agent loop 异常退出（{last_action}），目标终止。"
                f"\n  Goal: {goal.text}"
            )
            goal.text = None
            goal.active = False
            break

        iteration += 1

    # 工具的终止分类只在「循环是它结束的」时才有意义（超限/异常退出
    # 会覆盖 active 但不写 outcome，此时 outcome 为 None 是对的）。
    if goal.outcome == "blocked":
        print(f"\n[Goal] Agent 报告被阻塞，目标终止。\n  原因: {goal.block_reason}")
    elif goal.outcome == "done_unverified":
        print("\n[Goal] 目标结束，但**未经过验证**（改过文件、无验证通过记录）。")
    if runtime is not None and runtime._journal is not None:
        if (goal.outcome in ("done", "done_unverified", "blocked") and checkpoint_dir is not None
                and not goal.recovery_uncertain):
            from agent.persistence.checkpoint import CheckpointStore
            CheckpointStore(Path(checkpoint_dir) / "checkpoint.json").clear_all(runtime._journal)
        else:
            runtime._journal.close()
