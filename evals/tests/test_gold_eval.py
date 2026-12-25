"""金标集的 schema 与门禁函数测试（不重跑整份数据）。"""

from __future__ import annotations

from pathlib import Path

from agent.goal_resolver import Goal, GoalSpec
from evals.gold_eval import _check_turn, gate, load_cases, summarize


def test_gold_dataset_has_both_splits_and_consistent_turns():
    cases = load_cases()

    assert len(cases) == 56
    assert {case["split"] for case in cases} == {"false_positive", "sealed"}
    for case in cases:
        assert len(case["turns"]) == len(case["expect"])
        assert case["id"]


def test_check_turn_reports_decision_and_detail_mismatches():
    goal = Goal(
        spec=GoalSpec(
            objective="x",
            action="fix",
            workspace_root=Path("."),
            acceptance="none",
            risk_tier="R1",
        ),
        reason="action=fix",
    )

    problems = _check_turn(
        {
            "decision": "goal", "reason": "action=fix", "action": "write",
            "acceptance": "tests", "risk_tier": "R3",
            "requires_confirmation": True,
        },
        goal,
    )

    assert any("action" in p for p in problems)
    assert any("acceptance" in p for p in problems)
    assert any("risk" in p for p in problems)
    assert any("requires_confirmation" in p for p in problems)


def test_gate_thresholds_are_on_per_input_false_goal_rate():
    cases = [
        {"split": "false_positive"},
        {"split": "sealed"},
    ]
    passing = {
        "false_positive": {"false_goal_rate": 0.05},
        "sealed": {"accuracy": 0.80, "missed_goal_rate": 0.25},
    }
    assert gate(cases, passing) == (True, [])

    failing = {
        "false_positive": {"false_goal_rate": 0.10},
        "sealed": {"accuracy": 0.70, "missed_goal_rate": 0.30},
    }
    passed, failures = gate(cases, failing)
    assert passed is False
    assert len(failures) == 3


def test_summarize_counts_per_input_false_goals_separately():
    rows = [
        {"final_ok": False, "predicted": "goal", "expected": "chat", "duration_ms": 1},
        {"final_ok": True, "predicted": "chat", "expected": "chat", "duration_ms": 1},
    ]

    summary = summarize(rows)

    assert summary["false_goal_rate"] == 0.5
    assert summary["unnecessary_goal_rate"] == 1.0
