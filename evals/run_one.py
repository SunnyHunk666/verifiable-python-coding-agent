"""在 PyCharm 里直接点运行，评测单个任务。

════════════════════════════════════════════════════════════════════
  怎么换任务：只改下面 TASK_ID 这一行（第 40 行附近）
════════════════════════════════════════════════════════════════════

TASK_ID 可以填三类任务中的任意一个：

  1) 降维任务（reduce_pipeline 自动生成，58 个，前缀 pytest-dev__pytest-）
        TASK_ID = "pytest-dev__pytest-10371"

# 只在 TASK_ID = "__replay__" 时用：要回放哪个任务的轨迹
REPLAY_TASK = ""

  2) 手写 SWE 任务（21 个，前缀 swe_）
        TASK_ID = "swe_flask_empty_name"

  3) 基础任务（5 个）
        TASK_ID = "fix_readme_typo"

  不知道有哪些？把 TASK_ID 填成 "__list__"，运行后会打印全部任务 id。
  想重看上次的轨迹、不重跑？填 "__replay__"，并把 REPLAY_TASK 设为任务 id。

════════════════════════════════════════════════════════════════════
  跑完会得到什么
════════════════════════════════════════════════════════════════════
  控制台：逐步骤轨迹（模型说了什么 / 想调什么工具 / 结果是什么 / 哪步报错）
  文件产出一共四份，排查问题按这个顺序看：

    evals/reports/single/<task>.trace.md        人读的轨迹，跑完自动打开
    evals/reports/single/<task>.json            结构化结果 + 完整轨迹
    evals/reports/traces/<task>.trace.jsonl     边跑边刷的原始轨迹（卡死也留得下）
    evals/reports/worker_logs/<task>.log        子进程完整 stdout（含未截断的工具结果）

════════════════════════════════════════════════════════════════════
  重要：结果写到独立目录，绝不污染主进度文件
════════════════════════════════════════════════════════════════════
  主进度文件 evals/reports/progress.jsonl 存放着你那 84 条完整评测记录。
  本脚本把结果写到 evals/reports/single/，所以随便跑、不会覆盖主数据。
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

# ══════════════════════════════════════════════════════════════
#  ↓↓↓  改这里：填你要跑的任务 ID  ↓↓↓
# ══════════════════════════════════════════════════════════════
TASK_ID = "pytest-dev__pytest-6214"

# 超时秒数（降维任务平均 5 分半，慢的会到 10 分钟，建议别低于 600）
TIMEOUT_S = 900.0

# 是否在跑完后自动打开结果文件（PyCharm 里会弹出编辑器标签）
OPEN_RESULT = True
# ══════════════════════════════════════════════════════════════


_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "evals"))

_REPORT_DIR = _ROOT / "evals/reports/single"


def _all_tasks():
    """汇总三类任务。"""
    from tasks import TASKS
    from tasks_swe import SWE_TASKS
    from generated_loader import load_generated_tasks
    return list(TASKS) + list(SWE_TASKS) + load_generated_tasks()


def _list_tasks() -> None:
    from tasks import TASKS
    from tasks_swe import SWE_TASKS
    from generated_loader import load_generated_tasks

    gen = load_generated_tasks()
    print("=" * 70)
    print(f"降维任务（{len(gen)} 个）—— 来源：reduce_pipeline 自动生成")
    print("=" * 70)
    for t in gen:
        print(f"  {t.id}")

    print()
    print("=" * 70)
    print(f"手写 SWE 任务（{len(SWE_TASKS)} 个）")
    print("=" * 70)
    for t in SWE_TASKS:
        print(f"  {t.id}")

    print()
    print("=" * 70)
    print(f"基础任务（{len(TASKS)} 个）")
    print("=" * 70)
    for t in TASKS:
        print(f"  {t.id}")

    print()
    print(f"合计 {len(gen) + len(SWE_TASKS) + len(TASKS)} 个任务。")
    print("把上面的任意一个 id 填到 TASK_ID 即可。")


def _source_of(task_id: str) -> str:
    if task_id.startswith("pytest-dev__pytest-"):
        return "生成任务（自动降维）"
    if task_id.startswith("swe_"):
        return "手写 SWE 任务"
    return "基础任务"


def _print_trace(trace: list[dict], *, max_steps: int = 200) -> None:
    """把逐步轨迹打到控制台 —— 这是排查「为什么没过」的主要依据。

    一次 LLM 回复可能带多个工具调用，它们归在同一步下，用 seq 编号。
    """
    if not trace:
        print("  （没有轨迹数据）")
        return

    shown = trace[:max_steps]
    for step in shown:
        seq = step.get("seq", "?")
        it = step.get("iteration", "?")
        lvl = step.get("loop_level", 0)
        flag = ""
        if lvl >= 3:
            flag = "  ⛔ 死循环L3-硬断"
        elif lvl == 2:
            flag = "  ⚠ 死循环L2-强制收敛"
        elif lvl == 1:
            flag = "  ⚠ 死循环L1-提醒"

        print(f"\n┌─ [步 {seq}] 第{it}轮迭代{flag}")
        print("│")

        content = (step.get("content") or "").strip()
        if content:
            for line in content.splitlines():
                print(f"│  {line}")

        reason = (step.get("reasoning") or "").strip()
        if reason:
            print("│")
            print("│  ⟨思考⟩ " + reason)

        calls = step.get("tool_calls") or []
        for i, tc in enumerate(calls):
            mark = "✗" if tc.get("is_error") else "✓"
            if not tc.get("exists", True):
                mark = "👻"      # 幻觉工具
            print("│")
            print(f"│  [{mark}] {tc.get('name')}({tc.get('arguments')})")
            prev = (tc.get("result_preview") or "").strip()
            if prev:
                for line in prev.splitlines()[:6]:
                    print(f"│       → {line}")

        note = (step.get("note") or "").strip()
        if note:
            print(f"│  ℹ {note}")
        print("└" + "─" * 60)

    if len(trace) > max_steps:
        print(f"\n（轨迹共 {len(trace)} 步，此处只显示前 {max_steps} 步）")


def _write_trace_md(path, task_id: str, report, trace: list[dict]) -> None:
    """另存一份 Markdown，方便扔进编辑器/发给别人看。"""
    lines = [
        f"# 任务轨迹：{task_id}",
        "",
        f"- 结果：**{'通过' if report.passed else '未通过'}**",
        f"- outcome：`{report.outcome}`",
        f"- 步数：{report.steps}　工具调用：{report.tool_calls}　工具错误：{report.tool_errors}",
        f"- Token：输入 {report.tokens_input:,} / 输出 {report.tokens_output:,}",
        f"- 判分理由：{report.grader_reason}",
        "",
        "---",
        "",
    ]
    for step in trace:
        lvl = step.get("loop_level", 0)
        flag = f"　⛔ L{lvl}" if lvl >= 2 else ""
        lines.append(f"## 步 {step.get('seq')}（第 {step.get('iteration')} 轮）{flag}")
        lines.append("")
        content = (step.get("content") or "").strip()
        if content:
            lines.append(content)
            lines.append("")
        reason = (step.get("reasoning") or "").strip()
        if reason:
            lines.append(f"> ⟨思考⟩ {reason}")
            lines.append("")
        for tc in step.get("tool_calls") or []:
            mark = "✗" if tc.get("is_error") else "✓"
            lines.append(f"**`{mark} {tc.get('name')}({tc.get('arguments')})`**")
            lines.append("")
            prev = (tc.get("result_preview") or "").strip()
            if prev:
                lines.append("```")
                lines.append(prev[:2000])
                lines.append("```")
                lines.append("")
        lines.append("---")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def _replay(task_id: str) -> int:
    """把已存下的轨迹重新打一遍（不重新跑任务，几秒钟返回）。"""
    from run_eval import _read_trace_jsonl

    if not task_id:
        print("[错误] 用 __replay__ 模式时，请同时填写 REPLAY_TASK")
        return 1

    jsonl = _ROOT / "evals/reports/traces" / f"{task_id}.trace.jsonl"
    trace = _read_trace_jsonl(jsonl)
    if not trace:
        print(f"[错误] 没有找到轨迹：{jsonl}")
        print()
        print("可能这个任务还没用新版跑过。轨迹是本次新增的能力，")
        print(f"早于本次的评测记录里没有。先跑一次：TASK_ID = \"{task_id}\"")
        return 1

    print("=" * 70)
    print(f"回放轨迹：{task_id}")
    print(f"来源文件：{jsonl}")
    print("=" * 70)
    _print_trace(trace)

    md = _REPORT_DIR / f"{task_id}.trace.md"
    if md.exists() and OPEN_RESULT:
        try:
            os.startfile(md)
        except Exception:
            pass
    return 0


def main() -> int:
    # Windows 控制台中文不乱码
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    if TASK_ID == "__list__":
        _list_tasks()
        return 0

    # __replay__：不重跑，直接把上次存下的轨迹打出来看。
    # 排查时很常用 —— 看完一遍想再翻某一步，不必再花 5 分钟跑一次。
    if TASK_ID == "__replay__":
        return _replay(REPLAY_TASK or "")

    tasks = _all_tasks()
    hit = [t for t in tasks if t.id == TASK_ID]
    if not hit:
        print(f"[错误] 找不到任务: {TASK_ID}")
        print()
        print("可用的任务 id（把 TASK_ID 改成 '__list__' 看全部）：")
        for t in tasks[:10]:
            print(f"  {t.id}")
        print("  ...")
        return 1

    task = hit[0]
    print("=" * 70)
    print(f"任务 ID   : {task.id}")
    print(f"来源      : {_source_of(task.id)}")
    print(f"超时      : {TIMEOUT_S:.0f}s")
    print(f"结果目录  : {_REPORT_DIR}")
    print("=" * 70)
    print()
    print("正在评测，请稍候……（降维任务通常 3~7 分钟）")
    print()

    _REPORT_DIR.mkdir(parents=True, exist_ok=True)

    from run_eval import _run_task_in_subprocess

    import tempfile
    sandbox = Path(tempfile.mkdtemp(prefix=f"single_{task.id}_"))

    start = time.monotonic()
    report = _run_task_in_subprocess(task, sandbox, None, TIMEOUT_S, start)
    elapsed = time.monotonic() - start

    # ---- 打印结果 ----
    print("=" * 70)
    print(f"{'✅ 通过' if report.passed else '❌ 未通过'}")
    print("=" * 70)
    print(f"  outcome      : {report.outcome}")
    print(f"  步数         : {report.steps}")
    print(f"  工具调用     : {report.tool_calls}")
    print(f"  工具错误     : {report.tool_errors}  {report.tool_errors_by_name or ''}")
    print(f"  工具幻觉     : {report.hallucinated_tools}")
    print(f"  死循环       : {report.loop_detected}  {report.loop_pattern or ''}")
    print(f"  耗时         : {elapsed:.0f}s")
    print(f"  Token 输入   : {report.tokens_input:,}")
    print(f"  Token 输出   : {report.tokens_output:,}")
    print()
    print(f"  判分理由     : {report.grader_reason}")
    print("=" * 70)

    # ---- 逐步轨迹：定位问题的关键 ----
    trace = list(getattr(report, "trace", None) or [])
    print()
    print("=" * 70)
    print(f"逐步轨迹（共 {len(trace)} 步）")
    print("=" * 70)
    _print_trace(trace)

    # ---- 落盘（独立目录，不碰 progress.jsonl）----
    import dataclasses
    payload = dataclasses.asdict(report)
    payload["_meta"] = {
        "source": _source_of(task.id),
        "model_note": "config.yaml 当前配置",
        "elapsed_s": round(elapsed, 1),
    }
    out = _REPORT_DIR / f"{task.id}.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    md = _REPORT_DIR / f"{task.id}.trace.md"
    _write_trace_md(md, task.id, report, trace)

    print()
    print(f"结果已写入   : {out}")
    print(f"轨迹已写入   : {md}")
    print(f"增量轨迹     : evals/reports/traces/{task.id}.trace.jsonl")
    print(f"子进程日志   : evals/reports/worker_logs/{task.id}.log")
    print("（主进度文件 progress.jsonl 未被改动）")

    if OPEN_RESULT:
        try:
            os.startfile(md)  # Windows：默认打开轨迹 Markdown（比 JSON 好读）
        except Exception:
            pass

    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
