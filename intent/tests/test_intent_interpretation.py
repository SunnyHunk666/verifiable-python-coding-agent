import json
from unittest.mock import Mock

import pytest

from evals.intent_interpretation import _axes, _errors, compare
from intent.interpretation import Claim, interpret


def test_reference_from_the_focused_file_without_a_model():
    result = interpret("把它改成和 b.py 一样。", ("解释一下 a.py",))
    assert result.reading.suggested_route == "workspace_change"
    action, = result.reading.actions
    assert (action.targets[0].value, action.targets[0].turn) == ("a.py", -1)
    assert (action.references[0].value, action.references[0].turn) == ("b.py", 0)


def test_reference_among_two_files_is_not_guessed():
    result = interpret("把它改成和 c.py 一样。", ("比较 a.py 和 b.py",))
    assert result.reading.suggested_route == "clarify"
    assert not result.reading.actions[0].targets
    assert result.reading.deliveries[0].value == "workspace_change"


def claim(value, quote, turn=0):
    return {"value": value, "quote": quote, "turn": turn}


REQUEST = "参照 a.py 的写法，把 b.py 改一下，只把改好的函数贴给我。"


def reply():
    return {
        "expression": claim("request", "把 b.py 改一下"),
        "deliveries": [claim("chat_code", "只把改好的函数贴给我")],
        "actions": [{"kind": claim("modify", "把 b.py 改一下"), "targets": [claim("b.py", "把 b.py 改一下")],
                     "references": [claim("a.py", "参照 a.py 的写法")]}],
        "constraints": [], "unresolved": [],
    }


def run(data, text=REQUEST, history=()):
    client = Mock()
    client.chat.return_value = {"content": json.dumps(data, ensure_ascii=False)}
    result = interpret(text, history, client)
    client.chat.assert_called_once()
    assert "tools" not in client.chat.call_args.kwargs
    msg = json.loads(client.chat.call_args.kwargs["messages"][0]["content"])
    assert msg["request"] == text
    assert msg["previous_user_message"] == (history[-1] if history else None)
    return result


def test_roles_actions_and_delivery_are_independent():
    result = run(reply())
    assert result.source == "model"
    reading = result.reading
    assert reading.suggested_route == "chat_code"
    action, = reading.actions
    assert action.kind.value == "modify"
    assert (action.targets[0].value, action.references[0].value) == ("b.py", "a.py")


def test_multiple_requested_actions_and_protection():
    text = "参照 a.py 的实现，修复 b.py，再补一条回归测试。a.py 别动。"
    data = reply()
    data["expression"] = claim("request", "修复 b.py")
    data["deliveries"] = [claim("workspace_change", "修复 b.py")]
    data["actions"] = [
        {"kind": claim("modify", "修复 b.py"), "targets": [claim("b.py", "b.py")],
         "references": [claim("a.py", "参照 a.py 的实现")]},
        {"kind": claim("write_tests", "再补一条回归测试"), "targets": [], "references": []},
    ]
    data["constraints"] = [claim("a.py 别动", "a.py 别动")]
    result = run(data, text)
    assert result.reading.suggested_route == "workspace_change"
    assert len(result.reading.actions) == 2
    data["constraints"].clear()
    assert run(data, text).source == "invalid_model"


@pytest.mark.parametrize("restriction", ["不要写文件", "don't edit any files."])
def test_missing_delivery_cannot_override_no_write(restriction):
    text = "给 module.py 写一个测试，" + restriction
    data = {"expression": claim("request", "写一个测试"), "actions": [
        {"kind": claim("write_tests", "写一个测试"), "targets": [], "references": [claim("module.py", "module.py")]}],
        "deliveries": [], "constraints": [claim(restriction, restriction)], "unresolved": []}
    assert run(data, text).source == "invalid_model"


@pytest.mark.parametrize("corruption", ["target", "reference", "quote", "workspace", "missing_delivery", "turn", "kind"])
def test_invalid_proposal_cannot_select_a_route(corruption):
    data = reply()
    action = data["actions"][0]
    if corruption == "target":
        action["targets"] = action["references"]
    elif corruption == "reference":
        action["references"] = []
    elif corruption == "quote":
        data["expression"]["quote"] = "用户明确要求"
    elif corruption == "workspace":
        data["deliveries"].append(claim("workspace_change", "把 b.py 改一下"))
    elif corruption == "missing_delivery":
        data["deliveries"].clear()
    elif corruption == "turn":
        data["deliveries"][0]["turn"] = False
    else:
        action["kind"]["value"] = "bash"
    result = run(data)
    assert result.source == "invalid_model" and result.reading is None


def test_constraint_paraphrase_uses_verbatim_evidence_but_cannot_supply_a_gap_or_path():
    text = "修复 measures.py 中 mean 对空列表报错的问题，并补测试。"
    quote = "修复 measures.py 中 mean 对空列表报错的问题"
    data = {"expression": claim("request", text), "deliveries": [],
            "actions": [{"kind": claim("modify", quote), "targets": [claim("measures.py", quote)], "references": []},
                        {"kind": claim("write_tests", "补测试"), "targets": [], "references": []}],
            "constraints": [claim("空列表返回 999", quote)], "unresolved": ["condition"]}
    reading = run(data, text).reading
    assert [a.kind.value for a in reading.actions] == ["modify", "write_tests"]
    assert reading.constraints[0].value == quote and reading.suggested_route == "clarify"
    data["actions"][0]["targets"] = [claim("another.py", quote)]
    assert run(data, text).source == "invalid_model"
    data["actions"][0]["targets"] = []
    data["constraints"] = [claim("返回 999", "用户没有说过这句话")]
    assert run(data, text).source == "invalid_model"


@pytest.mark.parametrize("gaps", [["action", "delivery"], ["target", "action"]])
def test_status_does_not_require_the_user_to_assign_work(gaps):
    text = "昨晚队列连续两次出现重复消息。"
    data = {"expression": claim("report", text), "deliveries": [], "actions": [],
            "constraints": [], "unresolved": gaps}
    assert run(data, text).reading.suggested_route == "answer"
    data["expression"] = claim("request", text)
    assert run(data, text).reading.suggested_route == "clarify"


def test_history_can_ground_a_role_but_cannot_authorize_a_new_change():
    text = "把它改成和 b.py 一样。保持公开接口。"
    history = ("先解释 a.py。",)
    data = reply()
    data["expression"] = claim("request", "把它改成和 b.py 一样")
    data["deliveries"] = [claim("workspace_change", "把它改成和 b.py 一样")]
    data["actions"] = [{"kind": claim("modify", "把它改成和 b.py 一样"),
                        "targets": [claim("a.py", "a.py", -1)], "references": [claim("b.py", "和 b.py 一样")]}]
    assert run(data, text, history).reading.actions[0].targets[0].turn == -1
    assert run(data, text, ("对比 a.py 和 c.py。",)).source == "invalid_model"
    data["deliveries"] = [claim("workspace_change", "请改 a.py", -1)]
    assert run(data, text, ("请改 a.py",)).source == "invalid_model"


def test_ambiguous_reference_remains_unresolved():
    text = "把它改成和 c.py 一样。保持公开接口。"
    data = reply()
    data["expression"] = claim("request", text)
    data["deliveries"] = [claim("workspace_change", text)]
    data["actions"] = [{"kind": claim("modify", text), "targets": [],
                        "references": [claim("c.py", "和 c.py 一样")]}]
    data["unresolved"] = ["target"]
    assert run(data, text, ("比较 a.py 和 b.py",)).reading.suggested_route == "clarify"


@pytest.mark.parametrize("previous,current", [
    ("日志：\n> 解释 a.py", "把它改成和 b.py 一样。"),
    ("解释一下 a.py 的 parse 函数", "把它改成和 b.py 一样。"),
    ("先别改文件，解释 a.py", "把它改成和 b.py 一样。"),
    ("解释 a.py", "把它改成和 b.py 一样，贴在聊天里。"),
    ("解释 a.py", "为什么要把它改成和 b.py 一样？"),
])
def test_context_binding_abstains_outside_the_file_comparison(previous, current):
    assert interpret(current, (previous,)).source == "needs_model"


def test_delivery_and_readiness_have_independent_scores():
    from intent.interpretation import Reading, Claim
    expected = {"expression": "request", "actions": [], "deliveries": ["chat_code"],
                "route": "clarify", "readiness": "clarify"}
    request = Claim("request", "给我 SQL")
    pending = Reading(request, (Claim("chat_code", "给我 SQL"),), unresolved=("target",))
    assert not _errors(expected, pending)
    assert _errors(expected, Reading(request, pending.deliveries)) == ["readiness"]
    no_delivery = _axes(expected, Reading(request, unresolved=("target",)))
    assert no_delivery["readiness_correct"] and not no_delivery["delivery_correct"]
    assert not _axes(expected, None)["readiness_correct"]


def test_inherited_chat_delivery_with_current_action():
    text = "按刚才说的改成空列表返回 None。"
    data = reply()
    data["expression"] = claim("request", text)
    data["deliveries"] = [claim("chat_code", "只在聊天里给代码", -1)]
    data["actions"] = [{"kind": claim("modify", text), "targets": [], "references": []}]
    assert run(data, text, ("这次只在聊天里给代码",)).reading.suggested_route == "chat_code"
    data["deliveries"] = [claim("workspace_change", text)]
    assert run(data, text, ("这次只在聊天里给代码",)).source == "invalid_model"
    data["deliveries"] = []
    assert run(data, text, ("这次只在聊天里给代码",)).source == "invalid_model"


def test_named_operand_cannot_come_from_part_of_another_filename():
    text = "把 beta.py 改一下，只把改好的函数贴给我。"
    data = reply()
    data["expression"] = claim("request", "把 beta.py 改一下")
    data["actions"] = [{"kind": claim("modify", "把 beta.py 改一下"),
                        "targets": [claim("a.py", "a.py")], "references": []}]
    assert run(data, text).source == "invalid_model"


def test_quoted_code_is_not_current_write_evidence():
    text = '请解释这里为什么出错\n```python\nprint("修复 a.py")\n```'
    data = reply()
    data["expression"] = claim("request", "请解释这里为什么出错")
    data["deliveries"] = [claim("workspace_change", "修复 a.py")]
    assert run(data, text).source == "invalid_model"


def test_retains_default_separately_from_user_delivery_and_abstains_on_unknowns():
    client = Mock()
    reading = interpret('print("修一下 a.py")', client=client).reading
    assert reading.expression.value == "material"
    assert reading.deliveries == () and reading.suggested_route == "answer"
    client.chat.assert_not_called()
    no_snippet = interpret("把改好的函数贴给我").reading
    assert no_snippet.suggested_route == "clarify" and no_snippet.unresolved == ("target",)
    for text in ("这个字段区分大小写", "这个拼写很常见", "解释一下怎么办", REQUEST):
        assert interpret(text).source == "needs_model"


def test_unavailable_model_and_malformed_json_are_abstentions():
    client = Mock()
    client.chat.side_effect = TimeoutError()
    assert interpret(REQUEST, client=client).source == "model_error"
    client.chat.side_effect = None
    client.chat.return_value = {"content": "bad json"}
    result = interpret(REQUEST, client=client)
    assert result.source == "invalid_model" and result.reading is None


def test_invalid_semantic_output_can_be_repaired_once():
    from unittest.mock import Mock
    import json
    text = "修复 a.py 的解析错误"
    data = {"expression": claim("request", text), "deliveries": [], "constraints": [], "unresolved": [],
            "actions": [{"kind": claim("modify", text), "targets": [claim("a.py", "a.py")], "references": []}]}
    client = Mock()
    client.chat.side_effect = [{"content": "{}"}, {"content": json.dumps(data, ensure_ascii=False)}]
    result = interpret(text, client=client, repair_invalid=True)
    assert result.source == "model" and client.chat.call_count == 2
    feedback = json.loads(client.chat.call_args.kwargs["messages"][0]["content"])
    assert feedback["request"] == text and "validation_feedback" in feedback
    client.reset_mock()
    client.chat.side_effect = None
    client.chat.return_value = {"content": "{}"}
    assert interpret(text, client=client, repair_invalid=True).source == "invalid_model"
    assert client.chat.call_count == 2


def test_action_requirements_keep_each_grounded_behavior():
    text = "修改 a.py，让用户名去除首尾空格并统一转小写。"
    data = {"expression": claim("request", text), "deliveries": [], "constraints": [], "unresolved": [],
            "actions": [{"kind": claim("modify", text), "targets": [claim("a.py", "a.py")], "references": [],
                         "requirements": [claim("去除首尾空格", "去除首尾空格"), claim("统一转小写", "统一转小写")]}]}
    reading = run(data, text).reading
    assert [r.value for r in reading.actions[0].requirements] == ["去除首尾空格", "统一转小写"]
    data["actions"][0]["requirements"][1] = claim("删除数据库", "统一转小写")
    assert run(data, text).source == "invalid_model"
    del data["actions"][0]["requirements"]
    assert run(data, text).reading.actions[0].requirements == (Claim(text, text),)


def test_inferred_expression_can_be_requirement_but_not_action_or_constraint():
    text = '给当前格式化功能添加参数。format_id(number,width=4) 默认宽度为4。'
    expression = 'format_id(number,width=4)'
    data = {'expression': claim('request', text), 'deliveries': [], 'constraints': [], 'unresolved': [],
            'actions': [{'kind': claim('modify', '添加参数'), 'targets': [claim('format_id', expression)],
                         'references': [], 'requirements': [claim(expression, expression)]}]}
    result = run(data, text)
    assert result.source == 'model', result.reason
    assert result.reading.actions[0].requirements[0].value == expression
    data['actions'][0]['kind'] = claim('modify', expression)
    assert run(data, text).source == 'invalid_model'
    data['actions'][0]['kind'] = claim('modify', '添加参数')
    data['constraints'] = [claim(expression, expression)]
    assert run(data, text).source == 'invalid_model'


def test_literal_fragment_inside_call_cannot_be_action_evidence():
    text = '请解释 print("修改源码") 的输出。'
    data = {'expression': claim('request', text), 'deliveries': [], 'constraints': [], 'unresolved': [],
            'actions': [{'kind': claim('modify', '修改源码'), 'targets': [], 'references': []}]}
    assert run(data, text).source == 'invalid_model'


def test_offline_comparison_counts_abstentions_and_unobservable_legacy_fields():
    report = compare()
    totals = report["summary"]["all"]
    new = totals["candidate"]
    assert new["cases"] == len({row["id"] for row in report["rows"]})
    assert new["decided"] + new["abstentions"] == new["cases"]
    assert 0 < totals["candidate_fields_correct"] <= new["decided"] < new["cases"]
    assert totals["legacy"]["unrequested_workspace_goals"] > 0
    assert report["planner_calls"] == 0


def test_strict_format_reaches_supported_provider_only():
    from evals.intent_model import MeteredClient
    from intent.interpretation_schema import FORMAT, UNRESOLVED

    for supported in (True, False):
        provider = Mock(supports_responses_schema=supported)
        provider.chat.return_value = {"content": json.dumps(reply())}
        assert interpret(REQUEST, client=MeteredClient(provider)).source == "model"
        kwargs = provider.chat.call_args.kwargs
        if supported:
            assert kwargs["text"]["format"] == FORMAT and FORMAT["strict"]
            fields = FORMAT["schema"]["properties"]
            assert set(fields["unresolved"]["items"]["enum"]) == UNRESOLVED
            operand = fields["actions"]["items"]["properties"]["targets"]["items"]
            assert set(operand["required"]) == {"file", "value", "quote", "turn"}
            assert operand["additionalProperties"] is False
        else:
            assert "text" not in kwargs


def test_old_evidence_bearing_gaps_keep_current_validation():
    text = "在聊天里给我一条查询，具体需求还没说。"
    data = {"expression": claim("request", text), "deliveries": [claim("chat_code", "在聊天里给我一条查询")],
            "actions": [], "constraints": [], "unresolved": [claim("condition", "具体需求还没说")]}
    assert run(data, text).reading.unresolved == ("condition",)
    for gap in (claim("condition", "不存在"), claim("other", text), claim("condition", text, -1), {}):
        data["unresolved"] = [gap]
        assert run(data, text).source == "invalid_model"


@pytest.mark.parametrize("explicit", [True, False])
def test_same_symbol_bound_to_its_own_file_in_each_role(explicit):
    text, previous = "把它改成和 beta.py 中的 decode 一样。", "讲讲 alpha.py 里的 decode 函数。"
    target = claim("decode", "alpha.py 里的 decode", -1)
    reference = claim("decode", "beta.py 中的 decode")
    if explicit:
        target["file"], reference["file"] = "alpha.py", "beta.py"
    action = {"kind": claim("modify", text), "targets": [target], "references": [reference]}
    data = {"expression": claim("request", text), "deliveries": [claim("workspace_change", text)],
            "actions": [action], "constraints": [], "unresolved": []}
    result = run(data, text, (previous,))
    a, = result.reading.actions
    assert (a.targets[0].path, a.references[0].path) == ("alpha.py", "beta.py")
    assert a.targets[0].value == a.references[0].value == "decode"
    target["file"] = "beta.py"
    assert run(data, text, (previous,)).source == "invalid_model"
    action["targets"] = [reference]
    assert run(data, text, (previous,)).source == "invalid_model"


def test_nearby_unrelated_path_does_not_ground_a_symbol_owner():
    text = "参照 old.py 修改 new.py 中的 decode。"
    data = reply()
    data["expression"] = claim("request", text)
    data["deliveries"] = [claim("workspace_change", text)]
    data["actions"] = [{"kind": claim("modify", text), "targets": [{**claim("decode", text), "file": "old.py"}],
                        "references": [claim("old.py", "参照 old.py")]}]
    assert run(data, text).source == "invalid_model"


def edit_proposal(text, targets, references=()):
    return {"expression": claim("request", text), "deliveries": [claim("workspace_change", text)],
            "actions": [{"kind": claim("modify", text), "targets": targets, "references": list(references)}],
            "constraints": [], "unresolved": []}


@pytest.mark.parametrize("sentence,path,quote,accepted", [
    ("Update src/io.py. Then stop.", "src/io.py", "src/io.py", True),
    ("Update src/io.py.bak.", "src/io.py.bak", "src/io.py.bak", True),
    ("Update src/io.py.bak.", "src/io.py", "src/io.py", False),
    ("Update src/io.py.", "io.py", "io.py", False),
    (r"Update src\io.py.", "io.py", "io.py", False),
    ("Use io.py as a reference. Update io.py.bak.", "io.py", "Update io.py", False),
])
def test_path_boundary_at_the_cited_occurrence(sentence, path, quote, accepted):
    result = run(edit_proposal(sentence, [claim(path, quote)]), sentence)
    assert (result.reading is not None) == accepted
    if accepted:
        assert result.reading.actions[0].targets[0].path == path


def test_english_symbol_binding_checks_both_owner_and_turn():
    previous = "Explain parse in src/input.py."
    text = "Change that function to match parse in lib/base.py."
    target = {**claim("parse", "parse in src/input.py", -1), "file": "src/input.py"}
    reference = {**claim("parse", "parse in lib/base.py"), "file": "lib/base.py"}
    data = edit_proposal(text, [target], [reference])
    action, = run(data, text, (previous,)).reading.actions
    assert [(o.value, o.file, o.turn) for o in (*action.targets, *action.references)] == [
        ("parse", "src/input.py", -1), ("parse", "lib/base.py", 0)]
    target["file"] = "lib/base.py"
    assert run(data, text, (previous,)).source == "invalid_model"
    target.update(file="src/input.py", turn=0)
    assert run(data, text, (previous,)).source == "invalid_model"


def test_english_file_focus_cannot_pick_one_of_two_prior_files():
    text = "Update it to match c.py."
    data = edit_proposal(text, [claim("a.py", "a.py", -1)], [claim("c.py", "c.py")])
    result = run(data, text, ("Compare a.py and b.py.",))
    assert result.source == "invalid_model"


def test_scoped_patch_grounds_only_the_target_file():
    text = "Apply the fix in parser.py: have load accept blanks."
    operand = {**claim("load", "parser.py: have load"), "file": "parser.py"}
    data = edit_proposal(text, [operand])
    target, = run(data, text).reading.actions[0].targets
    assert (target.value, target.path, target.file) == ("parser.py", "parser.py", "")
    data["actions"][0].update(targets=[], references=[operand])
    assert run(data, text).source == "invalid_model"


@pytest.mark.parametrize("text,quote,owner", [
    ("Do not apply the fix in parser.py: have load accept blanks.", "parser.py: have load", "parser.py"),
    ("Apply the fix in parser.py: have load accept blanks.", "load", "parser.py"),
    ("Apply the fix in parser.py: have load accept blanks.", "parser.py: have load", "other.py"),
    ("Check parser.py first, then update load.", "parser.py first, then update load", "parser.py"),
    ("Inspect load in parser.py.bak before editing.", "load in parser.py", "parser.py"),
    ("Compare load in parser.py to load in other.py.", "load in parser.py to load in other.py", "parser.py"),
])
def test_unproven_english_symbol_owner_cannot_supply_a_file(text, quote, owner):
    data = edit_proposal(text, [{**claim("load", quote), "file": owner}])
    assert run(data, text).source == "invalid_model"
