"""纯模型基线 —— 与 agent 系统同任务、同沙盒、同判分器的对照。

基线定义（刻意做到最小）：
    一次 LLM 调用。输入 = 任务描述 + 完整的 buggy 文件；输出 = 完整修复文件。
    没有工具、没有多轮、没有测试反馈、没有记忆。

为什么这样定义：
    - 对照组只能有「模型本身」，任何工具都会把 agent 的能力混进基线；
    - 输入信息与 agent 首轮看到的一致（goal + 文件内容），不额外给
      assertions / fixed_src —— 那等于泄题；
    - 判分器与 agent 完全一致（task.grade），只看行为不看文本相似度。

用法：
    python evals/run_baseline.py --limit 3          # 探路（3 个任务）
    python evals/run_baseline.py                    # 跑全部 58 个
    python evals/run_baseline.py --repeat 3         # 每个任务跑 3 次看方差
    python evals/run_baseline.py --dry-run --limit 1  # 只打印 prompt，不调 API

输出：
    evals/reports/baseline/eval_<stamp>.json
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
for path in (_PROJECT_ROOT, Path(__file__).resolve().parent):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from generated_loader import load_generated_tasks
from metrics import MetricsCollector
from run_eval import (
    eval_settings,
    load_progress_reports,
    run_all,
    summarize,
    write_report,
)


SYSTEM_PROMPT = """\
你是 Python 工程师。请修复给定文件中的 bug。

要求：
1. 只输出修复后的**完整文件**，放在一个 ```python 代码块里。
2. 不要输出 diff、解释、或代码块以外的文字。
3. 保持文件自包含；不要改动与 bug 无关的行为。
"""

# 输出上限：不设的话，模型偶尔会退化成长时间重复生成，
# 一次请求能拖到几分钟（实测有一个任务连续超时 40 分钟还没返回）。
# 输入文件都在 2KB 以内（≈600 token），完整文件的参考答案也在 1k token 内；
# 2048 留了 2× 余量，同时保证退化生成能在 300s 墙钟内结束、
# 被判成「提取失败」而不是「超时」—— 后者会把模型问题伪装成环境问题。
#
# 但开 thinking 时这 2048 不够：推理内容会和正文抢同一个输出预算，
# 正文被截成空字符串（实测三个探测任务全部 extract_failed）。
# 两臂统一开 thinking 时用 OPENCLAW_BASELINE_MAX_TOKENS=8192；
# 默认值保持 2048，历史报告的配置才不会被静默改写。
MAX_OUTPUT_TOKENS = int(os.environ.get("OPENCLAW_BASELINE_MAX_TOKENS", "2048"))


def _user_prompt(goal: str, file_name: str, source: str) -> str:
    return (
        f"# 任务\n{goal.strip()}\n\n"
        f"# 文件：{file_name}\n"
        f"```python\n{source.rstrip()}\n```\n"
    )


# ---------------------------------------------------------------------------
# 输出提取
# ---------------------------------------------------------------------------

# 语言标记可省略；先取出所有代码块，再按「能解析的 Python」优先挑。
_FENCE_RE = re.compile(r"```([A-Za-z0-9_+.-]*)[ \t]*\r?\n(.*?)```", re.DOTALL)
_PY_LANGS = {"", "python", "py", "python3"}


def _looks_like_diff(text: str) -> bool:
    head = text.lstrip()
    return head.startswith(("diff --git", "--- a/", "--- /dev/null")) or "@@" in head[:400]


def _parses_as_python(code: str) -> bool:
    try:
        ast.parse(code)
    except SyntaxError:
        return False
    return True


def extract_code(text: str) -> tuple[str | None, str]:
    """从模型输出里取代码，返回 (code, how)。

    how:
      fenced  — 代码块（优先能通过 ast.parse 的最长块）
      plain   — 没有代码块，但整段就是可解析的 Python
      diff    — 代码块里是 unified diff（由调用方尝试 git apply）
      none    — 提取失败

    「提取失败」必须单独计数，不能当成「修复失败」：两者的原因不同，
    混在一起会把基线压得比真实水平更低。
    """
    blocks = [
        (lang.lower(), body.strip())
        for lang, body in _FENCE_RE.findall(text or "")
    ]
    python_blocks = [body for lang, body in blocks if lang in _PY_LANGS and body]
    if python_blocks:
        valid = [body for body in python_blocks if _parses_as_python(body)]
        if valid:
            return max(valid, key=len), "fenced"
        longest = max(python_blocks, key=len)
        # 有时代码块标了 python 但内容是 diff：交给调用方尝试 apply，
        # 而不是把它当源码写进 .py（那只会得到一条语法错误，掩盖真实原因）
        if _looks_like_diff(longest):
            return longest, "diff"
        return longest, "fenced"

    diff_blocks = [body for lang, body in blocks if lang == "diff" or _looks_like_diff(body)]
    if diff_blocks:
        return max(diff_blocks, key=len), "diff"

    stripped = (text or "").strip()
    if stripped and _parses_as_python(stripped) and ("def " in stripped or "class " in stripped):
        return stripped, "plain"

    return None, "none"


def _apply_diff(sandbox_dir: Path, diff: str) -> tuple[bool, str]:
    """尽力而为：模型输出了 diff 也给它一次机会。

    只影响「是否算成功应用」，不参与判分 —— 判分仍然只看修复后的文件行为。
    """
    try:
        proc = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "-"],
            cwd=str(sandbox_dir), input=diff, text=True,
            capture_output=True, timeout=30,
        )
    except Exception as exc:                      # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    return proc.returncode == 0, (proc.stderr or "").strip()


def _single_source_file(sandbox_dir: Path) -> Path | None:
    """降维任务每个沙盒恰好一个源文件；多文件任务不套用这个基线。"""
    candidates = [
        p for p in sandbox_dir.iterdir()
        if p.is_file() and not p.name.startswith(".")
    ]
    return candidates[0] if len(candidates) == 1 else None


# ---------------------------------------------------------------------------
# runner（与 run_eval.run_task 的约定一致）
# ---------------------------------------------------------------------------

def _result(outcome: str, *, text: str = "", tokens=(0, 0),
            steps: int = 1, how: str = "") -> dict:
    return {
        "outcome": outcome,
        "steps": steps,
        "iterations": 1,
        "final_text": text,
        "metrics": MetricsCollector(),
        "tokens_input": tokens[0],
        "tokens_output": tokens[1],
        "extract_mode": how,
    }


def make_pure_model_runner(*, dry_run: bool = False, raw_dir: Path | None = None):
    """构造 baseline runner。

    dry_run=True 时不调用 LLM，只把 prompt 打印出来并返回 done ——
    用于检查输入是否完整、有没有泄题（assertions / fixed_src 不应出现）。
    raw_dir 非空时，把模型的原始输出落盘，供失败归因
    （是「没提取出代码」还是「提取了但修错」）。
    """
    from core.llm import call_llm
    from core.llm_client import get_client

    def runner(sandbox_dir: Path, goal: str) -> dict:
        target = _single_source_file(sandbox_dir)
        if target is None:
            return _result("setup_error", text="沙盒中不是恰好一个源文件，baseline 不适用")

        source = target.read_text(encoding="utf-8")
        prompt = _user_prompt(goal, target.name, source)

        if dry_run:
            print("=" * 70)
            print(prompt)
            print("=" * 70)
            return _result("done", text="(dry-run)")

        client = get_client()
        client.reset_tokens()
        try:
            response = call_llm(
                messages=[{"role": "user", "content": prompt}],
                system_prompt=SYSTEM_PROMPT,
                tier="primary",
                max_tokens=MAX_OUTPUT_TOKENS,
            )
        except Exception as exc:                  # noqa: BLE001
            return _result("error", text=f"{type(exc).__name__}: {exc}")

        tokens = client.total_tokens()
        text = response.get("content") or ""

        if raw_dir is not None:
            raw_dir.mkdir(parents=True, exist_ok=True)
            (raw_dir / f"{target.name}.txt").write_text(text, encoding="utf-8")

        code, how = extract_code(text)

        if code is None:
            return _result("extract_failed", text=text, tokens=tokens, how=how)

        if how == "diff":
            ok, err = _apply_diff(sandbox_dir, code)
            outcome = "done" if ok else "extract_failed"
            return _result(outcome, text=text + (f"\n[diff apply] {err}" if err else ""),
                           tokens=tokens, how=how)

        target.write_text(code if code.endswith("\n") else code + "\n", encoding="utf-8")
        return _result("done", text=text, tokens=tokens, how=how)

    return runner


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="纯模型基线评测")
    p.add_argument("--limit", type=int, default=None,
                   help="只跑前 N 个任务（探路用）")
    p.add_argument("--task", action="append", default=None,
                   help="只跑指定 task id（可多次指定）")
    p.add_argument("--repeat", type=int, default=1,
                   help="每个任务重复跑 N 次（默认 1；看方差时用 3）")
    p.add_argument("--out", type=str, default="evals/reports/baseline",
                   help="报告目录")
    p.add_argument("--dry-run", action="store_true",
                   help="只打印 prompt，不调用 LLM")
    p.add_argument("--resume", action="store_true",
                   help="续跑：跳过 progress.jsonl 里已完成的任务并合并结果")
    p.add_argument("--timeout", type=float, default=300.0,
                   help="单任务墙钟上限（秒，默认 300）。超时由子进程强杀，"
                        "防止一次退化生成拖住整轮")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    args = _parse(sys.argv[1:] if argv is None else argv)
    tasks = load_generated_tasks()
    if args.task:
        wanted = set(args.task)
        tasks = [t for t in tasks if t.id in wanted]
    if args.limit is not None:
        tasks = tasks[: args.limit]
    if not tasks:
        print("没有可跑的任务（检查 evals/generated/tasks/）")
        return

    out_dir = Path(args.out)
    # 原始输出留在 baseline/raw/ 下：判分只给对错，失败归因需要看模型到底写了什么
    raw_dir = None if args.dry_run else out_dir / "raw"
    runner = make_pure_model_runner(dry_run=args.dry_run, raw_dir=raw_dir)
    task_ids = [t.id for t in tasks]

    # 超时走子进程（run_eval 的唯一可靠强杀方式），子进程靠这两个环境变量
    # 选 runner、决定原始输出落哪。dry-run 留在进程内，方便直接看 prompt。
    os.environ["OPENCLAW_EVAL_RUNNER"] = "baseline"
    if raw_dir is not None:
        os.environ["OPENCLAW_BASELINE_RAW_DIR"] = str(raw_dir.resolve())

    print(f"[Baseline] {len(tasks)} 个任务 × {args.repeat} 次；输出 {out_dir}")
    if args.dry_run:
        print("[Baseline] dry-run：不会调用 LLM")

    all_reports: list[list] = []
    for run_idx in range(args.repeat):
        # repeat > 1 时不落 progress：同一 task_id 会重复出现，resume 语义会乱
        progress_path = out_dir / "progress.jsonl" if args.repeat == 1 else None
        if args.dry_run:
            progress_path = None
        resumed = load_progress_reports(progress_path, task_ids) if (
            args.resume and progress_path is not None
        ) else []

        reports = run_all(
            runner,
            task_ids=task_ids,
            include_generated=True,
            timeout_s=None if args.dry_run else args.timeout,
            progress_path=progress_path,
            resume=bool(resumed),
        )
        if resumed:
            have = {r.task_id for r in reports}
            reports = resumed + [r for r in reports if r.task_id not in have]
            order = {tid: i for i, tid in enumerate(task_ids)}
            reports.sort(key=lambda r: order.get(r.task_id, 10 ** 6))
            print(f"[Baseline] 续跑：复用 {len(resumed)} 个已完成任务")
        all_reports.append(reports)
        summary = summarize(reports)
        summary["repeat"] = run_idx + 1
        summary["arm"] = "baseline"
        summary["settings"] = eval_settings()
        rate = summary.get("task_pass_rate", 0.0)
        if args.dry_run:
            # dry-run 不产出结果：写进报告目录会被 compare.py 当成真实基线
            print(f"[Baseline] dry-run: pass={rate:.1%}（不落盘）")
            continue
        path = write_report(reports, summary, out_dir, mode="baseline")
        print(f"[Baseline] repeat {run_idx + 1}/{args.repeat}: "
              f"pass={rate:.1%} -> {path}")

    if args.repeat > 1:
        # 每个任务跨 repeat 的通过次数，便于看方差而不是只看一个点估计
        per_task: dict[str, list[bool]] = {t.id: [] for t in tasks}
        for reports in all_reports:
            for r in reports:
                per_task.setdefault(r.task_id, []).append(bool(r.passed))
        means = [sum(v) / len(v) for v in per_task.values() if v]
        print(f"[Baseline] 跨 {args.repeat} 次：平均 pass@1="
              f"{sum(means) / len(means):.1%}（逐任务成功次数见报告）")


if __name__ == "__main__":
    main()
