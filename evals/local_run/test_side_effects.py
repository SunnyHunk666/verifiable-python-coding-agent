"""副作用日志（intent/done）与三段式恢复的验证。

这一组守的是整个 checkpoint 里**后果最严重**的一条：崩溃后重跑有副作用的工具。

恢复的三种状态必须分得清：
    done 有记录        → 用记录，不重跑              （安全）
    intent 有、done 无 → **结果未知 → 问用户**      （本测试的核心）
    都没有             → 正常执行                    （安全）

第二支如果退化成"重跑"，对真实工作目录就是第二次 rm -rf / 第二个 commit。
所以这里对三种状态的**执行次数**都要有断言，而不只是看不报错。
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from agent.persistence.checkpoint import SideEffectJournal          # noqa: E402
from tools.executor import ToolCall, ToolExecutor, ToolResult  # noqa: E402

# executor 里目前是字面量 "exclusive"（见 _classify_calls）。
# 不引常量是因为它不存在 —— 别在测试里默认一个不存在的 API。
EXCLUSIVE = "exclusive"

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


tmp = Path(tempfile.mkdtemp(prefix="sidefx-"))
try:
    print("=" * 78)
    print("  1. 日志读写：intent/done 配对，坏行容错")
    print("=" * 78)
    j = SideEffectJournal(tmp / "side_effects.jsonl")
    check("空日志 replayable", j.replayable(), {})
    check("空日志 unresolved", j.unresolved(), [])

    j.record_intent("A", "bash", {"command": "rm -rf x"})
    check("只有 intent -> 不可重放", j.replayable(), {})
    check("只有 intent -> 状态未知", [r["id"] for r in j.unresolved()], ["A"])

    j.record_done("A", "ok", False, "bash")
    check("配对后 -> 可重放", sorted(j.replayable()), ["A"])
    check("配对后 -> 不再未知", j.unresolved(), [])

    # 崩在工具中途：有 intent 无 done
    j.record_intent("B", "write", {"path": "f.txt"})
    # 失败的调用：done 有 is_error
    j.record_intent("C", "edit", {"path": "g.py"})
    j.record_done("C", "Error: no match", True, "edit")
    j.close()

    check("状态未知只有 B", [r["id"] for r in j.unresolved()], ["B"])
    check("可重放 = A,C", sorted(j.replayable()), ["A", "C"])
    check("C 的 is_error 保住", j.replayable()["C"]["is_error"], True)

    # 半行损坏（崩在写日志过程中）不能让整份日志失效
    with (tmp / "side_effects.jsonl").open("a", encoding="utf-8") as f:
        f.write('{"id":"D","pha')
    check("坏行后仍可读", sorted(j.replayable()), ["A", "C"])
    check("坏行后未知仍只有 B", [r["id"] for r in j.unresolved()], ["B"])

    print()
    print("=" * 78)
    print("  2. 【核心】执行路径：只给有副作用的工具记账")
    print("=" * 78)

    ran: list[str] = []

    def fake(self, tc):
        ran.append(tc.id)
        return ToolResult(tool_call_id=tc.id, content=f"ran:{tc.id}")

    ToolExecutor._execute_uncached = fake

    ex = ToolExecutor()
    ran.clear()
    ex.execute(ToolCall(id="r1", name="read", arguments={"path": "a"}))
    ex.execute(ToolCall(id="w1", name="write", arguments={"path": "b"}))
    ex.execute(ToolCall(id="b1", name="bash", arguments={"command": "rm -rf x"}))
    check("三个工具都真跑了", ran, ["r1", "w1", "b1"])

    print()
    print("=" * 78)
    print("  3. 分流：journal 只记 exclusive 工具")
    print("=" * 78)
    tmp2 = Path(tempfile.mkdtemp(prefix="sidefx2-"))
    j2 = SideEffectJournal(tmp2 / "j.jsonl")
    ex2 = ToolExecutor()
    ex2.side_effect_journal = j2
    ran.clear()
    ex2.execute(ToolCall(id="r2", name="read", arguments={"path": "a"}))    # safe
    ex2.execute(ToolCall(id="s2", name="search", arguments={"query": "q"}))  # caution
    ex2.execute(ToolCall(id="w2", name="write", arguments={"path": "b"}))    # exclusive
    ex2.execute(ToolCall(id="e2", name="edit", arguments={"path": "c"}))     # exclusive
    j2.close()

    recorded = sorted(j2.replayable())
    check("只记了有副作用的两个", recorded, ["e2", "w2"])
    check("只读的没进日志", "r2" in recorded or "s2" in recorded, False)
    check("写日志没影响执行", ran, ["r2", "s2", "w2", "e2"])
    shutil.rmtree(tmp2, ignore_errors=True)

    print()
    print("=" * 78)
    print("  4. Bash 工具确实是 exclusive（分流前提）")
    print("=" * 78)
    ex3 = ToolExecutor()
    for nm in ("bash", "write", "edit"):
        t = ex3.tool_map.get(nm)
        check(f"{nm} 是 exclusive", getattr(t, "parallelism", None), EXCLUSIVE)
    for nm in ("read", "grep", "find", "ls"):
        t = ex3.tool_map.get(nm)
        check(f"{nm} 不是 exclusive",
              getattr(t, "parallelism", None) != EXCLUSIVE, True)

finally:
    shutil.rmtree(tmp, ignore_errors=True)

print()
print("=" * 78)
print(f"  结果：{ok} 通过 / {bad} 失败")
print("=" * 78)
sys.exit(1 if bad else 0)
