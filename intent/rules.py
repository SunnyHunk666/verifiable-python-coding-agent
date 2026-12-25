"""Deterministic action checks used when extracting explicit boundaries."""
from __future__ import annotations

from dataclasses import dataclass, field

from intent.signals import IntentSignals, detect, instruction_text

# 判定结果
RESOLVED = "resolved"       # 这一层定了，不用往下走
ESCALATE = "escalate"       # 判不出来，交给下一层

# 升级的理由 —— 便于分层统计「为什么升级」，不然只能看到总数
REASON_DECIDED = "rule_decided"        # 命中了动作词
REASON_NO_INSTRUCTION = "no_instruction"  # 光有代码没说话 → 信息缺失，直接澄清
REASON_UNKNOWN_ACTION = "unknown_action"  # 说了话但判不出动作 → 值得升级
REASON_AMBIGUOUS_QUESTION = "ambiguous_question"  # 问号 + fix/write 词 → 主动放弃
REASON_NEGATED = "negated"             # 明确说了不要改 → 直接判成只读


@dataclass
class LayerVerdict:
    """第 1 层的输出。**不是 IntentSignals** —— 这是「要不要往下走」的控制流，
    和「输入里有什么」的事实是两回事，混在一起会让下游分不清
    「action 为空」是判不出还是没去判。
    """

    outcome: str                      # RESOLVED | ESCALATE
    signals: IntentSignals
    reason: str = ""

    @property
    def resolved(self) -> bool:
        return self.outcome == RESOLVED

    @property
    def reason_code(self) -> str:
        """给分层指标用的稳定标识（不含任何文本，可直接做字典键）。"""
        return self.reason


def decide(user_input: str) -> LayerVerdict:
    """第 1 层判定。

    Args:
        user_input: 用户原始输入

    Returns:
        LayerVerdict。**绝不抛异常** —— 检测坏掉最坏退化成「升级」，
        而不是让对话进行不下去。
    """
    try:
        sig = detect(user_input)
        return _classify(sig, instruction_text(user_input or "", sig))
    except Exception:                                   # noqa: BLE001
        # 自己坏了就当判不出来 —— 升级给下一层，代价是一次多余调用，
        # 比让整条消息发不出去小得多。
        return LayerVerdict(ESCALATE, IntentSignals(), REASON_UNKNOWN_ACTION)


def _classify(sig: IntentSignals, only_instruction: str) -> LayerVerdict:
    # 1. 命中动作词 —— 通常是定了。**但有一类要主动放弃，交给第 2 层**：
    #
    #    疑问句里的动作词。规则层在这一类上实测是错的：
    #    `这段怎么优化？` 会命中 write 词表的「优化」判成 write，
    #    而它是**提问**。根因是疑问优先只在命中 explain 词表时才生效。
    #
    #    级联里这个错特别贵 —— 第 1 层一旦"判出来了"就会短路，
    #    第 2 层根本没机会看，它本来能判对。**所以第 1 层必须知道自己
    #    什么时候不可靠，并且主动让路。** 这不是能力不足，是分层该有的自觉。
    # 0. 明确否定：所有动作提及都在否定范围内（「别改任何文件」）。
    #    这是一条完整的只读指令，不是「判不出来」，不该升级给模型，
    #    更不该进 goal。规则层在这里可以自信地短路。
    if sig.negated:
        return LayerVerdict(RESOLVED, sig, REASON_NEGATED)

    if sig.action:
        if sig.has_question and sig.action in ("fix", "write"):
            # ⚠️ **必须清空 action**。踩过：留着一个「已经放弃的」猜测往下走，
            # 第 2 层如果判不出来，这个值会原样活下来 —— 于是账上记成
            # 「第 2 层判的」，实际是第 1 层最不信任的那个猜测。
            # 放弃就要放弃干净，只把原词留在 matched 里供排查。
            sig.matched.append(f"放弃:{sig.action}")
            sig.action = ""
            # operation 也必须一起清掉，否则会留下一个「已放弃」的
            # complete/rename 标签，下游会把它当成事实。
            sig.operation = ""
            return LayerVerdict(ESCALATE, sig, REASON_AMBIGUOUS_QUESTION)
        return LayerVerdict(RESOLVED, sig, REASON_DECIDED)

    # 2. 有代码，但用户一个字都没说（剥掉代码后什么都不剩）。
    #    有实际片段就可以先解释，由解析层选择只读对话。
    if sig.code_only or (sig.has_code and not only_instruction.strip()):
        return LayerVerdict(RESOLVED, sig, REASON_NO_INSTRUCTION)

    # 3. 其余一律升级。两种典型：
    #    - 说了话但判不出动作："这段代码有点怪"
    #    - 没代码也没动作："你好"（第 2 层会很快判成「无需干预」）
    return LayerVerdict(ESCALATE, sig, REASON_UNKNOWN_ACTION)
