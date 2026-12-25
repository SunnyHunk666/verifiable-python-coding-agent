"""对比两臂评测结果：纯模型基线 vs agent 系统。

输入是 run_baseline.py / run_eval.py 产出的报告 JSON（按 task_id 配对）。
输出 Markdown 表格 + 机器可读 JSON。

为什么用配对检验而不是直接比两个百分比：
    两臂跑的是同一批任务，任务难度是共同变量。McNemar 只看「结果不一致」
    的任务对（基线失败/agent 成功 vs 反之），比两个独立比例的检验更有力。
    58 个任务时，这个区别足以决定「+25pp 是不是噪声」。

用法：
    python evals/compare.py --baseline evals/reports/baseline/eval_xxx.json \
                            --agent evals/reports/eval_xxx.json
    python evals/compare.py            # 各自取目录下最新报告
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime
from pathlib import Path


def _load_report(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    tasks = {}
    for row in data.get("tasks") or []:
        task_id = row.get("task_id")
        if task_id:
            tasks[task_id] = row          # 重复跑时后一次覆盖前一次
    return {
        "path": str(path),
        "meta": data.get("meta") or {},
        "summary": data.get("summary") or {},
        "tasks": tasks,
    }


def _latest(report_dir: Path) -> Path | None:
    files = sorted(report_dir.glob("eval_*.json"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def wilson_ci(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """二项比例的 Wilson 置信区间（小样本比正态近似可靠）。"""
    if n <= 0:
        return 0.0, 0.0
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, center - half), min(1.0, center + half)


def mcnemar_exact(b: int, c: int) -> float:
    """配对二分类的精确 McNemar 检验（双尾）。

    b = 基线失败且 agent 成功；c = 基线成功且 agent 失败。
    没有 scipy 依赖，直接算二项尾概率。
    """
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2 * tail)


def _rate(tasks: dict, key: str) -> float:
    if not tasks:
        return 0.0
    return sum(1 for t in tasks.values() if t.get(key)) / len(tasks)


def _avg(tasks: dict, key: str) -> float:
    if not tasks:
        return 0.0
    return sum(float(t.get(key) or 0) for t in tasks.values()) / len(tasks)


def _avg_measured(tasks: dict, key: str) -> float | None:
    """只对指标完整的任务求均值；None = 一个可测样本都没有。

    目前只用于 steps：超时/崩溃任务的报告里 steps=0 是占位值
    （Flow 计数器随子进程丢失），混进均值会把「没测到」算成「没走步」。
    """
    rows = [
        t for t in tasks.values()
        if not (t.get("meta") or {}).get("metrics_partial")
    ]
    if not rows:
        return None
    return sum(float(t.get(key) or 0) for t in rows) / len(rows)


def _fmt_pct(x: float) -> str:
    return f"{x * 100:.1f}%"


def compare(baseline: dict, agent: dict) -> dict:
    shared_ids = sorted(set(baseline["tasks"]) & set(agent["tasks"]))
    if not shared_ids:
        raise SystemExit("两份报告没有共同的 task_id，无法配对比较")

    # 两臂任务集不一致时必须显式记下来：报告里所有比例的分母都是
    # 交集大小，如果交集比预期小（比如某一臂只跑了一半），
    # 结论仍然成立，但「覆盖了多少任务」不能靠读者自己数。
    unpaired = {
        "baseline_only": sorted(set(baseline["tasks"]) - set(agent["tasks"])),
        "agent_only": sorted(set(agent["tasks"]) - set(baseline["tasks"])),
    }

    b_tasks = {i: baseline["tasks"][i] for i in shared_ids}
    a_tasks = {i: agent["tasks"][i] for i in shared_ids}

    b_pass = sum(1 for t in b_tasks.values() if t.get("passed"))
    a_pass = sum(1 for t in a_tasks.values() if t.get("passed"))
    n = len(shared_ids)

    # 不一致对（McNemar 的输入）
    b_fail_a_pass = sum(
        1 for i in shared_ids
        if not b_tasks[i].get("passed") and a_tasks[i].get("passed")
    )
    b_pass_a_fail = sum(
        1 for i in shared_ids
        if b_tasks[i].get("passed") and not a_tasks[i].get("passed")
    )

    by_difficulty = {}
    difficulties = sorted({
        (t.get("meta") or {}).get("difficulty", "unknown")
        for t in list(b_tasks.values()) + list(a_tasks.values())
    })
    for diff in difficulties:
        ids = [
            i for i in shared_ids
            if (b_tasks[i].get("meta") or {}).get("difficulty", "unknown") == diff
        ]
        if not ids:
            continue
        bp = sum(1 for i in ids if b_tasks[i].get("passed"))
        ap = sum(1 for i in ids if a_tasks[i].get("passed"))
        by_difficulty[diff] = {
            "n": len(ids),
            "baseline_pass": bp,
            "agent_pass": ap,
            "baseline_rate": bp / len(ids),
            "agent_rate": ap / len(ids),
        }

    b_lo, b_hi = wilson_ci(b_pass, n)
    a_lo, a_hi = wilson_ci(a_pass, n)

    return {
        "n_paired": n,
        "unpaired": unpaired,
        "baseline": {
            "report": baseline["path"],
            "pass": b_pass,
            "pass_rate": b_pass / n,
            "ci95": [b_lo, b_hi],
            "extract_failed": sum(
                1 for t in b_tasks.values() if t.get("outcome") == "extract_failed"
            ),
            "timeout": sum(
                1 for t in b_tasks.values() if t.get("outcome") == "timeout"
            ),
            "error": sum(1 for t in b_tasks.values() if t.get("outcome") == "error"),
            "avg_tokens_input": _avg(b_tasks, "tokens_input"),
            "avg_tokens_output": _avg(b_tasks, "tokens_output"),
            "avg_duration_s": _avg(b_tasks, "duration_s"),
            # 目标被重喂的规模：iterations>1 意味着模型「只说话不签字」，
            # driver 把同一条目标消息又念了一遍。收工提醒 A/B 的主指标。
            "avg_iterations": _avg(b_tasks, "iterations"),
            "tasks_refed": sum(1 for t in b_tasks.values()
                               if (t.get("iterations") or 0) > 1),
            # 「被重喂」这个数会饱和：一次成功的 flow.run 只要以纯文本收尾，
            # 就必然要第 2 轮（iteration=2 是下限，不是浪费）。收工提醒能省的
            # 是第 3 轮起的那部分 —— 实测两臂 tasks_refed 都是 29，
            # 但 ≥3 轮那批从 4 题变 0 题，只看 tasks_refed 会把这条改动读成
            # 「毫无作用」。所以单独数一遍。
            "tasks_refed_3plus": sum(1 for t in b_tasks.values()
                                     if (t.get("iterations") or 0) > 2),
            "completion_nudges": sum(
                t.get("completion_nudges") or 0 for t in b_tasks.values()),
        },
        "agent": {
            "report": agent["path"],
            "pass": a_pass,
            "pass_rate": a_pass / n,
            "ci95": [a_lo, a_hi],
            "avg_steps": _avg_measured(a_tasks, "steps"),
            "avg_tool_calls": _avg(a_tasks, "tool_calls"),
            "avg_tokens_input": _avg(a_tasks, "tokens_input"),
            "avg_tokens_output": _avg(a_tasks, "tokens_output"),
            "avg_duration_s": _avg(a_tasks, "duration_s"),
            "avg_iterations": _avg(a_tasks, "iterations"),
            "tasks_refed": sum(1 for t in a_tasks.values()
                               if (t.get("iterations") or 0) > 1),
            "tasks_refed_3plus": sum(1 for t in a_tasks.values()
                                     if (t.get("iterations") or 0) > 2),
            "completion_nudges": sum(
                t.get("completion_nudges") or 0 for t in a_tasks.values()),
            "timeout": sum(
                1 for t in a_tasks.values() if t.get("outcome") == "timeout"
            ),
        },
        "delta_pp": (a_pass - b_pass) / n * 100,
        "settings": {
            "baseline": baseline["summary"].get("settings") if baseline.get("summary") else None,
            "agent": agent["summary"].get("settings") if agent.get("summary") else None,
        },
        "mcnemar": {
            "baseline_fail_agent_pass": b_fail_a_pass,
            "baseline_pass_agent_fail": b_pass_a_fail,
            "p_value": mcnemar_exact(b_fail_a_pass, b_pass_a_fail),
        },
        "by_difficulty": by_difficulty,
        "per_task": {
            i: {
                "baseline": bool(b_tasks[i].get("passed")),
                "agent": bool(a_tasks[i].get("passed")),
                "baseline_outcome": b_tasks[i].get("outcome"),
                "agent_outcome": a_tasks[i].get("outcome"),
            }
            for i in shared_ids
        },
    }


def _markdown(result: dict) -> str:
    b, a = result["baseline"], result["agent"]
    n = result["n_paired"]
    b_lo, b_hi = b["ci95"]
    a_lo, a_hi = a["ci95"]
    mc = result["mcnemar"]

    def ratio(x: float, y: float) -> str:
        if y <= 0:
            return "—"
        return f"{x / y:.1f}×"

    lines = [
        "| 指标 | 纯模型基线 | Agent | 差值 |",
        "|---|---:|---:|---:|",
        f"| 通过 | {b['pass']}/{n} | {a['pass']}/{n} | "
        f"+{a['pass'] - b['pass']} |",
        f"| pass@1 | {_fmt_pct(b['pass_rate'])} | {_fmt_pct(a['pass_rate'])} | "
        f"{result['delta_pp']:+.1f} pp |",
        f"| 95% CI | [{_fmt_pct(b_lo)}, {_fmt_pct(b_hi)}] | "
        f"[{_fmt_pct(a_lo)}, {_fmt_pct(a_hi)}] | |",
        f"| 平均输入 token | {b['avg_tokens_input']:.0f} | "
        f"{a['avg_tokens_input']:.0f} | {ratio(a['avg_tokens_input'], b['avg_tokens_input'])} |",
        f"| 平均输出 token | {b['avg_tokens_output']:.0f} | "
        f"{a['avg_tokens_output']:.0f} | {ratio(a['avg_tokens_output'], b['avg_tokens_output'])} |",
        f"| 平均耗时 | {b['avg_duration_s']:.1f}s | {a['avg_duration_s']:.1f}s | "
        f"{ratio(a['avg_duration_s'], b['avg_duration_s'])} |",
        # 小于 1 才是省；重喂是纯浪费（同一目标被念第 2 遍起）
        f"| 平均 goal 迭代 | {b['avg_iterations']:.2f} | {a['avg_iterations']:.2f} | "
        f"{ratio(a['avg_iterations'], b['avg_iterations'])} |",
        f"| 被重喂目标的题 | {b['tasks_refed']}/{n} | {a['tasks_refed']}/{n} | |",
        f"| 其中重喂 ≥3 轮 | {b['tasks_refed_3plus']}/{n} | "
        f"{a['tasks_refed_3plus']}/{n} | |",
        f"| 收工提醒次数 | {b['completion_nudges']} | {a['completion_nudges']} | |",
    ]
    if "avg_tool_calls" in a:
        lines.append(f"| 平均工具调用 | 0 | {a['avg_tool_calls']:.1f} | |")
    if b.get("extract_failed"):
        lines.append(f"| 输出提取失败 | {b['extract_failed']} | 0 | |")
    if b.get("timeout"):
        lines.append(f"| 单次调用超时 | {b['timeout']} | 0 | |")
    if a.get("timeout"):
        lines.append(f"| Agent 任务超时 | 0 | {a['timeout']} | |")

    lines += [
        "",
        f"**配对 McNemar 精确检验**：基线失败/Agent 成功 = "
        f"{mc['baseline_fail_agent_pass']}，基线成功/Agent 失败 = "
        f"{mc['baseline_pass_agent_fail']}，p = {mc['p_value']:.4f}",
    ]

    unp = result.get("unpaired") or {}
    if unp.get("baseline_only") or unp.get("agent_only"):
        lines += [
            "",
            f"> 覆盖：只配对了两臂都跑过的 {n} 个任务"
            f"（仅基线 {len(unp.get('baseline_only') or [])} 个，"
            f"仅 Agent {len(unp.get('agent_only') or [])} 个）。"
            "以下比例的分母都是交集，不是任一臂的全集。",
        ]

    if result["by_difficulty"]:
        lines += ["", "| 难度 | n | 基线 | Agent | 差值 |", "|---|---:|---:|---:|---:|"]
        for diff, row in result["by_difficulty"].items():
            lines.append(
                f"| {diff} | {row['n']} | {row['baseline_pass']}/{row['n']} "
                f"({_fmt_pct(row['baseline_rate'])}) | "
                f"{row['agent_pass']}/{row['n']} ({_fmt_pct(row['agent_rate'])}) | "
                f"{(row['agent_rate'] - row['baseline_rate']) * 100:+.1f} pp |"
            )

    settings = result.get("settings") or {}
    if settings.get("baseline") or settings.get("agent"):
        def _cfg(s: dict | None) -> str:
            if not s:
                return "未记录"
            return f"{s.get('model', '?')} / thinking={s.get('thinking', '?')}"

        lines += [
            "",
            f"> 配置：基线 {_cfg(settings.get('baseline'))}；"
            f"Agent {_cfg(settings.get('agent'))}",
        ]

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="对比 baseline / agent 两份报告")
    parser.add_argument("--baseline", type=str, default=None,
                        help="baseline 报告 JSON（默认取 evals/reports/baseline 最新）")
    parser.add_argument("--agent", type=str, default=None,
                        help="agent 报告 JSON（默认取 evals/reports 最新）")
    parser.add_argument("--out", type=str, default="evals/reports",
                        help="对比结果输出目录")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    root = Path(__file__).resolve().parent
    baseline_path = Path(args.baseline) if args.baseline else _latest(root / "reports/baseline")
    agent_path = Path(args.agent) if args.agent else _latest(root / "reports")
    if baseline_path is None or not baseline_path.exists():
        raise SystemExit("找不到 baseline 报告：先跑 python evals/run_baseline.py")
    if agent_path is None or not agent_path.exists():
        raise SystemExit("找不到 agent 报告：先跑 python evals/run_generated.py")

    baseline = _load_report(baseline_path)
    agent = _load_report(agent_path)
    result = compare(baseline, agent)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"comparison_{stamp}.json"
    md_path = out_dir / f"comparison_{stamp}.md"
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    markdown = _markdown(result)
    md_path.write_text(markdown + "\n", encoding="utf-8")

    print(f"baseline: {baseline_path} ({len(baseline['tasks'])} tasks)")
    print(f"agent   : {agent_path} ({len(agent['tasks'])} tasks)")
    print(f"paired  : {result['n_paired']}")
    unp = result.get("unpaired") or {}
    if unp.get("baseline_only") or unp.get("agent_only"):
        print(f"未配对  : 仅基线 {len(unp.get('baseline_only') or [])} 个，"
              f"仅 agent {len(unp.get('agent_only') or [])} 个")

    settings = result.get("settings") or {}
    bs, as_ = settings.get("baseline"), settings.get("agent")
    if bs and as_:
        # 只有模型/thinking 变了，差值才失去可解释性。其余字段（safety_auto_confirm、
        # intent_mode、completion_nudge …）是逐次实验叠加进来的开关，基线报告往往
        # 根本没有这些键 —— 拿整份 settings 比会**每次都**报警，报警声一多就没人看了。
        core = lambda s: (s.get("model"), s.get("thinking"))  # noqa: E731
        if core(bs) != core(as_):
            print(f"[警告] 两臂模型/thinking 不同，差值不可直接归因："
                  f"baseline={bs} agent={as_}")
        else:
            diff = {k: (bs.get(k), as_.get(k))
                    for k in sorted(set(bs) | set(as_)) if bs.get(k) != as_.get(k)}
            if diff:
                print(f"两臂其余设置不同（模型相同，逐项见下）：{diff}")
    print()
    print(markdown)
    print()
    print(f"已写入 {json_path}")
    print(f"已写入 {md_path}")


if __name__ == "__main__":
    main()
