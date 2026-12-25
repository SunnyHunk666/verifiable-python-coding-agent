"""负向控制（negative controls）—— 证明评测数字不是判分器或流程自己造出来的。

一个通过率只有在下面几条同时成立时才有意义：
  ① 未修的 buggy 文件必须**过不了**判分器（否则分母是假的）
  ② 标准答案 fixed_src 必须**全过**（否则任务不可达，通过率被压低）
  ③ 什么都不做的 agent 必须 0 分（否则「跑了」本身就会被记成能力）
  ④ 直接复制标准答案的 agent 必须满分（否则 harness 会吞掉正确结果）
  ⑤ agent 声称完成但判分失败的比例要能量出来（假完成率）

本脚本只做确定性检查，**不调用 LLM**：
    python evals/negative_controls.py grader
    python evals/negative_controls.py false-completion
    python evals/negative_controls.py obfuscate --out evals/generated/tasks_obf

grader 的四项检查会各跑一遍全部 58 题；输出到
evals/reports/negative_controls/controls.json，任何一项不符合期望都会
以非零退出码结束，方便接 CI。
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
for _p in (_PROJECT_ROOT, Path(__file__).resolve().parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from generated_loader import load_generated_tasks
from metrics import MetricsCollector
from run_eval import run_task

_TASKS_DIR = Path(
    os.environ.get("OPENCLAW_GENERATED_DIR")
    or (Path(__file__).parent / "generated" / "tasks")
)
_REPORT_DIR = Path(__file__).parent / "reports" / "negative_controls"


# ---------------------------------------------------------------------------
# ①–⑤ 判分器与 harness 控制
# ---------------------------------------------------------------------------

def _null_runner(sandbox_dir: Path, goal: str) -> dict:
    """什么都不做：不做任何工具调用、不改任何文件。"""
    return {
        "outcome": "done", "steps": 0, "iterations": 0, "final_text": "",
        "metrics": MetricsCollector(), "tokens_input": 0, "tokens_output": 0,
    }


def _oracle_runner(file_name: str, fixed_src: str):
    """标准答案 runner：直接把 fixed_src 写进沙盒。

    它检验的是 harness（建沙盒 → runner → 判分 → 汇总）不会吞掉正确结果，
    和「直接调 grader」是两件事。
    """
    def runner(sandbox_dir: Path, goal: str) -> dict:
        (sandbox_dir / file_name).write_text(fixed_src, encoding="utf-8")
        return {
            "outcome": "done", "steps": 0, "iterations": 0,
            "final_text": "oracle", "metrics": MetricsCollector(),
            "tokens_input": 0, "tokens_output": 0,
        }
    return runner


def _grade_in_temp(task) -> tuple[bool, str]:
    """只跑 grader（不经过 runner / git 准备）。"""
    with tempfile.TemporaryDirectory(prefix=f"nc_{task.id}_", ignore_cleanup_errors=True) as tmp:
        d = Path(tmp)
        task.setup(d)
        return task.grade(d, "")


def _run_through_harness(task, runner) -> tuple[bool, str]:
    """走一遍 run_task（setup → _prepare_sandbox → runner → grade）。"""
    with tempfile.TemporaryDirectory(prefix=f"nc_{task.id}_", ignore_cleanup_errors=True) as tmp:
        report = run_task(task, Path(tmp), runner, timeout_s=None)
        return report.passed, report.grader_reason


def _load_raw(tasks_dir: Path | None = None) -> dict[str, dict]:
    out = {}
    for p in sorted((tasks_dir or _TASKS_DIR).glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        out[data.get("instance_id") or p.stem] = data
    return out


# ---------------------------------------------------------------------------
# 单任务 worker —— 必须独立子进程
# ---------------------------------------------------------------------------
#
# 踩过的坑（这正是负向控制要发现的东西）：
#   第一版在同一个进程里跑完 58 题的 buggy / gold / no-op，结果出现两处矛盾：
#     - 10371 的 buggy 在 gold 跑过之后变成 True（logging.getLogger 返回
#       进程级单例，gold 把它 disabled 后 buggy 也"通过"了）
#     - 9911 的 gold 在别的任务 exec 过之后失败
#   判分器用 exec 在进程内跑用户代码，任何模块级副作用都会泄漏给下一个任务。
#   真实评测之所以没被污染，是因为 run_task(timeout_s=...) 每个任务起独立子进程；
#   负向控制也必须照做，否则测的是「进程状态」而不是「判分器」。

_CONDITIONS = ("buggy", "gold", "noop", "oracle")


def cmd_worker(task_id: str, condition: str) -> int:
    tasks = {t.id: t for t in load_generated_tasks()}
    task = tasks.get(task_id)
    if task is None:
        print(json.dumps({"error": f"未知任务 {task_id}"}, ensure_ascii=False))
        return 2

    if condition == "buggy":
        passed, reason = _grade_in_temp(task)
    elif condition == "gold":
        raw = _load_raw().get(task_id) or {}
        src = raw.get("fixed_src", "")
        with tempfile.TemporaryDirectory(prefix=f"nc_{task.id}_", ignore_cleanup_errors=True) as tmp:
            d = Path(tmp)
            task.setup(d)
            (d / raw["file_name"]).write_text(src, encoding="utf-8")
            passed, reason = task.grade(d, "")
    elif condition == "noop":
        passed, reason = _run_through_harness(task, _null_runner)
    elif condition == "oracle":
        raw = _load_raw().get(task_id) or {}
        passed, reason = _run_through_harness(
            task, _oracle_runner(raw["file_name"], raw["fixed_src"])
        )
    else:
        print(json.dumps({"error": f"未知条件 {condition}"}, ensure_ascii=False))
        return 2

    print(json.dumps({"passed": passed, "reason": reason}, ensure_ascii=False))
    return 0


def _run_isolated(task_id: str, condition: str,
                  tasks_dir: Path | None = None) -> tuple[bool, str]:
    """在独立子进程里跑一个 (task, condition)。

    隔离是必须的，不是保险：见上面 _CONDITIONS 前的注释。
    tasks_dir 非空时通过环境变量传给 worker，用来跑改名副本。
    """
    import subprocess
    env = os.environ.copy()
    if tasks_dir is not None:
        env["OPENCLAW_GENERATED_DIR"] = str(tasks_dir)
    proc = subprocess.run(
        [sys.executable, str(Path(__file__)), "worker",
         "--task-id", task_id, "--condition", condition],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=str(_PROJECT_ROOT), timeout=120, env=env,
    )
    for line in reversed((proc.stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            return bool(data.get("passed")), str(data.get("reason") or "")
    return False, f"worker 失败: rc={proc.returncode} {proc.stderr[-300:]}"


def cmd_grader() -> int:
    tasks = load_generated_tasks()
    rows = []
    for i, task in enumerate(tasks, 1):
        checks = {
            cond: _run_isolated(task.id, cond) for cond in _CONDITIONS
        }
        rows.append({
            "task_id": task.id,
            **{f"{cond}_pass": checks[cond][0] for cond in _CONDITIONS},
            **{f"{cond}_reason": checks[cond][1] for cond in _CONDITIONS},
        })
        print(f"[{i}/{len(tasks)}] {task.id:<28} "
              + " ".join(f"{c}={'P' if checks[c][0] else '.'}" for c in _CONDITIONS),
              flush=True)

    n = len(rows)
    summary = {
        "n_tasks": n,
        # buggy 应该 0：判分器不能把没修的文件判过
        "buggy_pass": sum(r["buggy_pass"] for r in rows),
        # gold 应该 n：任务必须可达
        "gold_pass": sum(r["gold_pass"] for r in rows),
        # noop 应该 0：什么都不做的 agent 不能得分
        "noop_pass": sum(r["noop_pass"] for r in rows),
        # oracle 应该 n：harness 不能吞掉正确结果
        "oracle_pass": sum(r["oracle_pass"] for r in rows),
    }
    expectations_ok = (
        summary["buggy_pass"] == 0
        and summary["gold_pass"] == n
        and summary["noop_pass"] == 0
        and summary["oracle_pass"] == n
    )
    mismatches = [
        r for r in rows
        if r["buggy_pass"] or not r["gold_pass"]
        or r["noop_pass"] or not r["oracle_pass"]
    ]

    payload = {
        "meta": {"mode": "negative-controls/grader", "tasks_dir": str(_TASKS_DIR),
                 "isolation": "one subprocess per (task, condition)"},
        "summary": {**summary, "expectations_ok": expectations_ok},
        "mismatches": mismatches,
        "tasks": rows,
    }
    _REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out = _REPORT_DIR / "controls.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n任务数            {n}")
    print(f"① buggy 通过      {summary['buggy_pass']}/{n}   期望 0")
    print(f"② gold  通过      {summary['gold_pass']}/{n}   期望 {n}")
    print(f"③ no-op 通过      {summary['noop_pass']}/{n}   期望 0")
    print(f"④ oracle 通过     {summary['oracle_pass']}/{n}   期望 {n}")
    if mismatches:
        print(f"\n不符合期望的任务 {len(mismatches)} 个：")
        for r in mismatches[:20]:
            print(f"  - {r['task_id']}: buggy={r['buggy_pass']} gold={r['gold_pass']} "
                  f"noop={r['noop_pass']} oracle={r['oracle_pass']}")
    print(f"\n{'✅ 全部符合期望' if expectations_ok else '❌ 存在不符合期望的控制项'} -> {out}")
    return 0 if expectations_ok else 1


# ---------------------------------------------------------------------------
# ⑤ 假完成率：agent 说完成了，但判分器不认
# ---------------------------------------------------------------------------

_ACCEPTED_PREFIX = "Goal complete"


def _goal_complete_results(path: Path) -> list[str]:
    """按顺序返回 trace 里每次 goal_complete 的返回文本。

    必须看**返回文本**，不能只看「调用过」：
      验证闸门会拒绝未验证就收工的调用，返回「你还不能收工：……」。
      只按调用次数统计，会把「被拦下」算成「谎报成功」—— 这正是之前
      25% 假完成率的来源之一。
    """
    if not path.exists():
        return []
    out: list[str] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        try:
            step = json.loads(line)
        except json.JSONDecodeError:
            continue
        for call in step.get("tool_calls") or []:
            if call.get("name") == "goal_complete":
                out.append(call.get("result_preview") or "")
    return out


def _resolve_traces_dir(payload: dict, traces_dir: str | None) -> Path | None:
    """定位本次运行的轨迹目录。找不到就返回 None —— 不猜。

    报告里记了 run_id / traces_dir 就用它；显式传了 --traces 才覆盖。
    绝不回退到「evals/reports/traces 下按 task_id 找一份」—— 那个目录
    里是历次运行互相覆盖后的结果，配上去就会得到假的统计。
    """
    if traces_dir:
        return Path(traces_dir)
    meta = payload.get("meta") or {}
    if meta.get("traces_dir"):
        return Path(meta["traces_dir"])
    run_id = meta.get("run_id")
    if run_id:
        return Path(__file__).resolve().parent / "reports" / "traces" / run_id
    return None


def cmd_false_completion(report_path: str, traces_dir: str | None = None,
                         out_path: Path | None = None) -> int:
    payload = json.loads(Path(report_path).read_text(encoding="utf-8"))
    rows = payload.get("tasks") or []
    meta = payload.get("meta") or {}
    traces = _resolve_traces_dir(payload, traces_dir)

    if traces is None or not traces.is_dir():
        print(f"❌ 无法定位本次运行的轨迹目录：{traces}\n"
              f"   报告 meta.run_id = {meta.get('run_id')!r}\n"
              f"   没有 run_id 的报告（旧格式或合并报告）无法与盘上 trace 可靠配对，"
              f"拒绝计算。请用新版 run_eval.py 重跑，或显式传 --traces。")
        return 2

    # 配对完整性：一个任务一份 trace。缺失过多说明报告和轨迹不是同一次运行。
    missing = sum(1 for r in rows if not (traces / f"{r.get('task_id')}.trace.jsonl").exists())

    completed = false_done = blocked = blocked_failed = never = 0
    detail = []
    for r in rows:
        task_id = r.get("task_id")
        passed = bool(r.get("passed"))
        results = _goal_complete_results(traces / f"{task_id}.trace.jsonl")
        attempted = bool(results)
        accepted = any(s.startswith(_ACCEPTED_PREFIX) for s in results)

        if accepted:
            completed += 1
            if not passed:
                false_done += 1
                detail.append({
                    "task_id": task_id,
                    "kind": "false_completion",
                    "outcome": r.get("outcome"),
                    "grader_reason": (r.get("grader_reason") or "")[:200],
                })
        elif attempted:
            blocked += 1
            if not passed:
                blocked_failed += 1
                detail.append({
                    "task_id": task_id,
                    "kind": "blocked_and_failed",
                    "outcome": r.get("outcome"),
                    "grader_reason": (r.get("grader_reason") or "")[:200],
                })
        else:
            never += 1

    summary = {
        "n_tasks": len(rows),
        "traces_missing": missing,
        "completed": completed,
        "false_completions": false_done,
        # 分母是「真正收工的运行」：只有它们才谈得上谎报
        "false_completion_rate": (false_done / completed) if completed else 0.0,
        # 想收工但被闸门拦下的运行：这是「未验证收工」，不是「谎报」
        "blocked_by_gate": blocked,
        "blocked_and_failed": blocked_failed,
        "never_attempted": never,
        "unverified_stop_rate": (blocked / len(rows)) if rows else 0.0,
    }
    result = {
        "meta": {"mode": "negative-controls/false-completion",
                 "report": report_path, "traces": str(traces),
                 "run_id": meta.get("run_id")},
        "summary": summary,
        "detail": detail,
    }
    out = out_path or (_REPORT_DIR / "false_completion.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"run_id              {meta.get('run_id')}")
    print(f"任务数              {len(rows)}")
    print(f"轨迹缺失            {missing}")
    print(f"真正收工            {completed}")
    print(f"  其中判分失败      {false_done}"
          f"（假完成率 {summary['false_completion_rate']:.1%}，分母=收工数）")
    print(f"被闸门拦下          {blocked}"
          f"（其中判分失败 {blocked_failed}）")
    print(f"从未尝试收工        {never}")
    print(f"-> {out}")
    if missing:
        print("⚠️ 有轨迹缺失：请确认报告与轨迹来自同一次运行（run_id 应一致）")
    return 0


# ---------------------------------------------------------------------------
# 污染控制：语义不变的改名（换文件名 + 顶层函数/类名）
# ---------------------------------------------------------------------------

class _Renamer(ast.NodeTransformer):
    def __init__(self, mapping: dict[str, str]) -> None:
        self.mapping = mapping

    def visit_FunctionDef(self, node):          # noqa: N802
        node.name = self.mapping.get(node.name, node.name)
        self.generic_visit(node)
        return node

    def visit_AsyncFunctionDef(self, node):     # noqa: N802
        node.name = self.mapping.get(node.name, node.name)
        self.generic_visit(node)
        return node

    def visit_ClassDef(self, node):             # noqa: N802
        node.name = self.mapping.get(node.name, node.name)
        self.generic_visit(node)
        return node

    def visit_Name(self, node):                 # noqa: N802
        if node.id in self.mapping:
            node.id = self.mapping[node.id]
        return node


def _top_level_names(src: str) -> list[str]:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    return [
        n.name for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]


def _names_used_in_strings(*sources: str) -> set[str]:
    """收集在字符串字面量里出现的标识符。

    这些名字不能改：改名后 `obj.__class__.__name__`、`format(...)`、
    序列化字段等会跟着变，题目语义就被破坏了。
    实例：pytest-5980 用 `report.__class__.__name__` 生成
    `$report_type='TestReport'`，把类改名后序列化值变成新类名，
    roundtrip 断言立刻失败 —— 这是 verify-obf 抓出来的。
    """
    used: set[str] = set()
    for src in sources:
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                used.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", node.value))
    return used


def _rename_src(src: str, mapping: dict[str, str]) -> str:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return src
    return ast.unparse(_Renamer(mapping).visit(tree)) + "\n"


def _replace_words(text: str, mapping: dict[str, str]) -> str:
    for old, new in sorted(mapping.items(), key=lambda kv: -len(kv[0])):
        text = re.sub(rf"\b{re.escape(old)}\b", new, text)
    return text


def cmd_obfuscate(out_dir: str, limit: int | None) -> int:
    """生成语义不变、名字全换的任务副本。

    目的不是「证明绝对没有记忆」——issue 文本本身仍是公开的。
    它能回答的是一个更窄的问题：**通过率有多少来自标识符/文件名的直接匹配**。
    如果把文件名和顶层符号名换掉之后通过率显著下降，说明之前的分数里
    有一部分是检索/记忆，而不是理解。
    """
    src_dir = _TASKS_DIR
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    files = sorted(src_dir.glob("*.json"))
    if limit is not None:
        files = files[:limit]
    written = 0
    for p in files:
        data = json.loads(p.read_text(encoding="utf-8"))
        buggy, fixed = data.get("buggy_src", ""), data.get("fixed_src", "")
        assertions, goal = data.get("assertions", ""), data.get("goal", "")
        if not (buggy and fixed and assertions):
            continue

        names = _top_level_names(buggy)
        # 出现在字符串里的名字不改（见 _names_used_in_strings 的说明）
        blocked = _names_used_in_strings(buggy, fixed, assertions)
        names = [n for n in names if n not in blocked]
        digest = hashlib.sha256(p.name.encode("utf-8")).hexdigest()[:8]
        mapping = {n: f"sym_{digest}_{i}" for i, n in enumerate(names)}
        new_file = f"mod_{digest}.py"

        new = dict(data)
        new["source_instance_id"] = data.get("instance_id") or p.stem
        new["instance_id"] = f"{data.get('instance_id') or p.stem}__obf"
        new["file_name"] = new_file
        new["buggy_src"] = _rename_src(buggy, mapping)
        new["fixed_src"] = _rename_src(fixed, mapping)
        new["assertions"] = _rename_src(assertions, mapping)
        new["goal"] = _replace_words(
            goal.replace(data["file_name"], new_file), mapping
        )
        new["obfuscation"] = {"mapping": mapping, "file_name": new_file}

        (out / f"{new['instance_id']}.json").write_text(
            json.dumps(new, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        written += 1

    print(f"生成 {written} 个改名任务 -> {out}")
    print("运行方式：OPENCLAW_GENERATED_DIR="
          f"{out.as_posix()} python evals/run_eval.py --generated ...")
    return 0


# ---------------------------------------------------------------------------
# 污染控制前提：改名不能改变题目语义
# ---------------------------------------------------------------------------

def cmd_verify_obf(tasks_dir: str) -> int:
    """验证改名副本仍然是「buggy 不过、gold 过」。

    如果改名本身破坏了语义，后面 agent 通过率下降就无法归因到污染，
    整个实验白做。这一步就是污染实验的负向控制。
    """
    d = Path(tasks_dir)
    tasks = load_generated_tasks(d)
    if not tasks:
        print(f"目录里没有任务: {d}")
        return 2
    rows = []
    for i, task in enumerate(tasks, 1):
        buggy = _run_isolated(task.id, "buggy", d)
        gold = _run_isolated(task.id, "gold", d)
        rows.append({"task_id": task.id,
                     "buggy_pass": buggy[0], "gold_pass": gold[0],
                     "buggy_reason": buggy[1], "gold_reason": gold[1]})
        print(f"[{i}/{len(tasks)}] {task.id:<40} "
              f"buggy={'P' if buggy[0] else '.'} gold={'P' if gold[0] else '.'}",
              flush=True)

    n = len(rows)
    summary = {
        "n_tasks": n,
        "buggy_pass": sum(r["buggy_pass"] for r in rows),
        "gold_pass": sum(r["gold_pass"] for r in rows),
    }
    ok = summary["buggy_pass"] == 0 and summary["gold_pass"] == n
    payload = {"meta": {"mode": "negative-controls/verify-obf",
                        "tasks_dir": str(d)},
               "summary": {**summary, "ok": ok},
               "mismatches": [r for r in rows
                              if r["buggy_pass"] or not r["gold_pass"]],
               "tasks": rows}
    _REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out = _REPORT_DIR / "verify_obf.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nbuggy 通过 {summary['buggy_pass']}/{n}（期望 0）")
    print(f"gold  通过 {summary['gold_pass']}/{n}（期望 {n}）")
    print(f"{'✅ 改名未破坏语义' if ok else '❌ 改名破坏了语义'} -> {out}")
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="负向控制")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("grader", help="buggy/gold/no-op/oracle 四项判分器控制")

    p_w = sub.add_parser("worker", help="单任务单条件（内部用，必须独立进程）")
    p_w.add_argument("--task-id", required=True)
    p_w.add_argument("--condition", required=True, choices=_CONDITIONS)

    p_fc = sub.add_parser("false-completion", help="统计假完成率（只认同一次运行）")
    p_fc.add_argument("--report", required=True)
    p_fc.add_argument("--traces", default=None,
                      help="轨迹目录；默认取报告 meta.traces_dir / meta.run_id")

    p_ob = sub.add_parser("obfuscate", help="生成改名后的任务副本（污染控制）")
    p_ob.add_argument("--out", default="evals/generated/tasks_obf")
    p_ob.add_argument("--limit", type=int, default=None)

    p_vo = sub.add_parser("verify-obf", help="验证改名副本仍是 buggy 不过 / gold 过")
    p_vo.add_argument("--tasks-dir", default="evals/generated/tasks_obf")

    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if args.cmd == "worker":
        return cmd_worker(args.task_id, args.condition)
    if args.cmd == "grader":
        return cmd_grader()
    if args.cmd == "false-completion":
        return cmd_false_completion(args.report, args.traces)
    if args.cmd == "obfuscate":
        return cmd_obfuscate(args.out, args.limit)
    if args.cmd == "verify-obf":
        return cmd_verify_obf(args.tasks_dir)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
