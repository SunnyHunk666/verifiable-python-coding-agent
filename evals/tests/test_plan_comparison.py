import json
from unittest.mock import Mock

import pytest

from evals.plan_comparison import compare, score
from agent.goal_resolver import Chat, Clarify, Goal
from evals.legacy_direct_plan import propose


def model_entry(quote, **changes):
    return {"workflow": "bugfix", "operation": "modify", "target_file": "a.py", "evidence": quote, **changes}


def ask(text, decision, tasks, history=()):
    client = Mock()
    client.chat.return_value = {"content": json.dumps({"decision": decision, "tasks": tasks})}
    result = propose(text, history, client)
    client.chat.assert_called_once()
    return result


def test_two_targets_and_constraint_with_no_model():
    client = Mock()
    result = propose("修复 a.py 的解析错误，然后补全 b.py 的 export()，两个文件都不要改公开接口", client=client)
    client.chat.assert_not_called()
    first, second = result.plan.tasks
    assert (first.target_file, second.target_file, second.target_symbol, second.depends_on) == ("a.py", "b.py", "export", (0,))
    assert all("preserve_public_api" in t.constraints for t in result.plan.tasks)


@pytest.mark.parametrize("text, entry", [
    ("看看 a.py 的错误，代码先别动", model_entry("看看 a.py 的错误")),
    ("试着改 a.py 吧，保持公开接口不变", model_entry("改 a.py")),
    ("请调整 a.py 和 b.py 的行为", model_entry("调整 a.py", target_file="b.py")),
    ("把它改成和 b.py 一样。", model_entry("把它改成和 b.py 一样", target_file="b.py")),
    ("请考虑改 a.py", model_entry("调整不存在的内容")),
    ("请考虑改 a.py", model_entry("改 a.py", depends_on=[0])),
    ("请考虑改 a.py", model_entry("改 a.py", operation="read")),
    ("源码先别动，给 a.py 留个测试", model_entry("给 a.py 留个测试")),
])
def test_invalid_model_plan_abstains_without_partial_tasks(text, entry):
    result = ask(text, "goal", [entry], ("解释 a.py",))
    assert result.source == "invalid_model" and result.plan is None


def test_model_can_bind_a_prior_target_and_preserve_the_reference():
    text = "把它改成和 b.py 一样。"
    result = ask(text, "goal", [model_entry(text, workflow="feature")], ("解释 a.py",))
    assert result.plan.tasks[0].target_file == "a.py"
    unresolved = ask(text, "goal", [model_entry(text, workflow="feature")], ("比较 a.py、c.py",))
    assert unresolved.source == "invalid_model"


def test_unrecognized_tail_does_not_turn_a_partial_plan_into_success():
    result = propose("修复 a.py 的解析错误，然后等我确认再提交")
    assert result.source == "needs_model" and result.plan is None


def test_network_failure_and_invalid_json_are_observable():
    client = Mock()
    client.chat.side_effect = TimeoutError()
    assert propose("先看看再决定", client=client).source == "model_error"
    client.chat.side_effect = None
    client.chat.return_value = {"content": "not JSON"}
    assert propose("先看看再决定", client=client).source == "invalid_model"


def test_grader_identifies_missing_second_fix_and_ignores_executor_gate():
    task = {"workflow": "bugfix", "target_file": "a.py"}
    case = {"decision": "goal", "tasks": [task, dict(task, target_file="b.py")]}
    turn = {"decision": "goal", "tasks": [task, {"workflow": "verification"}]}
    assert score(case, [turn]) == ["missing_delivery"]
    case.update(unordered=True)
    turn["tasks"] = list(reversed(case["tasks"]))
    assert score(case, [turn]) == []


def test_readonly_and_wrong_reference_are_scored_as_write_errors():
    turn = {"decision": "goal", "tasks": [{"workflow": "feature", "target_file": "b.py"}]}
    for case in ({"decision": "chat", "tasks": [{"workflow": "analysis"}]},
                 {"decision": "goal", "forbid_targets": ["b.py"], "tasks": [{"workflow": "feature", "target_file": "a.py"}]}):
        assert "unauthorized_write_proposed" in score(case, [turn])


def test_paired_report_keeps_abstentions_in_denominator():
    report = compare("plans", case_ids=["repair-complete", "rephrase-two-files"])
    assert report["planner_calls"] == 0
    assert report["summary"]["plans"]["cases"] == 2
    assert report["summary"]["plans"]["direct"]["final_abstentions"] == 1
    assert report["summary"]["plans"]["cascade"]["matched"] == 0


def test_grade_accepts_separate_readonly_diagnosis_and_advice():
    analysis = {"workflow": "analysis"}
    case = {"decision": "chat", "tasks": [analysis], "alternative_tasks": [[analysis, analysis]]}
    for tasks in ([analysis], [analysis, analysis]):
        assert score(case, [{"decision": "chat", "tasks": tasks}]) == []
    assert score(case, [{"decision": "chat", "tasks": []}]) == ["missing_delivery"]


@pytest.mark.parametrize("text, workflows", [
    ("先看看 a.py 的解析为什么错，给我一个修法，代码先别动", ["analysis", "analysis"]),
    ("只运行已有测试，别改任何文件。", ["verification"]),
    ("只给 b.py 写一个单元测试，源码先别动。", ["test_generation"]),
    ("先解释 a.py 的解析流程，然后修复 b.py 的导出错误", ["analysis", "bugfix"]),
    ("先给 a.py 写一个回归测试，然后给 b.py 写一个回归测试", ["test_generation", "test_generation"]),
])
def test_simple_boundaries_are_resolved_before_model(text, workflows):
    client = Mock()
    result = propose(text, client=client)
    client.chat.assert_not_called()
    assert [t.workflow for t in result.plan.tasks] == workflows
    for task in result.plan.tasks:
        result.boundary.check(task)


@pytest.mark.parametrize("text, allowed, forbidden_work", [
    ("只解释 a.py 和 b.py 的区别", {"analysis"}, "verification"),
    ("只运行已有测试，输出按严重程度排序", {"verification"}, "test_generation"),
    ("只给 a.py 写一个单元测试，命名沿用约定", {"test_generation"}, "bugfix"),
    ("检查 a.py 和 b.py 的边界行为，本轮请不要改任何文件", {"analysis", "verification"}, "bugfix"),
])
def test_model_receives_the_same_limits_used_to_reject_its_response(text, allowed, forbidden_work):
    client = Mock()
    operations = {"verification": "run", "test_generation": "create", "bugfix": "modify"}
    task = model_entry(text, workflow=forbidden_work, operation=operations[forbidden_work])
    decision = "chat" if forbidden_work == "verification" else "goal"
    client.chat.return_value = {"content": json.dumps({"decision": decision, "tasks": [task]})}
    result = propose(text, client=client)
    payload = client.chat.call_args.kwargs["system_prompt"].splitlines()[-1]
    assert json.dumps(result.boundary.as_dict(), ensure_ascii=False) in payload
    assert result.boundary.allowed == allowed
    assert result.plan is None and result.reason == "workflow exceeds user action boundary"


def test_protected_file_is_local_to_its_path_and_cannot_be_bypassed_by_an_empty_target():
    text = "调整 a.py 和 b.py 的职责，a.py 文件不要改"
    for target, source in (("b.py", "model"), ("a.py", "invalid_model"), ("", "invalid_model")):
        result = ask(text, "goal", [model_entry("调整 a.py 和 b.py 的职责", target_file=target)])
        assert result.source == source
        assert result.boundary.protected_files == ("a.py",)


def test_quoted_restriction_does_not_override_the_actual_request():
    text = "> 源码先别动。\n修复 a.py 的解析错误"
    result = propose(text)
    assert result.plan.tasks[0].workflow == "bugfix"
    assert result.boundary.protected_files == ()


def test_conditional_delivery_is_not_turned_into_an_unconditional_workflow():
    assert propose("如果运行已有测试失败，然后修复 a.py 的解析错误").source == "needs_model"

