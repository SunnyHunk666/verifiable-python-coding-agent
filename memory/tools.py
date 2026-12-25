"""记忆工具函数 — 供 Agent 通过 Tool 包装后调用。

所有函数通过 shared["memory_manager"] 访问 MemoryManager 实例，
与 agent 的 shared dict 模式保持一致。
"""

from __future__ import annotations

import sys
from pathlib import Path

# 确保 memory 模块可被直接执行
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _get_manager():
    """从 shared dict 获取 MemoryManager 实例。"""
    from core.node import shared
    mgr = shared.get("memory_manager")
    if mgr is None:
        raise RuntimeError("MemoryManager is not initialized in shared dict")
    return mgr


# ---------------------------------------------------------------------------
# Tier 2: 读取记忆
# ---------------------------------------------------------------------------

def memory_read(topic: str) -> str:
    """读取一个记忆主题的内容。

    Args:
        topic: 主题名称（如 "coding-rules"）或相对路径（如 "topics/coding-rules.md"）
               特殊值 "index" 或 "all" → 返回记忆索引总览

    Returns:
        主题文件内容，或索引总览。
    """
    mgr = _get_manager()

    if topic in ("index", "all"):
        index = mgr.load_index()
        topics = mgr.list_topics()
        if not topics:
            return "当前没有记忆。你可以用 memory_write 创建新的记忆。"
        lines = ["# Memory Index\n"]
        for t in topics:
            lines.append(
                f"- **{t['name']}** ({t['type']}) [{t['updated']}]\n"
                f"  {t['description']}\n"
                f"  读取: memory_read(topic=\"{t['name']}\")"
            )
        return "\n".join(lines)

    content = mgr.read_topic(topic)
    if content is None:
        available = [t["name"] for t in mgr.list_topics()]
        return (
            f"记忆 '{topic}' 不存在。\n"
            f"可用的记忆主题: {', '.join(available) if available else '(空)'}\n"
            f"你可以用 memory_write 创建新的记忆。"
        )

    # 记录一次主动访问：frequency +1，recency 更新为今天
    mgr.record_access(topic)

    # 截断过长的记忆内容
    max_chars = 8000
    if len(content) > max_chars:
        content = (
            content[:max_chars]
            + f"\n\n[截断] 记忆共 {len(content)} 字符，已显示前 {max_chars} 字符。"
        )
    return content


# ---------------------------------------------------------------------------
# 写入/更新记忆
# ---------------------------------------------------------------------------

def memory_write(
    name: str,
    content: str,
    description: str = "",
    type: str = "reference",
) -> str:
    """写入或更新一条记忆。

    会自动创建/更新 topics/ 下的 .md 文件和 MEMORY.md 索引条目。
    如果存在名称相似的主题，会自动合并而非新建。

    Args:
        name: 主题名（kebab-case 英文 slug，如 "user-profile"）
        content: 记忆正文（markdown 格式）
        description: 一行简介，出现在索引中
        type: 类型标签 — "user"（用户信息）, "feedback"（用户反馈/纠正）,
              "project"（项目约定/架构）, "reference"（参考资料）

    Returns:
        操作结果说明。
    """
    if type not in ("user", "feedback", "project", "reference"):
        type = "reference"

    mgr = _get_manager()

    # 检查是否完全同名更新
    existing = mgr.read_topic(name)
    is_update = existing is not None

    # 检查是否会被合并到相似主题
    similar = None
    if not is_update:
        similar = mgr._find_similar_topic(name, description)

    file_rel = mgr.write_topic(
        name=name,
        content=content,
        description=description or name,
        type_=type,
    )

    if is_update:
        action = "更新"
        msg_name = name
        hint = ""
    elif similar:
        action = "合并到已有主题"
        msg_name = f"'{name}' → '{similar['name']}'"
        hint = f"\n检测到与 '{similar['name']}' 高度相似，已自动合并。"
    else:
        action = "创建"
        msg_name = name
        hint = ""

    count = mgr._count_index_entries()
    return (
        f"已{action}记忆 {msg_name} (类型: {type}){hint}\n"
        f"文件: {file_rel}（当前共 {count} 条，上限 {mgr.max_index_entries}）\n"
        f"读取时调用 memory_read(topic=\"{name}\")"
    )


# ---------------------------------------------------------------------------
# 搜索记忆
# ---------------------------------------------------------------------------

def memory_search(query: str, include_history: bool = True) -> str:
    """在所有记忆（主题 + 历史归档）中搜索关键词。

    采用双路径检索:
    - topics: 按 name/description 粗筛 → 正文精搜，按相关性排序
    - history: grep + 时间衰减，近期对话权重更高

    Args:
        query: 搜索关键词
        include_history: 是否同时搜索历史归档（默认 True）

    Returns:
        带来源标注的匹配行，topics 在前 history 在后。
    """
    mgr = _get_manager()

    results = mgr.search(query, include_history=include_history)
    if not results:
        search_scope = "topics + history" if include_history else "topics"
        return f"在 {search_scope} 中没有找到与 '{query}' 匹配的内容。"

    # 统计实际匹配条数 (排除分隔符和空行)
    actual_matches = [r for r in results if r and not r.startswith("──")]
    scope = "topics + history" if include_history else "topics"
    lines = [f"搜索 '{query}' ({scope}) — {len(actual_matches)} 条匹配:\n"]
    for r in results:
        if r.startswith("──"):
            lines.append(r)         # 分隔标题，不加缩进
        elif r:
            lines.append(f"  {r}")  # 普通结果行
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 列出所有记忆元数据
# ---------------------------------------------------------------------------

def memory_list() -> str:
    """列出所有记忆主题的元数据（名称、类型、简介），不含完整内容。

    Returns:
        主题列表，格式化的 markdown 文本。
    """
    mgr = _get_manager()

    topics = mgr.list_topics()
    if not topics:
        return "当前没有任何记忆。"
    limit = mgr.max_index_entries
    count = mgr._count_index_entries()
    lines = [f"共 {count} 条记忆（上限 {limit}）:\n"]
    for t in topics:
        lines.append(f"- [{t['type']}] **{t['name']}** — {t['description']} ({t['updated']})")
    if count > limit:
        lines.append(f"\n⚠ 已超过上限，下次写入时会自动合并相似主题。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # 模拟 shared dict
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

    from core.node import shared
    from memory.manager import MemoryManager

    shared.clear()
    shared["memory_manager"] = MemoryManager(Path.cwd())

    print("=" * 60)
    print("Memory Tools 自检")
    print("=" * 60)

    # 写
    print("\n1. memory_write:")
    print(memory_write(
        name="test-topic",
        content="# Test\n\n这是一个测试记忆。",
        description="测试用的记忆条目",
        type="project",
    ))

    # 列
    print("\n2. memory_list:")
    print(memory_list())

    # 读
    print("\n3. memory_read:")
    content = memory_read("test-topic")
    print(content[:200] if content else "NONE")

    # 搜
    print("\n4. memory_search:")
    print(memory_search("测试"))

    # 索引用法
    print("\n5. memory_read('index'):")
    print(memory_read("index"))

    # 清理
    mgr = _get_manager()
    mgr.delete_topic("test-topic")
    print("\n6. 清理完成")
