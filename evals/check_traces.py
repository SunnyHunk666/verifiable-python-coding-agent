"""报告 vs 轨迹的一致性体检 —— 防止 JSONL 再次悄悄少记工具调用。

## 为什么需要它

`evals/reports/traces/<run_id>/*.trace.jsonl` 是排查、回放、终止分类的唯一
证据来源。它由子进程里的落盘线程增量写出，**写错了不会抛任何异常**：

    2026-10-29 实测：40 个可比对任务，报告 tool_calls 与轨迹数一致的 = 0，
    差值常年 2~5 倍（6214 报告 68 / 轨迹 14）。带工具的轮次被永久记成纯文本，
    于是离线统计得出「模型在空转」这种反向结论。

修复在 `task_worker._spawn_trace_writer`（只写已 end_step 的步）。这个脚本
是那道修复的**外部对照**：单元测试只能证明判据对，不能证明真实链路落盘的
就是报告里数的那件事 —— 两者一旦脱钩，所有基于轨迹的结论都要重算。

## 用法

    python evals/check_traces.py evals/reports/agent58/eval_20261026_121714.json
    python evals/check_traces.py <report.json> --traces-dir <dir>

退出码：全部一致 → 0；有不一致 / 轨迹缺失 → 1（方便接进 CI 或批量脚本）。

## 两种「不一致」不是一回事

    trace < 报告   真丢步。要么落盘缺陷复发，要么子进程被强杀且没来得及
                   排空（超时任务的正常现象，报告里 outcome=timeout 时降级为提示）
    trace > 报告   轨迹里多出报告没数到的调用 —— 说明统计口径漏了某类工具，
                   同样是缺陷，方向相反

缺失整条轨迹单独统计：任务可能根本没走到落盘（setup 失败等），
不能和「写少了」混在一起。

超时任务（`outcome=timeout` 且报告 tool_calls=0）单独归为「报告无指标」：
worker 被强杀，结果 JSON 没写出来，报告这一侧是**空**而不是「0 次调用」，
轨迹反而是唯一证据 —— 拿 0 去比会把每次超时都报成落盘缺陷。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


def count_trace(path: Path) -> tuple[int, int, int]:
    """返回 (工具调用数, 步数, 不可解析行数)。

    最后一行可能写到一半就被强杀 —— 那是**预期内**的残缺，
    计进不可解析但不算失败（真实场景里它携带的信息本来也不完整）。
    """
    calls = steps = bad = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            step = json.loads(line)
        except json.JSONDecodeError:
            bad += 1
            continue
        steps += 1
        calls += len(step.get("tool_calls") or [])
    return calls, steps, bad


# 审计断网时用的假环境：network_attempt 的判据和运行时完全同一份代码。
# 不用实时环境变量 —— 审计的是一份**历史报告**，要看的是它当时该不该联网。
_OFFLINE_PROBE = {"OPENCLAW_EVAL_OFFLINE": "1"}


def audit_network(path: Path) -> tuple[int, int]:
    """扫一条轨迹里的出网尝试，返回 (尝试次数, 其中真的放行了的次数)。

    两种来源：
      - `bash` 参数里出现 curl/wget/git fetch/pip install/urllib… → 用
        `tools.execution.offline.network_attempt` 判（与运行时同一份判据）
      - `search` 工具的任何调用 —— 离线时它根本不该出现在工具表里

    判「是否真的出去了」分三档，宁可多报也不漏报：

        明确拒绝   返回值带 `[已断网]`（命令闸口）        → 没出去
        明显不通   连接被拒 / 解析失败 / 代理错误           → 没出去
        其余       **一律按泄漏计** —— 我们证明不了它没拿到数据

    最后一条是刻意的：这条审计存在的理由，就是「配置里写了断网」不等于
    「运行时真的断了」。判不准的时候往坏处报，才不会重演 P10。
    """
    from tools.execution.offline import network_attempt

    attempted = leaked = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            step = json.loads(line)
        except json.JSONDecodeError:
            continue
        for call in step.get("tool_calls") or []:
            name = call.get("name")
            raw = call.get("arguments")
            try:
                args = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except json.JSONDecodeError:
                args = {}
            cmd = args.get("command") if isinstance(args, dict) else None

            if name == "search":
                attempted += 1
                leaked += 1          # 工具还在 = 已经漏了
                continue
            if name != "bash" or not cmd:
                continue
            if not network_attempt(str(cmd), _OFFLINE_PROBE):
                continue
            attempted += 1
            if not _looks_blocked(str(call.get("result_preview") or "")):
                leaked += 1
    return attempted, leaked


# 「没出去」的两种证据。字符串匹配不优雅，但这是审计历史数据 —— 没有别的
# 信号可用，而漏报的代价（把抄来的分数当真）比误报大得多。
_BLOCKED_SIGNS = (
    "已断网",                       # 命令闸口自己写的回执
    "connection refused", "connection reset",
    "could not resolve", "failed to establish",
    "proxyerror", "proxy error", "tunnel connection failed",
    "连接被拒绝", "无法解析", "代理",
)


def _looks_blocked(preview: str) -> bool:
    low = preview.lower()
    return any(sign in low for sign in _BLOCKED_SIGNS)


def main() -> int:
    # 与 run_eval 一致：Windows 控制台默认 GBK，中文列会糊成乱码
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    ap = argparse.ArgumentParser(description="报告与轨迹的工具调用数一致性体检")
    ap.add_argument("report", help="run_eval 写出的 eval_*.json（也可以是合并报告）")
    ap.add_argument("--traces-dir", action="append", default=None,
                    help="轨迹目录（可重复；默认取报告 meta 里的 traces_dir，"
                         "合并报告取 meta.merged_from 各片的 traces_dir）")
    args = ap.parse_args()

    data = json.loads(Path(args.report).read_text(encoding="utf-8"))
    meta = data.get("meta") or {}
    dirs: list[Path] = []
    if args.traces_dir:
        dirs = [Path(d) for d in args.traces_dir]
    elif meta.get("merged_from"):
        # 合并报告横跨多个 run_id —— 每片各有一个轨迹目录
        dirs = [Path(s["traces_dir"]) for s in meta["merged_from"]
                if s.get("traces_dir")]
    elif meta.get("traces_dir"):
        dirs = [Path(meta["traces_dir"])]
    elif meta.get("run_id"):
        dirs = [_PROJECT_ROOT / "evals/reports/traces" / meta["run_id"]]
    else:
        print("报告里没有 traces_dir / run_id / merged_from，请显式给 --traces-dir")
        return 2

    if not any(d.is_dir() for d in dirs):
        print(f"轨迹目录都不存在: {[str(d) for d in dirs]}")
        return 2

    def _find(tid: str, row: dict) -> Path | None:
        # 合并/叠加过的报告里，同一条任务可能有多份同名 trace（原始 run + 重跑 run）。
        # 行里带了 traces_dir 就以它为准 —— 否则会读到另一份，把「读错文件」
        # 误报成「落盘少记」。实测 10371 / 11160 就是这样被误判的。
        own = row.get("traces_dir")
        if own:
            p = Path(own) / f"{tid}.trace.jsonl"
            if p.is_file():
                return p
        for d in dirs:
            p = d / f"{tid}.trace.jsonl"
            if p.is_file():
                return p
        return None

    rows = []
    missing = []
    for t in data.get("tasks") or []:
        tid = t.get("task_id")
        reported = int(t.get("tool_calls") or 0)
        outcome = t.get("outcome") or ""
        path = _find(str(tid), t)
        if path is None:
            missing.append((tid, reported, outcome))
            continue
        calls, steps, bad = count_trace(path)
        net_tried, net_leaked = audit_network(path)
        rows.append({
            "task_id": tid, "reported": reported, "trace": calls,
            "steps": steps, "bad_lines": bad, "outcome": outcome,
            "net_tried": net_tried, "net_leaked": net_leaked,
        })

    # 超时任务没有指标：worker 被强杀，结果 JSON 没写出来，父进程只能记
    # tool_calls=0。这不是「轨迹多记了」，而是**报告这一侧根本没有数据**——
    # 轨迹是唯一证据。把它算成不一致会把每次超时都报成落盘缺陷。
    unmeasured = [r for r in rows if r["outcome"] == "timeout" and r["reported"] == 0]
    measured = [r for r in rows if r not in unmeasured]

    match = [r for r in measured if r["trace"] == r["reported"]]
    under = [r for r in measured if r["trace"] < r["reported"]]
    over = [r for r in measured if r["trace"] > r["reported"]]

    for r in rows:
        if r in unmeasured:
            print(f"[SKIP] {r['task_id']:<28} 报告无指标（超时强杀） "
                  f"轨迹={r['trace']:>3} 步数={r['steps']:>3} 残行={r['bad_lines']}")
            continue
        flag = "OK  " if r["trace"] == r["reported"] else "DIFF"
        print(f"[{flag}] {r['task_id']:<28} 报告={r['reported']:>3} "
              f"轨迹={r['trace']:>3} 步数={r['steps']:>3} "
              f"残行={r['bad_lines']} outcome={r['outcome']}")
    for tid, reported, outcome in missing:
        print(f"[MISS] {tid:<28} 报告={reported:>3} 轨迹缺失 outcome={outcome}")

    print("-" * 70)
    print(f"可比对 {len(measured)} 题：一致 {len(match)} / 少记 {len(under)} / "
          f"多记 {len(over)} / 轨迹缺失 {len(missing)} / "
          f"报告无指标 {len(unmeasured)}")

    # ---- 断网审计 ----
    # 报告里写了 settings["network"]="off" 时，这里必须给出**同一份数据里的**
    # 反证或证实：0 次尝试最好，有尝试但全被拦也合格，只要有一次放行就是漏。
    # 没有这一项，「断网了」就只是配置文件里的一句话。
    net_mode = ((data.get("summary") or {}).get("settings") or {}).get("network")
    tried = sum(r["net_tried"] for r in rows)
    leaked = sum(r["net_leaked"] for r in rows)
    if net_mode == "off":
        print(f"断网审计（报告标称 network=off）：出网尝试 {tried} 次，"
              f"被放行 {leaked} 次")
        if leaked:
            print("  ⚠️ 有调用成功出网 —— 断网没有真正生效：")
            for r in rows:
                if r["net_leaked"]:
                    print(f"    {r['task_id']}: {r['net_leaked']} 次")
    elif tried:
        print(f"网络使用：出网尝试 {tried} 次（报告未标 network=off，"
              f"这些题的通过率含联网因素）")

    # 强杀的任务丢最后半步是设计允许的（落盘线程没机会排空）；
    # 除此之外任何差一都说明修复没有真正生效。
    hard_fail = [r for r in under if r["outcome"] != "timeout"] + over
    if hard_fail:
        print("\n以下任务在非超时情况下与报告不一致 —— 落盘修复可能失效：")
        for r in hard_fail:
            print(f"  {r['task_id']}: 报告 {r['reported']} / 轨迹 {r['trace']}")
        return 1
    if missing:
        print("\n有任务缺少轨迹文件：不能据此下结论（任务可能没走到落盘）。")
        return 1
    if net_mode == "off" and leaked:
        # 断网是「这批分数能不能算数」的前提，比落盘少记更严重：后者只是缺数据，
        # 前者是数据本身被污染了。
        print("\n断网审计未通过：至少有一次调用真的出了网。")
        return 1
    print("\n全部一致。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
