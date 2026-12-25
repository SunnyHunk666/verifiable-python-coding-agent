"""把「重跑结果」叠加到原报告上，按 task_id 逐条覆盖。

用途：
    某一轮评测里，一部分任务是被**框架墙钟**杀掉的（outcome=timeout，
    token=0），那不是 agent 的能力数据。把这些任务用更大的时间预算重跑，
    再用本脚本把结果合并回主报告 —— 分母不变，仍是最初那批任务。

合并规则（和 merge_report.py 的区别）：
    - **绝不丢任务**：merge_report 会把零 token 的记录整个剔除，续跑后
      分母悄悄变小，通过率被抬高。这里对每个 task_id 都保留一条记录。
    - 重跑记录只有在**真的调用过 LLM**（token > 0）时才覆盖原记录。
      重跑又超时的，保留原记录（结果同为失败，但来源可追溯）。
    - 任务集合以 base 为准；overlay 里多出来的任务不引入，
      否则对比基线的分母会变。

用法：
    python evals/merge_runs.py base.json overlay.json -o merged.json
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_EVALS_DIR = Path(__file__).resolve().parent
for _p in (_PROJECT_ROOT, _EVALS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from metrics import TaskReport, summarize


def _load_payload(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".jsonl":
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
        return {"tasks": rows}
    return json.loads(text)


def _load_rows(path: Path) -> list[dict]:
    return _load_payload(path).get("tasks") or []


def _has_llm_usage(row: dict) -> bool:
    return (row.get("tokens_input") or 0) + (row.get("tokens_output") or 0) > 0


def _to_report(row: dict) -> TaskReport:
    known = {f.name for f in dataclasses.fields(TaskReport)}
    return TaskReport(**{k: v for k, v in row.items() if k in known})


def merge(
    base_rows: list[dict],
    overlay_rows: list[dict],
    *,
    include_unmatched: bool = False,
    overlay_traces_dir: str | None = None,
) -> tuple[list[dict], dict]:
    """返回 (合并后的行, 统计信息)。

    include_unmatched=False（默认）：base 的顺序与任务集合保持不变，
        overlay 里多出来的任务不引入 —— 用于「同任务集的重跑叠加」，
        分母不能因为重跑多跑了几题而变。
    include_unmatched=True：overlay 里 base 没有的任务追加到末尾 ——
        用于「把同一轮拆成多个分片跑完再拼起来」，这里要的正是并集。

    overlay_traces_dir：覆盖进来的记录所属那一次运行的轨迹目录。必须写进
        行里，否则合并报告**无法知道每条记录该去哪个目录找轨迹** ——
        同一题的原始 run 和重跑 run 各有一份同名 trace 文件，
        按任务 id 去猜目录会读到另一份（实测 10371 / 11160 都被读错，
        报告与轨迹的差值看起来像落盘缺陷，其实是找错了文件）。
    """
    overlay = {r.get("task_id"): r for r in overlay_rows if r.get("task_id")}
    merged: list[dict] = []
    replaced: list[str] = []
    kept: list[str] = []
    seen: set[str] = set()

    for row in base_rows:
        task_id = row.get("task_id")
        seen.add(task_id)
        new = overlay.get(task_id)
        if new is not None and _has_llm_usage(new):
            row = dict(new)
            if overlay_traces_dir:
                row["traces_dir"] = overlay_traces_dir
            merged.append(row)
            replaced.append(task_id)
        else:
            merged.append(row)
            if new is not None:
                kept.append(task_id)

    added: list[str] = []
    if include_unmatched:
        for task_id, row in overlay.items():
            if task_id not in seen:
                merged.append(row)
                added.append(task_id)

    return merged, {
        "replaced": replaced,
        "retry_without_usage": kept,
        "added": added,
        "n_base": len(base_rows),
        "n_merged": len(merged),
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="叠加重跑结果到主报告")
    parser.add_argument("base")
    parser.add_argument("overlay")
    parser.add_argument("-o", "--out", required=True)
    parser.add_argument("--include-unmatched", action="store_true",
                        help="把 overlay 里 base 没有的任务也加进来（分片合并用）")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    base_path, overlay_path = Path(args.base), Path(args.overlay)
    base_payload = _load_payload(base_path)
    base_rows = base_payload.get("tasks") or []
    overlay_rows = _load_rows(overlay_path)

    merged_rows, info = merge(
        base_rows, overlay_rows, include_unmatched=args.include_unmatched,
        overlay_traces_dir=(_load_payload(overlay_path).get("meta") or {}).get(
            "traces_dir"),
    )
    reports = [_to_report(r) for r in merged_rows]
    summary = summarize(reports)
    # 配置来源必须跟着合并走：对比脚本靠 summary.settings 判断两臂
    # 模型/thinking 是否一致，丢了就成了「未记录」，差值也无法归因。
    settings = (base_payload.get("summary") or {}).get("settings")
    if settings:
        summary["settings"] = settings
    summary["merged"] = {
        "base": str(base_path),
        "overlay": str(overlay_path),
        "replaced_by_retry": len(info["replaced"]),
        "retry_also_without_usage": len(info["retry_without_usage"]),
    }

    # merged_from 必须跟着走：合并报告横跨多个 run_id，每条记录的轨迹在不同
    # 目录里。丢了它，`check_traces.py` 连「去哪儿找轨迹」都不知道，
    # 只剩人工逐个 --traces-dir 可用 —— 而这正是最容易漏做的一步。
    base_meta = base_payload.get("meta") or {}
    meta = {
        "mode": "merged",
        "n_tasks": len(reports),
        "sources": [str(base_path), str(overlay_path)],
    }
    if base_meta.get("merged_from"):
        meta["merged_from"] = base_meta["merged_from"]
    for key in ("traces_dir", "run_id", "tool_profile"):
        if base_meta.get(key):
            meta.setdefault(key, base_meta[key])

    payload = {
        "meta": meta,
        "summary": summary,
        "tasks": merged_rows,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"合并 {info['n_base']} 条，重跑覆盖 {len(info['replaced'])} 条，"
          f"重跑仍无 token {len(info['retry_without_usage'])} 条，"
          f"新增分片任务 {len(info['added'])} 条")
    print(f"通过 {summary['task_pass_rate']:.1%} -> {out}")


if __name__ == "__main__":
    main()
