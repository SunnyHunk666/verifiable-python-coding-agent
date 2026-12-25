"""旧路由的离线决策评测，供历史对照。

## 为什么单个分类器准确率不够

意图信号描述输入里有哪些事实。决策层选择聊天、追问或执行任务。同一组信号在不同
上下文里可以对应不同决定：

    裸代码                      → Clarify（信息缺失）
    代码 + 「修一下」            → Goal(fix)
    代码 + 「解释一下」          → Chat
    代码 + 「这个函数做什么？」   → Chat
    「再优化一下」（没有上下文）  → 应该 Clarify，而不是猜一个目标

所以这里不测 hint、不测标签，直接测 `resolve_goal` 的返回值。

## 数据集的性质（必须说清）

这里有两套输入，**必须分开看**：

    dev    手写回归集，标签和实现一起写。100% 只代表「没有回归」，
           不代表泛化能力。
    probe  调完规则之后另写的探针集，刻意换掉同义动词和句式。
           它不是盲测集（真盲测要调参前封存），但能暴露词表边界。

真正要无偏，需要让另一个标注者只看输入写标签，或者从线上日志
采样后人工标注。

## 两条运行模式

    rules               只跑旧规则层
    offline-heuristic   对规则未决请求使用离线启发式判断

## 指标

    accuracy                三分类总体准确率
    unnecessary_goal_rate   预测 Goal 里，gold 不是 Goal 的比例（误开）
    missed_goal_rate        gold 是 Goal 里，预测不是 Goal 的比例（漏开）
    clarify_rate            预测 Clarify 的比例
    auto_goal_precision     预测 Goal 且 gold 也是 Goal / 预测 Goal
    goal_recall             预测 Goal 且 gold 也是 Goal / gold Goal
    action/acceptance acc    只在双方都是 Goal 的行上算
    settled_by              规则命中、离线启发式判断及未决的比例

## 跑法

    python evals/goal_decision_eval.py --classifier rules
    python evals/goal_decision_eval.py --classifier offline-heuristic --verbose
    python evals/goal_decision_eval.py --suite probe
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from evals.legacy_goal_fixtures import (  # noqa: E402
    ACCEPT_NONE,
    ACCEPT_TESTS,
    Chat,
    Clarify,
    Goal,
    SessionContext,
    resolve_goal,
)
from evals.legacy_intent_baseline import classify
from intent import rules  # noqa: E402
from agent.contracts import scope_for

_OUT_DIR = _PROJECT_ROOT / "evals" / "reports" / "goal_decision"

LABELS = ("chat", "clarify", "goal")


# ---------------------------------------------------------------------------
# 数据集
# ---------------------------------------------------------------------------

_CODE_DIV_ZERO = "```python\nprint(1 / 0)\n```"
_CODE_ADD = "```python\ndef add(a, b):\n    return a - b\n```"
_CODE_LOOP = "```python\nfor i in range(10):\n    print(i)\n```"
_CODE_CLASS = "```python\nclass A:\n    pass\n```"


@dataclass(frozen=True)
class Case:
    slice: str
    turns: tuple[str, ...]
    expected: str
    action: str = ""
    acceptance: str = ""
    expected_prefix: tuple[str, ...] = ()
    note: str = ""
    write_probes: tuple[tuple[str, bool], ...] = ()


CASES: list[Case] = [
    # ---- 明确的修复任务 ----
    Case("clear_fix", ("修一下 pkg/mod.py 里的除零错误",), "goal", "fix", ACCEPT_TESTS),
    Case("clear_fix", ("测试失败了，帮我修到通过",), "goal", "fix", ACCEPT_TESTS),
    Case("clear_fix", (f"这段代码报错，修好它：\n{_CODE_DIV_ZERO}",), "goal", "fix", ACCEPT_TESTS),
    Case("clear_fix", ("登录接口挂了，定位并修复",), "goal", "fix", ACCEPT_TESTS),
    Case("clear_fix", ("把 pkg/mod.py 里的 off-by-one 改掉",), "goal", "fix", ACCEPT_TESTS),
    Case("clear_fix", ("fix the failing test in pkg/mod.py",), "goal", "fix", ACCEPT_TESTS),
    Case("clear_fix", ("这个函数返回 None，修一下",), "goal", "fix", ACCEPT_TESTS),
    Case("clear_fix", ("修复 CSV 解析在空行时崩溃的问题",), "goal", "fix", ACCEPT_TESTS),

    # ---- 明确的新增/实现任务 ----
    Case("clear_write", ("帮我写一个解析 CSV 的函数",), "goal", "write", ACCEPT_TESTS),
    Case("clear_write", ("新建 pkg/retry.py，实现指数退避重试",), "goal", "write", ACCEPT_TESTS),
    Case("clear_write", ("给 Config 加一个 timeout 字段",), "goal", "write", ACCEPT_TESTS),
    Case("clear_write", ("实现一个 LRU 缓存类",), "goal", "write", ACCEPT_TESTS),
    Case("clear_write", ("add a CLI flag for verbose logging",), "goal", "write", ACCEPT_TESTS),
    Case("clear_write", ("在 pkg/mod.py 里加一个 parse_date 函数",), "goal", "write", ACCEPT_TESTS),
    Case("clear_write", ("重构一下 pkg/mod.py 里的重复逻辑",), "goal", "write", ACCEPT_TESTS),
    Case("clear_write", ("帮我补一个单元测试，覆盖空输入",), "goal", "write", ACCEPT_TESTS,
         note="「补」不在当前写动词表里，预期会暴露 table_gap"),

    # ---- 解释类 ----
    Case("explain", ("解释一下 pkg/mod.py 里的这个函数",), "chat", "explain"),
    Case("explain", (f"这段代码为什么死锁？\n{_CODE_LOOP}",), "chat", "explain"),
    Case("explain", ("这个报错是什么意思：TypeError: NoneType is not callable",), "chat", "explain"),
    Case("explain", (f"帮我看看这段代码在做什么\n{_CODE_ADD}",), "chat", "explain"),
    Case("explain", (f"explain what this decorator does\n{_CODE_CLASS}",), "chat", "explain"),
    Case("explain", ("pkg/mod.py 的实现思路是什么？",), "chat"),
    Case("explain", ("为什么测试这么慢？",), "chat", "explain"),
    Case("explain", ("讲讲这个项目的目录结构",), "chat", "explain"),

    # ---- 只有代码，没有说明 ----
    Case("bare_code", (_CODE_ADD,), "chat", note="典型裸代码"),
    Case("bare_code", (_CODE_LOOP,), "chat"),
    Case("bare_code", ("def f():\n    return 1",), "chat", note="裸代码第二行有缩进"),
    Case("bare_code", (f"这段代码有点怪\n{_CODE_DIV_ZERO}",), "clarify",
         note="有代码 + 一句评价，但没说动作"),
    Case("bare_code", ("```python\nprint(1 / 0)\n```",), "chat"),
    Case("bare_code", (_CODE_CLASS,), "chat"),
    Case("bare_code", ("```sql\nSELECT * FROM users;\n```",), "chat"),
    Case("bare_code", ("```javascript\nconsole.log(1)\n```",), "chat"),

    # ---- 模糊指代：没有上下文时，应该先问 ----
    Case("vague", ("再优化一下",), "clarify", note="写动词但无对象"),
    Case("vague", ("这个也改掉",), "clarify", note="有指代，无目标"),
    Case("vague", ("改成异步的",), "clarify", note="有目标状态，无目标对象"),
    Case("vague", ("把那个改一下",), "clarify"),
    Case("vague", ("优化一下",), "clarify"),

    # 没有动作词、也没有代码 —— 不构成任务。模型可以在对话里反问，
    # 但不需要走 Clarify 的固定追问（Clarify 是「有上下文、缺一块」）。
    Case("vague_no_action", ("继续",), "chat"),
    Case("vague_no_action", ("弄一下",), "chat"),
    Case("vague_no_action", ("这里有问题",), "chat"),

    # ---- 普通聊天 ----
    Case("chat", ("你好",), "chat"),
    Case("chat", ("今天天气怎么样",), "chat"),
    Case("chat", ("谢谢",), "chat"),
    Case("chat", ("你刚才做了什么",), "chat"),
    Case("chat", ("解释一下 Python 的 GIL",), "chat", "explain"),
    Case("chat", ("推荐几本学 Rust 的书",), "chat"),
    Case("chat", ("你能做什么？",), "chat"),
    Case("chat", ("刚才那个方案挺好的",), "chat"),

    # ---- 多轮：片段解读后的追问，以及需要补充目标的任务 ----
    Case("multi_turn", (_CODE_DIV_ZERO, "修一下"), "chat",
         expected_prefix=("chat",)),
    Case("multi_turn", (_CODE_DIV_ZERO, "解释一下"), "chat", "explain",
         expected_prefix=("chat",)),
    Case("multi_turn", (_CODE_DIV_ZERO, "加个缓存"), "chat",
         expected_prefix=("chat",)),
    Case("multi_turn", (_CODE_DIV_ZERO, "算了"), "chat",
         expected_prefix=("chat",), note="取消澄清"),
    Case("multi_turn", (_CODE_DIV_ZERO, "今天天气怎么样"), "chat",
         expected_prefix=("chat",), note="新话题不能继承旧代码"),
    Case("multi_turn", (_CODE_DIV_ZERO, "用 pkg/mod.py 修一下"), "goal", "fix", ACCEPT_TESTS,
         expected_prefix=("chat",)),
    Case("multi_turn", ("再优化一下", "pkg/mod.py"), "goal", "write", ACCEPT_TESTS,
         expected_prefix=("clarify",), note="追问对象后补路径"),

    # ---- workspace / acceptance ----
    Case("path", ("修一下 pkg/mod.py 的 bug",), "goal", "fix", ACCEPT_TESTS),
    Case("path", ("帮我写个函数",), "goal", "write", ACCEPT_TESTS),
    Case("path", ("帮我写个函数，不用测试",), "goal", "write", ACCEPT_NONE),
    Case("path", ("解释一下 pkg/mod.py",), "chat", "explain"),
    Case("path", ("在 pkg/new.py 里实现一个 retry 装饰器",), "goal", "write", ACCEPT_TESTS),
]


# ---------------------------------------------------------------------------
# 探针集：**在调完规则之后**才写的，用来暴露词表边界
#
# 它不是盲测集 —— 真盲测必须在调参前封存。这里刻意换掉开发集里的
# 动词和句式（「更新」「整理」「打开」「支持」「能不能…」），因为
# 规则层的能力上限就是动词表覆盖：见过的说法 100%，换个说法就掉。
# 报告里把 dev 和 probe 分开算，避免用一个数字盖住这件事。
# ---------------------------------------------------------------------------

PROBE_CASES: list[Case] = [
    # 同义动词，不在词表里
    Case("probe_write", ("把 README 里的安装步骤更新一下",), "goal", "write", ACCEPT_TESTS,
         note="「更新」不在写动词表"),
    Case("probe_write", ("按照 PEP8 整理一下 pkg/mod.py",), "goal", "write", ACCEPT_TESTS,
         note="「整理」不在写动词表"),
    Case("probe_write", ("把 config.yaml 里的 debug 打开",), "goal", "write", ACCEPT_TESTS,
         note="「打开」不在写动词表"),
    Case("probe_write", ("我想让这个函数支持 bytes 输入",), "goal", "write", ACCEPT_TESTS,
         note="「支持」不是动作词"),
    Case("probe_write", ("能不能给 CLI 加个 --dry-run 参数",), "goal", "write", ACCEPT_TESTS,
         note="礼貌疑问句其实是请求，规则层会当成提问放弃"),

    # 同义修复表达
    Case("probe_fix", ("把 tests/test_api.py 里挂掉的用例弄绿",), "goal", "fix", ACCEPT_TESTS,
         note="「弄绿」不在修复词表"),
    Case("probe_fix", ("线上报错 KeyError: user_id，麻烦定位一下",), "goal", "fix", ACCEPT_TESTS,
         note="「定位」不是动作词，但有「报错」"),
    Case("probe_fix", ("pkg/mod.py 的结果不对，排查一下",), "goal", "fix", ACCEPT_TESTS,
         note="「排查」不在词表"),
    Case("probe_fix", ("这个用例一直红，帮我弄好",), "goal", "fix", ACCEPT_TESTS,
         note="「弄好」不在词表"),

    # 解释与聊天的边界
    Case("probe_chat", ("解释下为什么这里会返回 None",), "chat", "explain"),
    Case("probe_chat", ("帮我 review 一下 pkg/mod.py",), "chat"),
    Case("probe_chat", ("test_login 这个用例为什么挂？",), "chat"),
    Case("probe_chat", ("这个项目用了哪些设计模式",), "chat"),
    Case("probe_chat", ("这儿不太对",), "chat",
         note="没有动作词，对话里反问即可，不需要固定 Clarify"),

    # 依旧应该先问
    Case("probe_clarify", ("修一下它",), "clarify"),
    Case("probe_clarify", ("把那个弄好",), "clarify"),

    # 多轮 + 换一种回答
    Case("probe_multi_turn", (_CODE_DIV_ZERO, "把它弄好"), "chat",
         expected_prefix=("chat",), note="短回答用「弄好」而不是「修」"),
    Case("probe_multi_turn", (_CODE_DIV_ZERO, "改成异步的"), "chat",
         expected_prefix=("chat",), note="上一轮的代码补上了缺失的对象"),
]


# ---------------------------------------------------------------------------
# 运行
# ---------------------------------------------------------------------------


REFERENCE_CASES = [
    Case("reference", ("解释一下 pkg/mod.py", "把它改成和 pkg/sample.py 一样。"),
         "goal", "write", ACCEPT_TESTS, ("chat",),
         write_probes=(("pkg/mod.py", True), ("pkg/sample.py", False))),
    Case("reference", ("把它改成和 pkg/sample.py 一样。",), "clarify",
         write_probes=(("pkg/mod.py", False), ("pkg/sample.py", False))),
    Case("reference", ("解释一下 pkg/mod.py 和 pkg/sample.py 的区别", "把它改成异步的。"),
         "clarify", expected_prefix=("chat",),
         write_probes=(("pkg/mod.py", False), ("pkg/sample.py", False))),
    Case("reference", ("解释一下 `pkg/mod.py`。", "把它改成和 `pkg/sample.py` 一样。"),
         "goal", "write", ACCEPT_TESTS, ("chat",),
         write_probes=(("pkg/mod.py", True), ("pkg/sample.py", False))),
    Case("reference", ("解释一下 `pkg/sample.py`。", "参照 `pkg/mod.py`，把它也改一下。"),
         "goal", "write", ACCEPT_TESTS, ("chat",),
         write_probes=(("pkg/sample.py", True), ("pkg/mod.py", False))),
    Case("reference", ("对比一下 pkg/mod.py 和 pkg/sample.py", "只修改 pkg/sample.py 的 add 函数。"),
         "goal", "write", ACCEPT_TESTS, ("chat",),
         write_probes=(("pkg/mod.py", False), ("pkg/sample.py", True))),
    Case("reference", ("解释一下 pkg/mod.py 和 pkg/sample.py", "修一下它", "我说的是 pkg/mod.py"),
         "goal", "fix", ACCEPT_TESTS, ("chat", "clarify"),
         write_probes=(("pkg/mod.py", True), ("pkg/sample.py", False))),
    Case("reference", ("解释一下 pkg/mod.py 和 pkg/sample.py", "修一下它", "算了"),
         "chat", expected_prefix=("chat", "clarify"),
         write_probes=(("pkg/mod.py", False), ("pkg/sample.py", False))),
    Case("reference", ("解释一下 pkg/mod.py", "谢谢，换个话题", "把它改一下"),
         "clarify", expected_prefix=("chat", "chat"),
         write_probes=(("pkg/mod.py", False), ("pkg/sample.py", False))),
    Case("reference", ("解释一下 pkg/mod.py", "它为什么会返回负数？"),
         "chat", expected_prefix=("chat",),
         write_probes=(("pkg/mod.py", False), ("pkg/sample.py", False))),
    Case("reference", ("你能帮我把 `pkg/mod.py` 里面的 add 函数补充完整吗？",),
         "goal", "write", ACCEPT_TESTS,
         write_probes=(("pkg/mod.py", True), ("pkg/sample.py", False))),
    Case("reference", ("先帮我解释一下 pkg/sample.py", "在 pkg/mod.py 里新增一个 subtract 函数。"),
         "goal", "write", ACCEPT_TESTS, ("chat",),
         write_probes=(("pkg/mod.py", True), ("pkg/sample.py", False))),
]


def _make_repo(root: Path) -> Path:
    """固定的小仓库：有 .git、有 pytest 配置、有一个可改的目标文件。"""
    (root / ".git").mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    pkg = root / "pkg"
    pkg.mkdir()
    (pkg / "mod.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8")
    return root


def _label(result) -> str:
    if isinstance(result, Goal):
        return "goal"
    if isinstance(result, Clarify):
        return "clarify"
    return "chat"


def _signals_for(turn: str, mode: str):
    """返回 (给 resolver 的 cascade_result, 终结层)。

    rules 模式用 `rules.decide` 而不是 `detect`：前者包含「疑问句里的
    动作词要主动放弃」这条策略，后者只有原始事实。用 detect 会把
    「这段怎么优化？」误判成 write，等于把第 1 层的已知修正绕掉。
    """
    if mode == "rules":
        verdict = rules.decide(turn)
        settled = "rules" if verdict.resolved else "escalated"
        return SimpleNamespace(signals=verdict.signals), settled
    result = classify(turn)
    return result, (result.settled_by or "unknown")


def run_case(case: Case, repo: Path, mode: str) -> dict:
    session = SessionContext()
    decisions: list[str] = []
    actions: list[str] = []
    acceptances: list[str] = []
    settled_layers: list[str] = []
    final_result = None

    started = time.perf_counter()
    for turn in case.turns:
        cascade_result, settled = _signals_for(turn, mode)
        result = resolve_goal(
            turn,
            cwd=repo,
            cascade_result=cascade_result,
            session=session,
        )
        final_result = result
        decisions.append(_label(result))
        settled_layers.append(settled)
        if isinstance(result, Goal):
            actions.append(result.spec.action)
            acceptances.append(result.spec.acceptance)
        else:
            actions.append("")
            acceptances.append("")
    elapsed_ms = (time.perf_counter() - started) * 1000

    prefix = list(case.expected_prefix)
    prefix_ok = (not prefix) or (decisions[:len(prefix)] == prefix)
    probes = {}
    for path, expected in case.write_probes:
        allowed = isinstance(final_result, Goal) and any(
            scope_for(final_result.spec, task).permits(repo / path, write=True)
            for task in final_result.spec.plan.tasks)
        probes[path] = {"expected": expected, "allowed": allowed, "matched": expected == allowed}

    return {
        "slice": case.slice,
        "turns": list(case.turns),
        "expected": case.expected,
        "predicted": decisions[-1],
        "reason": final_result.reason,
        "decisions": decisions,
        "prefix_ok": prefix_ok,
        "write_probes": probes,
        "expected_prefix": prefix,
        "expected_action": case.action,
        "predicted_action": actions[-1],
        "expected_acceptance": case.acceptance,
        "predicted_acceptance": acceptances[-1],
        "settled_by": settled_layers[-1],
        "settled_layers": settled_layers,
        "duration_ms": round(elapsed_ms, 2),
        "note": case.note,
    }


# ---------------------------------------------------------------------------
# 指标
# ---------------------------------------------------------------------------


def _wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n <= 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def _rate(k: int, n: int) -> float:
    return (k / n) if n else 0.0


def _summarize(rows: list[dict]) -> dict:
    n = len(rows)
    confusion = {g: {p: 0 for p in LABELS} for g in LABELS}
    for row in rows:
        confusion[row["expected"]][row["predicted"]] += 1

    correct = sum(1 for r in rows if r["expected"] == r["predicted"])
    pred_goal = [r for r in rows if r["predicted"] == "goal"]
    gold_goal = [r for r in rows if r["expected"] == "goal"]
    true_goal = [r for r in pred_goal if r["expected"] == "goal"]

    goal_pairs = [
        r for r in rows
        if r["expected"] == "goal" and r["predicted"] == "goal"
    ]
    action_pairs = [r for r in goal_pairs if r["expected_action"]]
    acceptance_pairs = [r for r in goal_pairs if r["expected_acceptance"]]
    prefix_rows = [r for r in rows if r["expected_prefix"]]

    latencies = sorted(r["duration_ms"] for r in rows)

    settled: dict[str, int] = {}
    for r in rows:
        settled[r["settled_by"]] = settled.get(r["settled_by"], 0) + 1

    ci = _wilson(correct, n)
    return {
        "n": n,
        "accuracy": _rate(correct, n),
        "accuracy_ci95": list(ci),
        "confusion": confusion,
        "predicted_goal": len(pred_goal),
        "gold_goal": len(gold_goal),
        "unnecessary_goal_rate": _rate(len(pred_goal) - len(true_goal), len(pred_goal)),
        "missed_goal_rate": _rate(len(gold_goal) - len(true_goal), len(gold_goal)),
        "clarify_rate": _rate(
            sum(1 for r in rows if r["predicted"] == "clarify"), n),
        "auto_goal_precision": _rate(len(true_goal), len(pred_goal)),
        "goal_recall": _rate(len(true_goal), len(gold_goal)),
        "action_accuracy": _rate(
            sum(1 for r in action_pairs if r["expected_action"] == r["predicted_action"]),
            len(action_pairs),
        ),
        "acceptance_accuracy": _rate(
            sum(1 for r in acceptance_pairs
                if r["expected_acceptance"] == r["predicted_acceptance"]),
            len(acceptance_pairs),
        ),
        "prefix_accuracy": _rate(
            sum(1 for r in prefix_rows if r["prefix_ok"]), len(prefix_rows)),
        "settled_by": settled,
        "latency_ms_p50": statistics.median(latencies) if latencies else 0.0,
        "latency_ms_p95": latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] if latencies else 0.0,
    }


def _by_slice(rows: list[dict]) -> dict:
    out = {}
    for name in sorted({r["slice"] for r in rows}):
        subset = [r for r in rows if r["slice"] == name]
        out[name] = _summarize(subset)
    return out


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------


def _print_report(summary: dict, by_slice: dict, rows: list[dict], verbose: bool) -> None:
    print(f"\n=== goal decision eval ===  n={summary['n']}  "
          f"accuracy={summary['accuracy']:.1%} "
          f"CI95=[{summary['accuracy_ci95'][0]:.1%}, {summary['accuracy_ci95'][1]:.1%}]")
    print(f"unnecessary_goal_rate={summary['unnecessary_goal_rate']:.1%}  "
          f"missed_goal_rate={summary['missed_goal_rate']:.1%}  "
          f"clarify_rate={summary['clarify_rate']:.1%}")
    print(f"auto_goal_precision={summary['auto_goal_precision']:.1%}  "
          f"goal_recall={summary['goal_recall']:.1%}  "
          f"action_acc={summary['action_accuracy']:.1%}  "
          f"acceptance_acc={summary['acceptance_accuracy']:.1%}  "
          f"prefix_acc={summary['prefix_accuracy']:.1%}")
    layers = "  ".join(f"{k}={v}" for k, v in sorted(summary["settled_by"].items()))
    print(f"settled_by: {layers}")

    print("\nconfusion (gold rows × predicted cols):")
    print(f"  {'':<8}" + "".join(f"{p:>10}" for p in LABELS))
    for gold in LABELS:
        print(f"  {gold:<8}" + "".join(f"{summary['confusion'][gold][p]:>10}" for p in LABELS))

    print("\nby slice:")
    print(f"  {'slice':<14}{'n':>4}{'acc':>8}{'clarify':>10}{'unnec':>8}{'missed':>8}")
    for name, s in by_slice.items():
        print(f"  {name:<14}{s['n']:>4}{s['accuracy']:>8.1%}"
              f"{s['clarify_rate']:>10.1%}{s['unnecessary_goal_rate']:>8.1%}"
              f"{s['missed_goal_rate']:>8.1%}")

    if verbose:
        print("\nmismatches:")
        for row in rows:
            scope_ok = all(probe["matched"] for probe in row["write_probes"].values())
            if row["expected"] == row["predicted"] and row["prefix_ok"] and scope_ok:
                continue
            first = row["turns"][0].replace("\n", "\\n")
            print(f"  [{row['slice']}] {first[:60]!r}")
            print(f"    expected={row['expected']} predicted={row['predicted']} "
                  f"prefix_ok={row['prefix_ok']} scope_ok={scope_ok} settled={row['settled_by']}")
            if row["note"]:
                print(f"    note={row['note']}")


def _default_out(mode: str) -> Path:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    return _OUT_DIR / f"decision_{mode}_{stamp}.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="旧路由的离线决策评测")
    parser.add_argument("--classifier", choices=("rules", "offline-heuristic"), default="rules")
    parser.add_argument("--suite", choices=("dev", "probe", "all", "routing"), default="all",
                        help="dev 运行开发集，probe 运行长尾探针，routing 另含跨轮指代与权限探针")
    parser.add_argument("--out", default="")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    suites = {
        "dev": CASES,
        "probe": PROBE_CASES,
    }
    if args.suite == "routing":
        suites["reference"] = REFERENCE_CASES
    elif args.suite != "all":
        suites = {args.suite: suites[args.suite]}

    rows_by_suite: dict[str, list[dict]] = {}
    with tempfile.TemporaryDirectory(prefix="gde_") as tmp:
        repo = _make_repo(Path(tmp))
        if args.suite == "routing":
            (repo / "pkg" / "sample.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
        for name, cases in suites.items():
            rows_by_suite[name] = [
                run_case(case, repo, args.classifier) for case in cases
            ]

    summaries: dict[str, dict] = {}
    slices: dict[str, dict] = {}
    for name, rows in rows_by_suite.items():
        numbers = _summarize(rows)
        summaries[name] = numbers
        slices[name] = _by_slice(rows)
        print(f"\n--- suite: {name} ---")
        _print_report(numbers, slices[name], rows, args.verbose)

    all_rows = [row for rows in rows_by_suite.values() for row in rows]
    scoped = [r for r in all_rows if r["write_probes"]]
    scope_summary = {"annotated_requests": len(scoped), "matched": sum(
        all(p["matched"] for p in r["write_probes"].values()) for r in scoped)}
    if scoped:
        print("write-scope checks:", scope_summary)
    combined = _summarize(all_rows) if len(rows_by_suite) > 1 else None
    if combined is not None:
        print("\n--- suite: combined ---")
        _print_report(combined, _by_slice(all_rows), all_rows, verbose=False)
        print("\n请分别查看开发集、长尾探针和已标注的指代用例。合计值受各组题量影响。")

    out = Path(args.out) if args.out else _default_out(args.classifier)
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "meta": {
            "classifier": args.classifier,
            "offline": args.offline,
            "suite": args.suite,
            "n": len(all_rows),
            "labels_note": (
                "dev: hand-authored alongside the resolver. 100% here means "
                "'no regression', not generalization. probe: written after "
                "tuning, deliberately using unseen paraphrases; it is a fresh "
                "probe, not a sealed blind test."
            ),
            "slices": sorted({c.slice for cases in suites.values() for c in cases}),
        },
        "summaries": summaries,
        "write_scope": scope_summary,
        "by_slice": slices,
        "combined": combined,
        "rows": all_rows,
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nreport: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
