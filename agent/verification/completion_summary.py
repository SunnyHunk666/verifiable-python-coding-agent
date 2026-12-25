"""Deterministic completion reports from execution receipts, never an extra LLM turn."""
from __future__ import annotations

from copy import deepcopy
import hashlib
from pathlib import Path

from agent.safety.access_scope import is_test_path


def _changed_test_files(spec, progress, artifacts):
    root = getattr(spec, "workspace_root", None)
    if root is None or progress is None:
        return []
    root = Path(root).resolve()
    names = set()
    for name in artifacts.keys() | progress.artifact_baselines.keys():
        relative = Path(name.replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts or not is_test_path(root / relative, root):
            continue
        path = root / relative
        try:
            if not path.resolve().is_relative_to(root) or not path.is_file():
                continue
            if name not in progress.artifact_baselines or (
                hashlib.sha256(path.read_bytes()).hexdigest() != progress.artifact_baselines[name]
            ):
                names.add(relative.as_posix())
        except (OSError, RuntimeError):
            continue
    return sorted(names)


def _node_outcome(item):
    phases = item["phases"]
    if any(p["outcome"] == "failed" for p in phases.values()):
        return "failed"
    if any(p["xfail"] for p in phases.values()):
        return "xpassed" if phases.get("call", {}).get("outcome") == "passed" else "xfailed"
    if any(p["outcome"] == "skipped" for p in phases.values()):
        return "skipped"
    if all(phases.get(stage, {}).get("outcome") == "passed" for stage in ("setup", "call", "teardown")):
        return "passed"
    return "incomplete"


def _test_file_summary(names, runs, submitted_nodes=()):
    commands = [cmd for run in runs for cmd in run["commands"] if cmd.get("pytest") is not None]
    result = {}
    for name in names:
        # A node can appear in several runs. Keep each observed outcome visible.
        outcomes = {}
        for item in submitted_nodes:
            if Path(item["file"]) == Path(name):
                outcomes.setdefault(item["nodeid"], set()).add(_node_outcome(item))
        for cmd in commands:
            for item in cmd["pytest"]["items"]:
                if Path(item["file"]) == Path(name):
                    outcomes.setdefault(item["nodeid"], set()).add(_node_outcome(item))
        status = "observed" if outcomes else "not_in_observed_nodes" if commands else "no_node_evidence"
        result[name] = {"status": status, "nodes": {n: sorted(values) for n, values in outcomes.items()}}
    return result


def completion_report(goal, ledger=None, *, objective=None, spec=None) -> dict:
    spec = spec if spec is not None else getattr(goal, "spec", None)
    objective = objective if objective is not None else getattr(goal, "text", None)
    progress = getattr(goal, "progress", None)
    outcome = getattr(goal, "outcome", None) or "incomplete"
    artifacts = {}
    if progress is not None:
        for receipt in progress.receipts.values():
            artifacts.update(receipt.get("artifacts", {}))
    acceptance = getattr(spec, "acceptance", "tests")
    current = bool(ledger is not None and not ledger.dirty and ledger.green_scope != "none"
                   and ledger.verified_revision == ledger.revision)
    last = deepcopy(getattr(ledger, "last_verification", None))
    # Counts and commands must come from actual recorded execution, not model evidence text.
    commands = last.get("verification", {}).get("commands", []) if last else []
    runs = deepcopy(list(getattr(ledger, "current_runs", {}).values())) if current else []
    # A failed check is useful diagnostic evidence even when it cannot authorize completion.
    if (last and not last["test_ok"] and last["revision"] == ledger.revision
            and last.get("inputs_stable") is not False and not last.get("side_effect_unknown")):
        runs.append({"scope": last["verify_scope"], "revision": ledger.revision,
                     "commands": commands})
    from agent.verification.completion_gate import has_current_project_build, public_reproduction_profile, requires_paired_tests, requires_project_build
    pair = getattr(ledger, "paired_tests", None) if requires_paired_tests(spec) else None
    if pair and (pair.get("generation") != goal.generation or pair.get("revision") != ledger.revision
                 or not ledger.workspace_evidence or pair.get("workspace") != ledger.workspace_evidence[1]):
        pair = None
    submitted_nodes = (pair or {}).get("submitted", {}).get("nodes", {}).values()
    tests = _test_file_summary(_changed_test_files(spec, progress, artifacts), runs, submitted_nodes)
    verification = {"current": current, "scope": ledger.green_scope if current else "none",
                    "revision": getattr(ledger, "revision", None),
                    "verified_revision": getattr(ledger, "verified_revision", None),
                    "commands": commands,
                    "runs": runs, "test_files": tests,
                    "record_current": bool(current and last and last.get("test_ok")
                                           and last.get("revision") == ledger.revision),
                    "reused": bool(last and last.get("verification_reused"))}
    from agent.runtime.script_runtime import runtime_report
    script = runtime_report(goal, ledger, spec)
    if script is not None:
        verification["script_runtime"] = script
        if acceptance == "script_runtime" and script["verdict"] == "failure_resolved":
            verification.update(current=True, scope="script_runtime", verified_revision=ledger.revision, record_current=True)
    status_text = {"done": "任务完成", "done_unverified": "任务结束，尚未验证", "blocked": "任务受阻",
                   "max_steps": "达到节点预算，任务未完成", "max_iterations": "达到轮次预算，任务未完成",
                   "timeout": "任务超时，尚未完成"}.get(outcome, "任务尚未完成")
    lines = [f"{status_text}（{outcome}）。"]
    changed_files = getattr(goal, "changed_files", [])
    partial = getattr(goal, "file_changes_partial", False)
    if changed_files:
        lines.append("已确认变更文件：" + "、".join(changed_files) + "。")
    if partial:
        lines.append("部分操作缺少逐文件证据，变更清单可能不完整。")
    if artifacts:
        lines.append("已提交产物：" + "、".join(name.replace("\\", "/") for name in artifacts) + "。")
    if progress is not None:
        lines.append(f"已登记计划步骤 {len(progress.completed)}/{len(progress.plan.tasks)}。")
    conflict = getattr(goal, "test_conflict_evidence", None)
    if outcome == "blocked" and conflict is not None:
        verification["test_conflict"] = deepcopy(conflict)
        lines.append(f"只写测试任务的当前版本存在 {conflict['failed_count']} 个新增测试体失败，保留失败测试与执行证据。")
        lines.append("失败用例：" + "、".join(conflict["failed_nodes"][:5]) + "。")
        lines.append("未证明断言、规格或实现哪一方有误；需确认预期行为或另行授权修复实现。未批准完成。")
    if script is not None:
        baseline = script.get("baseline") or {}
        latest = script.get("latest") or {}
        lines.append(f"登记脚本 {script['profile']['entrypoint']}：原始运行 {baseline.get('status', '未复现')}，"
                     f"最新运行 {latest.get('status', '未验证')}。")
        if script["verdict"] == "failure_resolved":
            lines.append("同一固定容器配置下，原始脚本非零退出，修复版本正常退出；这不代表全部功能正确。")
    from agent.verification.requirement_evidence import requirement_evidence
    requirements = requirement_evidence(goal, ledger, spec=spec)
    if requirements:
        labels = {"passed": "指定检查通过", "failed": "指定检查失败", "unverified": "指定检查缺少有效通过证据",
                  "unbound": "尚未绑定独立行为检查"}
        lines.append("逐项需求验证：")
        for row in requirements:
            checks = "、".join(f"{c['nodeid']} ({c['status']})" for c in row["checks"])
            lines.append(f"- 步骤 {row['step_id']} 需求 {row['requirement_id']}：{row['value']} — {labels[row['status']]}"
                         + (f"；{checks}" if checks else ""))
        verification["requirements"] = requirements
    from agent.verification.test_delivery import delivery_evidence
    deliveries = delivery_evidence(goal, ledger, spec=spec)
    if deliveries:
        verification["test_delivery"] = deliveries
        for row in deliveries:
            labels = {"passed": "新增/修改的测试函数已执行并通过", "unverified": "缺少有效执行证据",
                      "not_required": "用户未要求运行验证"}
            lines.append(f"测试交付步骤 {row['step_id']}：{labels[row['status']]}。")
        lines.append("测试执行证据不等同于已证明需求覆盖或缺陷检出能力。")
    from agent.verification.structured_pairs import current_pair_rows, requires_structured_pairs
    if requires_structured_pairs(spec):
        pairs = current_pair_rows(goal, ledger)
        verification["structured_pairs"] = deepcopy(pairs)
        if not pairs:
            lines.append("当前任务缺少有效的关联双版本验证证据。")
        labels = {"distinguishes_change": "原版测试体失败、提交版通过",
                  "passes_both": "两个版本均通过，未观察到区分能力",
                  "different_tests": "两个版本执行的用例不一致",
                  "unusable_execution": "缺少可用的双版本执行证据",
                  "both_failed": "两个版本均失败", "submission_regressed": "提交版失败"}
        for row in pairs:
            lines.append(f"测试步骤 {row['step_id']} 与实施步骤 {row['related_steps']} 的双版本对照："
                         f"{labels.get(row['verdict'], row['verdict'])}。")
    from agent.verification.test_quality import current_quality_rows, quality_tasks
    if quality_tasks(spec):
        quality = current_quality_rows(goal, ledger)
        verification["test_quality"] = deepcopy(quality)
        if not quality:
            lines.append("独立测试质量评估：缺少当前有效的质量证据（不影响基础执行验收）。")
        for row in quality:
            lines.append(f"独立测试步骤 {row['step_id']} 质量评估（{row['status']}，非完成闸门）：")
            for subject in row["subjects"]:
                coverage = subject.get("coverage", {})
                name = subject.get("file") or "未定位被测对象"
                if subject.get("symbol"):
                    name += "::" + subject["symbol"]
                if coverage.get("status") == "observed":
                    lines.append(f"- {name}：观测到 {coverage['executed']}/{coverage['total']} 个 AST 函数语句行执行。")
                else:
                    lines.append(f"- {name}：未获得可用的语句行覆盖证据。")
            if row.get("mutation_score") is not None:
                lines.append(f"- 抽样变异：检出 {row['killed']}/{row['killed'] + row['survived']} 个可判定变体；"
                             f"共抽样 {row['sampled_count']}/{row['candidate_count']} 个候选。")
            elif row.get("reason"):
                lines.append("- " + row["reason"])
            else:
                lines.append("- 没有可判定的变异样本，本次不计算变异分数。")
        lines.append("质量指标仅代表本次观测和抽样，不证明全部需求覆盖；存活变体可能是等价变异。")
    if acceptance == "script_runtime":
        if script is None or script["verdict"] != "failure_resolved":
            lines.append("尚无有效的脚本故障修复运行证据。")
        else:
            lines.append("本任务采用脚本运行验收，未声称执行 pytest 回归测试。")
    elif acceptance == "none":
        lines.append("验收要求：未要求运行验证。")
    elif acceptance == "buggy_regression":
        from tools.verification.regression_evidence import observed_regression

        probe = {"status": "no_current_run"}
        if ledger and ledger.observed_workspace and last and last["revision"] == ledger.revision:
            probe = observed_regression(last, tests)
            if probe["status"] in ("call_failed", "all_passed") and "behavior_review" in last:
                verification["behavior_review"] = last["behavior_review"]
        verification["buggy_regression"] = probe
        if probe["status"] == "call_failed":
            lines.append("缺陷版上观察到测试体失败；修复版上的结果由独立评测确认。")
        elif probe["status"] == "all_passed":
            lines.append("生成的测试在缺陷版上全部通过，本次执行未复现缺陷。")
        else:
            lines.append("缺少当前缺陷版上有效的测试体失败记录。")
    elif current and (acceptance != "tests" or ledger.green_scope == "full"):
        label = "公开测试" if public_reproduction_profile(spec) else "验证"
        lines.append(f"当前版本{label}通过（{ledger.green_scope}，revision={ledger.revision}）。")
        if verification["record_current"]:
            for run in runs or [{"scope": last["verify_scope"], "commands": commands}]:
                for command in run["commands"]:
                    counts = command.get("counts")
                    if isinstance(counts, dict):
                        rendered = ", ".join(f"{v} {k}" for k, v in counts.items())
                        lines.append(f"[{run['scope']}] {command.get('command', '')}：{rendered}。")
            if verification["reused"]:
                lines.append("复用了有效验证记录，本次未重新执行测试。")
    elif last and last.get("revision") == ledger.revision and last.get("test_ok") is False:
        lines.append("当前版本验证未通过。")
    elif acceptance == "tests":
        lines.append("当前版本待完整验证。")
    else:
        lines.append("当前版本没有有效的验证通过记录。")
    for name, observed in tests.items():
        if observed["nodes"]:
            states = sorted({state for values in observed["nodes"].values() for state in values})
            detail = f"观察到 {len(observed['nodes'])} 个用例（{', '.join(states)}）"
        elif observed["status"] == "not_in_observed_nodes":
            detail = "已记录的 pytest 用例中没有这个文件"
        else:
            detail = "没有当前版本的 pytest 用例执行证据"
        lines.append(f"{name}：{detail}。")
    if requires_paired_tests(spec):
        verification["paired_tests"] = deepcopy(pair)
        if pair and pair["verdict"] == "distinguishes_change":
            lines.append("新增测试在原始实现上触发测试体失败，在提交实现上全部通过。")
        elif pair:
            lines.append(f"新增测试双版本对照：{pair['verdict']}。")
    if requires_project_build(spec):
        build_current = has_current_project_build(goal, ledger)
        verification["build_passed"] = build_current
        lines.append("当前版本项目构建通过。" if build_current else "当前版本缺少有效的构建通过记录。")
    if profile := public_reproduction_profile(spec):
        repro = getattr(ledger, "public_reproduction", None)
        if repro and (repro.get("generation") != goal.generation or repro.get("revision") != ledger.revision
                      or repro.get("profile") != profile or not ledger.workspace_evidence
                      or repro.get("workspace") != ledger.workspace_evidence[1]):
            repro = None
        verification["public_reproduction"] = deepcopy(repro)
        verdict = repro["verdict"] if repro else "pending"
        if verdict == "resolved":
            lines.append("题面示例在原始版本复现缺陷，在当前版本表现符合预期。")
        elif verdict == "still_reproduces":
            lines.append("题面示例在原始版本和当前版本都复现了缺陷。")
        else:
            lines.append(f"公开复现 {profile} 缺少有效的修复证据（{verdict}）。")
    reason = getattr(goal, "block_reason", None)
    if reason:
        lines.append("阻塞原因：" + str(reason))
    return {"outcome": outcome, "objective": objective, "acceptance": acceptance,
            "changed_files": changed_files, "changed_files_partial": partial,
            "artifacts": artifacts, "completed_steps": list(progress.completed) if progress else [],
            "total_steps": len(progress.plan.tasks) if progress else None,
            "verification": verification, "reason": reason, "text": "\n".join(lines)}
