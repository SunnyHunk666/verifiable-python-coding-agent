"""Extract and validate action boundaries from the original user request."""
from __future__ import annotations

from dataclasses import dataclass
import re

from intent.rules import decide
from intent.signals import detect, instruction_text, instruction_words


# Deliberately narrow grammar. Unconsumed instructions go to the semantic planner.
_PATH = r"(?:[A-Za-z0-9_-]+/)*[A-Za-z_][A-Za-z0-9_-]*\.py"
_FILE = rf"`?(?P<file>{_PATH})`?"
_ACTION = {"bugfix": "fix", "feature": "write", "analysis": "explain",
           "test_generation": "write", "verification": "test"}
_API = re.compile(r"(?:两个文件都|都)?(?:不要改|保留|保持)公开接口(?:不变)?")
_ALL = frozenset(_ACTION)
_IMPLEMENT = {"feature", "bugfix"}
_NO_CHANGE = r"(?:先|暂时)?(?:别动|不动|不要改|别改|不要修改|不修改|保持原样|保持不变)"
_NO_FILES = re.compile(rf"(?:代码|文件){_NO_CHANGE}|(?:别改|不要改|不要修改|不修改|禁止修改|不允许修改|不得修改)(?:任何|任何一个|所有)?(?:文件|代码)")
_NO_SOURCE = re.compile(rf"(?:源码|生产代码|业务代码|实现){_NO_CHANGE}|(?:暂时)?(?:保持|保留)(?:现有)?(?:源码|实现)原样|(?:别改|不要改|不要修改|不改|不修改|禁止修改|不允许修改|不得修改)(?:生产代码|源码|业务代码|实现(?:代码)?)")
_LOCAL = re.compile(rf"{_FILE}\s*(?:文件)?{_NO_CHANGE}|(?:别改|不要改|不修改)\s*`?(?P<other>{_PATH})`?")
_NO_NEW_TEST = re.compile(r"(?:不用|不要|不必|别|不|禁止)(?:再)?(?:写|新增|补|添加)(?:新|任何)?(?:测试|用例)")
_ADVICE = re.compile(r"(?:请|先|仅|只|需要|帮我|给我|给|提供|一个|一些|一份|说说|\s)*(?:修法|改法|修复建议|修改建议|修复方案|排查建议|建议|方案)")
_EXCLUSIVE = re.compile(r"^(?:请|先|本轮|帮我|这次|\s)*(?:只|仅)")
_BOUNDARY = re.compile(r"[，,。；;！？!?\n]|然后|接着|并且|顺便|以及|(?:并|再)(?=帮我|解释|修复|运行|执行|新增|写|给)|(?:并|且|也|同时)(?=(?:不|别|不要|禁止)(?:再)?(?:修改|改|写|新增|补|添加|指定))|(?:并|且|同时)(?=在\s*[^，。；;\n]*?目录\s*(?:不|别|不要|禁止)(?:再)?(?:新增|写|补|添加))|\b(?:and then|then)\b", re.I)

# A narrow grammar for an explicit *write scope*, not a general semantic
# classifier. "修改实际实现" names the implementation category without
# choosing bugfix vs feature; the semantic Reading still chooses that action.
_IMPLEMENTATION_SCOPE = re.compile(r"(?P<verb>修改|修复|补全|完善|调整)\s*(?:实际|当前|现用|现有|已有|相关|对应|必要|目标)?(?:的)?(?:实现(?:模块|文件|代码)?|源码|生产代码|业务代码)")
_SCOPE_JOIN = re.compile(r"(?:并|且|同时)")
_POSITIVE_TEST = re.compile(r"^(?:在\s*[^，。；;\n]*?目录\s*)?(?:新增|编写|添加|补写|补充|写|生成)")
# Explicit read-only prerequisite. In "定位现用实现", 实现 is the
# object, not an implementation verb. Do not infer permissions from arbitrary
# keyword mentions, conditions, or a quoted/code span.
_INSPECT_PREFIX = r"(?:(?:请|帮我|先|再|然后|接着)\s*)*"
_INSPECT_VERB = r"(?:定位|查找|找出|查看|阅读|检查)"
# Modifiers describe the inspected object, not independent write actions.
# Keep a full-clause grammar; never grant implementation rights from a noun.
_INSPECT_QUALIFIER = r"(?:当前|现用|真实|实际(?:使用|调用|生效)?|生效|正在使用|真正使用|目标|对应|相关|现有|已有)(?:的)?"
_INSPECT_OBJECT = r"(?:实现(?:模块|文件|代码)?|源码|业务代码|模块|文件|函数|调用入口|调用关系|测试)"
_EXPLICIT_INSPECT = re.compile(rf"^\s*{_INSPECT_PREFIX}{_INSPECT_VERB}\s*(?:{_INSPECT_QUALIFIER}\s*)?{_INSPECT_OBJECT}(?:的位置|所在位置)?\s*$")


@dataclass(frozen=True)
class ActionBoundary:
    allowed: frozenset[str]
    protected_files: tuple[str, ...]

    def check(self, task):
        if task.workflow not in self.allowed:
            raise ValueError("workflow exceeds user action boundary")
        if self.protected_files and task.workflow in _IMPLEMENT:
            if not task.target_file or task.target_file in self.protected_files:
                raise ValueError("implementation target conflicts with protected file")

    def as_dict(self):
        return {"allowed_workflows": sorted(self.allowed), "protected_files": list(self.protected_files)}


def _clauses(text):
    # Split on instruction tokens only. Quoted examples and inline identifiers
    # may contain punctuation or verbs that look like additional requests.
    visible, words = instruction_text(text), instruction_words(text)
    start = 0
    for match in _BOUNDARY.finditer(words):
        if part := visible[start:match.start()].strip():
            yield part
        start = match.end()
    if part := visible[start:].strip():
        yield part


def _apply_restriction(part, words, allowed, protected):
    """Consume an explicit restriction without constructing a task."""
    restriction = re.sub(r"^(?:请|这次|本轮|先|暂时|\s)+|(?:就行|即可|哦)$", "", words)
    if local := _LOCAL.fullmatch(re.sub(r"^(?:请|这次|本轮|先|暂时|\s)+", "", part)):
        protected.append(local["file"] or local["other"])
    elif _NO_FILES.fullmatch(restriction):
        allowed.intersection_update({"analysis", "verification"})
    elif _NO_SOURCE.fullmatch(restriction):
        allowed.difference_update(_IMPLEMENT)
    elif _NO_NEW_TEST.fullmatch(restriction) or _NO_NEW_TEST.fullmatch(re.sub(r"^在\s*[^，。；;\n]*?目录\s*", "", restriction)):
        allowed.discard("test_generation")
    else:
        return False
    return True


def _exclusive_workflow(words, part):
    if _EXCLUSIVE.match(words):
        sig = decide(part).signals
        if _ADVICE.fullmatch(words) or sig.action == "explain":
            return "analysis"
        if sig.action == "test":
            return "verification"
        if any(m.test_artifact and not m.negated for m in sig.mentions):
            return "test_generation"
    return None


def _implementation_scope(words):
    match = _IMPLEMENTATION_SCOPE.fullmatch(words.strip())
    if not match:
        return set()
    verb = match['verb']
    return {'bugfix'} if verb == '修复' else {'feature'} if verb in ('补全', '完善') else set(_IMPLEMENT)


def _exclusive_workflows(words, part):
    """Recognize scope-bearing coordinated actions without trusting the plan.

    A scope such as '仅修改实际实现并在 tests 目录新增回归测试'
    authorizes both explicitly named write categories. A test mention alone
    is not sufficient to authorize an implementation edit.
    """
    prefix = _EXCLUSIVE.match(words)
    if prefix:
        body = words[prefix.end():]
        if flows := _implementation_scope(body):
            return flows
        if join := _SCOPE_JOIN.search(body):
            flows = _implementation_scope(body[:join.start()])
            right = body[join.end():].strip()
            # The positive test action must itself parse as a test-writing
            # clause. Masked inline identifiers retain their original offsets.
            right_part = part[prefix.end()+join.end():].strip()
            if (flows and _POSITIVE_TEST.match(right) and
                    not re.search(r"(?:不要|不用|不必|禁止|别|不)(?:再)?(?:修改|改|新增|写|添加|补)", right) and
                    (extracted := _clause_task(right_part)) and extracted[0] == 'test_generation'):
                return flows | {'test_generation'}
            if flows:
                # Once the left scope is explicit, do not fall back to a
                # whole-clause test keyword (e.g. '参考新增测试的示例').
                # Only a separately recognized positive companion can add
                # permission, and global prohibitions are still intersected.
                return flows | ({'analysis'} if _EXPLICIT_INSPECT.fullmatch(right) else set())
    flow = _exclusive_workflow(words, part)
    return {flow} if flow else set()


def _explicit_companion_workflows(part):
    # Only a positively requested read-only inspection (or an already
    # recognized concrete clause) can coexist with an exclusive action limit.
    if _EXPLICIT_INSPECT.fullmatch(instruction_words(part).strip()):
        return {'analysis'}
    extracted = _clause_task(part)
    return {extracted[0]} if extracted else set()


def extract_action_boundary(text):
    """Extract explicit action limits independently of a candidate TaskPlan."""
    if detect(text).code_only:
        return ActionBoundary(frozenset({"analysis"}), ())
    # 从原文分别收集允许的工作流与受保护的文件，作为后续 Plan 的约束。
    allowed, protected = set(_ALL), []
    exclusive, remaining = set(), []
    for part in _clauses(text):
        words = instruction_words(part).strip()
        if _API.fullmatch(words) or _apply_restriction(part, words, allowed, protected):
            continue
        if workflows := _exclusive_workflows(words, part):
            exclusive.update(workflows)
        else:
            remaining.append(part)
    if exclusive:
        # Explicitly requested adjacent work can coexist with an exclusive
        # clause. Unknown clauses must not broaden this boundary.
        for part in remaining:
            exclusive.update(_explicit_companion_workflows(part))
        allowed.intersection_update(exclusive)
    return ActionBoundary(frozenset(allowed), tuple(dict.fromkeys(protected)))


_SYMBOL = r"`?(?P<symbol>[A-Za-z_][A-Za-z0-9_]*)(?:\(\))?`?"


_PREFIX = r"(?:请|帮我|先|再|只|仅|一下|\s)*"


_RULES = (
    (rf"(?:修复|修一下)\s*{_FILE}\s*(?:里的?|的)\s*[\w -]{{1,24}}(?:错误|问题|崩溃)", "bugfix", "modify"),
    (rf"补全\s*{_FILE}\s*(?:里的?|的)\s*{_SYMBOL}(?:\s*函数)?", "feature", "complete"),
    (rf"解释(?:一下)?\s*{_FILE}(?:\s*的解析流程)?", "analysis", "read"),
    (r"(?:运行|跑)(?:一下)?(?:已有|现有)?测试", "verification", "run"),
    (r"(?:写|补|新增)(?:一条|一个)?(?:回归|单元)测试", "test_generation", "create"),
)


_PATTERNS = [(re.compile(_PREFIX + pattern), flow, op) for pattern, flow, op in _RULES]


_REFERENCE_HEADER = re.compile(r"^(?:参考|参照|对照)\s*(?:以下|下面|下列|上述|这些)(?:说明|内容|示例|例子|代码|资料|材料|片段)?[：:\s]*$")


def _clause_task(part):
    # A header that introduces supplied context is not a separate analysis
    # request merely because it contains the noun '说明'.
    if _REFERENCE_HEADER.fullmatch(instruction_words(part).strip()):
        return None
    for pattern, flow, operation in _PATTERNS:
        if match := pattern.fullmatch(part):
            fields = match.groupdict()
            return flow, operation, fields.get("file", ""), fields.get("symbol", "")
    verdict = decide(part)
    signals = verdict.signals
    mentions = [m for m in signals.mentions if not m.negated]
    paths = set(re.findall(_PATH, part))
    if len(paths) > 1:
        return None
    words = instruction_words(part)
    implementing = any(m.implementation_request for m in mentions)
    artifacts = [m for m in mentions if m.test_artifact]
    if re.search(r"之后|接下来|完成后|完再|完就|之后再|顺手|同时|然后|并(?!(?:发|行))|再(?=把|将|做|去|提交|部署)", words):
        return None
    if _ADVICE.fullmatch(words):
        flow, operation = "analysis", "read"
    elif not verdict.resolved or implementing:
        return None
    elif signals.action == "explain" and not artifacts and not any(m.kind == "test" for m in mentions):
        flow, operation = "analysis", "read"
    elif signals.action == "test" and re.search(r"跑|运行|执行|\brun\b", words, re.I):
        flow, operation = "verification", "run"
    elif signals.action == "write" and len(artifacts) == 1 and not any(m.kind == "explain" for m in mentions):
        flow, operation = "test_generation", "create"
    else:
        return None
    return flow, operation, next(iter(paths), ""), ""
