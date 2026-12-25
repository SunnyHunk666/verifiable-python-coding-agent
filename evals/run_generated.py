"""自动降维任务集（evals/generated/tasks/*.json）的评测入口。

这些任务是 reduce_pipeline.py 从 SWE-bench 真实 issue 降维得到的单文件 debug 任务。

用法：
    python evals/run_generated.py                    # 跑全部（默认不 resume）
    python evals/run_generated.py --limit 3          # 先跑 3 个探路（不改 progress）
    python evals/run_generated.py --resume           # 断点续跑（跳过已完成的）
    python evals/run_generated.py --timeout 600

注意：
    --limit 走的是独立通道（不写 progress.jsonl、独立报告文件），
    这样「探路」不会把任务标记成已完成，全量跑时不会被 --resume 跳过。
"""

import sys


def _parse(argv: list[str]) -> tuple[int | None, bool, float]:
    """极简参数解析：--limit N / --resume / --timeout N。"""
    limit, resume, timeout = None, False, 600.0
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--limit" and i + 1 < len(argv):
            limit = int(argv[i + 1]); i += 2; continue
        if a == "--resume":
            resume = True; i += 1; continue
        if a == "--timeout" and i + 1 < len(argv):
            timeout = float(argv[i + 1]); i += 2; continue
        print(f"[warn] 未识别参数: {a}")
        i += 1
    return limit, resume, timeout


def main() -> None:
    limit, resume, timeout = _parse(sys.argv[1:])

    if limit is not None:
        # 探路模式：独立目录，绝不碰 progress.jsonl ——
        # 否则探路跑出的结果会被后续 --resume 当成「已完成」而跳过。
        sys.argv = [
            "run_eval.py", "--generated",
            "--timeout", str(timeout),
            "--report-dir", "evals/reports/smoke",
        ]
        from run_eval import run_all, summarize, write_report
        from tasks import TASKS
        from tasks_swe import SWE_TASKS
        from generated_loader import load_generated_tasks
        from run_eval import make_real_runner
        import json
        from pathlib import Path

        tasks = load_generated_tasks()[:limit]
        print(f"[smoke] 探路模式：只跑 {len(tasks)} 个任务，不写 progress.jsonl")
        runner = make_real_runner()
        reports = run_all(
            runner,
            task_ids=[t.id for t in tasks],
            timeout_s=timeout,
            progress_path=None,   # ← 关键：不落盘，不会被 --resume 误跳过
            include_generated=True,  # ← 必须开，否则生成的 58 个任务不参与过滤
        )
        summary = summarize(reports)
        print("=" * 62)
        for r in reports:
            print(f"[{'PASS' if r.passed else 'FAIL'}] {r.task_id:<32} "
                  f"outcome={r.outcome} steps={r.steps} "
                  f"tok_in={r.tokens_input} tok_out={r.tokens_output}")
            if not r.passed:
                print(f"         └ {r.grader_reason[:100]}")
        print("=" * 62)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        write_report(reports, summary, Path("evals/reports/smoke"), mode="smoke")
        return

    argv = ["run_eval.py", "--generated", "--timeout", str(timeout)]
    if resume:
        argv.append("--resume")
    sys.argv = argv

    from run_eval import main as run_eval_main
    run_eval_main()


if __name__ == "__main__":
    main()
