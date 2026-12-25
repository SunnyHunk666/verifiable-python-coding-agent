"""单任务的子进程执行入口 —— 让超时能真正杀掉卡死的 agent。

为什么必须用子进程：
    run_eval.run_task 原先用 ThreadPoolExecutor + fut.result(timeout=...) 做超时。
    这有两个致命缺陷：
      1. 线程无法从外部强杀。fut.result 超时只是「调用方不再等」，agent 线程
         还在后台跑，继续烧 token、继续改沙盒文件。
      2. 更糟的是 `with ThreadPoolExecutor(...)` 退出时会 shutdown(wait=True)，
         它会阻塞等待所有已提交任务跑完 —— 所以超时分支里的 return 根本返回不了，
         整个评测被僵尸线程永久挂起。
    实测：第 29 个任务的 agent 卡死，--timeout 600 形同虚设，
    progress.jsonl 停滞近 2 小时，评测再也无法推进。

    子进程可以被真正 kill，所以超时语义这里才是可靠的。

用法（由 run_task_subprocess 调用，不直接对外）：
    python evals/task_worker.py <task_id> <sandbox_dir> <result_json_path> [trace_dir]
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


def _find_task(task_id: str):
    """按 id 在全部任务集里找 task（含生成任务）。

    另外认得两类**动态任务**：
      - local_bench：完整 SWE-bench 仓库实例，工作树由 local_bench 管理；
      - intent_*：赛道 B 的「信息不全输入」，不在任何注册表里。
    子进程没法 pickle 动态任务 —— 这也是为什么要走环境变量而不是参数。
    """
    if os.environ.get("OPENCLAW_TASK_KIND", "").strip().lower() == "local_bench":
        from local_bench.bench_task import make_task
        return make_task(task_id)

    from tasks import TASKS
    from tasks_swe import SWE_TASKS
    from generated_loader import load_generated_tasks

    for t in list(TASKS) + list(SWE_TASKS) + load_generated_tasks():
        if t.id == task_id:
            return t

    return None


def _flushable_count(mc) -> int:
    """当前可以安全落盘的步数：只算已经 end_step 的。

    抽成函数是为了能不起线程就测到 —— 这个判据错了不会报任何异常，
    只会让轨迹悄悄少掉工具调用，除了对比报告几乎发现不了。
    老 collector 没有 closed_steps 时退回长度（保持兼容）。
    """
    steps = len(mc.trace)
    return min(int(getattr(mc, "closed_steps", steps)), steps)


def _spawn_trace_writer(trace_path: Path, mc):
    """起一个线程，把 in-memory 的 trace 增量刷成 JSONL。

    为什么要边跑边写，而不是跑完一次性 dump：
      任务被超时强杀时（最需要排查的场景），进程没有机会执行任何收尾代码。
      只有已经 fsync 到磁盘的内容才留得下来。所以这里是「每步一刷」，
      牺牲一点 IO 换「卡死现场必定可回溯」。

    返回一个 stop() 可调用的句柄：任务正常跑完时用它收尾，
    否则线程会一直攥着文件句柄（Windows 上会让目录删不掉）。

    只负责写；读取和去重交给父进程（见 run_eval._read_trace_jsonl）。

    ## 为什么只写「已收步」的记录（2026-10-29 实测的严重缺陷）

    原先的判据是 `written < len(mc.trace)`，也就是**一开步就写**。但一步的
    `tool_calls` 是空的 `begin_step` 之后才由 ToolCallNode 挂上去的，而工具
    执行要几秒 —— 落盘线程每 0.3 秒醒一次，绝大多数情况会在工具返回**之前**
    把这一步写成 `"tool_calls": []`，然后 `written` 前移，此后再也不看它。
    结果是**每一条带工具的轮次都可能被永久记成纯文本轮次**。

    这不是偶发噪声，是全量数据都错了：

        40 个可比对的任务里，**0 个**的报告 tool_calls 与轨迹能数出来的
        工具调用数一致，差值常年是 2~5 倍
        （例：pytest-6214 报告 68 次 / 轨迹 14 次；5754 报告 58 / 轨迹 20）

    后果比丢数据更坏 —— 它让**离线分析给出反向结论**：按轨迹数「尾部连续
    多少轮没调工具」，会把正常的工具轮次算成空转，于是「模型在空转」这个
    判断被凭空放大。修复前基于轨迹得出的空转统计（连续 ≥3 轮纯文本的
    轨迹条数）**全部作废**，不能用来支撑任何结论。

    现在改成只写 `closed_steps`（end_step 之后才 +1）；线程停止时再排空剩下
    的半步，保证被强杀的现场不丢。
    """
    import threading
    import time as _time

    stop_flag = threading.Event()

    def _loop() -> None:
        written = 0
        with trace_path.open("w", encoding="utf-8") as fh:
            # ⚠️ 退出前必须**再排空一次**。原先写的是
            #     while not stop_flag.is_set():
            #         ...写...; sleep(0.3)
            # 于是 stop() 置位时如果线程正 sleep，醒来后直接跳出循环，
            # 最后 0.3 秒内追加的步骤全部丢掉。实测 (2026-10-29) 丢掉的
            # 恰恰是**最后一次 goal_complete 的调用** ——
            # 终止分类要的就是这一步，trace 却总在它之前断掉，
            # 让人误以为「模型没调收工工具就结束了」。
            while True:
                try:
                    steps = list(mc.trace)
                    # 收尾时把未收步的半步也写出去（强杀现场恰恰需要它），
                    # 平时只写到已收步的位置。
                    limit = len(steps) if stop_flag.is_set() else _flushable_count(mc)
                except Exception:
                    break
                while written < limit:
                    fh.write(json.dumps(steps[written], ensure_ascii=False) + "\n")
                    written += 1
                if written:
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
                if stop_flag.is_set():
                    break
                _time.sleep(0.3)

    th = threading.Thread(target=_loop, name="trace-writer", daemon=True)
    th.start()

    def stop() -> None:
        stop_flag.set()
        th.join(timeout=3)

    return stop


def _grade_safely(task, sandbox_dir: Path, final_text: str) -> tuple[bool, str]:
    """判分**绝不能**把整条指标一起带走。

    原先 `task.grade(...)` 直接写在主 try 里，判分器一抛异常就跳到外层
    except，payload 变成「任务执行抛异常」—— agent 跑了几十分钟的
    steps / token / trace 全部丢失。实测 8950（2026-10-30）：判分器被
    pytest 的 Skipped（BaseException 子类）打断，报告里 tool_calls=0、
    tokens=0，看起来像「agent 一步都没跑」，实际它跑了 30 步。

    判分器自己崩了，正确结论是「这次判不了 = 不算通过」，但**指标要留下**。
    """
    try:
        return task.grade(sandbox_dir, final_text)
    except BaseException as e:      # noqa: BLE001 —— 见 docstring
        return False, f"判分器异常（{type(e).__name__}）: {e}"


def main() -> int:
    if len(sys.argv) < 4:
        print("用法: python evals/task_worker.py <task_id> <sandbox_dir> <result_json> [trace_dir]",
              file=sys.stderr)
        return 2

    task_id, sandbox_dir, result_path = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
    trace_dir = Path(sys.argv[4]) if len(sys.argv) > 4 else None

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from run_eval import make_real_runner

    task = _find_task(task_id)
    if task is None:
        result_path.write_text(json.dumps(
            {"error": f"找不到任务: {task_id}"}, ensure_ascii=False), encoding="utf-8")
        return 1

    trace_path = None
    if trace_dir is not None:
        trace_dir.mkdir(parents=True, exist_ok=True)
        trace_path = trace_dir / f"{task_id}.trace.jsonl"

    try:
        task.setup(sandbox_dir)
        # 与 run_eval._prepare_sandbox 同一件事（子进程路径不经过那里）：
        # 沙盒不是 git 仓库时 run_tests 拿不到任何改动，反馈链静默失效。
        from run_eval import _prepare_sandbox
        _prepare_sandbox(sandbox_dir)
        # local_bench：agent 的 bash 必须用该题 venv 的解释器和包路径，
        # 否则它看到的测试结果和判分用的不是同一套环境。
        if getattr(task, "python", None) is not None:
            from local_bench.bench_task import apply_agent_env
            apply_agent_env(task)
        # 子进程无法接收闭包 runner，只能按环境变量选择实现。
        # baseline 也要走子进程，否则单次请求卡死时只能等 SDK 超时，
        # 一个任务就能拖掉半小时（实测过）。
        runner_kind = os.environ.get("OPENCLAW_EVAL_RUNNER", "agent").strip().lower()
        if runner_kind == "baseline":
            from run_baseline import make_pure_model_runner
            raw_dir = os.environ.get("OPENCLAW_BASELINE_RAW_DIR")
            runner = make_pure_model_runner(
                raw_dir=Path(raw_dir) if raw_dir else None)
        else:
            runner = make_real_runner()
        # trace 是内存里攒的，子进程被强杀就全丢了 —— 先把增量刷盘线程挂上
        # （runner 内部才会建 MetricsCollector，所以让它自己回调挂载）
        if trace_path is not None:
            runner._trace_sink = trace_path
        # 快照按 task_id 分目录存在沙盒之外，runner 靠它定位续跑目录。
        # 必须在调用之前设：_runner 内部要用它算快照路径。
        runner._task_id = task_id
        result = runner(sandbox_dir, task.goal)

        mc = result["metrics"]
        passed, reason = _grade_safely(task, sandbox_dir, result["final_text"])

        # MetricsCollector 不是 JSON 可序列化的，这里拍平成 report 需要的字段
        payload = {
            "task_id": task_id,
            "passed": passed,
            "grader_reason": reason,
            "meta": task.to_meta(),
            "outcome": result["outcome"],
            "block_reason": result.get("block_reason") or "",
            "steps": result["steps"],
            "iterations": result["iterations"],
            "stall_nudges": result.get("stall_nudges", 0),
            "completion_nudges": result.get("completion_nudges", 0),
            "verify_gate_rejections": result.get("verify_gate_rejections", 0),
            "green_scope": result.get("green_scope", "none"),
            "git_commits": result.get("git_commits", 0),
            "committed_while_red": result.get("committed_while_red", 0),
            "tool_calls": mc.tool_calls,
            "tool_errors": mc.tool_errors,
            "tool_errors_by_name": dict(mc.tool_errors_by_name),
            "hallucinated_tools": mc.hallucinated_tools,
            "loop_detected": mc.detect_loop(),
            "loop_pattern": (
                lambda p: f"{p[0]}({p[1]})" if p else ""
            )(mc.loop_pattern()),
            "tokens_input": result.get("tokens_input", 0),
            "tokens_output": result.get("tokens_output", 0),
            "tokens_cache_hit": result.get("tokens_cache_hit", 0),
            "tokens_cache_miss": result.get("tokens_cache_miss", 0),
            "cache_reported_calls": result.get("cache_reported_calls", 0),
            "llm_calls": result.get("llm_calls", 0),
            "trace": mc.trace,
        }
    except Exception as e:
        import traceback
        payload = {
            "task_id": task_id,
            "passed": False,
            "grader_reason": f"任务执行抛异常: {type(e).__name__}: {e}",
            "meta": task.to_meta(),
            "outcome": "error",
            "traceback": traceback.format_exc(),
        }

    result_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
