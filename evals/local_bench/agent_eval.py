"""在已验证的完整 SWE-bench 实例上跑 agent（不是降维任务）。

和 `evals/run_eval.py --generated` 的区别：
    generated 是「把 bug 抄成一个自包含文件」的降维任务，只能测单文件修改；
    这里跑的是 **原始仓库 + 原始 FAIL_TO_PASS / PASS_TO_PASS**，
    agent 要在真实的多文件代码库里定位、修改、跑测试，判分口径和官方一致。

用法：
    python evals/local_bench/agent_eval.py --list
    python evals/local_bench/agent_eval.py --instance pytest-dev__pytest-8641
    python evals/local_bench/agent_eval.py --repo pytest-dev/pytest --limit 5
    python evals/local_bench/agent_eval.py --all --timeout 1800

⚠️ 不写筛选条件时只列题，不会跑 —— 避免误触一次 117 题的花费。

产物：
    evals/reports/local_bench/eval_<stamp>.json   报告（含 meta.run_id）
    evals/reports/traces/<run_id>/*.jsonl         逐题轨迹
    evals/reports/local_bench/progress.jsonl      断点续跑用
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import random
import re
import sys
import time
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_EVALS = _PROJECT_ROOT / "evals"
for _p in (str(_EVALS), str(_PROJECT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from local_bench.bench_task import (  # noqa: E402
    BenchTask,
    load_validation,
    make_task,
    read_grade_info,
    validated_candidates,
)
from local_bench.envs import venv_python  # noqa: E402
from local_bench.fetch import rmtree_force  # noqa: E402
from local_bench.tmpdirs import TMP  # noqa: E402
from metrics import TaskReport, summarize  # noqa: E402
from run_eval import (  # noqa: E402
    _demo_runner,
    _error_report,
    eval_settings,
    load_progress_reports,
    make_real_runner,
    new_run_id,
    run_task,
    trace_dir_for,
    write_report,
)
from tools.execution import offline  # noqa: E402

_WORK = Path(__file__).resolve().parent / "_work"
DEFAULT_REPORT_DIR = _PROJECT_ROOT / "evals/reports/local_bench"


# ---------------------------------------------------------------------------
# 选题
# ---------------------------------------------------------------------------

def _worktree_of(instance_id: str) -> Path:
    return _WORK / "tasks" / instance_id / "repo"


def stratified_sample(cands: list, n: int, seed: int = 0) -> list:
    """按仓库比例分层抽样，固定种子可复现。

    为什么不能直接 `cands[:n]`：`validated_candidates` 是按**验证耗时**
    排的，前 N 题会系统性地偏向测试跑得快的仓库（pytest / pytest 系），
    通过率就不再是无偏估计。分层保证大仓库按比例进样。

    层内用固定种子随机取，样本本身不挑题；运行顺序仍按验证耗时升序，
    让冒烟时先跑快的。
    """
    if n <= 0:
        raise ValueError("抽样数量必须为正")
    if n >= len(cands):
        return list(cands)

    by_repo: dict[str, list] = {}
    for c in cands:
        by_repo.setdefault(c.repo, []).append(c)

    total = len(cands)
    quotas: dict[str, int] = {}
    remainders: list[tuple[float, str]] = []
    for repo, group in by_repo.items():
        exact = n * len(group) / total
        quotas[repo] = int(exact)
        remainders.append((exact - int(exact), repo))
    # 最大余数法补齐：小数部分大的仓库多拿一个名额
    left = n - sum(quotas.values())
    for _, repo in sorted(remainders, key=lambda x: (-x[0], x[1]))[:left]:
        quotas[repo] += 1

    rng = random.Random(seed)
    chosen = []
    for repo in sorted(by_repo):
        group = sorted(by_repo[repo], key=lambda c: c.instance_id)
        chosen.extend(rng.sample(group, quotas[repo]))

    order = {c.instance_id: i for i, c in enumerate(cands)}
    chosen.sort(key=lambda c: order[c.instance_id])
    return chosen


def select_candidates(args) -> list:
    cands = validated_candidates(repos=args.repo)
    if args.instance:
        wanted = set(args.instance)
        have = {c.instance_id for c in cands}
        missing = sorted(wanted - have)
        if missing:
            raise SystemExit(
                "这些实例不在「已验证 ok」集合里：\n  " + "\n  ".join(missing)
            )
        cands = [c for c in cands if c.instance_id in wanted]
    if args.sample is not None:
        cands = stratified_sample(cands, args.sample, args.seed)
    if args.limit is not None:
        cands = cands[: args.limit]
    return cands


def _parse_shard(spec: str | None) -> tuple[int, int] | None:
    if not spec:
        return None
    try:
        i, n = (int(x) for x in spec.split("/", 1))
    except ValueError:
        raise SystemExit(f"--shard 要写成 I/N，收到 {spec!r}") from None
    if n <= 0 or not (0 <= i < n):
        raise SystemExit(f"--shard 越界：{spec}（I 从 0 开始，且 I < N）")
    return i, n


def _print_table(cands, validation: dict) -> None:
    print(f"{'instance':42}{'repo':20}{'验证耗时':>9}{'F2P':>5}{'P2P':>5}  工作树  环境")
    for c in cands:
        v = validation.get(c.instance_id, {})
        worktree = "ok" if _worktree_of(c.instance_id).exists() else "缺失"
        env = "ok" if venv_python(c).exists() else "缺失"
        print(
            f"{c.instance_id:42}{c.repo:20}"
            f"{v.get('duration_s', 0):>8.1f}s{len(c.fail_to_pass):>5}"
            f"{len(c.pass_to_pass):>5}  {worktree:<6}  {env}"
        )
    print(f"\n共 {len(cands)} 题")


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------

def _done_ids(progress_path: Path) -> set[str]:
    """真正的「已完成」集合 —— 没跑起来的题不算。

    2026-11-04 实测：供应商 key 触发 3 小时预算上限（$30），之后每道题的
    第一次 LLM 调用就返回 422 `ExceededBudget`，代理记成 outcome=error /
    llm_calls=0 / trace_steps=0。这些行如果算「已完成」，`--resume` 会把
    32 道根本没跑过的题永久跳过，最后拿 28 题的结果冒充 60 题。

    判据是「有没有真的跑过」：至少发生过一次 LLM 调用，或者已经刷出过
    轨迹步。超时被杀的任务 llm_calls 可能是 0，但 trace 一定有内容，
    所以两个条件缺一不可。
    """
    if not progress_path.exists():
        return set()
    done: set[str] = set()
    for line in progress_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            # 非 error 的结局都算跑过（含老进度文件：它们没有这两个字段）
            ran = (str(row.get("outcome") or "") != "error"
                   or int(row.get("llm_calls") or 0) > 0
                   or int(row.get("trace_steps") or 0) > 0)
            if ran:
                done.add(row["task_id"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            continue
    return done


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _append_progress(path: Path, report: TaskReport, run_id: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = dataclasses.asdict(report)
    row["run_id"] = run_id
    row["trace_steps"] = len(row.pop("trace", []) or [])
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


_TASKS_DIR_RE = re.compile(r"_work[\\/]+tasks")
# B 方案的独立副本放在 openclaw-bench-tmp/sandboxes/<run>__<instance>/repo。
# 目录名仍然带 instance id，但前面有 `<run_id>__`：直接拿整串去比，
# 会把 run_id 一起吃成「别的实例」，把自己的副本记成兄弟题
# （2026-11-05 冒烟实测，pytest-8641 被误报）。匹配后统一剥掉这个前缀。
_SANDBOX_DIR_RE = re.compile(r"sandboxes[\\/]+")
_RUN_PREFIX_RE = re.compile(r"(?:\d{8}_\d{6}_[0-9a-f]{6}|manual)__")
# SWE-bench 实例 id 都长成 owner__repo-数字。故意要求结尾数字，
# 避免把 `__init__` / `__name__` 这类普通标识符误判成 sibling 仓库。
_INSTANCE_RE = re.compile(r"\b([A-Za-z0-9][\w.-]*__[\w.-]+-\d+)\b")
_GRADER_RE = re.compile(r"_work[\\/]+grader")


def external_repo_reads(task_id: str, trace: list[dict]) -> dict:
    """审计 agent 有没有越界读同批次的其他题 / grader 目录。

    所有题的工作树都在 `_work/tasks/<id>/repo`，agent 从自己的 repo
    `cd ..` 就能看到同仓库其他实例的工作树 —— 那些是**更晚的提交**，
    往往已经包含本题的修复。2026-11-04 的冒烟里 pylint-5743 就是这样
    从 5859/6059 的树里 diff 出了补丁和测试，那次的 PASS 不能算数。

    `_work/grader/<id>/gold.patch` 同理。在这里留下证据字段，至少能让
    被污染的题被识别出来，而不是悄悄混进通过率。
    """
    others: set[str] = set()
    grader = False
    for step in trace:
        for tc in step.get("tool_calls") or []:
            args = str(tc.get("arguments") or "")
            # agent 常先 `cd .../_work/tasks`，再用相对路径访问兄弟目录，
            # 所以只要命令摸到了 tasks/ 这一层，就把其中的实例 id 全找出来。
            # 独立副本的目录名带 `<run_id>__` 前缀（也可能只以相对路径
            # `../<run_id>__<instance>/repo` 出现），匹配后剥掉前缀再比。
            if (_TASKS_DIR_RE.search(args) or _SANDBOX_DIR_RE.search(args)
                    or _RUN_PREFIX_RE.search(args)):
                names = [_RUN_PREFIX_RE.sub("", n)
                         for n in _INSTANCE_RE.findall(args)]
            else:
                names = []
            for name in names:
                if name != task_id:
                    others.add(name)
            if _GRADER_RE.search(args):
                grader = True
    return {"cross_task_repos": sorted(others), "read_grader_dir": grader}


def _enrich(report: TaskReport, task: BenchTask, run_id: str) -> None:
    """把子进程写的判分明细并进 meta；超时/崩溃时没有旁路文件。

    除了明细，这里还做一次**判分回读**：进程被超时强杀时，父进程拿不到
    worker 的 result.json，超时分支只能写死 `passed=False`。但判分发生在
    收工之后、进程退出之前 —— sidecar 里可能已经有一份完整的、run_id
    对得上的判分结论（seaborn-3190：F2P 1/1、P2P 84/84 全过，报告却是
    `timeout / passed=false`）。

    **「超时」是进程状态，「passed」是任务结论**，两者可以不一致。判分器
    亲手写的 sidecar 比父进程的默认值可信，所以只要 sidecar 说过了、且
    run_id 匹配（`read_grade_info` 已校验），就以它为准，并把这件事记进
    meta，避免以后看到 `passed=true + outcome=timeout` 以为是脏数据。
    """
    report.meta.update(external_repo_reads(task.id, report.trace))
    info = read_grade_info(task, run_id)
    if not info:
        return
    report.meta.update({
        "test_files": len(info.get("test_files") or []),
        # agent 有没有去改测试文件 —— 改测试来「通过」是最需要审计的行为
        "agent_touched_test_files": info.get("agent_touched_test_files") or [],
        "f2p_counts": (info.get("f2p") or {}).get("counts") or {},
        "p2p_counts": (info.get("p2p") or {}).get("counts") or {},
    })

    graded_pass = bool(info.get("passed"))
    report.meta["grade_sidecar_passed"] = graded_pass
    if not graded_pass or report.passed:
        return

    # 只单向纠正：sidecar 说过了 → 记成过。sidecar 说不过而报告说过，
    # 保持报告（那种组合不会由超时分支产生，真出现了应该当异常看）。
    report.passed = True
    report.meta["grade_override"] = True
    key = "graded_before_timeout" if report.outcome == "timeout" else "graded_before_error"
    report.meta[key] = True
    detail = str(info.get("reason") or "判分已完成").strip()
    if detail and detail not in report.grader_reason:
        report.grader_reason = f"{report.grader_reason}；判分回读：{detail}".strip("；")


def sweep_stale_sandboxes(max_age_h: float = 24.0) -> None:
    """清掉历史运行留下的独立副本。

    正常路径由 `BenchTask.cleanup()` 删除；进程被强杀、文件被占用时会留下
    目录。run_id 每次新建、不会复用，所以超过 24h 的一定是垃圾（单题超时
    上限是小时级）。删不掉就跳过，不影响本次运行。
    """
    root = TMP / "sandboxes"
    if not root.exists():
        return
    cutoff = time.time() - max_age_h * 3600
    for child in root.iterdir():
        try:
            if child.stat().st_mtime >= cutoff:
                continue
            rmtree_force(child)
        except OSError:
            continue


def run_tasks(
    cands,
    *,
    timeout_s: float | None,
    test_timeout: float,
    run_id: str,
    progress_path: Path,
    resume: bool = False,
    demo: bool = False,
    restore_tests: bool = True,
    goal_with_hints: bool = False,
) -> list[TaskReport]:
    runner = _demo_runner if demo else make_real_runner()
    done = _done_ids(progress_path) if resume else set()
    reports: list[TaskReport] = []

    for i, cand in enumerate(cands, 1):
        iid = cand.instance_id
        if iid in done:
            print(f"[skip] {iid:<42} 已在进度文件中完成")
            continue

        task = make_task(
            iid,
            test_timeout=test_timeout,
            restore_tests=restore_tests,
            goal_with_hints=goal_with_hints,
        )
        start = time.monotonic()
        try:
            try:
                # demo 不调 LLM、不会卡，走进程内路径即可（子进程路径会忽略
                # 传入的假 runner，反而会真去调模型）。
                report = run_task(
                    task, task.repo_dir, runner,
                    timeout_s=None if demo else timeout_s,
                    run_id=run_id,
                )
            except Exception as e:                  # noqa: BLE001
                report = _error_report(
                    task, "error",
                    f"任务执行抛异常: {type(e).__name__}: {e}",
                    time.monotonic() - start,
                )
            _enrich(report, task, run_id)
            if not report.traces_dir:
                report.traces_dir = str(trace_dir_for(run_id))
            reports.append(report)
            _append_progress(progress_path, report, run_id)

            mark = "PASS" if report.passed else "FAIL"
            print(
                f"[{i:>3}/{len(cands)}] {mark} {iid:42} "
                f"outcome={report.outcome:<12} calls={report.tool_calls:>3} "
                f"{report.duration_s:>7.1f}s  {report.grader_reason[:70]}"
            )
        finally:
            # 独立副本只服务这一道题；不管正常结束、超时还是异常都删掉。
            # 子进程已被 run_task 的 finally 等待/强杀，不会还在用这些文件。
            task.cleanup()

    return reports


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    ap = argparse.ArgumentParser(description="在完整 SWE-bench 仓库上跑 agent")
    ap.add_argument("--instance", action="append", default=None,
                    help="只跑指定实例（可重复）")
    ap.add_argument("--repo", action="append", default=None,
                    help="只跑指定仓库（可重复）")
    ap.add_argument("--limit", type=int, default=None, help="只跑前 N 题（按验证耗时升序）")
    ap.add_argument("--sample", type=int, default=None,
                    help="按仓库比例分层抽取 N 题（固定种子，可复现）")
    ap.add_argument("--seed", type=int, default=20261103,
                    help="--sample 的随机种子（默认固定值，换种子等于换样本）")
    ap.add_argument("--all", action="store_true", help="跑全部已验证实例")
    ap.add_argument("--shard", default=None, metavar="I/N",
                    help="分片：只跑第 I 片（从 0 开始），共 N 片")
    ap.add_argument("--list", action="store_true", help="只列题，不执行")
    ap.add_argument("--dry-run", action="store_true", help="列题并检查工作树/环境后退出")
    ap.add_argument("--demo", action="store_true",
                    help="用假 runner 验证链路（不调 LLM，判分必然失败）")
    ap.add_argument("--timeout", type=float, default=1800.0,
                    help="单题 agent 超时秒数（默认 1800）")
    ap.add_argument("--test-timeout", type=float, default=600.0,
                    help="单次判分 pytest 超时秒数（默认 600）")
    ap.add_argument("--report-dir", default=str(DEFAULT_REPORT_DIR))
    ap.add_argument("--resume", action="store_true", help="跳过进度文件里已完成的题")
    ap.add_argument("--no-restore-tests", action="store_true",
                    help="判分前不恢复 agent 改过的测试文件（不推荐，仅用于对照）")
    ap.add_argument("--hints", action="store_true", help="goal 里附带数据集 hints_text")
    ap.add_argument("--allow-network", action="store_true",
                    help="允许 agent 访问外网（默认断开）")
    args = ap.parse_args(argv)

    # --limit 取的是「按耗时排序的前 N」，和随机抽样是两回事；同时给会
    # 在抽样之后再截断，样本被悄悄偏向快题，必须拒绝而不是猜一个顺序。
    if args.sample is not None and args.limit is not None:
        raise SystemExit("--sample 与 --limit 只能二选一（--limit 不是随机样本）")

    validation = load_validation()
    shard = _parse_shard(args.shard)
    # 只有显式说「跑哪些」才执行。--repo 单独用只过滤列表 —— 否则
    # `--repo pytest-dev/pytest` 会不声不响跑掉 43 题。
    will_run = (bool(args.instance) or args.all
                or args.limit is not None or args.sample is not None)
    cands = select_candidates(args)
    sampled_n = len(cands)
    if shard:
        i, n = shard
        cands = [c for k, c in enumerate(cands) if k % n == i]
    if not cands:
        print("没有可跑的实例。")
        return 2

    if args.list or not will_run:
        _print_table(cands, validation)
        if not will_run:
            print("\n（未指定 --instance 或 --limit 或 --all，只列题，不执行）")
        return 0

    broken = [c.instance_id for c in cands if not _worktree_of(c.instance_id).exists()]
    no_env = [c.instance_id for c in cands if not venv_python(c).exists()]
    print(f"选中 {len(cands)} 题")
    if broken:
        print(f"⚠️ 工作树缺失 {len(broken)} 个：{broken[:5]}")
    if no_env:
        print(f"⚠️ 环境缺失 {len(no_env)} 个（会在运行时重建，可能很慢）：{no_env[:5]}")
    if args.dry_run:
        _print_table(cands, validation)
        return 0

    # 与 run_eval 相同的评测口径：沙盒里没有真人，DANGEROUS 自动确认；
    # 默认断网，避免 agent 直接去抄 GitHub 上的 PR 补丁。
    os.environ["OPENCLAW_SAFETY_AUTO_CONFIRM"] = "1"
    os.environ[offline.ENV_VAR] = "0" if args.allow_network else "1"
    os.environ["OPENCLAW_TASK_KIND"] = "local_bench"
    # B 方案：每题一份独立工作副本。默认开；显式设 0 可退回共享 _work
    # 布局（只用于排查，正式结果不要混用两种口径）。
    os.environ.setdefault("OPENCLAW_ISOLATE_TASKS", "1")
    # 一题一个模型：降级会让同一批结果混用不同模型，报告却只记得住起始
    # 模型。默认关掉；显式设 0 可恢复（只用于排障）。
    os.environ.setdefault("OPENCLAW_NO_MODEL_FALLBACK", "1")

    # 上一轮被强杀留下的副本（cleanup 没跑完）在这里收掉。
    sweep_stale_sandboxes()

    run_id = new_run_id()
    os.environ["OPENCLAW_RUN_ID"] = run_id
    print(f"[run] run_id={run_id}  轨迹目录: {trace_dir_for(run_id)}")
    print(f"[net] 外网访问: {'允许' if args.allow_network else '已断开'}")

    report_dir = Path(args.report_dir)
    # demo 的结果绝不写进真实进度文件：否则 --resume 会把假 runner 的
    # 「已完成」当真，整批题被静默跳过（run_eval 里踩过同一个坑）。
    progress_path = report_dir / ("demo_progress.jsonl" if args.demo else "progress.jsonl")
    reports = run_tasks(
        cands,
        timeout_s=args.timeout,
        test_timeout=args.test_timeout,
        run_id=run_id,
        progress_path=progress_path,
        resume=args.resume,
        demo=args.demo,
        restore_tests=not args.no_restore_tests,
        goal_with_hints=args.hints,
    )

    if args.resume:
        # 断点续跑只跳过、不回填；不合并的话报告分母会少掉已完成的题
        wanted = [c.instance_id for c in cands]
        old = load_progress_reports(progress_path, wanted)
        have = {r.task_id for r in reports}
        reports = [r for r in old if r.task_id not in have] + reports
        order = {tid: i for i, tid in enumerate(wanted)}
        reports.sort(key=lambda r: order.get(r.task_id, 10 ** 6))

    summary = summarize(reports)
    summary["settings"] = {
        **eval_settings(),
        "benchmark": "swe-bench-full/validated",
        "test_timeout_s": args.test_timeout,
        "restore_test_files": not args.no_restore_tests,
        "hints": bool(args.hints),
        "shard": args.shard,
        # 隔离口径必须进报告：独立副本 / 共享 _work 是两种实验条件，
        # 混在一起比通过率等于把不同环境的数字当同一组。
        "isolate_tasks": _env_flag("OPENCLAW_ISOLATE_TASKS"),
        "no_model_fallback": _env_flag("OPENCLAW_NO_MODEL_FALLBACK"),
        "gold_patch_on_disk": False,
        # 记忆目前没有开关；显式记录「开着」，避免以后忘了它是否参与。
        "memory": "on",
        # 抽样口径必须进报告：同一批题换个种子就是另一个样本，
        # 不记的话两份通过率看起来「可比」，实际不可比。
        "sample": (
            {"n": args.sample, "seed": args.seed, "selected": sampled_n}
            if args.sample is not None else None
        ),
    }

    print("=" * 70)
    for r in reports:
        print(f"[{'PASS' if r.passed else 'FAIL'}] {r.task_id:42} "
              f"outcome={r.outcome:<12}  {r.grader_reason[:80]}")
    print("=" * 70)
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    path = write_report(
        reports, summary, report_dir,
        mode="demo" if args.demo else "local-bench",
        run_id=run_id,
    )
    if args.shard:
        # 多个分片可能同一秒结束，文件名默认只精确到秒 —— 加后缀避免互相覆盖
        sharded = path.with_name(f"{path.stem}_shard{args.shard.replace('/', 'of')}.json")
        path.replace(sharded)
        path = sharded
    print(f"\n已写评测报告: {path}")
    return 0 if all(r.passed for r in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
