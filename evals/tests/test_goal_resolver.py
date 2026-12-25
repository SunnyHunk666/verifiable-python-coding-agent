"""GoalResolver / GoalSpec 的单元测试。

覆盖三件事：
  1. 三种决定（Chat / Clarify / Goal）的边界 —— 尤其是「裸代码」和
     「带代码但只说解释」这两种最容易被误判成 Goal 的输入；
  2. GoalSpec 的 workspace / acceptance 解析；
  3. spec 的验收口径确实接到了 goal_message 和 goal_complete 闸门上 ——
     「解析出来了但运行时没用」是这类接线最典型的静默失败。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from evals.legacy_goal_fixtures import (
    ACCEPT_EVIDENCE,
    ACCEPT_NONE,
    ACCEPT_TESTS,
    Chat,
    Clarify,
    Goal,
    GoalSpec,
    SessionContext,
    resolve_goal,
)
from intent.signals import detect


def _resolve(text: str, **kwargs):
    """绕过快模型：只跑确定性信号，测试不依赖网络/JEV key。"""
    return resolve_goal(
        text,
        cascade_result=SimpleNamespace(signals=detect(text)),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 三种决定
# ---------------------------------------------------------------------------


def test_plain_chat_stays_chat():
    result = _resolve("你好，今天怎么样")
    assert isinstance(result, Chat)


def test_explain_with_code_stays_chat():
    result = _resolve("解释一下这段代码：\n```python\nx = 1\nprint(x)\n```")
    assert isinstance(result, Chat)
    assert result.reason == "explain"


def test_unresolved_reference_retains_target_across_followups(tmp_path):
    (tmp_path / "worker.py").touch()
    session = SessionContext()
    def turn(text):
        return _resolve(text, cwd=tmp_path, session=session)
    assert isinstance(turn("这个也处理一下。"), Clarify)
    assert isinstance(turn("worker.py"), Clarify)
    goal = turn("修复一下")
    assert isinstance(goal, Goal)
    assert "worker.py" in goal.spec.scope


def test_second_unresolved_reference_still_needs_a_target(tmp_path):
    session = SessionContext()
    for text in ("把刚才那个也改了吧", "改那个"):
        assert isinstance(_resolve(text, cwd=tmp_path, session=session), Clarify)


def test_reference_candidates_expire_and_are_local_to_the_conversation(tmp_path):
    (tmp_path / "parser.py").touch()
    session = SessionContext()
    def turn(text, cwd=tmp_path):
        return _resolve(text, cwd=cwd, session=session)
    assert isinstance(turn("解释一下 parser.py 的逻辑"), Chat)
    question = turn("把它弄好")
    assert isinstance(question, Clarify) and "parser.py" in question.question
    for reply in ("它", "好的", "missing.py"):
        assert isinstance(turn(reply), Clarify)
    chosen = turn("我指的是parser.py 里的 parse 函数")
    assert chosen.spec.scope == ("parser.py",) and "弄好" in chosen.spec.objective
    assert chosen.spec.plan.tasks[0].target_symbol == "parse"
    turn("解释一下 parser.py")
    turn("你好")
    assert "parser.py" not in turn("修一下它").question
    assert isinstance(turn("算了"), Chat) and session.pending is None
    turn("解释一下 parser.py")
    subdir = tmp_path / "another"
    subdir.mkdir()
    assert "parser.py" not in turn("修一下它", subdir).question


def test_edit_reference_distinguishes_current_subject_from_comparison(tmp_path):
    for name in ("one.py", "two.py"):
        (tmp_path / name).touch()
    session = SessionContext()
    def turn(text):
        return _resolve(text, cwd=tmp_path, session=session)
    assert turn("one.py 有报错，把它修好").spec.scope == ("one.py",)
    assert isinstance(turn("把它改成和 two.py 一样"), Clarify)
    assert turn("one.py").spec.scope == ("one.py",)
    question = turn("one.py 和 two.py 都在报错，把它修好")
    assert isinstance(question, Clarify) and all(p in question.question for p in ("one.py", "two.py"))
    assert isinstance(turn("改它的返回值"), Clarify)
    assert turn("two.py").spec.scope == ("two.py",)


def test_colloquial_requests_do_not_authorize_unrelated_writes(tmp_path):
    from evals.dev_acceptance.repository_intent import resolve_request
    (tmp_path / "worker.py").touch()
    spec = resolve_request("按 PEP8 格式化一下 worker.py", tmp_path)[0].spec
    assert (spec.action, spec.operation, spec.scope) == ("write", "modify", ("worker.py",))
    for text in ("帮我把自行车弄好", "把心情弄好", "解释一下为什么要把它弄好", "别把它弄好"):
        assert not isinstance(resolve_request(text, tmp_path)[0], Goal)


def test_bare_code_without_instruction_uses_readonly_chat():
    result = _resolve("```python\nx = 1\nprint(x)\n```")
    assert isinstance(result, Chat)
    assert (result.reason, result.operation) == ("snippet_review", "read")


def test_code_plus_fix_is_a_goal(tmp_path):
    result = _resolve(
        "修一下这个 bug：\n```python\nprint(1 / 0)\n```",
        cwd=tmp_path,
    )
    assert isinstance(result, Goal)
    assert result.spec.action == "fix"


def test_write_request_without_code_is_a_goal(tmp_path):
    result = _resolve("帮我写一个计算阶乘的函数", cwd=tmp_path)
    assert isinstance(result, Goal)
    assert result.spec.action == "write"


@pytest.mark.parametrize("text", [
    "再优化一下",
    "这个也改掉",
    "改成异步的",
    "把那个改一下",
    "优化一下",
])
def test_action_without_target_asks_first(text, tmp_path):
    """有动作词、没有对象 —— 开 goal 只能靠猜。

    这组是决策评测里唯一一类「误开」：`unnecessary_goal_rate` 的全部
    来源。判据不是「有没有动词」，而是「除了动词还剩不剩可定位的内容」。
    """
    result = _resolve(text, cwd=tmp_path)

    assert isinstance(result, Clarify)
    assert result.reason == "vague_target"


@pytest.mark.parametrize("text", [
    "修一下 bug",
    "修一下 pkg/mod.py 里的除零错误",
    "给 Config 加一个 timeout 字段",
])
def test_action_with_target_is_a_goal(text, tmp_path):
    result = _resolve(text, cwd=tmp_path)

    assert isinstance(result, Goal), f"有对象就不该再问：{text}"


def test_code_counts_as_the_target(tmp_path):
    """带代码时，代码本身就是对象，即使话里没有其它目标。"""
    result = _resolve("```python\nprint(1 / 0)\n```\n再优化一下", cwd=tmp_path)
    assert isinstance(result, Goal)


# ---------------------------------------------------------------------------
# GoalSpec：workspace / scope / acceptance
# ---------------------------------------------------------------------------


def test_explicit_path_and_test_infra(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    target = tmp_path / "pkg"
    target.mkdir()
    (target / "mod.py").write_text("x = 1\n", encoding="utf-8")

    result = _resolve("修一下 pkg/mod.py 的 bug", cwd=tmp_path)

    assert isinstance(result, Goal)
    assert result.spec.workspace_root == tmp_path.resolve()
    assert "pkg/mod.py" in result.spec.scope
    assert result.spec.acceptance == ACCEPT_TESTS
    assert str(tmp_path.resolve()) in result.spec.proposal()


def test_no_test_infra_falls_back_to_evidence(tmp_path):
    result = _resolve("帮我写个函数", cwd=tmp_path)
    assert isinstance(result, Goal)
    assert result.spec.acceptance == ACCEPT_EVIDENCE


def test_explicit_no_test_wins(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    result = _resolve("帮我写个函数，不用测试", cwd=tmp_path)
    assert isinstance(result, Goal)
    assert result.spec.acceptance == ACCEPT_NONE


def test_workspace_found_by_walking_up_to_git(tmp_path):
    (tmp_path / ".git").mkdir()
    nested = tmp_path / "src" / "pkg"
    nested.mkdir(parents=True)

    result = _resolve("修一下 bug", cwd=nested)

    assert isinstance(result, Goal)
    assert result.spec.workspace_root == tmp_path.resolve()


def test_missing_absolute_path_asks_instead_of_guessing(tmp_path):
    result = _resolve(f"修一下 {tmp_path / 'nope' / 'x.py'} 的 bug", cwd=tmp_path)
    assert isinstance(result, Clarify)
    assert result.reason == "missing_path"


def test_force_starts_goal_even_without_action_word(tmp_path):
    """/goal 是显式授权；老行为（任意文本当任务）必须保留。"""
    result = _resolve("整理一下项目结构", cwd=tmp_path, force=True, source="slash")
    assert isinstance(result, Goal)
    assert result.spec.source == "slash"
    assert result.spec.action == "write"


def test_force_explain_has_no_test_acceptance(tmp_path):
    result = _resolve(
        "解释一下这个项目",
        cwd=tmp_path,
        force=True,
        source="slash",
    )
    assert isinstance(result, Goal)
    assert result.spec.acceptance == ACCEPT_NONE


# ---------------------------------------------------------------------------
# spec 接线：提示词与闸门必须真的用上
# ---------------------------------------------------------------------------


def _goal_state(text: str, acceptance: str) -> object:
    from agent.create_agent import GoalState

    goal = GoalState()
    goal.reset(
        text,
        GoalSpec(
            objective=text,
            action="fix",
            workspace_root=Path.cwd(),
            acceptance=acceptance,
            source="intent",
        ),
    )
    return goal


def test_goal_message_includes_acceptance_and_workspace():
    from agent.create_agent import goal_message

    goal = _goal_state("修 bug", ACCEPT_TESTS)
    content = goal_message(goal)["content"]

    assert "Acceptance:" in content
    assert "run the project's tests" in content
    assert str(Path.cwd()) in content


def test_acceptance_none_skips_verification_gate():
    from agent.create_agent import make_goal_complete_tool
    from tools.verification.run_tests import VerifyLedger

    ledger = VerifyLedger()
    ledger.note_mutation("edit", {"path": "a.py"})
    goal = _goal_state("改一下 a.py，不用测试", ACCEPT_NONE)

    tool = make_goal_complete_tool(goal, None, ledger)
    result = str(tool.execute())

    assert "Goal complete" in result
    assert goal.outcome == "done"
    assert not ledger.nudged


def test_acceptance_tests_still_rejects_once_when_dirty():
    from agent.create_agent import GATE_REJECTION_MARKER, make_goal_complete_tool
    from tools.verification.run_tests import VerifyLedger

    ledger = VerifyLedger()
    ledger.note_mutation("edit", {"path": "a.py"})
    goal = _goal_state("改一下 a.py", ACCEPT_TESTS)

    tool = make_goal_complete_tool(goal, None, ledger)
    result = str(tool.execute())

    assert GATE_REJECTION_MARKER in result
    assert goal.active, "拦一次时不能把 goal 关掉"
    assert ledger.nudged


def test_no_spec_keeps_legacy_tests_behavior():
    """评测和旧 /goal 路径没有 spec —— 行为必须与引入 spec 之前一致。"""
    from agent.create_agent import make_goal_complete_tool
    from tools.verification.run_tests import VerifyLedger

    ledger = VerifyLedger()
    ledger.note_mutation("edit", {"path": "a.py"})
    goal = _goal_state("改一下 a.py", ACCEPT_TESTS)
    goal.spec = None

    tool = make_goal_complete_tool(goal, None, ledger)
    result = str(tool.execute())

    assert "你还不能收工" in result


# ---------------------------------------------------------------------------
# 跨轮澄清：Clarify 之后，短回答必须能和上一轮的代码拼起来
# ---------------------------------------------------------------------------

_CODE = "```python\nprint(1 / 0)\n```"


def test_explicit_file_followup_uses_original_code(tmp_path):
    session = SessionContext()
    (tmp_path / "mod.py").touch()
    first = _resolve(_CODE, cwd=tmp_path, session=session)
    assert isinstance(first, Chat)
    assert session.pending is None

    second = _resolve("用 mod.py 修一下", cwd=tmp_path, session=session)

    assert isinstance(second, Goal)
    assert second.spec.action == "fix"
    assert second.spec.source == "snippet_followup"
    assert second.spec.scope == ("mod.py",)
    assert "print(1 / 0)" in second.spec.objective
    assert session.pending is None


@pytest.mark.parametrize("reply", ["加个缓存", "修一下", "好的"])
def test_snippet_modification_without_workspace_target_stays_in_chat(tmp_path, reply):
    session = SessionContext()
    _resolve(_CODE, cwd=tmp_path, session=session)

    result = _resolve(reply, cwd=tmp_path, session=session)
    assert isinstance(result, Chat) and result.reason == "snippet_followup"
    assert "聊天中" in result.hint


def test_clarify_then_explain_is_chat(tmp_path):
    session = SessionContext()
    _resolve(_CODE, cwd=tmp_path, session=session)

    result = _resolve("解释一下", cwd=tmp_path, session=session)

    assert isinstance(result, Chat)
    assert result.reason == "snippet_followup"
    assert session.pending is None


def test_clarify_then_unrelated_question_clears_pending(tmp_path):
    session = SessionContext()
    _resolve(_CODE, cwd=tmp_path, session=session)

    result = _resolve("今天天气怎么样", cwd=tmp_path, session=session)

    assert isinstance(result, Chat)
    assert not session.reviewed_snippet


def test_clarify_then_cancel_clears_pending(tmp_path):
    session = SessionContext()
    _resolve(_CODE, cwd=tmp_path, session=session)

    result = _resolve("算了", cwd=tmp_path, session=session)

    assert isinstance(result, Chat)
    assert not session.reviewed_snippet
    assert session.pending is None


def test_clarify_then_new_code_replaces_pending(tmp_path):
    session = SessionContext()
    _resolve(_CODE, cwd=tmp_path, session=session)

    result = _resolve("```python\nprint(2)\n```", cwd=tmp_path, session=session)

    assert isinstance(result, Chat) and result.reason == "snippet_review"
    assert session.pending is None
    assert "print(2)" in session.reviewed_snippet


@pytest.mark.parametrize(("lines", "expected"), [
    (["```python", "x = 1", "", "print(x)", "```"], "```python\nx = 1\n\nprint(x)\n```"),
    (["def f():", "    return 1", ""], "def f():\n    return 1"),
    (["你好"], "你好"),
    (["/paste", "请解释", "    x = 1", "", "print(x)", "/end"], "请解释\n    x = 1\n\nprint(x)"),
])
def test_cli_preserves_snippet_as_one_turn(monkeypatch, lines, expected):
    monkeypatch.setattr("agent.cli._interactive_terminal", lambda: False)
    from agent.create_agent import _read_chat_input
    incoming = iter(lines)
    monkeypatch.setattr("builtins.input", lambda _: next(incoming))
    assert _read_chat_input() == expected


def test_review_sends_code_and_ephemeral_guidance_without_tools(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from agent.create_agent import ChatNode
    from core.memory import ConversationMemory

    memory = ConversationMemory(tmp_path)
    memory.add_message({"role": "user", "content": _CODE})
    decision = _resolve(_CODE, cwd=tmp_path)
    node = ChatNode(context={"conv_mem": memory, "system_prompt": "coding agent", "tools": ["read"]})
    model = Mock(return_value={"role": "assistant", "content": "表达式 1 / 0 会触发 ZeroDivisionError。"})
    monkeypatch.setattr("agent.runtime.chat_node.call_llm", model)
    assert node.exec(decision)[0] == "done"
    request = model.call_args.kwargs
    assert request["tools"] is None
    assert request["messages"][-2:] == [{"role": "system", "content": decision.hint},
                                        {"role": "user", "content": _CODE}]
    assert all(m["content"] != decision.hint for m in memory.messages)
    model.return_value = {"role": "assistant", "content": "", "tool_calls": [{"name": "bash"}]}
    with pytest.raises(ValueError, match="只接受文本"):
        node.exec(decision)


def test_missing_path_followup_uses_corrected_path(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "mod.py").write_text("x = 1\n", encoding="utf-8")

    session = SessionContext()
    missing = tmp_path / "nope" / "mod.py"
    first = _resolve(f"修一下 {missing} 的 bug", cwd=tmp_path, session=session)
    assert isinstance(first, Clarify)
    assert first.reason == "missing_path"

    second = _resolve("用 pkg/mod.py", cwd=tmp_path, session=session)

    assert isinstance(second, Goal)
    assert second.spec.action == "fix"
    assert second.spec.workspace_root == tmp_path.resolve()
    assert "pkg/mod.py" in second.spec.scope


def test_vague_target_followup_uses_original_action(tmp_path):
    """「再优化一下」→ 追问对象 → 「pkg/mod.py」。

    **踩过的坑**：vague_target 的 Clarify 一开始没写进 SessionContext，
    用户刚回答完目标，系统就当成新消息，答非所问。
    """
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "mod.py").write_text("x = 1\n", encoding="utf-8")

    session = SessionContext()
    first = _resolve("再优化一下", cwd=tmp_path, session=session)
    assert isinstance(first, Clarify)
    assert first.reason == "vague_target"
    assert session.pending is not None
    assert session.pending.kind == "missing_target"

    second = _resolve("pkg/mod.py", cwd=tmp_path, session=session)

    assert isinstance(second, Goal)
    assert second.spec.action == "write", "动作要从上一轮借回来"
    assert second.spec.source == "clarify_followup"
    assert "pkg/mod.py" in second.spec.scope
    assert "再优化一下" in second.spec.objective
    assert session.pending is None


def test_vague_target_followup_accepts_noun_phrase(tmp_path):
    """答案不一定带路径 —— 「parse 函数」也是有效的对象。"""
    session = SessionContext()
    _resolve("再优化一下", cwd=tmp_path, session=session)

    result = _resolve("parse 函数", cwd=tmp_path, session=session)

    assert isinstance(result, Goal)
    assert result.spec.action == "write"
    assert "parse 函数" in result.spec.objective


def test_vague_target_followup_ack_does_not_open_goal(tmp_path):
    """「好的」是收尾，不是对「改哪里」的回答。"""
    session = SessionContext()
    _resolve("再优化一下", cwd=tmp_path, session=session)

    result = _resolve("好的", cwd=tmp_path, session=session)

    assert isinstance(result, Chat)
    assert session.pending is None


def test_run_goal_clears_green_evidence_across_goals(tmp_path):
    """上一个目标的绿证据不能泄漏到下一个目标。

    只清 dirty / ever_green 是不够的：green_evidence 决定 green_scope，
    不清的话，第二题会凭空多一条「全量绿」的测量记录。
    """
    from agent.create_agent import _build_agent, run_goal

    runtime = _build_agent(tmp_path, tmp_path)
    ledger = runtime.context["verify_ledger"]
    ledger.note_verification(True, "full")
    assert ledger.green_evidence == ["full"]

    runtime.goal.active = False
    run_goal(runtime.flow, runtime.goal, runtime=runtime)

    assert ledger.green_evidence == []
    assert not ledger.ever_green


# ---------------------------------------------------------------------------
# P0：否定 / 作用域 / 风险等级 / 低置信度
# ---------------------------------------------------------------------------


def test_negated_instruction_is_chat_not_goal():
    result = _resolve("别改任何文件")

    assert isinstance(result, Chat)
    assert result.reason == "negated"


def test_scope_clause_excludes_other_files(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "parser.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "other.py").write_text("y = 2\n", encoding="utf-8")

    result = _resolve(
        "其他文件不用改，只改 pkg/parser.py", cwd=tmp_path)

    assert isinstance(result, Goal)
    assert result.spec.scope == ("pkg/parser.py",)


def test_destructive_operation_is_recognized_but_not_auto_executed(tmp_path):
    (tmp_path / ".env").write_text("K=not-real\n", encoding="utf-8")

    # 删除会被识别成 write/delete，但 v1 不自动执行 —— 即使 /goal。
    result = _resolve("删除 .env", cwd=tmp_path, force=True)

    assert isinstance(result, Chat)
    assert result.reason == "unsupported_operation"
    assert result.operation == "delete"
    assert result.risk_tier == "R3"


def test_sensitive_file_is_r3(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / ".env").write_text("K=not-real\n", encoding="utf-8")

    result = _resolve("改一下 .env", cwd=tmp_path)

    assert isinstance(result, Goal)
    assert result.spec.risk_tier == "R3"
    assert result.requires_confirmation is True


def test_multi_file_change_is_r2(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "utils.py").write_text("y = 2\n", encoding="utf-8")

    result = _resolve(
        "重构 pkg/mod.py 和 utils.py 的重复逻辑", cwd=tmp_path)

    assert isinstance(result, Goal)
    assert result.spec.risk_tier == "R2"
    assert result.requires_confirmation is True


def test_low_confidence_fix_asks_instead_of_acting():
    signals = detect("修一下 pkg/mod.py 的 bug")
    signals.confidence = 0.50

    result = resolve_goal(
        "修一下 pkg/mod.py 的 bug",
        cascade_result=SimpleNamespace(signals=signals),
        cwd=".",
    )

    assert isinstance(result, Clarify)
    assert result.reason == "low_confidence"


def test_repro_hint_sets_repro_acceptance(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")

    result = _resolve("复现并修复 pkg/mod.py 的崩溃", cwd=tmp_path)

    assert isinstance(result, Goal)
    assert result.spec.acceptance == "repro"


def test_proposal_exposes_risk_and_policy(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")

    result = _resolve("修一下 pkg/mod.py 的 bug", cwd=tmp_path)

    assert isinstance(result, Goal)
    assert "风险=R1" in result.spec.proposal()
    assert "策略=p0.1" in result.spec.proposal()
    assert result.decision_id, "每个决定都必须有可回连的 id"


# ---------------------------------------------------------------------------
# 四个动作 + operation 的决策边界
# ---------------------------------------------------------------------------


def test_test_only_request_stays_chat(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

    result = _resolve("跑一下测试", cwd=tmp_path)

    assert isinstance(result, Chat)
    assert result.reason == "test_request"
    assert result.operation == "run"


def test_add_test_is_write_not_test(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

    result = _resolve("补一个测试，覆盖空输入", cwd=tmp_path)

    assert isinstance(result, Goal)
    assert result.spec.action == "write"
    assert result.spec.operation == "create"


def test_complete_implementation_is_write_complete(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "parser.py").write_text("def parse():\n    ...\n", encoding="utf-8")

    result = _resolve("把 pkg/parser.py 里的 parse 函数补充完整", cwd=tmp_path)

    assert isinstance(result, Goal)
    assert result.spec.action == "write"
    assert result.spec.operation == "complete"
    assert "操作=补全" in result.spec.proposal()


@pytest.mark.parametrize("background", [
    "> 老工单：不用跑测试。\n\n", "```python\n# 不用跑测试\n```\n", "日志里有 `不用跑测试`。\n",
])
def test_current_instruction_controls_acceptance(tmp_path, background):
    result = _resolve(background + "请修复 xx.py 的空输入处理，并运行测试。", cwd=tmp_path)
    assert result.spec.acceptance == "tests"
    assert [task.workflow for task in result.spec.plan.tasks] == ["bugfix", "verification"]
    assert _resolve("> 运行测试\n\n修复 xx.py 的空输入处理，不用跑测试。", cwd=tmp_path).spec.acceptance == "none"


@pytest.mark.parametrize("request_text,workflows", [
    ("你能帮我把 xx.py 里面的 yy 函数补充完整吗？", ["feature", "verification"]),
    ("你能帮我把 xx.py 里面的 yy 函数补充完整吗？再补一条回归测试。", ["feature", "test_generation", "verification"]),
    ("先给 xx.py 的 yy 函数写一个测试，然后把 yy 函数补充完整。", ["test_generation", "feature", "verification"]),
])
def test_named_completion_through_offline_cascade(tmp_path, request_text, workflows):
    from evals.dev_acceptance.repository_intent import resolve_request
    (tmp_path / "xx.py").write_text("def yy():\n    pass\n", encoding="utf-8")
    (tmp_path / "pytest.ini").touch()
    decision, _ = resolve_request(request_text, tmp_path)
    spec = decision.spec
    tasks = spec.plan.tasks
    assert [t.workflow for t in tasks] == workflows
    implementation = tasks[workflows.index("feature")]
    assert (spec.operation, implementation.operation, implementation.target_file, implementation.target_symbol) == (
        "complete", "complete", "xx.py", "yy")
    assert "（yy）" in spec.proposal()
    assert [t.depends_on for t in tasks] == [() if i == 0 else (i - 1,) for i in range(len(tasks))]


def test_completion_boundaries(tmp_path):
    (tmp_path / "real.py").write_text("def yy():\n    pass\n", encoding="utf-8")
    session = SessionContext()
    missing = _resolve("把 xx.py 里的 yy 函数补充完整", cwd=tmp_path, session=session)
    assert isinstance(missing, Clarify) and missing.reason == "missing_path"
    corrected = _resolve("real.py", cwd=tmp_path, session=session)
    assert corrected.spec.plan.tasks[0].target_file == "real.py"
    assert corrected.spec.plan.tasks[0].target_symbol == "yy"
    readonly = _resolve("解释一下 xx.py 的 yy 函数要怎么补充完整，只解释，别改代码。", cwd=tmp_path)
    assert isinstance(readonly, Chat)
    branching = _resolve("如果测试失败，就补全 real.py 里的 yy 函数，否则只解释原因。", cwd=tmp_path)
    assert isinstance(branching, Clarify) and branching.reason == "conditional_workflow"
    algorithm = _resolve("把 real.py 里的 yy 函数补充完整，如果输入为空就返回零，否则返回长度。", cwd=tmp_path)
    assert isinstance(algorithm, Goal)


def test_delivery_and_expected_test_behavior(tmp_path):
    reproduction = _resolve("只写一条回归测试，演示加载器遇到的这个问题。", cwd=tmp_path)
    assert reproduction.spec.plan.tasks[0].workflow == "test_generation" and reproduction.spec.acceptance == "repro"
    ordinary = _resolve("只写一条回归测试，覆盖加载器对文本输入的处理。", cwd=tmp_path)
    assert ordinary.spec.plan.tasks[0].workflow == "test_generation" and ordinary.spec.acceptance == "tests"


def test_rename_is_recognized_but_not_executed(tmp_path):
    result = _resolve("重命名 parse 为 parse_header", cwd=tmp_path)

    assert isinstance(result, Chat)
    assert result.reason == "unsupported_operation"
    assert result.operation == "rename"
    assert result.risk_tier == "R3"


def test_test_plus_fix_prefers_fix_goal(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

    result = _resolve("跑一下测试，挂了就修好", cwd=tmp_path)

    assert isinstance(result, Goal)
    assert result.spec.action == "fix"
    assert result.spec.acceptance == "tests"
