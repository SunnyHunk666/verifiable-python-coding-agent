"""批量本地跑，对照「改前基线 vs 改后」的同类错误次数。

用途：验证 read 报错文案的改动有没有让 agent 少走弯路。
这不是严格 A/B —— 基线来自 worker_logs 里的历史运行（环境/时间都不同），
所以这里只给方向性信号，不足以当因果结论。真正的因果要靠多次重复。

对照组设计（关键）：
    A 组 = Unix 路径幻觉（/tmp/xxx）   → 文案加 hint 后应下降
    B 组 = URL 传给 read               → hint 不阻止调用，应基本不变

    只有「A 降、B 不降」才能说明是文案在起作用；
    如果两组都降，多半是随机波动（agent 每次跑的路径本来就不同）。

用法：
    python evals/local_run/batch.py --group A
    python evals/local_run/batch.py --group B
    python evals/local_run/batch.py --all
    python evals/local_run/batch.py --all --repeat 3
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_EVALS_DIR = _HERE.parent
_PROJECT_ROOT = _EVALS_DIR.parent

for _p in (str(_PROJECT_ROOT), str(_EVALS_DIR), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from run import run_local  # noqa: E402
from _scan_leak import scan_trace  # noqa: E402

_WORKER_LOGS = _EVALS_DIR / "reports" / "worker_logs"
_RESULT = _HERE / "batch_results.json"

# 分组依据来自对 worker_logs 的全量扫描（见 README「历史证据」一节）
GROUPS = {
    "A": [  # Unix 路径幻觉 —— 改动直接针对这一类
        "pytest-dev__pytest-5221",
        "pytest-dev__pytest-5254",
    ],
    "B": [  # URL 误用 —— 对照组：hint 给了但不阻止调用
        "pytest-dev__pytest-6186",
        "pytest-dev__pytest-6214",
        "pytest-dev__pytest-6368",
        "pytest-dev__pytest-9646",
    ],
}


def _baseline_from_log(task_id: str) -> dict:
    """从 worker_logs 里数基线错误次数。

    只数「File not found」，并按路径形态分成 unix / url 两类 ——
    这正是分组依据，也是改动针对的目标。
    """
    f = _WORKER_LOGS / f"{task_id}.log"
    if not f.exists():
        return {"unix": None, "url": None, "total": None, "note": "无基线日志"}

    txt = f.read_text(encoding="utf-8", errors="replace")
    paths = re.findall(r"File not found: (\S+)", txt)
    unix = sum(1 for p in paths if p.startswith("/"))
    url = sum(1 for p in paths if p.startswith(("http://", "https://")))
    return {
        "unix": unix,
        "url": url,
        "total": len(paths),
        "note": "",
    }


def _current_from_run(task_id: str, out: Path | None = None) -> dict:
    """从最近一次本地跑的结果里数同一类错误。

    `out` 可指定运行目录（默认 runs/<task_id>）—— 传 __rN 快照就能
    对历史运行重算口径，不必重跑。**这个参数是为了能验证计数逻辑本身。**

    ⚠️ 2026-09-14 改口径：原来把「所有以 / 开头的 File not found」都算作
    Unix 路径幻觉（`unix`），**这个口径是错的**。实测 5254 改前基线：

        bash: curl -s .../fixtures.py -o /tmp/fixtures.py && grep -n ... /tmp/fixtures.py
        → ✅ 成功。全程在 bash 层，Git Bash 认识 /tmp，这是【正当的解法路径】。

    而 9646 那种才是真错：

        bash: pip download -d /tmp/pt     ✅
        read: {"path": "/tmp/pt/x/nodes.py"}  ❌ File not found  ← 跨工具，两个 /tmp

    两者混在一个计数器里 → 「18 → 0」这个数字**既包含正当用法也包含真错误**，
    无法归因。所以这里按【调用工具】拆开：

        unix_bash : bash 里用 /tmp 后报的错（多为真错，但可能是正当用法失败）
        unix_read : read/write/edit 等工具碰 /tmp（**真错**：跨工具不一致）

    判据不是「路径长什么样」，而是「**哪个工具在解释这个路径**」。
    """
    if out is None:
        out = _HERE / "runs" / task_id
    metrics_f = out / "metrics.json"
    trace_f = out / "trace.jsonl"
    if not trace_f.exists():
        return {"unix": None, "url": None, "total": None, "note": "未跑"}

    unix = url = total = 0
    unix_bash = unix_x = 0          # x = 跨工具（read/write/edit/ls/find/grep）
    tmp_touch = 0                   # 所有接触 /tmp 的调用（含成功的），用于看行为倾向
    net_fail = 0                    # 网络超时 —— 环境问题，不是 agent 犯错

    _NET_RX = re.compile(r"timed out|ConnectTimeout|operation timed out|"
                         r"connection|Temporary failure in name resolution", re.I)
    _TMP_RX = re.compile(r"/tmp[/\s\"']")

    for line in trace_f.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        step = json.loads(line)
        for call in step.get("tool_calls", []):
            name = call.get("name", "?")
            args = call.get("arguments") or ""
            preview = call.get("result_preview", "") or ""

            # 接触 /tmp 的调用都记一笔 —— 不管成没成。
            # 只看"失败的"会漏掉「bash 里成功 → read 里失败」这种成对行为。
            if _TMP_RX.search(args):
                tmp_touch += 1

            if not call.get("is_error"):
                continue

            # 网络错误单独计：这是环境不可靠，不能算进 agent 的错误率
            if _NET_RX.search(preview):
                net_fail += 1
                continue

            m = re.search(r"File not found: (\S+)", preview)
            if not m:
                continue
            total += 1
            p = m.group(1)
            if p.startswith(("http://", "https://")):
                url += 1
            elif p.startswith("/"):
                unix += 1
                # 按工具归属拆分 —— bash 层和 Python 层是两套路径解释
                if name == "bash":
                    unix_bash += 1
                else:
                    unix_x += 1

    row = {"unix": unix, "url": url, "total": total, "note": "",
           "unix_bash": unix_bash, "unix_cross": unix_x,
           "tmp_touch": tmp_touch, "net_fail": net_fail}
    if metrics_f.exists():
        m = json.loads(metrics_f.read_text(encoding="utf-8"))
        row["tool_errors"] = m.get("tool_errors")
        row["repeated"] = m.get("repeated_tool_failures")
        row["outcome"] = m.get("outcome")
        row["tokens_in"] = m.get("tokens_input")
        row["duration_s"] = round(m.get("duration_s", 0))

        # ⚠️ 关键：跑挂掉的任务，错误数必然是 0 —— 那不是「错误消失」，
        # 是「什么都没跑」。必须把它们标成无效，否则会被读成「↓ 降」。
        # 实测 2026-09-13 批量：平台 401，4 个任务零 token 退出，
        # 对照表把它们全渲染成「未降」，差点当结论用。
        if not m.get("tool_calls") and not m.get("tokens_input"):
            row["invalid"] = True
            row["note"] = f"未执行（outcome={m.get('outcome')}，零 token）"
        elif m.get("outcome") == "error":
            row["invalid"] = True
            row["note"] = "执行中报错，数据不完整"

        # ⚠️ 2026-09-14 新增：max_steps 是第三种「数据不可信」。
        # 实测 A 组重跑：5254 三次**全部**撞满 50 步（outcome=max_steps），
        # 对照表却把它们显示成「u0/w0 · ↓ 未出现」——
        # **任务没做完，却被读成「错误消失」**。这正是本文档一开头
        # 警告过的陷阱，只不过换了个入口。
        #
        # 判据：outcome == "max_steps" 说明 agent 是被**强制掐断**的，
        # 它此后的行为（包括"没用过 /tmp"）都不代表它"学会了"，
        # 只代表它**没走到那一步**。这类数据不能进任何"↑↓"比较。
        elif m.get("outcome") == "max_steps":
            row["invalid"] = True
            row["note"] = (f"撞满步数上限（{m.get('steps')} 步）任务未完成 —— "
                           f"错误数不具可比性")

        # ⚠️ 越界检查（防答案泄漏）—— 实测 5254 r2 用 `ls ../../` 摸到
        # _pre_prompt_fix_archive/ 抄了改前的答案，该次数据实际不可信。
        # 这类运行**看起来完全正常**（有 token、有 outcome），
        # 只有扫 trace 才发现，所以必须在这里拦，不能靠肉眼。
        leaks = scan_trace(trace_f)
        if leaks:
            row["invalid"] = True
            row["leaked"] = len(leaks)
            detail = "; ".join(f"{n}:{a[:60]}" for n, a in leaks[:2])
            row["note"] = f"越界读到沙盒外（{len(leaks)} 次）: {detail}"

    return row


def _snapshot_run(task_id: str, idx: int) -> None:
    """把本次运行目录另存为 <task_id>__r<idx>，供多次运行互不覆盖。

    ⚠️ 为什么不用 Path.rename()（踩过）：
        Windows 上 run_local 刚写完 metrics.json / trace.jsonl，句柄未必
        立刻释放，rename 会抛 PermissionError [WinError 5]。
        实测 A 组 ×3 时，5221 三次全跑成功、结果却全被丢弃
        —— 因为改名失败被当成「本次运行失败」。

    这里改成 shutil.move + 失败不抛：**改名只是归档，不该影响数据是否被采信**。
    """
    src = _HERE / "runs" / task_id
    dst = _HERE / "runs" / f"{task_id}__r{idx}"
    if not src.exists():
        return
    try:
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        shutil.move(str(src), str(dst))
    except Exception as e:
        # 归档失败就原地留着 —— 下一轮会覆盖它，但至少本次指标已经读进内存了。
        print(f"[警告] 归档 {task_id} 第 {idx} 次失败（数据仍已采集）: "
              f"{type(e).__name__}: {e}")


def run_batch(task_ids: list[str], repeat: int = 1) -> dict:
    results: dict[str, dict] = {}

    for task_id in task_ids:
        base = _baseline_from_log(task_id)
        runs = []

        for i in range(repeat):
            if repeat > 1:
                print(f"\n{'#' * 62}\n# {task_id}  第 {i + 1}/{repeat} 次\n{'#' * 62}")
            # 关键：先跑、先采数，再归档。归档失败绝不能让本次结果被判失败
            # （实测 5221 三次跑成功却因 rename 报错全部丢失）。
            try:
                # fresh_sandbox=True：每次从「初始的有 bug 版本」重铺。
                # 沙盒现在按 task_id 哈希共用同一个目录，
                # 不重铺的话第 2 次会从第 1 次被改过的现场出发。
                run_local(task_id, keep_sandbox=True, fresh_sandbox=True)
                cur = _current_from_run(task_id)
            except Exception as e:
                print(f"[错误] {task_id} 第 {i + 1} 次失败: {type(e).__name__}: {e}")
                cur = {"unix": None, "url": None, "total": None,
                       "note": f"{type(e).__name__}: {e}", "invalid": True}
            else:
                if repeat > 1:
                    _snapshot_run(task_id, i + 1)
            runs.append(cur)

        results[task_id] = {"baseline": base, "runs": runs}

    _print_table(results)
    _RESULT.write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n明细已写入: {_RESULT}")
    return results


def _print_table(results: dict) -> None:
    W = 78
    print()
    print("=" * W)
    print(" 对照表：基线（历史 worker_logs） vs 改后（本地跑）")
    print("=" * W)
    print(f"{'task':26} {'组':2} {'基线 u/u':>9} {'改后 u/u':>9} "
          f"{'跨工具':>7} {'触/tmp':>7} {'变化':>10}")
    print("-" * W)

    def _grp(tid: str) -> str:
        for g, ids in GROUPS.items():
            if tid in ids:
                return g
        return "?"

    for tid, d in results.items():
        b, runs = d["baseline"], d["runs"]
        b_c = f"{b.get('unix')}/{b.get('url')}"

        # 无效运行（没跑起来 / 中途报错 / 撞满步数）单独标出，绝不参与比较 ——
        # 否则「0 次错误」会被读成「↓ 降」，凭空造出一个不存在的结论。
        valid = [r for r in runs if r.get("unix") is not None and not r.get("invalid")]
        if not valid:
            why = ""
            for r in runs:
                if r.get("note"):
                    why = r["note"]
                    break
            why = why or "未跑"
            print(f"{tid:26} {_grp(tid):2} {b_c:>9} {'—':>9} {'—':>7} {'—':>7} "
                  f"{'无效: ' + why[:20]}")
            continue

        nu = [r["unix"] for r in valid]
        ru = [r["url"] for r in valid]
        # 跨工具那部分单独看 —— 这才是"真错"（bash 写的文件 read 读不到）
        xg = [r.get("unix_cross", 0) for r in valid]
        tp = [r.get("tmp_touch", 0) for r in valid]
        n_runs = len(valid)

        if n_runs == 1:
            # n=1：单点对比，只能说「这次是几次」
            n_c = f"{nu[0]}"
            r_c = f"{ru[0]}"
            x_c = f"{xg[0]}"
            t_c = f"{tp[0]}"
        else:
            # n>1：给出每次的原始值 + 平均，波动大就不该下结论
            n_c = f"{sum(nu) / n_runs:.1f}均"
            r_c = f"{sum(ru) / n_runs:.1f}均"
            x_c = f"{sum(xg) / n_runs:.1f}均"
            t_c = f"{sum(tp) / n_runs:.1f}均"

        # 「变化」只看【跨工具】那一档 —— bash 层碰 /tmp 往往是正当用法
        # （实测 5254 改前就是靠 `curl -o /tmp/fixtures.py` 拿参考实现做对的）。
        if b.get("unix") and n_runs > 1 and max(xg) == 0:
            chg = "↓ 未出现"
        elif sum(xg) == 0 and sum(nu) == 0:
            chg = "— 无"
        elif b.get("unix") and sum(nu) < b["unix"]:
            chg = "↓ 降"
        elif b.get("unix") and sum(nu) >= b["unix"]:
            chg = "→ 未降"
        elif sum(ru) or sum(nu):
            chg = "新出现"
        else:
            chg = "—"
        print(f"{tid:26} {_grp(tid):2} {b_c:>9} {n_c + '/' + r_c:>9} "
              f"{x_c:>7} {t_c:>7} {chg:>10}")

    print("-" * W)
    print("u/u  = Unix 路径错误 / URL 误用（File not found 总数）")
    print("跨工具 = 其中由 read/write/edit 等 Python 工具触发的 —— **这才是真错**")
    print("         （bash 层碰 /tmp 常常是正当用法：下载参考实现就是靠它）")
    print("触/tmp = 参数里出现 /tmp 的调用数（含成功的）—— 看行为倾向，不看对错")

    # 逐次明细：波动大的时候，平均值会骗人，所以原始值必须可见
    multi = {t: d for t, d in results.items()
             if len([r for r in d["runs"]
                     if r.get("unix") is not None and not r.get("invalid")]) > 1}
    if multi:
        print()
        print("逐次明细（平均值会掩盖波动，看原始值）:")
        for tid, d in multi.items():
            valid = [r for r in d["runs"] if r.get("unix") is not None and not r.get("invalid")]
            seq = " ".join(f"u{r['unix']}/w{r['url']}" for r in valid)
            outs = " ".join(str(r.get("outcome", "?"))[:9] for r in valid)
            print(f"  {tid:30} {seq}")
            print(f"  {'':30} outcome: {outs}")

    # 被排除的运行也要露出来 —— 否则「3 次里只有 0 次有效」会被静默吞掉，
    # 看起来像"3 次都干净"。实测 5254 三次全 max_steps，正是这样被吞的。
    dropped: list[tuple[str, str]] = []
    for tid, d in results.items():
        for i, r in enumerate(d["runs"], 1):
            if r.get("unix") is not None and r.get("invalid"):
                dropped.append((f"{tid} r{i}", r.get("note", "")))
    if dropped:
        print()
        print(f"被排除的运行（{len(dropped)} 次，不进任何比较）:")
        for who, why in dropped:
            print(f"  {who:38} {why[:60]}")

    n_valid = sum(
        1 for d in results.values()
        if any(r.get("unix") is not None and not r.get("invalid") for r in d["runs"])
    )
    n_all = len(results)
    max_runs = max(
        (len([r for r in d["runs"]
              if r.get("unix") is not None and not r.get("invalid")])
         for d in results.values()), default=0
    )
    print()
    if n_valid < n_all:
        print(f"⚠️ 只有 {n_valid}/{n_all} 个任务是有效运行 —— "
              f"其余因平台/网络故障未跑完，数据不可用。")
    if max_runs <= 1:
        print("⚠️ 每组每任务 n=1，只给方向性信号，不足以当因果结论。")
        print("   要用 --repeat N 拿到分布；单点对比测不出效果。")
    else:
        print(f"⚠️ 每任务重复 {max_runs} 次。样本仍小，且**基线来自历史运行**"
              f"（环境/时间不同），不是严格同期对照。")
        print("   要证明因果，需「改前 ×N」与「改后 ×N」同期各跑一轮。")
    print("=" * W)


def main() -> int:
    ap = argparse.ArgumentParser(description="批量本地跑 + 基线对照")
    ap.add_argument("--group", choices=list(GROUPS), help="只跑某一组")
    ap.add_argument("--all", action="store_true", help="跑全部（A+B）")
    ap.add_argument("--repeat", type=int, default=1, help="每个任务跑几次（默认 1）")
    args = ap.parse_args()

    if args.all:
        ids = GROUPS["A"] + GROUPS["B"]
    elif args.group:
        ids = GROUPS[args.group]
    else:
        ap.print_help()
        return 1

    print(f"计划跑 {len(ids)} 个任务 × {args.repeat} 次")
    run_batch(ids, repeat=args.repeat)
    return 0


if __name__ == "__main__":
    sys.exit(main())
