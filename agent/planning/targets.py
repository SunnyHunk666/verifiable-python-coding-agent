"""Extract target and path candidates from the user's instructions."""
from __future__ import annotations

import ast
import re

from intent.file_operands import CODE_SUFFIXES as _CODE_SUFFIXES
from intent.signals import IntentSignals, instruction_text


_PATH_TOKEN = re.compile(
    r"(?<![\w./\\-])("
    r"(?:[A-Za-z]:[\\/])?(?:[\w.-]+[\\/])+[\w.-]+"
    r"|[\w.-]+\.(?:" + "|".join(_CODE_SUFFIXES) + r")"
    r")(?![\w./\\-])",
    re.IGNORECASE,
)

_QUOTED = re.compile(r"[\"'`]([^\"'`\n]+)[\"'`]")


# Direct objects of edit requests. The same words in a quotation or a filename
# do not establish a target. Use the match offset to distinguish an antecedent
# from a comparison file mentioned after “把它改成和 … 一样”.
_EDIT_REFERENCE = re.compile(
    r"(?:把|将|修复|修好|修|改|优化|补全|完善|调整|处理|弄好|整理|更新)(?:一下)?\s*(?:刚才的?|上面的?)?\s*"
    r"(?:它们?|(?:那个|这个)(?=\s*(?:也|修|改|弄|处理|补全|完善|调整|[。！？,.!?]*$)))"
    r"|(?:^|[，。；,;]\s*)它的|\b(?:make|change|edit|fix|modify|update|refactor)\s+"
    r"(?:it|them|(?:this|that)\s+(?:file|function|module))\b", re.I)

# 判断「除了动作，还有没有可定位的目标」时剥掉的功能词。
#
# 目的不是分词，而是回答一个很窄的问题：把「修一下」「再优化一下」
# 这类**只有动作、没有对象**的输入和「修一下 pkg/mod.py」区分开。
# 前者开 goal 会让 agent 在仓库里瞎猜，后者才有执行边界。
#
# 只影响 goal 决策，不写回 IntentSignals —— 意图层的事实仍然原样保留。
_TARGET_FILLER_CN = re.compile(
    r"请|麻烦|帮我|帮忙|给我|一下|一点|一些|"
    r"这个|那个|这些|那些|这里|那里|这段|那段|这|那|它|"
    r"刚才|刚刚|再|也|还|就|先|然后|把|给|让|对|"
    r"只|仅|其他|其余|别的|除了|"
    r"的|地|得|了|着|过|吧|呢|啊|呀|"
    r"修复|修好|修|改正|更正|改掉|改成|改|调试|"
    r"写|实现|新增|添加|加上|加个|加一个|创建|新建|"
    r"补充|补上|补|扩展|重构|优化|完善|调整|处理|弄"
)


_TARGET_FILLER_EN = re.compile(
    r"\b(?:please|just|again|more|the|this|that|it|a|an|to|for|"
    r"fix|debug|write|add|create|implement|refactor|optimize|improve|"
    r"update|change|modify)\b",
    re.IGNORECASE,
)
_TARGET_PUNCT = re.compile(r"[\s，。！？、；：,.!?;:'\"“”‘’（）()【】\[\]—…~`]+")

# 纯语气/情态词。它们不是目标，剥掉后如果什么都不剩，就应该追问
# 「对什么动手」，而不是开一个没有对象的 goal。
_TARGET_MODAL = re.compile(
    r"^(?:你|您)?\s*(?:能不能|能否|可不可以|可以|能)\s*|(?:吗|么|嘛)$"
)

# 「改成异步的」：有目标状态，没有目标对象。这类补语单独列出，
# 而不是把所有「X的」都当歧义 —— 「修一下 pkg/mod.py 里的 bug」
# 也以「的」结尾，用结构规则会误伤。
_STATE_ONLY = frozenset({
    "异步", "同步", "更快", "简洁", "清晰", "稳定", "安全",
    "并发", "高性能", "好看",
})


def _target_text(text: str, signals: IntentSignals) -> str:
    """目标提取用的文本：保留完整指令，只挖掉「纯否定」的子句。

    早先只保留「含肯定动作的子句」，但目标经常在另一个子句里：

        实现一个重试装饰器，放到 utils.py
        └── 动作在这里              └── 目标在这里

    只留前一子句会把路径丢掉。所以反过来做：从完整指令里**删掉
    只包含否定动作的子句**，其余都保留。
    """
    instruction = instruction_text(text, signals)
    if not signals.mentions:
        return instruction

    positive = {m.clause.strip() for m in signals.mentions if not m.negated}
    negative = {
        m.clause.strip()
        for m in signals.mentions
        if m.negated and m.clause.strip() not in positive
    }
    result = instruction
    for clause in negative:
        result = result.replace(clause, " " * len(clause), 1)
    return result


def _arithmetic_path(candidate: str, instruction: str, start: int, end: int, *, quoted: bool = False) -> bool:
    """Reject division in formula context; retain explicit and ordinary directory paths.

    Bare a/b is inherently ambiguous. We only filter it with arithmetic context
    or numeric operands, and prefer explicit file/directory cues when present.
    """
    if ("/" not in candidate or "\\" in candidate or _has_code_suffix(candidate)
            or candidate.startswith(("/", "./", "../")) or re.match(r"^[A-Za-z]:", candidate)):
        return False
    prefix, suffix = instruction[max(0, start - 28):start], instruction[end:end + 16]
    # Slash-separated Python types and named parameters are common in API specifications.
    # Preserve explicit path spelling and directory cues even when names coincide.
    parts = candidate.split("/")
    explicit_path = (re.search(r"(?:文件|目录|路径|file|directory|folder|path)\s*[:：=]?\s*$", prefix, re.I)
                     or re.match(r"\s*(?:目录|文件|路径|下|中)", suffix))
    if not explicit_path and len(parts) == 2:
        types = {"int", "float", "bool", "str", "bytes", "dict", "list", "tuple", "set", "None"}
        if all(part in types for part in parts):
            return True
        if parts[0] in types and re.match(r"(?:非|其他|其它)", parts[1]):
            return True
        parameters = {
            name for signature in re.findall(r"\b[A-Za-z_]\w*\(([^()\n]{0,160})\)", instruction)
            for argument in signature.split(",")
            if (name := argument.split("=", 1)[0].split(":", 1)[0].strip()).isidentifier()
        }
        if all(part in parameters for part in parts):
            return True
    if (re.search(r"(?:文件|目录|路径|写入|修改|读取|file|directory|folder|path|edit|create)\s*[:：=]?\s*$", prefix, re.I)
            or re.match(r"\s*(?:目录|文件|路径|下|中)", suffix)):
        return False
    try:
        tree = ast.parse(candidate, mode="eval")
    except SyntaxError:
        return False
    allowed = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Name, ast.Load, ast.Constant,
               ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow, ast.UAdd, ast.USub)
    if not isinstance(tree.body, ast.BinOp) or not all(isinstance(n, allowed) for n in ast.walk(tree)):
        return False
    formula_context = (re.search(r"(?:公式|表达式|计算|返回|等于|formula|expression|ratio|return|round)[^。；;\n]*$", prefix, re.I)
                       or re.search(r"[=+*%(/-]\s*$", prefix))
    numeric_only = all(not isinstance(n, ast.Name) for n in ast.walk(tree))
    return bool(formula_context or (numeric_only and not quoted))


def _extract_paths(text: str, signals: IntentSignals) -> list[str]:
    """抽出用户明确提到的路径。

    先剥掉代码块：代码里的 ``import os``、``a/b`` 不是用户指定的目标，
    混进来会把工作区绑到完全无关的目录。否定子句里的路径也不取。
    """
    instruction = _target_text(text, signals)
    found: list[str] = []

    unquoted = list(instruction)
    for match in _QUOTED.finditer(instruction):
        candidate = match.group(1).strip()
        unquoted[match.start():match.end()] = " " * (match.end() - match.start())
        if not candidate or "://" in candidate:
            continue
        if _arithmetic_path(candidate, instruction, match.start(), match.end(), quoted=True):
            continue
        if any(sep in candidate for sep in ("/", "\\")) or _has_code_suffix(candidate):
            found.append(candidate)

    for match in _PATH_TOKEN.finditer("".join(unquoted)):
        candidate = match.group(1).strip()
        if not candidate or "://" in candidate:
            continue
        if _arithmetic_path(candidate, instruction, match.start(), match.end()):
            continue
        found.append(candidate)

    # 保序去重：用户先提哪个，就以哪个为主工作区。
    return list(dict.fromkeys(found))


def _has_code_suffix(text: str) -> bool:
    name = text.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    return "." in name and name.rsplit(".", 1)[-1].lower() in _CODE_SUFFIXES


def _has_action_target(text: str, signals: IntentSignals) -> bool:
    """这条指令除了动作，还有没有可定位的对象？

    不是完整的句法分析，只做一个保守判断：

        「修一下」/「再优化一下」/「把那个改掉」   → 没有对象
        「修一下 pkg/mod.py 里的 bug」            → 有对象
        「给 Config 加一个 timeout 字段」          → 有对象

    有路径直接算有对象；否则剥掉动作词、指代词、语气词，看还剩不剩
    实质内容。剥完只剩一个状态形容词（「改成异步的」）也不算 ——
    用户说了想变成什么样，但没说对什么动手。
    """
    if _extract_paths(text, signals):
        return True

    instruction = _target_text(text, signals).lower()
    residue = _TARGET_FILLER_CN.sub("", instruction)
    residue = _TARGET_FILLER_EN.sub("", residue)
    residue = _TARGET_PUNCT.sub("", residue)
    residue = _TARGET_MODAL.sub("", residue)
    if not residue:
        return False
    return residue not in _STATE_ONLY
