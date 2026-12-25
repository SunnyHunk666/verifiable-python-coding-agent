"""Offline integration checks for runtime memory callbacks."""

from agent.runtime.builder import _build_agent
from agent.runtime.chat_node import ChatNode
from core.memory import KEEP_MESSAGES_ON_COMPRESS


def _history(runtime):
    return "".join(
        path.read_text(encoding="utf-8")
        for path in sorted(runtime.memory_manager.history_dir.glob("*.md"))
    )


def _fill_history(memory):
    for i in range(KEEP_MESSAGES_ON_COMPRESS + 2):
        role = "user" if i % 2 == 0 else "assistant"
        memory.add_message({"role": role, "content": f"turn-{i:02d}"})


def test_repeated_compression_archives_each_summary_and_displaced_turn_once(tmp_path, monkeypatch):
    runtime = _build_agent(tmp_path, tmp_path)
    memory = runtime.conv_mem
    summaries = iter(("first-summary", "second-summary", "final-summary"))

    def summarize(**kwargs):
        assert kwargs["tier"] == "utility"
        return {"content": f"## 目标\n{next(summaries)}"}

    monkeypatch.setattr("core.memory.call_llm", summarize)
    _fill_history(memory)
    memory.compress(force=True)
    memory.add_message({"role": "user", "content": "last question"})
    memory.add_message({"role": "assistant", "content": "last answer"})
    memory.compress(force=True)

    archive = _history(runtime)
    assert archive.count("## 上下文压缩归档") == archive.count("## 压缩前原文归档") == 2
    assert archive.count("first-summary") == archive.count("second-summary") == 1
    for index in range(4):
        assert archive.count(f"turn-{index:02d}") == 1
    assert "last question" not in archive
    assert memory.messages[-1]["content"] == "last answer"
    memory.finalize()
    assert _history(runtime) == archive


def test_failed_summary_archive_still_attempts_original_messages(tmp_path, monkeypatch):
    runtime = _build_agent(tmp_path, tmp_path)
    memory = runtime.conv_mem
    archive = runtime.memory_manager.archive_conversation

    def fail_summary(*, summary):
        if summary.startswith("## 上下文压缩归档"):
            raise OSError("simulated archive write failure")
        return archive(summary=summary)

    monkeypatch.setattr(runtime.memory_manager, "archive_conversation", fail_summary)
    monkeypatch.setattr("core.memory.call_llm", lambda **kwargs: {"content": "local-summary"})
    _fill_history(memory)
    memory.compress(force=True)
    assert "local-summary" in memory.messages[0]["content"]
    assert "turn-00" in _history(runtime)


def test_next_model_request_uses_latest_index_for_its_own_workspace(tmp_path, monkeypatch):
    first = _build_agent(tmp_path / "first", tmp_path / "first")
    second = _build_agent(tmp_path / "second", tmp_path / "second")
    requests = []

    def reply(*, messages, tools):
        requests.append(messages)
        return {"role": "assistant", "content": "ok"}

    monkeypatch.setattr("agent.runtime.chat_node.call_llm", reply)
    node = ChatNode(first.context)
    first.conv_mem.add_message({"role": "user", "content": "start"})
    node.exec(None)
    first.memory_manager.write_topic("local-rules", "first detail", description="index-version-one")
    second.memory_manager.write_topic("other-rules", "other detail", description="unrelated-workspace")
    node.exec(None)
    first.memory_manager.write_topic("local-rules", "updated detail", description="index-version-two")
    node.exec(None)

    empty, initial, updated = requests
    for messages in requests:
        assert messages[0] == {"role": "system", "content": first.system_prompt}
        assert messages[1]["role"] == "system"
        assert messages[2] == {"role": "user", "content": "start"}
        assert "unrelated-workspace" not in messages[1]["content"]
    assert "（暂无）" in empty[1]["content"]
    assert "index-version-one" in initial[1]["content"]
    assert "index-version-two" in updated[1]["content"] and "index-version-one" not in updated[1]["content"]
    assert "index-version" not in first.system_prompt
    assert all(message["role"] != "system" for message in first.conv_mem.messages)
