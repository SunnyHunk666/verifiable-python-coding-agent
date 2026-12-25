"""从 trace 里抽取失败归因特征，把「失败」拆成可解释的机制。

为什么要这么做：
    评测只告诉我们哪题失败，不告诉我们是**为什么**。而「为什么」决定下一步改
    什么：是搜索不足（没改代码）、改完没验证、验证了但改错、还是预算耗尽。
    这些都能从 trace 里直接数出来，不需要再跑一次 LLM。

归因桶（互斥，按顺序判定）：
    timeout            报告里 outcome=timeout —— 墙钟预算先于机制失效，单独一档
    no_mutation        全程没写文件 → 探索/推理阶段就用光了预算
    no_test_after_edit 改了，但最后一次修改之后没跑过**测试运行器**
    test_still_fail    最后一次修改之后跑过测试，仍然挂

    注意 `no_test_after_edit` 的口径 = 验证闸门（VerifyLedger）的口径：
    只认 pytest/unittest/tox 这类运行器。agent 用复现脚本验证的情况
    单独记在 `repro_runs` 里，不算进桶 —— 这个差额本身就是 §5.2 的缺陷。

辅助特征（不参与分类，只用于解释）：
    write_calls / edit_calls   整文件重写 vs 局部编辑
    calls_after_last_mutation  最后一次改动之后又花了多少调用
    test_runs / repro_runs     跑测试运行器的次数 / 跑自建复现的次数
    touched_test_files         是否改过测试文件本身（走偏信号）
    max_loop_level             死循环分级响应的最高级别

用法：
    # 单个 trace 目录 + 对应报告
    python evals/failure_taxonomy.py evals/reports/traces/<run_id> \\
        --report evals/reports/eval_xxx.json

    # 多份报告（按报告里的 run_id 自动找轨迹），合并成一张表
    python evals/failure_taxonomy.py \
        --reports evals/reports/failure_rerun/shard*/eval_*.json \
        --json evals/reports/failure_rerun/summary.json
"""

from __future__ import annotations

import argparse
import glob
import json
import re
import sys
from pathlib import Path

_EVAL_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _EVAL_DIR.parent
for _p in (_PROJECT_ROOT, _EVAL_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

_WRITE_RX = re.compile(
    r"(?<![0-9])>>?(?!&)"          # 重定向（忽略 2>&1 / 2>/dev/null）
    r"|\btee\b|\bsed\s+-i\b|\brm\b|\bmv\b|\bcp\b|\btouch\b|\bmkdir\b"
    r"|\bgit\s+(?:commit|apply|checkout|reset|stash|add|merge|rebase)\b")
_NOOP_REDIRECT_RX = re.compile(r"\d?>>?\s*/dev/null|\d?>&\d|\d?>\s*nul\b")
_TEST_CMD_RX = re.compile(
    r"\b(pytest|py\.test|python\s+-m\s+pytest|unittest|tox|nox)\b", re.IGNORECASE)

# 只看首词就能判定「不改文件」的命令。`cd` 单独处理：它只影响后续 segment。
_READONLY_BASH = (
    "ls", "cat", "head", "tail", "grep", "rg", "find", "wc", "diff", "sed",
    "pwd", "echo", "printf", "which", "type", "stat", "file", "tree",
    "python -c", "python3 -c", "python -", "git status", "git diff",
    "git log", "git show", "pytest", "python -m pytest", "true", "test",
    "sleep", "date", "env", "printenv", "cd",
)


# ---------------------------------------------------------------------------
# trace 读取
# ---------------------------------------------------------------------------

def load_steps(trace_path: Path) -> list[dict]:
    steps = []
    with Path(trace_path).open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                steps.append(json.loads(line))
            except json.JSONDecodeError:
                continue   # 超时强杀可能留下半行
    return steps


def _args(call: dict) -> dict:
    a = call.get("arguments")
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except json.JSONDecodeError:
            return {"_raw": a}
    return a if isinstance(a, dict) else {"_raw": a}


def flatten(steps: list[dict]) -> list[dict]:
    """按调用顺序展开（一步可能有多个并行调用）。"""
    return [c for s in steps for c in (s.get("tool_calls") or [])]


# ---------------------------------------------------------------------------
# 分类判据
# ---------------------------------------------------------------------------

def _bash_is_mutation(command: str) -> bool:
    """bash 命令有没有写文件。

    按 `&& / || / ; / 换行` 拆 segment 逐条判断，这样
    `cd _scratch && python -c "..."` 不会被误判成改动。
    """
    cmd = (command or "").strip().lower()
    if not cmd:
        return False
    cmd = _NOOP_REDIRECT_RX.sub(" ", cmd)
    if _WRITE_RX.search(cmd):
        return True
    for seg in re.split(r"&&|\|\||;|\n", cmd):
        seg = seg.strip()
        if not seg or seg.startswith("cd "):
            continue
        if not seg.startswith(_READONLY_BASH):
            return True
    return False


def is_mutation(call: dict) -> bool:
    name = call.get("name")
    if name in ("write", "edit", "apply_patch"):
        return True
    if name == "bash":
        return _bash_is_mutation(str(_args(call).get("command", "")))
    return False


_PY_SCRIPT_RX = re.compile(r"\bpython3?\s+(?:-u\s+)?[\"']?[\w./\\-]+\.py\b")
_PY_INLINE_ASSERT_RX = re.compile(r"\bpython3?\s+-c\b[\s\S]*\bassert\b")


def is_test_run(call: dict) -> bool:
    """跑的是标准测试运行器（pytest / unittest / tox…）。

    注意用词边界而不是 `"pytest" in cmd`：沙盒目录名形如
    `eval_pytest-dev__pytest-5559_ab12`，子串匹配会把 `git diff` 也算成跑测试。
    """
    return (call.get("name") == "bash"
            and bool(_TEST_CMD_RX.search(str(_args(call).get("command", "")))))


def is_repro(call: dict) -> bool:
    """是不是一次「自建复现」——跑自写脚本或带 assert 的 `python -c`。

    和 `is_test_run` 分开统计是刻意的：**验证闸门只认 `is_test_run`**，
    而系统提示让 agent 写的是复现脚本。两者的差额就是 §5.2 那个缺陷
    （5205 用复现脚本验过，闸门却说「没有验证通过」）。
    """
    if call.get("name") != "bash":
        return False
    cmd = str(_args(call).get("command", ""))
    return bool(_PY_SCRIPT_RX.search(cmd) or _PY_INLINE_ASSERT_RX.search(cmd))


def _touches_test_file(call: dict) -> bool:
    if call.get("name") not in ("write", "edit", "apply_patch"):
        return False
    return "test" in Path(str(_args(call).get("path", ""))).name.lower()


# ---------------------------------------------------------------------------
# 单条轨迹
# ---------------------------------------------------------------------------

def analyze_trace(trace_path: Path, outcome: str | None = None,
                  passed: bool | None = None) -> dict:
    steps = load_steps(trace_path)
    calls = flatten(steps)

    mut_idx = [i for i, c in enumerate(calls) if is_mutation(c)]
    test_idx = [i for i, c in enumerate(calls) if is_test_run(c)]
    repro_idx = [i for i, c in enumerate(calls) if is_repro(c)]
    last_mut = mut_idx[-1] if mut_idx else None
    verified = bool(last_mut is not None and any(i > last_mut for i in test_idx))

    final_text = ""
    for s in reversed(steps):
        if (s.get("content") or "").strip() and not s.get("tool_calls"):
            final_text = s["content"]
            break

    if outcome == "timeout":
        bucket = "timeout"
    elif not mut_idx:
        bucket = "no_mutation"
    elif not verified:
        bucket = "no_test_after_edit"
    else:
        bucket = "test_still_fail"

    return {
        "task": Path(trace_path).name.removesuffix(".trace.jsonl"),
        "outcome": outcome,
        "passed": passed,
        "bucket": bucket,
        "rounds": len(steps),
        "empty_rounds": sum(
            1 for s in steps
            if not (s.get("content") or "").strip() and not (s.get("tool_calls") or [])),
        "calls": len(calls),
        "mutation_calls": len(mut_idx),
        "write_calls": sum(1 for c in calls if c.get("name") == "write"),
        "edit_calls": sum(1 for c in calls if c.get("name") == "edit"),
        "test_runs": len(test_idx),
        "repro_runs": len(repro_idx),
        "test_after_last_mutation": verified,
        "calls_after_last_mutation": (
            len(calls) - last_mut - 1 if last_mut is not None else None),
        "touched_test_files": sum(1 for c in calls if _touches_test_file(c)),
        "tool_errors": sum(1 for c in calls if c.get("is_error")),
        "max_loop_level": max((s.get("loop_level") or 0 for s in steps), default=0),
        "goal_complete_calls": sum(1 for c in calls if c.get("name") == "goal_complete"),
        "final_chars": len(final_text),
        "final_head": final_text[:160].replace("\n", " "),
    }


# ---------------------------------------------------------------------------
# 目录 / 报告
# ---------------------------------------------------------------------------

def analyze_dir(trace_dir: Path, report_path: Path | None = None) -> dict:
    labels: dict[str, dict] = {}
    if report_path is not None:
        payload = json.loads(Path(report_path).read_text(encoding="utf-8"))
        for t in payload.get("tasks", []):
            labels[t["task_id"]] = {
                "outcome": t.get("outcome"), "passed": bool(t.get("passed")),
                "duration_s": t.get("duration_s"),
                "tokens_input": t.get("tokens_input"),
                "grader_reason": t.get("grader_reason"),
            }

    rows = []
    for p in sorted(Path(trace_dir).glob("*.trace.jsonl")):
        tid = p.name.removesuffix(".trace.jsonl")
        lab = labels.get(tid, {})
        row = analyze_trace(p, lab.get("outcome"), lab.get("passed"))
        row.update({k: lab.get(k) for k in
                    ("duration_s", "tokens_input", "grader_reason")})
        rows.append(row)

    return _summarize(rows, str(trace_dir),
                      str(report_path) if report_path else None)


def analyze_reports(report_paths: list[Path]) -> dict:
    """多份报告合并；轨迹按报告 meta 里的 run_id 定位。"""
    rows = []
    for rp in report_paths:
        payload = json.loads(Path(rp).read_text(encoding="utf-8"))
        run_id = payload.get("meta", {}).get("run_id")
        trace_dir = (_PROJECT_ROOT / "evals/reports/traces" / str(run_id)
                     if run_id else None)
        for t in payload.get("tasks", []):
            tid = t["task_id"]
            tp = trace_dir / f"{tid}.trace.jsonl" if trace_dir else None
            row = (analyze_trace(tp, t.get("outcome"), bool(t.get("passed")))
                   if tp and tp.exists()
                   else {"task": tid, "outcome": t.get("outcome"),
                         "passed": bool(t.get("passed")), "bucket": "no_trace"})
            row.update({
                "run_id": run_id,
                "duration_s": t.get("duration_s"),
                "tokens_input": t.get("tokens_input"),
                "grader_reason": t.get("grader_reason"),
            })
            rows.append(row)
    return _summarize(rows, None, None)


def _summarize(rows: list[dict], trace_dir, report) -> dict:
    buckets: dict[str, int] = {}
    for r in rows:
        buckets[r["bucket"]] = buckets.get(r["bucket"], 0) + 1
    return {
        "trace_dir": trace_dir,
        "report": report,
        "n": len(rows),
        "passed": sum(1 for r in rows if r.get("passed")),
        "buckets": buckets,
        "rows": rows,
    }


def _print(res: dict) -> None:
    print("=" * 104)
    if res["trace_dir"]:
        print(f"轨迹目录: {res['trace_dir']}")
    print(f"任务数: {res['n']}　通过: {res['passed']}　分桶: {res['buckets']}")
    print("-" * 104)
    print(f"{'task':40s} {'pass':>5s} {'out':8s} {'bucket':18s} {'rounds':>6s} "
          f"{'calls':>5s} {'mut':>3s} {'wr':>3s} {'ed':>3s} {'test':>4s} "
          f"{'repro':>5s} {'dur':>5s}")
    for r in res["rows"]:
        print(f"{r['task'][:40]:40s} {str(r.get('passed')):>5s} "
              f"{(r.get('outcome') or '-'):8s} {r['bucket']:18s} "
              f"{r.get('rounds', 0):6d} {r.get('calls', 0):5d} "
              f"{r.get('mutation_calls', 0):3d} {r.get('write_calls', 0):3d} "
              f"{r.get('edit_calls', 0):3d} {r.get('test_runs', 0):4d} "
              f"{r.get('repro_runs', 0):5d} "
              f"{round(r.get('duration_s') or 0):5d}")
    print("=" * 104)


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    ap = argparse.ArgumentParser(description="从 trace 抽取失败归因特征")
    ap.add_argument("path", nargs="?", help="trace 目录")
    ap.add_argument("--report", default=None, help="对应单份报告 JSON")
    ap.add_argument("--reports", nargs="+", default=None,
                    help="多份报告 JSON（按 run_id 定位轨迹）")
    ap.add_argument("--json", default=None, help="把完整结果写到该 JSON 文件")
    args = ap.parse_args()

    if args.reports:
        reports = [p for pat in args.reports for p in sorted(glob.glob(pat))]
        res = analyze_reports([Path(p) for p in reports])
    elif args.path:
        res = analyze_dir(Path(args.path),
                          Path(args.report) if args.report else None)
    else:
        ap.error("需要 trace 目录，或 --reports")

    _print(res)
    if args.json:
        Path(args.json).write_text(
            json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入: {args.json}")


if __name__ == "__main__":
    main()
