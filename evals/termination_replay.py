"""用历史轨迹回放「新的终止分类会怎么判」—— 不重跑 LLM，不花钱。

为什么要有它：
    加 `done_unverified` / `blocked` / `stalled` 改的是**归因口径**而不是模型
    行为，所以不需要再跑一遍 58 题才知道分类对不对。轨迹里已经有判断依据：
      - 有没有一次被闸门拒绝的 goal_complete（`你还不能收工`）
      - 有没有一次真正通过验证的 run_tests（`[验证通过]`）
      - 尾部连续多少个**零工具调用**的 LLM 轮次
    把这三件事数出来，就能回答两个问题：新分类会把多少题从 done/incomplete
    里分出来、以及这些题本来还要空转多少轮。

⚠️ **2026-10-29 晚更正：本脚本对 20261029 之前产生的 trace 给出的 `stalled`
计数不可信。** 当时的落盘线程在 `begin_step` 就写盘，工具的调用还没挂上去，
于是带工具的轮次被记成 `tool_calls: []` —— 而本脚本正是按「尾部连续多少个
零工具调用轮次」判空转的，会把正常工具轮次算成空转（实测 40 个可比对任务
0 个对得上，差值 2~5 倍）。缺陷已修（见 `evals/tests/test_trace_integrity.py`），
但历史数据修不回来：要么重跑，要么只把这个脚本用于修复后的 trace。
`done_unverified` / `blocked` 两栏不依赖工具计数，不受影响。

口径与误差（写清楚，别当成实测结果）：
    - `green` 取「整条轨迹里出现过一次 [验证通过]」，而账本是按**目标**记录
      并在最后一次验证后仍为 True 的 —— 这里不做时序还原，会略微低估
      done_unverified（早绿后又被改坏的情况会被算成 done）。反向的误判
      （把验证过但记录丢了的算成未验证）需要 run_tests 的**结果**丢失，
      而被丢掉的通常是收工那一步，所以这里风险很小。
    - 历史 trace 可能缺最后一步（刷盘线程退出前排空不及时，已在
      task_worker._spawn_trace_writer 修掉）。所以「有没有调用成功
      goal_complete」不看预览，而从报告的 outcome 推断：driver 的
      break 分支只会产出别的值，`done` 本身就证明工具放行了。
    - `stalled` 只在旧 outcome 不是正常收工时才生效；另外 `max_steps` 若
      是被**纯文本轮次**烧光的，会改判成 stalled（预算不足 vs 失去动作能力
      是两回事）。
    - 回放**不能**反映 blocked 出口的作用：历史上模型没有办法声明卡住，
      被闸门拒绝后卡死的样本只会落进 stalled，而现在的模型多了一条出路。
      所以 `blocked` 一栏在这里恒为 0，是设计如此，不是缺陷。

用法：
    # 单份报告 / 多份报告（多份会合并统计）
    python evals/termination_replay.py evals/reports/failure_rerun/*/eval_*.json \
        --json evals/reports/failure_rerun/termination_replay.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

_EVAL_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _EVAL_DIR.parent
for _p in (_PROJECT_ROOT, _EVAL_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from evals.run_eval import MAX_EMPTY_ROUNDS
from tools.verification.run_tests import GATE_REJECTION_MARKER
# 收工成功的原文
_COMPLETE_MARK = "Goal complete"
# run_tests 判定「真的验证到了行为」的标记（见 tools/verification/run_tests._format）
_GREEN_MARK = "[验证通过]"

# 由 driver 判定的终止原因 —— 回放时原样保留，不做重新分类
_DRIVER_OUTCOMES = {"timeout", "error", "max_steps", "loop_break"}


# ---------------------------------------------------------------------------
# 轨迹读取
# ---------------------------------------------------------------------------

def load_steps(trace_path: Path) -> list[dict]:
    steps = []
    with trace_path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                steps.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return steps


def _iterations_of(steps: list[dict]) -> list[int]:
    """轨迹里出现过的 goal 迭代号（升序）。"""
    seen = {int(s.get("iteration") or 0) for s in steps}
    return sorted(seen)


def classify_trace(steps: list[dict], orig_outcome: str | None) -> dict:
    """按新规则给一条轨迹重新定档。

    返回里同时给出**依据**（nudged / green / completed / tool_less_tail），
    这样表里的每个数字都能被单独核对 —— 一个不可解释的分类没有价值。
    """
    calls = [c for s in steps for c in (s.get("tool_calls") or [])]
    previews = [str(c.get("result_preview") or "") for c in calls]

    nudged = any(GATE_REJECTION_MARKER in p for p in previews)
    completed_recorded = any(_COMPLETE_MARK in p for p in previews)
    green = any(_GREEN_MARK in p for p in previews)

    # 收工成功的那一步常常就是**最后一步**，而历史 trace 的刷盘线程有个
    # 缺陷（退出前排空不及时），最后一次工具调用会被丢掉 —— 于是
    # `Goal complete` 的预览经常不存在（2026-10-29 的 25 条重跑轨迹里
    # 一条都没有）。好在「怎么结束的」报告里已经写死了：outcome=done
    # 而 driver 的 break 分支只会产出别的值，所以 done 本身就证明
    # goal_complete 成功放行了。这里用这条推断补上，并单列字段区分
    # 「记录里看到的」和「推断的」，免得把推断当证据。
    completed = completed_recorded or orig_outcome == "done"

    # 「被闸门拒绝之后再没动过手」—— 不参与分类，只作为设计依据的量化。
    # 这批样本正是「缺一个合法出口」的直接证据：模型被拒绝后既不能收工，
    # 也没有别的事可做，只能在文本里反复表态。
    ref_idx = None
    for i, s in enumerate(steps):
        if GATE_REJECTION_MARKER in json.dumps(s, ensure_ascii=False):
            ref_idx = i
    no_action_after_refusal = bool(
        ref_idx is not None
        and not any(s.get("tool_calls") for s in steps[ref_idx + 1:]))

    # 尾部连续「零工具调用」的 LLM 轮次 —— 与 run_eval._trailing_tool_less_steps
    # 同口径（按轮次，不按 goal 迭代：真实空转发生在一次 flow.run 内部）
    tool_less_tail = 0
    for s in reversed(steps):
        if s.get("tool_calls"):
            break
        tool_less_tail += 1

    stalled = (orig_outcome not in _DRIVER_OUTCOMES
               and not completed
               and tool_less_tail >= MAX_EMPTY_ROUNDS)

    if orig_outcome == "max_steps" and tool_less_tail >= MAX_EMPTY_ROUNDS:
        # 预算被纯文本轮次烧光，不是任务真需要更多步数
        new_outcome = "stalled"
    elif orig_outcome in _DRIVER_OUTCOMES:
        new_outcome = orig_outcome
    elif completed:
        new_outcome = "done_unverified" if (nudged and not green) else "done"
    elif stalled:
        new_outcome = "stalled"
    else:
        new_outcome = orig_outcome or "done"

    return {
        "orig_outcome": orig_outcome,
        "new_outcome": new_outcome,
        "nudged": nudged,
        "green": green,
        "completed": completed,
        "completed_recorded": completed_recorded,
        "no_action_after_refusal": no_action_after_refusal,
        "iterations": len(_iterations_of(steps)),
        "tool_less_tail": tool_less_tail,
        "steps": len(steps),
        "stalled": stalled,
        # 判空转之后本来还要空转多少轮（白烧掉的 LLM 轮次）
        "wasted_rounds": max(0, tool_less_tail - MAX_EMPTY_ROUNDS),
    }


# ---------------------------------------------------------------------------
# 回放
# ---------------------------------------------------------------------------

def replay(report_path: Path) -> dict:
    """回放一份报告。返回口径与 _print 对应，rows 供上层合并。"""
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    run_id = payload.get("meta", {}).get("run_id")
    trace_root = _PROJECT_ROOT / "evals/reports/traces"

    # 有 run_id 才能确定轨迹是哪一次跑的。老报告没有 run_id（run_id 隔离是
    # 后来才加的），只能退回平铺目录 —— 那里会被之后的运行覆盖，
    # 所以这种情况必须**明确标出来**，不能让读者以为是对得上的回放。
    if run_id:
        source = f"traces/{run_id}"
        tp_of = lambda tid: trace_root / str(run_id) / f"{tid}.trace.jsonl"  # noqa: E731
    else:
        source = "traces/（平铺，legacy，可能与报告不是同一次运行）"
        tp_of = lambda tid: trace_root / f"{tid}.trace.jsonl"               # noqa: E731

    rows = []
    for t in payload.get("tasks", []):
        tid = t["task_id"]
        tp = tp_of(tid)
        if not tp.exists():
            continue
        row = classify_trace(load_steps(tp), t.get("outcome"))
        row.update(task_id=tid, passed=bool(t.get("passed")), report=str(report_path))
        rows.append(row)

    return {"report": str(report_path), "trace_source": source, "rows": rows}


def summarize_rows(sources: list[dict]) -> dict:
    rows = [r for s in sources for r in s["rows"]]
    before = Counter(r["orig_outcome"] for r in rows)
    after = Counter(r["new_outcome"] for r in rows)
    return {
        "reports": [s["report"] for s in sources],
        "trace_sources": sorted({s["trace_source"] for s in sources}),
        "n_tasks": len(rows),
        "before": dict(before),
        "after": dict(after),
        "moved": sum(1 for r in rows if r["orig_outcome"] != r["new_outcome"]),
        "stalled_tasks": sum(1 for r in rows if r["new_outcome"] == "stalled"),
        "wasted_rounds_saved": sum(
            r["wasted_rounds"] for r in rows if r["new_outcome"] == "stalled"),
        "done_unverified_passed": sum(
            1 for r in rows
            if r["new_outcome"] == "done_unverified" and r["passed"]),
        # 设计依据：被闸门拒绝后再没动过手的轨迹（缺合法出口的直接证据）
        "refused_tasks": sum(1 for r in rows if r["nudged"]),
        "no_action_after_refusal": sum(
            1 for r in rows if r["no_action_after_refusal"]),
        "rows": rows,
    }


def _print(res: dict) -> None:
    print("=" * 78)
    print(f"报告: {len(res['reports'])} 份")
    for s in res["trace_sources"]:
        print(f"  轨迹来源: {s}")
    print(f"有轨迹的任务: {res['n_tasks']}　终止分类有变化: {res['moved']}")
    print(f"{'':14s}{'原分类':>22s}{'新分类':>22s}")
    keys = sorted(set(res["before"]) | set(res["after"]), key=str)
    for k in keys:
        print(f"  {k:<12s}{res['before'].get(k, 0):>20d}{res['after'].get(k, 0):>20d}")
    print("-" * 78)
    print(f"判为 stalled 的任务: {res['stalled_tasks']}　"
          f"可省空转轮次: {res['wasted_rounds_saved']}")
    print(f"其中 done_unverified 仍然判分通过: {res['done_unverified_passed']}"
          f"　← 这些是「没验证但改对了」，正是该单独看的那批")
    print(f"被闸门拒绝过的任务: {res['refused_tasks']}　"
          f"其中之后再没动过手: {res['no_action_after_refusal']}"
          f"　← blocked 出口要解决的正是这批")
    print("=" * 78)


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    ap = argparse.ArgumentParser(
        description="用历史轨迹回放新的终止分类（可传多份报告）")
    ap.add_argument("report", nargs="+", help="评测报告 JSON（可多份）")
    ap.add_argument("--json", default=None, help="把完整结果写到该 JSON 文件")
    args = ap.parse_args()

    res = summarize_rows([replay(Path(p)) for p in args.report])
    _print(res)
    if args.json:
        Path(args.json).write_text(
            json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入: {args.json}")


if __name__ == "__main__":
    main()
