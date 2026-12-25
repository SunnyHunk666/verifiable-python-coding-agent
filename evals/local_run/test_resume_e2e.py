"""真跑一遍：开 checkpoint 跑评测任务 → 中途掐断 → 恢复 → 验证没重复副作用。

前两个测试文件验的是组件，这一个验的是**整条链路在真实 agent 里成立**：
    evals/task_worker.py → make_real_runner._runner → enable_checkpoint
    → Flow on_step → 落盘 → 进程被杀 → 新进程 → 恢复

掐断用「子进程跑到第 N 步就 os._exit(7)」（模拟崩溃 / 超时强杀），
不用 Ctrl-C —— 那是优雅退出，测不出「进程被杀时盘上有什么」。

需要真 API key（走 .env）。挑一条最短的任务，控制成本。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

ok = bad = 0


def check(label, got, want):
    global ok, bad
    if got == want:
        ok += 1
        print(f"  ✅ {label:50} {got}")
    else:
        bad += 1
        print(f"  ❌ {label:50}\n       期望: {want}\n       实际: {got}")


# 子进程：跑真实 runner；kill_at>0 时走到那一步就硬退
CHILD = r'''
import os, sys
sys.path.insert(0, r"{root}")
# run_eval.py 内部把 metrics / tasks 当**顶层模块** import（见 task_worker.py
# 同样的做法），所以 evals/ 自己也要进 path，光有项目根不够。
sys.path.insert(0, os.path.join(r"{root}", "evals"))
os.environ["OPENCLAW_NONINTERACTIVE"] = "1"
os.environ["OPENCLAW_CHECKPOINT"] = "1"
os.environ["OPENCLAW_RESUME_TASK"] = "{resume}"

from pathlib import Path
from tempfile import TemporaryDirectory
from evals.run_eval import make_real_runner
from evals.tasks import TASKS

kill_at = {kill_at}
sandbox = Path(r"{sandbox}")
task = TASKS[{task_idx}]
task.setup(sandbox)

runner = make_real_runner()
runner._task_id = task.id
inner_run = runner

# 包一层：在跑之前把 on_step 换成会自杀的版本
from evals import run_eval as RE
orig_goal_eval = RE._run_goal_eval

def patched(runtime, goal_text, mc):
    if kill_at:
        inner = None
        def on_step(step, action):
            if inner: inner(step, action)     # 先落盘
            if step >= kill_at:
                print(f"[child] 模拟崩溃于第 {{step}} 步", flush=True)
                os._exit(7)
        # enable_checkpoint 在 _run_goal_eval 内部才调；先挂一个，
        # 由它设置完之后我们再包一层
        orig_ec = runtime.enable_checkpoint
        def ec(d, **kwargs):
            orig_ec(d, **kwargs)
            nonlocal inner
            inner = runtime.flow.on_step
            runtime.flow.on_step = on_step
            return runtime
        runtime.enable_checkpoint = ec
    return orig_goal_eval(runtime, goal_text, mc)

RE._run_goal_eval = patched
try:
    result = runner(sandbox, task.goal)
    print(f"[child] 完成 outcome={{result['outcome']}} steps={{result['steps']}}", flush=True)
except SystemExit:
    raise
except Exception as e:
    print(f"[child] 异常: {{type(e).__name__}}: {{e}}", flush=True)
'''


def run_child(sandbox, kill_at, task_idx=1, resume=False, timeout=600):
    import evals.tasks as T
    script = CHILD.format(root=str(ROOT), sandbox=str(sandbox), kill_at=kill_at,
                          task_idx=task_idx, resume="1" if resume else "0")
    return subprocess.run([sys.executable, "-X", "utf8", "-c", script],
                          capture_output=True, text=True, timeout=timeout,
                          cwd=str(ROOT), encoding="utf-8", errors="replace")


def ckpt_dir_for(task_id):
    return (ROOT / "evals/reports/checkpoints" / str(task_id))


from evals.tasks import TASKS  # noqa: E402

TASK_IDX = 1
TASK = TASKS[TASK_IDX]
CK = ckpt_dir_for(TASK.id)
sandbox = Path(tempfile.mkdtemp(prefix="e2e-sbx-"))

try:
    shutil.rmtree(CK, ignore_errors=True)     # 从干净状态开始

    print("=" * 82)
    print(f"  任务：{TASK.goal}")
    print(f"  快照目录：{CK}")
    print("=" * 82)

    print()
    print("=" * 82)
    print("  1. 第一次运行：走到第 4 步硬杀，盘上应该留下快照")
    print("=" * 82)
    p1 = run_child(sandbox, kill_at=4, task_idx=TASK_IDX)
    print((p1.stdout or "")[-700:])
    if p1.stderr and p1.stderr.strip():
        print("[stderr]", p1.stderr.strip()[-300:])

    ck = CK / "checkpoint.json"
    journal = CK / "side_effects.jsonl"
    check("子进程硬退（returncode=7）", p1.returncode, 7)
    check("快照落在沙盒**之外**", ck.exists(), True)

    if not ck.exists():
        print("\n  快照没写出来，恢复测不了 —— 提前结束")
        sys.exit(1)

    snap = json.loads(ck.read_text(encoding="utf-8"))
    print(f"\n  快照 step={snap.get('step')} msgs={snap.get('messages_len')} "
          f"done_calls={len(snap.get('done_tool_calls') or {})}")
    print(f"  counters={snap.get('counters')}")
    check("有 version", snap.get("version"), 1)
    check("步数 > 0", (snap.get("step") or 0) > 0, True)
    check("带计数", "tokens_input" in (snap.get("counters") or {}), True)

    print()
    print("=" * 82)
    print("  2. 副作用日志只记有副作用的工具")
    print("=" * 82)
    if journal.exists():
        recs = [json.loads(l) for l in
                journal.read_text(encoding="utf-8").splitlines() if l.strip()]
        names = sorted({r.get("name") for r in recs if r.get("phase") == "intent"})
        print(f"  记录 {len(recs)} 行，涉及工具: {names}")
        check("日志里没有只读工具",
              any(n in ("read", "grep", "ls", "find") for n in names), False)
    else:
        print("  （本次还没触发写操作 —— 不算失败）")

    print()
    print("=" * 82)
    print("  3. 默认不自动恢复：旧快照不能让本次「白捡」一个结果")
    print("=" * 82)
    p2 = run_child(sandbox, kill_at=0, task_idx=TASK_IDX, resume=False)
    out2 = p2.stdout or ""
    print(out2[-800:])
    check("明确声明「未开启续跑」", "但未开启续跑" in out2, True)

    print()
    print("=" * 82)
    print("  4. 跑完后快照被清掉（不给下次留地雷）")
    print("=" * 82)
    check("checkpoint.json 已清理", ck.exists(), False)
    check("journal 已清理", journal.exists(), False)

    print()
    print("=" * 82)
    print("  5. 关键：工作区被重建后，快照必须**拒绝**恢复")
    print("=" * 82)
    print("  （评测每次 setup() 都会重建沙盒文件。此时快照说「edit 已完成」，")
    print("    但文件是全新的 —— 恢复会让 agent 相信一个不成立的前提。）")
    p3 = run_child(sandbox, kill_at=4, task_idx=TASK_IDX)
    check("又崩了一次", p3.returncode, 7)
    check("快照又留下了", ck.exists(), True)
    snap_mid = json.loads(ck.read_text(encoding="utf-8"))
    check("快照记了工作区指纹", bool(snap_mid.get("workspace")), True)
    print(f"  崩溃时的指纹: {snap_mid.get('workspace')}")

    # 第二次运行前重建沙盒 —— 模拟评测的 setup()
    shutil.rmtree(sandbox, ignore_errors=True)
    sandbox.mkdir(parents=True, exist_ok=True)

    p4 = run_child(sandbox, kill_at=0, task_idx=TASK_IDX, resume=True)
    out4 = p4.stdout or ""
    print(out4[-700:])
    check("识别出工作区不符并拒绝恢复",
          "工作目录与当前不符" in out4, True)
    check("没有错误地打「从快照恢复」", "[Checkpoint] 从快照恢复" not in out4, True)

    print()
    print("=" * 82)
    print("  6. 工作区**未**变动时，显式续跑才真正接上")
    print("=" * 82)
    # 同一个沙盒目录、内容不动 → 指纹一致 → 允许恢复
    p5 = run_child(sandbox, kill_at=4, task_idx=TASK_IDX)
    if p5.returncode == 7 and ck.exists():
        p6 = run_child(sandbox, kill_at=0, task_idx=TASK_IDX, resume=True)
        out6 = p6.stdout or ""
        print(out6[-700:])
        check("这次允许恢复", "[Checkpoint] 从快照恢复" in out6, True)
        skip_n = None
        for seg in out6.split("已跳过 ")[1:]:
            try:
                skip_n = int(seg.split(" ")[0]); break
            except ValueError:
                continue
        print(f"\n  恢复时跳过的调用数 = {skip_n}")
        check("确实跳过了已完成的调用", (skip_n or 0) > 0, True)
    else:
        print(f"  （第二次崩溃没复现：rc={p5.returncode} ck={ck.exists()}）")

finally:
    shutil.rmtree(sandbox, ignore_errors=True)
    shutil.rmtree(CK, ignore_errors=True)

print()
print("=" * 82)
print(f"  结果：{ok} 通过 / {bad} 失败")
print("=" * 82)
sys.exit(1 if bad else 0)
