"""硬超时必须**醒着和睡着都算数**。

## 这组测试防的是 2026-10-31 那次真实事故

夜里 01:03 机器进入休眠，两个分片停在那里。第二天上午 11:58 去看，
**父进程和子进程都还活着，progress.jsonl 一行没多**：1500 秒的
`--timeout` 一次都没触发。原因是原先用 `proc.wait(timeout=...)`，
Windows 的等待计时跟着进程一起被挂起 —— 墙钟走了 11 小时，
计时器认为才过了几分钟。

所以改成用 `time.time()` 的绝对 deadline 轮询：墙钟在休眠期间照走，
醒来第一轮就能判定「早该杀了」。

这里锁住三件事：
  ① 子进程先结束 → 不误报超时
  ② 墙钟越过 deadline → 立刻返回 True，而不是继续等
  ③ 真子进程睡 30 秒、超时设 1 秒 → 真能按时返回（端到端一次）
"""

from __future__ import annotations

import json
import subprocess
import sys
import time

import run_eval


class _FakeProc:
    """poll() 前 N 次返回 None（还在跑），之后返回 0（退出）。"""

    def __init__(self, exit_after: int | None = None) -> None:
        self.polls = 0
        self.exit_after = exit_after

    def poll(self):
        self.polls += 1
        if self.exit_after is not None and self.polls > self.exit_after:
            return 0
        return None


class _FakeClock:
    """每次 sleep 都跳一大步 —— 模拟「睡了一觉，墙钟已经走远」。"""

    def __init__(self, step: float = 10.0) -> None:
        self.now = 0.0
        self.step = step
        self.sleeps = 0

    def time(self) -> float:
        return self.now

    def sleep(self, _seconds: float) -> None:
        self.now += self.step
        self.sleeps += 1


def test_process_that_exits_first_is_not_a_timeout(monkeypatch):
    clock = _FakeClock(step=0.1)
    monkeypatch.setattr(run_eval, "time", clock)

    assert run_eval._wait_with_deadline(_FakeProc(exit_after=2), timeout_s=5) is False


def test_deadline_is_judged_by_wall_clock_not_by_waiting(monkeypatch):
    """一轮 poll 之后墙钟已经越过 deadline —— 必须当场返回 True。

    这正是休眠场景：进程没动，时间过去了。按「等满 timeout 秒」的写法，
    这里会一直转到进程自己退出为止。
    """
    clock = _FakeClock(step=10.0)
    monkeypatch.setattr(run_eval, "time", clock)

    result = run_eval._wait_with_deadline(_FakeProc(exit_after=None), timeout_s=5)

    assert result is True
    assert clock.sleeps == 1          # 没有空转到天荒地老


class _Task:
    id = "demo__task-1"

    def to_meta(self) -> dict:
        return {"id": self.id}


def test_timeout_branch_still_preserves_worker_log(monkeypatch, tmp_path):
    """超时分支原先直接 return，跳过了日志留存 —— 现场留下的是旧日志。

    这会让排查朝完全错误的方向走：看到的是上一次（甚至另一道题）的输出，
    而真正卡住的那一刻什么也没留下。
    """
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(run_eval, "_PROJECT_ROOT", root)
    monkeypatch.setattr(run_eval, "trace_dir_for", lambda _rid: tmp_path / "traces")
    monkeypatch.setattr(run_eval, "_wait_with_deadline", lambda *a, **k: True)

    killed = {}

    class _Proc:
        returncode = None

        def kill(self) -> None:
            killed["kill"] = True

        def wait(self, timeout=None) -> int:
            return -9

    def _fake_popen(_cmd, **kwargs):
        kwargs["stdout"].write("worker: 卡在 pytest 收集阶段\n".encode("utf-8"))
        kwargs["stdout"].flush()
        return _Proc()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)

    report = run_eval._run_task_in_subprocess(
        _Task(), tmp_path / "sandbox", None, 5.0, time.monotonic())

    assert report.outcome == "timeout"
    assert killed.get("kill") is True
    log = root / "evals/reports/worker_logs" / f"{_Task.id}.log"
    assert log.exists()
    assert "卡在 pytest 收集阶段" in log.read_text(encoding="utf-8")


def test_timeout_report_backfills_metrics_from_partial_trace(monkeypatch, tmp_path):
    """超时报告不能把「跑了 98 轮」显示成 0 步 0 调用。

    轨迹是增量刷盘的，子进程被杀之后仍然可读；能数出来的指标必须回填，
    否则汇总把「被超时打断」和「agent 一步没动」混为一谈。
    """
    root = tmp_path / "proj"
    root.mkdir()
    traces = tmp_path / "traces"
    traces.mkdir()
    monkeypatch.setattr(run_eval, "_PROJECT_ROOT", root)
    monkeypatch.setattr(run_eval, "trace_dir_for", lambda _rid: traces)
    monkeypatch.setattr(run_eval, "_wait_with_deadline", lambda *a, **k: True)

    steps = [
        {"seq": 1, "tokens": {"input": 100, "output": 10},
         "tool_calls": [{"name": "bash", "is_error": False, "exists": True}]},
        {"seq": 2, "tokens": {"input": 200, "output": 20},
         "tool_calls": [
             {"name": "bash", "is_error": True, "exists": True},
             {"name": "nope", "is_error": True, "exists": False},
         ]},
    ]
    trace_path = traces / f"{_Task.id}.trace.jsonl"
    trace_path.write_text(
        "\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")

    class _Proc:
        returncode = None

        def kill(self) -> None:
            pass

        def wait(self, timeout=None) -> int:
            return -9

    monkeypatch.setattr(
        subprocess, "Popen",
        lambda _cmd, **kwargs: (kwargs["stdout"].write(b"x"), _Proc())[1])

    report = run_eval._run_task_in_subprocess(
        _Task(), tmp_path / "sandbox", None, 5.0, time.monotonic())

    assert report.outcome == "timeout"
    assert report.llm_calls == 2
    assert report.tool_calls == 3
    assert report.tool_errors == 2
    assert report.tool_errors_by_name == {"bash": 1, "nope": 1}
    assert report.hallucinated_tools == 1
    assert report.tokens_input == 300
    assert report.tokens_output == 30
    assert report.meta["metrics_partial"] is True
    assert len(report.trace) == 2


def test_partial_trace_recovers_measurement_fields():
    """超时题的闸门/绿信号/提交结论也要从轨迹还原。

    账本随子进程一起没了，但这几项在已刷盘的轨迹里：闸门看返回文本，
    run_tests 看 metadata，git_commit 看 metadata。不还原的话，超时题
    永远显示 0 —— 和「确实没发生」混读。
    """
    class _T:
        id = "t"

        def to_meta(self):
            return {}

    trace = [{"tool_calls": [
        {"name": "goal_complete", "result_preview": "你还不能收工：你改动过文件…"},
        {"name": "run_tests", "test_ok": True, "verify_scope": "full"},
        {"name": "git_commit", "committed": True, "committed_while_red": True},
    ]}]
    r = run_eval._report_from_partial_trace(_T(), trace, 1.0, "timeout")
    assert r.verify_gate_rejections == 1
    assert r.green_scope == "full"
    assert r.git_commits == 1
    assert r.committed_while_red == 1


def test_real_child_is_cut_off_on_time():
    """端到端：真子进程睡 30 秒，超时 1 秒 —— 必须在 1~5 秒内返回。"""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        start = time.monotonic()
        timed_out = run_eval._wait_with_deadline(proc, timeout_s=1.0)
        elapsed = time.monotonic() - start
    finally:
        proc.kill()
        proc.wait(timeout=10)

    assert timed_out is True
    assert elapsed < 5
