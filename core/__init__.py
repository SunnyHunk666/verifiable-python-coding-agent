"""Core 模块 — Agent 框架核心。

提供：
- Node / Flow：轻量工作流编排
- call_llm / call_llm_simple：LLM 调用接口（向后兼容）
- LLMClient：多供应商 LLM 客户端（新）
- LLMConfig / ProviderConfig：配置管理（新）
- Memory：对话记忆与长期记忆管理
"""

from core.llm import call_llm, call_llm_simple
from core.llm_client import LLMClient, get_client
from core.llm_config import LLMConfig, ProviderConfig, get_config
from core.context import RuntimeContext, get_context, new_context, set_context
from core.node import Node, Flow, shared
from core.memory import Memory

__all__ = [
    # LLM
    "call_llm",
    "call_llm_simple",
    "LLMClient",
    "get_client",
    "LLMConfig",
    "ProviderConfig",
    "get_config",
    # Node
    "Node",
    "Flow",
    "shared",
    "RuntimeContext",
    "get_context",
    "set_context",
    "new_context",
    # Memory
    "Memory",
]
