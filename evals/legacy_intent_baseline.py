"""Offline comparator for archived intent measurements. No model or API configuration."""
import re
from types import SimpleNamespace

from intent.rules import decide
from intent.signals import IntentSignals, hit, instruction_text
from intent.taxonomy import classify_operation


_LONG_TAIL_FIX = (
    "跑不起来", "跑不了", "起不来", "不对劲", "不对劲儿", "有问题",
    "没反应", "不工作", "不好使", "坏了", "挂掉",
    "死循环", "卡住", "超时", "崩溃", "异常",
)
_LONG_TAIL_WRITE = (
    "搞一个", "弄一个", "来个", "整一个", "加上个", "能不能加",
    "支持一下", "接一个", "对接", "集成",
)
_LONG_TAIL_EXPLAIN = (
    "怎么回事", "啥意思", "咋回事", "过一遍", "梳理",
    "为啥", "这是干嘛的", "这是干什么的",
)

# 问号 + 请求句式 —— 中文里「能帮我…吗？」带问号但其实是**指令**。
# 这是规则层最头疼的一类（见 signals._detect_action 的已知限制），
# 也正是快模型该赚的那部分钱。
_POLITE_REQUEST = re.compile(
    r"(能|可以|能否|可否|能不能|可不可以)\s*(帮我|给我|帮忙)?\s*"
    r"(改|修|加|写|实现|删|优化|重构|调)"
)

# 「委托」而非「询问」。第 1 层因为「问号 + 动作词」主动放弃时，
# 只有检测到明确的委托句式才把动作接回来：
#
#     能不能给 CLI 加个参数        → 委托（goal）
#     这段怎么优化？               → 询问（chat）
#     你能写一首诗吗               → 没有代码目标，保留对话路径
#
# 区分点是「怎么/如何/为什么」在问方法，而「能不能/帮我/麻烦」在
# 请对方动手。
_COMMISSION_VERBS = (
    r"(?:重命名|改名|删除|删掉|删了|删|移除|"
    r"补充完整|补全|完善|实现|写完|改好|修好|加好|留(?:下)?一[条个组](?:回归|单元|自动化)?(?:测试|用例)|"
    r"改|修|加|写|优化|重构|调)"
)

_COMMISSION = re.compile(
    rf"(?:你|您)\s*(?:能不能|能否|可不可以|可以|能)\s*"
    rf"(?:帮我|给我|帮忙)?\s*(?:给[^，。？\n]{{1,20}}?)?\s*{_COMMISSION_VERBS}"
    rf"|(?:帮我|给我|帮忙|麻烦|请)\s*[^，。？\n]{{0,8}}?{_COMMISSION_VERBS}"
    rf"|(?:帮我|给我|帮忙|麻烦|请|能不能|能否|可不可以)\s*"
    rf"把[^，。？\n]{{1,40}}?{_COMMISSION_VERBS}"
    rf"|(?:能不能|能否|可不可以)\s*(?:给[^，。？\n]{{1,20}}?)?\s*"
    rf"{_COMMISSION_VERBS}"
)

# 只有「看起来像代码任务」的委托才把动作接回来。
# 否则「你能帮我把这首诗补充完整吗」也会被当成写代码任务。
_CODE_TARGET = re.compile(
    r"[\w.-]+\.(?:py|pyi|js|jsx|ts|tsx|java|go|rs|c|cc|cpp|h|hpp|"
    r"rb|php|cs|kt|swift|sh|ps1|yaml|yml|toml|json|md|sql)\b|"
    r"函数|方法|类|模块|代码|脚本|测试|用例|接口|参数|字段|变量|"
    r"配置|日志|依赖|导入|报错|异常|bug|"
    r"\b(?:def|class|import|pytest|api|cli|readme)\b|"
    # 英文标识符（parse、Config、yy）也视为代码目标；中文创意请求
    # （这首诗）不会被这条命中。
    r"\b[a-zA-Z_][A-Za-z0-9_]{1,}\b",
    re.IGNORECASE,
)


def _rule_stand_in(text: str, sig: IntentSignals) -> IntentSignals:
    """规则替身。**只认长尾说法和礼貌请求句式**，判不出就交白卷。"""
    low = instruction_text(text).lower()

    # 第 1 层主动放弃的情况 —— 它给了「有问号 + fix/write 词」这个判据，
    # 这本身是有用信息，替身直接用。
    #
    for w in ("放弃:fix", "放弃:write"):
        if (
            w in sig.matched
            and _COMMISSION.search(low)
            and _CODE_TARGET.search(low)
        ):
            sig.action = "fix" if w.endswith("fix") else "write"
            sig.operation = classify_operation(low, sig.action)
            sig.matched.append("规则替身:承接(委托句式)")
            return sig

    if _POLITE_REQUEST.search(low) and (sig.has_code or _CODE_TARGET.search(low)):
        sig.action = "fix"
        sig.operation = classify_operation(low, sig.action)
        sig.matched.append("规则替身:礼貌请求(指令)")
        return sig

    for words, kind in ((_LONG_TAIL_FIX, "fix"),
                        (_LONG_TAIL_WRITE, "write"),
                        (_LONG_TAIL_EXPLAIN, "explain")):
        for w in words:
            if hit(w, low):
                sig.action = kind
                sig.operation = classify_operation(low, kind)
                sig.matched.append(f"规则替身:{w}")
                return sig

    # 判不出来 —— **显式说不知道**，不猜。
    sig.undetermined = True
    return sig


def classify(text):
    verdict = decide(text)
    signals = verdict.signals
    if verdict.resolved:
        return SimpleNamespace(signals=signals, settled_by="rules", trail=[("rules", "decided")])
    signals = _rule_stand_in(text, signals)
    settled_by = "offline_heuristic" if signals.action else "undetermined"
    return SimpleNamespace(signals=signals, settled_by=settled_by,
                           trail=[("rules", "escalated"), (settled_by, "decided" if signals.action else "undetermined")])
