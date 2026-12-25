"""Narrow, source-grounded action/acceptance evidence for structured planning.

A model's action quote can name a scope or a descriptive fragment. A bare
keyword inside it is not enough to override the user's actual directive.
These helpers abstain outside recognizable forms; they never grant file access.
"""
from __future__ import annotations

import re

from intent.signals import instruction_text, instruction_words


_CLAUSE = re.compile(r'[，,。；;！？!?\n]')
_PREFIX = r'(?:(?:请帮我|请|帮我|麻烦|先|再|然后|接着|同时|并且|并|分别|继续|只|仅)\s*){0,8}'
_REPAIR = r'修复|修好|修理|修正|改正|更正|\b(?:fix|repair|debug)\b(?![./_-]|\s*\()'
_FEATURE = r'新增|添加|增加|补全|补齐|完善|实现|扩展|\b(?:add|implement|extend)\b(?![./_-]|\s*\()'
_GENERIC = r'修改|调整|优化|重构|改写|\b(?:modify|change|update|refactor)\b(?![./_-]|\s*\()'
_EDIT = re.compile(rf'(?P<fix>{_REPAIR})|(?P<feature>{_FEATURE})|(?P<generic>{_GENERIC})',re.I)
_HEAD = re.compile(rf'^\s*{_PREFIX}',re.I)
_OBJECT_FIRST = re.compile(r'^(?:给|为|对|在|于|把|将)')
_NEGATIVE = re.compile(r'(?:不要|不用|无需|不必|禁止|不得|别|不|\b(?:not|never|don.t)\b)(?:再|先)?\s*$',re.I)
_REFERENCE = re.compile(r'参考|参照|对照|模仿|仿照|借鉴|\b(?:reference|example|compare)\b',re.I)
_NOMINAL_PREFIX = re.compile(r'(?:的|其|已有|现有|实际|当前|现用|真实|相关|原有|旧版|历史|负责)\s*$')
_NOMINAL_END = re.compile(r'^(?:模块|文件|代码|逻辑|细节|方案|建议|方式|过程|历史|记录|文档|后的|前的|过的|的)')
_GENERIC_TARGET = re.compile(r'(?:(?:负责|实现)(?:该|此|这个|上述)(?:功能|行为)(?:的)?|(?:实际|当前|现用|现有|相关|对应|目标|真实)(?:的)?)?(?:实现(?:模块|文件|代码|函数)?|源码|业务代码|模块|文件)')
_IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*')


def _edit_kind(match):
    return 'fix' if match.lastgroup=='fix' else 'write' if match.lastgroup=='feature' else None


def explicit_edit_kind(text):
    """Only an edit verb in a directive position, not any occurrence of it.

    In '只修改负责该功能的实现模块', 修改 is generic and 实现 is an
    object noun. In '为当前实现模块增加参数', 增加 is the action.
    A generic verb deliberately does not choose between repair and feature.
    """
    first=_CLAUSE.split(instruction_words(text),maxsplit=1)[0]
    body=first[_HEAD.match(first).end():].strip()
    if not body:return None
    if head:=_EDIT.match(body):
        if head.group()=='实现' and _GENERIC_TARGET.fullmatch(body):return None
        if re.match(r'^(?:建议|方案|历史|记录|文档|后的|前的|过的|的)',body[head.end():].lstrip()):return None
        return _edit_kind(head)
    if not _OBJECT_FIRST.match(body):return None
    for match in _EDIT.finditer(body):
        before=body[:match.start()];after=body[match.end():].lstrip()
        if _NEGATIVE.search(before) or _REFERENCE.search(before):return None
        if _NOMINAL_PREFIX.search(before) or _NOMINAL_END.match(after):continue
        # Object-first forms must actually have an object before the verb.
        if len(before.strip())<=1:continue
        return _edit_kind(match)
    return None


def _signature(symbol,quote):
    token=rf'(?<![A-Za-z0-9_.])`?{re.escape(symbol)}`?(?![A-Za-z0-9_.])'
    return bool(re.search(rf'{token}\s*(?:\(|函数|方法|类)|(?:函数|方法|类)\s*{token}',quote))


def _generic_subject(text,action):
    """Recover a single misclassified symbol, never a reference *file*.

    Requires a generic location-only target, a same-turn symbolic reference
    cited in an affirmative edit clause, and separate explicit API evidence
    in a requirement. Multiple candidates or reference-only mentions abstain.
    The returned operand stays pathless; Discovery must bind the real file.
    """
    if len(action.targets)!=1:return None
    target=action.targets[0]
    if target.path or target.turn!=0 or not _GENERIC_TARGET.fullmatch(target.value):return None
    visible=instruction_text(text);clauses=_CLAUSE.split(visible);matches={}
    for ref in action.references:
        if ref.turn!=0 or ref.path or not _IDENTIFIER.fullmatch(ref.value):continue
        if not any(c.turn==0 and c.quote in visible and _signature(ref.value,c.quote) for c in action.requirements):continue
        for clause in clauses:
            if ref.quote not in clause or ref.value not in ref.quote:continue
            kind=explicit_edit_kind(clause)
            if not kind or _REFERENCE.search(clause[:clause.index(ref.quote)+len(ref.quote)]):continue
            matches.setdefault(ref,set()).add(kind)
    if len(matches)!=1:return None
    ref,kinds=next(iter(matches.items()))
    if len(kinds)!=1:return None
    return ref,next(iter(kinds))


def modify_semantics(text,action,global_action):
    """Return (fix/write, operands) for an already-authorized modify action.

    A grounded local directive takes precedence. A generic scope citation can
    recover an unambiguous symbolic subject from original request evidence;
    otherwise use the existing global fallback without inventing a target.
    """
    # Interpretation has already grounded same-turn and supplied previous-turn
    # quotes. Only subject recovery (which may change roles) needs this turn.
    local=explicit_edit_kind(action.kind.quote)
    recovered=_generic_subject(text,action)
    if recovered:
        ref,kind=recovered
        if local is None or local==kind:return kind,(ref,)
    return local or ('fix' if global_action=='fix' else 'write'),action.targets


# Acceptance requires a positive reproduction directive, not an interior
# string match such as 修(复现)用. Reproduction steps/logs are descriptions
# unless the user asks to run them. Code and quote spans are already masked.
_REPRO_PREFIX=rf'\s*{_PREFIX}(?:(?:尝试|需要|要求|要)\s*)?'
_REPRO_DIRECT=re.compile(rf'^{_REPRO_PREFIX}(?:复现|重现)(?!步骤|条件|日志|记录|报告|脚本|用例|代码|方法|结果|率)',re.I)
_REPRO_ARTIFACT=re.compile(rf'^{_REPRO_PREFIX}(?:写|编写|提供|给我|创建|生成|构造)\s*(?:一个|一条|一份|一段|个)?\s*(?:能|可|能够|用于)?\s*(?:最小)?(?:复现|重现)',re.I)
_REPRO_CHECK=re.compile(rf'^{_REPRO_PREFIX}(?:确保|证明|验证|确认|检查)\s*[^，。；;！？\n]{{0,40}}?(?:不再|是否(?:还会|能)?|还会不会)(?:复现|重现)|^{_REPRO_PREFIX}(?:按(?:照)?|根据|用|使用)\s*(?:已有|现有|给出的?|上述|最小)?(?:复现|重现)(?:步骤|脚本|用例)\s*(?:验证|检查|确认|运行|执行)',re.I)
_REPRO_EN=re.compile(r'^(?:(?:please|first|then|try to|need to|must)\s+)*(?:reproduce\b(?![./_-]|\s*\()|(?:verify|ensure|confirm)\s+[^,.;!?\n]{0,80}?\b(?:no longer|does not|doesn.t)\s+reproduce\b|(?:write|create|provide)\s+(?:a\s+)?minimal\s+(?:reproduction|reproducer)\b)',re.I)
_REPRO_JOIN=re.compile(r'然后|接着|并且|并|再|之后|后|\band\s+then\s+|\band\s+|\bthen\s+',re.I)


def explicit_reproduction(text):
    """Positive, clause-anchored reproduction evidence; unknown => abstain."""
    def direct(clause):
        return any(p.match(clause.strip()) for p in (_REPRO_DIRECT,_REPRO_ARTIFACT,_REPRO_CHECK,_REPRO_EN))
    for clause in _CLAUSE.split(instruction_words(text)):
        if direct(clause):return True
        # A secondary explicit request may follow a positive edit. Do not
        # infer it merely from a description, quotation or negative directive.
        if explicit_edit_kind(clause) is None:continue
        for join in _REPRO_JOIN.finditer(clause):
            if _NEGATIVE.search(clause[:join.start()]):continue
            if direct(clause[join.end():]):return True
    return False
