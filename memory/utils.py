import json
import re

from core.llm import call_llm
from core.memory import ConversationMemory, KEEP_MESSAGES_ON_COMPRESS
from memory import MemoryManager
from memory.tools import memory_read, memory_write, memory_search, memory_list
from tools import Tool


def _make_memory_tools() -> list[Tool]:
    """创建 Agent 可调用的四个记忆工具。"""
    return [
        Tool(
            name="memory_read",
            description=(
                "读取一个记忆主题的完整内容。"
                "topic='index' 查看所有已存记忆的索引。"
                "topic=主题名 读取具体记忆内容。"
                "当你不确定有无相关记忆时，先读 index。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "description": "主题名（如 'user-profile'），或 'index' 查看索引",
                    },
                },
                "required": ["topic"],
            },
            fn=memory_read,
            parallelism="safe",
        ),
        Tool(
            name="memory_write",
            description=(
                "写入或更新一条长期记忆。仅用于有'跨会话价值'的信息。\n"
                "[应记] 用户身份/偏好、显式'记住'请求、用户纠正、项目约定、踩坑经验。\n"
                "[不记] 一次性任务、临时调试、代码已有信息、闲聊、当前会话上下文。\n"
                "type 选: user(用户信息) / feedback(用户纠正你的行为) / "
                "project(项目约定/架构) / reference(外部知识/踩坑)。\n"
                "同主题更新用同一个 name，会自动覆盖合并。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": (
                            "主题名（英文 kebab-case，如 'python-coding-rules'）。"
                            "同一主题更新用同一个 name。"
                        ),
                    },
                    "content": {
                        "type": "string",
                        "description": (
                            "记忆正文（markdown 格式）。结构化写：分点列、加标题。"
                            "不仅写'是什么'，还要写'为什么'。"
                        ),
                    },
                    "description": {
                        "type": "string",
                        "description": "一行简介，会出现在 MEMORY.md 索引中，帮助以后快速定位",
                    },
                    "type": {
                        "type": "string",
                        "description": (
                            "类型标签 — user: 用户身份/技能/偏好 | "
                            "feedback: 用户纠正过你的行为 | "
                            "project: 项目架构/规范/技术选型 | "
                            "reference: 外部知识/API用法/踩坑经验"
                        ),
                    },
                },
                "required": ["name", "content"],
            },
            fn=memory_write,
            parallelism="exclusive",
        ),
        Tool(
            name="memory_search",
            description=(
                "在所有记忆（主题 + 历史归档）中搜索关键词。"
                "请先提炼关键词再传入，不要传整句用户原话。"
                "用于在大量记忆中定位特定信息。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "搜索关键词",
                    },
                    "include_history": {
                        "type": "boolean",
                        "description": "是否搜索历史归档（默认 true）",
                    },
                },
                "required": ["query"],
            },
            fn=memory_search,
            parallelism="safe",
        ),
        Tool(
            name="memory_list",
            description=(
                "列出所有记忆主题的元数据（名称、类型、一行简介），不含完整内容。"
                "轻量级操作，适合快速了解有什么记忆可用。"
            ),
            parameters={
                "type": "object",
                "properties": {},
            },
            fn=memory_list,
            parallelism="safe",
        ),
    ]


def _detect_memory_triggers(user_input: str) -> str | None:
    """自动检测用户输入中是否有显式记忆触发词。

    如果用户说了"记住"/"别忘了"/"以后都"等，返回提示注入到消息中。
    这样即使 LLM 不主动调 memory_write，也会被提醒。

    Returns:
        提示文本，如果未检测到触发词则返回 None。
    """
    triggers = [
        r"请记住", r"帮我记", r"记住这个", r"记住了", r"别忘了",
        r"以后都", r"后面都", r"总是这样", r"每次都",
        r"记一下", r"备忘", r"备注一下",
        r"remember\b", r"don'?t forget", r"always\b",
    ]
    for pattern in triggers:
        if re.search(pattern, user_input, re.IGNORECASE):
            return (
                "[系统提示] 用户刚才的话中包含'记住/别忘了/以后都'等关键词，"
                "这表明用户希望你将这条信息持久化。请判断内容是否适合长期记忆，"
                "如果合适，调用 memory_write 记录下来。type 根据内容选 user/feedback/project/reference。"
            )
    return None



def _extract_memories_from_session(
    conv_mem: ConversationMemory,
    memory_manager: MemoryManager,
) -> str:
    """会话结束时，调 LLM 从全部对话中批量提取长期记忆。

    只在两个时机触发：
    1. 用户主动 quit/exit 退出
    2. ConversationMemory 触发上下文压缩时（作为回调）

    一次 LLM 调用处理整场对话，避免逐条写入的资源浪费。
    """
    # 收集所有消息（含压缩产生的摘要）
    messages = conv_mem.build_context("")
    if len(messages) <= 2:  # 只有 system + 一两条消息，跳过
        return "（对话太短，跳过记忆提取）"

    # 只取 user 和 assistant 的消息内容，去掉 tool 调用细节
    dialogue = []
    for m in messages:
        role = m.get("role", "")
        content = str(m.get("content", "")).strip()
        if role in ("user", "assistant") and content:
            label = "用户" if role == "user" else "助手"
            # 截断过长消息
            short = content[:300] + ("..." if len(content) > 300 else "")
            dialogue.append(f"[{label}] {short}")

    if not dialogue:
        return "（无有效对话内容）"

    dialogue_text = "\n".join(dialogue[-40:])  # 最多取最近40条

    # 获取已有记忆名称列表 + 容量信息
    existing = [t["name"] for t in memory_manager.list_topics()]
    existing_str = ", ".join(existing) if existing else "（无）"
    current_count = len(existing)
    max_entries = memory_manager.max_index_entries
    remaining = max(0, max_entries - current_count)

    # ---- 调用 LLM 提取记忆 ----
    extraction_prompt = (
        "你是一个记忆提取助手。请审阅以下对话记录，提取值得长期记住的信息。\n\n"
        f"已有记忆主题：{existing_str}\n"
        f"当前记忆条目数：{current_count}，上限：{max_entries}，剩余空间：{remaining}\n\n"
        "提取规则：\n"
        "- 用户身份、学历、技能、偏好 → type=\"user\"\n"
        "- 用户纠正助手行为、行为准则 → type=\"feedback\"\n"
        "- 项目约定、技术栈、架构决策 → type=\"project\"\n"
        "- API 用法、踩坑经验、外部知识 → type=\"reference\"\n"
        "- 一次性任务、闲聊、调试信息 → 不提取\n"
        "- **优先更新已有记忆**：如果新信息和已有记忆主题相关，将新内容合并到已有主题，"
        "不要创建新主题。用已有主题的 name 即可\n"
        "- **节省空间**：剩余空间为 {remaining} 条，尽量控制在 {remaining} 条以内。"
        "如果空间紧张，优先保留最重要的信息，次要的可以省略\n"
        "- 已有记忆已有相同内容 → 不重复\n\n"
        "只返回 JSON，不要 Markdown 代码块。格式：\n"
        '{"memories": [{"name": "kebab-case名（如果用已有主题则写已有主题名）", "type": "...", '
        '"description": "一行简介", "content": "markdown正文"}]}\n'
        "如果没有值得提取的信息，返回 {\"memories\": []}\n\n"
        "对话记录：\n" + dialogue_text
    )

    try:
        response = call_llm(
            messages=[{"role": "user", "content": extraction_prompt}],
            system_prompt="你只返回 JSON，不要任何解释文字。",
            tier="utility",
        )
        raw = response.get("content", "").strip()
        # 清理可能的 markdown 代码块
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1]
            if raw.endswith("```"):
                raw = raw[:-3]
        result = json.loads(raw)
    except Exception as e:
        return f"记忆提取失败（LLM 返回解析错误）: {e}"

    memories = result.get("memories", [])
    if not memories:
        return "未发现需要新增的长期记忆。"

    # ---- 写入记忆 ----
    written = []
    for mem in memories:
        name = mem.get("name", "").strip()
        content = mem.get("content", "").strip()
        desc = mem.get("description", "").strip()
        typ = mem.get("type", "reference").strip()

        if not name or not content:
            continue
        if typ not in ("user", "feedback", "project", "reference"):
            typ = "reference"

        # write_topic 内置了：同名合并、相似度检测、超限自动压缩
        memory_manager.write_topic(
            name=name,
            content=content,
            description=desc or name,
            type_=typ,
        )
        written.append(f"  [{typ}] {name} — {desc or name}")

    return "已提取 " + str(len(written)) + " 条长期记忆:\n" + "\n".join(written)


# ---------------------------------------------------------------------------
# 归档格式化（结束归档 / 压缩归档共用）
# ---------------------------------------------------------------------------

_ROLE_LABELS = {
    "user": "User",
    "assistant": "Assistant",
    "tool": "Tool",
    "system": "System",
}

# 压缩摘要消息的硬编码前缀（见 core/memory.py 的 compress 方法）
_SUMMARY_MARK = "对话历史摘要："


def _format_messages_for_archive(
    messages: list[dict],
    heading: str,
    *,
    max_messages: int | None = None,
    skip_summary: bool = True,
) -> str | None:
    """把消息列表格式化成归档文本，结束归档 / 压缩归档共用。

    Args:
        messages: 标准消息列表（role/content，assistant 可带 tool_calls）
        heading: 归档条目的一级标题（如 "## 对话归档"）
        max_messages: 最多归档最近 N 条（None = 全部）
        skip_summary: 跳过压缩摘要消息（role=system 且含「对话历史摘要：」标记）

    Returns:
        归档文本；无实际内容（全被跳过或为空）时返回 None
    """
    msgs = messages[-max_messages:] if max_messages else messages
    lines = [heading, ""]
    for m in msgs:
        content = str(m.get("content", "") or "")
        if skip_summary and m.get("role") == "system" and _SUMMARY_MARK in content:
            continue  # 压缩摘要已在「上下文压缩归档」单独存过，跳过避免重复
        if not content and m.get("tool_calls"):
            names = [tc.get("function", {}).get("name", "?") for tc in m["tool_calls"]]
            content = f"[调用工具: {', '.join(names)}]"
        if not content:
            continue
        role = m.get("role", "unknown")
        label = _ROLE_LABELS.get(role, role.title())
        short = content[:200] + ("..." if len(content) > 200 else "")
        lines.append(f"**{label}**: {short}")
    if len(lines) == 2:  # 只有 heading + 空行，无实际消息
        return None
    return "\n".join(lines)


def _finalize_session(
    conv_mem: ConversationMemory,
    memory_manager: MemoryManager,
) -> None:
    """会话结束时：提取长期记忆 + 压缩收尾 + 归档 + 清空短期记忆。

    这是唯一写持久记忆的入口。流程：
      1. 提取长期记忆 → topics/
      2. 压缩收尾：把早期消息压成摘要，只保留最近 KEEP_MESSAGES_ON_COMPRESS 条
         （若压缩已在运行中触发过，则直接复用现有摘要，只补归档）
      3. 原文归档 → history/YYYY-MM-DD.md
      4. 清空 session.jsonl —— 短期记忆"用后即焚"，下次启动不再整锅读回
    """
    print("\n[Memory] 正在从对话中提取长期记忆...")

    # 1. 提取长期记忆 → topics/
    extract_result = _extract_memories_from_session(conv_mem, memory_manager)
    print(extract_result)

    # 2. 压缩收尾 + 归档原文
    messages = conv_mem.build_context("")
    archive_text = _format_messages_for_archive(
        messages, "## 对话归档", max_messages=60, skip_summary=True
    )
    if archive_text:
        try:
            file_path = memory_manager.archive_conversation(summary=archive_text)
            print(f"[Memory] 对话已归档到 memory/{file_path}")
        except Exception as e:
            print(f"[Memory] 归档失败: {e}")

    # 3. 历史归档惰性压缩 — 摘要化 / 月度合并 / 过期删除
    #    检查是零 LLM 的本地操作，只有真正超龄的文件才触发摘要
    try:
        compact_result = memory_manager.compact_history()
        if compact_result:
            print(f"[Memory] 历史归档压缩: {compact_result}")
    except Exception as e:
        print(f"[Memory] 历史归档压缩失败: {e}")

    # 4. 短期记忆收尾：压缩为摘要 + 保留最近 KEEP 条 + 归档原文，
    #    避免下次启动整锅读回上一会话的全部原文（修复旧消息无限累积的螺旋）。
    #    注意：不能重复归档 —— 压缩产生的摘要/原文已在 run_chat 的 _on_compress
    #    回调里单独归档过，这里只推进压缩，不再次 archive。
    try:
        finalize_result = conv_mem.finalize()
        if finalize_result:
            print(f"[Memory] 短期记忆收尾: {finalize_result}")
    except Exception as e:
        print(f"[Memory] 短期记忆收尾失败: {e}")
