"""把用户输入切成带类型的 span，而不是在整段字符串上跑正则。

## 为什么需要这一层

中文没有空格分词，`word in text` 会把「改」匹配进「改天」「装修」，
把「写」匹配进「描写」。更根本的问题是：**代码不是用户在说话**。
`def add(a, b)` 里的 `add`、字符串里的 `fix`、引用里的日志，都不该参与
动作判定。

这一层只做结构切分，不做语义判断：

    text          用户自然语言（动作词只在这里找）
    inline_code   行内代码（`parse`）—— 可以当「目标」，不能当「指令」
    code          围栏代码块（含未闭合）
    quote         引用块（> ...）—— 当数据，不当指令

## 为什么不直接上 Markdown AST

当前入口同时有纯文本（CLI/网页 textarea）和结构化消息（Slack/飞书）。
纯文本走 Markdown AST 需要额外依赖，而这里只需要区分四种 span。
用行扫描就能覆盖围栏、未闭合围栏、引用和行内代码；等接入 Slack/飞书时，
transport adapter 直接给结构化 block，这一层可以整体替换。

**已知边界**：围栏内的嵌套围栏、缩进代码块（4 空格）、HTML 块不在这里处理。
它们要么保持为 text（保守），要么后续由 AST 层接管。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_FENCE_LINE = re.compile(r"^\s*```")
_QUOTE_LINE = re.compile(r"^\s*>")
_INLINE_CODE = re.compile(r"`[^`\n]+`")


@dataclass(frozen=True)
class Span:
    kind: str          # text | inline_code | code | quote
    text: str
    start: int          # 原文中的起始字符下标
    end: int            # 原文中的结束下标，不包含该位置
    meta: str = ""     # code: "unclosed" 表示围栏没有闭合


def segment(text: str) -> list[Span]:
    """把原文切成 span。**不抛异常，长度与原文对齐。**"""
    text = text or ""
    if not text:
        return []

    spans: list[Span] = []
    # 保留每行的换行符，逐行累加长度后仍能定位到原文。
    lines = text.splitlines(keepends=True)
    offset = 0       # 下一行在原文中的字符下标
    index = 0        # 下一行在 lines 中的下标
    text_start = 0   # 当前普通文本缓冲区在原文中的起点
    text_buf: list[str] = []

    def flush_text(end: int) -> None:
        nonlocal text_start, text_buf
        if text_buf:
            # 普通文本可以跨多行，统一在这里拆出行内反引号片段。
            raw = "".join(text_buf)
            spans.extend(_split_inline_code(raw, text_start))
        text_buf = []
        text_start = end

    while index < len(lines):
        line = lines[index]

        # 先输出围栏前的普通文本，再把起止围栏和内部内容一起记录成 code。
        if _FENCE_LINE.match(line):
            flush_text(offset)
            fence_start = offset
            fence_lines = [line]
            offset += len(line)
            index += 1
            closed = False
            while index < len(lines):
                fence_lines.append(lines[index])
                offset += len(lines[index])
                if _FENCE_LINE.match(lines[index]):
                    index += 1
                    closed = True
                    break
                index += 1
            # 到原文末尾还没遇到闭合围栏时，剩余内容仍全部属于代码块。
            spans.append(Span(
                "code", "".join(fence_lines), fence_start, offset,
                "" if closed else "unclosed",
            ))
            text_start = offset
            continue

        if _QUOTE_LINE.match(line):
            flush_text(offset)
            quote_start = offset
            quote_lines: list[str] = []
            # 连续的引用行合成一个 quote，碰到普通行就交回外层循环处理。
            while index < len(lines) and _QUOTE_LINE.match(lines[index]):
                quote_lines.append(lines[index])
                offset += len(lines[index])
                index += 1
            spans.append(Span("quote", "".join(quote_lines), quote_start, offset))
            text_start = offset
            continue

        # 无显式边界的行先留在缓冲区，裸贴代码由后续信号检测判断。
        text_buf.append(line)
        offset += len(line)
        index += 1

    # 输入可能以普通文本结尾，扫描完也要输出缓冲区里最后一段。
    flush_text(offset)
    return spans


def _split_inline_code(raw: str, base: int) -> list[Span]:
    # 正则的下标相对于 raw，统一加上 base 才是原文中的坐标。
    spans: list[Span] = []
    position = 0
    for match in _INLINE_CODE.finditer(raw):
        if match.start() > position:
            spans.append(Span(
                "text", raw[position:match.start()],
                base + position, base + match.start(),
            ))
        spans.append(Span(
            "inline_code", match.group(0),
            base + match.start(), base + match.end(),
        ))
        position = match.end()
    if position < len(raw):
        spans.append(Span(
            "text", raw[position:],
            base + position, base + len(raw),
        ))
    return spans


def mask_non_instruction(text: str, spans: list[Span]) -> str:
    """把 code / quote 替换成等长空格，保留换行和字符偏移。"""
    chars = list(text or "")
    for span in spans:
        if span.kind in ("text", "inline_code"):
            continue
        _blank(chars, span.start, span.end)
    return "".join(chars)


def mask_inline_code(text: str, spans: list[Span]) -> str:
    """把行内代码替换成等长空格 —— 动作词不能在 ``add`` 里找。"""
    chars = list(text or "")
    for span in spans:
        if span.kind != "inline_code":
            continue
        _blank(chars, span.start, span.end)
    return "".join(chars)


def _blank(chars: list[str], start: int, end: int) -> None:
    for i in range(max(0, start), min(len(chars), end)):
        if chars[i] not in "\r\n":
            chars[i] = " "


def has_fenced_code(spans: list[Span]) -> bool:
    return any(span.kind == "code" for span in spans)


def has_unclosed_fence(spans: list[Span]) -> bool:
    return any(span.kind == "code" and span.meta == "unclosed" for span in spans)


def quoted_only(spans: list[Span], text: str = "") -> bool:
    """整段输入只有引用，没有用户自己的话。

    代码块不算「只有引用」—— 它有自己的语义（需要澄清）；
    引用里的日志则明确是数据，不是指令。
    """
    substantive = [span for span in spans if span.text.strip()]
    if any(span.kind == "code" for span in substantive):
        return False
    return bool(substantive) and all(
        span.kind in ("quote", "inline_code") for span in substantive
    )
