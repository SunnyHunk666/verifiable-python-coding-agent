"""Shared task decisions and the executable goal contract."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Union

from agent.safety.policy import DEFAULT_POLICY, RISK_R0, RISK_R1
from agent.verification.requirement_evidence import RequirementCheck
from intent.taxonomy import TaskPlan, action_label, operation_label
from tools.execution.script_sandbox import ProjectRuntimeProfile


ACCEPT_TESTS = "tests"
ACCEPT_REPRO = "repro"
ACCEPT_EVIDENCE = "evidence"
ACCEPT_NONE = "none"

_ACCEPT_LABELS = {
    ACCEPT_TESTS: "跑项目测试并通过",
    ACCEPT_REPRO: "复现问题并证明不再复现",
    ACCEPT_EVIDENCE: "跑现有可用的检查并给出真实输出",
    ACCEPT_NONE: "明确不需要验证",
    "script_runtime": "复现已登记 Python 脚本故障并验证运行成功",
}


@dataclass(frozen=True)
class GoalSpec:
    """一个可执行的 goal。objective 是给人看的目标，其余是执行契约。"""

    objective: str
    action: str                      # "fix" | "write" | "explain" | "test"
    workspace_root: Path
    operation: str = ""              # create | complete | modify | rename | delete | run | read
    scope: tuple[str, ...] = ()
    acceptance: str = ACCEPT_EVIDENCE
    source: str = "intent"
    risk_tier: str = RISK_R1
    policy_version: str = DEFAULT_POLICY.version

    # None plan preserves legacy callers. Resolver-produced goals always have a contract.
    plan: TaskPlan | None = None
    read_scope: tuple[str, ...] = (".",)
    write_scope: tuple[str, ...] = (".",)
    file_policy: Any = None
    required_behaviors: tuple[str, ...] = ()
    protected_files: tuple[str, ...] = ()
    commit_policy: str = "default"     # manual: leave changes for explicit user approval
    requirement_checks: tuple[RequirementCheck, ...] = ()
    runtime_profile: ProjectRuntimeProfile | None = None

    def __post_init__(self):
        from agent.runtime.script_runtime import validate_runtime_spec
        validate_runtime_spec(self)
        from agent.verification.requirement_evidence import validate_requirement_checks
        validate_requirement_checks(self)
        if self.commit_policy not in ("default", "manual"):
            raise ValueError("Invalid commit policy")
        if self.required_behaviors:
            from tools.verification.behavior_review import XFAIL_BEHAVIORS
            if (self.acceptance != "buggy_regression" or not isinstance(self.required_behaviors, tuple)
                    or any(not isinstance(k, str) or k not in XFAIL_BEHAVIORS for k in self.required_behaviors)):
                raise ValueError("Invalid required regression behaviors")
        if self.plan is not None:
            from agent.safety.access_scope import AccessScope
            AccessScope(self.workspace_root, self.read_scope, self.write_scope)
            if self.file_policy is not None:
                from tools.workspace_policy import WorkspacePolicy
                if not isinstance(self.file_policy, WorkspacePolicy):
                    raise ValueError("invalid file policy")

    @property
    def acceptance_label(self) -> str:
        return _ACCEPT_LABELS.get(self.acceptance, self.acceptance)

    def proposal(self) -> str:
        from agent.safety.policy import risk_label

        scope = "、".join(self.scope) if self.scope else "未指定（由 agent 判断）"
        action = action_label(self.action)
        operation = operation_label(self.operation) if self.operation else "—"
        labels = {"feature": "实现功能", "bugfix": "修复问题", "test_generation": "编写测试",
                  "verification": "执行验证", "analysis": "分析", "discovery": "只读定位写入文件"}
        steps = " → ".join(
            labels.get(t.workflow, t.action) + (f"（{t.target_symbol}）" if t.target_symbol else "")
            + (f"[目录={t.creation_scope.directory or '待定位'}, 文件数={t.creation_scope.file_count or '未指定'}]"
               if t.creation_scope else "")
            for t in self.plan.tasks
        ) if self.plan else ""
        return (
            f"[Goal] 动作={action} 操作={operation} 工作目录={self.workspace_root} "
            f"范围={scope} 验收={self.acceptance_label} "
            f"风险={self.risk_tier}:{risk_label(self.risk_tier)} "
            f"策略={self.policy_version}" + (f" 计划={steps}" if steps else "")
        )


@dataclass(frozen=True)
class Chat:
    """普通对话：只读，不进入 goal 循环。"""

    reason: str = ""
    hint: str = ""
    confidence: float | None = None
    operation: str = ""
    risk_tier: str = RISK_R0
    policy_version: str = DEFAULT_POLICY.version
    decision_id: str = ""

    @property
    def snippet_reply(self) -> bool:
        return self.reason in ("snippet_review", "snippet_followup")


@dataclass(frozen=True)
class Clarify:
    """信息不足：先把问题问清楚，不动文件。"""

    question: str
    reason: str = ""
    confidence: float | None = None
    operation: str = ""
    risk_tier: str = RISK_R0
    policy_version: str = DEFAULT_POLICY.version
    decision_id: str = ""

    def render(self) -> str:
        return f"[需要确认] {self.question}"


@dataclass(frozen=True)
class Goal:
    """解析出的可执行任务。交互模式下仍需用户确认才真正启动。"""

    spec: GoalSpec
    reason: str = ""
    confidence: float | None = None
    requires_confirmation: bool = False
    policy_version: str = DEFAULT_POLICY.version
    decision_id: str = ""

    @property
    def risk_tier(self) -> str:
        return self.spec.risk_tier

    @property
    def operation(self) -> str:
        return self.spec.operation


Resolution = Union[Chat, Clarify, Goal]
