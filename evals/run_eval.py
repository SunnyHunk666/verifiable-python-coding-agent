"""Agent-level 评测 harness —— 驱动任务集跑 agent，采集指标并汇总。

用法：
    python evals/run_eval.py                       # 跑全部任务（需配 LLM key）
    python evals/run_eval.py --demo                # 用假 runner 验证链路，不调真实 LLM
    python evals/run_eval.py --task fix_readme_typo
    python evals/run_eval.py --group-by difficulty # 按难度分桶输出
    python evals/run_eval.py --resume              # 断点续跑：跳过进度文件里已完成的任务
    python evals/run_eval.py --timeout 300         # 每个任务超时 300 秒（防卡死）

容错设计：
  - 每个任务独立沙盒（TemporaryDirectory），跑完即删
  - 单任务异常隔离：某个任务 setup/runner/grade 抛错 → 记为 outcome="error" 继续下一个
  - 增量落盘：每跑完一个任务就追加一行到 progress.jsonl，中断不丢已完成结果
  - 断点续跑：--resume 读 progress.jsonl，跳过已完成任务，只补跑剩下的
  - 单任务超时：--timeout 秒，超时记 outcome="timeout"，主流程不被卡死

分工（和单测的边界）：
  - test_tasks.py  已覆盖「判分器」正确性（尺子本身要对）
  - test_metrics.py 已覆盖「指标采集 / 汇总」纯逻辑
  - 本文件是粘合层：建沙盒 → 跑 agent → 采集 → 判分 → 汇总

真实运行前需要：
  1. 配好 LLM key（见 agent/create_agent.py 的 get_config）
  make_real_runner() 已复用 create_agent._build_agent 的初始化接入真实 loop。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import sys
import tempfile
import time
import traceback
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

_TRUTHY = {"1", "true", "yes", "on"}

from metrics import MetricsCollector, TaskReport, summarize
from tasks import TASKS
from tasks_swe import SWE_TASKS
from generated_loader import load_generated_tasks
from agent.create_agent import _build_agent, goal_message
from evals.runner.stall_guard import BREAK, CONTINUE, NUDGE, STALL_NUDGE, decide
from evals.runner import completion_guard
from evals.runner.completion_guard import COMPLETION_NUDGE
from tools.execution import offline
from tools.verification.run_tests import GATE_REJECTION_MARKER


# ---------------------------------------------------------------------------
# run_id：把「报告 / 进度行 / 轨迹」绑到同一次运行上
# ---------------------------------------------------------------------------
#
# 为什么必须有：
#   traces/<task>.trace.jsonl 是按任务名覆盖写的，而报告可以被 merge_report
#   合并多次运行。两者没有共同标识时，事后按 task_id 配对会配错 —— 曾经
#   就是这样算出过一个假的假完成率（报告里 51 个 done 全部以 goal_complete
#   收尾，盘上 trace 却有 22 个从未调用过 goal_complete，两者根本不是同一次运行）。
#
# 现在每次运行生成一个 id，同时写进报告 meta、progress 行、并作为轨迹目录名：
#   evals/reports/traces/<run_id>/<task>.trace.jsonl
# 配对时只认报告里记录的 run_id，不再靠「猜盘上这份是不是同一次的」。

_CURRENT_RUN_ID: str | None = None


def new_run_id() -> str:
    """秒级时间戳 + 随机后缀：可读、且同一秒内并发起两次也不会撞。"""
    return datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]


def current_run_id() -> str:
    return _CURRENT_RUN_ID or new_run_id()


def trace_dir_for(run_id: str | None = None) -> Path:
    """本次运行的轨迹目录（绝对路径：子进程会 chdir 到沙盒）。"""
    rid = run_id or current_run_id()
    return Path(os.path.abspath(_PROJECT_ROOT / "evals/reports/traces" / rid))


# ---------------------------------------------------------------------------
# 任务执行
# ---------------------------------------------------------------------------

def run_task(task, sandbox_dir: Path, agent_runner, timeout_s: float | None = None,
             run_id: str | None = None) -> TaskReport:
    """在 sandbox_dir 里跑一个任务，返回指标快照。

    agent_runner(sandbox_dir, goal) -> dict，约定返回：
        {
            "outcome": "done" | "done_unverified" | "blocked" | "stalled"
                       | "max_steps" | "incomplete" | "loop_break" | "error",
            "block_reason": str,    # 仅 blocked 时有值（agent 自述的阻塞原因）
            "steps": int,           # Flow 内部跃迁步数
            "iterations": int,      # 外层 goal 迭代数
            "final_text": str,      # agent 最终文本输出（供检索/问答类判分）
            "metrics": MetricsCollector,
        }

    把「具体怎么驱动 agent」抽象成 runner 回调，好处是评测框架和 agent 实现解耦：
      - 真实评测传入基于 Flow/ChatNode 的 runner
      - 自检时传入假 runner（见 _demo_runner），验证采集 + 判分 + 汇总链路

    timeout_s 若非 None，则把 agent 放进**独立子进程**执行，超时后强杀该子进程
    并返回 outcome="timeout" 的失败 report。

    为什么是子进程而不是线程（重要，踩过坑）：
      原先用 ThreadPoolExecutor + fut.result(timeout=...) 实现超时，是错的：
        1. 线程无法从外部强杀，fut.result 超时只是「不再等」，agent 还在后台
           跑，继续烧 token、继续改沙盒文件。
        2. 致命的是 `with ThreadPoolExecutor(...)` 退出时 shutdown(wait=True)
           会阻塞等待所有已提交任务跑完 —— 于是超时分支的 return 根本返回不了，
           整个评测被僵尸线程永久挂起。
      实测第 29 个任务的 agent 卡死，--timeout 600 形同虚设，
      progress.jsonl 停滞近 2 小时，评测再也无法推进。
      子进程能被真正 kill，超时语义才可靠。
    """
    start = time.monotonic()

    if timeout_s is not None:
        return _run_task_in_subprocess(
            task, sandbox_dir, agent_runner, timeout_s, start, run_id=run_id)

    task.setup(sandbox_dir)
    _prepare_sandbox(sandbox_dir)
    result = agent_runner(sandbox_dir, task.goal)
    duration = time.monotonic() - start

    mc: MetricsCollector = result["metrics"]
    passed, reason = task.grade(sandbox_dir, result["final_text"])

    loop_pattern = mc.loop_pattern()
    return TaskReport(
        task_id=task.id,
        passed=passed,
        grader_reason=reason,
        meta=task.to_meta(),
        outcome=result["outcome"],
        block_reason=result.get("block_reason") or "",
        steps=result["steps"],
        iterations=result["iterations"],
        stall_nudges=result.get("stall_nudges", 0),
        completion_nudges=result.get("completion_nudges", 0),
        verify_gate_rejections=result.get("verify_gate_rejections", 0),
        green_scope=result.get("green_scope", "none"),
        git_commits=result.get("git_commits", 0),
        committed_while_red=result.get("committed_while_red", 0),
        tool_calls=mc.tool_calls,
        tool_errors=mc.tool_errors,
        tool_errors_by_name=dict(mc.tool_errors_by_name),
        hallucinated_tools=mc.hallucinated_tools,
        loop_detected=mc.detect_loop(),
        loop_pattern=f"{loop_pattern[0]}({loop_pattern[1]})" if loop_pattern else "",
        duration_s=duration,
        tokens_input=result.get("tokens_input", 0),
        tokens_output=result.get("tokens_output", 0),
        tokens_cache_hit=result.get("tokens_cache_hit", 0),
        tokens_cache_miss=result.get("tokens_cache_miss", 0),
        cache_reported_calls=result.get("cache_reported_calls", 0),
        llm_calls=result.get("llm_calls", 0),
    )


def _error_report(task, outcome: str, msg: str, duration_s: float) -> TaskReport:
    """构造一个「异常/超时」类的失败 report，字段与正常 report 对齐。"""
    return TaskReport(
        task_id=task.id,
        passed=False,
        grader_reason=msg,
        meta=task.to_meta(),
        outcome=outcome,
        duration_s=duration_s,
    )


def _prepare_sandbox(sandbox_dir: Path) -> None:
    """setup 之后的沙盒准备 —— 目前是把沙盒变成 git 仓库。

    必须做，否则 tools/verification/verify.py 的 changed_files() 在沙盒里返回空，
    run_tests 永远回「没有可验证的改动」，整条测试驱动反馈链**静默**失效。
    （静默是关键：没有任何报错，只是 agent 每次都拿不到反馈。）
    子进程路径在 task_worker.py 里也调了同一个函数 —— 两条路径都要覆盖。

    local_bench 的工作树**已经有 baseline 提交**，不要再 init 一次：
    那会把「当前状态」另存为一个提交，污染 reset() 的基线语义。
    """
    try:
        import subprocess
        # 必须确认 .git 就在 sandbox_dir 里，而不是 git 沿父目录找到的：
        # 沙盒若恰好落在本项目内部，`rev-parse` 会命中外层仓库并返回 0，
        # 于是跳过 init —— 沙盒永远不是自己的 git 仓库，反馈链静默失效。
        if (Path(sandbox_dir) / ".git").exists():
            top = subprocess.run(
                ["git", "-C", str(sandbox_dir), "rev-parse", "--show-toplevel"],
                capture_output=True, text=True, timeout=30,
            )
            if top.returncode == 0 and Path(
                top.stdout.strip()
            ).resolve() == Path(sandbox_dir).resolve():
                return
        from tasks import make_git_workspace
        make_git_workspace(sandbox_dir)
    except Exception as e:                              # noqa: BLE001
        # 建仓库失败不该让任务跑不起来：agent 仍能完成任务，只是拿不到
        # run_tests 的反馈。降级而不是崩溃。
        print(f"[Sandbox] git 初始化失败（不影响任务执行，但 run_tests 将无反馈）: {e}")


def _wait_with_deadline(proc, timeout_s: float, poll_interval: float = 0.5) -> bool:
    """等子进程结束；超时返回 True。

    用**墙钟**（time.time）判超时，而不是 proc.wait(timeout=...)：
    2026-10-31 实测，机器休眠后 Windows 的等待计时跟着进程一起冻住 ——
    两个分片在 01:03 停住，11 小时后进程还活着，1500s 的超时一次都没触发，
    直到人工发现。墙钟在休眠期间照走，醒来后的第一轮就能判定「早该杀了」。

    代价是每 0.5 秒醒一次（一个任务约 3000 次，可忽略）——
    换的是「休眠/挂起之后不会无限期挂着」。
    """
    deadline = time.time() + timeout_s
    while proc.poll() is None:
        if time.time() >= deadline:
            return True
        time.sleep(poll_interval)
    return False


_FALLBACK_RE = re.compile(
    r"\[Fallback\]\s+(\S+)\s+失败\s+\((\w+)\)[^\n]*?切换至\s+(\S+)")
_RETRY_RE = re.compile(r"\[Retry \d+/\d+\]\s+(\w+)")


def _model_events(log_bytes: bytes) -> dict:
    """从 worker 日志里捞「模型换过没有 / 重试过几次」。

    这两类事件只打在子进程 stderr 上。不解析的话，报告里的
    `settings.model` 只是**起始**模型：中途 429 降级之后实际跑的是谁，
    事后只能翻日志，而日志还会随临时目录销毁（只留一份人工副本）。
    计数为 0 本身也是结论 —— 它证明这一题全程同一个模型。
    """
    text = log_bytes.decode("utf-8", errors="replace")
    fallbacks = _FALLBACK_RE.findall(text)
    retries = _RETRY_RE.findall(text)
    return {
        "model_fallbacks": len(fallbacks),
        "fallback_chain": [f"{src} -> {dst} ({err})" for src, err, dst in fallbacks],
        "fallback_errors": [err for _, err, _ in fallbacks],
        "retries": len(retries),
        "retries_by_error": dict(Counter(retries)),
        "rate_limit_retries": retries.count("RateLimitError"),
    }


def _run_task_in_subprocess(task, sandbox_dir, agent_runner, timeout_s, start,
                            run_id: str | None = None):
    """在独立子进程里跑任务，超时则强杀子进程并返回 timeout report。

    子进程负责 setup → 跑 agent → grade，把拍平后的 report 字段写进一个临时
    JSON 文件；父进程读该文件还原 TaskReport。超时时子进程被 kill，
    JSON 文件要么不存在要么写了一半 —— 两种情况都按「超时」处理。

    为什么不能复用外部传入的 agent_runner：
      真实 runner 是闭包，没法 pickle 到子进程。所以子进程自己
      import make_real_runner()。--demo 是假 runner（纯本地、不会卡），
      这条路走不到子进程分支，因此不受影响。

    输出重定向到临时文件，绝不能用 stdout=PIPE（踩过坑）：
      agent 每步都打印大量调试日志，PIPE 缓冲区（Windows 默认仅 4KB）
      很快被填满；父进程此时在 proc.wait() 里干等、没人读管道，
      子进程写阻塞 → 双方永久互锁。实测每个任务都会卡到超时，
      且症状伪装成「agent 零步零 token 卡死」，极具迷惑性。
      重定向到文件既不阻塞，又能在出错时回溯子进程输出。
    """
    import subprocess
    import tempfile

    # 日志与轨迹的留存目录。用绝对路径 —— 子进程内部会 chdir 到沙盒，
    # 相对路径会落到沙盒里、随 TemporaryDirectory 一起被删掉（曾经踩过）。
    keep_dir = Path(os.path.abspath(_PROJECT_ROOT / "evals/reports/worker_logs"))
    trace_dir = trace_dir_for(run_id)
    keep_dir.mkdir(parents=True, exist_ok=True)
    trace_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=f"worker_{task.id}_") as wtmp:
        result_path = Path(wtmp) / "result.json"
        log_path = Path(wtmp) / "worker.log"
        worker = Path(__file__).resolve().parent / "task_worker.py"

        cmd = [sys.executable, "-X", "utf8", str(worker),
               task.id, str(sandbox_dir), str(result_path), str(trace_dir)]

        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        # 断网开关在这里落地，和 CLI 解耦：
        #   ① 走 --allow-network 时父进程写的是 "0"，setdefault 不会覆盖它；
        #   ② 不经 CLI 的入口（negative_controls 等直接 import run_eval 的脚本）
        #      默认也断网 —— 否则「评测断网」只对一半的评测成立。
        # 子进程里的 LLM 客户端也要访问 DeepSeek，死代理只加在**工具子进程**
        # 的 bash 上（tools/execution/offline.blackhole_env 在执行时注入），这里不污染。
        env.setdefault(offline.ENV_VAR, "1")

        with log_path.open("wb") as logfh:
            proc = subprocess.Popen(
                cmd,
                stdout=logfh,      # ← 必须落文件，不能 PIPE（见 docstring）
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=env,
                cwd=str(_PROJECT_ROOT),
            )

            wall_start = time.time()
            timed_out = _wait_with_deadline(proc, timeout_s)

            if timed_out:
                # 强杀：连同子进程可能拉起的孙进程一起干掉
                proc.kill()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
                # 超时分支原先直接 return，跳过了下面统一留存的日志副本 ——
                # 于是 worker_logs/ 里留下的是**上一次**运行的旧日志（甚至
                # 是另一道题的精简版），排查超时现场时会被它误导。
                # 临时目录随后销毁，日志必须在这里先落盘。
                log_bytes = b""
                try:
                    logfh.flush()
                    os.fsync(logfh.fileno())
                except OSError:
                    pass
                try:
                    log_bytes = log_path.read_bytes()
                    (keep_dir / f"{task.id}.log").write_bytes(log_bytes)
                except OSError:
                    pass
                # 子进程没机会写 result.json，但 trace 是增量刷盘的 ——
                # 已经跑到哪一步、卡在哪个工具上，这里仍能捞回来
                partial = _read_trace_jsonl(trace_dir / f"{task.id}.trace.jsonl")
                _dump_trace(trace_dir / f"{task.id}.trace.jsonl", partial)
                report = _report_from_partial_trace(
                    task, partial,
                    # 休眠期间 monotonic 可能不走；墙钟更接近人以为的「跑了多久」
                    duration_s=max(time.monotonic() - start,
                                   time.time() - wall_start),
                    reason=f"任务超时（超过 {timeout_s:.0f}s 未完成，已强杀子进程）",
                )
                report.meta.update(_model_events(log_bytes))
                return report

        tail = ""
        raw = b""
        try:
            raw = log_path.read_bytes()
            tail = raw[-800:].decode("utf-8", errors="replace")
            # 留存一份日志，临时目录销毁后仍可回溯子进程到底输出了什么
            (keep_dir / f"{task.id}.log").write_bytes(raw)
        except OSError:
            pass

        # 轨迹以增量 JSONL 为准（含被强杀时已刷盘的部分），它比 result.json 更全
        trace = _read_trace_jsonl(trace_dir / f"{task.id}.trace.jsonl")

        if not result_path.exists():
            return TaskReport(
                task_id=task.id,
                passed=False,
                grader_reason=(f"子进程未产出结果（exit={proc.returncode}）：{tail}"),
                meta={**task.to_meta(), **_model_events(raw)},
                outcome="error",
                duration_s=time.monotonic() - start,
                trace=trace,
                verify_gate_rejections=_gate_rejections_from_trace(trace),
                green_scope=_green_scope_from_trace(trace),
                **_commit_events(trace),
            )

        try:
            payload = json.loads(result_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            return TaskReport(
                task_id=task.id,
                passed=False,
                grader_reason=f"子进程结果 JSON 解析失败: {e}",
                meta={**task.to_meta(), **_model_events(raw)},
                outcome="error",
                duration_s=time.monotonic() - start,
                trace=trace,
                verify_gate_rejections=_gate_rejections_from_trace(trace),
                green_scope=_green_scope_from_trace(trace),
                **_commit_events(trace),
            )

        # result.json 里的 trace 可能比 JSONL 少最后几步（刷盘有 0.3s 间隔）
        if not trace:
            trace = payload.get("trace") or []

    payload.pop("traceback", None)
    payload["trace"] = trace
    payload["duration_s"] = time.monotonic() - start
    known = {f.name for f in dataclasses.fields(TaskReport)}
    report = TaskReport(**{k: v for k, v in payload.items() if k in known})
    report.meta.update(_model_events(raw))
    return report


def _read_trace_jsonl(path: Path) -> list[dict]:
    """读增量轨迹文件，顺带修掉「最后一行写一半」和重复 seq。

    写作线程是 0.3 秒一刷，父进程可能在它写到一半时来读（尤其是强杀场景），
    末行 JSON 不完整是常态，直接跳过即可 —— 前面每一步都是完整落盘的。

    另一个坑：写入线程感知延迟可能让它把同一个 seq 写两遍，所以按 seq 去重。
    """
    if not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    steps: dict[int, dict] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            step = json.loads(line)
        except json.JSONDecodeError:
            continue          # 末行写一半，丢掉
        seq = step.get("seq")
        if isinstance(seq, int):
            steps[seq] = step
    return [steps[k] for k in sorted(steps)]


def _gate_rejections_from_trace(trace: list[dict]) -> int:
    """从轨迹里数验证闸门拒绝收工的次数（超时/异常路径用）。

    正常路径有 VerifyLedger 的计数；子进程被强杀时账本随进程一起没了，
    但闸门的返回文本已经落在轨迹的 result_preview 里（「你还不能收工：…」）。
    不捞回来，超时题就永远显示 gate_rejections=0 —— 和「闸门没拦」混读。
    """
    return sum(
        1 for step in trace
        for c in step.get("tool_calls", [])
        if c.get("name") == "goal_complete"
        and GATE_REJECTION_MARKER in (c.get("result_preview") or "")
    )


def _green_scope_from_trace(trace: list[dict]) -> str:
    """从轨迹里的 run_tests 调用还原最强绿信号（超时/异常路径用）。

    只看 run_tests 的 metadata（test_ok + verify_scope）；bash 手敲的
    pytest 没有结构化字段，宁可不认（保守），也不要从文本猜。
    """
    scopes = [
        c.get("verify_scope")
        for step in trace
        for c in step.get("tool_calls", [])
        if c.get("name") == "run_tests" and c.get("test_ok")
        and c.get("verify_scope")
    ]
    if "full" in scopes:
        return "full"
    return "targeted" if scopes else "none"


def _report_from_partial_trace(
    task, trace: list[dict], duration_s: float, reason: str,
) -> TaskReport:
    """超时被杀时，从已刷盘的增量轨迹里把能算的指标捞回来。

    超时分支原先只把 trace 塞进报告，tool_calls / tokens / llm_calls 全是 0。
    2026-11-04 的冒烟里 sphinx-10353 超时，轨迹有 98 轮、106 次工具调用、
    4.7M input token，报告和汇总却显示「一步没跑」—— 这不是缺数据，是
    汇总口径被悄悄改成了 0，和「agent 真的没动」长得一模一样。

    只回填轨迹里能直接数出来的量。Flow 节点步数（steps）、缓存命中数
    在轨迹里没有，保持 0，并用 meta.metrics_partial 标记，避免和正常
    路径的完整指标混读。
    """
    tool_calls = [tc for step in trace for tc in (step.get("tool_calls") or [])]
    errors = [tc for tc in tool_calls if tc.get("is_error")]
    meta = dict(task.to_meta())
    meta["metrics_partial"] = True
    return TaskReport(
        task_id=task.id,
        passed=False,
        grader_reason=reason,
        meta=meta,
        outcome="timeout",
        tool_calls=len(tool_calls),
        tool_errors=len(errors),
        tool_errors_by_name=dict(
            Counter(str(tc.get("name")) for tc in errors)),
        hallucinated_tools=sum(1 for tc in tool_calls if tc.get("exists") is False),
        tokens_input=sum(
            (s.get("tokens") or {}).get("input", 0) or 0 for s in trace),
        tokens_output=sum(
            (s.get("tokens") or {}).get("output", 0) or 0 for s in trace),
        # 正常路径下两者相等（一行轨迹 = 一次 LLM 轮次），超时也能这样数
        llm_calls=len(trace),
        # 账本随子进程一起没了，但这几项能从已刷盘的轨迹还原。
        verify_gate_rejections=_gate_rejections_from_trace(trace),
        green_scope=_green_scope_from_trace(trace),
        **_commit_events(trace),
        duration_s=duration_s,
        trace=trace,
    )


def _dump_trace(path: Path, steps: list[dict]) -> None:
    """把去重整理后的轨迹回写，保证磁盘上那份是干净的、可直接读的。

    增量写入时会留下重复 seq 和被截断的末行，这里一次性覆盖成规范版本。
    """
    if not steps:
        return
    try:
        with path.open("w", encoding="utf-8") as fh:
            for step in steps:
                fh.write(json.dumps(step, ensure_ascii=False) + "\n")
    except OSError:
        pass


def eval_settings() -> dict:
    """这次评测实际生效的模型开关 —— 写进报告，避免数字不可复现。

    reasoning 开关对结果影响极大（实测同一批任务：开 thinking 时 3 个里
    3 个截断/超时，关掉后 2 个通过）。报告里不记这一项，事后没人能解释
    两轮数字为什么差一倍。
    """
    from core.llm_client import _env_flag as _llm_env_flag

    model = os.environ.get("OPENCLAW_LLM_MODEL", "").strip()
    if not model:
        try:
            from core.llm_config import get_config
            model = get_config().resolve_tier("primary")[1]
        except Exception:                      # noqa: BLE001
            model = "unknown"
    return {
        "model": model,
        # 模型降级会把同一批结果混用不同模型，而 model 只记起始模型。
        # 记下这个开关，还要看每行 meta.model_fallbacks 才能断言「全程同模型」。
        "model_fallback": (
            "disabled" if _llm_env_flag("OPENCLAW_NO_MODEL_FALLBACK") else "enabled"),
        "thinking": "disabled" if _llm_env_flag("OPENCLAW_DISABLE_THINKING") else "default",
        # 沙盒里安全层会自动确认 DANGEROUS（没有真人可问），这一项必须进报告：
        # 否则「agent 修好了 bug」里混着「一条命令本来会被拦」的差别，不可复现。
        "safety_auto_confirm": os.environ.get(
            "OPENCLAW_SAFETY_AUTO_CONFIRM", "").strip().lower() in _TRUTHY,
        # 收工提醒是 A/B 开关。不记的话，completion_nudges 恒为 0 的两份报告
        # （一份没开、一份开了但从不触发）长得一模一样，会被误读成同一回事。
        "completion_nudge": "on" if completion_guard.enabled() else "off",
        "intent_mode": "none",
        # 断网同理，而且更根本：实测 22/58 道题访问过外网、17 道最终通过，
        # 其中至少 3 道直接 curl 了**本题的 GitHub PR 补丁**。断网前后的
        # 通过率不是同一个口径，必须写进报告才能分辨。
        "network": "off" if offline.enabled() else "on",
    }


def _select_tasks(task_ids=None, *, include_generated: bool = False) -> list:
    """按过滤条件算出这一轮要跑的任务。

    单独抽出来，是因为 --resume 合并进度时需要知道「这一轮的任务集合」，
    才能把 progress.jsonl 里**属于本轮**的旧结果读回来；否则续跑后的
    报告只剩后半截，pass rate 会被算高或算低（分母悄悄变小）。
    """
    tasks = list(TASKS) + list(SWE_TASKS)
    if include_generated:
        tasks += load_generated_tasks()
    return [t for t in tasks if task_ids is None or t.id in task_ids]


def load_progress_reports(
    progress_path: Path,
    task_ids: list[str],
) -> list[TaskReport]:
    """从 progress.jsonl 还原已完成的 TaskReport（供 --resume 合并）。

    注意：进度行里没有 trace（只存了 trace_steps），还原出来的 report
    轨迹为空。所有指标都完整，只有事后回看逐步轨迹时缺这一段。
    """
    if not progress_path.exists():
        return []
    known = {f.name for f in dataclasses.fields(TaskReport)}
    wanted = set(task_ids)
    by_id: dict[str, TaskReport] = {}
    for line in progress_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        task_id = row.get("task_id")
        if task_id in wanted:
            report = TaskReport(**{
                key: value for key, value in row.items() if key in known
            })
            # 旧进度文件没有 traces_dir 字段，但每行早就有 run_id ——
            # 轨迹目录就是按 run_id 命名的，能推出来。推不出来（老到连
            # run_id 都没有）就留空，由报告 meta 兜底，不猜一个不存在的目录。
            if not report.traces_dir and row.get("run_id"):
                report.traces_dir = str(trace_dir_for(row["run_id"]))
            by_id[task_id] = report
    return [by_id[i] for i in task_ids if i in by_id]


def run_all(
    agent_runner,
    task_ids=None,
    *,
    timeout_s: float | None = None,
    progress_path: Path | None = None,
    resume: bool = False,
    include_generated: bool = False,
    run_id: str | None = None,
) -> list[TaskReport]:
    """跑一批任务，每个任务独立临时沙盒，返回 report 列表。

    容错：
      - 单任务异常隔离：setup / runner / grade 抛错 → 记 outcome="error" 继续下一个
      - 增量落盘：每跑完一个任务，把 report 追加一行到 progress_path（JSONL）
      - 断点续跑：resume=True 时读 progress_path，跳过已完成的任务

    include_generated=True 时追加 reduce_pipeline 降维出的任务（默认关闭，
    与手写任务分开跑，避免混在一起难以归因）。
    """
    global _CURRENT_RUN_ID
    _CURRENT_RUN_ID = run_id or new_run_id()
    run_id = _CURRENT_RUN_ID

    tasks = _select_tasks(task_ids, include_generated=include_generated)

    # 换行不落盘：--demo 是假 runner（不调 LLM），它的 FAIL 结果一旦写进
    # progress.jsonl，后续 --resume 会把这些任务当成「已完成」全部跳过，
    # 导致真实评测一个都不跑。宁可分开存，也不能污染 resume 的语义。
    if agent_runner is _demo_runner and progress_path is not None:
        raise ValueError(
            "拒绝把 --demo（假 runner）的结果写入 progress.jsonl："
            "它不调 LLM、结果必为 FAIL，写入后 --resume 会误跳过真实评测。"
            "请去掉 --resume/--report-dir，或改用真实 runner。"
        )

    # 断点续跑：读进度文件，跳过已完成的 task_id
    done_ids: set[str] = set()
    if resume and progress_path is not None and progress_path.exists():
        for line in progress_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                done_ids.add(json.loads(line)["task_id"])
            except (json.JSONDecodeError, KeyError):
                continue

    reports = []
    for task in tasks:
        if task.id in done_ids:
            print(f"[skip] {task.id:<24} 已在进度文件中完成，跳过")
            continue

        # 每个任务独立 tmp 沙盒：可复现 + 可并行 + 互不污染。
        # Windows 上 agent 起的 pygit 可能还占着 .git/objects 里的临时文件，
        # 默认清理会抛 PermissionError 把整轮评测打断 —— 一个任务的沙盒
        # 删不掉不该让剩下的任务全不跑。ignore_cleanup_errors 只跳过删除，
        # 评测结果本身不受影响（残留目录落在 %TEMP%，可另行清理）。
        with tempfile.TemporaryDirectory(
            prefix=f"eval_{task.id}_", ignore_cleanup_errors=True
        ) as tmp:
            start = time.monotonic()
            try:
                report = run_task(task, Path(tmp), agent_runner, timeout_s=timeout_s,
                                  run_id=run_id)
            except Exception as e:
                # 单任务异常隔离：不中断整体
                report = _error_report(
                    task, "error",
                    f"任务执行抛异常: {type(e).__name__}: {e}",
                    time.monotonic() - start,
                )
        # 轨迹目录跟着记录走，而不是只挂在报告 meta 上：--resume 跨运行续跑时，
        # 早先完成的记录在旧 run_id 的目录里，报告 meta 只指向新的那一份。
        # 不写进每条记录，合并后的报告就找不到那些题的轨迹（check_traces 会
        # 报「轨迹缺失」，和落盘缺陷无法区分）。
        if run_id and not report.traces_dir:
            report.traces_dir = str(trace_dir_for(run_id))
        reports.append(report)

        # 增量落盘：每完成一个任务就追加一行（崩溃也不丢已跑结果）
        if progress_path is not None:
            progress_path.parent.mkdir(parents=True, exist_ok=True)
            row = dataclasses.asdict(report)
            # 每行带 run_id：合并多份进度/报告后，仍能认出这一行属于哪次运行
            row["run_id"] = run_id
            # 轨迹不进进度文件：progress.jsonl 是逐行 append 的指标流水，
            # 塞进上千行 trace 会让它每行几十 KB，且 merge_report 等消费方
            # 都是按「一行一个指标快照」解析的。轨迹另有 traces/*.jsonl。
            row["trace_steps"] = len(row.pop("trace", []) or [])
            line = json.dumps(row, ensure_ascii=False)
            with progress_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    return reports


# ---------------------------------------------------------------------------
# 假 runner（自检用）与 真实 runner 挂载点
# ---------------------------------------------------------------------------

def _demo_runner(sandbox_dir: Path, goal: str) -> dict:
    """假 runner：不调 LLM，用于验证 harness 链路（建沙盒→采集→判分→汇总）。

    它不会真正完成任务，所以 --demo 里所有 grade 都会判 FAIL——
    这正好验证「判分器能正确识别未完成」，链路本身不崩。
    """
    mc = MetricsCollector()
    mc.record_tool_call("read", {"path": "README.md"}, is_error=False)
    mc.record_tool_call("write", {"path": "README.md"}, is_error=False)
    return {
        "outcome": "done",
        "steps": 3,
        "iterations": 1,
        "final_text": "（demo）已按要求完成任务",
        "metrics": mc,
    }


# 外层 goal 迭代上限，与 create_agent.run_goal 的默认值一致
MAX_GOAL_ITERATIONS = 20

# 单次 flow.run() 的节点跃迁上限。**评测专用，不改 core/node.py 的全局默认。**
#
# 为什么评测要单独调大（实测 2026-09-14）：
#   Flow 的默认 50 步听起来够，但一步 ≠ 一次工具调用 ——
#   ChatNode → ToolCallNode 每次跃迁算 1 步，所以一个「调工具然后看结果」
#   的回合 = 2 步。**50 步 = 只有 25 次工具调用。**
#
#   证据：pytest-5254 三次重跑（r1/r2/r3）**全部** steps=50、outcome=max_steps，
#   其中 r1 的测试断言**已经改对了**（passed=True），却因为步数耗尽没输出结论。
#   而 create_agent.py:441 一旦 max_steps 就直接 break 整个 goal 循环 ——
#   MAX_GOAL_ITERATIONS=20 那层形同虚设，没有第二次机会。
#
#   于是「agent 能力不足」和「预算不够」在数据上分不开，评测失去归因能力。
#   提到 200（=100 次工具调用）先测出任务的**真实需求**，再回填合理值。
EVAL_MAX_STEPS = 200

# 连续多少轮「一个工具都没调」判定为空转（outcome=stalled）。
# ⚠️ 原先这里写的是「23 条轨迹在闸门拒绝后一路空转到迭代上限」。该数字来自
# 历史 JSONL 轨迹，而那批轨迹有落盘缺陷（工具调用被记成空，见 task_worker），
# 已作废 —— 阈值 3 的理由现在只剩「1~2 个纯文本轮次是正常收尾」这一条。
MAX_EMPTY_ROUNDS = 3


# 埋点位置：MetricsCollector 通过 runtime.context["metrics_collector"] 注入，
# 由 agent 层的 ToolCallNode 在每次工具调用后直接 record_tool_call
# （含结果指纹 result_content），并按 loop_level 做分级响应。
# 评测框架不再包装 executor，只负责注入 mc 实例。


def _extract_final_text(conv_mem, last_payload) -> str:
    """从最后一次 flow.run 的 payload 或历史里取 agent 最终文本输出。"""
    if isinstance(last_payload, dict) and last_payload.get("content"):
        return last_payload["content"]
    for msg in reversed(conv_mem.messages):
        if msg.get("role") == "assistant" and msg.get("content"):
            return msg["content"]
    return ""


def _trailing_tool_less_steps(mc: MetricsCollector) -> int:
    """轨迹尾部连续「一个工具都没调」的 LLM 轮次数。

    为什么按 LLM 轮次而不是按 goal 迭代算（这是踩过后的改法）：
        最初按「整个 flow.run() 里零工具调用」判定，粒度太粗 —— 一次
        flow.run 里可以有很多轮 LLM 调用，只看整轮有没有调过工具，会把
        「前 5 轮只说话、第 6 轮终于动手」也算成正常，而且抓不到尾部连续
        多少轮没动手。

        ⚠️ 原来这里引用的「160 条轨迹里 77 条连续 5~18 个纯文本轮次」来自
        历史 JSONL，而那批轨迹受落盘缺陷影响（工具调用被写成空，见
        task_worker._spawn_trace_writer）—— 那个数字作废，不要再用。
        本函数本身读的是**内存**里的 trace：driver 在 flow.run 返回后调用，
        此时每一步都已 end_step，内容是定稿的，不受落盘缺陷影响。
    """
    n = 0
    for step in reversed(mc.trace):
        if step.get("tool_calls"):
            break
        n += 1
    return n


def _commit_events(trace: list[dict]) -> dict:
    """从轨迹里的提交结论统计提交行为。

    数据来自工具 metadata（tools/git_tools.py 的 ToolOutput）：
      committed             —— 真的产生了提交（False 包括「没有文件改动」）
      committed_while_red   —— 验证有失败、但 blocking=False 仍然提交了

    两个入口都要看：
      git_commit      agent 主动提交
      goal_complete   收尾时自动 commit_with_verify —— 评测里大部分提交
                      走的是这条，只数 git_commit 会系统性低估。

    为什么从 trace 汇总而不是让指标收集器维护计数器：一次任务可能提交多次，
    计数必须和实际轨迹一致；trace 是唯一的事实来源，重扫不会和埋点分叉。
    """
    calls = [
        c for step in trace
        for c in step.get("tool_calls", [])
        if c.get("name") in ("git_commit", "goal_complete")
    ]
    return {
        "git_commits": sum(1 for c in calls if c.get("committed")),
        "committed_while_red": sum(
            1 for c in calls if c.get("committed_while_red")),
    }


def _run_goal_eval(runtime, goal_text: str, mc: MetricsCollector) -> dict:
    """去交互版 goal 循环：喂 goal → 跑 flow → 埋指标 → 返回 run_task 约定的结果。

    对应 create_agent.run_goal 的非交互版本，额外：
      - 累计 flow.last_steps 作为 steps（效率指标）
      - 工具调用指标由 ToolCallNode 通过 runtime.context["metrics_collector"] 采集
      - flow 返回 loop_break（死循环硬断）时终止，outcome 记为 "loop_break"
      - 终止原因分两类：**出口工具写的**（done / done_unverified / blocked，
        看 runtime.goal.outcome）和**driver 判的**（max_steps / incomplete /
        stalled / loop_break / error）。后者优先 —— 预算耗尽不能被模型
        一句「我做完了」覆盖成 done。
    """
    runtime.goal.text = goal_text
    runtime.goal.active = True
    runtime.goal.outcome = None
    runtime.goal.block_reason = None

    # ---- 断点续跑：必须在循环之前启用 ----
    # 时序很关键：enable_checkpoint 内部会 truncate 历史（丢弃崩溃轮次的
    # 半成品消息）。如果等到循环里 add_message(goal_message) 之后再恢复，
    # 截断会把刚加的那条 goal 消息一起削掉，agent 就看不到目标了。
    #
    # ⚠️ 为什么要 _resume_this_task 这个开关，而不是「有快照就恢复」：
    #    快照现在存在沙盒之外（reports/checkpoints/<task_id>/），会跨运行留存。
    #    如果见到就恢复，那么**上一次跑完留下的快照**会让下一次运行直接跳过
    #    全部工具调用 —— 判分器看到文件已经改好了，判定 passed，
    #    但这个"通过"是上一次的功劳，本次什么都没做。评测数据被静默污染，
    #    比崩溃更坏（崩溃至少看得见）。
    #    所以：默认**不恢复**，只有显式声明「我知道这任务上次是崩的」才恢复；
    #    任务正常结束（_run_goal_eval 末尾）会清掉快照，避免残留。
    resumed_step = 0
    checkpoint_dir = getattr(runtime, "_checkpoint_dir", None)
    # 验证账本按任务重置 —— 上一个任务遗留的「脏」会污染本任务的闸门判定。
    # green_evidence 也必须清：它是按任务累计的，不清的话上一题的「全量绿」
    # 会让这一题的 green_scope 虚报成 full。
    ctx = runtime.context
    ledger = ctx.get("verify_ledger")
    if ledger is not None:
        ledger.dirty = False
        ledger.ever_green = False
        ledger.nudged = False
        ledger.gate_rejections = 0
        ledger.green_evidence = []
    _counter = ctx.get("_ask_counter")
    if _counter is not None:
        _counter["count"] = 0

    if checkpoint_dir is not None:
        if getattr(runtime, "_resume_this_task", False):
            runtime.enable_checkpoint(checkpoint_dir)
            from agent.persistence.recovery import resume_pending
            resume_pending(runtime)
            resumed_step = runtime.resumed_step
        else:
            runtime.enable_checkpoint(checkpoint_dir, resume=False)

    total_steps = resumed_step     # 从快照的步数接着累计，不是从 0 重算
    iterations = 0
    final_text = ""
    outcome = "done"
    # 空转干预：`nudged` 是「本轮连续空转里提醒过没有」（决定下一次是提醒还是
    # 终止），`nudges` 是本次任务的提醒次数（铺进报告，用来验证干预真的生效，
    # 而不是只写在文档里）。
    stall_nudged = False
    stall_nudges = 0
    # 收工提醒（A/B，默认关）：只治「干完了没签字 → 目标被重喂 → 重做一遍」。
    # 开关在循环外读一次，避免跑一半改环境变量把同一次运行切成两半。
    completion_on = completion_guard.enabled()
    completion_nudged = False
    completion_nudges = 0

    while runtime.goal.active:
        if iterations >= MAX_GOAL_ITERATIONS:
            outcome = "incomplete"
            break

        # 让 ChatNode/ToolCallNode 把 step 归到正确的迭代号下（trace 用）
        ctx["_goal_iteration"] = iterations

        runtime.conv_mem.add_message(goal_message(runtime.goal))

        last_action, last_payload = runtime.flow.run(None, max_steps=EVAL_MAX_STEPS)
        total_steps += runtime.flow.last_steps
        final_text = _extract_final_text(runtime.conv_mem, last_payload)
        tool_less = _trailing_tool_less_steps(mc)

        if last_action in ("max_steps", "error", "loop_break"):
            # 预算被**纯文本轮次**烧光，和「任务真的需要更多步数」是两回事：
            # 前者是模型失去了动作能力，后者是任务太大。前者记 stalled，
            # 否则「加大预算」这个决策会被错误数据支撑（见下面空转检测）。
            outcome = ("stalled" if last_action == "max_steps"
                       and tool_less >= MAX_EMPTY_ROUNDS else last_action)
            break

        if mc.detect_loop():
            # 软死循环：连续重复同样的 (tool, args)，提前终止省 token
            break

        # ---- 空转检测（stalled）----
        # 尾部连续 MAX_EMPTY_ROUNDS 个 LLM 轮次没有任何工具调用，说明模型已经
        # 失去了「动手」的能力，只是在反复输出文本。这时把同一条 goal 消息
        # 再喂一遍，它看到的输入几乎没变 —— 期望它下一轮突然开始干活，
        # 是没有依据的乐观。
        #
        # ⚠️ 这一段的原始依据（「77 条轨迹出现过闸门拒绝、52 条连续 ≥3 轮
        # 纯文本」）来自历史 JSONL 轨迹，而那批轨迹本身是错的：落盘线程在
        # begin_step 时就写，工具的调用还没挂上去，于是带工具的轮次被记成
        # 纯文本（40 个可比对任务 0 个对得上，见 task_worker 的说明）。
        # 落盘已修，但历史数据修不回来 —— 所以这个判据现在按「保险」对待，
        # 它能省多少轮要等修好后的轨迹重新统计，不要引用旧数字。
        #
        # 判据本身不依赖轨迹文件：它读内存里的 mc.trace，而 driver 是在
        # flow.run 返回之后才读，那时每一步都已 end_step，内容是定稿的。
        #
        # 阈值取 3 而不是 1：正常收尾也会有 1~2 个纯文本轮次（总结 + 解释），
        # 判定点在 flow.run 的边界上，连续 3 轮纯文本才说明这一整段都没有动作。
        # 放宽代价小（多 2 轮），收紧误杀代价大。
        #
        # ---- 但判到阈值不直接断，先逼一个选择 ----
        # `stalled` 只是事后改名，前面那几轮照样烧掉。而模型之所以空转，
        # 是因为它**不觉得自己卡住了**：被验证闸门拒绝后既不能收工，也没有
        # 别的事可做。所以在这里插一条强指令，把开放式的「再想想」压成
        # 二选一（动手 / 报 blocked），多给一轮再看。
        # 具体判据和措辞的理由见 evals/runner/stall_guard.py。
        #
        # 为什么 `max_steps` 那一支不享受这个宽限：那是**一次 flow.run 内部**
        # 就把整个 200 步预算烧完了，再给一轮等于再给 200 步，不是「多一轮」。
        # 这种情况已经有正确标签（stalled），不在这里加码。
        action = decide(tool_less=tool_less, already_nudged=stall_nudged,
                        threshold=MAX_EMPTY_ROUNDS)
        if action == BREAK:
            iterations += 1
            outcome = "stalled"
            break

        if action == NUDGE:
            runtime.conv_mem.add_message(
                {"role": "system", "content": STALL_NUDGE})
            stall_nudged = True
            stall_nudges += 1
        elif tool_less == 0:
            # 只要动过一次手，连续空转就断了 —— 下一次空转重新享有提醒机会。
            stall_nudged = False

        # ---- 收工提醒（A/B，默认关）----
        # 目标仍然活跃 + 尾部恰好 1 个纯文本轮次 = **下一次重喂即将发生**。
        # 与其把同一条目标消息再念一遍，不如让它给个结论：收工，或者继续动手。
        # 为什么不要求「已改过文件」：这一轮纯文本可能是在规划，也可能是在
        # 总结，消息对两种情况都成立；加条件反而会漏掉最难判的那批。
        # 为什么只在 tool_less == 1：≥2 交给 stall_guard 逐级加码，避免两条
        # 不同措辞的提醒在同一轮撞车。
        if completion_on and completion_guard.should_nudge(
                tool_less=tool_less,
                goal_active=runtime.goal.active,
                already_nudged=completion_nudged):
            runtime.conv_mem.add_message(
                {"role": "system", "content": COMPLETION_NUDGE})
            completion_nudged = True
            completion_nudges += 1
        elif tool_less == 0:
            # 动过手 → 这段纯文本结束了，下一次「只说话」重新提醒。
            completion_nudged = False

        iterations += 1

    # ---- 终止分类：以**出口工具实际做了什么**为准 ----
    # 循环正常退出（goal.active 被工具置 False）时，outcome 才是工具写下的值；
    # 如果是本函数自己 break 掉的（max_steps / incomplete / stalled / 死循环），
    # goal.outcome 仍是 None，保留上面的判定 —— 不能让它把一个「预算耗尽」
    # 覆盖成 done。
    if outcome == "done" and runtime.goal.outcome:
        outcome = runtime.goal.outcome

    # ---- 正常收尾：清掉快照，别给下一次运行留地雷 ----
    # 任务跑完了（不管 outcome 是 done 还是 max_steps —— 那都是**本次**的
    # 完整结论），快照就没有存在意义了。留着它，下一次同任务运行会
    # 「恢复」到上一次的进度上，判分结果就不是本次产生的了。
    # 只有进程被强杀时走不到这里，快照才会留下 —— 那正是它该留下的时候。
    if checkpoint_dir is not None:
        try:
            from agent.persistence.checkpoint import CheckpointStore
            CheckpointStore(Path(checkpoint_dir) / "checkpoint.json").clear_all(
                getattr(runtime, "_journal", None))
        except Exception as exc:
            print(f"[Checkpoint] 清理快照失败（不影响本次结果）: {exc}")

    return {
        "outcome": outcome,
        "block_reason": runtime.goal.block_reason or "",
        "steps": total_steps,
        "iterations": iterations,
        "stall_nudges": stall_nudges,
        "completion_nudges": completion_nudges,
        # 验证闸门拒绝收工的次数与绿信号来源 —— 见 tools/verification/run_tests.VerifyLedger。
        # 与 completion_nudges 分开：后者是默认关的 A/B 开关。
        "verify_gate_rejections": getattr(ledger, "gate_rejections", 0),
        "green_scope": getattr(ledger, "green_scope", "none"),
        # git_commit 的提交结论；见 _commit_events。
        **_commit_events(mc.trace),
        "final_text": final_text,
        "metrics": mc,
    }


def _attach_usage(result: dict) -> dict:
    """把本任务的 token / 前缀缓存计量补进 result 字典。

    这些量都在 `get_client()` 的进程内累加器里，按任务取差值（评测在任务
    开始前 `reset_tokens()`）。单独抽成函数是为了能不起 LLM 就测到 ——
    这个补字段的动作**曾经漏过一次**：

        实测（2026-10-29，3 题实机跑）：tokens_input 有值（106,355），
        cache_* 和 llm_calls 全是 0，因为 `_run_goal_eval` 的返回 dict
        从来不含这些键，而 runner 只补了 token。报告上 0 会被读成
        「缓存一次都没命中」，把一个「没测」伪装成一个「测出来的坏结果」。

    所以四个缓存字段必须一起补：
        cache_reported_calls == 0  → 供应商没报，命中率未知
        hit_rate == 0              → 报了但全未命中
    少一个字段，这两种情况就分不开。
    """
    from core.llm_client import get_client

    tokens_in, tokens_out = get_client().total_tokens()
    cs = get_client().cache_stats()
    result["tokens_input"] = tokens_in
    result["tokens_output"] = tokens_out
    result["tokens_cache_hit"] = cs["hit_tokens"]
    result["tokens_cache_miss"] = cs["miss_tokens"]
    result["cache_reported_calls"] = cs["reported_calls"]
    result["llm_calls"] = cs["calls"]
    return result


def make_real_runner():
    """构造基于 Flow/ChatNode/ToolCallNode 的真实 agent runner。

    复用 agent/create_agent.py 的 _build_agent 初始化，差别只在：
      - chdir 到 sandbox_dir，让工具相对路径基于任务沙盒（finally 恢复）
      - 注入 runtime.context["metrics_collector"]，让 ToolCallNode 采集指标 + 分级响应
      - 用 _run_goal_eval 驱动 goal 循环（去交互）
      - 从 get_client() 的 token 累加器按任务取差值填入 tokens_input/output
    """
    from core.llm_client import get_client

    def _runner(sandbox_dir: Path, goal: str) -> dict:
        prev_cwd = Path.cwd()
        os.chdir(sandbox_dir)
        stop_writer = None
        try:
            # 记忆/git 根也用 sandbox_dir：完全隔离，不污染真实项目，
            # 任务结束随 TemporaryDirectory 一并删除
            runtime = _build_agent(sandbox_dir, sandbox_dir)

            # 断点续跑：快照必须放在**沙盒之外**。
            # 沙盒是 TemporaryDirectory，跑完就删 —— 快照放里面等于
            # 「崩溃时写下了、重启后找不到」，续跑永远只能从头开始，
            # 快照白写。放在 reports/checkpoints/<task_id>/ 下，
            # 和 keep_dir / trace_dir 同样的理由：留存路径绝不能是相对
            # 或临时的（见本文件上面那条「曾经踩过」的注释）。
            # 挂到 runtime 上由 _run_goal_eval 在正确时序点启用（见那里的注释）。
            # 用环境变量开，默认关闭 —— 快照会带来额外磁盘写，不该默认承担。
            if os.environ.get("OPENCLAW_CHECKPOINT", "").strip() not in ("", "0", "off"):
                task_key = getattr(_runner, "_task_id", None) or "unknown"
                ckpt_dir = (Path(os.path.abspath(
                    _PROJECT_ROOT / "evals/reports/checkpoints")) / str(task_key))
                runtime._checkpoint_dir = ckpt_dir
                # 是否**真的**接着上次跑。默认关 —— 见 _run_goal_eval 里的说明：
                # 悄悄恢复一份上一次跑完留下的快照，会产出一个「不是本次做出来的」
                # passed。只有在明确知道上次是崩的（人工排障）时才开。
                runtime._resume_this_task = (
                    os.environ.get("OPENCLAW_RESUME_TASK", "").strip()
                    not in ("", "0", "off"))
                # ⚠️ 评测里**必须**关掉交互确认：恢复遇到「结果未知」时
                # 会去问用户，而子进程没有 stdin —— input() 会 EOFError 或
                # 永久挂起，把一次超时变成一个卡死的 worker。
                # 关掉后 confirm 返回 unavailable，恢复逻辑走保守分支（不重跑），
                # 并把这些调用记进 _uncertain_calls 供报告标记。
                from agent.confirm import Confirmer, set_confirmer
                set_confirmer(Confirmer(interactive=False))

            mc = MetricsCollector()
            runtime.context["metrics_collector"] = mc

            # 子进程会把 trace 落盘路径挂到 runner 上，让轨迹能扛住超时强杀
            sink = getattr(_runner, "_trace_sink", None)
            if sink is not None:
                from task_worker import _spawn_trace_writer
                stop_writer = _spawn_trace_writer(Path(sink), mc)

            get_client().reset_tokens()
            result = _run_goal_eval(runtime, goal, mc)
            return _attach_usage(result)
        finally:
            # 先停写入线程再恢复 cwd：线程按绝对路径写，但句柄要尽快释放
            if stop_writer is not None:
                stop_writer()
            os.chdir(prev_cwd)

    _runner._trace_sink = None
    return _runner


# ---------------------------------------------------------------------------
# 结果落盘
# ---------------------------------------------------------------------------

def _tool_profile() -> str:
    """当前工具档位名。取不到就返回 unknown，不能让报告因此写不出去。"""
    try:
        from tools.profiles import profile_name

        return profile_name()
    except Exception:
        return "unknown"


def _reports_to_list(reports: list[TaskReport]) -> list[dict]:
    """把 TaskReport 列表转成可序列化的 dict 列表（每个任务全字段留存）。

    trace 单独剔掉：一个任务的轨迹动辄上千行、几百 KB，塞进汇总报告会让
    文件膨胀到几十 MB。轨迹有专门的落盘位置（evals/reports/traces/*.jsonl），
    报告里只留条目数，够定位到「去哪个文件看」。
    """
    out = []
    for r in reports:
        d = dataclasses.asdict(r)
        d["trace_steps"] = len(d.pop("trace", []) or [])
        out.append(d)
    return out


def write_report(
    reports: list[TaskReport],
    summary: dict,
    report_dir: Path,
    *,
    mode: str,
    group_by: str | None = None,
    run_id: str | None = None,
) -> Path:
    """把评测结果写成一个带时间戳的 JSON 报告文件，返回文件路径。

    报告包含：
      - meta: 运行元信息（模式 / 任务数 / 分桶维度 / 时间戳文件名）
      - summary: 与终端打印一致的汇总 dict（整体或按 group_by 分桶）
      - tasks: 每个 TaskReport 的完整快照，便于事后分析 / 对比
    """
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = report_dir / f"eval_{stamp}.json"

    payload = {
        "meta": {
            "mode": mode,
            "n_tasks": len(reports),
            "group_by": group_by,
            "stamp": stamp,
            # 轨迹在 evals/reports/traces/<run_id>/ 下；没有它就只能靠猜配对
            "run_id": run_id or current_run_id(),
            "traces_dir": str(trace_dir_for(run_id)),
            # 这次跑的是哪个工具集 —— 不记下来的话，lean 与 full 两次
            # 运行的分数不可比，却没有任何字段能看出来（见 tools/profiles.py）
            "tool_profile": _tool_profile(),
        },
        "summary": summary,
        "tasks": _reports_to_list(reports),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main() -> None:
    # Windows 控制台默认可能是 GBK，强制 UTF-8 输出，避免中文 reason 乱码
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Agent eval harness")
    parser.add_argument("--task", action="append", default=None,
                        help="只跑指定 task id（可多次指定）")
    parser.add_argument("--group-by", default=None,
                        help="按 meta 字段分桶汇总，如 difficulty / skill")
    parser.add_argument("--demo", action="store_true",
                        help="用假 runner 验证链路，不调真实 LLM")
    parser.add_argument("--report-dir", default="evals/reports",
                        help="评测结果 JSON 报告输出目录（默认 evals/reports）")
    parser.add_argument("--resume", action="store_true",
                        help="断点续跑：跳过进度文件里已完成的任务")
    parser.add_argument("--timeout", type=float, default=None,
                        help="每个任务超时秒数（默认无限制；建议真实跑设 300~600）")
    parser.add_argument("--generated", action="store_true",
                        help="追加运行 reduce_pipeline 降维出的任务（默认只跑手写任务）")
    parser.add_argument("--generated-only", action="store_true",
                        help="只跑降维任务集（与纯模型基线同一批任务时用）")
    parser.add_argument("--no-safety-auto-confirm", action="store_true",
                        help="关闭沙盒内的 DANGEROUS 自动确认（用于复现安全层拦截）")
    parser.add_argument("--allow-network", action="store_true",
                        help="允许 agent 访问外网（默认断网；断网前的历史报告不可比）")
    args = parser.parse_args()

    if args.generated_only:
        # 只跑 integrity：手写任务没有对应的纯模型基线，混进来就无法配对比较
        ids = [t.id for t in load_generated_tasks()]
        if args.task:
            # 保留 --task 的筛选语义：否则指定 5 个 id 也会跑满全部 58 个
            wanted = set(args.task)
            ids = [i for i in ids if i in wanted]
            if not ids:
                parser.error(f"--task 指定的 id 不在生成任务集里: {sorted(wanted)}")
        args.task = ids
        args.generated = True

    runner = _demo_runner if args.demo else make_real_runner()

    # 评测沙盒里没有真人确认 DANGEROUS 命令，默认拒绝会让 agent 反复换写法
    # 直至超时 —— 那是评测环境的人工产物，不是 agent 的能力差距。
    # 只影响 needs_confirm 那一档；BLOCKED 仍在 _check_command_safety() 里阻断。
    # 必须在 spawn 子进程之前设置，task_worker 靠继承拿到它。
    if not args.no_safety_auto_confirm:
        os.environ["OPENCLAW_SAFETY_AUTO_CONFIRM"] = "1"
    else:
        os.environ.pop("OPENCLAW_SAFETY_AUTO_CONFIRM", None)

    # ---- 断网（默认开）----
    # 实测 22/58 道题访问过外网，其中 curl 到的就是**本题的 GitHub PR 补丁**。
    # 这类「通过」测的不是代码能力，是抄答案的能力，而且 one-shot 基线没有
    # 工具、抄不了 —— 不对称会直接抬高 agent 的分数。
    # 默认断网；要复现历史数字必须显式 --allow-network，且报告里会写成
    # settings["network"]="on"，对比时一眼能看出两臂不同口径。
    # 显式写 "0" 而不是删掉变量：_spawn 用 setdefault(...,"1") 兜底非 CLI 入口，
    # 删掉变量会让 --allow-network 被兜底逻辑反过来覆盖成断网。
    os.environ[offline.ENV_VAR] = "0" if args.allow_network else "1"
    print(f"[net] 外网访问: {'允许（--allow-network）' if args.allow_network else '已断开'}")

    # 一次 CLI 运行 = 一个 run_id。报告、进度行、轨迹目录共用它。
    run_id = new_run_id()
    print(f"[run] run_id={run_id}  轨迹目录: {trace_dir_for(run_id)}")

    progress_path = Path(args.report_dir) / "progress.jsonl"
    reports = run_all(
        runner, task_ids=args.task,
        timeout_s=args.timeout,
        progress_path=progress_path,
        resume=args.resume,
        include_generated=args.generated,
        run_id=run_id,
    )
    if args.resume:
        # run_all 的 resume 只跳过、不回填；不合并的话报告分母会少掉已完成的
        expected = _select_tasks(args.task, include_generated=args.generated)
        done = load_progress_reports(progress_path, [t.id for t in expected])
        if done:
            have = {r.task_id for r in reports}
            reports = [r for r in done if r.task_id not in have] + reports
            order = {t.id: i for i, t in enumerate(expected)}
            reports.sort(key=lambda r: order.get(r.task_id, 10 ** 6))
    summary = summarize(reports, group_by=args.group_by)
    summary["settings"] = eval_settings()

    print("=" * 62)
    for r in reports:
        status = "PASS" if r.passed else "FAIL"
        print(f"[{status}] {r.task_id:<24} outcome={r.outcome:<10} "
              f"steps={r.steps:>2} tool_errs={r.tool_errors} "
              f"loop={r.loop_detected}")
        if not r.passed:
            print(f"         └ {r.grader_reason}")
    print("=" * 62)
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    # 结果落盘：留存结构化报告，供事后分析 / 多轮对比
    mode = "demo" if args.demo else "real"
    report_path = write_report(
        reports, summary, Path(args.report_dir),
        mode=mode, group_by=args.group_by, run_id=run_id,
    )
    print(f"\n已写评测报告: {report_path}")


if __name__ == "__main__":
    main()
