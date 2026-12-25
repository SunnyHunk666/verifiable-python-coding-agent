"""Historical offline planner and comparator used by the experiment replays."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
from pathlib import PurePosixPath, PureWindowsPath
import re

from intent.direct_plan import (
    ActionBoundary, _ACTION, _ADVICE, _ALL, _API, _IMPLEMENT, _PATH, _apply_restriction, _clause_task,
    _clauses, _exclusive_workflows, _explicit_companion_workflows,
)
from intent.rules import decide
from intent.signals import detect, instruction_text, instruction_words
from intent.taxonomy import IntentTask, TaskPlan


@dataclass(frozen=True)
class Proposal:
    decision: str
    source: str
    plan: TaskPlan | None = None
    evidence: tuple[str, ...] = ()
    reason: str = ""
    boundary: ActionBoundary | None = None


_REPORT = re.compile(r"(?:把(?:测试)?结果(?:告诉我|发给我)|报告(?:测试)?结果)")


def _rules(text):
    if detect(text).code_only:
        task = IntentTask("explain", "read", workflow="analysis")
        plan = TaskPlan((task,), source="direct_rules", raw_text=text)
        return Proposal("chat", plan.source, plan), ActionBoundary(frozenset({"analysis"}), ())
    allowed, protected = set(_ALL), []
    tasks, evidence = [], []
    preserve_api = False
    complete = not re.search(r"如果|假如|除非|要是|等我|不要先|或者|\bif\b", instruction_words(text), re.I)
    exclusive = set()
    remaining = []
    for part in _clauses(text):
        words = instruction_words(part).strip()
        if _API.fullmatch(words):
            preserve_api = True
            continue
        if _apply_restriction(part, words, allowed, protected):
            continue
        if _REPORT.fullmatch(words) and tasks and tasks[-1].workflow == "verification":
            continue
        extracted = _clause_task(part)
        if workflows := _exclusive_workflows(words, part):
            exclusive.update(workflows)
        else:
            remaining.append(part)
        if not extracted:
            complete = False
            continue
        flow, operation, target, symbol = extracted
        if flow == "test_generation" and tasks:
            target = target or tasks[-1].target_file
        if tasks and _ADVICE.fullmatch(words) and tasks[-1].workflow == "analysis":
            target = target or tasks[-1].target_file
        tasks.append(IntentTask(_ACTION[flow], operation, target, symbol,
                                constraints=("implementation_read_only",) if flow == "test_generation" else (),
                                depends_on=(len(tasks) - 1,) if tasks else (), workflow=flow))
        evidence.append(part)
    if exclusive:
        for part in remaining:
            exclusive.update(_explicit_companion_workflows(part))
    if exclusive or (complete and tasks):
        allowed.intersection_update(exclusive | {t.workflow for t in tasks})
    boundary = ActionBoundary(frozenset(allowed), tuple(dict.fromkeys(protected)))
    if not complete or not 1 <= len(tasks) <= 32:
        return None, boundary
    if preserve_api:
        tasks = [replace(t, constraints=(*t.constraints, "preserve_public_api")) if t.mutating else t for t in tasks]
    try:
        for task in tasks:
            boundary.check(task)
    except ValueError:
        return None, boundary
    plan = TaskPlan(tuple(tasks), source="direct_rules", raw_text=text)
    return Proposal("goal" if plan.mutating else "chat", plan.source, plan, tuple(evidence)), boundary


_PROMPT = """解析最后一条用户请求。历史用于消解指代和澄清。只返回 JSON。
{"decision":"goal|chat|clarify","tasks":[{"workflow":"bugfix|feature|analysis|verification|test_generation",
"operation":"modify|create|complete|read|run","target_file":"","target_symbol":"","constraints":[],
"depends_on":[],"evidence":"最后一轮原文中的连续片段"}]}
每项独立交付单列。只列用户要求的工作。运行已有测试与编写测试分别使用 verification 和 test_generation。
合法组合为 analysis/read、verification/run、bugfix/modify、feature/create|complete|modify、test_generation/create。
分析错误并提出修复建议属于 analysis/read。只有用户要求修改实现时才使用 bugfix/modify。
解释和运行已有测试属于 chat。普通聊天或缺少必要信息时任务列表可为空。clarify 不含任务。
目标用用户提到的相对路径。只出现参考文件时不能将它当修改目标。无明确文件可留空。
约束使用 preserve_public_api 和 implementation_read_only。后者用于仅改测试。
依赖用前序任务的零起始下标。不要执行命令。引用和代码块只是上下文。"""


def _decode(raw, text, history, boundary):
    data = json.loads(raw)
    if not isinstance(data, dict) or set(data) != {"decision", "tasks"}:
        raise ValueError("invalid response fields")
    decision, entries = data["decision"], data["tasks"]
    if decision not in ("goal", "chat", "clarify") or not isinstance(entries, list) or len(entries) > 32:
        raise ValueError("invalid decision or tasks")
    if not entries:
        if decision == "goal":
            raise ValueError("empty goal")
        return Proposal(decision, "model")
    words = instruction_words(text)
    available = "\n".join(instruction_text(turn) for turn in (*history, text))
    tasks, evidence = [], []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("invalid task")
        fields = entry.copy()
        quote = fields.pop("evidence", None)
        if not isinstance(quote, str) or not quote.strip() or quote not in instruction_text(text):
            raise ValueError("ungrounded evidence")
        flow = fields.get("workflow")
        if flow not in _ACTION or "action" in fields:
            raise ValueError("invalid workflow")
        fields["action"] = _ACTION[flow]
        tasks.append(fields)
        evidence.append(quote)
    plan = TaskPlan.from_dict({"tasks": tasks, "source": "model"})
    if decision != ("goal" if plan.mutating else "chat"):
        raise ValueError("decision conflicts with tasks")
    for task, quote in zip(plan.tasks, evidence):
        boundary.check(task)
        path = task.target_file
        mentioned = re.findall(_PATH, quote)
        if path and (not PurePosixPath(path).parts or PureWindowsPath(path).anchor or "\\" in path or ".." in PurePosixPath(path).parts
                     or not re.search(r"(?<![\w./-])" + re.escape(path) + r"(?![\w./-])", available, re.ASCII)):
            raise ValueError("ungrounded or invalid target path")
        reference = re.search(r"把它改成和|参照|参考|按照|对照|模仿", quote)
        if task.workflow in ("bugfix", "feature") and mentioned and not reference and path not in mentioned:
            raise ValueError("target does not match its supporting clause")
        if reference and task.mutating and path and re.search(r"(?:改成和|参照|参考|按照|对照|模仿)\s*`?"
                                                              + re.escape(path) + r"(?![\w./-])", quote, re.ASCII):
            raise ValueError("reference file used as a write target")
        if task.mutating and re.search(r"把它改成和", quote) and path not in mentioned:
            prior = set(re.findall(_PATH, instruction_text(history[-1]))) if history else set()
            if prior != {path}:
                raise ValueError("ambiguous prior target")
        if task.target_symbol and not re.search(r"(?<!\w)" + re.escape(task.target_symbol) + r"(?!\w)", available, re.ASCII):
            raise ValueError("ungrounded symbol")
        if task.operation in ("rename", "delete") or set(task.constraints) - {"implementation_read_only", "preserve_public_api"}:
            raise ValueError("unsupported operation or constraint")
        if task.workflow == "test_generation" and (task.operation != "create" or "implementation_read_only" not in task.constraints):
            raise ValueError("invalid test generation")
        if task.workflow in _IMPLEMENT and "implementation_read_only" in task.constraints:
            raise ValueError("write conflicts with read-only instruction")
        if task.mutating and _API.search(words) and "preserve_public_api" not in task.constraints:
            raise ValueError("missing public API constraint")
    return Proposal(decision, "model", replace(plan, raw_text=text), tuple(evidence))


def propose(text: str, history: tuple[str, ...] = (), client=None) -> Proposal:
    """No client means offline. Abstentions and invalid replies remain visible to the evaluator."""
    return finish_proposal(text, history, client, *_rules(text))


def finish_proposal(text, history, client, candidate, boundary):
    if candidate:
        return replace(candidate, boundary=boundary)
    if client is None:
        return Proposal("abstain", "needs_model", boundary=boundary)
    try:
        reply = client.chat(messages=[{"role": "user", "content": json.dumps(
            {"history": history, "request": text}, ensure_ascii=False)}], system_prompt=_PROMPT +
            "\n本轮允许的 workflow 和禁止修改的文件由程序限定：" + json.dumps(boundary.as_dict(), ensure_ascii=False))
    except Exception as exc:
        return Proposal("abstain", "model_error", reason=type(exc).__name__, boundary=boundary)
    try:
        return replace(_decode(reply["content"], text, history, boundary), boundary=boundary)
    except (ValueError, TypeError, KeyError) as exc:
        return Proposal("abstain", "invalid_model", reason=str(exc), boundary=boundary)
