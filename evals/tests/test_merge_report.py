"""merge_report.stats 的汇总口径。

分片合并会重新计算汇总。如果只修了 metrics.summarize 而漏了这里，
partial 报告（超时题 steps=0 是占位值）会重新进入分母，
合并后的报告又把偏差加回来。
"""

import merge_report


def test_stats_excludes_partial_steps():
    rows = [
        {"task_id": "a", "passed": True, "steps": 10, "meta": {}},
        {"task_id": "b", "passed": True, "steps": 20, "meta": {}},
        {"task_id": "c", "passed": False, "steps": 0,
         "meta": {"metrics_partial": True}},
    ]
    s = merge_report.stats(rows)
    assert s["avg_steps"] == 15.0
    assert s["steps_measured_tasks"] == 2
    assert s["steps_unmeasured_tasks"] == 1


def test_stats_all_partial_has_no_avg():
    """全是 partial 时返回 None —— 不能让格式化代码把它读成 0.0。"""
    rows = [
        {"task_id": "a", "passed": False, "steps": 0,
         "meta": {"metrics_partial": True}},
    ]
    s = merge_report.stats(rows)
    assert s["avg_steps"] is None
    assert s["steps_measured_tasks"] == 0
    assert s["steps_unmeasured_tasks"] == 1
