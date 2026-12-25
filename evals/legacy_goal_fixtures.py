"""Deterministic fixtures for the archived resolver evaluation protocol."""
from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from agent.policy import RISK_R0, RISK_R1, RISK_R3, classify_risk, requires_confirmation, threshold_for
from intent.signals import IntentSignals, detect, instruction_text, instruction_words
from intent.taxonomy import DELETE, EXPLAIN, RENAME, TEST, default_operation
from telemetry.decision_log import DecisionRecorder, build_event
from evals.legacy_intent_baseline import classify
from agent.goal_resolver import (
    ACCEPT_EVIDENCE,
    ACCEPT_NONE,
    ACCEPT_REPRO,
    ACCEPT_TESTS,
    Chat,
    Clarify,
    Goal,
    GoalSpec,
    Resolution,
    _CANCEL,
    _CONDITIONAL_WORK,
    _EDIT_LAST_CHANGE,
    _EDIT_REFERENCE,
    _LIST_CHANGES,
    _READ_LAST_CHANGE,
    _acceptance_for,
    _extract_paths,
    _has_code_suffix,
    _has_action_target,
    find_workspace,
    has_test_infra,
)


_PROBLEM_REPORT = re.compile(
    r"有问题|不对劲|不对劲儿|没反应|不工作|不好使|坏了|"
    r"报错|出错|挂了|崩了|失败了|\bbug\b|\bbroken\b|\berror\b",
    re.IGNORECASE,
)



_REQUEST_FOR_ACTION = re.compile(
    r"帮我|帮忙|麻烦|请|把|修|改|加|写|实现|优化|重构|调|弄|处理|定位|排查",
    re.IGNORECASE,
)



_REFERENCE = re.compile(
    r"这个|这段|这里|它|上面|刚才|继续|那个|第[一二三]|this|that|\bit\b",
    re.IGNORECASE,
)



_SHORT_ACTIONS = (
    (("修", "改", "修复", "改掉", "修好", "fix"), "fix"),
    (("加", "写", "实现", "新增", "添加", "补", "create", "add", "implement"), "write"),
    (("解释", "说明", "讲讲", "看看", "为什么", "explain"), "explain"),
)



@dataclass
class PendingClarification:
    """一次已经问出去、还没被回答的澄清。

    只存「回答这个追问所必需的证据」：原输入（通常是一段代码）和它携带
    的信号。不存整段对话历史 —— 历史在 ConversationMemory 里，这里再存
    一份会变成两份真相。
    """

    original_text: str
    signals: IntentSignals
    kind: str = "ambiguous_code"   # ambiguous_code | missing_target | missing_path | reference
    candidates: tuple[str, ...] = ()



@dataclass
class SessionContext:
    """交互会话里跨轮需要保留的最小状态。

    pending 保留正在澄清的请求，直到目标明确、用户取消或换话题。
    discussed_files 只为紧接着的一轮提供候选文件，候选本身不授予写权限。
    """

    pending: PendingClarification | None = None
    discussed_files: tuple[str, ...] = ()
    cwd: Path | None = None
    reviewed_snippet: str = ""
    # Relative to this session's cwd. None means there is no execution record.
    changed_files: tuple[str, ...] | None = None
    changed_files_partial: bool = False

    def remember_clarification(
        self, text: str, signals: IntentSignals, kind: str = "ambiguous_code",
    ) -> None:
        self.pending = PendingClarification(text, signals, kind)

    def clear(self, *, forget_task: bool = False) -> None:
        self.pending = None
        self.discussed_files = ()
        self.reviewed_snippet = ""
        if forget_task:
            self.changed_files = None
            self.changed_files_partial = False



def _short_answer_action(text: str) -> str:
    lowered = (text or "").strip().lower()
    for words, action in _SHORT_ACTIONS:
        if any(word in lowered for word in words):
            return action
    return ""



def _is_clarification_followup(
    text: str,
    signals: IntentSignals,
    kind: str = "ambiguous_code",
) -> bool:
    """这一轮是不是在回答上一条澄清？

    明确的「不」优先于一切 —— 「不用改」里含「改」，不先判取消会被
    当成 fix，然后真的去改文件。
    """
    if _CANCEL.match(text or ""):
        return True
    # 新粘一段代码 = 新话题，不要和上一段混在一起。
    if signals.has_code:
        return False
    if signals.action:
        return True
    if _REFERENCE.search(text or ""):
        return True
    # 用户在回答「用哪个目录/文件」—— 路径本身就是答案。
    if _extract_paths(text or "", signals):
        return True
    # 追问的是「对什么动手」时，答案可能只是一个名词短语
    # （「parse 函数」「登录模块」），既没有动作也没有路径。
    if kind in ("missing_path", "missing_target"):
        return _looks_like_short_answer(text, signals)
    return False



_ACK_ONLY = re.compile(
    r"^\s*(?:好|好的|好吧|嗯|嗯嗯|行|可以|ok|okay|谢谢|多谢|收到|知道了)"
    r"\s*[。.!！]?\s*$",
    re.IGNORECASE,
)



def _looks_like_short_answer(text: str, signals: IntentSignals) -> bool:
    raw = (text or "").strip()
    if not raw or signals.has_question or "\n" in raw:
        return False
    if _ACK_ONLY.match(raw):
        return False
    return len(raw) <= 40



def _merge_pending_signals(
    pending: PendingClarification,
    current: IntentSignals,
    text: str,
) -> IntentSignals:
    """把「上一轮的代码」和「这一轮的动作」合成一份信号。

    只借 has_code / code_kind，不借上一轮的 action：上一轮正是因为
    action 为空才需要澄清，把它带回来等于把未解决的问题又带回来。
    """
    uncertain = current.undetermined and current.confidence is not None
    action = current.action or ("" if uncertain else _short_answer_action(text))
    confidence = current.confidence
    # missing_path 是「动作明确、路径错了」，missing_target 是「有动作、
    # 没对象」。这两种澄清里，动作本身是明确的，用户只补了缺失的那一半
    # （路径 / 对象），所以要从上一轮借回来。ambiguous_code 不能借 ——
    # 那一轮的动作本来就是空的，借也借不到东西。
    if not action and not uncertain and pending.kind in ("missing_path", "missing_target"):
        action = pending.signals.action
        confidence = pending.signals.confidence
    return IntentSignals(
        has_code=pending.signals.has_code,
        code_kind=pending.signals.code_kind,
        action=action,
        operation=(
            current.operation
            or (pending.signals.operation if action == pending.signals.action else "")
            or (default_operation(action) if action else "")
        ),
        has_question=current.has_question,
        matched=list(dict.fromkeys(
            list(pending.signals.matched) + list(current.matched) + ["跨轮澄清"]
        )),
        # 新字段也要合并：否则「代码 + 不用改」在跨轮里会丢掉否定，
        # 把一条明确的只读指令重新变成 goal。
        negated=current.negated if current.mentions else pending.signals.negated,
        hypothetical=current.hypothetical or pending.signals.hypothetical,
        quoted_only=current.quoted_only,
        weak_action=current.weak_action,
        scope_markers=list(dict.fromkeys(
            list(pending.signals.scope_markers) + list(current.scope_markers)
        )),
        positive_clauses=(
            list(current.positive_clauses)
            or list(pending.signals.positive_clauses)
        ),
        mentions=list(current.mentions) or list(pending.signals.mentions),
        confidence=confidence,
        undetermined=False,
    )



def _resolve_workspace(
    tokens: list[str],
    cwd: Path,
) -> tuple[Path, list[str], list[str]]:
    """返回 (workspace, scope, missing)。

    规则：
      - 已存在的路径：以它（目录）或它的父目录（文件）为起点找 .git；
      - 不存在的绝对路径：报 missing，由调用方转 Clarify；
      - 不存在的相对路径：允许（可能就是要新建），工作区留在 cwd；
      - 什么都没提：工作区 = cwd 所在仓库根。
    """
    workspace_start = cwd
    missing: list[str] = []
    chosen = False

    for token in tokens:
        raw = Path(token).expanduser()
        target = raw if raw.is_absolute() else (cwd / raw)
        if target.exists():
            # 相对路径（或落在 cwd 内的绝对路径）只是指出了要改的文件，
            # 工作区仍然是 cwd 所在的项目根。踩过：`pkg/mod.py` 把工作区
            # 缩到了 pkg/，结果 pytest.ini 和 git 都在上一层，验证直接失效。
            try:
                target.relative_to(cwd)
                workspace_start = cwd
            except ValueError:
                workspace_start = target if target.is_dir() else target.parent
            chosen = True
            break
        if raw.is_absolute():
            missing.append(token)

    if not chosen:
        workspace_start = cwd
    return find_workspace(workspace_start), tokens, missing



def _clarify_question(signals: IntentSignals) -> str:
    if signals.has_code and not signals.action:
        return (
            "这段代码你想让我做什么？① 修 bug ② 加/改功能 ③ 只解释。"
            "直接说一句就行 —— 在你回答前我不会改动任何文件。"
        )
    return (
        "你想让我改代码，还是只解释？如果要改，请说明目标"
        "（哪个文件 / 期望的行为 / 怎么算修好）。"
    )



def _below_threshold(action: str, signals: IntentSignals) -> bool:
    """模型自报置信度是否低于该动作的成本阈值。

    确定性规则 confidence=None —— 规则判出来的东西不该被这个门槛拦住。
    """
    threshold = threshold_for(action)
    if threshold is None or signals.confidence is None:
        return False
    return signals.confidence < threshold



def _build_goal(
    *,
    objective: str,
    action: str,
    workspace: Path,
    scope: list[str],
    session: SessionContext | None,
    source: str,
    reason: str,
    signals: IntentSignals,
    text: str,
    cwd_path: Path,
    confirmed_symbol: str = "",
) -> Goal | Clarify:
    """统一构造 goal：风险等级和确认要求只在这一处算，避免两条路径分叉。"""
    operation = signals.operation or default_operation(action)
    from agent.contracts import plan_with_verification, requested_tasks
    tasks = requested_tasks(text, action, operation, tuple(scope))
    if confirmed_symbol:
        tasks = tuple(replace(t, target_symbol=confirmed_symbol) if t.workflow in ("bugfix", "feature") else t
                      for t in tasks)
    main = next((t for t in tasks if t.workflow in ("feature", "bugfix")), tasks[0])
    action, operation = main.action, main.operation
    if (operation == "complete" and len(scope) == 1 and Path(scope[0]).suffix.lower() == ".py"
            and not (cwd_path / scope[0]).is_file()):
        if session is not None:
            session.remember_clarification(text, signals, kind="missing_path")
        return Clarify(f"要补全的文件 {scope[0]} 不存在，请给出已有文件的路径。", reason="missing_path")
    acceptance = _acceptance_for(text, action, workspace, tests_only=main.workflow == "test_generation")
    risk = classify_risk(
        action,
        operation=operation,
        cwd=cwd_path,
        workspace=workspace,
        scope=scope,
        text=text,
        has_tests=has_test_infra(workspace),
    )
    plan = plan_with_verification(text, tasks, acceptance)
    test_generation = any(t.workflow == "test_generation" for t in plan.tasks)
    writes = list(scope) if scope else ["."]
    # Scope paths are relative to the CLI cwd; contracts are relative to workspace.
    writes = [str((cwd_path / p).resolve()) if not Path(p).is_absolute() else p for p in writes]
    if test_generation:
        writes.extend(["tests", "test"])
        writes.extend(f"test_{Path(p).stem}.py" for p in scope if Path(p).suffix == ".py")
    writes.append("_scratch")
    return Goal(
        spec=GoalSpec(
            objective=objective,
            action=action,
            workspace_root=workspace,
            operation=operation,
            scope=tuple(scope),
            acceptance=acceptance,
            source=source,
            risk_tier=risk,
            plan=plan,
            write_scope=tuple(dict.fromkeys(writes)),
        ),
        reason=reason,
        confidence=signals.confidence,
        requires_confirmation=requires_confirmation(risk),
    )



def resolve_goal(
    text: str,
    *,
    cwd: str | Path | None = None,
    cascade_result: Any | None = None,
    force: bool = False,
    source: str = "intent",
    session: SessionContext | None = None,
    recorder: DecisionRecorder | None = None,
    transport: str = "unknown",
    session_id: str = "",
    decision_id: str = "",
) -> Resolution:
    """把一条用户输入解析成 Chat / Clarify / Goal。

    Args:
        text: 原始用户输入。
        cwd: 当前工作目录（交互模式下是用户启动 agent 的目录）。
        cascade_result: 已经跑过意图级联时直接传入，避免重复调用快模型。
        force: ``/goal`` 显式启动。跳过「该不该开 goal」的判断，
            只做 workspace / acceptance 解析。
        source: 记录 spec 的来源（intent / slash / eval）。
        session: 交互会话的跨轮状态。传了它，Clarify 之后的下一条
            短回答才能和上一轮的代码拼起来；评测/单轮调用传 None。
        recorder: 决策日志接收器。None 表示不记录。
        transport: 输入通道（cli / web / eval），用于日志归因。
        session_id: 会话标识，用于把多轮决策串起来。
        decision_id: 调用方预生成的 id（web 需要回显给前端）。

    **绝不抛异常**：解析层坏掉最坏退化成 Chat，而不是让用户发不出消息。
    写日志同样不能影响对话 —— recorder 抛出的异常在这里吞掉。
    """
    started = time.perf_counter()
    error = ""
    cascade = cascade_result
    if cascade is None:
        try:
            cascade = classify(text)
        except Exception as exc:                        # noqa: BLE001
            error = f"classify:{type(exc).__name__}: {exc}"
            cascade = None

    try:
        resolution = _resolve(
            text, cwd=cwd, cascade_result=cascade, force=force,
            source=source, session=session,
        )
    except Exception as exc:                            # noqa: BLE001
        error = f"resolve:{type(exc).__name__}: {exc}"
        resolution = Chat(reason="resolver_error")

    if not decision_id:
        decision_id = uuid.uuid4().hex[:16]
    resolution = replace(resolution, decision_id=decision_id)

    latency_ms = (time.perf_counter() - started) * 1000.0
    if recorder is not None:
        try:
            recorder.record(build_event(
                text,
                cascade,
                resolution,
                cwd=cwd if cwd is not None else Path.cwd(),
                transport=transport,
                session_id=session_id,
                decision_id=decision_id,
                latency_ms=latency_ms,
                error=error,
            ))
        except Exception:                               # noqa: BLE001
            # 日志坏了不能连累对话。
            pass
    return resolution



def _vague_target_question() -> str:
    return (
        "我知道你想改，但还不确定对什么动手。"
        "给我一个目标就行：文件/函数名，或者期望的行为"
        "（例如「pkg/mod.py 里的 parse 函数」）。"
    )



def _ask_reference(text: str, signals: IntentSignals, candidates: tuple[str, ...] | list[str],
                   session: SessionContext | None) -> Clarify:
    candidates = tuple(dict.fromkeys(candidates))
    if session is not None:
        session.pending = PendingClarification(text, signals, "reference", candidates)
    question = "你希望修改哪个文件？请给出文件路径，也可以注明其中的函数。"
    if candidates:
        question += " 已提到的文件有 " + "、".join(candidates) + "。"
    return Clarify(question, reason="vague_target")



def _reference_reply(pending: PendingClarification, text: str, signals: IntentSignals,
                     cwd: Path, session: SessionContext) -> Resolution | None:
    reply = re.sub(r"^(?:我指的是|指的是|就是|是|选|用)\s*", "", text).strip().rstrip("。！!")
    symbol = re.search(r"\s*(?:里(?:面)?|中)?的\s*`?([A-Za-z_]\w*)`?\s*(?:函数|方法)$", reply)
    filename = reply[:symbol.start()].strip() if symbol else reply
    selected_name = filename.strip("`'\"“” ")
    paths = [selected_name] if selected_name in pending.candidates else _extract_paths(filename, signals)
    if len(paths) == 1 and filename.strip("`'\"“” ") == paths[0]:
        selected = paths[0]
        if not (cwd / selected).is_file():
            return Clarify(f"找不到目标文件 {selected}，请给出已有文件的路径。", reason="missing_path")
        # Only the confirmed path enters the scope. Keep the comparison in the objective.
        workspace, scope, _ = _resolve_workspace([selected], cwd)
        session.clear()
        objective = pending.original_text + "\n\n用户指定的修改目标：" + reply
        return _build_goal(objective=objective, action=pending.signals.action, session=session,
                           source="clarify_followup", reason="resolved_reference", signals=pending.signals,
                           text=objective, workspace=workspace, scope=scope, cwd_path=cwd,
                           confirmed_symbol=symbol[1] if symbol else "")
    if not signals.action and (paths or _REFERENCE.fullmatch(reply) or _ACK_ONLY.match(text)):
        return _ask_reference(pending.original_text, pending.signals, pending.candidates, session)
    return None



def _resolve_followup(
    pending: PendingClarification,
    current: IntentSignals,
    text: str,
    cwd_path: Path,
    session: SessionContext,
    *,
    source: str = "clarify_followup",
) -> Resolution:
    """用户回答了上一条澄清：把上一轮的内容和这一轮的动作合成一个决定。"""
    merged = _merge_pending_signals(pending, current, text)
    # objective 必须自带上一轮的代码：goal 循环只把 objective 写进
    # goal_message，聊天历史里的代码虽然也在，但显式带上更不容易丢。
    combined = pending.original_text + "\n\nUser follow-up: " + text

    # 用户回答「不用改」—— 这是明确的只读指令，不是没回答。
    if merged.negated:
        session.clear()
        return Chat(
            reason="negated",
            hint=merged.hint(),
            confidence=merged.confidence,
        )

    if merged.operation in (RENAME, DELETE):
        session.clear()
        return Chat(
            reason="unsupported_operation",
            hint=(
                "[系统检测] 这是结构性代码操作（重命名/删除）。"
                "当前版本不自动执行：需要先做引用分析、确认动态调用，"
                "并保证可回滚。可以给出修改计划，但不要直接改文件。"
            ),
            operation=merged.operation,
            risk_tier=RISK_R3,
        )

    if merged.action == "explain":
        session.clear()
        return Chat(reason="clarify_explained", hint=merged.hint())

    if merged.action == TEST:
        session.clear()
        return Chat(
            reason="test_request",
            hint=merged.hint(),
            operation=merged.operation,
        )

    if not merged.action:
        if pending.kind == "missing_target" and _has_action_target(text, current):
            session.remember_clarification(combined, merged, kind="missing_target")
        # 还是没说做什么 —— 保留 pending，再问一次。用户可能只是
        # 补充了一句「这个文件」，但动作仍然缺失。
        return Clarify(
            "我知道了上下文，但还是不清楚你要我做什么："
            "修 bug、加/改功能，还是只解释？",
            reason="clarify_no_action",
        )

    if _below_threshold(merged.action, merged):
        # 不丢上下文：把这一轮补的信息并进 pending，用户再说一句就能接上。
        session.remember_clarification(combined, merged, kind="missing_target")
        return Clarify(
            "我理解为要改代码，但把握不足，先确认一下："
            "具体改哪个文件/函数，期望变成什么样？",
            reason="low_confidence",
            confidence=merged.confidence,
        )

    # missing_path / missing_target 的追问里，用户这一轮给的内容就是修正答案。
    # 如果还把上一轮那个不存在的路径一起丢进解析器，它永远 missing，
    # 用户改多少次都过不去。所以这一轮有路径就只信这一轮。
    follow_tokens = _extract_paths(text, current)
    if (pending.kind == "missing_target" and not _has_action_target(pending.original_text, pending.signals)
            and not _has_action_target(text, current)):
        return Clarify(_vague_target_question(), reason="vague_target")
    if pending.kind in ("missing_path", "missing_target") and follow_tokens:
        tokens = follow_tokens
    else:
        tokens = _extract_paths(combined, merged)
    workspace, scope, missing = _resolve_workspace(tokens, cwd_path)
    if missing:
        session.remember_clarification(combined, merged, kind="missing_path")
        return Clarify(
            f"找不到路径：{'、'.join(missing)}（当前目录 {cwd_path}）。"
            "确认一下路径，或告诉我应该用哪个目录。",
            reason="missing_path",
        )
    session.clear()
    return _build_goal(
        objective=combined,
        action=merged.action,
        workspace=workspace,
        scope=scope,
        session=session,
        source=source,
        reason=f"{source}:{merged.action}",
        signals=merged,
        text=combined,
        cwd_path=cwd_path,
    )



def _resolve(
    text: str,
    *,
    cwd: str | Path | None,
    cascade_result: Any | None,
    force: bool,
    source: str,
    session: SessionContext | None,
) -> Resolution:
    text = (text or "").strip()
    cwd_path = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()

    previous_files = ()
    if session is not None:
        if session.cwd is not None and session.cwd != cwd_path:
            session.clear(forget_task=True)
        elif force:
            session.clear()
        session.cwd = cwd_path
        previous_files, session.discussed_files = session.discussed_files, ()

    if not text:
        return Clarify("你想让我做什么？", reason="empty")

    signals = (
        cascade_result.signals
        if cascade_result is not None
        else classify(text).signals
    )
    if not isinstance(signals, IntentSignals):
        signals = detect(text)

    if session is not None and (_LIST_CHANGES.fullmatch(text) or _READ_LAST_CHANGE.fullmatch(text)):
        session.clear()
        names = session.changed_files
        if names is None:
            answer = "当前会话还没有已执行任务的文件变更记录。"
        elif names:
            answer = "上一任务确认变更的文件：" + "、".join(names) + "。"
        else:
            answer = "上一任务没有记录到保留的文件变更。"
        if session.changed_files_partial:
            answer += "部分操作缺少逐文件证据，清单可能不完整。"
        if _READ_LAST_CHANGE.fullmatch(text) and names:
            return Chat(reason="inspect_last_changes", operation="read", hint=answer)
        return Chat(reason="last_task_changes", operation="read", hint=answer)

    if (session is not None and _EDIT_LAST_CHANGE.fullmatch(text) and not signals.negated
            and signals.operation not in (RENAME, DELETE) and not _CONDITIONAL_WORK.search(instruction_words(text))):
        files = session.changed_files or ()
        if len(files) != 1 or session.changed_files_partial:
            return _ask_reference(text, replace(signals, action=signals.action or "fix"), files, session)
        name, = files
        target = cwd_path / name
        if not target.is_file() or target.absolute() != target.resolve():
            return _ask_reference(text, replace(signals, action=signals.action or "fix"), (), session)
        workspace, scope, _ = _resolve_workspace([name], cwd_path)
        session.clear()
        return _build_goal(objective=text + "\n目标文件：" + name, text=text, action=signals.action or "fix",
                           workspace=workspace, scope=scope, session=session, source=source,
                           reason="last_changed_file", signals=signals, cwd_path=cwd_path)

    if not force and signals.code_only:
        if session is not None:
            session.clear()
            session.reviewed_snippet = text
        return Chat(reason="snippet_review", operation="read", hint=signals.hint())

    if not signals.code_only and _CONDITIONAL_WORK.search(instruction_words(text)):
        if session is not None:
            session.clear()
        return Clarify("这项任务取决于测试结果。请指定本轮先做的操作，例如“先运行现有测试”。",
                       reason="conditional_workflow")

    if session is not None and session.reviewed_snippet:
        snippet, session.reviewed_snippet = session.reviewed_snippet, ""
        # A suggestion made in chat can be accepted in chat. A new unrelated
        # request still goes through ordinary routing.
        if not force and not signals.has_code and not signals.negated and not _CANCEL.match(text):
            followup = bool(_EDIT_REFERENCE.search(text) or re.fullmatch(
                r"(?:请|帮我|麻烦)?(?:修一下|改一下|修好|改好|解释一下|加个\S{1,12}|改成\S{1,20})[。！!]?", text))
            files = _extract_paths(text, signals)
            if len(files) == 1 and signals.action in ("fix", "write"):
                path = re.escape(files[0])
                if re.fullmatch(rf"(?:请|帮我)?(?:用\s*`?{path}`?\s*(?:修|改)一下|把(?:它|这段代码)(?:改|写|保存|放)(?:到|进|入)\s*`?{path}`?)[。！!]?", text):
                    return _resolve_followup(PendingClarification(snippet, detect(snippet)), signals, text,
                                             cwd_path, session, source="snippet_followup")
            if not files and (followup or _ACK_ONLY.fullmatch(text)):
                session.reviewed_snippet = snippet
                return Chat(reason="snippet_followup", operation="read",
                            hint="本轮结合对话中的代码片段和刚才的回复作答。若用户接受了修改建议，就在聊天中给出改好的代码；礼貌回应无需展开。")

    # ---- 跨轮澄清：这一轮是不是在回答上一轮的追问？ ----
    # `/goal` 是显式新任务，不继承旧的澄清上下文。
    pending = session.pending if session is not None and not force else None
    reference = _EDIT_REFERENCE.search(instruction_words(text))
    if pending and pending.kind == "reference":
        if not signals.negated and not _CANCEL.match(text):
            reply = _reference_reply(pending, text, signals, cwd_path, session)
            if reply is not None:
                return reply
            previous_files = pending.candidates if reference else ()
        if not _CANCEL.match(text):
            session.clear()
            pending = None
    if reference and signals.action in ("fix", "write") and not signals.negated and signals.operation not in (RENAME, DELETE):
        paths = _extract_paths(text, signals)
        prefix = instruction_text(text)[:reference.start()]
        preceding = _extract_paths(prefix, signals)
        subject = (len(paths) == 1 and preceding == paths and (cwd_path / paths[0]).is_file()
                   and not re.search(r"参[照考]|对照|模仿|相比|按照", prefix))
        snippet = signals.has_code or (pending and pending.kind == "ambiguous_code" and pending.signals.has_code)
        if not subject and not (snippet and not paths):
            if _below_threshold(signals.action, signals):
                if session is not None:
                    session.clear()
                return Clarify("请明确要做的修改及其目标文件。", reason="low_confidence", confidence=signals.confidence)
            return _ask_reference(text, signals, preceding or previous_files, session)
    if pending is not None and session is not None:
        if _CANCEL.match(text):
            session.clear()
            return Chat(reason="clarify_cancelled")
        if _is_clarification_followup(text, signals, pending.kind):
            return _resolve_followup(pending, signals, text, cwd_path, session)
        # 不是回答澄清，而是新话题 → 清掉，避免旧代码劫持新问题。
        session.clear()

    action = signals.action
    # 明确的否定指令（「别改任何文件」）是一个完整的只读决定，
    # 不是「判不出来」。/goal 是显式授权，不在这里拦。
    if not force and signals.negated:
        return Chat(
            reason="negated",
            hint=signals.hint(),
            confidence=signals.confidence,
        )

    # 结构性操作：识别出来，但 v1 不自动执行。即使 /goal 显式授权也不执行，
    # 因为当前没有引用分析和可靠回滚 —— 直接文本替换 rename/delete 太危险。
    if signals.operation in (RENAME, DELETE):
        return Chat(
            reason="unsupported_operation",
            hint=(
                "[系统检测] 这是结构性代码操作（重命名/删除）。"
                "当前版本不自动执行：需要先做引用分析、确认动态调用，"
                "并保证可回滚。可以给出修改计划，但不要直接改文件。"
            ),
            operation=signals.operation,
            risk_tier=RISK_R3,
        )

    if not force:
        # 解释类：即使带代码也留在对话里。它不需要 workspace，也不该被
        # 验证闸门逼着跑测试。
        if action == EXPLAIN:
            if session is not None:
                session.discussed_files = tuple(_extract_paths(text, signals))
            return Chat(reason="explain", hint=signals.hint(),
                        operation=signals.operation)

        # 只跑测试：不改源码，留在只读对话里，由主模型调用 run_tests。
        # 如果用户同时要求「修到通过」，动作会在 fix 优先的规则里判成
        # fix，走 Goal，不会落到这里。
        if action == TEST:
            return Chat(
                reason="test_request",
                hint=signals.hint(),
                operation=signals.operation,
            )

        # 模型自报置信度低于该动作的阈值 —— 不自动开 goal，先问清楚。
        # 规则层 confidence=None，不受这条影响。
        if action in ("fix", "write") and _below_threshold(action, signals):
            if session is not None:
                session.remember_clarification(
                    text, signals, kind="missing_target",
                )
            return Clarify(
                "我理解为要改代码，但把握不足，先确认一下："
                "具体改哪个文件/函数，期望变成什么样？",
                reason="low_confidence",
                confidence=signals.confidence,
            )

        # 有动作、但没有任何可定位的对象：先问。典型是「再优化一下」
        # 「把那个改掉」—— 单独看这句话，agent 只能靠猜在仓库里翻。
        # 带代码的输入不走这条：代码本身就是对象。
        if action in ("fix", "write") and not signals.has_code:
            # 只在「报告现象」，没有请对方动手 —— 这是对话，不是任务。
            # 例：「这里有问题」不是「帮我修好这里」。
            if _PROBLEM_REPORT.search(text) and not _REQUEST_FOR_ACTION.search(text):
                return Chat(
                    reason="problem_report",
                    hint=(
                        "[系统检测] 用户在描述问题，没有明确要求修改。"
                        "先做只读分析；若确实需要改代码，先问一句。"
                    ),
                )
            if not _has_action_target(text, signals):
                # 这次追问缺的是「对象」，不是动作。记下来，下一轮
                # 「pkg/mod.py」/「parse 函数」才能和这个动作拼起来。
                if session is not None:
                    session.remember_clarification(text, signals, kind="missing_target")
                return Clarify(_vague_target_question(), reason="vague_target")

        # 判不出动作 + 有代码 = 信息缺失。规则层的 ambiguous 和级联的
        # undetermined 都归到这里 —— 对下游来说处理方式相同：先问。
        if signals.needs_clarification:
            if session is not None:
                session.remember_clarification(text, signals)
            return Clarify(_clarify_question(signals),
                           reason="ambiguous_code")

        # 没有动作词、也没有代码：普通聊天。注意这里**不能**直接当成
        # Goal —— 一句「你好」不该开任务；用户真想改代码，用 /goal。
        if not action:
            instruction = instruction_text(text, signals)
            if (_REFERENCE.search(instruction) and re.search(r"处理|调整|完善|弄", instruction)
                    and not _has_action_target(text, signals)):
                if session is not None:
                    session.remember_clarification(text, signals, kind="missing_target")
                return Clarify("你指的是哪个对象，希望我做什么？", reason="vague_target")
            return Chat(reason="no_action", hint=signals.hint())

    if force and not action:
        # /goal 是显式授权：老行为就是把任意文本当任务跑完。
        action = "write"
        signals.operation = default_operation(action)

    tokens = _extract_paths(text, signals)
    workspace, scope, missing = _resolve_workspace(tokens, cwd_path)
    if missing:
        if session is not None:
            session.remember_clarification(text, signals, kind="missing_path")
        return Clarify(
            f"找不到路径：{'、'.join(missing)}（当前目录 {cwd_path}）。"
            "确认一下路径，或告诉我应该用哪个目录。",
            reason="missing_path",
        )

    if session is not None:
        session.clear()
    return _build_goal(
        objective=text,
        action=action,
        workspace=workspace,
        scope=scope,
        session=session,
        source=source,
        reason=f"action={action}",
        signals=signals,
        text=text,
        cwd_path=cwd_path,
    )

