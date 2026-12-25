"""收工提醒（evals/runner/completion_guard.py）—— 开关、触发时机、接线。

这组测试防的是三类**不报错**的错误：

  ① 默认被打开：它会给所有「一轮只说话」的轨迹加一条系统消息，等于
     换掉整套历史基线。默认必须关（`OPENCLAW_COMPLETION_NUDGE` 未设）。
  ② 和空转提醒撞车：同一轮插两条不同措辞的提醒，模型只会更懵。
     分工是 `tool_less==1` 收工提醒、`>=2` 空转提醒，边界要锁死。
  ③ 接线没生效：模块单测全绿、报告里 completion_nudges 永远是 0 ——
     和「开了但从没触发」长得一样，A/B 会得出「这条提醒没用」的错误结论。

「值不值得开」不在这里判 —— 那要等 A/B 的 iterations / token / pass rate。
这里只保证：打开了它真的会按设计说话，关着时一个字都不多说。
"""

from __future__ import annotations

import pytest

from evals.runner import completion_guard
from evals.runner.completion_guard import (
    COMPLETION_NUDGE,
    COMPLETION_NUDGE_ENV,
    enabled,
    should_nudge,
)
from evals.metrics import MetricsCollector, TaskReport, summarize
from evals.run_eval import MAX_GOAL_ITERATIONS, _run_goal_eval
from evals.tests.test_termination_taxonomy import _FakeRuntime

# ---------------------------------------------------------------------------
# 开关
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", " yes ", "on"])
def test_switch_accepts_the_usual_truthy_spellings(raw):
    assert enabled({COMPLETION_NUDGE_ENV: raw}) is True


@pytest.mark.parametrize("raw", ["", "0", "false", "off", "no", "maybe"])
def test_switch_is_off_for_everything_else(raw):
    assert enabled({COMPLETION_NUDGE_ENV: raw}) is False


def test_switch_defaults_to_off(monkeypatch):
    """没设环境变量 = 关。这是「历史基线不动」的唯一保障。"""
    monkeypatch.delenv(COMPLETION_NUDGE_ENV, raising=False)
    assert enabled() is False


def test_switch_reads_the_real_environment(monkeypatch):
    monkeypatch.setenv(COMPLETION_NUDGE_ENV, "1")
    assert enabled() is True


# ---------------------------------------------------------------------------
# 触发时机
# ---------------------------------------------------------------------------


def test_fires_on_exactly_one_trailing_text_round():
    assert should_nudge(tool_less=1, goal_active=True, already_nudged=False) is True


@pytest.mark.parametrize("tool_less", [0, 2, 3, 7])
def test_does_not_fire_outside_the_first_text_round(tool_less):
    """0 = 刚动过手；>=2 = 交给 stall_guard，避免两条提醒撞车。"""
    assert should_nudge(tool_less=tool_less, goal_active=True,
                        already_nudged=False) is False


def test_does_not_fire_after_the_goal_is_closed():
    """模型已经用出口工具收工，再催一次是污染正常轨迹。"""
    assert should_nudge(tool_less=1, goal_active=False,
                        already_nudged=False) is False


def test_does_not_repeat_inside_one_streak():
    assert should_nudge(tool_less=1, goal_active=True,
                        already_nudged=True) is False


# ---------------------------------------------------------------------------
# 消息内容
# ---------------------------------------------------------------------------


def test_message_names_the_only_way_to_finish():
    assert "goal_complete" in COMPLETION_NUDGE


def test_message_offers_a_concrete_way_to_continue():
    """只有「收工」一个出口，等于逼模型谎报完成。"""
    assert "工具" in COMPLETION_NUDGE
    assert "read" in COMPLETION_NUDGE


def test_message_does_not_reuse_the_gate_wording():
    """闸门那条（你还不能收工 / 请先调用 run_tests）同一口气会被当成
    「再试一次」，而那正是模型已经在做的事。"""
    assert "你还不能收工" not in COMPLETION_NUDGE
    assert "请先调用" not in COMPLETION_NUDGE


# ---------------------------------------------------------------------------
# 接线：真的进对话，且只在打开时进
# ---------------------------------------------------------------------------


def _nudges_in(rt) -> list[dict]:
    return [m for m in rt.conv_mem.messages
            if m.get("content") == COMPLETION_NUDGE]


def test_off_by_default_means_no_message_at_all(monkeypatch):
    """tool_less==1 的场景（干活 → 只说话）在默认配置下不能多出任何消息。"""
    monkeypatch.delenv(COMPLETION_NUDGE_ENV, raising=False)

    def script(i):
        return "tool" if i == 0 else None

    mc = MetricsCollector()
    rt = _FakeRuntime(mc, script)
    result = _run_goal_eval(rt, "fix the bug", mc)

    assert result["completion_nudges"] == 0
    assert _nudges_in(rt) == []


def test_enabled_injects_one_system_message(monkeypatch):
    monkeypatch.setenv(COMPLETION_NUDGE_ENV, "1")

    def script(i):
        return "tool" if i == 0 else None

    mc = MetricsCollector()
    rt = _FakeRuntime(mc, script)
    result = _run_goal_eval(rt, "fix the bug", mc)

    assert result["completion_nudges"] == 1
    assert len(_nudges_in(rt)) == 1, "必须真的进对话，不能只计数"
    assert _nudges_in(rt)[0]["role"] == "system"


def test_nudge_does_not_change_how_many_iterations_run(monkeypatch):
    """这条消息只改模型看到的内容，不该自己多跑一轮 ——
    如果它会改变轮数，A/B 量到的就是「轮数变了」而不是「模型行为变了」。"""
    def script(i):
        return "tool" if i == 0 else None

    monkeypatch.delenv(COMPLETION_NUDGE_ENV, raising=False)
    mc_off = MetricsCollector()
    off = _run_goal_eval(_FakeRuntime(mc_off, script), "x", mc_off)

    monkeypatch.setenv(COMPLETION_NUDGE_ENV, "1")
    mc = MetricsCollector()
    on = _run_goal_eval(_FakeRuntime(mc, script), "x", mc)

    assert on["iterations"] == off["iterations"]
    assert on["outcome"] == off["outcome"]


def test_no_collision_with_stall_nudge(monkeypatch):
    """一次 flow.run 内部连说 4 轮：尾巴是 tool_less==4，应该只由
    stall_guard 接管，收工提醒不能同时插进来。"""
    from evals.runner.stall_guard import STALL_NUDGE

    monkeypatch.setenv(COMPLETION_NUDGE_ENV, "1")
    mc = MetricsCollector()
    rt = _FakeRuntime(mc, lambda i: "spin")
    result = _run_goal_eval(rt, "x", mc)

    assert result["completion_nudges"] == 0
    assert result["stall_nudges"] == 1
    assert len([m for m in rt.conv_mem.messages
                if m.get("content") == STALL_NUDGE]) == 1
    assert _nudges_in(rt) == []


def test_progress_re_arms_the_nudge(monkeypatch):
    """干活 → 说话 → 干活 → 说话：每段新的纯文本都应该重新提醒一次，
    否则只有任务里的第一段能收到。"""
    monkeypatch.setenv(COMPLETION_NUDGE_ENV, "1")

    def script(i):
        return "tool" if i % 2 == 0 else None

    mc = MetricsCollector()
    rt = _FakeRuntime(mc, script)
    result = _run_goal_eval(rt, "x", mc)

    text_rounds = MAX_GOAL_ITERATIONS // 2
    assert result["completion_nudges"] == text_rounds
    assert len(_nudges_in(rt)) == text_rounds
    assert result["stall_nudges"] == 0, "每隔一轮动手不该判空转"


def test_finished_task_is_never_nudged(monkeypatch):
    """模型自己收工（goal 被置 inactive）后不再插消息。"""
    monkeypatch.setenv(COMPLETION_NUDGE_ENV, "1")

    mc = MetricsCollector()
    rt = _FakeRuntime(mc, lambda i: "tool")
    orig_run = rt.flow.run

    def work_then_finish(_input, max_steps=None):
        orig_run(_input, max_steps=max_steps)
        rt.flow._text_round()                      # 尾部 1 轮纯文本
        rt.goal.active = False
        rt.goal.outcome = "done"
        return "chat", {"content": "done"}

    rt.flow.run = work_then_finish
    result = _run_goal_eval(rt, "x", mc)

    assert result["outcome"] == "done"
    assert result["completion_nudges"] == 0
    assert _nudges_in(rt) == []


# ---------------------------------------------------------------------------
# 汇总口径
# ---------------------------------------------------------------------------


def test_summary_counts_completion_nudges():
    s = summarize([
        TaskReport(task_id="a", passed=True, outcome="done", completion_nudges=2),
        TaskReport(task_id="b", passed=False, outcome="stalled"),
    ])
    assert s["completion_nudges"] == 2
    assert s["tasks_completion_nudged"] == 1
