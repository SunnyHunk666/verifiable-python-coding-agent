"""离线回放 trace，比较「旧死循环检测」和「新周期检测」的触发点。

为什么要有这个脚本：
    改检测器不能只看单测 —— 单测证明「该触发的触发」，不能回答
    「在真实轨迹上会提前多少步、会不会误伤正常任务」。
    这里把已落盘的 trace 逐调用喂给两套检测器，做 before/after 对照，
    不需要重跑 LLM。

口径说明（别过度解读）：
    - 「提前触发」是**潜在**收益：检测器命中 ≠ agent 一定停止，实际响应由
      loop_level 的分级策略决定（L1 提醒 / L2 收敛 / L3 硬断）。
    - 在通过的任务上提前触发，是**疑似误报**，不是确定误报 —— 它可能确实
      在原地转了几圈才绕出来。所以两项分开报，不合并成一个「净收益」。

用法：
    python evals/loop_replay.py evals/reports/traces/<run_id>
    python evals/loop_replay.py <trace.jsonl> --json out.json
    python evals/loop_replay.py <dir> --report evals/reports/eval_xxx.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_EVAL_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _EVAL_DIR.parent
for _p in (_PROJECT_ROOT, _EVAL_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from metrics import MetricsCollector


# ---------------------------------------------------------------------------
# 轨迹读取
# ---------------------------------------------------------------------------

def load_calls(trace_path: Path) -> list[dict]:
    """把 trace JSONL 摊平成按时间顺序的 tool call 列表。

    一步（一个 LLM 轮次）可能包含多个并行调用；检测器看的是调用序列，
    所以这里按数组顺序展开，不按步聚合。
    """
    calls: list[dict] = []
    with trace_path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                step = json.loads(line)
            except json.JSONDecodeError:
                continue
            for c in step.get("tool_calls", []) or []:
                args = c.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {"_raw": args}
                calls.append({
                    "name": c.get("name") or "?",
                    "args": args if isinstance(args, dict) else {"_raw": args},
                    "is_error": bool(c.get("is_error")),
                    "preview": c.get("result_preview"),
                })
    return calls


# ---------------------------------------------------------------------------
# 两套检测器
# ---------------------------------------------------------------------------

def _legacy_detect(mc: MetricsCollector) -> bool:
    """修复前的三信号（原地打转 / 频率重复 / 无进展）。"""
    return mc._exact_loop() or mc._repeat_loop() or mc._no_progress_loop()


def _current_detect(mc: MetricsCollector) -> bool:
    """当前四信号（多一个任意周期）。"""
    return mc.detect_loop()


def _source(mc: MetricsCollector, include_cycle: bool) -> str:
    if mc._no_progress_loop():
        return "no_progress"
    if mc._exact_loop():
        return "exact"
    if mc._repeat_loop():
        return "repeat"
    if include_cycle and mc._cycle_loop():
        return "cycle"
    return "?"


def first_trigger(calls: list[dict], *, legacy: bool) -> tuple[int | None, str]:
    """回放调用序列，返回第几次调用首次触发（1-based）和触发信号。"""
    mc = MetricsCollector()
    for i, c in enumerate(calls, 1):
        mc.record_tool_call(
            c["name"], c["args"], c["is_error"], result_content=c["preview"],
        )
        hit = _legacy_detect(mc) if legacy else _current_detect(mc)
        if hit:
            return i, _source(mc, include_cycle=not legacy)
    return None, ""


# ---------------------------------------------------------------------------
# 单文件 / 目录分析
# ---------------------------------------------------------------------------

def analyze_file(trace_path: Path, passed: bool | None = None) -> dict:
    calls = load_calls(trace_path)
    old_at, old_src = first_trigger(calls, legacy=True)
    new_at, new_src = first_trigger(calls, legacy=False)

    saved = None
    if old_at is not None and new_at is not None:
        saved = max(0, old_at - new_at)
    elif old_at is None and new_at is not None:
        saved = None  # 旧的不触发，新触发：只有潜在收益，步数无法定义

    return {
        "task": trace_path.name.removesuffix(".trace.jsonl"),
        "calls": len(calls),
        "old_trigger_at": old_at,
        "old_source": old_src,
        "new_trigger_at": new_at,
        "new_source": new_src,
        "saved_calls": saved,
        "passed": passed,
        # 通过任务上提前触发 = 疑似误报，单独计数
        "suspect_false_positive": bool(
            passed is True and new_at is not None
            and (old_at is None or new_at < old_at)
        ),
    }


def analyze_dir(trace_dir: Path, report_path: Path | None = None) -> dict:
    passed_map: dict[str, bool] = {}
    if report_path is not None:
        payload = json.loads(report_path.read_text(encoding="utf-8"))
        for t in payload.get("tasks", []):
            passed_map[t["task_id"]] = bool(t.get("passed"))

    rows = []
    for p in sorted(trace_dir.glob("*.trace.jsonl")):
        tid = p.name.removesuffix(".trace.jsonl")
        rows.append(analyze_file(p, passed=passed_map.get(tid)))

    triggered_old = [r for r in rows if r["old_trigger_at"] is not None]
    triggered_new = [r for r in rows if r["new_trigger_at"] is not None]
    earlier = [
        r for r in rows
        if r["old_trigger_at"] is not None and r["new_trigger_at"] is not None
        and r["new_trigger_at"] < r["old_trigger_at"]
    ]
    new_only = [
        r for r in rows
        if r["old_trigger_at"] is None and r["new_trigger_at"] is not None
    ]
    false_pos = [r for r in rows if r["suspect_false_positive"]]

    return {
        "trace_dir": str(trace_dir),
        "n_traces": len(rows),
        "old_triggered": len(triggered_old),
        "new_triggered": len(triggered_new),
        "earlier_than_old": len(earlier),
        "new_only": len(new_only),
        "suspect_false_positives": len(false_pos),
        "total_calls_saved": sum(r["saved_calls"] or 0 for r in earlier),
        "by_new_source": _count_by(triggered_new, "new_source"),
        "rows": rows,
    }


def _count_by(rows: list[dict], key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in rows:
        out[r[key]] = out.get(r[key], 0) + 1
    return out


def _print_summary(res: dict) -> None:
    print("=" * 78)
    print(f"轨迹目录: {res['trace_dir']}")
    print(f"任务数: {res['n_traces']}")
    print(f"旧检测器触发: {res['old_triggered']}　新检测器触发: {res['new_triggered']}")
    print(f"新检测器更早触发: {res['earlier_than_old']}　"
          f"仅新检测器触发: {res['new_only']}　"
          f"疑似误报(通过题上提前触发): {res['suspect_false_positives']}")
    print(f"潜在节省调用数（更早触发的任务求和）: {res['total_calls_saved']}")
    print(f"新检测器触发来源: {res['by_new_source']}")
    print("-" * 78)
    print(f"{'task':38s} {'calls':>5s} {'old':>5s} {'new':>5s} {'saved':>6s} "
          f"{'src':10s} {'passed':>6s}")
    for r in res["rows"]:
        print(f"{r['task'][:38]:38s} {r['calls']:5d} "
              f"{str(r['old_trigger_at'] or '-'):>5s} "
              f"{str(r['new_trigger_at'] or '-'):>5s} "
              f"{str(r['saved_calls'] if r['saved_calls'] is not None else '-'):>6s} "
              f"{(r['new_source'] or '-'):10s} "
              f"{str(r['passed'] if r['passed'] is not None else '-'):>6s}")
    print("=" * 78)


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    ap = argparse.ArgumentParser(description="离线比较新旧死循环检测器")
    ap.add_argument("path", help="trace 目录或单个 .trace.jsonl")
    ap.add_argument("--report", default=None,
                    help="对应的评测报告 JSON（用于标记通过题 / 误报）")
    ap.add_argument("--json", default=None, help="把完整结果写到该 JSON 文件")
    args = ap.parse_args()

    path = Path(args.path)
    report = Path(args.report) if args.report else None
    if path.is_dir():
        res = analyze_dir(path, report)
        _print_summary(res)
    else:
        res = analyze_file(path)
        print(json.dumps(res, ensure_ascii=False, indent=2))

    if args.json:
        Path(args.json).write_text(
            json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入: {args.json}")


if __name__ == "__main__":
    main()
