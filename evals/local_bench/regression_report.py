"""Per-test diagnostics for the offline paired grader, also usable on archived trials."""
from collections import Counter, defaultdict
from html import escape
from pathlib import PurePosixPath


def _path(name):
    return PurePosixPath(name.replace("\\", "/")).as_posix()


def _index(trial):
    index = defaultdict(list)
    for item in trial.get("items", []):
        # Parameter values may themselves contain backslashes.
        prefix, separator, suffix = item["nodeid"].partition("::")
        index[_path(item["file"]), _path(prefix) + separator + suffix].append(item)
    return index


def _run_info(trial, missing_files):
    code = trial.get("exit_code")
    errors = trial.get("collection_errors") or []
    if not trial:
        status = "not_run"
    elif trial.get("timed_out"):
        status = "timeout"
    elif errors:
        status = "collection_error"
    elif trial.get("infrastructure_errors"):
        status = "infrastructure_error"
    elif code == 5:
        status = "no_tests"
    elif code in (0, 1):
        status = "finished"
    else:
        status = "execution_error"
    return {"status": status, "exit_code": code, "collection_errors": errors, "unobserved_files": missing_files}


def _node_info(items, run):
    if not items:
        return {"status": "missing" if run["status"] in ("finished", "no_tests") else "not_observed"}
    if len(items) > 1:
        return {"status": "duplicate"}
    item, = items
    phases = item["phases"]
    call = phases.get("call", {})
    if any(phases.get(s, {}).get("outcome") == "failed" for s in ("setup", "teardown")):
        status = "fixture_error"
    elif item.get("strict_xpass"):
        status = "strict_xpass"
    elif any(p.get("xfail") and p["outcome"] == "skipped" for p in phases.values()):
        status = "xfailed"
    elif call.get("xfail") and call.get("outcome") == "passed":
        status = "xpassed"
    elif any(p["outcome"] == "skipped" for p in phases.values()):
        status = "skipped"
    elif all(phases.get(s, {}).get("outcome") == "passed" for s in ("setup", "teardown")):
        status = call.get("outcome", "incomplete")
    else:
        status = "incomplete"
    info = {"status": status}
    if status not in ("passed", "failed"):
        info["phases"] = {s: p["outcome"] for s, p in phases.items()}
    for key in ("failure_kind", "failure_locations"):
        if key in item:
            info[key] = item[key]
    return info


def comparison_fields(grade):
    """Summarize observed transitions independently of the recorded whole-submission score."""
    files = {_path(name) for name in grade.get("changed", [])}
    indices, runs = {}, {}
    for version in ("buggy", "fixed"):
        trial = grade.get("trials", {}).get(version, {})
        index = indices[version] = _index(trial)
        runs[version] = _run_info(trial, sorted(files - {file for file, _ in index}))

    counts = Counter()
    nodes = []
    for key in sorted(indices["buggy"].keys() | indices["fixed"].keys()):
        file, nodeid = key
        if file not in files:
            continue
        left, right = (_node_info(indices[v].get(key), runs[v]) for v in ("buggy", "fixed"))
        a, b = left["status"], right["status"]
        transition = f"{a}_to_{b}" if {a, b} <= {"passed", "failed"} else "not_comparable"
        counts[transition] += 1
        nodes.append({"file": file, "nodeid": nodeid, "buggy": left, "fixed": right, "transition": transition})

    witness = None
    if counts["failed_to_passed"]:
        witness = True
    elif grade.get("reason") == "no changed files" or (
        nodes and not counts["not_comparable"]
        and all(r["status"] == "finished" and not r["unobserved_files"] for r in runs.values())
    ):
        witness = False
    return {"has_distinguishing_test": witness, "node_comparison": {"runs": runs, "counts": dict(counts), "nodes": nodes}}


_LABELS = {"passed": "通过", "failed": "失败", "fixture_error": "准备或清理失败", "missing": "未收集到",
           "not_observed": "没有执行证据", "skipped": "跳过", "incomplete": "阶段记录不全",
           "duplicate": "同一标识有多条记录", "xfailed": "预期失败", "xpassed": "意外通过",
           "strict_xpass": "严格模式意外通过", "finished": "执行结束", "not_run": "未执行",
           "timeout": "超时", "collection_error": "收集失败", "infrastructure_error": "运行环境或阶段出错",
           "no_tests": "没有收集到测试", "execution_error": "执行异常"}


def _code(value):
    return "<code>" + escape(str(value)).replace("|", "&#124;").replace("\n", " ") + "</code>"


def _cell(info):
    text = _LABELS[info["status"]]
    if info["status"] == "fixture_error":
        text += " (" + ", ".join(s for s, value in info["phases"].items() if value == "failed") + ")"
    for stage, loc in info.get("failure_locations", {}).items():
        text += " " + _code(f"{stage} {loc['file']}:{loc['line']}")
    return text


def render_comparison(grade):
    report = grade["node_comparison"]
    witness = {True: "有", False: "无", None: "证据不足"}[grade["has_distinguishing_test"]]
    lines = [f"整份提交{'通过' if grade['passed'] else '未通过'}。缺陷版失败且修复版通过的用例：{witness}。"]
    counts = report["counts"]
    if counts:
        labels = {"failed_to_passed": "失败→通过", "failed_to_failed": "失败→失败",
                  "passed_to_passed": "通过→通过", "passed_to_failed": "通过→失败", "not_comparable": "缺少可比结果"}
        lines.extend(["", "逐用例计数（缺陷版→修复版）：" +
                      "，".join(f"{name} {counts[key]}" for key, name in labels.items() if counts.get(key)) + "。"])
    for version, label in (("buggy", "缺陷版"), ("fixed", "修复版")):
        run = report["runs"][version]
        if run["status"] != "finished":
            lines.append(f"{label}：{_LABELS[run['status']]}（退出码 {run['exit_code']}）。")
        if run["collection_errors"]:
            lines.append("收集失败的目标：" + "、".join(map(_code, run["collection_errors"])))
        if run["unobserved_files"]:
            lines.append(f"{label}没有用例记录的文件：" + "、".join(map(_code, run["unobserved_files"])))
    if report["nodes"]:
        lines.extend(["", "| 用例 ID | 缺陷版 | 修复版 |", "|---|---|---|"])
        for node in report["nodes"]:
            label = _code(node["nodeid"])
            if node["nodeid"].partition("::")[0] != node["file"]:
                label = _code(node["file"]) + " · " + label
            lines.append(f"| {label} | {_cell(node['buggy'])} | {_cell(node['fixed'])} |")
    return "\n".join(lines) + "\n"


def publish_comparison(grade, folder):
    grade = {**grade, **comparison_fields(grade)}
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "test_comparison.md").write_text(render_comparison(grade), encoding="utf-8")
    return grade
