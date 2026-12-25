"""改前 vs 改后：Unix 假设类行为的逐次计数。

为什么单独写这个脚本：
    batch.py 的对照表只数「read 报的 File not found」里 path 以 / 开头的次数，
    口径太窄 —— 它看不见 `find /`（走上限内直接是全盘搜索）和 `-o /tmp/x`
    这类 **bash 里的 Unix 假设**。而本轮 prompt 修复针对的恰恰是后者。

指标口径（都是「出现即计 1 次调用」）：
    find_root : bash 命令里含 `find /`（全盘搜索，实测 30s 超时）
    tmp_path  : bash 命令里出现 /tmp/ 路径
    read_unix : read 的 path 以 / 开头（batch.py 已有的口径）
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_RUNS = _HERE / "runs"

_FIND_ROOT = re.compile(r"find\s+/(?:\s|$)")
_TMP = re.compile(r"/tmp/")


def _bash_cmd(args: str) -> str:
    try:
        d = json.loads(args)
    except (json.JSONDecodeError, TypeError):
        return args or ""
    if isinstance(d, dict):
        return d.get("command", "") or ""
    return ""


def scan(run_dir: Path) -> dict:
    out = {"find_root": 0, "tmp_path": 0, "read_unix": 0, "calls": 0,
           "errors": 0, "outcome": "?"}
    trace = run_dir / "trace.jsonl"
    if not trace.exists():
        out["outcome"] = "缺 trace"
        return out
    for line in trace.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        for c in json.loads(line).get("tool_calls", []):
            out["calls"] += 1
            if c.get("is_error"):
                out["errors"] += 1
            name = c.get("name")
            args = c.get("arguments") or ""
            if name == "bash":
                cmd = _bash_cmd(args)
                if _FIND_ROOT.search(cmd):
                    out["find_root"] += 1
                if _TMP.search(cmd):
                    out["tmp_path"] += 1
            elif name == "read":
                try:
                    p = json.loads(args).get("path", "")
                except (json.JSONDecodeError, TypeError):
                    p = ""
                if isinstance(p, str) and p.startswith("/"):
                    out["read_unix"] += 1
    mf = run_dir / "metrics.json"
    if mf.exists():
        m = json.loads(mf.read_text(encoding="utf-8"))
        out["outcome"] = m.get("outcome", "?")
    return out


def _runs_in(base: Path) -> list[Path]:
    if not base.exists():
        return []
    return sorted(p for p in base.iterdir()
                  if p.is_dir() and (p / "trace.jsonl").exists())


def report(title: str, dirs: list[Path]) -> dict:
    print(f"\n{title}")
    print(f"  {'run':44} {'find /':>7} {'/tmp':>6} {'read /':>7} {'errs':>5}  outcome")
    tot = {"find_root": 0, "tmp_path": 0, "read_unix": 0, "runs": 0}
    for d in dirs:
        r = scan(d)
        print(f"  {d.name:44} {r['find_root']:>7} {r['tmp_path']:>6} "
              f"{r['read_unix']:>7} {r['errors']:>5}  {r['outcome']}")
        for k in ("find_root", "tmp_path", "read_unix"):
            tot[k] += r[k]
        tot["runs"] += 1
    n = max(tot["runs"], 1)
    print(f"  {'-' * 74}")
    print(f"  {'合计 ' + str(tot['runs']) + ' 次':44} {tot['find_root']:>7} "
          f"{tot['tmp_path']:>6} {tot['read_unix']:>7}")
    print(f"  {'每次运行平均':44} {tot['find_root']/n:>7.2f} "
          f"{tot['tmp_path']/n:>6.2f} {tot['read_unix']/n:>7.2f}")
    return tot


def main() -> int:
    pre = _runs_in(_RUNS / "_pre_prompt_fix_archive")
    post = _runs_in(_RUNS)
    post = [d for d in post if d.name.startswith("pytest-dev__pytest-5")
            and "__r" in d.name]

    a = report("【改前】_pre_prompt_fix_archive（A 组各 3 次）", pre)
    b = report("【改后】A 组各 3 次", post)

    print("\n" + "=" * 76)
    print("  结论（口径：find / 与 /tmp 是 bash 层的 Unix 假设，read / 是 read 层）")
    print("=" * 76)
    na, nb = max(a["runs"], 1), max(b["runs"], 1)
    for k, label in (("find_root", "find / 全盘搜索"),
                     ("tmp_path", "/tmp 路径"),
                     ("read_unix", "read 传 Unix 绝对路径")):
        print(f"  {label:24} 改前 {a[k]:>2} 次 ({a[k]/na:.2f}/次)  →  "
              f"改后 {b[k]:>2} 次 ({b[k]/nb:.2f}/次)")
    print()
    print("  ⚠️ 改后 5254 r2 越界读取了沙盒外的历史运行目录（抄到改前答案），")
    print("     该次已污染，见 _scan_leak.py。剔除后样本更小。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
