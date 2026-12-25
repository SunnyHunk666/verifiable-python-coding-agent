"""Re-render the five reviewed double-red submissions and the original all-green #7673."""
import argparse
from collections import Counter
import json
from pathlib import Path

from evals.dev_acceptance.run import ROOT
from .regression_report import comparison_fields, render_comparison


def replay(reports, output):
    inventory = json.loads((reports / "regression_seed_inventory/audit.json").read_bytes())
    totals = Counter()
    details = []
    suite_pass = witness = submissions = controls = 0
    for attempt in inventory["attempts"]:
        category = attempt["category"]
        control = category == "ineffective_all_green" and attempt["issue"] == "pytest-dev__pytest-7673"
        if category != "both_suites_failed" and not control:
            continue
        directory = reports / attempt["directory"]
        archive = json.loads((directory.parent / "results.json").read_bytes())
        grade, = [r["grade"] for r in archive["tasks"] if r.get("directory", r["id"]) == directory.name]
        grade = {**grade, **comparison_fields(grade)}
        counts = grade["node_comparison"]["counts"]
        if control:
            controls += 1
            if counts != {"passed_to_passed": 1} or grade["has_distinguishing_test"] is not False:
                raise ValueError("Archived #7673 should pass on both versions")
        else:
            submissions += 1
            suite_pass += grade["passed"]
            witness += grade["has_distinguishing_test"] is True
            totals.update(counts)
        details.extend([f"## {attempt['issue']} · {directory.parent.name}", "", render_comparison(grade)])
    if ((submissions, suite_pass, witness, controls) != (5, 0, 5, 1)
            or totals != {"failed_to_passed": 7, "failed_to_failed": 6, "passed_to_passed": 1}):
        raise ValueError(f"Archived acceptance examples differ: {submissions}, {suite_pass}, {witness}, {controls}, {totals}")
    summary = ["# 归档测试逐用例对照", "",
               f"五份双红提交：整份通过 {suite_pass}/{submissions}，含缺陷版失败且修复版通过的用例 {witness}/{submissions}。",
               f"其中 {totals['failed_to_passed']} 个失败后通过，{totals['failed_to_failed']} 个两版均失败，"
               f"{totals['passed_to_passed']} 个两版均通过。#7673 的双绿对照单独列出。",
               "数据来自归档 pytest 阶段记录。旧记录没有结构化断言行号。", ""]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(summary + details), encoding="utf-8")
    print(f"{submissions} double-red submissions, {sum(totals.values())} paired nodes, {controls} all-green control.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path, default=ROOT / "evals/reports")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    replay(args.reports, args.output)
