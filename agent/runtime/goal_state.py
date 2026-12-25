"""Track the active goal, plan progress and observed file changes."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent.runtime.exploration_guard import ExplorationGuard
from agent.verification.closeout_guard import CloseoutGuard
from agent.verification.test_conflict import TestConflictGuard


@dataclass
class GoalState:
    """教学版 goal 状态：只保留最核心的字段。

    终止分类（`outcome`）——
        原先只有 `active` 一个是非位：目标要么还在跑，要么已经停了。
        于是 driver 只能把「停下来」一律记成 done，把「被预算打断」记成
        max_steps。「模型说它做完了」和「模型卡住了、被迫停下」在数据上
        长得一模一样，失败归因就退化成猜。这里补一个**由出口工具写入**的
        终止原因，让驱动方读到的不是它自己的猜测，而是工具实际做了什么：

            done             调用 goal_complete，且账本没有未验证的改动
            done_unverified  调用 goal_complete，但当前改动没有有效验证
                             （闸门提醒过一次、模型坚持收工）
            blocked          调用 goal_complete(status="blocked", reason=...)，
                             明确声明自己卡在哪
            None             还在跑（或由 driver 判定的 max_steps / timeout /
                             stalled / incomplete / loop_break）

        注意 `done_unverified` 不是「失败」，是「**未经验证的成功声明**」。
        它必须可区分：混进 done 会高估成功率，混进失败会低估模型能力。
    """

    text: str | None = None
    active: bool = False
    # 由出口工具写入的终止原因；driver 在循环结束后读取。
    outcome: str | None = None
    # 仅 outcome == "blocked" 时有意义：模型自述的阻塞原因。
    block_reason: str | None = None
    # 解析层产出的执行契约（agent.planning.decisions.GoalSpec）。
    # None = 老路径（/goal 或评测直接设 text），行为与引入 spec 之前一致：
    # 验证闸门按 tests 口径工作。用 Any 而不是 import 具体类型，
    # 是为了不把「状态容器」和「解析策略」绑死在一次 import 上。
    spec: Any = None
    progress: Any = None
    recovery_uncertain: bool = False
    generation: int = 0
    completion: dict | None = None
    # Workspace-relative file -> (bytes before the first write, bytes after the last), as SHA-256.
    file_changes: dict[str, tuple[str | None, str]] = field(default_factory=dict)
    file_changes_partial: bool = False
    exploration: ExplorationGuard = field(default_factory=ExplorationGuard)
    closeout: CloseoutGuard = field(default_factory=CloseoutGuard)
    test_conflict_guard: TestConflictGuard = field(default_factory=TestConflictGuard)
    test_conflict_evidence: dict | None = None

    def reset(self, text: str | None = None, spec: Any = None) -> None:
        """开始一个新目标：重置文本与上一轮遗留的终止状态。

        上一轮的 `outcome` 不清掉的话，新一轮只要真的调了 goal_complete
        也会被旧值覆盖 —— 交互模式下同一个 agent 会接连处理多个目标，
        这个坑一定会踩到。spec 同理：上一个目标的验收口径不能带到下一个。
        """
        self.text = text
        self.active = text is not None
        self.outcome = None
        self.block_reason = None
        self.spec = spec if text is not None else None
        self.recovery_uncertain = False
        self.generation += 1
        self.completion = None
        self.file_changes.clear()
        self.file_changes_partial = False
        self.exploration = ExplorationGuard()
        self.closeout = CloseoutGuard()
        self.test_conflict_guard = TestConflictGuard()
        self.test_conflict_evidence = None
        from agent.runtime.plan_progress import PlanProgress
        self.progress = (PlanProgress(spec.plan) if text is not None and spec is not None
                         and getattr(spec, "plan", None) is not None else None)

    @property
    def changed_files(self) -> list[str]:
        return sorted(name for name, (before, after) in self.file_changes.items() if before != after)

    def observe_file_change(self, call, result, root: Path) -> None:
        from tools.mutation import bash_is_mutating

        if (result.metadata.get("side_effect_unknown") or result.metadata.get("inputs_stable") is False
                or (call.name == "bash" and result.metadata.get("exit_code") != -2
                    and bash_is_mutating(str(call.arguments.get("command", ""))))):
            self.file_changes_partial = True
        if call.name not in ("write", "edit", "apply_patch") or result.is_error or result.metadata.get("unchanged"):
            return
        change = result.metadata.get("file_effect", {}).get("write_receipt")
        if not isinstance(change, dict):
            self.file_changes_partial = True
            return
        try:
            path = Path(change["path"])
            name = path.relative_to(root).as_posix()
            before, after = change["before"], change["after"]
            if (not path.is_absolute() or name == "." or ".." in path.parts
                    or not isinstance(after, str) or not re.fullmatch("[0-9a-f]{64}", after)
                    or (before is not None and (not isinstance(before, str) or not re.fullmatch("[0-9a-f]{64}", before)))):
                raise ValueError("invalid file change receipt")
        except (ValueError, TypeError, KeyError):
            self.file_changes_partial = True
            return
        first, previous = self.file_changes.get(name, (before, before))
        if previous != before:  # Something outside the observed write sequence changed this file.
            self.file_changes_partial = True
        self.file_changes[name] = (first, after)
