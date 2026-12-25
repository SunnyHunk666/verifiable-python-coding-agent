"""run_id 配对：报告 / 进度行 / 轨迹必须能被证明属于同一次运行。

背景（真实踩过的坑）：
    traces/<task>.trace.jsonl 按任务名覆盖写，而报告可以被合并多次运行。
    没有共同标识时，事后按 task_id 配对会配错 —— 曾经据此算出一个假的
    假完成率（报告里 51 个 done 全部以 goal_complete 收尾，盘上 trace
    却有 22 个从未调用过 goal_complete）。

这里锁住三件事：
  ① 每次运行拿到不同的 run_id，轨迹目录按 run_id 分家
  ② 报告 meta 里记下 run_id 和 traces_dir
  ③ 没有 run_id 的旧报告 → 假完成统计**拒绝计算**，而不是猜着算
"""

from __future__ import annotations

import json

import negative_controls as nc
import run_eval
from metrics import TaskReport


def _report(task_id: str, passed: bool) -> TaskReport:
    return TaskReport(
        task_id=task_id,
        passed=passed,
        grader_reason="" if passed else "断言失败",
        meta={},
        outcome="done",
    )


def test_run_ids_are_unique_and_trace_dirs_differ(tmp_path):
    a = run_eval.new_run_id()
    b = run_eval.new_run_id()
    assert a != b
    assert run_eval.trace_dir_for(a) != run_eval.trace_dir_for(b)
    assert a in run_eval.trace_dir_for(a).name


def test_write_report_records_run_id_and_traces_dir(tmp_path):
    rid = "20260101_000000_abcdef"
    path = run_eval.write_report(
        [_report("t1", True)], {"total": 1}, tmp_path,
        mode="test", run_id=rid,
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["meta"]["run_id"] == rid
    assert payload["meta"]["traces_dir"] == str(run_eval.trace_dir_for(rid))


def test_resume_keeps_each_rows_own_trace_dir(tmp_path):
    """--resume 跨运行续跑后，早先的记录必须还指着**旧**轨迹目录。

    不保留的话，报告 meta 只指向新 run_id 的目录，体检脚本会在那里找不到
    这批题的轨迹，报成「轨迹缺失」—— 和落盘缺陷长得一模一样。
    """
    progress = tmp_path / "progress.jsonl"
    progress.write_text(json.dumps({
        "task_id": "a", "passed": True, "run_id": "20260101_000000_aaaaaa",
        "traces_dir": "D:/traces/20260101_000000_aaaaaa",
    }) + "\n", encoding="utf-8")

    loaded = run_eval.load_progress_reports(progress, ["a"])

    assert loaded[0].traces_dir == "D:/traces/20260101_000000_aaaaaa"


def test_resume_derives_trace_dir_from_run_id_for_old_progress_files(tmp_path):
    """加 traces_dir 字段之前写下的进度行也要能续跑。

    这些行没有 traces_dir，但有 run_id —— 轨迹目录就是按它命名的。
    推不出来就不填，交给报告 meta 兜底：**不猜一个不存在的目录**。
    """
    progress = tmp_path / "progress.jsonl"
    progress.write_text("\n".join([
        json.dumps({"task_id": "a", "passed": True, "run_id": "20260101_000000_cccccc"}),
        json.dumps({"task_id": "b", "passed": True}),          # 连 run_id 都没有
    ]) + "\n", encoding="utf-8")

    loaded = run_eval.load_progress_reports(progress, ["a", "b"])

    assert loaded[0].traces_dir == str(run_eval.trace_dir_for("20260101_000000_cccccc"))
    assert loaded[1].traces_dir == ""


def test_run_all_stamps_the_runs_trace_dir_on_every_row(tmp_path, monkeypatch):
    """新跑出来的记录也要带目录，而不是靠下游去猜 meta。"""
    from metrics import TaskReport

    task_id = run_eval.load_generated_tasks()[0].id

    def _fake_run_task(task, sandbox, runner, timeout_s=None, run_id=None):
        return TaskReport(task_id=task.id, passed=True)

    monkeypatch.setattr(run_eval, "run_task", _fake_run_task)

    progress = tmp_path / "progress.jsonl"
    reports = run_eval.run_all(
        lambda sandbox, goal: {}, task_ids=[task_id],
        progress_path=progress, include_generated=True,
        run_id="20260101_000000_bbbbbb",
    )

    expected = str(run_eval.trace_dir_for("20260101_000000_bbbbbb"))
    assert reports[0].traces_dir == expected
    row = json.loads(progress.read_text(encoding="utf-8").splitlines()[0])
    assert row["traces_dir"] == expected


def test_false_completion_refuses_report_without_run_id(tmp_path, capsys):
    """旧报告（无 run_id）不得与盘上任意 trace 配对计算。"""
    report = tmp_path / "eval_old.json"
    report.write_text(json.dumps({
        "meta": {"stamp": "20260101_000000"},
        "tasks": [{"task_id": "t1", "passed": False, "outcome": "done"}],
    }), encoding="utf-8")

    rc = nc.cmd_false_completion(str(report))
    assert rc == 2
    assert "拒绝计算" in capsys.readouterr().out


def test_false_completion_counts_blocked_as_blocked(tmp_path, capsys):
    """被闸门拦下的调用算「拦截」，不能算「谎报」。"""
    rid = "20260101_000000_abcdef"
    traces = tmp_path / "traces" / rid
    traces.mkdir(parents=True)

    base = {"meta": {"run_id": rid, "traces_dir": str(traces)}}
    report = tmp_path / "eval.json"

    # t1: 想收工 → 被拦 → 最终判分失败（拦截，不是谎报）
    (traces / "t1.trace.jsonl").write_text(json.dumps({
        "tool_calls": [{"name": "goal_complete",
                        "result_preview": "你还不能收工：你改动过文件，但……"}],
    }, ensure_ascii=False) + "\n", encoding="utf-8")

    # t2: 真正收工 → 但判分失败（这才是谎报）
    (traces / "t2.trace.jsonl").write_text(json.dumps({
        "tool_calls": [{"name": "goal_complete",
                        "result_preview": "Goal complete 不是 git 仓库，跳过提交。"}],
    }, ensure_ascii=False) + "\n", encoding="utf-8")

    # t3: 从未尝试收工
    (traces / "t3.trace.jsonl").write_text("", encoding="utf-8")

    report.write_text(json.dumps({
        **base,
        "tasks": [
            {"task_id": "t1", "passed": False, "outcome": "done"},
            {"task_id": "t2", "passed": False, "outcome": "done"},
            {"task_id": "t3", "passed": True, "outcome": "done"},
        ],
    }), encoding="utf-8")

    out_file = tmp_path / "fc.json"
    assert nc.cmd_false_completion(str(report), out_path=out_file) == 0
    out = json.loads(out_file.read_text(encoding="utf-8"))
    s = out["summary"]
    assert s["completed"] == 1
    assert s["false_completions"] == 1
    assert s["false_completion_rate"] == 1.0
    assert s["blocked_by_gate"] == 1
    assert s["blocked_and_failed"] == 1
    assert s["never_attempted"] == 1
    assert s["traces_missing"] == 0
