"""离线回放历史 bash 调用，比较安全层改动的拒绝率。

为什么要有这个脚本：
    改安全规则不能只看单测 —— 单测证明「该放行的放行」，回答不了
    「在真实评测轨迹上少拒了多少、有没有把该拦的放过去」。
    这里把已落盘 trace 里的每条 bash 命令重新喂给**当前**安全层，
    用 trace 里出现过的沙盒目录当 cwd，做 before/after 对照，不重跑 LLM。

口径说明（别过度解读）：
    - 重放的 cwd 是从命令文本里推断的沙盒路径（`.../eval_<task>_<rand>`），
      沙盒早已删除，路径不可达；安全层做的是静态归一化，不要求路径存在。
      推断不到时退回临时目录 —— 此时绝对路径的 cd 会被判越界，属重放误差。
    - 拒绝数是「这条命令会被拦」，不等于「任务会失败」：agent 会改写命令重试。
    - ⚠️ 2026-10-29 之前的 trace 落盘有缺陷（带工具的轮次被写成空 tool_calls，
      实测 40 个可比对任务 0 个对得上）。**分母会偏小**：回放只在 trace 里
      存在的 bash 命令上做统计，被丢掉的命令不会出现在拒绝率里。
      修复后的 trace 没有这个问题；旧报告上的绝对数字要按「下限」读。
    - `--compare-cd` 通过临时关掉 cd 特判来模拟修复前的行为，其余规则不变。

用法：
    python evals/safety_replay.py evals/reports/agent_thinking_merged/eval_merged.json
    python evals/safety_replay.py <report.json> --compare-cd --json out.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections import Counter
from pathlib import Path

_EVAL_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _EVAL_DIR.parent
for _p in (_PROJECT_ROOT, _EVAL_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import tools.builtins.safety as safety
from tools.builtins.safety import RiskLevel, analyze

# 沙盒目录：eval_pytest-dev__pytest-5559_ab12（前后可能是 C:\...\Temp\ 或 /tmp/...）
# 随机后缀里可能带下划线（如 _e00_6986），所以不能用 [a-z0-9]+ 截断。
_SANDBOX_RX = re.compile(
    r"([A-Za-z]:[\\/][^\s\"']*?eval_[\w.-]+?__[\w-]+-\d+_[a-z0-9_]+"
    r"|/[^\s\"']*?eval_[\w.-]+?__[\w-]+-\d+_[a-z0-9_]+)")


# ---------------------------------------------------------------------------
# 轨迹读取
# ---------------------------------------------------------------------------

def _args(call: dict) -> dict:
    a = call.get("arguments")
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except json.JSONDecodeError:
            return {}
    return a if isinstance(a, dict) else {}


def load_bash_calls(trace_path: Path) -> list[str]:
    cmds: list[str] = []
    with trace_path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                step = json.loads(line)
            except json.JSONDecodeError:
                continue
            for c in step.get("tool_calls") or []:
                if c.get("name") != "bash":
                    continue
                cmd = str(_args(c).get("command") or "")
                if cmd:
                    cmds.append(cmd)
    return cmds


def guess_root(cmds: list[str]) -> str:
    """从命令文本里找出本次运行的沙盒目录，作为重放时的 cwd。"""
    for cmd in cmds:
        m = _SANDBOX_RX.search(cmd)
        if m:
            return os.path.realpath(m.group(1))
    return tempfile.mkdtemp()


def _reason_kind(result) -> str:
    text = " ".join(result.reasons)
    if "cd 目标" in text or "'cd'" in text:
        return "cd"
    if "内联代码执行" in text:
        return "python_inline"
    if "不在已知安全命令列表" in text:
        return "unknown_command"
    if result.blocked:
        return "blocked"
    return "other"


# ---------------------------------------------------------------------------
# 回放
# ---------------------------------------------------------------------------

def replay(report_path: Path, compare_cd: bool = False) -> dict:
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    run_id = payload.get("meta", {}).get("run_id")
    tasks = []

    for t in payload.get("tasks", []):
        tid = t["task_id"]
        tp = (_PROJECT_ROOT / "evals/reports/traces" / str(run_id) / f"{tid}.trace.jsonl"
              if run_id else _PROJECT_ROOT / "evals/reports/traces" / f"{tid}.trace.jsonl")
        if not tp.exists():
            continue
        cmds = load_bash_calls(tp)
        if cmds:
            tasks.append((tid, guess_root(cmds), cmds))

    def run(fix_cd: bool) -> dict:
        original = safety._is_cd_segment
        if not fix_cd:
            safety._is_cd_segment = lambda seg: False
        try:
            levels: Counter = Counter()
            kinds: Counter = Counter()
            refused_tasks: set[str] = set()
            total = 0
            for tid, root, cmds in tasks:
                for cmd in cmds:
                    total += 1
                    res = analyze(cmd, root)
                    levels[res.risk_level.value] += 1
                    if res.risk_level in (RiskLevel.DANGEROUS, RiskLevel.BLOCKED):
                        kinds[_reason_kind(res)] += 1
                        refused_tasks.add(tid)
            return {
                "total_bash_calls": total,
                "levels": dict(levels),
                "refused": sum(kinds.values()),
                "refused_rate": round(sum(kinds.values()) / total, 4) if total else 0.0,
                "reasons": dict(kinds),
                "tasks_with_refusal": len(refused_tasks),
            }
        finally:
            safety._is_cd_segment = original

    out = {
        "report": str(report_path),
        "n_tasks": len(tasks),
        "after": run(fix_cd=True),
    }
    if compare_cd:
        out["before"] = run(fix_cd=False)
    return out


def _print(res: dict) -> None:
    print("=" * 78)
    print(f"报告: {res['report']}　有轨迹的任务: {res['n_tasks']}")
    rows = [("修复后", res["after"])] if "before" not in res else [
        ("修复前", res["before"]), ("修复后", res["after"])]
    for label, r in rows:
        print(f"{label}: bash 调用 {r['total_bash_calls']}，拒绝 {r['refused']} "
              f"({r['refused_rate']:.1%})，涉及 {r['tasks_with_refusal']} 题")
        print(f"    等级分布 {r['levels']}")
        print(f"    拒绝原因 {r['reasons']}")
    if "before" in res:
        b, a = res["before"]["refused"], res["after"]["refused"]
        print(f"净减少: {b - a} 次拒绝（{(b - a) / b:.1%}）" if b else "无拒绝")
    print("=" * 78)


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    ap = argparse.ArgumentParser(description="离线回放 bash 调用，比较安全层拒绝率")
    ap.add_argument("report", help="评测报告 JSON（用其 task 列表定位 trace）")
    ap.add_argument("--compare-cd", action="store_true",
                    help="同时模拟关掉 cd 特判（修复前行为）做对照")
    ap.add_argument("--json", default=None, help="把完整结果写到该 JSON 文件")
    args = ap.parse_args()

    res = replay(Path(args.report), compare_cd=args.compare_cd)
    _print(res)
    if args.json:
        Path(args.json).write_text(
            json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入: {args.json}")


if __name__ == "__main__":
    main()
