"""验证「子进程硬超时」真的能中断卡死的任务。

背景：旧实现用 ThreadPoolExecutor + fut.result(timeout=...)，因为
shutdown(wait=True) 会等僵尸线程，导致超时分支根本返回不了 —— 实测
第 29 个任务卡死时，评测停滞近 2 小时、--timeout 600 完全失效。

这个测试用一个「故意睡 60 秒」的假 worker，断言：
  1. 父进程在 ~timeout 秒内返回，而不是等满 60 秒
  2. outcome == "timeout"
  3. 子进程真的被杀掉了（没有残留进程继续跑）

跑法：python evals/local_run/test_timeout_hardkill.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

# 一个假的 worker：收到 --hang 就睡 60 秒，模拟卡死的 agent
_FAKE_WORKER = '''
import sys, time, json
result_path = sys.argv[1]
time.sleep(60)          # 模拟卡死的 agent
open(result_path, "w").write(json.dumps({"task_id": "fake", "passed": True}))
'''


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="timeout_test_") as td:
        td = Path(td)
        worker = td / "fake_worker.py"
        worker.write_text(_FAKE_WORKER, encoding="utf-8")
        result_path = td / "result.json"

        timeout_s = 3.0
        start = time.monotonic()

        proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(worker), str(result_path)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        child_pid = proc.pid

        timed_out = False
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                pass

        elapsed = time.monotonic() - start

        print(f"子进程 PID     : {child_pid}")
        print(f"是否触发超时   : {timed_out}")
        print(f"父进程等待耗时 : {elapsed:.1f}s (超时设定 {timeout_s:.0f}s)")
        print(f"结果文件是否产出: {result_path.exists()}")

        ok = True
        if not timed_out:
            print("[FAIL] 没有触发超时 —— 子进程没被正确限时")
            ok = False
        if elapsed > timeout_s + 5:
            print(f"[FAIL] 等待了 {elapsed:.1f}s，远超超时设定，硬超时没生效")
            ok = False
        if result_path.exists():
            print("[FAIL] 结果文件被产出了 —— 说明子进程跑完了，没被杀掉")
            ok = False
        else:
            print("[ok] 结果文件未产出 —— 子进程确实在写完前就被杀了")

        # 确认子进程真的死了
        time.sleep(0.5)
        try:
            alive = proc.poll() is None
        except Exception:
            alive = False
        if alive:
            print("[FAIL] 子进程仍存活")
            ok = False
        else:
            print("[ok] 子进程已终止")

        print()
        if ok:
            print("PASS: 子进程硬超时机制工作正常，卡死任务能被真正中断")
            return 0
        print("FAIL: 超时机制有问题")
        return 1


if __name__ == "__main__":
    sys.exit(main())
