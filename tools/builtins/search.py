"""搜索工具"""

from __future__ import annotations

from typing import Any

from ddgs import DDGS

MAX_SNIPPET_CHARS = 300       # 单条结果正文上限
MAX_RESULT_CHARS = 3000       # 全部结果总字符上限


def search(query: str, max_results: int = 5) -> str:
    """使用 DuckDuckGo 搜索网页。

    Args:
        query: 搜索关键词
        max_results: 最大结果数（默认 5，上限 10）

    Returns:
        格式化的搜索结果文本
    """
    max_results = min(max_results, 10)

    with DDGS() as ddgs:
        results = list(ddgs.text(query, max_results=max_results))

    if not results:
        return "未找到相关结果。"

    lines = []
    total_chars = 0
    for i, item in enumerate(results, 1):
        title = str(item.get("title", "")).strip()
        href = str(item.get("href", "")).strip()
        body = str(item.get("body", "")).strip()

        # 截断过长正文
        if len(body) > MAX_SNIPPET_CHARS:
            body = body[:MAX_SNIPPET_CHARS] + "..."

        entry = f"{i}. {title}\n   {body}\n   {href}"
        lines.append(entry)
        total_chars += len(entry)
        if total_chars > MAX_RESULT_CHARS:
            lines.append(f"\n[截断] 共 {len(results)} 条结果，已显示前 {i} 条。请用更精确的关键词缩小范围。")
            break

    return "\n\n".join(lines)


if __name__ == "__main__":
    print(search("python programming"))
