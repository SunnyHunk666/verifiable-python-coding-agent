"""决策日志的契约测试：可回放、可脱敏、坏了不拖累对话。

这三件事任何一件静默失效，线上排障就会退化成「看日志猜」：

  1. 事件字段必须齐全且能 JSON 序列化 —— 缺字段的日志等于没有；
  2. 密钥不能进日志 —— 一次调试不该把 .env 泄到磁盘；
  3. recorder 抛异常不能影响用户 —— 日志是旁路。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from evals.legacy_goal_fixtures import Goal, resolve_goal
from intent.signals import detect
from telemetry.decision_log import (
    SCHEMA_VERSION,
    DecisionEvent,
    JsonlRecorder,
    NullRecorder,
    build_event,
    input_hash,
    redact,
)


def _cascade(text: str):
    return SimpleNamespace(
        signals=detect(text),
        trail=[("rules", "decided"), ("fast_model", "skipped")],
        settled_by="rules",
    )


def test_redact_removes_common_secret_shapes():
    text = (
        "key=sk-abcdefghijklmnop token: abcdef123456 "
        "AKIAABCDEFGHIJKLMNOP password=hunter2"
    )
    cleaned = redact(text)

    assert "sk-abcdefghijklmnop" not in cleaned
    assert "abcdef123456" not in cleaned
    assert "AKIAABCDEFGHIJKLMNOP" not in cleaned
    assert "hunter2" not in cleaned
    assert "[REDACTED]" in cleaned


def test_input_hash_is_stable_and_short():
    first = input_hash("修一下 pkg/mod.py")
    assert first == input_hash("修一下 pkg/mod.py")
    assert first != input_hash("修一下 utils.py")
    assert len(first) == 16


def test_build_event_has_schema_and_no_full_text():
    text = "修一下 pkg/mod.py 的 bug，key=sk-abcdefghijklmnop"
    result = resolve_goal(
        text,
        cascade_result=_cascade(text),
        cwd=".",
        recorder=NullRecorder(),
        decision_id="fixed-id",
    )
    event = build_event(
        text,
        _cascade(text),
        result,
        cwd=".",
        transport="test",
        session_id="s1",
        decision_id="fixed-id",
        latency_ms=1.25,
    )
    payload = event.to_dict()

    assert isinstance(event, DecisionEvent)
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["decision"] in {"goal", "clarify", "chat"}
    assert payload["signals"]["action"] == "fix"
    assert payload["latency_ms"] == 1.25
    assert "sk-abcdefghijklmnop" not in payload["input_preview"]
    assert len(payload["input_preview"]) <= 240
    # 只存哈希和截断预览，不存完整原文。
    assert text not in json.dumps(payload, ensure_ascii=False)


def test_jsonl_recorder_appends_one_valid_line_per_event(tmp_path):
    path = tmp_path / "decisions.jsonl"
    recorder = JsonlRecorder(path)
    text = "帮我修一下 pkg/mod.py"

    for index in range(2):
        result = resolve_goal(
            text,
            cascade_result=_cascade(text),
            cwd=".",
            recorder=NullRecorder(),
            decision_id=f"id-{index}",
        )
        recorder.record(build_event(
            text, _cascade(text), result,
            cwd=".", transport="test", session_id="s",
            decision_id=f"id-{index}", latency_ms=0.1,
        ))

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    events = [json.loads(line) for line in lines]
    assert [event["decision_id"] for event in events] == ["id-0", "id-1"]
    assert all(event["schema_version"] == SCHEMA_VERSION for event in events)


def test_resolver_survives_a_broken_recorder():
    class Broken:
        def record(self, event):
            raise RuntimeError("disk full")

    result = resolve_goal(
        "帮我修一下 pkg/mod.py 的 bug",
        cascade_result=_cascade("帮我修一下 pkg/mod.py 的 bug"),
        cwd=".",
        recorder=Broken(),
    )

    assert isinstance(result, Goal)
    assert result.decision_id


def test_resolver_returns_the_same_decision_id_it_logs():
    captured = []

    class Capture:
        def record(self, event):
            captured.append(event)

    result = resolve_goal(
        "解释一下这段代码",
        cascade_result=_cascade("解释一下这段代码"),
        cwd=".",
        recorder=Capture(),
        decision_id="explicit-id",
    )

    assert result.decision_id == "explicit-id"
    assert captured[0].decision_id == "explicit-id"
    assert captured[0].transport == "unknown"
    assert captured[0].decision == "chat"