"""Select execution acceptance from the user's instructions and workspace."""
from __future__ import annotations

import re
from pathlib import Path

from agent.planning.decisions import ACCEPT_EVIDENCE, ACCEPT_NONE, ACCEPT_REPRO, ACCEPT_TESTS
from agent.planning.workspace import has_test_infra
from intent.action_semantics import explicit_reproduction
from intent.signals import instruction_words
from intent.taxonomy import TEST


_NO_TEST_HINT = re.compile(
    r"不用(?:跑|做|运行|执行)?测试|不需要(?:跑|做|运行|执行)?测试|无需(?:跑|做|运行|执行)?测试|"
    r"(?:别|不要)(?:跑|运行|执行)测试|"
    r"(?:^|[，,。；;！？!?\n])\s*(?:(?:请|先|本轮|这次|暂时|只|仅)\s*){0,8}不(?:跑|运行|执行)\s*测试|"
    r"(?:^|[,;.]\s*)no\s+tests?(?:\s+please)?(?:$|[,;.!])|"
    r"(?:don'?t|do\s+not)\s+run\s+tests?",
    re.IGNORECASE,
)
_TEST_HINT = re.compile(
    r"测试|pytest|unittest|test\s+suite|\btests?\b|验证|verify|跑一下|跑跑",
    re.IGNORECASE,
)
_BUG_DEMONSTRATION = re.compile(
    r"(?:演示|展示|暴露)[^。！？；;\n]{0,36}(?:问题|缺陷|故障)|"
    r"(?:当前|旧|原始)版本[^。！？；;\n]{0,12}(?:失败|不通过)")


def _acceptance_for(text: str, action: str, workspace: Path, *, tests_only: bool) -> str:
    words = instruction_words(text)
    if _NO_TEST_HINT.search(words):
        return ACCEPT_NONE
    if action == "explain":
        return ACCEPT_NONE
    if action == TEST:
        return ACCEPT_TESTS
    # 用户明确要「复现」时，repro 比「跑测试」更贴近验收口径：
    # 这个仓库可能根本没有覆盖该 bug 的测试。
    if explicit_reproduction(text) or (tests_only and _BUG_DEMONSTRATION.search(words)):
        return ACCEPT_REPRO
    if _TEST_HINT.search(words):
        return ACCEPT_TESTS
    if has_test_infra(workspace):
        return ACCEPT_TESTS
    return ACCEPT_EVIDENCE
