"""Translate a validated interpretation into a preview under the workspace's file policy."""
from dataclasses import replace
from pathlib import Path, PureWindowsPath
import re

from agent.planning.task_plan import plan_with_verification
from agent.safety.access_scope import AccessScope, is_test_path
from agent.planning.decisions import Chat, Clarify, Goal, GoalSpec
from agent.planning.acceptance import _acceptance_for
from agent.planning.targets import _EDIT_REFERENCE, _extract_paths, _has_action_target
from agent.safety.policy import classify_risk, requires_confirmation
from agent.planning.workspace import has_test_infra
from intent.action_semantics import modify_semantics
from intent.direct_plan import extract_action_boundary
from intent.signals import detect, instruction_text, instruction_words
from intent.taxonomy import IntentTask, TaskRequirement, TestSubject, related_test_steps, test_purpose


_CHAT = {"answer": "在对话中回答。", "chat_code": "在对话中给出代码或补丁。",
         "workspace_findings": "读取或检查工作区后，在对话中报告结果。"}
_GAPS = {"target": "目标文件或函数", "delivery": "交付方式", "action": "要执行的操作", "condition": "具体需求"}
_SELF_APPLY = re.compile(r"我(?:会)?自己应用|\bi(?:'ll| will) apply (?:it|the patch) myself\b", re.I)
# Only recognize explicit workflow conditions here. A condition on a function's
# input (e.g. "如果为空就返回 None") remains an ordinary behavior requirement.
_CONDITIONAL_WORK = re.compile(
    r"^\s*(?:请\s*)?(?:如果|若)\s*(?:(?:现有|已有|项目的?)?测试|pytest)\s*"
    r"(?:失败|通过|不通过|全绿|没过)[，,\s]*(?:就|则)?\s*(?:帮我|请)?\s*"
    r"(?:补全|修复|修一下|修改|新增|编写|写|解释)[^。！？\n]*?否则")
_TEST_BRANCH = re.compile(
    r"(?:如果|假如|若|当)\s*(?:(?:现有|已有|项目的?|全量)\s*)?(?:测试|pytest)"
    r"\s*(?:失败|通过|不通过|全绿|没过)[，,\s]*(?:就|则|再)?\s*(?:帮我|请)?\s*"
    r"(?:修复|修一下|修改|补全|新增|编写|写|解释)|"
    r"\bif (?:the )?tests? (?:fail|pass)\b", re.I)
_WAIT_FOR_USER = re.compile(
    r"(?:等(?:待)?(?:我|用户)(?:的)?(?:确认|批准|同意|审核|回复)|"
    r"(?:我|用户)(?:确认|批准|同意|审核)(?=后|之后))\s*"
    r"(?:(?:后|之后)[，,\s]*(?:才|再|方可)?|[，,\s]*(?:才|再|方可))\s*"
    r"(?:执行\s*)?(?P<next>[^，,。；;！？\n]+)|"
    r"\b(?:wait for my (?:approval|confirmation)|after I (?:approve|confirm))\s*(?:before|to|then)?\s*(?P<english>[^,.;!?\n]+)",
    re.I)
_GIT_COMMIT = re.compile(r"(?:git\s+commit|Git\s*提交|提交到\s*Git|创建\s*Git\s*提交)", re.I)
_NO_COMMIT = re.compile(
    r"(?:不要|不用|别|禁止|暂不|先不)\s*(?:自动\s*)?(?:执行\s*)?(?:git\s+commit|Git\s*提交|提交到\s*Git)|"
    r"\b(?:do not|don't|never) (?:auto[- ]?)?commit\b", re.I)
_SEPARATE_STEPS = re.compile(
    r"(?:分别|逐项|逐步|分开|每步|每一步)(?:提交|验收|验证|测试)|"
    r"\b(?:separately|individually) (?:verify|test|submit)\b|\b(?:verify|test|submit) each\b", re.I)
_FINAL_TEST_RUN = re.compile(r"^(?:(?:请|帮我|然后|再|并|实际|最后|接着|完成后)\s*){0,8}(?:运行|执行|跑)(?:一下|一遍)?")


def _execution_limit(text, reading):
    """Compile known execution conditions or return a precise clarification."""
    # 检查本轮原文，并纳入 Reading 明确引用的上一轮限制。
    parts = [instruction_text(text)]
    parts.extend(instruction_text(c.quote) for c in reading.constraints if c.turn == -1)
    manual_commit = False
    for part in parts:
        # Backticks surrounding a named Git operation are just formatting.
        visible = part.replace("`", "")
        if _TEST_BRANCH.search(instruction_words(part)):
            return "default", Clarify("任务取决于测试结果。请指定本轮先执行哪项工作。", reason="conditional_workflow")
        # 限制 Git 提交时，只调整提交策略。确认范围含糊时，请用户说明允许先做什么。
        if _NO_COMMIT.search(visible):
            manual_commit = True
        for match in _WAIT_FOR_USER.finditer(visible):
            following = (match["next"] or match["english"]).strip()
            if _GIT_COMMIT.fullmatch(following):
                manual_commit = True
            elif following in ("提交", "commit"):
                return "default", Clarify("你说的确认后再提交，是指先修改并验证、确认后再执行 Git commit，还是确认后才修改文件？",
                                          reason="approval_boundary")
            else:
                return "default", Clarify("这项操作需要你确认后才能继续。目前请指定本轮允许先做的工作。",
                                          reason="approval_boundary")
    return ("manual" if manual_commit else "default"), None


def _file(root, operand):
    # 把文本中的文件名校验为工作区相对路径。修改目标是否存在由 _file_goal() 检查。
    name = operand.path
    if not name or PureWindowsPath(name).anchor or ".." in Path(name).parts:
        raise ValueError("请给出工作目录内的具体文件。")
    path = (root / name).resolve()
    if path != root / name or root not in path.parents or path.is_dir():
        raise ValueError("请确认工作目录内的文件路径。")
    return path.relative_to(root).as_posix()


def resolve_interpretation(text, result, cwd, *, requirement_checks=()):
    # Interpretation 保存解析结果，先根据 Reading 判断继续方式，再校验执行条件。
    reading = result.reading
    if reading is None:
        # 没有可用 Reading 时，根据失败原因给出下一轮需要的信息。
        if result.source == "missing_workspace":
            return Clarify("请指定已有的工作目录。", reason=result.source)
        return Clarify("未取得可核对的意图结果。请重新说明要做什么、在哪里交付。", reason=result.source)
    route = reading.suggested_route
    # 只缺文件且已知要做什么时，允许后续通过 Discovery 定位。
    # 未绑定的指代或缺失的业务要求仍需用户补充。
    if (set(reading.unresolved) == {"target"}
            and (reading.defaults_to_workspace or {d.value for d in reading.deliveries} == {"workspace_change"})
            and any(a.kind.value in ("modify", "create", "write_tests") and not a.targets for a in reading.actions)
            and not _EDIT_REFERENCE.search(instruction_words(text)) and _has_action_target(text, detect(text))):
        route = "workspace_change"
    if route in _CHAT:
        return Chat(hint=_CHAT[route], operation="read", reason=route)
    if route == "clarify":
        # 将 Reading 的未决字段转换成用户可以直接回答的问题。
        if set(reading.unresolved) == {"condition"}:
            return Clarify("请补充期望行为，例如这个输入应该返回什么结果。", reason="missing_intent_fields")
        if set(reading.unresolved) == {"delivery"}:
            return Clarify("你希望我把代码发在聊天里，还是直接写进项目？", reason="missing_intent_fields")
        gaps = "、".join(_GAPS[k] for k in reading.unresolved) or "交付方式"
        return Clarify(f"请补充{gaps}。", reason="missing_intent_fields")
    # 创建写入任务前，重新根据原文检查交付冲突、条件执行及人工确认要求。
    if _SELF_APPLY.search(instruction_words(text)):
        return Clarify("你提到了自行应用补丁。请确认是否只需要在聊天里给出补丁。", reason="delivery_conflict")
    signals = detect(text)
    if signals.operation in ("rename", "delete"):
        return Chat(hint="结构性操作需要单独审查。", reason="unsupported_operation")
    if _CONDITIONAL_WORK.search(instruction_words(text)):
        return Clarify("请指定先执行的操作。", reason="conditional_workflow")
    commit_policy, clarification = _execution_limit(text, reading)
    if clarification is not None:
        return clarification
    if not cwd.is_dir():
        return Clarify("请指定已有的工作目录。", reason="missing_workspace")
    # 工作区任务在这里将动作、目标文件和约束编译成 GoalSpec 与 TaskPlan。
    try:
        goal = _file_goal(text, reading, cwd.resolve(), signals, commit_policy=commit_policy)
        if requirement_checks:
            # 绑定调用方提供的验收检查，供执行器验证具体需求。
            from agent.verification.requirement_evidence import bind_requirement_checks
            goal = replace(goal, spec=bind_requirement_checks(goal.spec, requirement_checks))
        return goal
    except (ValueError, OSError, RuntimeError) as exc:
        return Clarify(f"请确认修改范围。{exc}", reason="scope_unresolved")


def _file_goal(text, reading, root, signals, *, commit_policy="default"):
    # 用原文提取允许的工作流和受保护文件，再逐项检查生成的步骤。
    boundary = extract_action_boundary(text)
    separate_steps = bool(_SEPARATE_STEPS.search(instruction_words(text)))
    from .creation_planning import (
        TargetUnit, creation_units, normalize_creation_actions,
    )
    actions = normalize_creation_actions(text, reading.actions, separate_steps=separate_steps)
    single_create_action = sum(a.kind.value == "create" for a in actions) == 1
    tasks = []
    writes, reads = set(), set()
    implementation_targets = set()
    read_only = {root / name for name in boundary.protected_files}
    for action_index, action in enumerate(actions):
        kind = action.kind.value
        if kind == "run_tests" and _acceptance_for(text, "write", root, tests_only=False) == "none":
            raise ValueError("用户明确要求不运行测试，不能安排执行验证。")
        sources = {root / _file(root, ref) for ref in action.references if ref.path}
        subject_operands = action.test_subjects
        targets = action.targets
        # "Fix reader.py, then add regression tests." Some readings repeat
        # the implementation as the test destination. Its only occurrence
        # belongs to the earlier edit, so it can only identify the subject.
        if kind == "write_tests" and len(targets) == 1 and targets[0].turn == 0 and targets[0].path:
            subject = root / _file(root, targets[0])
            before, separator, after = text.partition(action.kind.quote)
            if (subject in implementation_targets and not is_test_path(subject, root)
                    and separator and targets[0].path in before and targets[0].path not in separator + after
                    and set(_extract_paths(separator + after, detect(separator + after))) <= reads):
                sources.add(subject)
                if not subject_operands:
                    subject_operands = targets
                targets = ()
        # 被测对象用于关联实现和测试，写入路径另由 targets 决定。
        test_subjects = None
        if kind == "write_tests":
            # Old archived interpretations have no dedicated subject field.
            # Only infer from a single non-example implementation reference.
            if subject_operands is None:
                from intent.interpretation import _REFERENCE
                examples = {m["path"] for m in _REFERENCE.finditer(instruction_text(text))}
                candidates = tuple(ref for ref in action.references if ref.path
                                   and ref.path not in examples and not is_test_path(root / _file(root, ref), root))
                subject_operands = candidates if len({r.path for r in candidates}) == 1 else ()
            if not subject_operands and not action.references:
                # A narrow continuation rule for legacy/model readings that
                # omit the subject of an explicitly requested follow-up test.
                from intent.interpretation import Operand
                continuation = instruction_words(action.kind.quote)
                prior = {t.target_file for t in tasks if t.mutating and t.workflow in ("bugfix", "feature")}
                if (len(prior) == 1 and "" not in prior and re.search(
                        r"(?:再|然后|并|接着|顺便)(?:给(?:本次|这次|上述|刚才)?(?:改动|修改|修复))?\s*(?:补|写|编写|新增|添加|生成)\s*(?:一个|一条)?(?:回归|单元)?测试", continuation)):
                    name = next(iter(prior))
                    subject_operands = (Operand(name, name),)
                    sources.add(root / name)
                elif prior == {""} and re.search(
                        r"(?:再|然后|并|接着|顺便)(?:给(?:本次|这次|上述|刚才)?(?:改动|修改|修复|功能))?\s*(?:补|写|编写|新增|添加|生成)\s*(?:一个|一条)?(?:回归|单元)?测试", continuation):
                    previous = [t for t in tasks if t.mutating and t.workflow in ("bugfix", "feature")]
                    if len(previous) == 1 and previous[0].target_symbol:
                        # The earlier symbolic target is already grounded in
                        # the same turn; its file will come from the receipt.
                        symbol = previous[0].target_symbol
                        subject_operands = (Operand(symbol, symbol),)
            rows = []
            for ref in subject_operands:
                file = _file(root, ref) if ref.path else ""
                if file and is_test_path(root / file, root):
                    raise ValueError("A test artifact is not an implementation subject.")
                symbol = ref.value if ref.file or not file else ""
                related = related_test_steps(tasks, file, symbol)
                rows.append(TestSubject(file, symbol, related, test_purpose(tasks, file, related)))
            test_subjects = tuple(dict.fromkeys(rows)) or (TestSubject(),)
        reads.update(path.relative_to(root).as_posix() for path in sources)
        # A later test may import the implementation that the user asked us to edit.
        read_only.update(sources - implementation_targets if kind == "write_tests" else sources)
        if any(root / name in read_only for name in writes):
            raise ValueError("参照文件或受保护文件不能作为写入目标。")
        mutating = kind in ("modify", "create", "write_tests")
        if kind == "modify":
            # A scope noun is not an imperative verb. Restore only a uniquely
            # grounded pathless subject; permission still comes from Discovery.
            intent, targets = modify_semantics(text, action, signals.action)
            operation, workflow = "modify", "bugfix" if intent == "fix" else "feature"
        else:
            intent, operation, workflow = {
                "create": ("write", "create", "feature"), "write_tests": ("write", "create", "test_generation"),
                "explain": ("explain", "read", "analysis"), "inspect": ("explain", "read", "analysis"),
                "run_tests": ("test", "run", "verification"),
            }[kind]
        if kind == "create":
            units = creation_units(text, action, root, single_create_action=single_create_action, separate_steps=separate_steps)
        else:
            units = tuple(TargetUnit(operand, operand.value if operand and (operand.file or not operand.path) else "",
                                       tuple(TaskRequirement(c.value,c.quote,c.turn,operand.value if operand and (operand.file or not operand.path) else "")
                                             for c in action.requirements), None) for operand in targets or (None,))
        for unit in units:
            operand = unit.operand
            name = _file(root, operand) if operand and operand.path else ""
            if mutating and not name:
                # 写入目标未定位时，先安排只读 Discovery，写入范围留待运行时登记。
                if (_EDIT_REFERENCE.search(instruction_words(text))
                        or not _has_action_target(text, signals)):
                    raise ValueError("请说明要修改的功能或期望行为。")
                if kind == "modify" and any(root / path not in sources for path in _extract_paths(text, signals)):
                    raise ValueError("请确认已提及文件中要修改的对象。")
                subject_files = {s.file for s in test_subjects or () if s.file}
                subject = (next(iter(subject_files)) if len(subject_files) == 1 else
                           next(iter(sources)).relative_to(root).as_posix() if not test_subjects and len(sources) == 1 else "")
                tasks.append(IntentTask("explain", "read", target_file=subject, depends_on=(len(tasks) - 1,) if tasks else (),
                                        workflow="discovery"))
            elif mutating:
                if (root / name in read_only or root / name in sources
                        or not AccessScope(root, write=(name,)).permits(root / name, write=True)):
                    raise ValueError("参照文件或受保护文件不能作为写入目标。")
                if kind == "modify" and not (root / name).is_file():
                    raise ValueError("需要修改的文件不存在。")
                if kind == "write_tests" and not is_test_path(root / name, root):
                    raise ValueError("请明确测试文件的路径。")
                writes.add(name)
                if kind in ("modify", "create"):
                    implementation_targets.add(root / name)
            if name:
                reads.add(name)
            symbol = unit.symbol
            # 依赖指向上一个步骤，保留用户要求的执行顺序。
            task = IntentTask(intent, operation, name, symbol,
                              tuple(c.value for c in reading.constraints), (len(tasks) - 1,) if tasks else (), workflow,
                              unit.requirements, test_subjects, creation_scope=unit.scope)
            # An explicit final full test execution is the same required
            # validation that plan_with_verification would append to a test-
            # only delivery. A write-only restriction must not turn that
            # mandatory, non-writing final step into an unauthorized edit.
            # No waiver for intermediate runs, other actions, targeted paths,
            # or a user who explicitly disabled execution.
            final_test_validation = (kind == "run_tests" and action_index == len(actions)-1
                and action.kind.turn == 0 and not targets and not name and "test_generation" in boundary.allowed
                and any(t.mutating for t in tasks) and all(t.workflow == "test_generation" for t in tasks if t.mutating)
                and _FINAL_TEST_RUN.match(instruction_words(action.kind.quote).strip())
                and _acceptance_for(text, "write", root, tests_only=True) == "tests")
            if mutating and not name:
                if workflow not in boundary.allowed:
                    raise ValueError("此操作超出用户允许的范围。")
            elif not final_test_validation:
                boundary.check(task)
            # Merge only adjacent compatible writes with a known identical
            # file. Keep discovery, intermediate verification and explicit
            # separate deliveries as barriers.
            previous = tasks[-1] if tasks else None
            if (not separate_steps and task.mutating and task.target_file and previous
                    and (previous.target_file, previous.workflow, previous.operation, previous.constraints)
                    == (task.target_file, task.workflow, task.operation, task.constraints)
                    and previous.test_subjects == task.test_subjects):
                tasks[-1] = replace(previous,
                                    target_symbol=previous.target_symbol if previous.target_symbol == task.target_symbol else "",
                                    requirements=tuple(dict.fromkeys((*previous.requirements, *task.requirements))))
            else:
                tasks.append(task)
    # 用第一个写入步骤确定 Goal 的主动作。是否补最终验证由验收方式决定。
    main = next((t for t in tasks if t.mutating), None)
    if not main:
        raise ValueError("没有可验证的写入目标。")
    names = tuple(sorted(writes))
    discovery = any(t.workflow == "discovery" for t in tasks)
    acceptance = _acceptance_for(text, main.action, root, tests_only=all(
        t.workflow == "test_generation" for t in tasks if t.mutating))
    risk = classify_risk(main.action, operation=main.operation, cwd=root, workspace=root, scope=names,
                         text=text, has_tests=has_test_infra(root))
    if discovery and risk == "R1":
        risk = "R2"  # The eventual write set is still unknown.
    if discovery:
        # Existing files mentioned in the request may not be overwritten by
        # discovery. Explicit protected/reference operands were recorded above.
        read_only.update(root / name for name in _extract_paths(text, signals)
                         if not Path(name).is_absolute() and ".." not in Path(name).parts and name not in writes
                         and (root / name).is_file())
    spec = GoalSpec(text, main.action, root, operation=main.operation, scope=names, source="web_structured",
                    acceptance=acceptance, risk_tier=risk, plan=plan_with_verification(text, tuple(tasks), acceptance),
                    read_scope=(".",) if discovery else tuple(sorted(reads)), write_scope=names,
                    protected_files=tuple(sorted(p.relative_to(root).as_posix() for p in read_only)) if discovery else (),
                    commit_policy=commit_policy)
    return Goal(spec, reason="bounded_workspace_change", requires_confirmation=requires_confirmation(risk))
