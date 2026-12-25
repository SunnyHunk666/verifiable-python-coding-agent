"""三重门：验证一道题在本地环境里到底能不能判分。

    门 1（区分性）：buggy 代码 + test_patch，FAIL_TO_PASS 必须失败
    门 2（可修复性）：再打 gold patch，FAIL_TO_PASS 必须全部通过
    门 3（无回归）：同一状态下 PASS_TO_PASS 必须全部通过

三道门缺一不可：
    - 只过门 2 不看门 1 → 测试根本测不出 bug，gold 当然「通过」
    - 只过门 2 不看门 3 → gold 修好了目标，但把别的行为弄坏了
    - 门 3 失败也可能是环境问题（缺依赖、flaky），这是排除坏题的依据，
      不是「agent 不行」的证据

⚠️ 完整版 SWE-bench 没有人工审核过。跑完这批，`g1_not_discriminating`
   和 `g2_gold_does_not_fix` 的比例本身就是一份数据集质量报告。

用法：
    python -m evals.local_bench.validate --list
    python -m evals.local_bench.validate --repo pytest-dev/pytest --version 7.2
    python -m evals.local_bench.validate --instance pytest-dev__pytest-10051
    python -m evals.local_bench.validate --repo pytest-dev/pytest --version 7.2 --force
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import traceback
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from .data import Candidate, load_candidates, summarize  # noqa: E402
from .envs import ensure_venv, env_key  # noqa: E402
from .fetch import apply_patch, checkout, reset  # noqa: E402
from .runner import FAILED_STATES, RunResult, run_nodes  # noqa: E402

OUT_DIR = _HERE / "out"
OUT_FILE = OUT_DIR / "validation.json"

# 合法节点 id：<file>.py::<test>（可带参数化）。实测完整版里有题目的
# PASS_TO_PASS 混进了 `[100%]`、`[` 这种从 pytest 进度条解析出来的垃圾
# （pytest-dev__pytest-10371 的 43 条里前 3 条就是），这类题直接判 bad_data。
_NODE_RE = re.compile(r"^[^\s:]+\.py::\S+$")


def _bad_nodes(nodes: tuple[str, ...]) -> list[str]:
    return [n for n in nodes if not _NODE_RE.match(n)]


def validate_one(cand: Candidate, *, force: bool = False) -> dict:
    started = time.time()
    record: dict = {
        "instance_id": cand.instance_id,
        "repo": cand.repo,
        "version": cand.version,
        "base_commit": cand.base_commit,
        "n_f2p": len(cand.fail_to_pass),
        "n_p2p": len(cand.pass_to_pass),
        "n_patch_files": cand.n_patch_files,
        "in_verified": cand.in_verified,
        "env": env_key(cand),
    }

    # 数据本身坏掉的题不花时间跑：节点列表里有非 `path.py::test` 的字符串，
    # 说明这条记录是从日志里错误解析出来的，跑了也说明不了问题。
    bad = _bad_nodes(cand.fail_to_pass + cand.pass_to_pass)
    if bad:
        record.update(
            {
                "status": "bad_data",
                "reason": f"节点列表含 {len(bad)} 条非法项：{bad[:5]}",
                "duration_s": round(time.time() - started, 2),
            }
        )
        return record

    try:
        ws = checkout(cand, force=force)
        python = ensure_venv(cand, force=force)

        # ---- 门 1：buggy + test_patch → F2P 必须失败 ----
        reset(ws)
        apply_patch(ws, "test.patch")
        buggy = run_nodes(ws, python, list(cand.fail_to_pass))

        # ---- 门 2/3：buggy + test_patch + gold → F2P/P2P 必须全过 ----
        reset(ws)
        apply_patch(ws, "test.patch")
        apply_patch(ws, "gold.patch")
        fixed = run_nodes(ws, python, list(cand.fail_to_pass))
        p2p = run_nodes(ws, python, list(cand.pass_to_pass))

        # 门3 失败时区分「gold 引入的回归」和「这个测试在 buggy 上就已经挂」。
        # 后者是环境/测试隔离问题（pylint-8124 单文件跑 regrtest_data 不在
        # sys.path；requests-2873 的 bytes URL 在 Python 3.9 上行为变了），
        # 不该记成 gold 的锅。只重跑失败的那几个节点，代价很小。
        pre_existing: list[str] | None = None
        if p2p.expected and not p2p.no_regression:
            broken = [n for n, s in p2p.matched.items() if s in FAILED_STATES]
            if broken:
                reset(ws)
                apply_patch(ws, "test.patch")
                base = run_nodes(ws, python, broken)
                if base.matched and all(
                    s in FAILED_STATES for s in base.matched.values()
                ):
                    pre_existing = broken

        reset(ws)

        status, reason = _judge(buggy, fixed, p2p, p2p_pre_existing=pre_existing)
        record.update(
            {
                "status": status,
                "reason": reason,
                "buggy_f2p": buggy.as_dict(),
                "gold_f2p": fixed.as_dict(),
                "gold_p2p": p2p.as_dict(),
            }
        )
    except Exception as exc:  # noqa: BLE001 —— 一题失败不能拖垮整批
        record.update(
            {
                "status": "error",
                "reason": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc(limit=6),
            }
        )

    record["duration_s"] = round(time.time() - started, 2)
    return record


# Windows 默认不允许普通用户创建符号链接（需要开发者模式或管理员权限），
# 依赖 symlink 的测试会在「建链接」这一步抛 WinError 1314，buggy 和 gold
# 都失败。这类题不是数据集坏了，也不是环境钉错了，而是当前平台跑不了，
# 单独记一个状态，免得混进 g2 的比例里。
_SYMLINK_DENIED = ("WinError 1314", "symlinks not supported")


def _platform_blocked(res: RunResult) -> bool:
    failed = any(s == "FAILED" for s in res.matched.values())
    tail = res.stdout_tail or ""
    return failed and any(marker in tail for marker in _SYMLINK_DENIED)


def _param_key(node: str) -> tuple[str, str]:
    """把节点 id 拆成 (函数 id, 参数指纹)。

    参数指纹去掉所有非字母数字字符，让跨平台写法能对上：pytest-7500 的
    P2P 是 Linux 上生成的，参数化 id 是 `[pathlib-/c/*.py-/c/foo.py]`；
    Windows 上同一用例的 id 是 `[pathlib-c:/*.py-c:/foo.py]`。两者指纹
    相同，说明缺的是**平台写法差异**，不是测试真的不存在。
    """
    base, _, params = node.partition("[")
    return base, re.sub(r"[^0-9a-z]+", "", params.lower())


# 平台变体常用的名字后缀。pylint-6526 的 test_patch 按平台**条件定义**
# 测试函数：Windows 上只有 test__get_pdata_path_windows，Linux 上只有
# ..._nix，数据集里的 F2P 是后者。函数在 Windows 上根本没被收集，光看
# 参数指纹对不上，要连函数名一起归一化才能识别成平台差异。
_PLATFORM_TOKEN = re.compile(r"(?:nix|posix|unix|windows|win32)")


def _platform_node_mismatch(res: RunResult) -> bool:
    """对不上的节点是否全部只是「跨平台写法/变体不同」。

    两种情形：
    1. 测试函数存在，只是参数化 id 的平台写法不同（pytest-7500 的
       `/c/*.py` vs `c:/*.py`，指纹相同）；
    2. 测试函数本身是平台条件定义的，当前平台上只有另一个平台后缀的
       同名变体（pylint-6526 的 `_nix` vs `_windows`）。
    真的缺失（既没有同指纹参数、也没有平台变体）仍然判 bad_nodes。
    """
    if not res.unmatched:
        return False
    bases: set[str] = set()
    params: dict[str, set[str]] = {}
    for node in res.actual:
        base, key = _param_key(node)
        bases.add(base)
        params.setdefault(base, set()).add(key)
    normalized_bases = {_PLATFORM_TOKEN.sub("", b) for b in bases}
    for node in res.unmatched:
        base, key = _param_key(node)
        if "[" in node and key in params.get(base, ()):
            continue
        if base not in bases and _PLATFORM_TOKEN.sub("", base) in normalized_bases:
            continue
        return False
    return True


def _judge(
    buggy: RunResult,
    fixed: RunResult,
    p2p: RunResult,
    *,
    p2p_pre_existing: list[str] | None = None,
) -> tuple[str, str]:
    # 「对不上节点」优先判：这是数据/环境问题，不是题目难度问题。
    # 截断的参数化 id 靠 runner 的前缀匹配兜住；还是对不上就说明这个节点
    # 在当前 commit 里根本不存在（例如 P2P 来自别的版本）。
    for name, res in (("门1", buggy), ("门2", fixed), ("门3", p2p)):
        if res.timed_out:
            return "timeout", f"{name} 超时"
        if res.unmatched:
            if _platform_node_mismatch(res):
                return (
                    "platform_blocked",
                    f"{name} 有 {len(res.unmatched)} 个节点是其它平台的写法/变体",
                )
            return "bad_nodes", f"{name} 有 {len(res.unmatched)} 个节点对不上"

    # buggy 和 gold 上 F2P 全被 skip：测试在当前平台根本没跑（pylint-6526
    # 的 `_nix` 用例在 Windows 上是 skipif），不构成「测不出 bug」的证据。
    if (
        buggy.matched
        and all(s == "SKIPPED" for s in buggy.matched.values())
        and fixed.matched
        and all(s == "SKIPPED" for s in fixed.matched.values())
    ):
        return "platform_blocked", "F2P 在当前平台全部被跳过"

    if buggy.any_passed:
        # buggy 上 F2P 有通过的 —— 这条测试测不出 bug，题目没有区分性
        return "g1_not_discriminating", "buggy 上 F2P 存在通过的节点"
    if not buggy.any_failed:
        return "g1_not_discriminating", "buggy 上 F2P 既没失败也没报错（全 skip？）"

    if not fixed.all_passed:
        if _platform_blocked(fixed):
            return "platform_blocked", "F2P 依赖符号链接，Windows 未授予创建权限"
        # gold 上目标测试全被 skip：平台条件（os.name / sys.platform）或
        # 可选依赖缺失，这个实例在当前机器上本来就不判分。pylint-6526 的
        # F2P 是 `..._nix`，Windows 上被 `@pytest.mark.skipif` 整体跳过。
        if fixed.matched and all(s == "SKIPPED" for s in fixed.matched.values()):
            return "platform_blocked", "F2P 在当前平台全部被跳过"
        return "g2_gold_does_not_fix", f"gold 上 F2P 未全过：{_counts(fixed)}"

    # 有些实例的 PASS_TO_PASS 是空列表（sphinx-10321 / 10427）。空列表没有
    # 任何回归证据可言，`no_regression` 对空集合返回 False 会把它们误判成
    # 「P2P 坏了」。门3 只在**确实有 P2P** 时才生效。
    if p2p.expected and not p2p.no_regression:
        reason = f"gold 上 P2P 有失败/报错：{_counts(p2p)}"
        if p2p_pre_existing:
            # 状态仍是 g3（P2P 不可用于回归判定），但原因里说清楚：这些
            # 节点在 buggy 上同样失败，不是 gold 改坏的。
            reason += f"；其中 {len(p2p_pre_existing)} 个在 buggy 上已经失败，不是 gold 引入"
        return "g3_p2p_broken", reason

    return "ok", ""


def _counts(res: RunResult) -> str:
    out: dict[str, int] = {}
    for s in res.matched.values():
        key = s or "UNMATCHED"
        out[key] = out.get(key, 0) + 1
    return ", ".join(f"{k}={v}" for k, v in sorted(out.items()))


def _print_candidates(cands: list[Candidate]) -> None:
    rows = summarize(cands)
    print(f"候选 {len(cands)} 题，{len(rows)} 个环境\n")
    print(f"{'repo':26}{'version':10}{'题数':>4}{'Verified':>9}  env")
    for r in rows:
        print(f"{r['repo']:26}{r['version']:10}{r['n']:4}{r['verified']:9}  {r['env_key']}")


@contextmanager
def _file_lock(path: Path, *, timeout: float = 300.0):
    """跨进程的独占锁（Windows 没有 fcntl，用 O_EXCL 建锁文件）。"""
    lock = path.with_suffix(path.suffix + ".lock")
    deadline = time.time() + timeout
    fd = None
    while time.time() < deadline:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            time.sleep(0.5)
    if fd is None:
        raise TimeoutError(f"等锁超时：{lock}（如果确认没有别的进程在跑，删掉它）")
    try:
        yield
    finally:
        os.close(fd)
        try:
            lock.unlink()
        except FileNotFoundError:
            pass


def _load_existing(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SWE-bench 本地环境三重门验证")
    ap.add_argument("--repo", action="append", default=None, help="只跑指定仓库（可重复）")
    ap.add_argument("--version", default=None, help="只跑指定版本（如 7.2）")
    ap.add_argument("--instance", action="append", default=None, help="只跑指定实例（可重复）")
    ap.add_argument("--list", action="store_true", help="只列候选，不执行")
    ap.add_argument("--limit", type=int, default=None, help="最多跑几题")
    ap.add_argument("--force", action="store_true", help="重建工作树和环境")
    ap.add_argument("--p2p-max", type=int, default=100)
    ap.add_argument("--f2p-max", type=int, default=5)
    ap.add_argument("--max-patch-files", type=int, default=2)
    ap.add_argument("--out", type=Path, default=OUT_FILE)
    args = ap.parse_args(argv)

    cands = load_candidates(
        repos=args.repo,
        max_patch_files=args.max_patch_files,
        max_f2p=args.f2p_max,
        max_p2p=args.p2p_max,
    )
    if args.version:
        cands = [c for c in cands if c.version == args.version]
    if args.instance:
        wanted = set(args.instance)
        cands = [c for c in cands if c.instance_id in wanted]
        missing = wanted - {c.instance_id for c in cands}
        if missing:
            print(f"注意：不在候选里（被静态筛选排除）：{', '.join(sorted(missing))}")

    if not cands:
        print("没有符合条件的候选。先用 --list 看看有哪些。")
        return 2

    if args.list:
        _print_candidates(cands)
        return 0

    if args.limit:
        cands = cands[: args.limit]

    print(f"准备验证 {len(cands)} 题\n")
    records: list[dict] = []
    for i, cand in enumerate(cands, 1):
        rec = validate_one(cand, force=args.force)
        records.append(rec)
        # 不用 ✅/❌：Windows 控制台默认 GBK，重定向到文件时 emoji 会抛
        # UnicodeEncodeError，整批验证在第一题之后直接崩掉。
        mark = "OK " if rec["status"] == "ok" else "!! "
        print(
            f"[{i:>2}/{len(cands)}] {mark} {cand.instance_id:38} "
            f"{rec['status']:<24} {rec['duration_s']:>6.1f}s  {rec.get('reason', '')[:60]}"
        )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    # 多个环境可以分进程并行验证（各占一个 venv）。合并是「读 → 改 → 写」，
    # 不加锁的话两个进程会在同一秒互相覆盖，先写完的那些题悄无声息地
    # 从结果里消失。用一个独占创建的 .lock 文件串行化合并。
    with _file_lock(args.out):
        payload = _merge_output(
            args.out,
            records,
            filters={
                "max_patch_files": args.max_patch_files,
                "max_f2p": args.f2p_max,
                "max_p2p": args.p2p_max,
                "repos": args.repo,
                "version": args.version,
            },
        )
        args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = payload["summary"]
    print("\n" + "=" * 60)
    for status, n in sorted(summary["by_status"].items(), key=lambda kv: -kv[1]):
        print(f"  {status:<28} {n:>4}")
    print(f"  {'合计':<28} {summary['total']:>4}")
    print(f"\n结果写入 {args.out}")
    return 0 if summary["by_status"].get("ok", 0) == summary["total"] else 1


def _merge_output(path: Path, records: list[dict], filters: dict) -> dict:
    """同一环境多次跑时合并结果：以本次跑过的 instance 覆盖旧记录。"""
    old = _load_existing(path)
    by_id: dict[str, dict] = {
        r["instance_id"]: r for r in old.get("tasks", []) if r.get("instance_id")
    }
    for r in records:
        by_id[r["instance_id"]] = r

    tasks = sorted(by_id.values(), key=lambda r: (r["repo"], r["version"], r["instance_id"]))
    by_status: dict[str, int] = {}
    for r in tasks:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "filters": {
            **filters,
            "note": "完整版 SWE-bench，非 Verified；每条都必须过三重门",
        },
        "summary": {
            "total": len(tasks),
            "by_status": by_status,
            "ok_rate": round(by_status.get("ok", 0) / len(tasks), 4) if tasks else 0.0,
        },
        "tasks": tasks,
    }


if __name__ == "__main__":
    sys.exit(main())
