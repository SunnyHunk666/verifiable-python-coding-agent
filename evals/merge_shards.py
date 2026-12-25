"""把分片跑出来的报告合成一份 —— 分母 = 各片任务之和，一分不少。

## 为什么需要单独一个脚本

58 题串行要 16.8 小时（实测 agent58），所以基线重跑必须分片。但 `run_eval`
的 `--resume` 只能在**同一个** report-dir 里回填进度；4 个进程写同一个
`progress.jsonl` 会交错损坏，所以只能各写各的目录。合并不属于现有任何工具：

    merge_report.py  按来源**去重**，并且**剔除零 token 记录**
                     —— 分片里一次超时就会被悄悄删掉，分母变小、通过率虚高
    merge_runs.py    以 base 的任务集为准，只覆盖同名任务
                     —— 分片之间任务互不相交，一条都合不进来

这个脚本只做一件事：**取并集、校验不重叠、重算汇总**。

## 为什么要校验不重叠

同一题在两片里各跑一次，合并后会被数两遍 —— 分母变大倒还好，但
「一题两跑」里只要有一次通过，通过率就被抬高了，而报告上看不出任何痕迹。
所以重叠直接报错，不猜「以哪片为准」。

用法：
    python evals/merge_shards.py shard0/eval_*.json shard1/eval_*.json ... \
        -o evals/reports/baseline_r2/eval_merged.json
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from datetime import datetime
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_EVALS_DIR = Path(__file__).resolve().parent
for _p in (_PROJECT_ROOT, _EVALS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from metrics import TaskReport, summarize  # noqa: E402

# TaskReport 落盘时 trace 被替换成 trace_steps（体积太大），
# 反向重建时要把这个非字段键扔掉。
_FIELDS = {f.name for f in dataclasses.fields(TaskReport)}


def load_shard(path: Path) -> tuple[dict, dict]:
    """返回 (meta, payload)。payload 是完整报告。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "tasks" not in data:
        raise ValueError(f"{path} 不是 run_eval 报告（缺 tasks）")
    return data.get("meta") or {}, data


def to_report(row: dict) -> TaskReport:
    extra = set(row) - _FIELDS - {"trace_steps"}
    if extra:
        # 只允许 trace_steps 这一个落盘时产生的附加字段；
        # 别的未知键说明报告格式变了，静默丢弃会把字段悄悄清零。
        raise ValueError(f"报告里有未知字段 {sorted(extra)}，拒绝合并")
    return TaskReport(**{k: v for k, v in row.items() if k in _FIELDS})


def merge(paths: list[Path], out: Path) -> dict:
    rows: dict[str, TaskReport] = {}
    # 轨迹条数只存在于报告里（trace 正文落盘时已被剥掉）。重建 TaskReport
    # 时拿不到它，必须从原始行单独带过来，否则合并报告的 trace_steps 全是 0
    # —— 看起来像「每个任务都没跑过一步」。
    trace_steps: dict[str, int] = {}
    overlap: list[str] = []
    shards: list[dict] = []
    settings_seen: list[dict] = []
    profiles: set[str] = set()

    for p in paths:
        meta, payload = load_shard(p)
        shards.append({
            "path": str(p),
            "run_id": meta.get("run_id", ""),
            "traces_dir": meta.get("traces_dir", ""),
            "n_tasks": len(payload["tasks"]),
        })
        profiles.add(str(meta.get("tool_profile", "")))
        s = (payload.get("summary") or {}).get("settings")
        if s:
            settings_seen.append(s)
        for row in payload["tasks"]:
            r = to_report(row)
            if r.task_id in rows:
                overlap.append(r.task_id)
                continue
            rows[r.task_id] = r
            trace_steps[r.task_id] = int(row.get("trace_steps") or 0)

    if overlap:
        # 不自动取一个：重复题会把分母和通过率同时改掉，而且事后看不出来。
        raise SystemExit(
            "分片之间有重复任务，拒绝合并：\n  " + "\n  ".join(sorted(overlap)))

    reports = sorted(rows.values(), key=lambda r: r.task_id)
    summary = summarize(reports)

    # 开关不一致 = 这不是一次可比的基线（比如一片开了收工提醒）。
    uniq = {json.dumps(s, sort_keys=True, ensure_ascii=False) for s in settings_seen}
    if len(uniq) > 1:
        print("⚠️ 各片的 settings 不一致，合并后的数字不可横向比较：")
        for s in settings_seen:
            print("   ", json.dumps(s, ensure_ascii=False))
        summary["settings_mismatch"] = True
    if len(profiles) > 1:
        print(f"⚠️ 各片 tool_profile 不一致：{sorted(profiles)}")
    if settings_seen:
        summary["settings"] = settings_seen[0]

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    tasks_out = []
    for r in reports:
        d = dataclasses.asdict(r)
        # trace 和 run_eval.write_report 一样只留条数：整段流水会把合并报告
        # 撑到几十 MB，而原始轨迹已经按片存在 traces/<run_id>/ 下。
        d["trace_steps"] = trace_steps.get(r.task_id, len(d.pop("trace") or []))
        tasks_out.append(d)

    payload = {
        "meta": {
            "mode": "real",
            "n_tasks": len(reports),
            "group_by": None,
            "stamp": stamp,
            "merged_from": shards,
            # 合并报告横跨多个 run_id，轨迹要按 task 去各片的 traces_dir 找
            "tool_profile": sorted(profiles)[0] if len(profiles) == 1 else "mixed",
        },
        "summary": summary,
        "tasks": tasks_out,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    return payload


def main() -> int:
    ap = argparse.ArgumentParser(description="合并分片评测报告（取并集、查重叠）")
    ap.add_argument("shards", nargs="+", help="各片的 eval_*.json")
    ap.add_argument("-o", "--out", required=True)
    args = ap.parse_args()

    payload = merge([Path(p) for p in args.shards], Path(args.out))
    s = payload["summary"]
    print(f"合并 {len(args.shards)} 片，{payload['meta']['n_tasks']} 题："
          f"通过率 {(s.get('task_pass_rate') or 0) * 100:.1f}%")
    print(f"outcome 分布: {s.get('outcomes')}")
    print(f"已写入: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
