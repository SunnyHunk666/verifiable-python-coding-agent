"""收工提醒 —— 治「干完了但没签字」造成的重复劳动。

## 问题不是模型不会做，是它不结束

评测的驱动循环是：

    while 目标未完成:
        把目标消息重新塞一遍
        flow.run()

只要模型这一轮**没调用工具**（包括没调 `goal_complete`），`flow.run` 就
返回，目标仍然是活跃的，于是下一轮把**同一条目标消息**再喂一遍。模型看到
的输入几乎没变 —— 它多半会重新验一遍，或者干脆从头再做一遍。

这不是偶发。按报告里的 `iterations`（不含轨迹文件，不受落盘缺陷影响）：

    agent58（58 题）           iterations>1 的题 14 道（2/3 各 11/3）
    contamination_s1（58 题）  iterations>1 的题 18 道，其中 15 道最终 passed
    agent_thinking（58 题）    iterations>1 的题 17 道

也就是**约 1/4~1/3 的题被重喂过目标**。最典型的一次实机观察：同一道题
一次跑成 `iterations=1`（189 秒），另一次 `iterations=3`（422 秒）——
多出来的两轮就是模型自己重做。

## 为什么是「提醒」而不是「直接收工」

driver 没法替模型判定「它是不是真做完了」—— 那正是验证闸门存在的原因。
能做的只有把含糊的重复喂食换成一次明确的选择：

    已完成 + 已验证 → 调 goal_complete（这是唯一的结束方式）
    没完成         → 立刻动手，别只写总结

## 只在第 1 轮纯文本时触发

判定条件是 `tool_less == 1`：刚刚出现**第一个**纯文本轮次、目标仍然活跃。
这正是「重喂即将发生」的那一刻。再晚就被空转干预（`stall_guard`）接管：

    tool_less = 1  收工提醒：给你的总结补一个结论
    tool_less = 2  空转提醒：你已经连续多轮没动手，二选一
    tool_less = 3  终止（stalled）

三次措辞不同、逐级加码，不是复读同一句话。

## 为什么默认关闭

这条消息会出现在**所有**「一轮只说话」的轨迹上，等于换了一套基线。
所以它走环境变量 `OPENCLAW_COMPLETION_NUDGE=1` 打开，跑 A/B 对比
`iterations` / 总 token / pass rate，有数据之后再决定要不要设默认。
"""

from __future__ import annotations

import os

COMPLETION_NUDGE_ENV = "OPENCLAW_COMPLETION_NUDGE"

COMPLETION_NUDGE = (
    "[系统] 你这一轮只输出了文字，没有调用任何工具，目标仍未完成。\n"
    "如果目标已经完成并验证过，现在就调用 goal_complete —— 只写总结不会结束目标。\n"
    "如果还没完成，立刻调用工具继续推进（read/edit 改代码、bash 复现、"
    "run_tests 验证）。\n"
    "选一个，直接做。"
)

_TRUTHY = {"1", "true", "yes", "on"}


def enabled(env: dict | None = None) -> bool:
    """A/B 开关。默认关 = 保持历史基线不动。"""
    src = os.environ if env is None else env
    return (src.get(COMPLETION_NUDGE_ENV) or "").strip().lower() in _TRUTHY


def should_nudge(
    *,
    tool_less: int,
    goal_active: bool,
    already_nudged: bool,
) -> bool:
    """这一轮结束后要不要插收工提醒。

    Args:
        tool_less: 轨迹尾部连续「零工具调用」的 LLM 轮次数。
        goal_active: 目标是否仍然活跃（False 说明模型已经用出口工具收工，
            此时插消息是多余的，而且会污染正常轨迹）。
        already_nudged: 本轮连续纯文本里是否已经提醒过（避免复读）。
    """
    return goal_active and not already_nudged and tool_less == 1
