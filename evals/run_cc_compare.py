"""用 Claude Code headless 跑同一批降维任务 —— 同模型、同任务、同判分器。

为什么要它：
    评审里最容易被问「有 Claude Code 了，为什么用你这个」。
    回答不能靠感觉，得有一组对照：**同一个底层模型**（deepseek-flash，
    走同一个代理），只换 harness（Claude Code vs 我们的 agent），
    同一批任务、同一个判分器。这样差值只能归因到 harness 本身。

和 run_baseline.py 的区别：
    baseline 是「一次 LLM 调用、无工具」的下界；
    这里是「通用 agent harness」的对照，它有完整工具循环，
    所以它测的是「专用 harness vs 通用 harness」，不是「有无 agent」。

用法：
    python evals/run_cc_compare.py --task pytest-dev__pytest-9064
    python evals/run_cc_compare.py --limit 4 --timeout 900 --out evals/reports/cc_compare

判分完全复用 task.grade（与 agent / baseline 两臂同一份代码），
只看修复后的文件行为，不看 Claude Code 自己报告了什么。
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
for _p in (_PROJECT_ROOT, Path(__file__).resolve().parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from generated_loader import load_generated_tasks


def _usage_totals(payload: dict) -> dict:
    """把 modelUsage 里各模型的 token 加总。

    Claude Code 的顶层 usage 字段在部分版本里恒为 0，
    真实消耗在 modelUsage[model] 里 —— 只读顶层会把开销记成 0。
    缓存读写单独记：Claude Code 多轮会命中 prompt cache，
    把 cache_read 混进 inputTokens 会高估真实计费。
    """
    usage = payload.get("modelUsage") or {}
    out = {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0}
    for v in usage.values():
        if not isinstance(v, dict):
            continue
        out["input"] += int(v.get("inputTokens") or 0)
        out["output"] += int(v.get("outputTokens") or 0)
        out["cache_read"] += int(v.get("cacheReadInputTokens") or 0)
        out["cache_creation"] += int(v.get("cacheCreationInputTokens") or 0)
    if out["input"] == 0 and out["output"] == 0:
        u = payload.get("usage") or {}
        out["input"] = int(u.get("input_tokens") or 0)
        out["output"] = int(u.get("output_tokens") or 0)
        out["cache_read"] = int(u.get("cache_read_input_tokens") or 0)
        out["cache_creation"] = int(u.get("cache_creation_input_tokens") or 0)
    return out


def run_one(task, *, model: str, timeout_s: float, budget_usd: float) -> dict:
    with tempfile.TemporaryDirectory(
        prefix=f"cc_{task.id}_", ignore_cleanup_errors=True
    ) as tmp:
        sandbox = Path(tmp)
        task.setup(sandbox)

        cmd = [
            # Windows 上 npm 安装的是 claude.cmd；直接写 "claude" 时
            # CreateProcess 不认 PATHEXT，会抛 WinError 2。
            shutil.which("claude") or "claude",
            "-p",
            "--output-format", "json",
            "--model", model,
            "--no-session-persistence",
            "--permission-mode", "bypassPermissions",
            "--max-budget-usd", str(budget_usd),
        ]
        # ⚠️ goal 必须走 stdin，不能放进 argv：Windows 的 .cmd 包装器
        # 遇到多行参数会被 cmd.exe 解析器截断，实测后果是 --output-format
        # 等后续参数整段丢失、返回纯文本，四个任务全被记成「无输出」。
        started = time.monotonic()
        try:
            proc = subprocess.run(
                cmd, cwd=str(sandbox), input=task.goal,
                capture_output=True, text=True,
                timeout=timeout_s, encoding="utf-8", errors="replace",
            )
            wall = time.monotonic() - started
            stdout, stderr, rc = proc.stdout, proc.stderr, proc.returncode
        except subprocess.TimeoutExpired as exc:
            wall = time.monotonic() - started
            stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
            passed, reason = task.grade(sandbox, "")
            return {
                "task_id": task.id, "passed": passed, "grader_reason": reason,
                "outcome": "timeout", "wall_s": round(wall, 1),
                "tokens_input": 0, "tokens_output": 0,
                "tokens_cache_read": 0, "tokens_cache_creation": 0,
                "num_turns": 0, "cc_duration_ms": 0, "cc_cost_usd": 0.0,
                "is_error": True, "error": "timeout", "stdout_tail": stdout[-800:],
            }

        payload: dict = {}
        try:
            payload = json.loads(stdout)
        except (json.JSONDecodeError, ValueError):
            # 进程可能输出多行；取最后一个能解析的 JSON 行
            for line in reversed(stdout.splitlines()):
                try:
                    payload = json.loads(line)
                    break
                except (json.JSONDecodeError, ValueError):
                    continue

        passed, reason = task.grade(sandbox, str(payload.get("result") or ""))
        usage = _usage_totals(payload)
        return {
            "task_id": task.id,
            "passed": passed,
            "grader_reason": reason,
            "outcome": "done" if payload else "error",
            "wall_s": round(wall, 1),
            "tokens_input": usage["input"],
            "tokens_output": usage["output"],
            "tokens_cache_read": usage["cache_read"],
            "tokens_cache_creation": usage["cache_creation"],
            "num_turns": payload.get("num_turns") or 0,
            "cc_duration_ms": payload.get("duration_ms") or 0,
            "cc_cost_usd": payload.get("total_cost_usd") or 0.0,
            "is_error": bool(payload.get("is_error")),
            "error": "; ".join(payload.get("errors") or []) if payload.get("errors") else "",
            "terminal_reason": payload.get("terminal_reason") or "",
            "stderr_tail": (stderr or "")[-400:],
            "rc": rc,
        }


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    p = argparse.ArgumentParser(description="Claude Code headless 对照")
    p.add_argument("--task", action="append", default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--model", default="deepseek-flash")
    p.add_argument("--timeout", type=float, default=900.0)
    p.add_argument("--budget", type=float, default=5.0,
                   help="单任务 CLI 侧预算上限（只影响 CLI 自停，不是真实计费）")
    p.add_argument("--out", default="evals/reports/cc_compare")
    args = p.parse_args(sys.argv[1:] if argv is None else argv)

    tasks = load_generated_tasks()
    if args.task:
        wanted = set(args.task)
        tasks = [t for t in tasks if t.id in wanted]
    if args.limit is not None:
        tasks = tasks[: args.limit]
    if not tasks:
        print("没有可跑的任务")
        return

    rows = []
    for i, task in enumerate(tasks, 1):
        print(f"[CC {i}/{len(tasks)}] {task.id} ...", flush=True)
        row = run_one(task, model=args.model,
                      timeout_s=args.timeout, budget_usd=args.budget)
        rows.append(row)
        print(f"  -> {'PASS' if row['passed'] else 'FAIL'} "
              f"{row['outcome']} in={row['tokens_input']} out={row['tokens_output']} "
              f"turns={row['num_turns']} {row['wall_s']}s "
              f"{row['grader_reason'][:60]}", flush=True)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    n_pass = sum(1 for r in rows if r["passed"])
    payload = {
        "meta": {"mode": "claude-code-headless", "n_tasks": len(rows),
                 "model": args.model, "timeout_s": args.timeout},
        "summary": {
            "n_tasks": len(rows),
            "n_pass": n_pass,
            "task_pass_rate": n_pass / len(rows),
            "total_tokens_input": sum(r["tokens_input"] for r in rows),
            "total_tokens_output": sum(r["tokens_output"] for r in rows),
            "total_cache_read": sum(r["tokens_cache_read"] for r in rows),
            "total_cache_creation": sum(r["tokens_cache_creation"] for r in rows),
            "total_wall_s": round(sum(r["wall_s"] for r in rows), 1),
            "avg_turns": round(sum(r["num_turns"] for r in rows) / len(rows), 2),
        },
        "tasks": rows,
    }
    path = out / "cc_compare.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[CC] pass {n_pass}/{len(rows)} -> {path}")


if __name__ == "__main__":
    main()
