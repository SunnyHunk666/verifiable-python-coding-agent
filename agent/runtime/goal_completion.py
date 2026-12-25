"""Finalize an active goal and report its outcome."""
from __future__ import annotations

from pathlib import Path

from agent.runtime.goal_state import GoalState
from tools.builtins.tool_def import Tool, ToolOutput
from tools.git_tools import auto_commit_enabled, commit_task_artifacts
from tools.verification.run_tests import GATE_REJECTION_MARKER
from tools.verification.verify import VERIFY_TOOL_TIMEOUT

def make_goal_complete_tool(
    goal: GoalState,
    project_root: Path | str | None = None,
    ledger: "object | None" = None,
) -> Tool:
    """创建 goal_complete 工具。goal 完成时自动提交代码改动到 git。

    ledger（VerifyLedger）非空时，收工前会检查「改过东西但没有一次验证通过」，
    并在这种情况下**先拒绝一次**，把 agent 推回去跑 run_tests。

    ## 为什么「卡住」也走这个工具，而不是新开一个 report_blocked

    出口有两条路：正常收工、承认卡住。最初做成了两个工具，后来收回 ——
    它们共享全部前置条件（有没有 active goal、要不要跳过验证闸门、要不要
    提交代码），拆成两个等于把同一套判定写两遍；而且每个工具的名字和描述
    都要随**每次请求**发给模型，多一个工具就多一份常驻 token 和多一次选错
    的机会。Claude Code 不需要这么一个工具，是因为它有人在环里、说完一轮
    就停；我们是无人驱动的 goal 循环，才必须把「停」变成机器可读的，
    但这只需要给已有的出口加一个参数，不需要新工具。

    参数用 `status` + `reason`，两者都有默认值：**零参调用照旧等于收工**，
    老行为一字不变。
    """

    # 模型可能给 blocked / block / stuck / give_up 等各种写法，统一归一化。
    # 认不出的值一律当 done —— 默认走原路，不让一个拼错把任务判成卡死。
    # 特意**不收** "failed"：它太容易被理解成「测试失败了」，
    # 那样会把一个还能继续修的 agent 直接送进 blocked。
    _BLOCKED_ALIASES = {"blocked", "block", "stuck", "give_up", "giveup"}

    def goal_complete(status: str = "done", reason: str = "", **_ignored) -> str:
        """status="done" 收工，status="blocked" 表示卡住。

        **_ignored 吞掉 LLM 自造的参数。实测 DeepSeek 在调用零参数工具时会
        自行编一个参数（如 {"goal_complete": true}），零参签名会抛 TypeError →
        agent 重试 → 被 LoopGuard 判死循环硬断，白白烧掉大量 token。
        吞掉多余参数不影响语义：goal 完成与否只由 goal.active 决定。

        ## 验证闸门为什么只拦一次（重要）

        拦第二次的风险远大于收益：agent 可能已经跑过验证但命令确实没覆盖到，
        或者环境里根本没有测试可跑。如果**坚持**不验证就不让收工，结果会是
        agent 在「收不了工」和「再跑一次同样的验证」之间无限循环，
        直到耗尽 max_iterations —— 一个比「没验证就提交」更糟的失败：
        它把「可能没验证」换成了「必然超时没结果」。

        真实世界里人也一样：提醒一次，对方坚持，就记录在案放行。
        所以这里返回一次拒绝 + 明确指引，第二次照常放行。

        ## 为什么 blocked 跳过闸门

        闸门要模型「先去跑测试」才知道能不能收工。一个真的卡住的 agent
        跑测试只会得到同样的错误 —— 让它在闸门前再撞一次，是把
        「环境缺依赖」误判成「模型偷懒」。所以 blocked 直接放行。
        """
        if not goal.active:
            return "No active goal"

        blocked = str(status or "").strip().lower() in _BLOCKED_ALIASES
        if (getattr(goal.spec, "plan", None) is not None
                and str(status or "done").strip().lower() not in {"done", *_BLOCKED_ALIASES}):
            return "Invalid completion status; use done or blocked."

        # ---- 卡住出口：必须给理由，空理由不算一次体面的停 ----
        if blocked:
            reason = (reason or "").strip()
            if not reason:
                # 不关闭 goal：零参习惯性调用在这里被打回，不会静默收工。
                return (
                    "status=blocked 需要一个 reason 说明你卡在哪。"
                    "请写清：① 你尝试过什么 ② 具体卡在什么上（缺依赖/缺权限/"
                    "信息不足/环境不可用）③ 需要人做什么才能继续。"
                    "如果你其实能继续，就不要传 status=blocked，继续干活。"
                )
            # Manual blocked is always allowed with a reason, but the stronger
            # diagnostic record may only come from current runtime evidence.
            from agent.verification.test_conflict import current_test_conflict
            evidence = current_test_conflict(goal, ledger)
            previous = goal.test_conflict_evidence or {}
            if previous.get("trigger") == "unchanged_test_failure" and (evidence is None or any(
                    previous.get(key) != evidence.get(key) for key in
                    ("generation", "step_id", "revision", "workspace_sha256", "failed_nodes_sha256"))):
                goal.test_conflict_evidence = None
                return "The automatic blocked decision lost its current workspace evidence. Review the current state again."
            if evidence is not None:
                trigger = previous.get("trigger", "model_blocked")
                evidence.update(trigger=trigger, review_rounds=goal.test_conflict_guard.review_rounds)
                if trigger == "unchanged_test_failure":
                    for field in ("closeout_cause", "model_error_type"):
                        if field in previous:
                            evidence[field] = previous[field]
                goal.test_conflict_evidence = evidence
            else:
                goal.test_conflict_evidence = None
            goal.block_reason = reason
            goal.outcome = "blocked"
            from agent.verification.completion_summary import completion_report
            goal.completion = completion_report(goal, ledger)
            goal.text = None
            goal.active = False
            goal.spec = None
            # 不提交代码：blocked 不等于 done，拿不到 done 的任何好处。
            return ToolOutput(f"已记录阻塞原因，目标终止：{reason}\n" + goal.completion["text"],
                              {"completion": goal.completion})

        # ---- 验收口径：只有显式 none 才关闭闸门 ----
        # 不能用「spec 为空 → none」：老路径（评测、/goal）没有 spec，
        # 它们必须保持引入 spec 之前的行为（按 tests 口径过闸门）。
        spec = getattr(goal, "spec", None)
        acceptance = getattr(spec, "acceptance", "tests") if spec is not None else "tests"

        # Contracted goals require evidence for the current code revision. Legacy
        # evaluations retain their soft gate, with an honest done_unverified result.
        if getattr(spec, "plan", None) is not None:
            from agent.verification.completion_gate import completion_rejection, requires_checked_submission, verification_rejection
            rejection = completion_rejection(goal, ledger)
            if rejection:
                if rejection.startswith("Generated tests at step "):
                    from agent.verification.test_delivery import delivery_rejection
                    if missing := delivery_rejection(goal, ledger, check_workspace=False):
                        goal.progress.reopen_from(missing[0])
                if rejection.startswith("Paired verification at step "):
                    from agent.verification.structured_pairs import reopen_pair_step
                    reopen_pair_step(goal, ledger)
                if acceptance == "buggy_regression" and goal.progress.current is None:
                    # The submitted files or their execution receipt went stale. Permit correction.
                    goal.progress.completed.clear()
                    goal.progress.receipts.clear()
                if requires_checked_submission(spec) and goal.progress.index and verification_rejection(goal, ledger, check_build=False):
                    goal.progress.reopen_for_failed_verification()
                if ledger is not None:
                    ledger.note_gate_rejection()
                return GATE_REJECTION_MARKER + ": " + rejection

        # ---- 验证闸门：提醒一次，不硬拦 ----
        if acceptance not in ("none", "buggy_regression", "script_runtime") and ledger is not None and getattr(ledger, "needs_verification", None):
            if ledger.needs_verification():
                ledger.nudged = True
                # 单独计数：这是验证闸门（只要改过文件就会触发），
                # 不是 OPENCLAW_COMPLETION_NUDGE 的 A/B 提醒。
                ledger.note_gate_rejection()
                return (
                    GATE_REJECTION_MARKER + "：你改动过文件，但本次目标里还没有出现过一次"
                    "验证通过。\n"
                    "请先调用 run_tests 跑一遍（留空参数即验证改动文件），"
                    "看真实的输出：\n"
                    "  - 如果失败，按报错修完再跑一次；\n"
                    "  - 如果通过，再调用 goal_complete 收工。\n"
                    "如果这个环境确实没有可跑的测试，请直接再次调用 goal_complete，"
                    "并在最终答复里说明你是怎么确认改动正确的。"
                )

        text = goal.text
        if goal.progress is not None and goal.progress.current is not None:
            goal.progress.receipts[str(goal.progress.index)] = {"workflow": "verification", "revision": ledger.revision}
            goal.progress.advance()
        goal.text = None
        goal.active = False
        # ---- 终止分类：区分「验证过」和「坚持收工」 ----
        # 走到这里说明闸门要么没意见（没改过文件 / 已经验证通过），
        # 要么已经提醒过一次而被模型无视。后者的语义是「未验证的成功声明」，
        # 不能和普通 done 混在一起：混进去，成功率就虚高了。
        dirty = bool(getattr(ledger, "dirty", False))
        if acceptance in ("none", "buggy_regression", "script_runtime"):
            # 用户显式说过「不用验证」。这不是偷懒：没有验收口径时
            # 硬记 done_unverified 会把「按约定完成」和「没验证就收工」
            # 混成同一类，反而让这个分类失去意义。
            goal.outcome = "done"
        else:
            goal.outcome = "done_unverified" if dirty else "done"
        from agent.verification.completion_summary import completion_report
        goal.completion = completion_report(goal, ledger, objective=text, spec=spec)
        result = "Goal complete\n" + goal.completion["text"]
        if goal.outcome == "done_unverified":
            result += (
                "\n[未验证收工] 你改过文件，但本次目标里没有一次验证通过，"
                "结果已记为 done_unverified。"
            )
        commit_meta = {"committed": False, "committed_while_red": False, "verification_ok": None}
        if (goal.outcome == "done" and getattr(spec, "commit_policy", "default") == "manual"):
            commit_meta["commit_pending_approval"] = True
            message = "代码工作已完成；Git 提交等待用户另行确认。"
            goal.completion["text"] += "\n" + message
            result += "\n" + message
        elif project_root is not None and goal.outcome == "done" and goal.progress is not None and auto_commit_enabled():
            artifacts = {name: receipt["artifacts"][name] for receipt in goal.progress.receipts.values()
                         for name in receipt.get("changed_artifacts", ())}
            commit_text, committed = commit_task_artifacts(
                text or "goal complete", spec.workspace_root, goal.progress.artifact_baselines, artifacts)
            commit_meta["committed"] = committed
            if acceptance == "buggy_regression":
                commit_meta["committed_while_red"] = committed
            elif acceptance != "none":
                commit_meta["verification_ok"] = goal.completion["verification"]["current"]
            result += "\n" + commit_text
        goal.spec = None
        return ToolOutput(result, {**commit_meta, "completion": goal.completion})

    def recorded_goal_complete(*args, **kwargs):
        before = goal.progress.index if goal.progress else None
        result = goal_complete(*args, **kwargs)
        metadata = dict(getattr(result, "metadata", {}) or {})
        after = goal.progress.index if goal.progress else None
        completed = metadata.get("completion")
        outcome = completed.get("outcome") if completed else None
        status = {"done": "approved", "done_unverified": "unverified", "blocked": "blocked"}.get(outcome, "rejected")
        metadata["completion_gate"] = {"status": status, "outcome": outcome,
            "reason": str(result) if status == "rejected" else getattr(goal, "block_reason", None),
            "step_before": before, "step_after": after, "revision": getattr(ledger, "revision", None)}
        if before is not None and after is not None and after < before:
            metadata["reopened_step"] = after
            metadata["completion_gate"]["reopened_step"] = after
        return ToolOutput(str(result), metadata)

    return Tool(
        name="goal_complete",
        description=(
            "End the active goal. Call with no arguments when the goal is "
            "finished AND verified —— you have run the project's tests/checks "
            "with run_tests and seen them pass. "
            "If you are genuinely UNABLE to continue (missing dependency/tool, "
            "no network or credentials, environment cannot run the code, or the "
            "goal is impossible), pass status='blocked' plus a concrete reason "
            "instead of pretending it is done. Do not use blocked just because "
            "the task is hard or tests still fail after real attempts. "
            "If no goal is active, this tool does nothing."
        ),
        parameters={
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["done", "blocked"],
                    "description": (
                        "Omit or 'done' to finish normally. "
                        "'blocked' only if something outside your control stops you."
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": (
                        "Only with status='blocked': what you tried, what exactly "
                        "blocked you, and what a human must provide to continue."
                    ),
                },
            },
        },
        fn=recorded_goal_complete,
        parallelism="exclusive",
        # 收工前要跑提交门禁（compileall + pytest + git commit），单条验证
        # 命令自己的超时就是 120s。不声明的话 executor 按默认 30s 掐，
        # 实测在 seaborn-2457 上必然超时，模型拿不到验证结果。
        timeout=VERIFY_TOOL_TIMEOUT,
    )
