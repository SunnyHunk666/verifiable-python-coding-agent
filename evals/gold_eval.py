"""冻结金标集评测：误开 goal 的专项切片 + 留出集。

## 为什么不能只用 dev/probe

`goal_decision_eval.py` 的 dev 集是和实现一起写的，100% 只说明没回归；
probe 集虽然换了说法，但仍然是在同一轮调参里看的。两者都不能回答
「上线后会不会一遇到否定句就开 goal」。

这个评测刻意做两件事：

1. **false_positive 切片**：专门收集「词表会误判成任务、但用户其实
   没让改」的输入 —— 否定、同形词、引用、元语言、时态陈述。
   主要指标是 `unnecessary_goal_rate`，不是总体准确率。
   误开 goal 的代价是在错误的工作区里改文件，远大于多问一句。

2. **sealed 留出集**：写完 P0 改动后冻结，混入修复/新增/解释/
   澄清/多轮/风险等级。它**不是双盲标注**（标注者和实现者是同一人），
   但冻结后不再为了让 gate 通过而修改；如果实现变了，数字要跟着变。

## 门禁

    --gate:
        false_positive.false_goal_rate     <= 0.05   （按输入数，不是按预测数）
        sealed.accuracy                    >= 0.80
        sealed.missed_goal_rate            <= 0.25

## 用法

    python evals/gold_eval.py
    python evals/gold_eval.py --gate --verbose
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from evals.legacy_goal_fixtures import (  # noqa: E402
    Clarify,
    Goal,
    SessionContext,
    resolve_goal,
)
from evals.legacy_intent_baseline import classify  # noqa: E402
from telemetry.decision_log import NullRecorder  # noqa: E402

_DATA_PATH = _PROJECT_ROOT / "evals" / "data" / "intent_gold.jsonl"
_LABELS = ("chat", "clarify", "goal")


def _make_repo(root: Path) -> Path:
    """固定仓库。路径和测试基础设施都固定，避免 case 之间互相影响。"""
    (root / ".git").mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "pkg").mkdir()
    (root / "pkg" / "mod.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8")
    (root / "pkg" / "parser.py").write_text(
        "def parse_header(text):\n    return text.split(',')[0]\n", encoding="utf-8")
    (root / "xx.py").write_text("def yy():\n    ...\n", encoding="utf-8")
    (root / "utils.py").write_text("def noop():\n    pass\n", encoding="utf-8")
    (root / "config.yaml").write_text("debug: false\n", encoding="utf-8")
    (root / ".env").write_text("DEMO_KEY=not-a-real-key\n", encoding="utf-8")
    (root / "a.py").write_text("A = 1\n", encoding="utf-8")
    (root / "b.py").write_text("B = 2\n", encoding="utf-8")
    (root / "test_parser.py").write_text(
        "def test_parse():\n    assert True\n", encoding="utf-8")
    (root / "README.md").write_text("# demo\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_mod.py").write_text(
        "def test_add():\n    assert True\n", encoding="utf-8")
    return root


def load_cases(path: Path = _DATA_PATH) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            case = json.loads(line)
            if len(case["expect"]) != len(case["turns"]):
                raise ValueError(
                    f"{path}:{line_no} {case.get('id')} 的 turns/expect 长度不一致"
                )
            if case.get("split") not in ("false_positive", "sealed"):
                raise ValueError(f"{path}:{line_no} 未知 split: {case.get('split')}")
            cases.append(case)
    return cases


def _label(result: Any) -> str:
    if isinstance(result, Goal):
        return "goal"
    if isinstance(result, Clarify):
        return "clarify"
    return "chat"


def _check_turn(expect: dict[str, Any], result: Any) -> list[str]:
    """返回这一轮所有不匹配的字段。空列表 = 全对。"""
    problems: list[str] = []
    predicted = _label(result)
    if expect.get("decision") != predicted:
        problems.append(f"decision {expect.get('decision')} != {predicted}")
    if "reason" in expect and expect["reason"] != getattr(result, "reason", ""):
        problems.append(
            f"reason {expect['reason']} != {getattr(result, 'reason', '')!r}"
        )
    if "operation" in expect and expect["operation"] != getattr(result, "operation", ""):
        problems.append(
            f"operation {expect['operation']} != "
            f"{getattr(result, 'operation', '')!r}"
        )
    if "risk_tier" in expect and expect["risk_tier"] != getattr(result, "risk_tier", ""):
        problems.append(
            f"risk {expect['risk_tier']} != {getattr(result, 'risk_tier', '')}"
        )
    if isinstance(result, Goal):
        if "action" in expect and expect["action"] != result.spec.action:
            problems.append(f"action {expect['action']} != {result.spec.action}")
        if "acceptance" in expect and expect["acceptance"] != result.spec.acceptance:
            problems.append(
                f"acceptance {expect['acceptance']} != {result.spec.acceptance}"
            )
    elif "action" in expect or "acceptance" in expect:
        problems.append(f"expected goal detail on {predicted}")
    if "requires_confirmation" in expect and (
        bool(expect["requires_confirmation"]) != bool(
            getattr(result, "requires_confirmation", False))
    ):
        problems.append(
            "requires_confirmation "
            f"{expect['requires_confirmation']} != "
            f"{getattr(result, 'requires_confirmation', False)}"
        )
    return problems


def run_case(case: dict[str, Any], repo: Path) -> dict[str, Any]:
    session = SessionContext()
    turns: list[dict[str, Any]] = []
    started = time.perf_counter()
    for text, expect in zip(case["turns"], case["expect"]):
        cascade = classify(text)
        result = resolve_goal(
            text,
            cwd=repo,
            cascade_result=cascade,
            force=bool(expect.get("force", False)),
            session=session,
            recorder=NullRecorder(),
            transport="eval",
            session_id=f"gold:{case['id']}",
        )
        problems = _check_turn(expect, result)
        turns.append({
            "text": text,
            "expected": expect,
            "predicted": _label(result),
            "reason": getattr(result, "reason", ""),
            "problems": problems,
        })
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    last = turns[-1]
    return {
        "id": case["id"],
        "split": case["split"],
        "note": case.get("note", ""),
        "turns": turns,
        "final_ok": not last["problems"],
        "final_problems": last["problems"],
        "predicted": last["predicted"],
        "expected": last["expected"].get("decision"),
        "duration_ms": round(elapsed_ms, 2),
    }


def _wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n <= 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def _rate(k: int, n: int) -> float:
    return (k / n) if n else 0.0


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    correct = sum(1 for row in rows if row["final_ok"])
    pred_goal = [row for row in rows if row["predicted"] == "goal"]
    gold_goal = [row for row in rows if row["expected"] == "goal"]
    true_goal = [row for row in pred_goal if row["expected"] == "goal"]

    confusion = {gold: {pred: 0 for pred in _LABELS} for gold in _LABELS}
    for row in rows:
        confusion.setdefault(row["expected"], {p: 0 for p in _LABELS})
        confusion[row["expected"]][row["predicted"]] += 1
    return {
        "n": n,
        "accuracy": _rate(correct, n),
        "accuracy_ci95": list(_wilson(correct, n)),
        "confusion": confusion,
        "predicted_goal": len(pred_goal),
        "gold_goal": len(gold_goal),
        "unnecessary_goal_rate": _rate(
            len(pred_goal) - len(true_goal), len(pred_goal)),
        # 误开 goal 的**按输入数**比例。`unnecessary_goal_rate` 的分母是
        # 「预测成 goal 的条数」，在一个 gold 全不是 goal 的切片里，
        # 只要错一条就是 100%，无法设 5% 的门禁。这个指标回答的是
        # 「这个切片里有多少比例的输入被误开成 goal」，分母才是 n。
        "false_goal_rate": _rate(
            len(pred_goal) - len(true_goal), n),
        "missed_goal_rate": _rate(
            len(gold_goal) - len(true_goal), len(gold_goal)),
        "latency_ms_p50": (
            statistics.median(row["duration_ms"] for row in rows) if rows else 0.0
        ),
    }


def _print_summary(name: str, summary: dict[str, Any]) -> None:
    lo, hi = summary["accuracy_ci95"]
    print(
        f"\n--- {name} --- n={summary['n']} "
        f"accuracy={summary['accuracy']:.1%} CI95=[{lo:.1%}, {hi:.1%}]"
    )
    print(
        f"  false_goal_rate={summary['false_goal_rate']:.1%}  "
        f"unnecessary_goal_rate={summary['unnecessary_goal_rate']:.1%}  "
        f"missed_goal_rate={summary['missed_goal_rate']:.1%}  "
        f"pred_goal={summary['predicted_goal']}  gold_goal={summary['gold_goal']}"
    )
    print("  confusion (gold × predicted):")
    print(f"    {'':<8}" + "".join(f"{p:>10}" for p in _LABELS))
    for gold in _LABELS:
        counts = summary["confusion"].get(gold, {})
        print(f"    {gold:<8}" + "".join(f"{counts.get(p, 0):>10}" for p in _LABELS))


def _print_mismatches(rows: list[dict[str, Any]]) -> None:
    print("\nmismatches:")
    for row in rows:
        if row["final_ok"]:
            continue
        print(f"  [{row['split']}] {row['id']}  {row['note']}")
        for index, turn in enumerate(row["turns"], 1):
            if not turn["problems"]:
                continue
            text = turn["text"].replace("\n", "\\n")[:70]
            print(f"    turn{index}: {text!r}")
            for problem in turn["problems"]:
                print(f"      - {problem}")


def gate(cases: list[dict[str, Any]], summaries: dict[str, dict[str, Any]]) -> tuple[bool, list[str]]:
    failures: list[str] = []
    fp = summaries.get("false_positive")
    sealed = summaries.get("sealed")
    if fp is not None and fp["false_goal_rate"] > 0.05:
        failures.append(
            "false_positive.false_goal_rate "
            f"{fp['false_goal_rate']:.1%} > 5.0%"
        )
    if sealed is not None:
        if sealed["accuracy"] < 0.80:
            failures.append(
                f"sealed.accuracy {sealed['accuracy']:.1%} < 80.0%"
            )
        if sealed["missed_goal_rate"] > 0.25:
            failures.append(
                "sealed.missed_goal_rate "
                f"{sealed['missed_goal_rate']:.1%} > 25.0%"
            )
    if not any(case["split"] == "false_positive" for case in cases):
        failures.append("dataset 缺少 false_positive 切片")
    if not any(case["split"] == "sealed" for case in cases):
        failures.append("dataset 缺少 sealed 切片")
    return (not failures), failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="冻结金标集评测")
    parser.add_argument("--data", default=str(_DATA_PATH))
    parser.add_argument("--gate", action="store_true", help="按门禁阈值返回非零退出码")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    cases = load_cases(Path(args.data))
    rows: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="gold_eval_") as tmp:
        repo = _make_repo(Path(tmp))
        for case in cases:
            rows.append(run_case(case, repo))

    summaries = {
        split: summarize([row for row in rows if row["split"] == split])
        for split in ("false_positive", "sealed")
    }
    for split, summary in summaries.items():
        _print_summary(split, summary)
    _print_summary("combined", summarize(rows))
    if args.verbose:
        _print_mismatches(rows)

    passed, failures = gate(cases, summaries)
    if args.gate:
        print("\ngate: " + ("PASS" if passed else "FAIL"))
        for failure in failures:
            print(f"  - {failure}")
    else:
        print(
            f"\ngate (preview, not enforced): "
            f"{'PASS' if passed else 'FAIL'}"
        )
        for failure in failures:
            print(f"  - {failure}")

    report = {
        "meta": {
            "data": str(args.data),
            "n": len(rows),
            "labels_note": (
                "false_positive: keyword-trap slice; matches here would open "
                "goals the user did not ask for. sealed: frozen holdout written "
                "after the P0 changes; single annotator, so not a double-blind "
                "test. Do not edit labels to make the gate pass."
            ),
        },
        "summaries": summaries,
        "combined": summarize(rows),
        "gate": {"passed": passed, "failures": failures},
        "rows": rows,
    }
    out = (
        _PROJECT_ROOT / "evals" / "reports"
        / f"gold_{time.strftime('%Y%m%d_%H%M%S')}.json"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nreport: {out}")
    return 0 if (passed or not args.gate) else 1


if __name__ == "__main__":
    raise SystemExit(main())
