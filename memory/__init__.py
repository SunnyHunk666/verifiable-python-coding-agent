"""记忆模块 — 三挡知识记忆架构

MemorManager: 核心管理器，负责索引/主题/归档的读写删查
memory_read / memory_write / memory_search / memory_list: Agent 可调用的工具函数

使用:
    from memory import MemoryManager

    mm = MemoryManager(project_root)
    mm.write_topic("coding-rules", "# 编码规范\n...", type_="project")
    content = mm.read_topic("coding-rules")
    results = mm.search("编码")
"""

from .manager import MemoryManager, TopicMeta

__all__ = [
    "MemoryManager",
    "TopicMeta",
]
