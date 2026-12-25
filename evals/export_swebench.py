"""把 SWE-bench Verified 的 arrow 数据导出成本地 JSONL 文件。

arrow 文件本身是 HF 缓存里的完整序列化数据（500 行、18 列），本脚本把它
落成一行一实例的 JSONL，方便：
  - 人肉浏览 / grep
  - 按难度过滤（如只取「1 小时以内」）
  - 切成固定大小的批次，分批次跑（避免一次性全量）

用法：
    python evals/export_swebench.py                          # 导出全部 500 个
    python evals/export_swebench.py --within-1h              # 只导出 1h 以内（455 个）
    python evals/export_swebench.py --within-1h --batch-size 25   # 切成每份 25 个
    python evals/export_swebench.py --repo django/django     # 只导指定仓库
    python evals/export_swebench.py --out-dir dataset/export

输出目录结构（--batch-size > 0 时）：
    dataset/export/
      summary.json           # 总数 / 难度分布 / 仓库分布
      manifest.json          # 每批的文件名 + 该批 instance_id 列表
      batch_0001.jsonl       # 每行一个实例的完整 JSON
      batch_0002.jsonl
      ...
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import pyarrow.ipc as ipc

from swebench_loader import DIFFICULTY_ORDER, find_arrow_file

# 所有需要导出的列（arrow 里一共 18 列，全部保留，不丢信息）
_ALL_COLUMNS = [
    "instance_id", "repo", "base_commit", "difficulty",
    "problem_statement", "patch", "test_patch",
    "FAIL_TO_PASS", "PASS_TO_PASS",
    "created_at", "environment_setup_commit", "eval_type", "eval_script",
    "hints_text", "image", "log_parser", "version",
]


def load_raw_rows(arrow_path: Path) -> list[dict]:
    """直接读 arrow，返回每行一个 dict（所有列原样保留）。"""
    with ipc.open_stream(str(arrow_path)) as reader:
        table = reader.read_all()
    rows = []
    for i in range(table.num_rows):
        rows.append({c: table.column(c)[i].as_py() for c in table.column_names})
    return rows


def filter_by_difficulty(rows: list[dict], max_difficulty: str | None) -> list[dict]:
    """只保留难度 <= max_difficulty 的实例（按 DIFFICULTY_ORDER 排序值）。"""
    if max_difficulty is None:
        return rows
    cap = DIFFICULTY_ORDER.get(max_difficulty, 3)
    return [r for r in rows if DIFFICULTY_ORDER.get(r.get("difficulty", ""), 3) <= cap]


def write_jsonl(rows: list[dict], path: Path) -> None:
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )


def summarize(rows: list[dict]) -> dict:
    from collections import Counter
    return {
        "n": len(rows),
        "difficulty": dict(Counter(r.get("difficulty", "") for r in rows)),
        "repo": dict(Counter(r.get("repo", "") for r in rows)),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="导出 SWE-bench 数据为 JSONL")
    parser.add_argument("--out-dir", default="dataset/export",
                        help="输出目录（默认 dataset/export）")
    parser.add_argument("--within-1h", action="store_true",
                        help="只导「1 小时以内」难度（<15min + 15min-1h）")
    parser.add_argument("--max-difficulty", default=None,
                        help="难度上限（<15 min fix / 15 min - 1 hour / 1-4 hours / >4 hours）")
    parser.add_argument("--repo", default=None, help="只导指定仓库，如 django/django")
    parser.add_argument("--batch-size", type=int, default=0,
                        help="每批实例数；0 表示不分批，写单个文件")
    parser.add_argument("--instance-ids", action="store_true",
                        help="manifest 里记录每批的 instance_id 列表（方便回查）")
    args = parser.parse_args()

    arrow_path = find_arrow_file()
    if arrow_path is None:
        raise SystemExit("未找到 arrow 文件（dataset/swebench/**/*.arrow）")

    rows = load_raw_rows(arrow_path)

    # 难度过滤：--within-1h 等价于 max_difficulty = "15 min - 1 hour"
    max_diff = args.max_difficulty
    if args.within_1h:
        max_diff = "15 min - 1 hour"
    rows = filter_by_difficulty(rows, max_diff)

    if args.repo:
        rows = [r for r in rows if r.get("repo") == args.repo]

    # 稳定排序，保证分批结果可复现
    rows.sort(key=lambda r: (r.get("instance_id", ""),))

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    summary = summarize(rows)
    manifest: dict = {"n": len(rows), "batches": []}

    if args.batch_size > 0:
        for i in range(0, len(rows), args.batch_size):
            chunk = rows[i:i + args.batch_size]
            batch_no = i // args.batch_size + 1
            fname = f"batch_{batch_no:04d}.jsonl"
            write_jsonl(chunk, out_dir / fname)
            entry = {"file": fname, "n": len(chunk)}
            if args.instance_ids:
                entry["instance_ids"] = [r["instance_id"] for r in chunk]
            manifest["batches"].append(entry)
        print(f"导出 {len(rows)} 个实例 → {len(manifest['batches'])} 批（每批 {args.batch_size} 个）")
    else:
        write_jsonl(rows, out_dir / "instances.jsonl")
        manifest["batches"].append({"file": "instances.jsonl", "n": len(rows)})
        print(f"导出 {len(rows)} 个实例 → {out_dir / 'instances.jsonl'}")

    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"难度分布: {summary['difficulty']}")
    print(f"仓库分布: {summary['repo']}")
    print(f"已写 summary.json / manifest.json 到 {out_dir}")


if __name__ == "__main__":
    main()
