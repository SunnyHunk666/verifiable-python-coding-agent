"""基线 / 对比工具链的单元测试。

这两件东西直接决定对外报的数字，所以单独锁住：
  ① extract_code —— 把模型输出变成文件内容。提取失败不能算成「修错了」，
     否则基线会被压低，差值就虚高。
  ② load_progress_reports —— --resume 后的报告不能只剩后半截
     （分母悄悄变小会让 pass rate 失真）。
  ③ compare —— Wilson 区间与精确 McNemar 的已知值。

全部不发请求、不跑 agent。
"""

from __future__ import annotations

import json

import compare
import run_baseline
import run_eval


# ---------------------------------------------------------------------------
# ① 输出提取
# ---------------------------------------------------------------------------

def test_extract_fenced_python_prefers_longest_valid_block():
    text = (
        "先说明一下思路：\n"
        "```python\nx = 1\n```\n"
        "```python\ndef add(a, b):\n    return a + b\n```\n"
    )
    code, how = run_baseline.extract_code(text)
    assert how == "fenced"
    assert "def add" in code
    assert "x = 1" not in code


def test_extract_python_tagged_diff_is_routed_to_diff():
    text = (
        "```python\n"
        "--- a/mod.py\n"
        "+++ b/mod.py\n"
        "@@ -1 +1 @@\n"
        "-x = 1\n"
        "+x = 2\n"
        "```\n"
    )
    code, how = run_baseline.extract_code(text)
    assert how == "diff"
    assert "--- a/mod.py" in code


def test_extract_diff_block_without_language():
    text = "```diff\n--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-a\n+b\n```"
    assert run_baseline.extract_code(text)[1] == "diff"


def test_extract_plain_python_without_fence():
    text = "import os\n\ndef f():\n    return os.sep\n"
    code, how = run_baseline.extract_code(text)
    assert how == "plain"
    assert code.startswith("import os")


def test_extract_returns_none_for_prose():
    code, how = run_baseline.extract_code("我建议你把这里的判断反过来。")
    assert code is None
    assert how == "none"


def test_extract_empty_output():
    assert run_baseline.extract_code("") == (None, "none")


# ② --resume 合并 ------------------------------------------------------------

def test_load_progress_reports_dedupes_and_keeps_task_order(tmp_path):
    progress = tmp_path / "progress.jsonl"
    rows = [
        {"task_id": "b", "passed": False, "steps": 1, "trace_steps": 0},
        {"task_id": "a", "passed": True, "steps": 2, "trace_steps": 1},
        {"task_id": "a", "passed": True, "steps": 9, "trace_steps": 4},  # 后写覆盖
        {"task_id": "other", "passed": True},                            # 不在本轮
    ]
    progress.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\nnot-json\n",
        encoding="utf-8",
    )

    loaded = run_eval.load_progress_reports(progress, ["a", "b"])

    assert [r.task_id for r in loaded] == ["a", "b"]
    assert loaded[0].steps == 9
    assert loaded[1].passed is False
    assert all(isinstance(r.trace, list) for r in loaded)


def test_load_progress_reports_missing_file(tmp_path):
    assert run_eval.load_progress_reports(tmp_path / "nope.jsonl", ["a"]) == []


def test_select_tasks_filters_to_requested_ids():
    all_generated = [t.id for t in run_eval.load_generated_tasks()]
    picked = all_generated[:3]

    tasks = run_eval._select_tasks(picked, include_generated=True)

    assert [t.id for t in tasks] == picked


# ---------------------------------------------------------------------------
# ③ 统计
# ---------------------------------------------------------------------------

def test_wilson_ci_matches_known_value():
    lo, hi = compare.wilson_ci(31, 58)
    assert abs(lo - 0.408) < 0.002
    assert abs(hi - 0.657) < 0.002


def test_mcnemar_exact_known_values():
    assert abs(compare.mcnemar_exact(20, 3) - 0.000488) < 1e-6
    assert compare.mcnemar_exact(5, 4) == 1.0
    assert compare.mcnemar_exact(0, 0) == 1.0


def _report(tasks: dict[str, bool]) -> dict:
    return {
        "path": "synthetic",
        "meta": {},
        "tasks": {
            task_id: {
                "task_id": task_id,
                "passed": passed,
                "outcome": "done",
                "meta": {"difficulty": "easy"},
                "tokens_input": 100,
                "tokens_output": 50,
                "duration_s": 10.0,
                "steps": 2,
                "tool_calls": 1,
            }
            for task_id, passed in tasks.items()
        },
    }


def test_compare_pairs_only_shared_tasks():
    baseline = _report({"a": False, "b": True, "c": False})
    agent = _report({"a": True, "b": True, "d": True})

    result = compare.compare(baseline, agent)

    assert result["n_paired"] == 2
    assert result["baseline"]["pass"] == 1
    assert result["agent"]["pass"] == 2
    assert result["mcnemar"]["baseline_fail_agent_pass"] == 1
    assert result["mcnemar"]["baseline_pass_agent_fail"] == 0
    assert result["delta_pp"] == 50.0


def test_compare_reports_goal_refeed_and_nudges():
    """收工提醒 A/B 的主指标：被重喂的题数、平均迭代数、提醒次数。

    只比 pass rate 会漏掉这条改动真正要治的东西 —— 它治的是浪费，
    通过率可能一动不动。所以这几项必须出现在对比结果里。
    """
    baseline = _report({"a": True, "b": True, "c": False})
    agent = _report({"a": True, "b": True, "c": False})
    for task_id, iters, nudges in (("a", 1, 0), ("b", 3, 2), ("c", 2, 1)):
        baseline["tasks"][task_id]["iterations"] = iters
        # 打开提醒后同样的题只需要 1 轮（提醒当场让它收工）
        agent["tasks"][task_id]["iterations"] = 1
        agent["tasks"][task_id]["completion_nudges"] = nudges

    result = compare.compare(baseline, agent)

    assert result["baseline"]["tasks_refed"] == 2
    assert result["agent"]["tasks_refed"] == 0
    assert result["baseline"]["tasks_refed_3plus"] == 1   # b 是 3 轮
    assert result["agent"]["tasks_refed_3plus"] == 0
    assert result["baseline"]["avg_iterations"] == 2.0
    assert result["agent"]["avg_iterations"] == 1.0
    assert result["agent"]["completion_nudges"] == 3
    assert result["baseline"]["completion_nudges"] == 0


def test_compare_avg_steps_excludes_partial_reports():
    """两臂对比的 avg_steps 也不能把超时占位 0 算进去。

    如果只修 summarize 而漏了 compare，臂间比较仍会被「谁超时多」
    带着走 —— 那是一道与能力无关的偏差。
    """
    baseline = _report({"a": True, "b": True})
    agent = _report({"a": True, "b": True})
    agent["tasks"]["a"]["steps"] = 10
    agent["tasks"]["b"]["steps"] = 0
    agent["tasks"]["b"]["meta"]["metrics_partial"] = True

    result = compare.compare(baseline, agent)

    assert result["agent"]["avg_steps"] == 10.0


def test_compare_raises_without_overlap():
    import pytest

    with pytest.raises(SystemExit):
        compare.compare(_report({"a": True}), _report({"b": True}))


# ---------------------------------------------------------------------------
# 重跑合并
# ---------------------------------------------------------------------------

def test_merge_prefers_retry_with_usage_and_keeps_every_task():
    import merge_runs

    base = [
        {"task_id": "a", "passed": False, "outcome": "timeout", "tokens_input": 0},
        {"task_id": "b", "passed": True, "outcome": "done", "tokens_input": 500},
        {"task_id": "c", "passed": False, "outcome": "done", "tokens_input": 300},
    ]
    overlay = [
        {"task_id": "a", "passed": True, "outcome": "done", "tokens_input": 700},
        {"task_id": "c", "passed": False, "outcome": "timeout", "tokens_input": 0},
        {"task_id": "d", "passed": True, "outcome": "done", "tokens_input": 900},
    ]

    merged, info = merge_runs.merge(base, overlay)

    assert [r["task_id"] for r in merged] == ["a", "b", "c"]   # 不引入 d、不丢任务
    assert merged[0]["passed"] is True                        # 重跑有 token → 覆盖
    assert merged[2]["tokens_input"] == 300                   # 重跑又超时 → 保留原记录
    assert info["replaced"] == ["a"]
    assert info["retry_without_usage"] == ["c"]


def test_merge_include_unmatched_appends_shard_tasks():
    """分片合并要并集：overlay 里 base 没有的任务必须留下，否则分母缺一块。"""
    import merge_runs

    base = [{"task_id": "a", "passed": True, "tokens_input": 10}]
    overlay = [{"task_id": "b", "passed": False, "tokens_input": 20}]

    merged, info = merge_runs.merge(base, overlay, include_unmatched=True)

    assert [r["task_id"] for r in merged] == ["a", "b"]
    assert info["added"] == ["b"]


def test_merge_default_still_drops_unmatched():
    """默认语义不能变：重跑叠加时引入新任务会改分母。"""
    import merge_runs

    merged, info = merge_runs.merge(
        [{"task_id": "a", "passed": True, "tokens_input": 10}],
        [{"task_id": "b", "passed": False, "tokens_input": 20}],
    )

    assert [r["task_id"] for r in merged] == ["a"]
    assert info["added"] == []


def test_merge_main_keeps_base_settings(tmp_path):
    """合并后的报告必须保留原报告的 settings。

    对比脚本用 summary.settings 判断两臂的模型/thinking 是否一致；
    合并时丢了它，报告上就变成「未记录」，配置不一致也查不出来。
    """
    import json as _json

    import merge_runs

    base = tmp_path / "base.json"
    base.write_text(_json.dumps({
        "summary": {"settings": {"model": "deepseek-flash", "thinking": "disabled"}},
        "tasks": [{"task_id": "a", "passed": False, "outcome": "timeout"}],
    }), encoding="utf-8")
    overlay = tmp_path / "overlay.json"
    overlay.write_text(_json.dumps({
        "tasks": [{"task_id": "a", "passed": True, "outcome": "done",
                   "tokens_input": 100}],
    }), encoding="utf-8")
    out = tmp_path / "merged.json"

    merge_runs.main([str(base), str(overlay), "-o", str(out)])

    summary = _json.loads(out.read_text(encoding="utf-8"))["summary"]
    assert summary["settings"] == {"model": "deepseek-flash", "thinking": "disabled"}


def test_merge_keeps_merged_from_so_traces_stay_findable(tmp_path):
    """合并报告必须保留 merged_from —— 否则轨迹体检无从下手。

    分片合并出来的报告横跨多个 run_id，每条记录的轨迹在不同目录；
    再叠加一次重跑之后，如果 meta 只剩 {mode, n_tasks, sources}，
    `check_traces.py` 连去哪儿找都不知道，只能人工逐个 --traces-dir。
    而那一步最容易被跳过，跳过的代价是「报告和轨迹对不对得上」没人验。
    """
    import json as _json

    import merge_runs

    base = tmp_path / "base.json"
    base.write_text(_json.dumps({
        "meta": {"mode": "merged", "merged_from": [
            {"path": "shard0.json", "traces_dir": "D:/traces/s0"},
            {"path": "shard1.json", "traces_dir": "D:/traces/s1"},
        ]},
        "tasks": [{"task_id": "a", "passed": False, "outcome": "timeout"}],
    }), encoding="utf-8")
    overlay = tmp_path / "overlay.json"
    overlay.write_text(_json.dumps({
        "tasks": [{"task_id": "a", "passed": True, "tokens_input": 10}],
    }), encoding="utf-8")
    out = tmp_path / "merged.json"

    merge_runs.main([str(base), str(overlay), "-o", str(out)])

    meta = _json.loads(out.read_text(encoding="utf-8"))["meta"]
    assert [s["traces_dir"] for s in meta["merged_from"]] == ["D:/traces/s0",
                                                             "D:/traces/s1"]


def test_merge_records_which_run_a_retried_task_came_from():
    """重跑覆盖进来的记录必须带自己的 traces_dir。

    同一题在原始 run 和重跑 run 里各有一份同名 trace 文件。合并后的报告
    如果不知道该去哪儿找，就会读到另一份 —— 体检脚本会把「读错文件」
    报成「落盘少记」（10371 / 11160 实测都踩过）。
    没被覆盖的记录则不能乱加这个字段。
    """
    import merge_runs

    base = [
        {"task_id": "a", "passed": False, "tokens_input": 0},
        {"task_id": "b", "passed": True, "tokens_input": 100},
    ]
    overlay = [{"task_id": "a", "passed": True, "tokens_input": 200}]

    merged, _ = merge_runs.merge(base, overlay, overlay_traces_dir="D:/traces/retry")

    by_id = {r["task_id"]: r for r in merged}
    assert by_id["a"]["traces_dir"] == "D:/traces/retry"
    assert "traces_dir" not in by_id["b"]
