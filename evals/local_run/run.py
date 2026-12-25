"""本地跑 agent，拿到全部过程指标 —— 不经过评测 harness。

和 evals/run_eval.py 的区别（为什么要有这个脚本）：
    评测框架为了「超时能强杀」，把每个任务丢进子进程（task_worker.py），
    指标要在子进程里拍平成 JSON、再由父进程还原。这条链路本身有 bug
    （实测 trace 里只留下 12 次工具调用，但 mc.tool_calls 是 25），
    且沙盒随 TemporaryDirectory 一起被删 —— 想事后补判分都没机会。

    本地跑把整条链路压平成一个进程：
      - MetricsCollector 在内存里，读到的就是埋点真正记下的，中间没有序列化
      - 沙盒保留在磁盘上，跑完还能对结果补断言、diff agent 改了什么
      - 不需要子进程 / 增量刷盘 / progress.jsonl

复用了什么：
    run_eval.make_real_runner() —— 它已经处理好 chdir、token 差值统计、
    shared["metrics_collector"] 注入。这里只借它的「怎么跑」，
    「怎么读指标」自己写（框架那份读不全，见上）。

关键差异：make_real_runner 内部调 _run_goal_eval，后者会设置
shared["_goal_iteration"]。而 agent/create_agent.py 的 run_goal 不设置 ——
这就是评测报告里每步都写「第0轮迭代」的原因。这里走的是 runner，所以
iteration 是对的。

用法：
    python evals/local_run/run.py <task_id>
    python evals/local_run/run.py pytest-dev__pytest-5787
    python evals/local_run/run.py --list
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_EVALS_DIR = _HERE.parent
_PROJECT_ROOT = _EVALS_DIR.parent

for _p in (str(_PROJECT_ROOT), str(_EVALS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_LOCAL_ROOT = _HERE / "runs"

# ---- 沙盒放哪（2026-09-13 修复越界泄漏）------------------------------------
#
# 原来沙盒在 runs/<task_id>/sandbox/，agent 用 `ls ../../` 往上两层就是 runs/，
# 那里躺着**所有历史运行**（含 _pre_prompt_fix_archive/ 里改前的答案文件）。
# 实测 5254 第 2 次跑时真的读到了并复制进自己的沙盒 —— 该次数据作废。
#
# 根因：工具（read/bash）的 cwd **只给相对路径一个起点，不做越界拦截**
# （见 tools/builtins/read.py:83 —— 只有拼接和 resolve，没有边界检查）。
# 所以「沙盒」只是「一份独立工作副本」，不是安全边界。
#
# ⚠️ 两次修得不彻底（都踩过，记下来免得再犯）：
#   1. 挪到 evals/local_run/_sandboxes/<task>/ —— 只挪一层，
#      `../../runs/_pre_prompt_fix_archive` 依然可达。
#   2. 挪到项目根 _eval_sandboxes/ —— 依然可达，
#      因为 agent 能一直 `../../../..` 爬到盘符根，**挪深度改变不了可达性**。
#
# **结论：靠挪位置无法根治。** 真正要破坏的是「泄漏成立的三个条件」：
#     a) 沙盒**近邻**目录名可识别（r1/r2/r3 这种一眼看出是历史运行）
#     b) 内容一眼是答案
#     c) agent 恰好往那边看
# 本目录能破坏 (a)：近邻是随机 hex 名，看不出和本任务的关系。
# (b) 由「归档目录改名」进一步削弱（见 _ARCHIVE_ROOT）。
# (c) 只能靠 prompt + 方案 3 的检测兜底。
#
# ⚠️ 这仍是**抬高门槛，不是硬隔离** —— 知道绝对路径就还能读。
#    硬隔离要改工具行为（加越界检查），超出「只修阻塞评测的」范围，未做。
_SANDBOX_ROOT = _PROJECT_ROOT / "_eval_sandboxes"


# 降维任务里被安全层判为 DANGEROUS 而拦截的命令（如 `python -c`），
# is_error=True 会把 tool_error_rate 抬高一截。这里单独统计，
# 让「真·工具错误」和「被策略挡下的调用」能分开看。
_SAFETY_MARKERS = ("[Safety]", "[CONFIRM]")


def _find_task(task_id: str):
    """按 id 找任务（含自动降维的生成任务）。"""
    from tasks import TASKS
    from tasks_swe import SWE_TASKS
    from generated_loader import load_generated_tasks

    for t in list(TASKS) + list(SWE_TASKS) + load_generated_tasks():
        if t.id == task_id:
            return t
    return None


def _list_tasks() -> None:
    from generated_loader import load_generated_tasks

    tasks = load_generated_tasks()
    print(f"共 {len(tasks)} 个生成任务（evals/generated/tasks/）\n")
    for t in tasks:
        print(f"  {t.id}")


def _sandbox_dir(task_id: str) -> Path:
    """沙盒路径 —— 在 runs/ 树**之外**，且目录名不暴露任务身份。

    为什么不用 task_id 当目录名：
        agent 的 cwd 就是沙盒，`ls ../../` 能列出所有兄弟目录。
        若兄弟叫 `pytest-dev__pytest-5254__r1`，**名字本身就告诉它
        「这里有同一道题的历史运行」** —— 实测那次越界就是这么找到答案的。
        改成短哈希后，兄弟目录名字毫无信息，看不出和本任务的关系。
    """
    import hashlib
    tag = hashlib.sha1(task_id.encode("utf-8")).hexdigest()[:10]
    return _SANDBOX_ROOT / tag


def _prepare_sandbox(task, dest: Path, reuse: bool = True) -> None:
    """铺沙盒。

    reuse=True （默认）：已存在就原样复用 —— 不删，跑完的现场要留着补判分。
    reuse=False（batch 多次跑）：**强制重铺**。因为沙盒现在跨次复用了同一个
        路径（_sandboxes/<task_id>），若沿用上一次被 agent 改过的现场，
        第 2 次就不是从「初始的有 bug 版本」出发 —— 三次跑的根本不是同一道题，
        结果没有可比性。这是把沙盒挪出 runs/ 时**必须一起处理**的副作用。
    """
    if dest.exists():
        if reuse:
            print(f"[沙盒] 复用已存在的沙盒: {dest}")
            return
        shutil.rmtree(dest, ignore_errors=True)
        print(f"[沙盒] 已清空旧沙盒（保证从初始状态出发）: {dest}")
    dest.mkdir(parents=True)
    task.setup(dest)
    # 预建 _scratch/ —— agent 的临时工作区（替代 /tmp）。
    # **必须预建**：agent 第一次 `pip download -d _scratch/pt` 时如果目录不存在，
    # pip 虽然会自己建，但 `unzip -d _scratch/x` 之类的不会，
    # 于是它又会退回 /tmp。预建让第一次调用就能成功。
    # 和 paths.py 的 SCRATCH_DIR_NAME 保持一致。
    (dest / "_scratch").mkdir(exist_ok=True)
    print(f"[沙盒] 已铺好: {dest}")


def _count_is_error_from_trace(mc) -> int:
    """从 trace 里数 is_error 的工具调用。

    这是「内存投影」—— 和 mc.tool_errors 是两个独立来源。
    两者不等就说明埋点本身有问题（而不是读取端）。
    """
    return sum(
        1
        for step in mc.trace
        for call in step.get("tool_calls", [])
        if call.get("is_error")
    )


def _count_calls_from_trace(mc) -> int:
    """从 trace 里数工具调用总数 —— 与 mc.tool_calls 对照。"""
    return sum(len(step.get("tool_calls", [])) for step in mc.trace)


def _repeated_failures(mc) -> dict:
    """数「同一个 (tool, args) 反复失败」—— 改报错文案的验证指标。

    为什么需要它（而不是只看 tool_errors）：
        5787 里 read 错了 3 次，其中 2 次是**完全相同的参数**
        （/tmp/r620.py）—— 模型没读懂「文件不存在」，以为是参数不对，
        于是把 limit 从 155 改成 160 又试一遍。这种重复**不是随机失败，
        是报错文案没能让模型收敛到正确判断**。

        所以要区分：
          - tool_errors     总数（含随机失败）
          - repeated_*      重复失败（文案改好应该显著下降）

    口径：按 (tool, **定位参数**) 分组，组内失败次数 ≥2 才算「重复」。
    第 2 次起计入 wasted（浪费掉的调用数）—— 第 1 次是不可避免的探索。

    ⚠️ 为什么不能按整串 arguments 分组（第一版就栽在这）：
        5787 的两次失败是
            read({"limit": 155, "offset": 421, "path": "/tmp/r620.py"})
            read({"limit": 160, "offset": 421, "path": "/tmp/r620.py"})
        limit 从 155 改成 160，整串就不相等了 → 被算成两组 → 指标恒为 0。
        但**模型的意图明明是同一次重试**：它以为参数不对，微调了 limit。
        而真正不变的定位参数 path 恰恰是错的。
        所以 key 取「能定位资源的那个参数」，忽略 limit/offset 这类
        分页/微调参数 —— 它们变了不代表换了个目标。
    """
    # 各工具用于「定位资源」的参数名。没列出的工具退回整串比较。
    _LOCATOR = {
        "read": "path", "write": "path", "edit": "path",
        "ls": "path", "find": "path", "grep": "path",
        "bash": "command", "search": "query",
    }

    def _locator_key(name: str, arguments) -> str:
        try:
            args = json.loads(arguments) if isinstance(arguments, str) else arguments
        except (json.JSONDecodeError, TypeError):
            return str(arguments)
        if not isinstance(args, dict):
            return str(arguments)
        field = _LOCATOR.get(name)
        if field and field in args:
            return f"{field}={args[field]}"
        return json.dumps(args, sort_keys=True, ensure_ascii=False)

    seen: dict[tuple[str, str], int] = {}
    for step in mc.trace:
        for call in step.get("tool_calls", []):
            if not call.get("is_error"):
                continue
            name = call.get("name", "?")
            key = (name, _locator_key(name, call.get("arguments", "")))
            seen[key] = seen.get(key, 0) + 1

    groups = {k: n for k, n in seen.items() if n >= 2}
    wasted = sum(n - 1 for n in groups.values())

    return {
        # 有几个 (tool, 定位参数) 组合重复失败过
        "repeated_failure_groups": len(groups),
        # 其中浪费掉的调用数（每组第 1 次不算浪费）
        "repeated_tool_failures": wasted,
        # 明细，便于定位到底是哪类错误在重复
        "repeated_failure_detail": [
            {"tool": k[0], "args": k[1][:160], "count": n}
            for k, n in sorted(groups.items(), key=lambda kv: -kv[1])
        ],
    }


def _classify_errors(mc) -> dict:
    """把 is_error 拆成「安全层拦截」和「真失败」。

    安全层拦截（exit_code: -2 / [Safety] / [CONFIRM]）在语义上不是 agent
    犯错，是策略挡下的动作。混在一起算会让 tool_error_rate 虚高，
    评审时也说不清这个数到底代表什么。所以这里分开。
    """
    safety = 0
    real = 0
    by_name_safety: dict[str, int] = {}
    by_name_real: dict[str, int] = {}

    for step in mc.trace:
        for call in step.get("tool_calls", []):
            if not call.get("is_error"):
                continue
            preview = call.get("result_preview", "") or ""
            name = call.get("name", "?")
            if any(m in preview for m in _SAFETY_MARKERS):
                safety += 1
                by_name_safety[name] = by_name_safety.get(name, 0) + 1
            else:
                real += 1
                by_name_real[name] = by_name_real.get(name, 0) + 1

    return {
        "safety_blocked": safety,
        "real_failures": real,
        "safety_blocked_by_name": by_name_safety,
        "real_failures_by_name": by_name_real,
    }


def collect_metrics(mc, result: dict, duration_s: float) -> dict:
    """把 MetricsCollector + runner 结果汇总成一份可落盘的指标 dict。

    这里是整个脚本的重点：评测框架那份读取端（task_worker.py:135-145）
    只取了几个标量字段，且经过子进程 JSON 往返。这里直接读内存对象，
    并把 trace 里的投影一并算出来做交叉验证。
    """
    calls = mc.tool_calls
    errors = mc.tool_errors
    halluc = mc.hallucinated_tools

    errors_split = _classify_errors(mc)
    trace_calls = _count_calls_from_trace(mc)
    trace_errors = _count_is_error_from_trace(mc)
    repeated = _repeated_failures(mc)

    loop_pattern = mc.loop_pattern()

    return {
        # ---- 判分（本地跑时可能没有判分器，留 None）----
        "passed": result.get("passed"),
        "grader_reason": result.get("grader_reason", ""),

        # ---- 核心三项：评审要讲的 ----
        "tool_error_rate": errors / calls if calls else 0.0,
        "hallucination_rate": halluc / calls if calls else 0.0,
        "loop_detected": mc.detect_loop(),

        # ---- 原始计数（比率的分母分子，便于口径复核）----
        "tool_calls": calls,
        "tool_errors": errors,
        "tool_errors_by_name": dict(mc.tool_errors_by_name),
        "hallucinated_tools": halluc,

        # ---- 错误归因：把安全拦截从「错误」里摘出来 ----
        "error_breakdown": errors_split,
        # 去掉安全拦截后的「真·工具错误率」——比 tool_error_rate 更能说明
        # agent 本身行不行。安全拦截是策略挡的，不是模型犯的错。
        "real_tool_error_rate": (
            errors_split["real_failures"] / calls if calls else 0.0
        ),

        # ---- 重复失败：改报错文案的验证指标 ----
        # 与 tool_errors 的区别：那边是「错了几次」，这边是「同样的错
        # 重复了几次」。后者才是文案没让模型收敛的证据（见 _repeated_failures）。
        **repeated,

        # ---- 交叉验证：内存标量 vs trace 投影 ----
        # 两者不等 → 埋点有 bug（丢调用/挂错步）；相等 → 埋点没问题，
        # 那评测侧对不上就是子进程/序列化环节的事。
        "trace_tool_calls": trace_calls,
        "trace_tool_errors": trace_errors,
        "trace_steps": len(mc.trace),
        "metrics_consistent": (trace_calls == calls),

        # ---- 效率 / 经济 ----
        "steps": result.get("steps", 0),
        # ⚠️ iterations=0 不代表「没迭代」。_run_goal_eval 的循环是
        #    设 _goal_iteration → flow.run → 命中 max_steps 就 break，
        #    `iterations += 1` 在 break 之后 —— 所以「第一轮就跑满步数上限」
        #    的任务，iterations 会停在 0。实测 5787 就是这样（240s / 50 步 /
        #    26 次工具调用全发生在 iteration 0 里）。判读时看 steps 和
        #    outcome（max_steps），别只看 iterations。
        "iterations": result.get("iterations", 0),
        "outcome": result.get("outcome", ""),
        "duration_s": duration_s,
        "tokens_input": result.get("tokens_input", 0),
        "tokens_output": result.get("tokens_output", 0),

        # ---- 死循环细节 ----
        "loop_pattern": f"{loop_pattern[0]}({loop_pattern[1]})" if loop_pattern else "",
    }


def _print_metrics(m: dict, task_id: str, out_dir: Path) -> None:
    """把指标打到 stdout —— 你要的「拿到各种指标」就是这块。"""
    W = 62
    print()
    print("=" * W)
    print(f" 本地运行指标  {task_id}")
    print("=" * W)

    passed = m["passed"]
    verdict = "—（未判分）" if passed is None else ("✅ 通过" if passed else "❌ 未通过")
    print(f"  判定         : {verdict}")
    if m["grader_reason"]:
        print(f"  判分理由     : {m['grader_reason']}")
    print(f"  outcome      : {m['outcome']}")
    print()

    print("  ── 核心指标 ──")
    print(f"  工具错误率   : {m['tool_error_rate']:.1%}  "
          f"({m['tool_errors']}/{m['tool_calls']})")
    print(f"    ├ 安全拦截 : {m['error_breakdown']['safety_blocked']}")
    print(f"    └ 真失败   : {m['error_breakdown']['real_failures']}"
          f"   → 真实错误率 {m['real_tool_error_rate']:.1%}")
    print(f"  幻觉率       : {m['hallucination_rate']:.1%}  "
          f"({m['hallucinated_tools']}/{m['tool_calls']})")
    print(f"  死循环       : {m['loop_detected']}"
          + (f"  {m['loop_pattern']}" if m["loop_pattern"] else ""))
    print()

    if m["tool_errors_by_name"]:
        print("  ── 错误按工具分布 ──")
        for name, cnt in sorted(m["tool_errors_by_name"].items(),
                                key=lambda kv: -kv[1]):
            print(f"    {name:<20} {cnt}")
        print()

    # 重复失败单独列：它衡量的是「报错有没有让模型收敛」，
    # 和 tool_errors 的「错了几次」是两个问题。
    rep = m.get("repeated_tool_failures", 0)
    if rep:
        print(f"  ── 重复失败（同一工具+同一参数反复失败）: {rep} 次 ──")
        for d in m.get("repeated_failure_detail", []):
            print(f"    {d['tool']} ×{d['count']}  {d['args']}")
        print()

    print("  ── 交叉验证（埋点 vs trace 投影）──")
    ok = m["metrics_consistent"]
    mark = "✅ 一致" if ok else "❌ 不一致 —— 埋点丢了调用"
    print(f"    mc.tool_calls    = {m['tool_calls']}")
    print(f"    trace 投影       = {m['trace_tool_calls']}")
    print(f"    {mark}")
    print(f"    trace 步数       = {m['trace_steps']}  （≈ LLM 轮次数）")
    print()

    print("  ── 效率 / 成本 ──")
    print(f"  步数         : {m['steps']}  （Flow 节点跃迁，≈轮次×2）")
    # iterations=0 且 outcome=max_steps 是「第一轮就撞步数上限」，
    # 不是「没迭代过」—— 别让这个 0 被误读。
    it = m["iterations"]
    it_note = "  ← 首轮即撞步数上限，非「未迭代」" if (it == 0 and m["outcome"] == "max_steps") else ""
    print(f"  迭代         : {it}{it_note}")
    print(f"  耗时         : {m['duration_s']:.0f}s")
    print(f"  Token        : 入 {m['tokens_input']:,} / 出 {m['tokens_output']:,}")
    print()
    print(f"  产物目录     : {out_dir}")
    print("=" * W)


def run_local(task_id: str, keep_sandbox: bool = True,
              fresh_sandbox: bool = False) -> dict:
    """跑一个任务，返回指标 dict（同时落盘）。

    fresh_sandbox: 强制重铺沙盒（batch 多次跑时必须为 True，
        否则第 2 次会从第 1 次改过的现场出发，三次跑的不是同一道题）。
    """
    from run_eval import make_real_runner

    task = _find_task(task_id)
    if task is None:
        raise SystemExit(f"找不到任务: {task_id}（用 --list 看看有哪些）")

    out_dir = _LOCAL_ROOT / task_id
    out_dir.mkdir(parents=True, exist_ok=True)

    # 沙盒在 runs/ 之外 —— 见 _SANDBOX_ROOT 处的说明。
    # 留一份软链接语义的「指针文件」，方便事后找到沙盒（Windows 上建软链接
    # 需要权限，所以写文本文件，不做真链接）。
    sandbox = _sandbox_dir(task_id)
    _prepare_sandbox(task, sandbox, reuse=not fresh_sandbox)
    (out_dir / "sandbox_path.txt").write_text(str(sandbox), encoding="utf-8")

    print(f"\n[运行] {task_id}")
    print(f"[目标] {task.goal[:200]}{'…' if len(task.goal) > 200 else ''}\n")

    runner = make_real_runner()

    start = time.monotonic()
    result = runner(sandbox, task.goal)
    duration = time.monotonic() - start

    mc = result["metrics"]
    metrics = collect_metrics(mc, result, duration)

    # ---- 判分：本地跑允许「暂时没有判分器」，此时 passed 保持 None ----
    # 有 assertions 就顺手判一下，没有就留空 —— 事后再补也行，
    # 因为沙盒还在，grade() 读的是磁盘状态。
    grader = _try_grade(task, sandbox)
    metrics["passed"] = grader[0]
    metrics["grader_reason"] = grader[1]

    # ---- 落盘 ----
    (out_dir / "metrics.json").write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "trace.jsonl").write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in mc.trace),
        encoding="utf-8",
    )
    if result.get("final_text"):
        (out_dir / "final_text.md").write_text(
            result["final_text"], encoding="utf-8"
        )

    _print_metrics(metrics, task_id, out_dir)

    if not keep_sandbox:
        shutil.rmtree(sandbox, ignore_errors=True)
        print(f"[沙盒] 已删除: {sandbox}")

    return metrics


def _try_grade(task, sandbox: Path) -> tuple[bool | None, str]:
    """尝试判分。没有判分器就返回 (None, 原因) —— 不报错。"""
    if not hasattr(task, "grade"):
        return None, "任务无 grade()，未判分（沙盒已保留，可事后补）"
    try:
        return task.grade(sandbox, "")
    except Exception as e:
        return None, f"判分失败（沙盒已保留）: {type(e).__name__}: {e}"


def main() -> int:
    ap = argparse.ArgumentParser(
        description="本地跑 agent 并采集指标（不走评测 harness）"
    )
    ap.add_argument("task_id", nargs="?", help="任务 id，如 pytest-dev__pytest-5787")
    ap.add_argument("--list", action="store_true", help="列出所有生成任务")
    ap.add_argument("--no-sandbox", action="store_true",
                    help="跑完删掉沙盒（默认保留，以便事后补判分）")
    args = ap.parse_args()

    if args.list:
        _list_tasks()
        return 0

    if not args.task_id:
        ap.print_help()
        return 1

    run_local(args.task_id, keep_sandbox=not args.no_sandbox)
    return 0


if __name__ == "__main__":
    sys.exit(main())
