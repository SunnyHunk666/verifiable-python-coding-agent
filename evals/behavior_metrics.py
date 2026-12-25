"""从 agent 轨迹里抽取**行为机制**指标（不调用 LLM、不重跑任务）。

## 为什么单独一个文件

`metrics.py` 记的是「一次运行结束时能直接读到的量」：通过率、步数、token、
工具错误数。它回答的是**结果**和**成本**，回答不了「为什么失败」。

`failure_taxonomy.py` 已经往前一步，把失败拆成
timeout / no_mutation / no_test_after_edit / test_still_fail 四桶。
但它仍是**任务级**的：只知道「改没改、改完有没有跑测试」。

这里补的是**过程级**的行为维度，面向三个问题：

    1. 动作结构 —— 探索 / 修改 / 测试各占多少，改得是不是比看得多
    2. 时序     —— 首次修改发生在轨迹的什么位置，改之前读了多少
    3. 错误动力学 —— 出错后 3 轮内是否再次出错（级联）、是否恢复、怎么恢复

以及验证门禁、重复动作、多文件局部性等辅助维度。

## 两个必须处理的方法论问题

**① 删失（censoring）**：timeout / max_steps / loop_break 的轨迹是被预算
或守护进程截断的，动作比例、首次修改位置都只反映「截止前那一小段」。
把它们和自然结束的轨迹混在一起算中位数，会系统性低估探索、低估轨迹长度。
所以汇总默认分成 `natural`（done / done_unverified / blocked）和
`censored` 两组；主结论只看 natural，删失组单独报告。

**② 测试失败与工具错误不是一回事**：`is_error=True` 只表示工具本身没跑成
（参数错、文件不存在）。pytest 返回非零退出码时 `is_error=False` —— 那是
**有效反馈**，不是工具故障。旧 trace 没有 `exit_code` 字段，这一维只能
标成 unknown；新埋点（见 `ToolResult.metadata`）补上后自动生效。

## 用法

    # 有多份报告时按 run_id 自动找 evals/reports/traces/<run_id>/
    python evals/behavior_metrics.py \
        --reports 'evals/reports/baseline_ab/shard*/eval_*.json' \
        --out evals/reports/behavior_baseline_ab.json

    # 报告没有 run_id 时不会回退到平铺目录（那里会被不同次运行覆盖）。
    # 只有确认归属后才显式指定：
    python evals/behavior_metrics.py --report <report.json> --traces <run 专属目录>

    # 多文件指标：提供 local_bench grader 目录后，会把编辑文件与 gold 文件对照
    python evals/behavior_metrics.py ... \
        --grader-root evals/local_bench/_work/grader
"""

from __future__ import annotations

import argparse
import glob
import json
import random
import re
import statistics
import sys
from collections import Counter
from pathlib import Path

_EVAL_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _EVAL_DIR.parent
for _p in (_PROJECT_ROOT, _EVAL_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

# 复用 failure_taxonomy 的判据，避免两套「什么算改文件 / 什么算跑测试」
# 各写一遍后悄悄漂移。
from failure_taxonomy import (  # noqa: E402
    _args,
    _touches_test_file,
    flatten,
    is_mutation,
    is_repro,
    is_test_run,
    load_steps,
)
from tools.verification.run_tests import GATE_REJECTION_MARKER  # noqa: E402

# ---------------------------------------------------------------------------
# 动作分类
# ---------------------------------------------------------------------------

EXPLORE_TOOLS = {"read", "grep", "find", "ls", "glob"}
MODIFY_TOOLS = {"write", "edit", "apply_patch"}
MEMORY_TOOLS = {"memory_read", "memory_write", "memory_search", "memory_list"}
CONTROL_TOOLS = {"goal_complete", "ask_user", "git_commit"}
# 联网搜索是「外部信息」，不是读仓库。单独一类，避免把 web 搜索算成探索。
WEB_TOOLS = {"search"}

# bash 里的只读查看。判定条件比 `_READONLY_BASH` 更窄：像 sleep / echo / true
# 虽然不改文件，但不是探索，归 shell_other。
_EXPLORE_BASH = (
    "ls", "cat", "head", "tail", "grep", "rg", "find", "wc", "diff", "sed",
    "pwd", "stat", "file", "tree", "which", "type",
    "git status", "git diff", "git log", "git show", "git blame",
)
# 命令里的分隔/提示输出，不算动作，也不算「非只读」。
_NEUTRAL_BASH = ("echo", "printf", "true", ":")

# 结果里出现这句话 = 验证闸门拒绝了收工。原文与产生方共用
# tools.verification.run_tests.GATE_REJECTION_MARKER，避免两边措辞漂移后静默匹配失败。

# 预算/守护进程终止的轨迹：行为指标只反映截止前那一段，主汇总必须分开。
CENSORED_OUTCOMES = {"timeout", "max_steps", "loop_break", "stalled", "incomplete"}
NATURAL_OUTCOMES = {"done", "done_unverified", "blocked"}


def _bash_is_explore(call: dict) -> bool:
    """bash 命令是不是纯只读查看（sed -n / grep / cat / git log…）。

    仓库探索大量发生在 bash 里而不是 read 工具里：实测一份 58 题轨迹里
    `sed -n`/`grep`/`cat` 占全部调用的 15% 左右，只数 read 工具会把探索
    比例低估一半以上。

    按 segment 判断：`cd repo && grep x` 仍是探索；只要有一段不是只读命令
    （或出现重定向/`sed -i`），就不算。
    """
    cmd = str(_args(call).get("command", "") or "").strip().lower()
    if not cmd or is_mutation(call):
        return False
    seen = False
    for seg in re.split(r"&&|\|\||;|\n", cmd):
        seg = seg.strip()
        if not seg or seg.startswith("cd "):
            continue
        if any(re.match(rf"{re.escape(p)}\b", seg) for p in _NEUTRAL_BASH):
            continue
        if not any(re.match(rf"{re.escape(p)}\b", seg) for p in _EXPLORE_BASH):
            return False
        seen = True
    return seen


def classify_call(call: dict) -> str:
    """把一次工具调用归到一个互斥的动作类别。

    判定顺序就是优先级：
      1. 显式工具（read/grep…）优先，避免 bash 参数里出现 `read` 被误判；
      2. bash 先看是不是测试运行器（`pytest ... > log` 仍是测试，不是写文件）；
      3. 再看自建复现脚本；
      4. 再看 bash 写文件；
      5. 剩下的 bash 里，纯只读查看算探索（`sed -n`、`grep`、`git log`…）。
    """
    name = call.get("name")
    if name in EXPLORE_TOOLS:
        return "explore"
    if name in MODIFY_TOOLS:
        return "modify"
    if name in WEB_TOOLS:
        return "web"
    if name in MEMORY_TOOLS:
        return "memory"
    if name in CONTROL_TOOLS:
        return "control"
    if name == "run_tests":
        return "test"
    if name == "bash":
        if is_test_run(call):
            return "test"
        if is_repro(call):
            return "repro"
        if is_mutation(call):
            return "shell_modify"
        if _bash_is_explore(call):
            return "explore"
        return "shell_other"
    return "other"


def _call_exit_code(call: dict) -> int | None:
    """bash 的退出码。新 trace 有结构化字段；旧 trace 返回 None。"""
    code = call.get("exit_code")
    if isinstance(code, int):
        return code
    # 兼容：旧 trace 的 result_preview 是结果 JSON 的前 600 字，
    # exit_code 在末尾，一般拿不到 —— 不做文本猜测，宁可标 unknown。
    return None


def _is_test_failure(call: dict) -> bool | None:
    """这次调用是不是「测试跑了但失败」。

    True/False 只在能确定时返回；旧 trace 没有 exit_code → None。
    `is_error=True` 的情况不是测试失败，是工具根本没跑成。
    """
    if classify_call(call) not in ("test", "repro"):
        return None
    if call.get("is_error"):
        return None
    # run_tests 自己给了结论（多命令，没有单一 exit_code 能代表）
    test_ok = call.get("test_ok")
    if test_ok is not None:
        return not bool(test_ok)
    code = _call_exit_code(call)
    if code is None:
        return None
    return code != 0


def _test_result_known(call: dict) -> bool:
    if classify_call(call) not in ("test", "repro"):
        return False
    if call.get("is_error"):
        return False
    return call.get("test_ok") is not None or _call_exit_code(call) is not None


def _is_gate_rejection(call: dict) -> bool:
    if call.get("name") != "goal_complete":
        return False
    if call.get("gate") == "rejected":
        return True
    return GATE_REJECTION_MARKER in str(call.get("result_preview", ""))


# agent 习惯把复现/自查脚本写到 `_scratch/` 下，这类文件不是对仓库的修改。
# 旧 trace 没有 `created` 元数据，只能按目录 + 根目录常见脚本名做保守估计；
# 新埋点（ToolResult.metadata["created"]）会取代这个启发式。
_SCRATCH_DIRS = ("_scratch/", "scratch/", "tmp/", ".openclaw/")
_SCRATCH_ROOT_RX = re.compile(
    r"^(repro|check|verify|probe|scenario|extract|fetch|debug|bisect|leak"
    r"|demo)(_[^/]*)?\.py$", re.IGNORECASE)


def _is_scratch_path(path: str) -> bool:
    p = path.replace("\\", "/").lstrip("./")
    if p.startswith(_SCRATCH_DIRS):
        return True
    return "/" not in p and bool(_SCRATCH_ROOT_RX.match(p))


# ---------------------------------------------------------------------------
# 单条轨迹
# ---------------------------------------------------------------------------

def _first_index(kinds: list[str], wanted: set[str]) -> int | None:
    for i, kind in enumerate(kinds):
        if kind in wanted:
            return i
    return None


def _distinct_reads_before(calls: list[dict], kinds: list[str], limit: int) -> int:
    """首次修改之前读过的**不同文件**数。

    `distinct files` 比 `read 次数` 更能说明「有没有看调用链」：
    同一个文件读 5 次可能只是在找位置。
    """
    seen: set[str] = set()
    for call, kind in zip(calls[:limit], kinds[:limit]):
        if kind != "explore" or call.get("name") != "read":
            continue
        path = str(_args(call).get("path", "")).strip()
        if path:
            seen.add(path.replace("\\", "/"))
    return len(seen)


def _first_call_after(steps: list[dict], error_step: int) -> dict | None:
    for step in steps[error_step + 1:]:
        calls = step.get("tool_calls") or []
        if calls:
            return calls[0]
    return None


def _recovery_strategy(before: dict, after: dict | None) -> str:
    """出错后的第一个动作属于哪种恢复策略。

    评审里最常被问「恢复率怎么定义」。这里把「恢复」拆成可解释的四类：
        retry_same   —— 原样重试（可能是瞬时错误）
        adapt_args   —— 同工具换参数（看懂了报错）
        switch_tool  —— 换工具（换路子）
        give_up      —— 直接调 goal_complete / 不再动手
    """
    if after is None:
        return "give_up"
    if after.get("name") == "goal_complete":
        return "give_up"
    if after.get("name") != before.get("name"):
        return "switch_tool"
    if _args(after) == _args(before):
        return "retry_same"
    return "adapt_args"


def analyze_trace(path: Path) -> dict:
    """算一条轨迹的全部行为指标。缺失数据用 None，不用 0 冒充。"""
    steps = load_steps(path)
    calls = flatten(steps)
    kinds = [classify_call(c) for c in calls]
    n = len(calls)

    counts = Counter(kinds)
    names = Counter(c.get("name") for c in calls)
    first_modify = _first_index(kinds, {"modify", "shell_modify"})
    first_explore = _first_index(kinds, {"explore"})
    first_test = _first_index(kinds, {"test", "repro"})
    last_modify = None
    call_step_index: list[int] = []
    for sidx, step in enumerate(steps):
        for _ in step.get("tool_calls") or []:
            call_step_index.append(sidx)
    for i in range(len(kinds) - 1, -1, -1):
        if kinds[i] in ("modify", "shell_modify"):
            last_modify = i
            break
    write_like = names["write"] + names["edit"] + names["apply_patch"]

    # ---- 每个 step 的错误事件 ----
    error_steps: list[dict] = []
    for idx, step in enumerate(steps):
        step_calls = step.get("tool_calls") or []
        tool_errors = [c for c in step_calls if c.get("is_error")]
        test_failures = [c for c in step_calls if _is_test_failure(c) is True]
        gate_rejects = [c for c in step_calls if _is_gate_rejection(c)]
        if tool_errors or test_failures or gate_rejects:
            error_steps.append({
                "step": idx,
                "tool_errors": len(tool_errors),
                "test_failures": len(test_failures),
                "gate_rejections": len(gate_rejects),
                "first_error_call": (tool_errors or test_failures or gate_rejects)[0],
            })

    cascade = recovered_same = recovered_any = 0
    strategies: Counter[str] = Counter()
    observable_errors = 0
    for event in error_steps:
        window = steps[event["step"] + 1: event["step"] + 4]  # 后 3 轮
        if not window:
            continue
        observable_errors += 1
        window_calls = [c for s in window for c in (s.get("tool_calls") or [])]
        if any(c.get("is_error") or _is_test_failure(c) is True
               or _is_gate_rejection(c) for c in window_calls):
            cascade += 1
        elif window_calls:
            # 「3 轮内没有再次出错」才叫恢复。只要窗口里出现过一个成功调用
            # 就记恢复会把「错—对—再错」也算成恢复，级联率与恢复率同时为 1。
            recovered_any += 1
        err_tools = {event["first_error_call"].get("name")}
        if any((not c.get("is_error")) and c.get("name") in err_tools
               for c in window_calls):
            recovered_same += 1
        strategies[_recovery_strategy(
            event["first_error_call"], _first_call_after(steps, event["step"])
        )] += 1

    # ---- 重复动作 ----
    keys = [
        (c.get("name"), json.dumps(_args(c), sort_keys=True, ensure_ascii=False))
        for c in calls
    ]
    unique_ratio = len(set(keys)) / n if n else None
    max_streak = cur = 1 if keys else 0
    for i in range(1, len(keys)):
        cur = cur + 1 if keys[i] == keys[i - 1] else 1
        max_streak = max(max_streak, cur)
    windowed_repeat = sum(
        1 for i, k in enumerate(keys) if k in keys[max(0, i - 5):i]
    )

    # ---- 文件局部性（多文件）----
    files_read: set[str] = set()
    files_edited: list[str] = []
    read_before_edit: set[str] = set()
    files_created: set[str] = set()
    files_modified: set[str] = set()
    for call, kind in zip(calls, kinds):
        effect = call.get("file_effect") or {}
        path_arg = str(effect.get("path") or _args(call).get("path", "")
                       ).replace("\\", "/")
        if kind == "explore" and call.get("name") == "read" and path_arg:
            files_read.add(path_arg)
            read_before_edit.add(path_arg)
        elif kind in ("modify", "shell_modify") and path_arg:
            files_edited.append(path_arg)
            # 新埋点直接给 created；旧 trace 没有这个字段，保持 None
            if effect.get("created") is True:
                files_created.add(path_arg)
            elif effect.get("created") is False:
                files_modified.add(path_arg)
    edited_set = set(files_edited)
    scratch_set = {p for p in edited_set if _is_scratch_path(p)}
    repo_edited = edited_set - scratch_set
    # 「没读就改」只在仓库文件上算：复现脚本本来就是新建的，谈不上先读。
    edit_without_read = repo_edited - read_before_edit
    repo_test_files = {
        str((c.get("file_effect") or {}).get("path") or _args(c).get("path", "")
            ).replace("\\", "/")
        for c, k in zip(calls, kinds)
        if k in ("modify", "shell_modify")
        and str((c.get("file_effect") or {}).get("path")
                or _args(c).get("path", "")).replace("\\", "/") in repo_edited
        and _touches_test_file(c)
    }
    before_first_edit_reads = (
        _distinct_reads_before(calls, kinds, first_modify)
        if first_modify is not None else None
    )
    before_first_edit_explore = (
        sum(1 for k in kinds[:first_modify] if k == "explore")
        if first_modify is not None else None
    )

    # 工具耗时与按步 token：新埋点才有，旧 trace 全 0/None。
    tool_duration_s = sum(float(c.get("duration_ms") or 0.0) for c in calls) / 1000
    step_tokens_in = sum((s.get("tokens") or {}).get("input", 0) for s in steps)
    step_tokens_out = sum((s.get("tokens") or {}).get("output", 0) for s in steps)
    error_kinds = Counter(
        c.get("error_kind") for c in calls if c.get("error_kind")
    )

    return {
        "calls": n,
        "rounds": len(steps),
        # 动作结构
        "explore": counts["explore"],
        "modify": counts["modify"] + counts["shell_modify"],
        "test": counts["test"] + counts["repro"],
        "explore_ratio": counts["explore"] / n if n else None,
        "modify_ratio": (counts["modify"] + counts["shell_modify"]) / n if n else None,
        "test_ratio": (counts["test"] + counts["repro"]) / n if n else None,
        "web_ratio": counts["web"] / n if n else None,
        "modify_to_explore": (
            (counts["modify"] + counts["shell_modify"]) / counts["explore"]
            if counts["explore"] else None
        ),
        # 时序
        "first_modify_pct": (first_modify + 1) / n if (first_modify is not None and n) else None,
        "first_explore_pct": (first_explore + 1) / n if (first_explore is not None and n) else None,
        "first_test_pct": (first_test + 1) / n if (first_test is not None and n) else None,
        "rounds_before_first_edit": (
            call_step_index[first_modify] if first_modify is not None else None
        ),
        "first_modify_round_pct": (
            (call_step_index[first_modify] + 1) / len(steps)
            if first_modify is not None and steps else None
        ),
        "calls_after_last_edit": (
            n - 1 - last_modify if last_modify is not None else None
        ),
        "distinct_reads_before_edit": before_first_edit_reads,
        "explore_calls_before_edit": before_first_edit_explore,
        "read_calls": names["read"],
        "write_calls": names["write"],
        "edit_calls": names["edit"] + names["apply_patch"],
        "rewrite_ratio": (
            names["write"] / write_like if write_like else None
        ),
        "modify_before_explore": (
            first_modify is not None and (first_explore is None or first_modify < first_explore)
        ),
        "test_before_modify": (
            first_test is not None and (first_modify is None or first_test < first_modify)
        ),
        "tests_after_last_edit": (
            first_modify is not None
            and any(k in ("test", "repro") for k in kinds[first_modify + 1:])
        ),
        # 错误动力学
        "tool_errors": sum(1 for c in calls if c.get("is_error")),
        "test_failures": sum(1 for c in calls if _is_test_failure(c) is True),
        "test_results_known": sum(1 for c in calls if _test_result_known(c)),
        "error_steps": len(error_steps),
        "observable_errors": observable_errors,
        "cascade_rate": cascade / observable_errors if observable_errors else None,
        "recovery_rate_same_tool": (
            recovered_same / observable_errors if observable_errors else None
        ),
        "recovery_rate_any": (
            recovered_any / observable_errors if observable_errors else None
        ),
        "recovery_strategies": dict(strategies),
        # 重复
        "unique_ratio": unique_ratio,
        "max_repeat_streak": max_streak,
        "windowed_repeat_rate": windowed_repeat / n if n else None,
        # 验证门禁
        "gate_rejections": sum(1 for c in calls if _is_gate_rejection(c)),
        "gate_then_test_within_3": _gate_then_test(steps),
        # 文件局部性
        "files_read": len(files_read),
        "files_edited": len(edited_set),
        "files_created": len(files_created),
        "files_modified": len(files_modified),
        "scratch_files": len(scratch_set),
        "repo_files_edited": len(repo_edited),
        "edit_without_read": len(edit_without_read),
        "test_files_edited": len(repo_test_files),
        # 新埋点：工具耗时与按步 token（旧 trace 为 0，表示未观测）
        "tool_duration_s": round(tool_duration_s, 3),
        "step_tokens_input": step_tokens_in,
        "step_tokens_output": step_tokens_out,
        "error_kinds": dict(error_kinds),
    }


def _gate_then_test(steps: list[dict]) -> bool | None:
    """被门禁拒绝后，3 轮内有没有真的去跑测试。None = 没触发过门禁。"""
    for idx, step in enumerate(steps):
        calls = step.get("tool_calls") or []
        if not any(_is_gate_rejection(c) for c in calls):
            continue
        window = steps[idx + 1: idx + 4]
        return any(
            classify_call(c) in ("test", "repro")
            for s in window for c in (s.get("tool_calls") or [])
        )
    return None


# ---------------------------------------------------------------------------
# 汇总与统计
# ---------------------------------------------------------------------------

# 参与对比的指标。布尔/计数/比例都放进来；None 自动跳过。
METRIC_NAMES = [
    "calls", "rounds",
    "explore_ratio", "modify_ratio", "test_ratio", "web_ratio",
    "modify_to_explore",
    "first_modify_pct", "first_modify_round_pct", "rounds_before_first_edit",
    "calls_after_last_edit", "distinct_reads_before_edit",
    "explore_calls_before_edit",
    "modify_before_explore", "test_before_modify", "tests_after_last_edit",
    "read_calls", "write_calls", "edit_calls", "rewrite_ratio",
    "cascade_rate", "recovery_rate_same_tool", "recovery_rate_any",
    "unique_ratio", "windowed_repeat_rate", "max_repeat_streak",
    "gate_rejections", "gate_then_test_within_3",
    "files_read", "repo_files_edited", "scratch_files", "files_created",
    "edit_without_read", "test_files_edited", "tool_duration_s",
    "tokens_input", "duration_s",
]

# 这些是布尔量。中位数只会给出 0/1，必须看比例。
BOOLEAN_METRICS = {
    "modify_before_explore", "test_before_modify",
    "tests_after_last_edit", "gate_then_test_within_3",
}


def _values(rows: list[dict], name: str) -> list[float]:
    out = []
    for r in rows:
        v = r.get(name)
        if isinstance(v, bool):
            out.append(1.0 if v else 0.0)
        elif isinstance(v, (int, float)):
            out.append(float(v))
    return out


def _median(xs: list[float]) -> float | None:
    return statistics.median(xs) if xs else None


def cliffs_delta(a: list[float], b: list[float]) -> float | None:
    """效应量：P(a>b) - P(a<b)，范围 [-1, 1]。

    比「均值差」更适合小样本 + 非正态：不假设分布，也不被单个超时任务拉飞。
    |d| < 0.147 可视为可忽略，0.147~0.33 小，0.33~0.474 中，>0.474 大。
    """
    if not a or not b:
        return None
    gt = lt = 0
    for x in a:
        for y in b:
            if x > y:
                gt += 1
            elif x < y:
                lt += 1
    return (gt - lt) / (len(a) * len(b))


def bootstrap_median_diff(
    a: list[float], b: list[float], *, n_boot: int = 2000, seed: int = 0,
) -> tuple[float | None, float | None]:
    """中位数差 (a-b) 的 bootstrap 95% 置信区间。

    58 题、14 个通过时，任何几 pp 的差异都可能是噪声。给区间而不是只给点估计，
    是为了在报告里能诚实地写「不显著」。
    """
    if len(a) < 2 or len(b) < 2:
        return None, None
    rng = random.Random(seed)
    diffs = []
    for _ in range(n_boot):
        sa = [rng.choice(a) for _ in a]
        sb = [rng.choice(b) for _ in b]
        diffs.append(statistics.median(sa) - statistics.median(sb))
    diffs.sort()
    lo = diffs[int(0.025 * (len(diffs) - 1))]
    hi = diffs[int(0.975 * (len(diffs) - 1))]
    return lo, hi


def compare_groups(passed: list[dict], failed: list[dict]) -> dict:
    out = {}
    for name in METRIC_NAMES:
        pv = _values(passed, name)
        fv = _values(failed, name)
        entry = {
            "pass": _median(pv),
            "fail": _median(fv),
            "n_pass": len(pv),
            "n_fail": len(fv),
            "cliffs_delta": None,
            "median_diff_ci95": [None, None],
        }
        if name in BOOLEAN_METRICS:
            entry["rate_pass"] = sum(pv) / len(pv) if pv else None
            entry["rate_fail"] = sum(fv) / len(fv) if fv else None
        if pv and fv:
            lo, hi = bootstrap_median_diff(pv, fv)
            entry["median_diff"] = _median(pv) - _median(fv)
            entry["cliffs_delta"] = cliffs_delta(pv, fv)
            entry["median_diff_ci95"] = [lo, hi]
        out[name] = entry
    return out


def _strategy_totals(rows: list[dict]) -> dict[str, int]:
    total: Counter[str] = Counter()
    for r in rows:
        total.update(r.get("recovery_strategies") or {})
    return dict(total)


def aggregate(rows: list[dict]) -> dict:
    passed = [r for r in rows if r["passed"]]
    failed = [r for r in rows if not r["passed"]]
    return {
        "n": len(rows),
        "n_passed": len(passed),
        "n_failed": len(failed),
        "pass_rate": len(passed) / len(rows) if rows else None,
        "false_completion_rate": (
            sum(1 for r in rows if r.get("false_completion")) / len(rows)
            if rows else None
        ),
        "metrics": compare_groups(passed, failed),
        "recovery_strategies": _strategy_totals(rows),
        "outcomes": dict(Counter(r.get("outcome") for r in rows)),
    }


def economics(rows: list[dict]) -> dict:
    """成本要按「解决了几道」摊，而不是按「跑了几道」—— 后者对失败的定价是零。"""
    tok_in = sum(r.get("tokens_input", 0) for r in rows)
    tok_out = sum(r.get("tokens_output", 0) for r in rows)
    solved = sum(1 for r in rows if r["passed"])
    return {
        "tasks": len(rows),
        "solved": solved,
        "tokens_input": tok_in,
        "tokens_output": tok_out,
        "tokens_total_per_solved": (
            (tok_in + tok_out) / solved if solved else None
        ),
        "note": "timeout 任务的 token 记为 0，会摊薄单题成本",
    }


def observability_caveats(rows: list[dict]) -> list[str]:
    """报告里必须写清楚「哪些指标这批数据根本测不了」。"""
    caveats = []
    no_trace = sum(1 for r in rows if not r.get("trace_found"))
    if no_trace:
        caveats.append(f"{no_trace} 个任务没有 trace，未计入行为指标")
    # 旧 trace 没有 exit_code：pytest 非零退出不会出现在 is_error 里
    known = sum(1 for r in rows if r.get("test_results_known"))
    if known == 0:
        caveats.append(
            "本批 trace 没有 exit_code，**测试失败不可见**："
            "cascade/recovery 只能看到工具错误与门禁拒绝，不能用于评价错误级联"
        )
    elif known < len(rows):
        caveats.append(f"仅 {known}/{len(rows)} 条轨迹带 exit_code，"
                       "测试失败指标只覆盖这部分")
    caveats.append(
        "文件指标中 scratch 目录按路径启发式识别；新埋点的 created/file_effect "
        "才是准确口径"
    )
    # 实测：timeout 的任务 tokens_input=0 —— 子进程被强杀，指标没机会回传。
    # 成本分析如果把这些 0 当真，会把超时任务算成「免费」。
    lost_tokens = [r for r in rows
                   if r.get("outcome") == "timeout" and not r.get("tokens_input")]
    if lost_tokens:
        caveats.append(
            f"{len(lost_tokens)} 个 timeout 任务的 token 记为 0（子进程被终止、"
            "指标未回传），成本指标只覆盖自然结束的轨迹"
        )
    mismatched = [r for r in rows if r.get("trace_mismatch")]
    if mismatched:
        caveats.append(
            f"{len(mismatched)} 条轨迹的调用数与报告不一致（轨迹可能被覆盖或配错），"
            "这些任务的行为指标不可信"
        )
    n_pass = sum(1 for r in rows if r["passed"])
    n_fail = len(rows) - n_pass
    if min(n_pass, n_fail) < 20:
        caveats.append(
            f"较小分组样本量 < 20（pass={n_pass}, fail={n_fail}）："
            "所有差异只作方向性参考，不应写成因果结论"
        )
    instrumented = sum(1 for r in rows
                       if r.get("tool_duration_s") or r.get("step_tokens_input"))
    if instrumented == 0:
        caveats.append(
            "本批 trace 没有 duration_ms / step_tokens（旧埋点）："
            "工具耗时与按步 token 不可用；新跑的任务会自动带上"
        )
    return caveats


# ---------------------------------------------------------------------------
# 多文件：gold 文件对照（local_bench 用）
# ---------------------------------------------------------------------------

_PATCH_FILE_RX = re.compile(r"^\+\+\+ b/(.+)$", re.MULTILINE)


def _gold_files_for(instance_id: str, grader_root: Path | None) -> set[str] | None:
    if grader_root is None:
        return None
    gold = grader_root / instance_id / "gold.patch"
    if not gold.exists():
        return None
    try:
        text = gold.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return {m.strip() for m in _PATCH_FILE_RX.findall(text)}


def _file_metrics(row: dict, gold: set[str] | None) -> dict:
    if gold is None:
        return {"gold_files": None, "file_precision": None, "file_recall": None}
    # row 里的 edited_paths 是完整列表；scratch 脚本不算对仓库文件的改动
    edited = {p for p in (row.get("edited_paths") or []) if not _is_scratch_path(p)}
    if not edited:
        return {"gold_files": len(gold), "file_precision": None, "file_recall": None}
    hit = edited & gold
    return {
        "gold_files": len(gold),
        "file_precision": len(hit) / len(edited),
        "file_recall": len(hit) / len(gold),
    }


# ---------------------------------------------------------------------------
# 读取报告 / 轨迹
# ---------------------------------------------------------------------------

def _trace_index(report_payload: dict, explicit_dir: Path | None,
                 report_path: Path | None = None) -> dict[str, Path]:
    """task_id -> trace 路径。

    **必须能定位到一次具体运行**：优先用显式 `--traces`，其次用报告里的
    `meta.run_id` 找 `traces/<run_id>/`。

    不再回退到平铺的 `traces/*.trace.jsonl`。那个目录是按 task_id 覆盖写的：
    同一个任务跑多次，只留下最后一次的轨迹，和报告标签对不上。agent58
    （2026-10-26）就是这样被误配的 —— 58 题里 57 题的调用数与报告不一致。
    """
    if explicit_dir is not None:
        return {p.name.removesuffix(".trace.jsonl"): p
                for p in Path(explicit_dir).glob("*.trace.jsonl")}
    run_id = (report_payload.get("meta") or {}).get("run_id")
    if not run_id:
        raise ValueError(
            f"{report_path or '<report>'}: 报告没有 meta.run_id，无法可靠匹配轨迹。"
            "平铺的 evals/reports/traces/*.trace.jsonl 会被不同次运行按 task_id "
            "覆盖；如确知归属，请显式传 --traces <目录>。"
        )
    d = _PROJECT_ROOT / "evals/reports/traces" / str(run_id)
    return {p.name.removesuffix(".trace.jsonl"): p
            for p in d.glob("*.trace.jsonl")}


def load_rows(
    report_paths: list[Path],
    traces_dir: Path | None = None,
    grader_root: Path | None = None,
) -> list[dict]:
    rows: list[dict] = []
    for rp in report_paths:
        payload = json.loads(Path(rp).read_text(encoding="utf-8"))
        index = _trace_index(payload, traces_dir, Path(rp))
        run_id = (payload.get("meta") or {}).get("run_id")
        for task in payload.get("tasks", []):
            tid = task["task_id"]
            tp = index.get(tid)
            row = {
                "task": tid,
                "passed": bool(task.get("passed")),
                "outcome": task.get("outcome"),
                "tokens_input": task.get("tokens_input", 0),
                "tokens_output": task.get("tokens_output", 0),
                "duration_s": task.get("duration_s", 0.0),
                "run_id": run_id,
                "source": (task.get("meta") or {}).get("source"),
                "trace_found": tp is not None,
            }
            # 「自认为做完了、判分器说没过」——最危险的一种失败：
            # 模型没有卡住，而是**错误地确信**。必须单独成指标。
            row["false_completion"] = (
                not row["passed"] and row["outcome"] == "done"
            )
            if tp is not None:
                row.update(analyze_trace(tp))
                # 文件级指标需要完整路径列表，analyz_trace 只返回计数
                row["edited_paths"] = _edited_paths(tp)
                # 对齐校验：报告的 tool_calls 与轨迹里数出来的必须一致。
                # timeout / 强杀时报告记 0，但增量刷盘留下了部分轨迹，跳过。
                declared = task.get("tool_calls")
                row["trace_mismatch"] = (
                    isinstance(declared, int) and declared > 0
                    and declared != row["calls"]
                )
            else:
                row["bucket"] = "no_trace"
            # 降维任务（swe-bench-auto）只让 agent 改一个独立文件，和原
            # SWE-bench 的 gold.patch 不是同一口径；就算 task_id 相同也不能
            # 拿来对照，否则会把「改对了」算成 precision=0。
            gold = (None if row["source"] == "swe-bench-auto"
                    else _gold_files_for(tid, grader_root))
            row.update(_file_metrics(row, gold))
            rows.append(row)
    return rows


def _edited_paths(trace_path: Path) -> list[str]:
    steps = load_steps(trace_path)
    out = []
    for call in flatten(steps):
        kind = classify_call(call)
        if kind in ("modify", "shell_modify"):
            effect = call.get("file_effect") or {}
            p = str(effect.get("path") or _args(call).get("path", "")).strip()
            if p:
                out.append(p.replace("\\", "/"))
    return sorted(set(out))


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------

def _fmt(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        if abs(v) >= 10_000:
            return f"{v / 1000:.1f}k"
        if isinstance(v, float):
            return f"{v:.3f}" if abs(v) < 100 else f"{v:.1f}"
        return str(v)
    return str(v)


def _print_group(title: str, group: dict) -> None:
    print(f"\n[{title}] n={group['n']} passed={group['n_passed']} "
          f"pass_rate={_fmt(group['pass_rate'])} "
          f"false_done={_fmt(group.get('false_completion_rate'))}")
    print(f"{'metric':30}{'PASS':>11}{'FAIL':>11}{'Δ':>11}{'cliffs':>9}  CI95(Δ)")
    for name in METRIC_NAMES:
        m = group["metrics"].get(name)
        if not m:
            continue
        if name in BOOLEAN_METRICS:
            p, f = _fmt(m.get("rate_pass")), _fmt(m.get("rate_fail"))
        else:
            p, f = _fmt(m.get("pass")), _fmt(m.get("fail"))
        ci = m.get("median_diff_ci95") or [None, None]
        ci_s = f"[{_fmt(ci[0])}, {_fmt(ci[1])}]"
        print(f"{name:30}{p:>11}{f:>11}"
              f"{_fmt(m.get('median_diff')):>11}{_fmt(m.get('cliffs_delta')):>9}  {ci_s}")
    strategies = group.get("recovery_strategies") or {}
    if strategies:
        print("  恢复策略分布:", ", ".join(
            f"{k}={v}" for k, v in sorted(strategies.items())))


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    ap = argparse.ArgumentParser(description="从轨迹抽取 agent 行为机制指标")
    ap.add_argument("--report", action="append", default=None,
                    help="报告 JSON（可重复）")
    ap.add_argument("--reports", nargs="+", default=None,
                    help="报告 glob（可多个）")
    ap.add_argument("--traces", default=None, help="轨迹目录（默认按报告 run_id 找）")
    ap.add_argument("--grader-root", default=None,
                    help="local_bench grader 根目录（提供后算多文件精度/召回）")
    ap.add_argument("--out", default=None, help="完整结果写到该 JSON")
    args = ap.parse_args()

    paths: list[Path] = []
    if args.report:
        paths += [Path(p) for p in args.report]
    if args.reports:
        paths += [Path(p) for pat in args.reports for p in sorted(glob.glob(pat))]
    if not paths:
        ap.error("需要 --report 或 --reports")

    try:
        rows = load_rows(
            paths,
            Path(args.traces) if args.traces else None,
            Path(args.grader_root) if args.grader_root else None,
        )
    except ValueError as exc:      # 报告缺 run_id 且没给 --traces
        ap.error(str(exc))

    natural = [r for r in rows if r.get("outcome") in NATURAL_OUTCOMES]
    censored = [r for r in rows if r.get("outcome") in CENSORED_OUTCOMES]
    other = [r for r in rows
             if r.get("outcome") not in NATURAL_OUTCOMES
             and r.get("outcome") not in CENSORED_OUTCOMES]

    print(f"任务 {len(rows)}，轨迹命中 {sum(1 for r in rows if r['trace_found'])}")
    _print_group("natural（主结论）", aggregate(natural))
    _print_group("censored（timeout/max_steps，仅参考）", aggregate(censored))
    if other:
        _print_group("other（error 等）", aggregate(other))

    caveats = observability_caveats(rows)
    print("\n口径与局限:")
    for c in caveats:
        print(f"  - {c}")

    econ = economics(rows)
    print(f"\n成本：{econ['tokens_input']:,} in + {econ['tokens_output']:,} out，"
          f"解决 {econ['solved']}/{econ['tasks']}，"
          f"单题 token（仅计已解决）={_fmt(econ['tokens_total_per_solved'])}")

    payload = {
        "reports": [str(p) for p in paths],
        "n_tasks": len(rows),
        "n_trace_found": sum(1 for r in rows if r["trace_found"]),
        "caveats": caveats,
        "economics": econ,
        "groups": {
            "natural": aggregate(natural),
            "censored": aggregate(censored),
            "all": aggregate(rows),
        },
        "rows": rows,
    }
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n已写入: {out}")


if __name__ == "__main__":
    main()
