"""LLM 调用接口 — 向后兼容的便捷函数。

内部委托给 core.llm_client.LLMClient（支持多供应商配置），
同时保持原有的 call_llm() / call_llm_simple() 签名不变，
下游代码（memory.py、所有 examples）无需任何修改。

如需临时切换供应商或模型，可以直接使用 LLMClient::

    from core.llm_client import LLMClient
    client = LLMClient()
    client.chat(messages, provider="kimi", model="kimi-k2.5")
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

# 允许直接运行此文件：把项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv

load_dotenv()

from core.llm_client import get_client


def call_llm_simple(prompt: str) -> str:
    """简单文本生成接口：输入 prompt，返回字符串。"""
    return get_client().chat_simple(prompt)


def call_llm(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    system_prompt: str | None = None,
    tier: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """消息/工具模式接口：返回 assistant message 字典。

    内部委托给 LLMClient，使用 config.yaml 中配置的默认供应商和模型。

    Args:
        messages: 消息列表
        tools: 工具定义列表（可选）
        system_prompt: 系统提示词（可选）
        tier: 模型分级 — "primary" (主对话) | "utility" (记忆提取等)
        **kwargs: 透传给供应商的请求参数（如 max_tokens）

    Returns:
        {"role":"assistant", "content":"...", "usage":{...},
         "tool_calls":[...]?, "reasoning_content":"..."?}
    """
    return get_client().chat(
        messages=messages,
        tools=tools,
        system_prompt=system_prompt,
        tier=tier,
        **kwargs,
    )


if __name__ == "__main__":
    print("Basic:", call_llm_simple("用一句话解释什么是 Agent。"))
