"""断点续跑（checkpoint）的端到端验证 —— 不需要 LLM。

覆盖三条最容易写错的路径：
  1. 快照真的原子落盘了，且内容完整（不是截断的 JSON）
  2. 恢复后**位置**对不对（步数 / 消息游标）
  3. **恢复后不重复执行工具** —— 这条最重要，错了就是重复副作用

第 3 条是设计快照时的核心顾虑：退回一轮会重跑那一轮的工具，
write/rm/git commit 跑两次比不恢复更糟。所以必须有断言守住。
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from agent.persistence.checkpoint import CheckpointStore              # noqa: E402
from core.node import Flow, Node                          # noqa: E402
from tools.executor import ToolCall, ToolExecutor, ToolResult  # noqa: E402

ok = bad = 0


def check(label: str, got, want) -> None:
    global ok, bad
    if got == want:
        ok += 1
        print(f"  ✅ {label:44} {got}")
    else:
        bad += 1
        print(f"  ❌ {label:44}")
        print(f"       期望: {want}")
        print(f"       实际: {got}")


print("=" * 78)
print("  1. CheckpointStore 原子落盘 / 读回 / 版本校验")
print("=" * 78)
tmp = Path(tempfile.mkdtemp(prefix="ckpt-test-"))
try:
    store = CheckpointStore(tmp / "checkpoint.json")
    check("不存在时 load()", store.load(), None)

    check("save() 返回值", store.save({"step": 3, "messages_len": 7}), True)
    snap = store.load()
    check("读回 step", snap["step"], 3)
    check("读回 messages_len", snap["messages_len"], 7)
    check("自动补 version", snap["version"], 1)
    check("自动补 ts", isinstance(snap["ts"], float), True)

    # 覆盖写：第二次 save 不该留下两个文件
    store.save({"step": 9, "messages_len": 20})
    check("覆盖后 step", store.load()["step"], 9)
    leftover = [p.name for p in tmp.iterdir() if p.name.startswith(".ckpt-")]
    check("没有残留临时文件", leftover, [])

    # 损坏的 JSON 必须被识别，而不是抛异常
    store.path.write_text("{ 这不是 json", encoding="utf-8")
    check("损坏快照 -> None", store.load(), None)

    # 版本不匹配 -> None（宁可重跑也不按错结构恢复）
    store.path.write_text(json.dumps({"version": 999, "step": 1}), encoding="utf-8")
    check("版本不匹配 -> None", store.load(), None)

    print()
    print("=" * 78)
    print("  2. Flow 的 on_step 钩子：循环边界触发，回调异常不影响主流程")
    print("=" * 78)

    class Ticker(Node):
        def exec(self, payload):
            return ("default", None)   # 自环，逼它撞上限

    t = Ticker()
    t - "default" >> t
    f = Flow(t)
    seen: list[tuple[int, str]] = []
    f.on_step = lambda s, a: seen.append((s, a))
    action, _ = f.run(None, max_steps=4)
    check("撞上限返回", action, "max_steps")
    check("钩子触发次数", len(seen), 5)      # 4 步 + 最后 max_steps 那次
    check("钩子收到步数序列", [s for s, _ in seen], [1, 2, 3, 4, 4])

    # 回调抛异常 -> 主流程照常跑完（快照是旁路，坏了不能拖垮 agent）
    f2 = Flow(t)
    f2.on_step = lambda s, a: (_ for _ in ()).throw(RuntimeError("快照炸了"))
    action2, _ = f2.run(None, max_steps=3)
    check("回调异常仍正常结束", action2, "max_steps")

    print()
    print("=" * 78)
    print("  3. 【核心】重放保护：恢复后不重复执行工具")
    print("=" * 78)

    ex = ToolExecutor()
    ran: list[str] = []

    def _fake(self, tool_call):
        ran.append(tool_call.id)
        return ToolResult(tool_call_id=tool_call.id, content=f"ran:{tool_call.id}")

    # 打桩真实的执行分支，只观察「跑没跑」
    ToolExecutor._execute_uncached = _fake

    c1 = ToolCall(id="call_A", name="read", arguments={"path": "a.txt"})
    c2 = ToolCall(id="call_B", name="write", arguments={"path": "b.txt"})
    c3 = ToolCall(id="call_C", name="bash", arguments={"command": "rm -rf x"})

    r1 = ex.execute(c1)
    r2 = ex.execute(c2)
    check("首次执行 c1", r1.content, "ran:call_A")
    check("首次执行 c2", r2.content, "ran:call_B")
    check("实际跑了 2 次", ran, ["call_A", "call_B"])
    check("total_executed", ex.total_executed, 2)
    check("_last_results 记录了结果", sorted(ex._last_results), ["call_A", "call_B"])

    # ---- 模拟崩溃后恢复：把已完成结果灌进 replay_cache ----
    ex2 = ToolExecutor()
    ex2.replay_cache = {
        "call_A": ToolResult(tool_call_id="call_A", content="ran:call_A"),
        "call_B": ToolResult(tool_call_id="call_B", content="ran:call_B", is_error=True),
    }
    ran.clear()   # 清空观察窗口 —— 恢复后到底跑没跑，只看这个

    ra = ex2.execute(c1)
    rb = ex2.execute(c2)
    rc = ex2.execute(c3)      # 这个没跑过，应该真跑

    check("c1 用的是缓存结果", ra.content, "ran:call_A")
    check("c2 保住了 is_error 位", rb.is_error, True)
    check("重放的调用没有真跑", ran, ["call_C"])   # ← 关键断言
    check("重放计数", sorted(ex2.replayed), ["call_A", "call_B"])
    check("total_executed 只算真跑的", ex2.total_executed, 1)
    check("c3 真跑了", rc.content, "ran:call_C")

    print()
    print("=" * 78)
    print("  4. 快照 -> 恢复 全链路（用真实 CheckpointStore）")
    print("=" * 78)

    store2 = CheckpointStore(tmp / "full" / "checkpoint.json")
    # 第一轮：跑两个工具，存快照
    ex3 = ToolExecutor()
    for c in (c1, c2):
        ex3.execute(c)
    store2.save({
        "step": 6,
        "last_action": "chat",
        "messages_len": 12,
        "done_tool_calls": {
            cid: {"content": r.content, "is_error": r.is_error}
            for cid, r in ex3._last_results.items()
        },
    })

    # 第二轮：模拟重启，从快照恢复
    snap2 = store2.load()
    ex4 = ToolExecutor()
    ex4.replay_cache = {
        k: ToolResult(tool_call_id=k, content=v["content"], is_error=v["is_error"])
        for k, v in snap2["done_tool_calls"].items()
    }
    ran.clear()
    check("恢复的步数", snap2["step"], 6)
    check("恢复的消息游标", snap2["messages_len"], 12)
    ex4.execute(c1)
    ex4.execute(c2)
    check("全链路：两个都没重跑", ran, [])
    check("恢复后可继续新调用", ex4.execute(c3).content, "ran:call_C")

finally:
    shutil.rmtree(tmp, ignore_errors=True)

print()
print("=" * 78)
print("  5. 【回归】计数回灌：基线 + 增量，且 token 不重复计数")
print("=" * 78)
# 修复的 bug：快照里 counters 写了但没人读，续跑后计数从 0 重算（静默低估）。
# 修的时候又踩了一个坑：token 的源（llm 累加器）在恢复时已被抬到基线，
# 若再加一次基线就重复计数（实测 3500 而非 2000）。这两条都得守住。

tmp2 = Path(tempfile.mkdtemp(prefix="cnt-test-"))
try:
    from core.llm_client import get_client

    class FakeRuntime:
        """只测 _counters/_restore_counters 的逻辑，不建真 agent。"""
        from agent.create_agent import AgentRuntime as _AR
        _counters = _AR._counters
        _restore_counters = _AR._restore_counters

        def __init__(self):
            self._counter_baseline = {}
            self.context = None
            class _E:
                total_executed = 0
                replayed = []
            self.executor = _E()

    # ---- 单跑：基线为空，行为必须与修复前一致 ----
    rt = FakeRuntime()
    check("新 runtime 基线为空", rt._counter_baseline, {})
    rt.executor.total_executed = 4
    client = get_client()
    client.reset_tokens()
    client._accumulator.setdefault("m", []).append(
        {"prompt_tokens": 100, "completion_tokens": 20})
    c = rt._counters()
    check("单跑 tool_calls", c["tool_calls"], 4)
    check("单跑 tokens_input", c["tokens_input"], 100)
    check("单跑 tokens_output", c["tokens_output"], 20)

    # ---- 恢复：灌基线后再续跑 ----
    rt2 = FakeRuntime()
    applied = rt2._restore_counters(
        {"tool_calls": 7, "tokens_input": 1500, "tokens_output": 300})
    # 注意：两边都排序后再比。'tool_calls' 字典序在 'tokens_*' **之后**
    # （'l' > 'k'），手写期望值很容易写反 —— 保持 sorted 对 sorted。
    check("生效的恢复字段", sorted(applied),
          sorted(["tool_calls", "tokens_input", "tokens_output"]))

    client.reset_tokens()
    client._accumulator.setdefault("m", []).append(
        {"prompt_tokens": 1500, "completion_tokens": 300})   # 基线已被灌进来
    c2 = rt2._counters()
    check("恢复后立刻读 tool_calls", c2["tool_calls"], 7)
    check("恢复后立刻读 tokens（不得翻倍）", c2["tokens_input"], 1500)
    check("恢复后立刻读 tokens_out", c2["tokens_output"], 300)

    # 续跑期间又产生消耗
    rt2.executor.total_executed += 3
    client._accumulator.setdefault("m", []).append(
        {"prompt_tokens": 500, "completion_tokens": 100})
    c3 = rt2._counters()
    check("续跑后 tool_calls 累加", c3["tool_calls"], 10)
    check("续跑后 tokens 不重复计数", c3["tokens_input"], 2000)
    check("续跑后 tokens_out", c3["tokens_output"], 400)
    check("评测口径 = 完整净消耗",
          get_client().total_tokens(), (2000, 400))

    # ---- iterations 是派生量，不该从快照灌（否则与 trace 长度对不上）----
    rt3 = FakeRuntime()
    rt3._restore_counters({"iterations": 99, "tool_calls": 1})
    check("iterations 不灌基线", rt3._counter_baseline.get("iterations"), None)

    # ---- 坏快照（counters 为空/缺字段）不能把计数写坏 ----
    rt4 = FakeRuntime()
    check("空 counters", rt4._restore_counters({}), {})
    check("空 counters 后基线仍空", rt4._counter_baseline, {})
finally:
    shutil.rmtree(tmp2, ignore_errors=True)

print()
print("=" * 78)
print(f"  结果：{ok} 通过 / {bad} 失败")
print("=" * 78)
sys.exit(1 if bad else 0)
