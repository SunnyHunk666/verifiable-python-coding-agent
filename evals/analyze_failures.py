"""失败归因：把 FAIL 拆成「任务本身有缺陷」vs「agent 能力不足」。

为什么需要这个：
    降维流水线的 validate_reduction 只校验了 fail-before / pass-after
    （buggy 必挂、fixed 必过），但没校验断言里引用的符号是否真的定义在
    生成文件内。实测 pytest-dev__pytest-10356 的断言调用了仓库内部 API
    get_unpacked_marks(consider_mro=...)，单文件任务里压根没这个函数，
    必然 TypeError —— 这种 FAIL 记在 agent 头上是冤枉的，会系统性低估通过率。

    总结上如果直接写「通过率 XX%」却不区分这两类，被追问时站不住；
    拆开之后可以写成「通过率 XX%（另有 Y% 为降维任务本身缺陷，已归因剔除）」。

用法：
    python evals/analyze_failures.py                 # 分析最新报告
    python evals/analyze_failures.py <report.json>   # 分析指定报告
    python evals/analyze_failures.py --progress      # 直接分析 progress.jsonl
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 判分器 reason 里出现的「环境/任务缺陷」信号。
# 命中这些说明失败根因不在 agent 的调试能力，而在任务本身或沙盒环境。
_TASK_DEFECT_PATTERNS = [
    # 断言引用了生成文件里不存在的符号 —— 降维流水线的已知漏洞
    (r"NameError: name '(\w+)' is not defined",
     "断言引用了文件内未定义的符号"),
    (r"TypeError: .*got an unexpected keyword argument '(\w+)'",
     "断言调用了不存在的 API 签名"),
    (r"AttributeError: .*has no attribute '(\w+)'",
     "断言引用了不存在的属性"),
    (r"ImportError|ModuleNotFoundError",
     "断言依赖了沙盒里没有的模块"),
    # 任务超时/异常：agent 没机会跑完，不能算能力问题
    (r"任务超时", "任务超时（未完成，非失败）"),
    (r"任务执行抛异常", "harness 层异常"),
]

# agent 自身能力问题的信号
_AGENT_PATTERNS = [
    (r"AssertionError", "断言失败（agent 改动未通过测试）"),
    (r"文件内容不符|未找到|不存在", "agent 没改到目标文件"),
]


def classify(reason: str) -> tuple[str, str]:
    """把一条 grader_reason 归类，返回 (类别, 说明)。"""
    for pattern, label in _TASK_DEFECT_PATTERNS:
        m = re.search(pattern, reason)
        if m:
            detail = label
            if m.groups():
                detail = f"{label}: {m.group(1)}"
            return "task_defect", detail
    for pattern, label in _AGENT_PATTERNS:
        if re.search(pattern, reason):
            return "agent_fault", label
    return "unknown", "未归类"


def load_reports(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("tasks", data if isinstance(data, list) else [])


def load_progress(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def analyze(tasks: list[dict]) -> None:
    if not tasks:
        print("没有可分析的任务记录。")
        return

    passed = [t for t in tasks if t.get("passed")]
    failed = [t for t in tasks if not t.get("passed")]

    print("=" * 70)
    print(f"总任务数: {len(tasks)}   通过: {len(passed)}   失败: {len(failed)}")
    if tasks:
        print(f"原始通过率: {len(passed) / len(tasks):.1%}")
    print("=" * 70)

    buckets: dict[str, list[dict]] = {"task_defect": [], "agent_fault": [], "unknown": []}
    for t in failed:
        kind, detail = classify(t.get("grader_reason", ""))
        buckets[kind].append({"task": t, "detail": detail})

    for kind, title in [
        ("task_defect", "【任务本身缺陷】应从分母中剔除"),
        ("agent_fault", "【agent 能力不足】真实失败"),
        ("unknown",     "【未归类】需人工看一眼"),
    ]:
        items = buckets[kind]
        print(f"\n{title}  —— {len(items)} 个")
        if not items:
            print("  （无）")
            continue
        # 同类原因聚合成条数，方便写进总结
        for detail, cnt in Counter(i["detail"] for i in items).most_common():
            print(f"  {cnt:>3} × {detail}")
        print("  " + "-" * 66)
        for i in items[:15]:
            tid = i["task"].get("task_id", "?")
            reason = i["task"].get("grader_reason", "")[:90]
            print(f"    {tid:<34} {reason}")
        if len(items) > 15:
            print(f"    ... 另有 {len(items) - 15} 个同类")

    n_defect = len(buckets["task_defect"])
    denom = len(tasks) - n_defect
    print("\n" + "=" * 70)
    print("总结可用口径")
    print("=" * 70)
    print(f"  全量通过率        : {len(passed)}/{len(tasks)} = {len(passed)/len(tasks):.1%}")
    if denom > 0:
        print(f"  剔除任务缺陷后    : {len(passed)}/{denom} = {len(passed)/denom:.1%}"
              f"   （剔除 {n_defect} 个降维任务缺陷）")
    print(f"  任务缺陷占比      : {n_defect}/{len(failed)} 个失败 = "
          f"{n_defect/len(failed):.1%}" if failed else "  任务缺陷占比      : n/a")

    # 效率指标（全量，不分通过与否）
    def _avg(key, rows=None):
        vals = [r.get(key, 0) or 0 for r in (rows if rows is not None else tasks)]
        return sum(vals) / len(vals) if vals else 0

    # steps 是唯一没法从超时轨迹回填的量（Flow 计数器随子进程丢失），
    # partial 报告里的 0 是占位值，不能进均值。其它字段轨迹里能数出来，
    # 照常参与计算。
    steps_rows = [
        t for t in tasks if not (t.get("meta") or {}).get("metrics_partial")
    ]

    print("\n" + "=" * 70)
    print("效率 / 稳定性指标（全量）")
    print("=" * 70)
    print(f"  平均步数          : {_avg('steps', steps_rows):.1f}"
          f"   （可测 {len(steps_rows)} / {len(tasks)} 题）")
    print(f"  平均工具调用      : {_avg('tool_calls'):.1f}")
    print(f"  平均耗时          : {_avg('duration_s'):.1f} s")
    print(f"  总输入 token      : {sum(t.get('tokens_input', 0) or 0 for t in tasks):,}")
    print(f"  总输出 token      : {sum(t.get('tokens_output', 0) or 0 for t in tasks):,}")
    print(f"  平均输入 token    : {_avg('tokens_input'):,.0f} / 任务")

    n_loop = sum(1 for t in tasks if t.get("loop_detected"))
    n_toolerr = sum(1 for t in tasks if (t.get("tool_errors") or 0) > 0)
    n_hallu = sum(1 for t in tasks if t.get("hallucinated_tools"))
    print(f"  死循环任务数      : {n_loop}/{len(tasks)} = {n_loop/len(tasks):.1%}")
    print(f"  出现工具错误的任务: {n_toolerr}/{len(tasks)} = {n_toolerr/len(tasks):.1%}")
    print(f"  工具幻觉任务数    : {n_hallu}/{len(tasks)} = {n_hallu/len(tasks):.1%}")

    outcomes = Counter(t.get("outcome", "?") for t in tasks)
    print(f"  终止原因分布      : {dict(outcomes)}")


def main() -> None:
    args = sys.argv[1:]
    if "--progress" in args:
        path = _PROJECT_ROOT / "evals/reports/progress.jsonl"
        analyze(load_progress(path))
        return

    if args:
        path = Path(args[0])
    else:
        reports = sorted((_PROJECT_ROOT / "evals/reports").glob("eval_*.json"))
        if not reports:
            print("evals/reports 下没有报告文件。先用 --progress 分析 progress.jsonl。")
            return
        path = reports[-1]
        print(f"（自动选中最新报告: {path.name}）\n")

    analyze(load_reports(path))


if __name__ == "__main__":
    main()
