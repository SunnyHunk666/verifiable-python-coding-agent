"""ask_user —— 让 agent 在信息不足时能问一句，而不是猜。

## 为什么需要它（这是「意图识别」真正的落点）

`intent/` 级联检测出「用户发了代码但没说做什么」之后，
提示里让模型调 `ask_user` 问清楚。但如果这个工具不存在，
模型**想澄清也做不到** —— 手里 15 个工具没有一个能问人。

这解释了一个反直觉的事实：之前回答评审人「澄清依赖大模型本身」之所以虚，
不是因为模型不会问，而是因为**系统没给它问的手段**。它只能：
  a) 硬猜一个意图然后动手（改坏用户代码）
  b) 在回答里含糊地猜一个方向

两条路都不好。补上这个工具，澄清才从「模型的自觉」变成「系统支持的能力」。

## 复用 confirm.py 的通道

不必新造一套交互机制 —— `agent/safety/confirm.py` 已经有：
  - 可注入的 prompt_fn（接 UI 时换掉即可）
  - interactive 开关（非交互环境不挂死）
  - history 审计记录

这里直接走那条通道，只是把 kind 设为 "clarify" 以便 UI 分类展示。

## 非交互环境怎么办（关键设计点）

`confirm_git_command` 在问不到人时选择**放行**，理由是「那只是二次提醒」。
但澄清**不能照搬这个策略**：澄清问不到人时若「放行」，等于让模型继续猜 ——
而澄清存在的全部意义就是**阻止它猜**。

所以这里的取舍是**相反**的：问不到人时，返回一段明确的指令，
要求模型给出最有价值的观察 + **显式声明自己假设了什么**。
即：「问不到就别装懂，把不确定性摆到台面上」。
"""

from __future__ import annotations

from tools.builtins.tool_def import PARALLEL_EXCLUSIVE, Tool

# 让模型少问几次：问得太多会让交互变得啰嗦，用户会烦。
# 一次澄清应该是「一问就能定方向」的那种。
_MAX_QUESTIONS_PER_GOAL = 3


def make_ask_user_tool(counter: "dict | None" = None) -> Tool:
    """创建 ask_user 工具。

    Args:
        counter: 可变字典，用于跨调用累计提问次数（按 goal 重置）。
            None 表示不限次数。
    """

    def ask_user(question: str = "", options: str = "", **_ignored) -> str:
        """向用户提问并返回其回答。

        **kwargs 吞掉模型自造的参数 —— 与 goal_complete 同样的理由：
        模型常给零参/少参工具编参数，抛 TypeError 会触发重试甚至死循环。
        """
        question = (question or "").strip()
        if not question:
            return "ask_user 需要一个 question 参数。"

        # 频次上限 —— 避免把澄清变成拖延。到了就让它按现有信息往下走。
        if counter is not None:
            counter["count"] = counter.get("count", 0) + 1
            if counter["count"] > _MAX_QUESTIONS_PER_GOAL:
                return (
                    f"本次目标里已经问过 {_MAX_QUESTIONS_PER_GOAL} 次了，"
                    "不要再问。请基于现有信息选择**可逆**的做法往下推进，"
                    "并在回答里说明你的假设。"
                )

        try:
            from agent.confirm import ConfirmRequest, get_confirmer
        except ImportError:
            return _unavailable(question)

        opts = _parse_options(options)
        res = get_confirmer().ask(ConfirmRequest(
            kind="clarify",
            summary=question,
            detail=("可选：" + " / ".join(opts)) if opts else "",
            options=tuple(opts) if opts else ("y", "n"),
        ))

        if res.decision == "unavailable":
            # 问不到人 —— 与 confirm_git_command 相反，这里**不放行、让它继续猜**，
            # 而是要求模型把不确定性显式化。见模块头「非交互环境怎么办」。
            return _unavailable(question)

        # 用户答了。ask_user 的回答不是 y/n，而是自由文本，
        # 所以从 note 里取回原文（Confirmer.ask 记的是 f"用户回答: {answer!r}"）。
        answer = _extract_answer(res.note)
        return f"用户回答：{answer}" if answer else "用户未给出明确回答。"

    return Tool(
        name="ask_user",
        description=(
            "Ask the user a question when their request is genuinely ambiguous. "
            "USE THIS when you have code or a request but cannot tell what the "
            "user wants done with it (fix? add a feature? just explain?). "
            "Asking is cheap and reversible; editing the wrong thing is not. "
            "Do NOT use it to confirm routine steps you can decide yourself, "
            "and do not use it more than a few times per task."
        ),
        parameters={
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "The single question to ask. Be specific and short.",
                },
                "options": {
                    "type": "string",
                    "description": (
                        "Optional comma-separated candidate answers to offer, "
                        "e.g. 'fix the bug, add a feature, just explain'."
                    ),
                },
            },
            "required": ["question"],
        },
        fn=ask_user,
        # exclusive：提问是有副作用的交互（占用终端、留下记录），
        # 不该和别的工具并行跑。
        parallelism=PARALLEL_EXCLUSIVE,
    )


def _parse_options(raw: str | None) -> list[str]:
    if not raw:
        return []
    text = str(raw).strip().strip("[]")
    return [p.strip().strip("'\"") for p in text.replace("，", ",").split(",") if p.strip()]


def _extract_answer(note: str) -> str:
    """从 Confirmer 的 note 里取回用户原文。

    note 形如 `用户回答: 'fix the bug'` —— 剥掉包装，留下正文。
    """
    if not note:
        return ""
    text = note.split(":", 1)[-1].strip()
    return text.strip("'\"") or text


def _unavailable(question: str) -> str:
    """非交互环境下的回答 —— 不回退成「随便猜」，而是要求显式化不确定性。"""
    return (
        "当前环境无法向用户提问（非交互）。\n"
        "请**不要**默默选一个意图就动手。改为：\n"
        f"  1. 就这个问题（{question}）给出你的判断，"
        "并在回答**开头**明确写出「我假设你是想 ___」；\n"
        "  2. 先只做**可逆**的部分（读代码、给出观察和建议），"
        "把改动留在建议里而不是直接落盘；\n"
        "  3. 如果确实需要动手，优先选择最容易回退的做法，并说明如何回退。"
    )
