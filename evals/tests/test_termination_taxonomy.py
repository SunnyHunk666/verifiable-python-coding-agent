"""终止分类与空转检测（_run_goal_eval 的收尾逻辑）。

## 为什么单独一档 `stalled`

主实验（2026-10-29，58 题）里有 23 条轨迹在 goal_complete 被验证闸门拒绝后
**再没有发出过任何工具调用**。它们不会触发死循环检测（没有重复的
(tool, args) 可重复），于是每轮只是重新输出一段文本，一路空转到
MAX_GOAL_ITERATIONS，最后被记成 `incomplete`。

⚠️ 上面这个「23 条」来自历史 JSONL 轨迹，而那批轨迹本身有落盘缺陷
（带工具的轮次被写成 `tool_calls: []`，见 `task_worker._spawn_trace_writer`），
**数字作废**。这组测试仍然有效 —— 它们验证的是**分类逻辑**，用假对象
构造轨迹，不依赖历史文件；只是别再用那个数字说明「问题有多大」。

这让两类完全不同的问题在数据里长得一样：
    - 真的不会做 → 需要更好的模型/提示
    - 没有合法的停下方式 → 需要补出口（见 goal_complete(status='blocked')）
把后者记成 `stalled`，两者才分得开；而且省掉的是十几轮纯文本 token。

## 这些测试怎么做到不花 API 钱

`_run_goal_eval` 只依赖 runtime 的四个面：goal / context / conv_mem / flow。
用假对象把「模型行为」写成脚本，就能精确复现每种终止路径。
"""

from __future__ import annotations

import pytest

from evals.metrics import MetricsCollector, TaskReport, summarize
from evals.run_eval import MAX_EMPTY_ROUNDS, MAX_GOAL_ITERATIONS, _run_goal_eval


class _FakeConvMem:
    def __init__(self):
        self.messages: list[dict] = []

    def add_message(self, msg):
        self.messages.append(msg)


class _FakeLedger:
    dirty = False
    ever_green = False
    nudged = False


class _FakeFlow:
    """每一轮调用 `script(round_index)` 决定本轮做什么。

    script 返回 None 表示「这一轮什么都没做」（纯文本）；
    返回 ("tool",) 表示调了一次工具；返回 (action, payload) 表示正常返回。

    重要：轨迹必须和真实链路一样走 begin_step/end_step —— stalled 判据就是
    从 mc.trace 的尾部读的，用 record_tool_call 计数是测不到的
    （那正是第一版实现抓不到空转的原因）。
    """

    def __init__(self, mc, script):
        self.mc = mc
        self.script = script
        self.last_steps = 2
        self.rounds = 0

    def _text_round(self):
        self.mc.begin_step(self.rounds, content="I think I am done.")
        self.mc.end_step()

    def run(self, _input, max_steps=None):
        i = self.rounds
        self.rounds += 1
        act = self.script(i)
        if act == "tool":
            self.mc.begin_step(i, content="working")
            self.mc.record_tool_result_step("read", f'{{"path": "f{i}.py"}}',
                                            False, True, "file content")
            self.mc.record_tool_call("read", {"path": f"f{i}.py"}, is_error=False)
            self.mc.end_step()
            return "chat", {"content": "thinking"}
        if act is None:
            self._text_round()
            return "chat", {"content": "I think I am done."}
        if act == "spin":
            # 复刻真实空转：**同一次** flow.run 里连续说 N 轮话，一个字都不动手
            for _ in range(4):
                self._text_round()
            return "chat", {"content": "still talking"}
        self._text_round()
        action, payload = act
        return action, payload


class _FakeRuntime:
    def __init__(self, mc, script, goal_outcome=None):
        from agent.create_agent import GoalState

        self.goal = GoalState()
        self.goal.outcome = goal_outcome
        self.context = {"verify_ledger": _FakeLedger(), "_ask_counter": {"count": 0}}
        self.conv_mem = _FakeConvMem()
        self.flow = _FakeFlow(mc, script)
        self._checkpoint_dir = None
        self.executor = type("E", (), {"replay_cache": {}})()


def _run(script, goal_outcome=None):
    mc = MetricsCollector()
    rt = _FakeRuntime(mc, script, goal_outcome)
    return _run_goal_eval(rt, "fix the bug", mc), rt, mc


# ---------------------------------------------------------------------------
# 空转
# ---------------------------------------------------------------------------

def test_no_tool_calls_for_n_rounds_is_stalled():
    result, rt, _ = _run(lambda i: None)
    assert result["outcome"] == "stalled"
    # 第 N 轮就停，而不是跑满上限
    assert result["iterations"] == MAX_EMPTY_ROUNDS
    assert result["iterations"] < MAX_GOAL_ITERATIONS


def test_stall_counter_resets_on_any_tool_call():
    """中间只要动过手就不算空转 —— 不能把「想一会儿再干」判成卡死。"""
    def script(i):
        # 空、空、有动作、空、空 ... 永远凑不满连续 N 轮
        return "tool" if i % MAX_EMPTY_ROUNDS == MAX_EMPTY_ROUNDS - 1 else None

    result, _, _ = _run(script)
    assert result["outcome"] == "incomplete", "应跑满迭代上限，而不是被判空转"
    assert result["iterations"] == MAX_GOAL_ITERATIONS


def test_stalled_stops_early_enough_to_matter():
    """判据要能省下绝大部分空转轮次，否则加了等于没加。"""
    result, _, _ = _run(lambda i: None)
    assert result["iterations"] <= MAX_GOAL_ITERATIONS / 4


def test_intra_iteration_spin_is_caught():
    """真实空转发生在**一次** flow.run 内部（连续许多纯文本轮次）。

    第一版实现按「整轮 flow.run 零工具调用」判断，这种形态一条都抓不到 ——
    这条测试就是那个缺陷的回归锁。

    现在第一次 flow.run 结束后先插提醒再给一轮（见 evals/runner/stall_guard.py），
    所以是**两轮**才停：第 1 轮 4 个纯文本轮次触发提醒，第 2 轮还在说
    就终止。多的那一轮代价接近于零 —— 它本来就是要被断掉的。
    """
    result, _, mc = _run(lambda i: "spin")
    assert result["outcome"] == "stalled"
    assert result["iterations"] == 2, "提醒一次之后仍然不动手才停"
    assert len(mc.trace) == 8
    assert result["stall_nudges"] == 1


def test_single_text_round_is_not_stalled():
    """正常收尾也会有一两个纯文本轮次，不能判空转。"""
    def script(i):
        return "tool" if i == 0 else None

    result, rt, _ = _run(script)
    # 第 0 轮干活、第 1 轮纯文本、第 2 轮纯文本…… 到第 3 个连续纯文本才停
    assert result["outcome"] == "stalled"
    assert result["iterations"] == 1 + MAX_EMPTY_ROUNDS


# ---------------------------------------------------------------------------
# 空转干预：接线本身（逻辑单测在 test_stall_guard.py）
# ---------------------------------------------------------------------------
#
# 这一组防的是「模块写好了但没人调用」：stall_guard 的判据全对，可是如果
# driver 没在**正确的时机**把消息塞进 conv_mem、或者塞了不止一次，
# 报告上的 stall_nudges 照样是 0，看起来和「没空转」一模一样。

def _nudges_in(rt) -> list[dict]:
    from evals.runner.stall_guard import STALL_NUDGE

    return [m for m in rt.conv_mem.messages
            if m.get("content") == STALL_NUDGE]


def test_nudge_is_injected_into_the_conversation_before_termination():
    result, rt, _ = _run(lambda i: None)
    assert result["outcome"] == "stalled"
    assert len(_nudges_in(rt)) == 1, "提醒必须真的进对话，不能只计数"
    assert result["stall_nudges"] == 1
    assert _nudges_in(rt)[0]["role"] == "system"


def test_nudge_is_injected_exactly_once_per_streak():
    """一直不动手：提醒一次，然后终止 —— 不能每轮都催一遍。

    每轮都催会让「提醒」退化成提示词的固定前缀，模型不再当它是异常信号，
    而且把一次终止前的最后一次机会变成了 N 次唠叨。
    """
    result, rt, _ = _run(lambda i: None)
    assert len(_nudges_in(rt)) == 1
    assert result["iterations"] == MAX_EMPTY_ROUNDS


def test_healthy_trajectory_never_sees_the_nudge():
    """每轮都干活的任务，一条干预消息都不该出现 —— 基线不能被悄悄换掉。"""
    result, rt, _ = _run(lambda i: "tool")
    assert result["outcome"] == "incomplete"      # 跑满迭代上限
    assert result["stall_nudges"] == 0
    assert _nudges_in(rt) == []


def test_single_text_round_is_never_nudged():
    """1 个纯文本轮次是正常收尾，提醒会把它误判成「你卡住了」。

    轨迹：干活 → 说一段 → 收工（flow 自然结束，goal 被工具关掉）。
    """
    mc = MetricsCollector()
    rt = _FakeRuntime(mc, lambda i: "tool")
    orig_run = rt.flow.run

    def work_then_finish(_input, max_steps=None):
        orig_run(_input, max_steps=max_steps)      # 干一次活
        rt.flow._text_round()                      # 再说一段（尾部 1 轮纯文本）
        rt.goal.active = False
        rt.goal.outcome = "done"
        return "chat", {"content": "done"}

    rt.flow.run = work_then_finish
    result = _run_goal_eval(rt, "x", mc)
    assert result["outcome"] == "done"
    assert result["stall_nudges"] == 0
    assert _nudges_in(rt) == []


def test_progress_resets_the_allowance():
    """动过手之后再空转，应该重新享有**一次**提醒，而不是直接断。"""
    def script(i):
        return "tool" if i % MAX_EMPTY_ROUNDS == MAX_EMPTY_ROUNDS - 1 else None

    result, rt, _ = _run(script)
    assert result["outcome"] == "incomplete"
    assert result["stall_nudges"] > 1, "每次新的连续空转都要有自己的提醒"
    assert len(_nudges_in(rt)) == result["stall_nudges"]


def test_max_steps_branch_does_not_get_the_allowance():
    """一次 flow.run 内部烧光 200 步预算时不加码。

    那不是「多给一轮」（≈1 次 LLM 调用），是再给 200 步。而且这种情况
    已经有正确标签 stalled，再试一次的期望收益撑不起这个成本。
    """
    result, rt, _ = _run(lambda i: ("max_steps", {"content": "cut off"}))
    assert result["outcome"] == "max_steps"
    assert result["stall_nudges"] == 0
    assert _nudges_in(rt) == []


# ---------------------------------------------------------------------------
# 出口工具写下的 outcome 要如实传出去
# ---------------------------------------------------------------------------

def test_done_propagates():
    # goal.active 仍为 True 才会进第二轮；正常收工由工具把 active 置 False
    mc = MetricsCollector()
    rt = _FakeRuntime(mc, lambda i: ("chat", {"content": "ok"}))
    orig_run = rt.flow.run

    def run_and_finish(_input, max_steps=None):
        rt.goal.active = False
        rt.goal.outcome = "done"
        return orig_run(_input, max_steps=max_steps)

    rt.flow.run = run_and_finish
    result = _run_goal_eval(rt, "x", mc)
    assert result["outcome"] == "done"
    assert result["iterations"] == 1, "收工那一轮本身也算一次迭代"


@pytest.mark.parametrize("goal_outcome,reason", [
    ("done_unverified", ""),
    ("blocked", "缺 requests 包，pip 不可用"),
])
def test_tool_outcome_propagates(goal_outcome, reason):
    mc = MetricsCollector()
    rt = _FakeRuntime(mc, lambda i: ("chat", {"content": "ok"}))
    orig_run = rt.flow.run

    def run_and_stop(_input, max_steps=None):
        rt.goal.active = False
        rt.goal.outcome = goal_outcome
        rt.goal.block_reason = reason or None
        return orig_run(_input, max_steps=max_steps)

    rt.flow.run = run_and_stop
    result = _run_goal_eval(rt, "x", mc)
    assert result["outcome"] == goal_outcome
    assert result["block_reason"] == reason


def test_driver_break_wins_over_tool_outcome():
    """预算耗尽/异常退出时不能被旧 outcome 覆盖成 done。"""
    def script(i):
        return ("max_steps", {"content": "cut off"})

    result, _, _ = _run(script)
    assert result["outcome"] == "max_steps"


def test_previous_goal_outcome_is_cleared():
    """交互/复用一个 runtime 时，上一轮留下的 outcome 不能冒充本轮结果。"""
    def script(i):
        return "tool"          # 每轮都干活 → 跑满上限而不是判空转

    result, rt, _ = _run(script, goal_outcome="blocked")
    # 本轮既没调出口工具也没跑完 → 只能是 incomplete，绝不能是 blocked
    assert result["outcome"] == "incomplete"
    assert result["block_reason"] == ""


# ---------------------------------------------------------------------------
# 汇总口径
# ---------------------------------------------------------------------------

def test_summary_splits_new_outcomes():
    """done_unverified / blocked / stalled 在汇总里要能单独看见。"""
    reports = [
        TaskReport(task_id="a", passed=True, outcome="done"),
        TaskReport(task_id="b", passed=True, outcome="done_unverified"),
        TaskReport(task_id="c", passed=False, outcome="stalled"),
        TaskReport(task_id="d", passed=False, outcome="blocked",
                   block_reason="no network"),
    ]
    s = summarize(reports)
    assert s["outcomes"]["done_unverified"] == 1
    assert s["done_unverified_rate"] == pytest.approx(0.25)
    assert s["stalled_rate"] == pytest.approx(0.25)
    assert s["blocked_rate"] == pytest.approx(0.25)


def test_summary_counts_nudges_and_how_many_tasks_needed_them():
    """`stall_nudges` 是次数，`tasks_nudged` 是题数 —— 两者不可互相推断：
    一题反复空转会把次数拉高，但只说明一道题有问题。"""
    s = summarize([
        TaskReport(task_id="a", passed=False, outcome="stalled", stall_nudges=3),
        TaskReport(task_id="b", passed=True, outcome="done"),
    ])
    assert s["stall_nudges"] == 3
    assert s["tasks_nudged"] == 1


def test_task_report_keeps_block_reason():
    r = TaskReport(task_id="d", passed=False, outcome="blocked",
                   block_reason="缺依赖")
    assert r.block_reason == "缺依赖"
