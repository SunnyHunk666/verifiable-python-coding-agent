"""空转干预（evals/runner/stall_guard.py）—— 触发时机与消息内容。

这组测试防的是三类**不会报错**的错误：

  ① 触发太早：第 1 个纯文本轮次是正常的（调完工具再说一段）。在那里插消息
     等于给**每一个**正常任务都改轨迹，不是只改卡住的那批 —— 基线会被
     悄悄换掉，而且没人看得出来。
  ② 到点就断：不给提醒直接终止，等于把一个正要收工的任务误杀。
     多给一轮的成本接近于零（那一轮本来就要被断掉）。
  ③ 消息不自洽：不给具体出路、或者和验证闸门同一个口气。模型会把它当成
     「再试一次」，而那正是它已经在做的事。
"""

from __future__ import annotations

import pytest

from evals.runner.stall_guard import BREAK, CONTINUE, NUDGE, STALL_NUDGE, decide

THRESHOLD = 3          # 与 evals.run_eval.MAX_EMPTY_ROUNDS 对齐


def _d(tool_less, nudged=False, threshold=THRESHOLD):
    return decide(tool_less=tool_less, already_nudged=nudged,
                  threshold=threshold)


def test_first_text_round_is_normal_and_must_not_trigger():
    """调了工具 → 再说一段 → flow 结束，尾部恰好 1 个纯文本轮次。"""
    assert _d(0) == CONTINUE
    assert _d(1) == CONTINUE, "正常收尾不能被当成卡死"


def test_nudges_one_round_before_the_threshold():
    assert _d(THRESHOLD - 1) == NUDGE


def test_already_nudged_at_threshold_breaks():
    assert _d(THRESHOLD, nudged=True) == BREAK


def test_nudged_once_but_keeps_spinning_still_breaks():
    assert _d(THRESHOLD + 4, nudged=True) == BREAK


def test_overshoot_without_nudge_still_gets_a_last_chance():
    """一次 flow.run 内部可能已经积累好几轮纯文本（实测 10051：5 轮）。

    等 driver 拿到控制权时 tool_less 已经 > 阈值。这时不能直接断 ——
    那等于整类「一口气空转到底」的样本从来没有被提醒过。
    """
    assert _d(THRESHOLD + 5, nudged=False) == NUDGE


def test_threshold_is_parameterised_not_hardcoded():
    """阈值由 driver 传进来，两处不能各写一个数。"""
    assert _d(1, threshold=2) == NUDGE
    assert _d(1, threshold=3) == CONTINUE


# ---------------------------------------------------------------------------
# 消息内容
# ---------------------------------------------------------------------------

def test_message_offers_both_exits_concretely():
    assert "goal_complete" in STALL_NUDGE
    assert 'status="blocked"' in STALL_NUDGE
    assert "reason" in STALL_NUDGE
    # 动手续跑那条也要有，否则模型只有「放弃」一个选择
    assert "run_tests" in STALL_NUDGE


def test_message_states_the_consequence():
    """不给后果的选择不是选择。"""
    assert "终止" in STALL_NUDGE


def test_message_does_not_reuse_the_gate_wording():
    """闸门那条（你还不能收工 / 请先调用 run_tests）模型已经见过。
    同一口气会被理解成「再试一次」，而那正是它已经在做的事。"""
    assert "你还不能收工" not in STALL_NUDGE
    assert "请先调用" not in STALL_NUDGE


@pytest.mark.parametrize("forbidden", ["请继续", "再试一次", "加油"])
def test_message_is_not_a_pep_talk(forbidden):
    assert forbidden not in STALL_NUDGE
