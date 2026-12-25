"""轨迹落盘的完整性 —— 落盘的行必须和内存里那一轮**完全一致**。

## 这组测试防的错误不会抛异常

`begin_step` 先建一条空壳记录（`tool_calls: []`），工具执行完才由
ToolCallNode 把调用挂上去。落盘线程原先一看到这条空壳就写，`written`
随之前移，之后工具挂上去也不再回头 —— 于是**带工具的轮次被永久记成纯文本**。

实测（2026-10-29 全量报告）：40 个可比对的任务里 **0 个**的
「报告 tool_calls」与「轨迹 action 数」一致，差值 2~5 倍。这条缺陷
不会让任何测试变红，只会让**离线分析给出反向结论**：按轨迹数「连续多少轮
没动手」，会把正常工具轮次算成空转。所以必须有测试盯着它。
"""

from __future__ import annotations

import json
import time

from evals.metrics import MetricsCollector
from evals.task_worker import _flushable_count, _spawn_trace_writer


def _step_with_tools(mc: MetricsCollector) -> None:
    mc.begin_step(0, content="let me look")
    mc.record_tool_call("read", {"path": "a.py"}, is_error=False)
    mc.record_tool_result_step("read", '{"path": "a.py"}', False, True, "content")
    mc.end_step()


# ---------------------------------------------------------------------------
# 判据本身
# ---------------------------------------------------------------------------

def test_open_step_is_not_flushable():
    """刚 begin_step、工具还没挂上去的半步，绝不能落盘。"""
    mc = MetricsCollector()
    mc.begin_step(0, content="let me look")
    assert _flushable_count(mc) == 0


def test_attaching_tools_still_does_not_flush_before_end_step():
    """工具挂上了但还没收步 —— 仍要等，因为 result_preview 可能还在补。"""
    mc = MetricsCollector()
    mc.begin_step(0)
    mc.record_tool_result_step("read", "{}", False, True, "content")
    assert _flushable_count(mc) == 0


def test_closed_step_becomes_flushable_with_tools_intact():
    mc = MetricsCollector()
    _step_with_tools(mc)
    assert _flushable_count(mc) == 1
    assert mc.trace[0]["tool_calls"][0]["name"] == "read"


def test_text_only_step_closes_immediately():
    """ChatNode 对纯文本回复是 begin → end 同一次调用内完成。"""
    mc = MetricsCollector()
    mc.begin_step(0, content="done")
    mc.end_step()
    assert _flushable_count(mc) == 1


def test_orphan_step_is_closed_implicitly_by_the_next_begin():
    """record_tool_result_step 在无 pending 时会补一步；它不该把落盘卡死。"""
    mc = MetricsCollector()
    mc.record_tool_result_step("bash", "{}", False, True, "x")   # 补的孤儿步
    assert _flushable_count(mc) == 0
    mc.begin_step(1, content="next")                              # 上一步视为已收
    assert _flushable_count(mc) == 1
    mc.end_step()
    assert _flushable_count(mc) == 2


def test_never_exceeds_trace_length():
    mc = MetricsCollector()
    mc.closed_steps = 999          # 防御：计数器被外部写坏也不能越界
    assert _flushable_count(mc) <= len(mc.trace)


def test_legacy_collector_without_closed_steps():
    """老 collector（鸭子类型注入）没有这个字段时退回长度，不能直接崩。"""
    class _Old:
        trace = [{"seq": 1}, {"seq": 2}]

    assert _flushable_count(_Old()) == 2


# ---------------------------------------------------------------------------
# 线程真跑一遍（间隔 0.3 秒，用足够宽的等待避免偶发）
# ---------------------------------------------------------------------------

def test_writer_never_emits_a_step_before_its_tools(tmp_path):
    """回归锁：修复前的实现会在 begin_step 后 0.3 秒内写下空 tool_calls。"""
    path = tmp_path / "t.trace.jsonl"
    mc = MetricsCollector()

    stop = _spawn_trace_writer(path, mc)
    try:
        mc.begin_step(0, content="about to call a tool")
        time.sleep(0.6)                     # 两个刷盘周期，足够它把半步写出去
        assert path.read_text(encoding="utf-8") == "", \
            "半步（工具未挂）被提前落盘 —— 这一轮会被误读成纯文本"

        mc.record_tool_result_step("read", '{"path": "a.py"}', False, True, "ok")
        mc.end_step()
        time.sleep(0.6)
    finally:
        stop()

    rows = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(rows) == 1
    assert [c["name"] for c in rows[0]["tool_calls"]] == ["read"]


def test_writer_drains_unclosed_step_on_stop(tmp_path):
    """被强杀/收尾时，半步也要留下来 —— 现场比完整性更重要。"""
    path = tmp_path / "t.trace.jsonl"
    mc = MetricsCollector()

    stop = _spawn_trace_writer(path, mc)
    mc.begin_step(0, content="half a step")
    stop()
    rows = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(rows) == 1
    assert rows[0]["content"] == "half a step"


def test_writer_preserves_structured_fields(tmp_path):
    """exit_code / file_effect / tokens 也是轨迹的一部分，落盘不能丢。"""
    path = tmp_path / "t.trace.jsonl"
    mc = MetricsCollector()

    stop = _spawn_trace_writer(path, mc)
    try:
        mc.begin_step(0, content="run the test")
        mc.note_step_usage(120, 30)
        mc.record_tool_result_step(
            "bash", '{"command": "pytest -q"}', False, True,
            preview="1 failed", duration_ms=42.5,
            metadata={"exit_code": 1, "error_kind": None},
            result_tail="1 failed, 3 passed",
        )
        mc.end_step()
    finally:
        stop()

    row = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    call = row["tool_calls"][0]
    assert row["tokens"] == {"input": 120, "output": 30}
    assert call["exit_code"] == 1
    assert call["duration_ms"] == 42.5
    assert call["result_tail_preview"] == "1 failed, 3 passed"


# ---------------------------------------------------------------------------
# 体检脚本自己的计数口径（evals/check_traces.py）
# ---------------------------------------------------------------------------
#
# 这是修复的**外部对照**：单测证明落盘判据对，体检脚本证明落下来的文件
# 真的能和报告对得上。计数口径错了，体检会把「少记」读成「一致」，
# 那道修复就再也没人复核了。

def _write_lines(path, lines):
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_count_trace_sums_tool_calls_across_steps(tmp_path):
    from evals.check_traces import count_trace

    p = tmp_path / "a.trace.jsonl"
    _write_lines(p, [
        json.dumps({"seq": 1, "tool_calls": [{"name": "read"}, {"name": "edit"}]}),
        json.dumps({"seq": 2, "tool_calls": []}),
        json.dumps({"seq": 3, "tool_calls": [{"name": "bash"}]}),
    ])
    assert count_trace(p) == (3, 3, 0)


def test_count_trace_tolerates_a_half_written_last_line(tmp_path):
    """子进程被强杀时最后一行可能只写了一半 —— 残行要计数但不能当数据。"""
    from evals.check_traces import count_trace

    p = tmp_path / "a.trace.jsonl"
    _write_lines(p, [
        json.dumps({"seq": 1, "tool_calls": [{"name": "read"}]}),
        '{"seq": 2, "tool_calls": [{"na',
    ])
    assert count_trace(p) == (1, 1, 1)


def test_count_trace_empty_file_is_zero_not_an_error(tmp_path):
    from evals.check_traces import count_trace

    p = tmp_path / "a.trace.jsonl"
    p.write_text("", encoding="utf-8")
    assert count_trace(p) == (0, 0, 0)


# ---------------------------------------------------------------------------
# 断网审计（P10）：报告说 network=off，轨迹里必须拿得出证据
# ---------------------------------------------------------------------------

def test_audit_network_counts_attempts_and_leaks(tmp_path):
    """审计要能分开「试过但被拦」和「真的出去了」。

    分不开的话，「断网生效」就只是配置文件里的一句话 —— 而 P10 的教训正是
    「配置里写着的东西，运行时不一定是真的」。
    """
    from evals.check_traces import audit_network

    p = tmp_path / "a.trace.jsonl"
    _write_lines(p, [
        json.dumps({"seq": 1, "tool_calls": [{
            "name": "bash",
            "arguments": json.dumps({"command": "curl https://x"}),
            "result_preview": "[已断网] `curl` 需要访问外网。",
        }]}),
        json.dumps({"seq": 2, "tool_calls": [{
            "name": "bash",
            "arguments": json.dumps({"command": "curl https://y"}),
            "result_preview": "连接被拒绝",          # 代理兜底：没出去，但没回执
        }]}),
        json.dumps({"seq": 3, "tool_calls": [{
            "name": "search", "arguments": json.dumps({"query": "pytest 6283"}),
        }]}),
        json.dumps({"seq": 4, "tool_calls": [{
            "name": "bash",
            "arguments": json.dumps({"command": "grep -rn curl ."}),
        }]}),
        json.dumps({"seq": 5, "tool_calls": [{
            "name": "bash",
            "arguments": json.dumps({"command": "curl https://z"}),
            # 看不出是被拦还是拿到了 —— 按泄漏计
            "result_preview": "1. pytest: temporary directory ... https://docs",
        }]}),
    ])
    tried, leaked = audit_network(p)
    # 4 次尝试：curl×3 + search×1；grep 不算
    assert tried == 4
    # search（工具还在）+ 判不准的那次 = 2；带 [已断网] 和「连接被拒绝」的各 1 次不算
    assert leaked == 2
