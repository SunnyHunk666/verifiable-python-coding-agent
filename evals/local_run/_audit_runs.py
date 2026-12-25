"""从 trace 里**全量**盘点问题，而不是只看预设的那两类错误。

为什么需要它（2026-09-14）：
    batch.py 的对照表只数 `File not found: <path>` 里的 unix/url 两类 ——
    那是**改造前就预设好**的目标。但「还有哪些问题需要解决」是个开放问题，
    预设口径看不见预设之外的东西。

    实测教训：上一轮我把「问题可枚举」写进归档，其实只抽测了 3~4 条。
    这个脚本的作用就是**让"全量盘点"变成可重复的动作，而不是靠印象**。

输出四类：
    1. 越界（答案泄漏通道）
    2. 失败的工具调用（按工具 + 错误文案聚类）
    3. Unix 假设残留（/tmp、find /、/c/、绝对路径等）
    4. 步数/超时等结构性信号
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _scan_leak import scan_trace  # noqa: E402

W = 78

# Unix 假设的痕迹：改了 prompt 之后**本该消失**的东西。
# 每条的"判据"要写清楚，否则又会变成"看起来可疑"。
_UNIX_ASSUMPTIONS = [
    ("用 /tmp", re.compile(r"/tmp[/\s\"']")),
    ("从 / 全盘搜", re.compile(r"\bfind\s+/(?:\s|$|\"|')")),
    ("从盘符根搜", re.compile(r"find\s+/?[A-Za-z]:[/\\]\s")),
    ("/c/ 之类挂载路径", re.compile(r"/[a-z]/(?:Users|Windows|Program)")),
]


def _iter_calls(trace: Path):
    """逐条产出 (step_idx, call)。"""
    if not trace.exists():
        return
    for i, line in enumerate(trace.read_text(encoding="utf-8", errors="replace").splitlines()):
        if not line.strip():
            continue
        try:
            step = json.loads(line)
        except json.JSONDecodeError:
            continue
        for call in step.get("tool_calls", []):
            yield i, call


def audit_one(run_dir: Path) -> dict:
    """盘点单次运行。"""
    trace = run_dir / "trace.jsonl"
    metrics_f = run_dir / "metrics.json"
    m = {}
    if metrics_f.exists():
        try:
            m = json.loads(metrics_f.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            m = {}

    fails: list[tuple[str, str]] = []
    unix_hits: list[tuple[str, str, str]] = []   # (类别, 工具, 参数)
    n_calls = 0

    for _, call in _iter_calls(trace):
        n_calls += 1
        name = call.get("name", "?")
        args = (call.get("arguments") or "").replace("\n", " ")

        if call.get("is_error"):
            preview = (call.get("result_preview") or "").replace("\n", " ")[:90]
            fails.append((name, preview))

        for label, rx in _UNIX_ASSUMPTIONS:
            if rx.search(args):
                unix_hits.append((label, name, args[:80]))

    return {
        "task": run_dir.name,
        "n_calls": n_calls,
        "n_fail": len(fails),
        "fails": fails,
        "unix_hits": unix_hits,
        "leaks": scan_trace(trace),
        "outcome": m.get("outcome"),
        "tokens_in": m.get("tokens_input"),
        "duration_s": round(m.get("duration_s", 0) or 0),
        "steps": m.get("steps") or m.get("max_steps_reached"),
        "invalid": (not m.get("tool_calls") and not m.get("tokens_input")),
    }


def _cluster(items: list[str]) -> Counter:
    """把错误文案归一化后聚类 —— 否则同一类错误会散成几十条。"""
    c: Counter = Counter()
    for t in items:
        # 去掉具体路径/数字，只留形态
        norm = re.sub(r"[A-Za-z]:\\[^\s'\"]+", "<路径>", t)
        norm = re.sub(r"/[\w./-]+", "<路径>", norm)
        norm = re.sub(r"\d+", "<n>", norm)
        c[norm[:88]] += 1
    return c


def main() -> int:
    runs_root = _HERE / "runs"
    dirs = sorted(d for d in runs_root.iterdir()
                  if d.is_dir() and d.name.startswith("pytest-dev"))
    if not dirs:
        print("runs/ 下没有 pytest-dev* 运行目录")
        return 1

    rows = [audit_one(d) for d in dirs]

    print()
    print("=" * W)
    print(" 全量盘点：runs/ 下所有运行")
    print("=" * W)
    print(f"{'run':34} {'步':>4} {'调用':>5} {'失败':>5} {'越界':>5} {'outcome':>9} {'秒':>6}")
    print("-" * W)
    for r in rows:
        flag = " ⚠️无效" if r["invalid"] else ""
        print(f"{r['task']:34} {str(r['steps'] or '-'):>4} {r['n_calls']:>5} "
              f"{r['n_fail']:>5} {len(r['leaks']):>5} {str(r['outcome']):>9} "
              f"{r['duration_s']:>6}{flag}")

    # ---- 1. 越界 ----
    leaky = [r for r in rows if r["leaks"]]
    print()
    print("-" * W)
    print(f"1) 越界（答案泄漏通道）: {len(leaky)}/{len(rows)} 次运行有痕迹")
    for r in leaky:
        print(f"   {r['task']}: {len(r['leaks'])} 次")
        for n, a in r["leaks"][:3]:
            print(f"      {n}: {a[:70]}")

    # ---- 2. 失败聚类 ----
    all_fails = [(r["task"], n, p) for r in rows for n, p in r["fails"]]
    print()
    print("-" * W)
    print(f"2) 工具调用失败: 共 {len(all_fails)} 次（跨 {len(rows)} 次运行）")
    by_tool = Counter(n for _, n, _ in all_fails)
    for tool, c in by_tool.most_common():
        print(f"   {tool:14} {c:>3} 次")
    print()
    print("   失败文案聚类（归一化后）:")
    for text, c in _cluster([p for _, _, p in all_fails]).most_common(12):
        print(f"   {c:>3}× {text}")

    # ---- 3. Unix 假设残留 ----
    print()
    print("-" * W)
    all_unix = [(r["task"], lab, n, a) for r in rows for lab, n, a in r["unix_hits"]]
    print(f"3) Unix 假设残留: {len(all_unix)} 次")
    if all_unix:
        for lab, c in Counter(lab for _, lab, _, _ in all_unix).most_common():
            print(f"   {lab:20} {c:>3} 次")
        print()
        print("   明细（最多 12 条）:")
        for task, lab, n, a in all_unix[:12]:
            print(f"   [{lab}] {task} · {n}: {a[:66]}")
    else:
        print("   （无）")

    print()
    print("=" * W)
    return 0


if __name__ == "__main__":
    sys.exit(main())
