"""意图 schema：四个动作 + operation 的边界。"""

from __future__ import annotations

import pytest

from intent.signals import detect
from intent.taxonomy import (
    COMPLETE,
    CREATE,
    DELETE,
    EXPLAIN,
    FIX,
    MODIFY,
    READ,
    RENAME,
    RUN,
    TEST,
    WRITE,
    IntentTask,
    TaskPlan,
    classify_operation,
    default_operation,
    validate_action_operation,
)


def test_four_top_level_actions_have_default_operations():
    assert default_operation(FIX) == MODIFY
    assert default_operation(WRITE) == CREATE
    assert default_operation(EXPLAIN) == READ
    assert default_operation(TEST) == RUN


def test_operation_is_constrained_by_action():
    validate_action_operation(FIX, MODIFY)
    validate_action_operation(WRITE, RENAME)
    validate_action_operation(WRITE, DELETE)
    validate_action_operation(EXPLAIN, READ)
    validate_action_operation(TEST, RUN)

    with pytest.raises(ValueError):
        validate_action_operation(EXPLAIN, DELETE)
    with pytest.raises(ValueError):
        validate_action_operation(FIX, CREATE)
    with pytest.raises(ValueError):
        validate_action_operation(TEST, MODIFY)


def test_operation_classification_from_words_and_text():
    assert classify_operation("补充完整 yy 函数", WRITE, "补充") == COMPLETE
    assert classify_operation("补一个测试", WRITE, "补") == CREATE
    assert classify_operation("重命名 parse", WRITE, "重命名") == RENAME
    assert classify_operation("删除旧实现", WRITE, "删除") == DELETE
    assert classify_operation("重构 pkg/mod.py", WRITE, "重构") == MODIFY
    assert classify_operation("修一下 bug", FIX, "修") == MODIFY


def test_signals_carry_action_and_operation():
    assert (detect("跑一下测试").action, detect("跑一下测试").operation) == (TEST, RUN)
    assert (detect("补一个测试").action, detect("补一个测试").operation) == (WRITE, CREATE)
    assert (detect("补充完整 yy 函数").action, detect("补充完整 yy 函数").operation) == (
        WRITE, COMPLETE)
    assert (detect("重命名 parse").action, detect("重命名 parse").operation) == (
        WRITE, RENAME)
    assert (detect("修一下 pkg/mod.py 的 bug").action,
            detect("修一下 pkg/mod.py 的 bug").operation) == (FIX, MODIFY)


def test_removing_a_comment_from_a_named_file_is_a_content_edit():
    text = "Please edit the backup reader.py.bak to remove the obsolete comment."
    assert detect(text + " Leave reader.py alone.").operation == MODIFY
    assert detect(text + " Remove reader.py as well.").operation == DELETE
    assert detect("Please remove reader.py.bak.").operation == DELETE


def test_negated_delete_is_not_a_positive_operation():
    sig = detect("不要删除任何文件")

    assert sig.negated is True
    assert sig.action == ""
    assert sig.operation == ""


def test_intent_task_rejects_invalid_operation():
    with pytest.raises(ValueError):
        IntentTask(action=EXPLAIN, operation=DELETE)


def test_task_plan_requires_backward_dependencies():
    first = IntentTask(action=FIX, operation=MODIFY)
    second = IntentTask(
        action=WRITE, operation=CREATE, depends_on=(0,))

    plan = TaskPlan(tasks=(first, second), confidence=0.9)
    assert plan.mutating is True
    assert plan.to_dict()["tasks"][1]["depends_on"] == [0]

    with pytest.raises(ValueError):
        TaskPlan(tasks=(
            IntentTask(action=FIX, operation=MODIFY, depends_on=(1,)),
            IntentTask(action=WRITE, operation=CREATE),
        ))


def test_task_plan_validates_confidence():
    task = IntentTask(action=EXPLAIN, operation=READ)
    with pytest.raises(ValueError):
        TaskPlan(tasks=(task,), confidence=1.5)
