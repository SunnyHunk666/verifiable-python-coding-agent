"""风险分级与决策阈值 —— 把「判得准不准」变成「值不值得动手」。

## 为什么需要这一层

意图层回答「用户想干什么」，但同一个 fix 的代价并不相同：

    改一个单文件里的一个函数        → 错了可以回滚
    重构整个模块 / 没有测试         → 错了很难发现
    改 .env / CI / 删除文件         → 错了可能不可逆

如果 policy 只有「有 action 就开 goal」，它会把这三类同等对待。
工业级要做的是：**先估风险，再决定要不要自动执行、要不要人工确认。**

## 阈值不是拍脑袋

`thresholds` 是「模型自报置信度低于多少就不自动开 goal」。
最终应该由成本矩阵推导：

    p* = C(false_goal) / (C(false_goal) + C(missed_goal))

误开 goal 的代价远大于多问一句，所以 fix/write 的阈值明显高于 explain。
当前值是 P0 的保守默认值，后续要用标注集和风险-覆盖率曲线校准。

## 这一层不做的事

不判意图、不抽路径、不调模型。它只消费事实和 spec，输出风险等级与
是否需要确认 —— 保持纯函数，才能在评测里逐条对比。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

POLICY_VERSION = "p0.1"

RISK_R0 = "R0"   # 只读：解释/问答
RISK_R1 = "R1"   # 低风险：单文件、工作区内、有测试
RISK_R2 = "R2"   # 中风险：多文件/无测试/新增文件位置未定
RISK_R3 = "R3"   # 高风险：敏感文件、破坏性操作、越界路径

RISK_LABELS = {
    RISK_R0: "只读",
    RISK_R1: "低风险（单文件/有测试）",
    RISK_R2: "中风险（多文件/无测试）",
    RISK_R3: "高风险（敏感/破坏性）",
}

# 破坏性意图。命中就直接进 R3 —— 这类操作即使置信度很高，
# 也不该自动执行。
_DESTRUCTIVE = re.compile(
    r"删除|删掉|移除|重命名|改名|迁移|回滚|清空|"
    r"覆盖(?:掉|原|已有|文件)|overwrite|"
    r"git\s+(?:reset|rebase|push\s+--force)|rm\s+-rf|"
    r"drop\s+table|truncate\s+table",
    re.IGNORECASE,
)

# 敏感文件。即使只是「改一行」，也应该人工确认。
_SENSITIVE_PATH = re.compile(
    r"(?:^|/)\.env(?:$|\.)|(?:^|/)\.ssh/|id_rsa|\.pem$|"
    r"credential|(?:^|/)\.github/|Dockerfile$|"
    r"(?:^|/)(?:requirements[^/]*\.txt|pyproject\.toml|uv\.lock|"
    r"package-lock\.json|poetry\.lock)$",
    re.IGNORECASE,
)

# 文本里直接提到敏感对象 —— 即使路径没抽出来，也按高风险处理。
_SENSITIVE_TEXT = re.compile(
    r"\.env|密钥|凭证|credential|secret",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PolicyConfig:
    version: str = POLICY_VERSION
    # 模型自报置信度低于该值 → 不自动开 goal，先澄清。
    # 只对带 confidence 的模型判定生效；确定性规则 confidence=None，不卡。
    thresholds: Mapping[str, float] = field(default_factory=lambda: {
        "fix": 0.75,
        "write": 0.80,
        "explain": 0.60,
    })
    confirmation_tiers: frozenset[str] = frozenset({RISK_R2, RISK_R3})


DEFAULT_POLICY = PolicyConfig()


def classify_risk(
    action: str,
    *,
    cwd: str | Path,
    workspace: str | Path,
    scope: tuple[str, ...] | list[str],
    text: str,
    has_tests: bool,
    operation: str = "",
) -> str:
    """给一个即将执行的 goal 估风险等级。

    参数全部显式传入，避免 policy 反向依赖 goal_resolver 造成循环引用。
    operation 是比正则更可靠的结构信号：只要 operation 是 rename/delete，
    无论文本里有没有「删除」两个字，都按 R3 处理。
    """
    if action == "explain" or operation == "read":
        return RISK_R0
    if operation in ("rename", "delete"):
        return RISK_R3
    if action == "test" or operation == "run":
        # 跑测试不修改源码，但会执行代码；比纯只读高一级。
        return RISK_R1

    if _DESTRUCTIVE.search(text or "") or _SENSITIVE_TEXT.search(text or ""):
        return RISK_R3

    workspace_path = Path(workspace)
    cwd_path = Path(cwd)

    for token in scope:
        target = Path(token)
        if not target.is_absolute():
            target = cwd_path / target
        try:
            resolved = target.resolve()
            resolved.relative_to(workspace_path.resolve())
        except (ValueError, OSError):
            # 路径跑出工作区 —— 不允许自动执行。
            return RISK_R3
        if _SENSITIVE_PATH.search(str(resolved).replace("\\", "/")):
            return RISK_R3

    if len(scope) > 1:
        return RISK_R2
    if action == "write" and not scope:
        # 新增文件但没说放哪：位置由 agent 判断，风险高于单文件修改。
        return RISK_R2
    if not has_tests:
        return RISK_R2
    return RISK_R1


def requires_confirmation(risk_tier: str) -> bool:
    return risk_tier in DEFAULT_POLICY.confirmation_tiers


def threshold_for(action: str) -> float | None:
    return DEFAULT_POLICY.thresholds.get(action)


def risk_label(risk_tier: str) -> str:
    return RISK_LABELS.get(risk_tier, risk_tier)
