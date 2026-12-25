"""Connect conversation compression and the live memory index to one workspace."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from core.memory import ConversationMemory
from memory import MemoryManager
from memory.utils import _format_messages_for_archive


def make_conversation_memory(project_root: Path, memory_manager: MemoryManager) -> ConversationMemory:
    """Archive the summary and displaced messages after each in-session compression."""

    def _on_compress(conversation: ConversationMemory, old_messages: list[dict[str, Any]]) -> None:
        llm_summary = getattr(conversation, "_summary", None) or ""
        if llm_summary:
            try:
                memory_manager.archive_conversation(
                    summary=f"## 上下文压缩归档\n\n{llm_summary}",
                )
            except Exception:
                pass

        archive_text = _format_messages_for_archive(
            old_messages, "## 压缩前原文归档", skip_summary=True
        )
        if archive_text:
            try:
                memory_manager.archive_conversation(summary=archive_text)
            except Exception:
                pass

    return ConversationMemory(project_root, on_compress=_on_compress)


def make_memory_index_reader(memory_manager: MemoryManager) -> Callable[[], str]:
    """Return a per-workspace reader for ChatNode to call before each request."""

    def _get_memory_index() -> str:
        """每次调用时重新读取 MEMORY.md，获取最新索引。"""
        idx = memory_manager.load_index()
        if not idx:
            return "\n\n## 当前已有记忆\n\n（暂无）"
        return (
            f"\n\n## 当前已有记忆（索引，上限 {memory_manager.max_index_entries} 条）\n\n"
            f"{idx}\n\n"
            "用 memory_read(topic=\"name\") 读取具体内容。"
        )

    return _get_memory_index
