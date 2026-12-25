"""三段式恢复：端到端验证「该重跑的跑、该跳过的跳、该问的必须问」。

test_side_effects.py 验的是**日志本身**读得对；这一组验的是**恢复逻辑**
拿到日志之后做的决定对不对 —— 两者都可能单独正确，接起来却错。

对应实现：agent/create_agent.py 的 _resolve_unknown_side_effects()
                + enable_checkpoint() 里的合并/截断/计数回灌

    done 有记录        → replay_cache 命中 → 不执行，用旧结果
    intent 有、done 无 → 问用户；y=重跑 / n=跳过 / 答不了=跳过且记不确定
    都没有             → 正常执行

判定标准统一用 **executor 实际执行了哪些 id**，而不是「有没有报错」。
"""
from __future__ import annotations

from contextlib import ExitStack
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from agent.persistence.checkpoint import CheckpointStore, SideEffectJournal  # noqa: E402
from agent.confirm import Confirmer, set_confirmer                # noqa: E402
from tools.executor import ToolCall, ToolResult                   # noqa: E402

ok = bad = 0
runtime_cleanup = ExitStack()


def check(label: str, got, want) -> None:
    global ok, bad
    if got == want:
        ok += 1
        print(f"  ✅ {label:46} {got}")
    else:
        bad += 1
        print(f"  ❌ {label:46}")
        print(f"       期望: {want}")
        print(f"       实际: {got}")


# ---------------------------------------------------------------------------
# 用真 runtime，但把「构建 agent」这一步换成最小替身 —— 真实的 _build_agent
# 要读 memory/、规则、system prompt，测恢复逻辑不需要它们，带上只会让
# 失败原因变得含糊（到底是恢复错了还是记忆初始化炸了）。
# ---------------------------------------------------------------------------

from agent.confirm import ConfirmResult  # noqa: E402


class FakeConvMem:
    """提供恢复用到的消息、游标和会话摘要。"""

    def __init__(self, messages=None):
        self.messages = list(messages or [])
        self._summary = None

    def truncate(self, keep: int) -> None:
        if keep < 0:
            keep = 0
        self.messages = self.messages[:keep]
        print(f"[Checkpoint] 历史截断：保留前 {len(self.messages)} 条")


class FakeFlow:
    def __init__(self):
        self.on_step = None


def make_runtime(cwd: Path):
    """造一个够用的 AgentRuntime 替身，复用真实的恢复方法。"""
    from agent.create_agent import AgentRuntime, GoalState
    from core.context import RuntimeContext
    from tools.executor import ToolExecutor
    from tools.verification.run_tests import VerifyLedger

    rt = AgentRuntime.__new__(AgentRuntime)      # 绕过 __init__ 的重依赖
    rt.goal = GoalState()
    rt.context = RuntimeContext(cwd=cwd, verify_ledger=VerifyLedger())
    rt.executor = ToolExecutor()
    rt.conv_mem = FakeConvMem()
    rt.flow = FakeFlow()
    rt.checkpoint_dir = None
    rt.resumed_step = 0
    rt._counter_baseline = {}
    rt._uncertain_calls = []
    rt._journal = None
    runtime_cleanup.callback(lambda: rt._journal and rt._journal.close())
    return rt


RAN: list[str] = []


def patch_execute():
    """记录真被执行过的 id，并返回假结果。"""
    from tools.executor import ToolExecutor

    def fake_uncached(self, tc):
        RAN.append(tc.id)
        return ToolResult(tool_call_id=tc.id, content=f"executed:{tc.id}",
                          is_error=False)

    ToolExecutor._execute_uncached = fake_uncached


patch_execute()

tmp = Path(tempfile.mkdtemp(prefix="recovery-"))
try:
    # =====================================================================
    print("=" * 80)
    print("  1. done 有记录 → 用记录，不重跑")
    print("=" * 80)
    d1 = tmp / "c1"
    st = CheckpointStore(d1 / "checkpoint.json")
    j = SideEffectJournal(d1 / "side_effects.jsonl")
    j.record_intent("call_w", "write", {"path": "a.py"})
    j.record_done("call_w", "已写入 a.py", False, "write")
    j.close()
    st.save({"step": 4, "messages_len": 0, "done_tool_calls": {}, "counters": {}})

    rt = make_runtime(d1)
    rt.enable_checkpoint(d1)
    RAN.clear()
    res = rt.executor.execute(ToolCall(id="call_w", name="write",
                                       arguments={"path": "a.py"}))
    check("没有重跑", RAN, [])
    check("拿到的是快照里的结果", res.content, "已写入 a.py")
    check("replayed 记了一笔", rt.executor.replayed, ["call_w"])

    # =====================================================================
    print()
    print("=" * 80)
    print("  2. 【核心】intent 有、done 无 → 问用户；答 y → 重跑")
    print("=" * 80)
    d2 = tmp / "c2"
    st2 = CheckpointStore(d2 / "checkpoint.json")
    j2 = SideEffectJournal(d2 / "side_effects.jsonl")
    j2.record_intent("call_rm", "bash", {"command": "rm -rf build/"})
    j2.close()                                     # 崩在这里：没有 done
    st2.save({"step": 7, "messages_len": 0, "done_tool_calls": {}, "counters": {}})

    asked: list[str] = []

    def answer_yes(req):
        asked.append(req.kind)
        return "y"                       # prompt_fn 返回**用户输入的字符串**

    set_confirmer(Confirmer(prompt_fn=answer_yes, interactive=True))
    rt2 = make_runtime(d2)
    rt2.enable_checkpoint(d2)
    check("问了用户一次", asked, ["checkpoint_unknown"])
    check("没记成不确定", rt2._uncertain_calls, [])

    RAN.clear()
    res2 = rt2.executor.execute(ToolCall(id="call_rm", name="bash",
                                         arguments={"command": "rm -rf build/"}))
    check("→ 真的重跑了一次", RAN, ["call_rm"])
    check("结果来自本次执行", res2.content, "executed:call_rm")

    # =====================================================================
    print()
    print("=" * 80)
    print("  3. 答 n → 跳过，不重跑，并记入不确定")
    print("=" * 80)
    d3 = tmp / "c3"
    st3 = CheckpointStore(d3 / "checkpoint.json")
    j3 = SideEffectJournal(d3 / "side_effects.jsonl")
    j3.record_intent("call_rm", "bash", {"command": "rm -rf build/"})
    j3.close()
    st3.save({"step": 7, "messages_len": 0, "done_tool_calls": {}, "counters": {}})

    set_confirmer(Confirmer(prompt_fn=lambda req: "n", interactive=True))
    rt3 = make_runtime(d3)
    rt3.enable_checkpoint(d3)
    check("记入不确定", [r["id"] for r in rt3._uncertain_calls], ["call_rm"])

    RAN.clear()
    res3 = rt3.executor.execute(ToolCall(id="call_rm", name="bash",
                                         arguments={"command": "rm -rf build/"}))
    check("→ 没有重跑", RAN, [])
    check("→ 返回的是占位说明", "结果未知" in res3.content, True)

    # =====================================================================
    print()
    print("=" * 80)
    print("  4. 非交互环境（答不了）→ 保守跳过，且绝不重跑")
    print("=" * 80)
    d4 = tmp / "c4"
    st4 = CheckpointStore(d4 / "checkpoint.json")
    j4 = SideEffectJournal(d4 / "side_effects.jsonl")
    j4.record_intent("call_commit", "git_commit", {"message": "x"})
    j4.close()
    st4.save({"step": 9, "messages_len": 0, "done_tool_calls": {}, "counters": {}})

    set_confirmer(Confirmer(interactive=False))     # 拿不到答复
    rt4 = make_runtime(d4)
    rt4.enable_checkpoint(d4)
    check("拿不到答复也记入不确定", [r["id"] for r in rt4._uncertain_calls],
          ["call_commit"])

    RAN.clear()
    rt4.executor.execute(ToolCall(id="call_commit", name="git_commit",
                                  arguments={"message": "x"}))
    check("→ 没有重跑（保守）", RAN, [])

    # =====================================================================
    print()
    print("=" * 80)
    print("  5. 确认回调自己抛异常 → 视为答不了 → 不重跑")
    print("=" * 80)
    d5 = tmp / "c5"
    st5 = CheckpointStore(d5 / "checkpoint.json")
    j5 = SideEffectJournal(d5 / "side_effects.jsonl")
    j5.record_intent("call_b", "bash", {"command": "echo x"})
    j5.close()
    st5.save({"step": 2, "messages_len": 0, "done_tool_calls": {}, "counters": {}})

    def boom(req):
        raise RuntimeError("stdin 关了")

    set_confirmer(Confirmer(prompt_fn=boom, interactive=True))
    rt5 = make_runtime(d5)
    rt5.enable_checkpoint(d5)                       # 不该抛出去
    check("异常被吞掉并记为不确定", [r["id"] for r in rt5._uncertain_calls], ["call_b"])

    RAN.clear()
    rt5.executor.execute(ToolCall(id="call_b", name="bash", arguments={}))
    check("→ 没有重跑", RAN, [])

    # =====================================================================
    print()
    print("=" * 80)
    print("  6. 都没有记录 → 正常执行")
    print("=" * 80)
    d6 = tmp / "c6"
    st6 = CheckpointStore(d6 / "checkpoint.json")
    st6.save({"step": 3, "messages_len": 0, "done_tool_calls": {}, "counters": {}})

    set_confirmer(Confirmer(interactive=False))
    rt6 = make_runtime(d6)
    rt6.enable_checkpoint(d6)
    RAN.clear()
    rt6.executor.execute(ToolCall(id="call_new", name="write", arguments={"path": "n"}))
    check("→ 正常执行", RAN, ["call_new"])

    # =====================================================================
    print()
    print("=" * 80)
    print("  7. 冲突时日志优先于 checkpoint.json")
    print("=" * 80)
    d7 = tmp / "c7"
    st7 = CheckpointStore(d7 / "checkpoint.json")
    j7 = SideEffectJournal(d7 / "side_effects.jsonl")
    # 日志说：这个调用其实跑完了，结果是"日志版"
    j7.record_intent("call_x", "write", {})
    j7.record_done("call_x", "日志版结果", False, "write")
    j7.close()
    # 而 checkpoint.json 落后一整轮，记的是"快照版"
    st7.save({"step": 4, "messages_len": 0, "counters": {},
              "done_tool_calls": {"call_x": {"content": "快照版结果", "is_error": False}}})

    rt7 = make_runtime(d7)
    rt7.enable_checkpoint(d7)
    RAN.clear()
    r7 = rt7.executor.execute(ToolCall(id="call_x", name="write", arguments={}))
    check("日志赢（更接近真相）", r7.content, "日志版结果")
    check("没有重跑", RAN, [])

    # =====================================================================
    print()
    print("=" * 80)
    print("  8. 快照里的 is_error 在恢复后保住")
    print("=" * 80)
    d8 = tmp / "c8"
    st8 = CheckpointStore(d8 / "checkpoint.json")
    j8 = SideEffectJournal(d8 / "side_effects.jsonl")
    j8.record_intent("call_e", "edit", {})
    j8.record_done("call_e", "Error: no match found", True, "edit")
    j8.close()
    st8.save({"step": 5, "messages_len": 0, "done_tool_calls": {}, "counters": {}})

    rt8 = make_runtime(d8)
    rt8.enable_checkpoint(d8)
    r8 = rt8.executor.execute(ToolCall(id="call_e", name="edit", arguments={}))
    check("失败的调用恢复后仍是失败", r8.is_error, True)


    # =====================================================================
    print()
    print("=" * 80)
    print("  9. 工作区指纹不符 → 拒绝恢复（状态与现实必须一致）")
    print("=" * 80)
    import os
    d9 = tmp / "c9"
    st9 = CheckpointStore(d9 / "checkpoint.json")
    j9 = SideEffectJournal(d9 / "side_effects.jsonl")
    j9.record_intent("call_w", "write", {"path": "a.py"})
    j9.record_done("call_w", "上一次跑出来的结果", False, "write")
    j9.close()
    # 关键：快照里记的指纹和**当前** cwd 不一致
    st9.save({"step": 6, "messages_len": 0, "done_tool_calls": {},
              "counters": {}, "workspace": r"D:\some\other\place|123"})

    set_confirmer(Confirmer(interactive=False))
    rt9 = make_runtime(d9)
    rt9.enable_checkpoint(d9)
    check("拒绝恢复：起点归零", rt9.resumed_step, 0)
    check("拒绝恢复：没有灌重放缓存", rt9.executor.replay_cache, {})

    RAN.clear()
    r9 = rt9.executor.execute(ToolCall(id="call_w", name="write",
                                       arguments={"path": "a.py"}))
    check("→ 这次真的执行了", RAN, ["call_w"])
    check("→ 拿到的是本次结果，不是上次的", r9.content, "executed:call_w")

    # 反面：指纹一致时必须恢复（别把功能一起关掉）
    d10 = tmp / "c10"
    st10 = CheckpointStore(d10 / "checkpoint.json")
    j10 = SideEffectJournal(d10 / "side_effects.jsonl")
    j10.record_intent("call_v", "write", {})
    j10.record_done("call_v", "有效的旧结果", False, "write")
    j10.close()
    rt_probe = make_runtime(d10)
    print("  当前指纹 =", rt_probe._workspace_fingerprint())
    st10.save({"step": 3, "messages_len": 0, "done_tool_calls": {}, "counters": {},
               "workspace": rt_probe._workspace_fingerprint()})

    rt10 = make_runtime(d10)
    rt10.enable_checkpoint(d10)
    check("指纹一致：恢复生效", rt10.resumed_step, 3)
    RAN.clear()
    r10 = rt10.executor.execute(ToolCall(id="call_v", name="write", arguments={}))
    check("→ 用旧结果，没重跑", (RAN, r10.content), ([], "有效的旧结果"))

finally:
    set_confirmer(None)
    runtime_cleanup.close()
    shutil.rmtree(tmp, ignore_errors=True)

print()
print("=" * 80)
print(f"  结果：{ok} 通过 / {bad} 失败")
print("=" * 80)
sys.exit(1 if bad else 0)
