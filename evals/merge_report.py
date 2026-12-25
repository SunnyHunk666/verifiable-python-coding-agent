"""合并多份评测数据，按任务来源分桶出总结可用指标。

为什么要分桶：
  任务有三类来源，混在一起算一个通过率没有意义，也会被评审人问穿：
    1. 基础任务（fix_readme_typo 等）—— 手工构造的通用任务
    2. swe_* 手写任务 —— 从 SWE-bench issue 手工降维，21 个
    3. 生成任务（pytest-dev__pytest-*）—— reduce_pipeline 自动降维，58 个
  分开报才有说服力：「自动降维流水线产出 58 个任务，通过率 X%」是可验证的
  工程成果；把它和手工任务混成一个数字反而是减分项。

去重规则：
  同一 task_id 在多个数据源出现时，优先取「有真实 token 消耗」的那条。
  零 token 的记录（超时/框架异常）如果后来有成功记录，就用成功的覆盖。

用法：
  python evals/merge_report.py                           # 自动发现所有数据源
  python evals/merge_report.py <a.json> <b.jsonl> ...    # 指定数据源
"""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent


def load_json_report(path: Path) -> list[dict]:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    return d.get("tasks", []) if isinstance(d, dict) else []


def load_jsonl(path: Path) -> list[dict]:
    out = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    for line in text.splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def source_of(task_id: str) -> str:
    """按 task_id 判断任务来源。"""
    if task_id.startswith("pytest-dev__") or "__" in task_id and task_id[0].isalpha() and "-" in task_id and task_id.split("__")[0] in ("pytest-dev",):
        return "生成任务（自动降维）"
    if task_id.startswith("swe_"):
        return "手写 SWE 任务"
    return "基础任务"


def is_trustworthy(r: dict) -> bool:
    """判断一条记录是否可信（真的跑了 agent）。

    剔除标准：tokens_input == 0 且 tokens_output == 0。
    零 token 意味着 agent 一次 LLM 都没调用，失败根因在框架层（超时/子进程
    异常），不能算作 agent 的能力数据。历史报告 eval_20260910_182935.json 里
    有 29 条 steps=3/tok=0 的记录，全属于此类，且与同日 progress.jsonl 里
    同一任务的 steps=0 互相矛盾 —— 说明那批数据是坏运行留下的，必须剔除。
    """
    return ((r.get("tokens_input") or 0) + (r.get("tokens_output") or 0)) > 0


def dedup(rows: list[dict]) -> tuple[list[dict], int]:
    """同 task_id 去重：只保留可信记录，可信的里面保留 token 更大的。

    返回 (去重后记录, 被剔除的零token记录数)。
    """
    best: dict[str, dict] = {}
    dropped = 0
    for r in rows:
        tid = r.get("task_id")
        if not tid:
            continue
        if not is_trustworthy(r):
            dropped += 1
            continue
        cur = best.get(tid)
        if cur is None:
            best[tid] = r
            continue
        cur_tok = (cur.get("tokens_input") or 0) + (cur.get("tokens_output") or 0)
        new_tok = (r.get("tokens_input") or 0) + (r.get("tokens_output") or 0)
        if new_tok > cur_tok:
            best[tid] = r
    return list(best.values()), dropped


def stats(rows: list[dict]) -> dict:
    if not rows:
        return {}
    n = len(rows)
    passed = sum(1 for r in rows if r.get("passed"))
    tok_in = sum(r.get("tokens_input") or 0 for r in rows)
    tok_out = sum(r.get("tokens_output") or 0 for r in rows)
    dur = sum(r.get("duration_s") or 0 for r in rows)
    # 合并报告时也要排除 partial：超时题报告里的 steps=0 是占位值
    # （见 metrics._summarize_one）。否则分片一合并，偏差又回来了。
    steps_measured = [
        r for r in rows if not (r.get("meta") or {}).get("metrics_partial")
    ]
    avg_steps = (
        sum(r.get("steps") or 0 for r in steps_measured) / len(steps_measured)
        if steps_measured else None
    )
    tcs = [r.get("tool_calls") or 0 for r in rows]
    loops = sum(1 for r in rows if r.get("loop_detected"))
    toolerr = sum(r.get("tool_errors") or 0 for r in rows)
    task_with_toolerr = sum(1 for r in rows if (r.get("tool_errors") or 0) > 0)
    halluc = sum(1 for r in rows if r.get("hallucinated_tools"))
    return {
        "n": n,
        "passed": passed,
        "pass_rate": passed / n,
        "avg_steps": avg_steps,
        "steps_measured_tasks": len(steps_measured),
        "steps_unmeasured_tasks": n - len(steps_measured),
        "avg_tool_calls": sum(tcs) / n,
        "avg_duration_s": dur / n,
        "total_duration_s": dur,
        "tok_in": tok_in,
        "tok_out": tok_out,
        "avg_tok_in": tok_in / n,
        "loop_tasks": loops,
        "loop_rate": loops / n,
        "tool_errors": toolerr,
        "tool_error_tasks": task_with_toolerr,
        "tool_error_task_rate": task_with_toolerr / n,
        "hallucination_tasks": halluc,
        "hallucination_rate": halluc / n,
    }


def show(title: str, s: dict, detail: bool = True) -> None:
    if not s:
        print(f"\n{title}: 无数据")
        return
    print(f"\n{'=' * 72}")
    print(f"{title}")
    print("=" * 72)
    print(f"  任务数            : {s['n']}")
    print(f"  通过              : {s['passed']}  →  通过率 {s['pass_rate']:.1%}")
    # None = 没有可测的 steps（全是 partial 报告），不能格式化成 0.0。
    steps_text = (
        f"{s['avg_steps']:.1f}" if s.get("avg_steps") is not None else "n/a")
    print(f"  平均步数          : {steps_text}"
          f"   （可测 {s['steps_measured_tasks']} / {s['n']} 题）")
    print(f"  平均工具调用      : {s['avg_tool_calls']:.1f}")
    print(f"  平均耗时          : {s['avg_duration_s']:.0f} s"
          f"   （合计 {s['total_duration_s']/3600:.1f} h）")
    print(f"  Token 输入        : {s['tok_in']:,}   （平均 {s['avg_tok_in']:,.0f}/任务）")
    print(f"  Token 输出        : {s['tok_out']:,}")
    print(f"  死循环任务        : {s['loop_tasks']}  →  死循环率 {s['loop_rate']:.1%}")
    print(f"  工具错误          : {s['tool_errors']} 次，涉及 {s['tool_error_tasks']} 个任务"
          f"  →  {s['tool_error_task_rate']:.1%}")
    print(f"  工具幻觉          : {s['hallucination_tasks']} 个任务"
          f"  →  {s['hallucination_rate']:.1%}")


def main() -> None:
    args = sys.argv[1:]
    rows: list[dict] = []

    if args:
        for a in args:
            p = Path(a)
            rows += load_jsonl(p) if p.suffix == ".jsonl" else load_json_report(p)
    else:
        for p in sorted((_ROOT / "evals/reports").glob("eval_*.json")):
            rows += load_json_report(p)
        prog = _ROOT / "evals/reports/progress.jsonl"
        rows += load_jsonl(prog)
        # 嵌套目录里的历史报告（evals/evals/reports）
        for p in sorted((_ROOT / "evals/evals/reports").glob("eval_*.json")):
            rows += load_json_report(p)
        print(f"自动发现数据源：evals/reports/*.json + progress.jsonl "
              f"+ evals/evals/reports/*.json，共 {len(rows)} 条原始记录")

    rows, dropped = dedup(rows)
    print(f"去重后 {len(rows)} 个唯一任务")
    print(f"剔除零 token 记录（框架层异常，非 agent 数据）：{dropped} 条\n")

    buckets: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        buckets[source_of(r.get("task_id", ""))].append(r)

    for name in ["基础任务", "手写 SWE 任务", "生成任务（自动降维）"]:
        if name in buckets:
            show(name, stats(buckets[name]))

    show("总计", stats(rows))

    # 失败明细
    fails = [r for r in rows if not r.get("passed")]
    if fails:
        print(f"\n{'=' * 72}")
        print(f"失败明细（{len(fails)} 个）")
        print("=" * 72)
        reason_counts = Counter(
            (r.get("grader_reason") or "?")[:60] for r in fails
        )
        for reason, c in reason_counts.most_common():
            print(f"  {c:>3} × {reason}")
        print()
        for r in fails:
            tok = r.get("tokens_input") or 0
            flag = "⚠ 零token(框架层异常，需复核)" if tok == 0 else ""
            print(f"  [FAIL] {r.get('task_id'):<34} steps={r.get('steps')} "
                  f"tok_in={tok} {flag}")

    # 落一份合并报告
    out = _ROOT / "evals/reports/merged_summary.json"
    payload = {
        "by_source": {k: stats(v) for k, v in buckets.items()},
        "total": stats(rows),
        "n_unique": len(rows),
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n合并报告已写入: {out}")


if __name__ == "__main__":
    main()
