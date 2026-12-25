"""意图 schema：四个动作 + 操作类型。

## 为什么只有四个顶层动作

这个项目的定位是 Python 代码修复/编写 agent，不是通用助手。顶层动作
只保留用户真正会给的四类任务：

    fix      修改已有代码，纠正错误行为
    write    新增 / 补全 / 重构代码（包括新增测试）
    explain  只读理解、分析、定位
    test     运行 / 验证现有测试

`chat` 不在这里 —— 它不是任务意图，而是「没有任务」时的兜底决定。

## operation 解决什么问题

「删除」「重命名」当然是修改，但它们和「改一行 bug」的风险、验证方式、
执行路径都不一样。把它们做成第五、第六个顶层动作，会让 taxonomy 膨胀；
塞进普通的 `write`，又会让 policy 分不清风险。

所以在 `write` 下面加一个 `operation` 槽：

    create    新增文件/函数/测试
    complete  补全已有实现（保留签名）
    modify    重构/调整已有代码
    rename    重命名符号（必须做引用分析）
    delete    删除代码（不可逆，必须确认）

`fix` 固定是 `modify`；`explain` 是 `read`；`test` 是 `run`。

v1 只执行 `create / complete / modify`。`rename / delete` 会被识别出来，
但决策层不会自动执行 —— 当前还没有引用分析和可靠回滚能力。

## 这个模块不做什么

不读文本、不判意图、不调模型。它只定义「合法的结构长什么样」，
并提供 operation 的确定性映射。语义解析层将来也输出同一套结构。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# 四个顶层动作
# ---------------------------------------------------------------------------

FIX = "fix"
WRITE = "write"
EXPLAIN = "explain"
TEST = "test"

ACTIONS = (FIX, WRITE, EXPLAIN, TEST)

ACTION_LABELS = {
    FIX: "修改",
    WRITE: "编写",
    EXPLAIN: "解释",
    TEST: "测试",
}

# ---------------------------------------------------------------------------
# 操作类型
# ---------------------------------------------------------------------------

READ = "read"
RUN = "run"
CREATE = "create"
COMPLETE = "complete"
MODIFY = "modify"
RENAME = "rename"
DELETE = "delete"

OPERATIONS = (READ, RUN, CREATE, COMPLETE, MODIFY, RENAME, DELETE)

OPERATION_LABELS = {
    READ: "只读",
    RUN: "运行",
    CREATE: "新增",
    COMPLETE: "补全",
    MODIFY: "修改",
    RENAME: "重命名",
    DELETE: "删除",
}

# 每个动作允许哪些 operation。校验放在 schema 里，避免语义层
# 输出一个「explain + delete」这种执行层无法解释的组合。
ACTION_OPERATIONS: dict[str, frozenset[str]] = {
    FIX: frozenset({MODIFY}),
    WRITE: frozenset({CREATE, COMPLETE, MODIFY, RENAME, DELETE}),
    EXPLAIN: frozenset({READ}),
    TEST: frozenset({RUN}),
}

DEFAULT_OPERATION: dict[str, str] = {
    FIX: MODIFY,
    WRITE: CREATE,
    EXPLAIN: READ,
    TEST: RUN,
}

# 会改动工作区的操作。explain/read 和 test/run 不改源码。
MUTATING_OPERATIONS = frozenset({CREATE, COMPLETE, MODIFY, RENAME, DELETE})
# 结构性操作：影响面通常跨文件，v1 不自动执行。
STRUCTURAL_OPERATIONS = frozenset({RENAME, DELETE})

# ---------------------------------------------------------------------------
# operation 的确定性映射
# ---------------------------------------------------------------------------

_RENAME_WORDS = frozenset({"重命名", "改名", "改名为", "rename"})
_DELETE_WORDS = frozenset({
    "删除", "删掉", "删", "移除", "去掉", "delete", "remove",
})
_COMPLETE_WORDS = frozenset({
    "补充完整", "补全", "完善", "填充", "写完", "complete",
})
_CREATE_WORDS = frozenset({
    "写", "实现", "新增", "添加", "加上", "加个", "加一个",
    "写一个", "实现一个", "创建", "新建",
    "write", "implement", "create", "add",
})
_MODIFY_WORDS = frozenset({
    "整理", "格式化",
    "修改", "改成", "改为", "调整", "更新", "重构", "优化", "清理",
    "modify", "change", "update", "refactor", "optimize",
})

_RENAME_CUES = re.compile(r"重命名|改名为|改名|\brename\b", re.IGNORECASE)
_DELETE_CUES = re.compile(
    r"删除|删掉|删(?:了|掉)?|移除|去掉|清理掉|\bdelete\b|\bremove\b",
    re.IGNORECASE,
)
# A complete edit instruction with a comment as the object of removal.
# Keep combined or unconsumed structural instructions on the review path.
_COMMENT_EDIT = re.compile(
    r"(?:please\s+)?(?:edit|modify|update)\s+(?:(?:the|backup|file)\s+)*"
    r"`?[\w./-]+\.\w+`?\s+to\s+(?:remove|delete)\s+(?:(?:the|an?|obsolete|old|outdated)\s+)*"
    r"comments?\.?(?:\s+leave\s+`?[\w./-]+\.\w+`?\s+alone\.?)?", re.I)
_COMPLETE_CUES = re.compile(
    r"补充完整|补全|完善|填充|写完|实现完|\bcomplete\b", re.IGNORECASE)
_CREATE_CUES = re.compile(
    r"新建|创建|新增|添加|加上|加个|加一个|写一个|实现一个|"
    r"\bcreate\b|\badd\b|\bimplement\b|\bwrite\b",
    re.IGNORECASE,
)
_MODIFY_CUES = re.compile(
    r"重构|优化|调整|更新|修改|改成|改为|"
    r"\brefactor\b|\boptimize\b|\bupdate\b|\bmodify\b|\bchange\b",
    re.IGNORECASE,
)


def classify_operation(
    text: str,
    action: str,
    matched_word: str = "",
) -> str:
    """把动作 + 文本映射成一个合法 operation。

    这不是语义理解，只是一条确定性的默认规则。真正的长尾由语义层
    输出结构化结果；这里保证规则层也能给出一个可校验的值。
    """
    if action not in ACTIONS:
        raise ValueError(f"unknown action: {action!r}")

    if action == FIX:
        return MODIFY
    if action == EXPLAIN:
        return READ
    if action == TEST:
        return RUN
    if _COMMENT_EDIT.fullmatch(text.strip()):
        return MODIFY

    # write：先看命中的原词，再看整句线索。
    word = (matched_word or "").lower()
    for words, operation in (
        (_RENAME_WORDS, RENAME),
        (_DELETE_WORDS, DELETE),
        (_COMPLETE_WORDS, COMPLETE),
        (_CREATE_WORDS, CREATE),
        (_MODIFY_WORDS, MODIFY),
    ):
        if word in words:
            return operation

    low = text or ""
    for cues, operation in (
        (_RENAME_CUES, RENAME),
        (_DELETE_CUES, DELETE),
        (_COMPLETE_CUES, COMPLETE),
        (_MODIFY_CUES, MODIFY),
        (_CREATE_CUES, CREATE),
    ):
        if cues.search(low):
            return operation
    return DEFAULT_OPERATION[WRITE]


def validate_action_operation(action: str, operation: str) -> None:
    """校验动作和操作是否匹配。不匹配直接抛 ValueError。"""
    if action not in ACTIONS:
        raise ValueError(f"unknown action: {action!r}")
    if operation not in OPERATIONS:
        raise ValueError(f"unknown operation: {operation!r}")
    if operation not in ACTION_OPERATIONS[action]:
        allowed = "、".join(sorted(ACTION_OPERATIONS[action]))
        raise ValueError(
            f"operation {operation!r} is not valid for action {action!r}; "
            f"allowed: {allowed}"
        )


def default_operation(action: str) -> str:
    if action not in ACTIONS:
        raise ValueError(f"unknown action: {action!r}")
    return DEFAULT_OPERATION[action]


def action_label(action: str) -> str:
    return ACTION_LABELS.get(action, action)


def operation_label(operation: str) -> str:
    return OPERATION_LABELS.get(operation, operation)


def is_mutating(operation: str) -> bool:
    return operation in MUTATING_OPERATIONS


def is_structural(operation: str) -> bool:
    return operation in STRUCTURAL_OPERATIONS


# ---------------------------------------------------------------------------
# 结构化任务：给语义层和复杂意图用
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRequirement:
    """User requirement attached to a task, with its original evidence."""

    value: str
    quote: str
    turn: int = 0
    target_symbol: str = ""

    def __post_init__(self):
        if (not isinstance(self.value, str) or not self.value.strip()
                or not isinstance(self.quote, str) or self.value not in self.quote
                or type(self.turn) is not int or self.turn > 0
                or not isinstance(self.target_symbol, str)):
            raise ValueError("invalid task requirement")

    def to_dict(self):
        return {"value": self.value, "quote": self.quote, "turn": self.turn,
                "target_symbol": self.target_symbol}


@dataclass(frozen=True)
class TestSubject:
    """A tested implementation, not the destination of a test artifact."""
    file: str = ""
    symbol: str = ""
    related_steps: tuple[int, ...] = ()
    purpose: str = "unknown"

    def __post_init__(self):
        from pathlib import PureWindowsPath, PurePosixPath
        if (not isinstance(self.file, str) or not isinstance(self.symbol, str)
                or PureWindowsPath(self.file).anchor or ".." in PurePosixPath(self.file).parts
                or "\\" in self.file or not isinstance(self.related_steps, tuple)
                or any(type(i) is not int or i < 0 for i in self.related_steps)
                or tuple(sorted(set(self.related_steps))) != self.related_steps
                or self.purpose not in ("unknown", "general", "regression", "feature_behavior", "change_behavior")):
            raise ValueError("invalid test subject")
        # A deferred file can still have a known symbolic relationship to an
        # earlier implementation step. The concrete file is bound by its
        # runtime receipt, not guessed during routing.
        if (not self.file and not (self.symbol and self.related_steps) and self.purpose != "unknown") or (bool(self.related_steps) != (self.purpose in (
                "regression", "feature_behavior", "change_behavior"))):
            raise ValueError("invalid test association")

    def to_dict(self):
        return {"file": self.file, "symbol": self.symbol, "related_steps": list(self.related_steps),
                "purpose": self.purpose}


def related_test_steps(tasks, file, symbol):
    if not file and symbol:
        # A unique exact symbol is safe to associate before its file is
        # discovered. Repeated names in different tasks are ambiguous.
        candidates = []
        for index, task in enumerate(tasks):
            if not task.mutating or task.workflow not in ("bugfix", "feature"):
                continue
            symbols = {r.target_symbol for r in task.requirements if r.target_symbol}
            if task.target_symbol:
                symbols.add(task.target_symbol)
            if symbol in symbols:
                candidates.append(index)
        return tuple(candidates) if len(candidates) == 1 else ()
    related = []
    for index, task in enumerate(tasks):
        if (not file or task.target_file != file or not task.mutating
                or task.workflow not in ("bugfix", "feature")):
            continue
        symbols = {r.target_symbol for r in task.requirements if r.target_symbol}
        if task.target_symbol:
            symbols.add(task.target_symbol)
        if not symbol or not symbols or symbol in symbols:
            related.append(index)
    return tuple(related)


def test_purpose(tasks, file, related):
    flows = {tasks[i].workflow for i in related}
    unresolved = any(t.mutating and t.workflow in ("bugfix", "feature") and not t.target_file for t in tasks)
    return ("unknown" if not flows and (not file or unresolved) else "general" if not flows else "regression" if flows == {"bugfix"}
            else "feature_behavior" if flows == {"feature"} else "change_behavior")


@dataclass(frozen=True)
class CreationScope:
    """User-grounded destination/cardinality for a deferred Python creation."""

    directory: str = ""  # '' unspecified; '.' workspace root
    file_count: int | None = None
    directory_quote: str = ""
    count_quote: str = ""

    def __post_init__(self):
        from pathlib import PurePosixPath, PureWindowsPath
        if (not isinstance(self.directory, str) or not isinstance(self.directory_quote, str)
                or not isinstance(self.count_quote, str) or bool(self.directory) != bool(self.directory_quote)
                or (self.file_count is not None) != bool(self.count_quote)
                or (self.file_count is not None and (type(self.file_count) is not int or not 1 <= self.file_count <= 32))
                or not (self.directory or self.file_count is not None)):
            raise ValueError("invalid creation scope")
        if self.directory and self.directory != ".":
            path = PurePosixPath(self.directory)
            if (PureWindowsPath(self.directory).anchor or path.as_posix() != self.directory
                    or any(c in self.directory for c in "\\:*?\x00")
                    or any(p.startswith(".") or p.casefold() in ("memory", "_scratch", "__pycache__")
                           or p.rstrip(" .") != p or PureWindowsPath(p).is_reserved() for p in path.parts)):
                raise ValueError("invalid creation directory")

    def to_dict(self):
        return {"directory": self.directory, "file_count": self.file_count,
                "directory_quote": self.directory_quote, "count_quote": self.count_quote}


@dataclass(frozen=True)
class IntentTask:
    """一个可执行的小任务。

    单意图就是只有一个 task 的 plan；复杂意图就是多个带依赖的 task。
    `depends_on` 存的是**前面任务的下标**，这样不会出现环。
    """

    action: str
    operation: str
    target_file: str = ""
    target_symbol: str = ""
    constraints: tuple[str, ...] = ()
    depends_on: tuple[int, ...] = ()
    workflow: str = ""
    requirements: tuple[TaskRequirement, ...] = ()
    test_subjects: tuple[TestSubject, ...] | None = None
    creation_scope: CreationScope | None = None

    def __post_init__(self) -> None:
        if self.creation_scope is not None and (not isinstance(self.creation_scope, CreationScope)
                or self.workflow != "feature" or self.operation != "create" or self.target_file):
            raise ValueError("creation scope requires a deferred implementation creation")
        if self.test_subjects is not None and (self.workflow != "test_generation"
                or not isinstance(self.test_subjects, tuple) or not self.test_subjects
                or not all(isinstance(s, TestSubject) for s in self.test_subjects)):
            raise ValueError("invalid test subjects")
        validate_action_operation(self.action, self.operation)
        if any(not isinstance(v, str) or "\x00" in v for v in (self.target_file, self.target_symbol)):
            raise ValueError("task targets must be strings")
        if not isinstance(self.constraints, tuple) or not all(isinstance(v, str) for v in self.constraints):
            raise ValueError("task constraints must be a tuple of strings")
        if (not isinstance(self.requirements, tuple)
                or not all(isinstance(r, TaskRequirement) for r in self.requirements)):
            raise ValueError("task requirements must be a tuple of TaskRequirement")
        if self.workflow in ("feature", "test_generation") and self.action != WRITE:
            raise ValueError("writing workflow requires write action")
        if self.workflow == "verification" and self.action != TEST:
            raise ValueError("verification workflow requires test action")
        if self.workflow == "bugfix" and self.action != FIX:
            raise ValueError("bugfix workflow requires fix action")
        if self.workflow == "discovery" and (self.action, self.operation) != ("explain", "read"):
            raise ValueError("discovery requires read-only analysis")
        if self.workflow not in ("", "bugfix", "feature", "test_generation", "verification", "analysis", "discovery"):
            raise ValueError("unknown workflow")
        if any(type(dep) is not int or dep < 0 for dep in self.depends_on):
            raise ValueError("depends_on 不能包含负数")

    @property
    def mutating(self) -> bool:
        return is_mutating(self.operation)


@dataclass(frozen=True)
class TaskPlan:
    """一条用户输入的完整结构化解析结果。"""

    tasks: tuple[IntentTask, ...]
    confidence: float | None = None
    source: str = ""
    raw_text: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.tasks, tuple) or not all(isinstance(t, IntentTask) for t in self.tasks):
            raise ValueError("plan tasks must be a tuple of IntentTask")
        if not self.tasks:
            raise ValueError("TaskPlan 至少需要一个 task")
        if len(self.tasks) > 32:
            raise ValueError("TaskPlan supports at most 32 tasks")
        for index, task in enumerate(self.tasks):
            if task.creation_scope is not None and (index == 0 or self.tasks[index-1].workflow != "discovery"
                    or index-1 not in task.depends_on):
                raise ValueError("deferred creation scope requires its discovery predecessor")
            for subject in task.test_subjects or ():
                expected = related_test_steps(self.tasks[:index], subject.file, subject.symbol)
                if (subject.related_steps != expected
                        or subject.purpose != test_purpose(self.tasks[:index], subject.file, expected)):
                    raise ValueError("test association does not match earlier implementation steps")
            for dep in task.depends_on:
                if dep >= index:
                    raise ValueError(
                        "depends_on 只能指向更早的任务，"
                        f"但 task[{index}] 依赖了 task[{dep}]"
                    )
        if self.confidence is not None and (type(self.confidence) not in (int, float)
                                            or not 0.0 <= self.confidence <= 1.0):
            raise ValueError("confidence 必须在 [0, 1] 内")

    @property
    def mutating(self) -> bool:
        return any(task.mutating for task in self.tasks)

    def to_dict(self) -> dict:
        return {
            "tasks": [
                {
                    "action": task.action,
                    "operation": task.operation,
                    "target_file": task.target_file,
                    "target_symbol": task.target_symbol,
                    "constraints": list(task.constraints),
                    "depends_on": list(task.depends_on),
                    "workflow": task.workflow,
                    **({"requirements": [r.to_dict() for r in task.requirements]} if task.requirements else {}),
                    **({"test_subjects": [s.to_dict() for s in task.test_subjects]} if task.test_subjects is not None else {}),
                    **({"creation_scope": task.creation_scope.to_dict()} if task.creation_scope is not None else {}),
                }
                for task in self.tasks
            ],
            "confidence": self.confidence,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "TaskPlan":
        if not isinstance(data, dict) or set(data) - {"tasks", "confidence", "source"}:
            raise ValueError("invalid plan fields")
        tasks = data.get("tasks")
        if not isinstance(tasks, list) or not 1 <= len(tasks) <= 32:
            raise ValueError("invalid task list")
        fields = {"action", "operation", "target_file", "target_symbol", "constraints", "depends_on", "workflow",
                  "requirements", "test_subjects", "creation_scope"}
        parsed = []
        for task in tasks:
            if not isinstance(task, dict) or set(task) - fields:
                raise ValueError("invalid task fields")
            values = dict(task)
            for key in ("constraints", "depends_on"):
                raw = values.get(key, [])
                if not isinstance(raw, list):
                    raise ValueError("task lists must be arrays")
                values[key] = tuple(raw)
            try:
                requirements = values.get("requirements", [])
                if not isinstance(requirements, list) or any(not isinstance(r, dict) for r in requirements):
                    raise ValueError("invalid task requirements")
                values["requirements"] = tuple(TaskRequirement(**r) for r in requirements)
                if "test_subjects" in values:
                    rows = values["test_subjects"]
                    if not isinstance(rows, list) or any(not isinstance(r, dict) or not isinstance(r.get("related_steps"), list) for r in rows):
                        raise ValueError("invalid test subjects")
                    values["test_subjects"] = tuple(TestSubject(**{**r, "related_steps": tuple(r["related_steps"])}) for r in rows)
                if "creation_scope" in values:
                    if not isinstance(values["creation_scope"], dict):
                        raise ValueError("invalid creation scope")
                    values["creation_scope"] = CreationScope(**values["creation_scope"])
                parsed.append(IntentTask(**values))
            except TypeError as exc:
                raise ValueError("invalid task") from exc
        return cls(tuple(parsed), data.get("confidence"), data.get("source", ""))
