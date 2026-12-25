"""Build ordered task plans and append verification when required."""
from __future__ import annotations

from dataclasses import replace
import re

from intent.signals import detect, instruction_text, instruction_words
from intent.taxonomy import IntentTask, TaskPlan, classify_operation

_TESTS_ONLY = re.compile(
    r"(?:只|仅)(?:需要)?(?:修改|更改|改动|添加|新增|编写|生成|补充?|写|动)[^,，。；;\n]{0,24}(?:测试|用例)|"
    r"(?:不|不要|别|不允许|禁止)\s*(?:修改|改动|更改|改变|改|动)\s*(?:原有|现有)?(?:业务)?(?:实现|代码|源码|生产代码)|"
    r"(?:保留|保持)(?:现有|原有)?(?:实现|源码)(?:原样|不变)|"
    r"(?:实现|源码)(?:先|暂时)?(?:别动|不动|保持不变)|"
    r"tests?\s+only|(?:do\s+not|don'?t)\s+(?:change|modify|edit)\s+(?:the\s+)?(?:implementation|source)", re.I)
_FEATURE_REQUEST = re.compile(r"^\s*(?:请|帮我|请帮我)?\s*补全\s+\S", re.I)
_NAMED_FUNCTION = re.compile(r"(?<![A-Za-z0-9_.])`?([A-Za-z_][A-Za-z0-9_]*)`?\s*(?:函数|方法)")


def requested_tasks(text: str, action: str, operation: str, scope: tuple[str, ...]) -> tuple[IntentTask, ...]:
    """Identify the ordered deliverables before choosing their verification."""
    instruction = instruction_text(text)
    clauses = re.split(r"[,，;；。\n]|并且|然后|并|以及|\band\b|\bthen\b", instruction)
    mentions = [detect(c).mentions for c in clauses]
    generating = [i for i, group in enumerate(mentions) if any(m.test_artifact and not m.negated for m in group)]
    implementing = [i for i, group in enumerate(mentions) if any(m.implementation_request for m in group)]
    tests_only = bool(generating) and (bool(_TESTS_ONLY.search(instruction_words(text))) or not implementing)
    tasks: list[IntentTask] = []
    target = scope[0] if scope else ""
    if action in ("fix", "write") and not tests_only:
        symbols = set()
        for i in implementing:
            words = instruction_words(clauses[i])
            if _FEATURE_REQUEST.match(words) or (action == "write" and classify_operation(words, action) == "complete"):
                action, operation = "write", "complete"
                symbols.update(_NAMED_FUNCTION.findall(clauses[i]))
        symbol = symbols.pop() if len(symbols) == 1 and len(scope) == 1 else ""
        tasks.append(IntentTask(action, operation, target_file=target, target_symbol=symbol,
                                workflow="bugfix" if action == "fix" else "feature"))
    if generating:
        tasks.append(IntentTask("write", "create", target_file=target,
                                workflow="test_generation",
                                constraints=("implementation_read_only",),
                                depends_on=(len(tasks) - 1,) if tasks else ()))
    if len(tasks) == 2 and implementing and generating[0] < implementing[0]:
        tasks = [replace(tasks[1], depends_on=()), replace(tasks[0], depends_on=(0,))]
    if not tasks:
        tasks.append(IntentTask(action, operation, target_file=target,
                                workflow="verification" if action == "test" else "analysis"))
    return tuple(tasks)


def plan_with_verification(text: str, tasks: tuple[IntentTask, ...], acceptance: str) -> TaskPlan:
    if acceptance != "none" and tasks[-1].workflow != "verification":
        tasks += (IntentTask("test", "run", target_file=tasks[-1].target_file,
                             workflow="verification", depends_on=(len(tasks) - 1,)),)
    return TaskPlan(tasks, source="contract-v1", raw_text=text)


def build_plan(text: str, action: str, operation: str, scope: tuple[str, ...], acceptance: str) -> TaskPlan:
    return plan_with_verification(text, requested_tasks(text, action, operation, scope), acceptance)


def requires_changed_artifact(task: IntentTask) -> bool:
    return task.mutating and not (
        task.workflow == "test_generation" and "reuse_existing_tests" in task.constraints
    )
