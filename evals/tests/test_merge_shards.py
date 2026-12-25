"""分片报告合并（evals/merge_shards.py）。

为什么这组测试值得写：合并是**分母**的唯一来源。分片里少并一片、或同一片
被并两次，通过率会变，而报告上不会有任何异常 —— 只有分母悄悄错了。
现有两个合并工具都不适用（一个剔除零 token 记录、一个要求任务集相同），
所以这个脚本自己必须把「取并集」和「不许重叠」两件事都锁住。
"""

from __future__ import annotations

import json

import pytest

from evals.merge_shards import load_shard, merge, to_report
from evals.metrics import TaskReport, summarize
from evals.run_eval import write_report


def _shard(tmp_path, name, reports, *, settings=None, run_id="run-x"):
    d = tmp_path / name
    summary = summarize(reports)
    if settings is not None:
        summary["settings"] = settings
    return write_report(reports, summary, d, mode="real", run_id=run_id)


def _r(tid, passed=True, **kw):
    return TaskReport(task_id=tid, passed=passed, **kw)


def test_disjoint_shards_are_unioned_not_deduplicated(tmp_path):
    a = _shard(tmp_path, "s0", [_r("t1"), _r("t2")])
    b = _shard(tmp_path, "s1", [_r("t3", passed=False)])
    payload = merge([a, b], tmp_path / "out.json")

    assert payload["meta"]["n_tasks"] == 3
    assert [t["task_id"] for t in payload["tasks"]] == ["t1", "t2", "t3"]
    assert payload["summary"]["task_pass_rate"] == pytest.approx(2 / 3)
    assert len(payload["meta"]["merged_from"]) == 2


def test_overlap_is_refused(tmp_path):
    """同一题跑两遍 → 分母和通过率都会被改，而且事后看不出来。"""
    a = _shard(tmp_path, "s0", [_r("t1"), _r("t2")])
    b = _shard(tmp_path, "s1", [_r("t2"), _r("t3")])
    with pytest.raises(SystemExit) as exc:
        merge([a, b], tmp_path / "out.json")
    assert "t2" in str(exc.value)


def test_new_fields_survive_the_round_trip(tmp_path):
    """合并只该重算汇总，不该把新加的过程字段清零。"""
    a = _shard(tmp_path, "s0", [
        _r("t1", stall_nudges=2, completion_nudges=1, iterations=3,
           tokens_cache_hit=100, tokens_cache_miss=10, llm_calls=5),
    ])
    payload = merge([a], tmp_path / "out.json")
    t = payload["tasks"][0]
    assert (t["stall_nudges"], t["completion_nudges"], t["iterations"]) == (2, 1, 3)
    assert payload["summary"]["completion_nudges"] == 1


def test_trace_is_collapsed_but_counted(tmp_path):
    a = _shard(tmp_path, "s0", [_r("t1", trace=[{"seq": 1}, {"seq": 2}])])
    payload = merge([a], tmp_path / "out.json")
    t = payload["tasks"][0]
    assert "trace" not in t
    assert t["trace_steps"] == 2


def test_unknown_field_is_refused(tmp_path):
    """报告格式变了却静默丢字段，等于把数据悄悄清零。"""
    with pytest.raises(ValueError):
        to_report({"task_id": "t1", "passed": True, "trace_steps": 0,
                   "brand_new_metric": 7})


def test_mismatched_settings_are_flagged(tmp_path):
    """各片开关不同（比如一片开了收工提醒）→ 合起来不是可比的基线。"""
    a = _shard(tmp_path, "s0", [_r("t1")], settings={"completion_nudge": "off"})
    b = _shard(tmp_path, "s1", [_r("t2")], settings={"completion_nudge": "on"})
    payload = merge([a, b], tmp_path / "out.json")
    assert payload["summary"].get("settings_mismatch") is True


def test_identical_settings_are_kept(tmp_path):
    a = _shard(tmp_path, "s0", [_r("t1")], settings={"completion_nudge": "off"})
    b = _shard(tmp_path, "s1", [_r("t2")], settings={"completion_nudge": "off"})
    payload = merge([a, b], tmp_path / "out.json")
    assert "settings_mismatch" not in payload["summary"]
    assert payload["summary"]["settings"]["completion_nudge"] == "off"


def test_load_shard_rejects_other_json(tmp_path):
    p = tmp_path / "other.json"
    p.write_text(json.dumps({"hello": 1}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_shard(p)
