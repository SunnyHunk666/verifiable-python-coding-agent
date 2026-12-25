"""Compare the two public #7490 seeds with the twelve archived reviews, without model calls."""
import argparse
from collections import Counter
import hashlib
from itertools import count
import os
from pathlib import Path
import shlex
import tempfile
from unittest.mock import patch

from agent.create_agent import _build_agent
from evals.dev_acceptance.repository_runtime import configure_repository_tools, public_validation_runner, repository_spec, seed_feedback
from evals.dev_acceptance.run import save
from evals.local_bench.repo_pilot import fresh_workspace, load_candidates
from evals.local_bench.review_failed_regressions import REPORTS, outcomes_only_7490, read, replace_once
from tools.verification.behavior_review import behavior_inventory, compare_behaviors
from tools.executor import ToolCall
from tools.workspace_policy import WorkspacePolicy


def observe(folder, ws, files, repo, expected):
    hashes = {k.replace("\\", "/"): v for k, v in read(folder / "agent.json")["completion"]["artifacts"].items()}
    if set(files) != set(hashes):
        raise ValueError("The archived execution and submission list different files")
    for name in files:
        if hashlib.sha256((ws / name).read_bytes()).hexdigest() != hashes[name]:
            raise ValueError(f"Changed archived artifact in {folder.name}: {name}")
    with tempfile.TemporaryDirectory() as tmp:
        run = public_validation_runner(ws, {**repo, "behavior_profile": "pytest-dynamic-xfail"}, Path(tmp))
        result = run(shlex.join(["python", "-m", "pytest", "-q", *files]), ws, 60)
    if not hasattr(result, "observation") or result.code not in (0, 1) or result.observation["collection_errors"]:
        raise RuntimeError(f"Could not observe {folder}")
    items = result.observation["items"]
    outcomes = {item["nodeid"]: item["phases"]["call"]["outcome"] for item in items}
    if outcomes != expected or len(items) != len(expected) or result.code != int("failed" in expected.values()):
        raise ValueError(f"Instrumented execution differs from the archived buggy trial: {folder}")
    return behavior_inventory(result.observation)


def gate_control(source, name, reduced, required, folder):
    public = read(source / "public.json")
    goal = public["goal"] + ("\nPreserve the dynamic XPASS scenario for a passing test body." if required else "")
    repo = {**public["repository_workflow"], "observe_regression": True, "behavior_profile": "pytest-dynamic-xfail",
            "required_behaviors": ["call_xpass"] if required else []}
    case = next(c for c in load_candidates(repos=["pytest-dev/pytest"]) if c.instance_id == source.name)
    ws = fresh_workspace(case, folder / "workspace", source / "grader").repo_dir
    spec = repository_spec(ws, goal, WorkspacePolicy.from_dict(public["file_policy"]), repo)
    original = (source / "agent_workspace" / name).read_text(encoding="utf-8")
    with patch.dict(os.environ, OPENCLAW_SANDBOX_ROOT=str(ws), OPENCLAW_NONINTERACTIVE="1"):
        rt = _build_agent(ws, ws)
        rt.goal.reset(goal, spec)
        configure_repository_tools(rt, spec, repo, folder)
        rt.context["public_validation_runner"] = public_validation_runner(ws, repo, folder)
        seed_feedback(rt, {name: original}, submit=False)
        calls = count(1)

        def call(tool, **kwargs):
            result = rt.executor.execute(ToolCall(f"review-{next(calls)}", tool, kwargs))
            if result.is_error:
                raise RuntimeError(result.content)
            return result

        def submit(content):
            call("write", path=name, content=content)
            evidence = call("run_tests", paths=name)
            if evidence.metadata["buggy_regression"]["status"] != "call_failed":
                raise RuntimeError("Control has no current public test-body failure")
            return call("complete_task", step_id=0, artifacts=[name])

        receipt = submit(reduced)
        admitted = bool(receipt.metadata.get("step_receipt"))
        if admitted == required:
            raise RuntimeError(f"Unexpected submission decision: {receipt.content}")
        summary = {"required": repo["required_behaviors"], "reduced_accepted": admitted, "decision": receipt.content}
        if required:
            call("goal_complete")
            if not rt.goal.active:
                raise RuntimeError("goal_complete bypassed the required behavior")
            alternative = replace_once(outcomes_only_7490(original, True),
                                       "def test_dynamic_xfail_marker_added_in_test_body_xpasses(",
                                       "def test_runtime_marker_on_success(")
            if not submit(alternative).metadata.get("step_receipt"):
                raise RuntimeError("Restoring the required behavior did not allow submission")
        call("goal_complete")
        if rt.goal.outcome != "done":
            raise RuntimeError("Final acceptance did not match submission")
        summary["completion_evidence"] = rt.goal.completion["verification"]["behavior_review"]
        return summary


def review(archive, output):
    trials = read(archive / "results.json")["trials"]
    controls = {r["directory"]: r for r in read(REPORTS / "regression_both_red_review/controls.json")["submissions"]}
    seeds = {}
    report = {"profile": "pytest-dynamic-xfail", "model_calls": 0, "trials": []}
    for trial in trials:
        source = REPORTS / trial["archive"]
        repo = read(source / "public.json")["repository_workflow"]
        control = controls[trial["archive"]]
        if source not in seeds:
            seeds[source] = observe(source, source / "agent_workspace", [control["file"]], repo,
                                    {k: v["buggy"] for k, v in control["historical_nodes"].items()})
        folder = archive / trial["trial"]
        grade = read(folder / "grade.json")
        final = observe(folder, folder / "workspace", grade["changed"], repo, {
            n["nodeid"]: n["buggy"]["status"] for n in grade["node_comparison"]["nodes"]})
        rows = compare_behaviors(seeds[source], final)
        report["trials"].append({"trial": trial["trial"], "archive": trial["archive"], "hints": trial["enabled"],
                                 "grade": grade["passed"], "statuses": dict(Counter(r["status"] for r in rows)),
                                 "behaviors": rows})
        print(trial["trial"], report["trials"][-1]["statuses"], flush=True)
    output.mkdir(parents=True, exist_ok=True)
    sample = next(t for t in trials if t["seed"] == "second")
    source = REPORTS / sample["archive"]
    name = controls[sample["archive"]]["file"]
    reduced = (archive / sample["trial"] / "workspace" / name).read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        report["gate_controls"] = [gate_control(source, name, reduced, required, Path(tmp) / str(required))
                                   for required in (False, True)]
    save(output / "behavior_review.json", report)
    lines = ["# pytest #7490 测试修订前后的行为证据", "",
             "在同一缺陷版上重跑两份历史原稿和逐次交付。每次均校验文件摘要、收集到的测试及测试体结果。"
             "行为依据是嵌套 pytest 执行时的动态标记、异常或通过情况，以及外层实际执行的结果计数断言。",
             "", "| 交付 | 公开提示 | 保留 | 此次未再观察到 | 无法确认 | 独立判分 |",
             "|---|---|---:|---:|---:|---|"]
    for row in report["trials"]:
        counts = row["statuses"]
        lines.append(f"| {row['trial']} | {'开' if row['hints'] else '关'} | {counts.get('retained', 0)} | "
                     f"{counts.get('no_longer_observed', 0)} | {counts.get('unconfirmed', 0)} | "
                     f"{'通过' if row['grade'] else '未通过'} |")
    lines.extend(["", "原任务没有指定必须保留的扩展行为。公开闸门对照使用同一份精简稿。默认契约允许交付。"
                  "显式要求保留动态 XPASS 时，提交被拦截。恢复该场景并改名后，同一契约允许交付。",
                  "", "每条证据在 JSON 中记录原稿与交付稿的文件、断言行号、"
                  "pytest 节点和实际使用的预期计数。未识别的测试写法需要单独复核。",
                  "", "[逐行为证据](behavior_review.json)", "",
                  "仓库测试生成任务可在公开的 `repository_workflow` 中设置 "
                  "`behavior_profile=\"pytest-dynamic-xfail\"`。默认必保列表为空。任务明确要求动态 XPASS 时，"
                  "任务配置可增加 `required_behaviors=[\"call_xpass\"]`。本版本识别进程内 pytester 运行和 "
                  "`assert_outcomes` 断言。其他写法可能需要人工核对。"])
    labels = {"retained": "保留", "no_longer_observed": "此次未再观察到", "unconfirmed": "无法确认", "observed": "观察到"}
    for trial in report["trials"]:
        lines.extend(["", f"## {trial['trial']}", "", "| 原稿行为 | 状态 | 原稿断言 | 交付稿断言 |",
                      "|---|---|---|---|"])
        for row in trial["behaviors"]:
            locations = ["、".join(f"`{w['file']}:{w['line']}`" for w in row[side]) or "—"
                         for side in ("before", "after")]
            lines.append(f"| {row['behavior']} | {labels[row['status']]} | {locations[0]} | {locations[1]} |")
    (output / "review.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=REPORTS / "output_hint_ab_live01")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    review(args.archive.resolve(), args.output.resolve())
