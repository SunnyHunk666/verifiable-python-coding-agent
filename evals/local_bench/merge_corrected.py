"""把 local_bench 分片报告合并，并用判分 sidecar 回读修正漏判。

背景：
    60 题那轮的 11/08 报告早于「判分回读」修复。有的任务 agent 改对了、
    判分器也判了 passed，但 agent 进程在写报告前超时/异常，报告里落成了
    passed=false。sidecar（_work/grader/<tid>/agent_grade.json）是判分器当场
    写下的结论，比进程状态可信 —— 超时是进程状态，passed 是任务结论。

这里只做两件事：
    1) 合并分片（按 task_id 去重），保留每片 traces_dir 到 meta.merged_from；
    2) 对 passed=false 的任务回读 sidecar，run_id 对得上且 sidecar passed
       才改成通过，并打上 meta.grade_override 标记，outcome 保持原样。

原始报告不动。输出到新目录，已存在则拒绝覆盖（除非 --force）。

用法：
    py -3 evals/local_bench/merge_corrected.py
    py -3 evals/local_bench/merge_corrected.py --force
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from evals.metrics import TaskReport, summarize  # noqa: E402
from evals.local_bench.bench_task import GRADE_SIDECAR  # noqa: E402

# 原始 60 题报告的分片。
_SHARD_DIR = _PROJECT_ROOT / "evals/reports/local_bench_60_iso"
_SHARD_PATTERN = "eval_*_shard*of*.json"
_OUT_PATH = (_PROJECT_ROOT / "evals/reports/local_bench_60_iso_corrected"
             / "eval_final.json")

# 只保留原报告已有的汇总口径。新版 summarize 多出的闸门/git 字段在
# 这轮报告里根本没采，填 0 会被读成「测了且是 0」，所以不放进来。
_SUMMARY_KEYS = (
    "n_tasks", "task_pass_rate", "loop_rate", "outcomes",
    "done_unverified_rate", "blocked_rate", "stalled_rate",
    "tool_error_rate", "hallucination_rate", "recovery_rate",
    "tool_errors_by_name", "avg_steps", "steps_measured_tasks",
    "steps_unmeasured_tasks", "avg_tool_calls",
    "stall_nudges", "tasks_nudged",
    "completion_nudges", "tasks_completion_nudged",
    "total_tokens_input", "total_tokens_output",
    "tokens_cache_hit", "tokens_cache_miss", "cache_reported_calls",
    "llm_calls", "cache_hit_rate",
)


def _load_shards() -> list[tuple[Path, dict]]:
    paths = sorted(_SHARD_DIR.glob(_SHARD_PATTERN))
    if not paths:
        raise SystemExit(f"没有找到分片报告: {_SHARD_DIR / _SHARD_PATTERN}")
    out = []
    for p in paths:
        data = json.loads(p.read_text(encoding="utf-8"))
        out.append((p, data))
    return out


def _run_id_of(task: dict, shard_meta: dict) -> str:
    """任务自己的轨迹目录优先，其次分片的 run_id。"""
    td = task.get("traces_dir")
    if td:
        return Path(str(td)).name
    return str(shard_meta.get("run_id") or "")


def _tokens_of(task: dict) -> int:
    return int(task.get("tokens_input") or 0) + int(task.get("tokens_output") or 0)


def _apply_sidecar(task: dict, shard_meta: dict, corrections: list) -> None:
    """sidecar 说 passed 而报告说没通过 —— 以 sidecar 为准。"""
    if task.get("passed"):
        return
    tid = task.get("task_id")
    if not tid:
        return
    run_id = _run_id_of(task, shard_meta)
    info = read_grade_info_by_id(tid, run_id)
    if not info or not info.get("passed"):
        return

    meta = task.setdefault("meta", {})
    outcome = task.get("outcome")
    task["passed"] = True
    meta["grade_sidecar_passed"] = True
    meta["grade_override"] = True
    if outcome == "timeout":
        meta["graded_before_timeout"] = True
    elif outcome == "error":
        meta["graded_before_error"] = True
    for key in ("test_files", "agent_touched_test_files", "f2p_counts", "p2p_counts"):
        if info.get(key) is not None:
            meta[key] = info[key]
    reason = str(task.get("grader_reason") or "")
    extra = f"判分回读：sidecar passed=true（run_id={run_id}）"
    if extra not in reason:
        task["grader_reason"] = f"{reason}；{extra}" if reason else extra
    corrections.append({
        "task_id": tid,
        "outcome": outcome,
        "run_id": run_id,
        "reason": info.get("reason"),
    })


def read_grade_info_by_id(task_id: str, run_id: str) -> dict | None:
    """按 task_id 直接定位 sidecar。

    read_grade_info 需要 BenchTask 对象；这里只要路径，避免重建整个沙盒。
    run_id 必须对得上，否则可能是上一次运行留下的旧 sidecar。
    """
    p = (_PROJECT_ROOT / "evals/local_bench/_work/grader" / task_id
         / GRADE_SIDECAR)
    if not p.is_file():
        return None
    try:
        info = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if str(info.get("run_id") or "") != str(run_id or ""):
        return None
    return info


def _dedup(tasks: list[dict]) -> list[dict]:
    """同一 task_id 出现在多片时，保留 token 更多（信息更全）的那条。"""
    best: dict[str, dict] = {}
    for t in tasks:
        tid = t.get("task_id")
        if not tid:
            continue
        cur = best.get(tid)
        if cur is None or _tokens_of(t) > _tokens_of(cur):
            best[tid] = t
    return list(best.values())


def _to_report(task: dict) -> TaskReport:
    """按 TaskReport 的字段名重建；未知字段丢给 meta 之外不管。"""
    fields = TaskReport.__dataclass_fields__
    kwargs = {k: task[k] for k in fields if k in task}
    kwargs["meta"] = task.get("meta") or {}
    return TaskReport(**kwargs)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--force", action="store_true", help="允许覆盖已有输出")
    args = ap.parse_args()

    if _OUT_PATH.exists() and not args.force:
        print(f"输出已存在，拒绝覆盖: {_OUT_PATH}（要覆盖加 --force）")
        return 2

    shards = _load_shards()
    tasks: list[dict] = []
    merged_from = []
    tool_profiles: set[str] = set()
    for path, data in shards:
        tasks.extend(data.get("tasks") or [])
        meta = data.get("meta") or {}
        if meta.get("tool_profile"):
            tool_profiles.add(str(meta["tool_profile"]))
        merged_from.append({
            "path": str(path.relative_to(_PROJECT_ROOT)).replace("\\", "/"),
            "run_id": meta.get("run_id"),
            "traces_dir": meta.get("traces_dir"),
            "n_tasks": len(data.get("tasks") or []),
            "tool_profile": meta.get("tool_profile"),
        })

    before = len(tasks)
    tasks = _dedup(tasks)
    if len(tasks) != 60:
        raise SystemExit(f"去重后应为 60 题，实际 {len(tasks)}（去重前 {before}）")

    kept = {id(t) for t in tasks}
    corrections: list[dict] = []
    for path, data in shards:
        meta = data.get("meta") or {}
        for t in data.get("tasks") or []:
            if id(t) in kept:  # 只处理去重后保留下来的那条
                _apply_sidecar(t, meta, corrections)

    # 分片报告本身没有 settings 字段（只有 meta.tool_profile），
    # 合并不凭空补全模型/沙盒参数。
    report_objs = [_to_report(t) for t in tasks]
    full = summarize(report_objs)
    summary = {k: full[k] for k in _SUMMARY_KEYS if k in full}

    now_passed = sum(1 for t in tasks if t.get("passed"))
    outcomes = Counter(str(t.get("outcome")) for t in tasks)
    passed_by_outcome = Counter(
        str(t.get("outcome")) for t in tasks if t.get("passed")
    )
    rates = {
        str(o): {"n": n, "passed": passed_by_outcome.get(str(o), 0)}
        for o, n in outcomes.items()
    }

    out = {
        "meta": {
            "mode": "local-bench-corrected",
            "n_tasks": len(tasks),
            "group_by": "instance_id",
            "merged_from": merged_from,
            "tool_profile": (
                next(iter(tool_profiles)) if len(tool_profiles) == 1
                else sorted(tool_profiles)
            ),
            "sidecar_readback": True,
            "note": (
                "由 merge_corrected.py 合并 + sidecar 回读；原始分片报告未改动。"
                "passed 以判分器 sidecar 为准；outcome 保持原进程状态，"
                "两者不是一回事。分片报告未记录完整 settings（模型/沙盒参数）。"
            ),
            "corrections": corrections,
        },
        "summary": summary,
        "by_outcome": rates,
        "tasks": tasks,
    }

    _OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    _OUT_PATH.write_text(
        json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    n = len(tasks)
    print(f"写入: {_OUT_PATH}")
    print(f"合并分片: {len(shards)}")
    print(f"任务数: {n}")
    print(f"sidecar 回读修正: {len(corrections)} 个")
    for c in corrections:
        print(f"  + {c['task_id']}  outcome={c['outcome']}  run_id={c['run_id']}")
    print(f"通过: {now_passed}/{n} = {now_passed / n:.2%}")
    print(f"outcome 分布: {dict(outcomes)}")
    print("outcome × passed:")
    for o in sorted(rates):
        r = rates[o]
        print(f"  {o:<12} {r['n']:>2} 题, 通过 {r['passed']}")
    print(f"avg_steps: {summary.get('avg_steps')} "
          f"(可测 {summary.get('steps_measured_tasks')}/"
          f"{n})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
