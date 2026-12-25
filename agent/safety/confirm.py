"""需要人类确认时的统一通道 —— checkpoint 恢复和 safety 拦截共用。

## 为什么要有这个模块（它修的是一个真实断头）

`tools/builtins/bash.py` 里 safety 判定 `needs_confirm` 时，做的是：

    if result.blocked or result.needs_confirm:
        return {"blocked": True, "message": msg}      # ← 只阻断，不问人

`SafetyResult.to_message()` 会打印「[CONFIRM] 此命令需要你确认后才执行」，
**但没有任何代码去问用户** —— 命令就此失败，LLM 拿到一句「需要确认」
却无从确认，只能换别的写法硬绕。

实测代价（pytest-5254）：
    agent 执行 `cd /tmp && curl ...` → 被判定 DANGEROUS → [CONFIRM]
    → 无人可问 → 这一步白烧 → agent 只好拆成不带 cd 的版本重试

**在有人值守的终端里这是设计缺陷；在无人评测里直接等于失败。**

## 设计要点

**① 同步阻塞 + 可注入回调。**
    默认实现是 `input()`（CLI 场景最自然）。但确认逻辑本身**不假设有终端** ——
    调用方可以注入自己的 prompt 函数，接 UI 时换成前端确认框即可。
    这个分层几乎不增加代码，却让「恢复/拦截」逻辑与交互形态解耦。

**② 非交互环境下必须能"不阻塞"。**
    评测、CI、后台任务里没有 stdin。这时 `input()` 会 EOFError 或永久挂起。
    所以有 `interactive` 开关：关掉时**不询问，直接返回预设的默认答案**，
    并把「本该询问但没问」记下来 —— 静默降级比挂死好，但也不能装作没发生。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal

# 确认请求的三种归宿
Decision = Literal["approve", "reject", "unavailable"]


@dataclass
class ConfirmRequest:
    """一次待确认的操作。"""

    kind: str                 # "safety" | "checkpoint_unknown" —— 便于 UI 分类展示
    summary: str              # 一句话说明要确认什么
    detail: str = ""          # 展开细节（命令原文 / 工具名+参数）
    options: tuple[str, ...] = ("y", "n")


@dataclass
class ConfirmResult:
    decision: Decision
    note: str = ""

    @property
    def approved(self) -> bool:
        return self.decision == "approve"


def _default_prompt(req: ConfirmRequest) -> str:
    """CLI 下的默认询问方式。"""
    print()
    print("=" * 66)
    print(f"[需要确认] {req.summary}")
    if req.detail:
        for line in req.detail.splitlines():
            print(f"    {line}")
    print("=" * 66)
    try:
        return input("继续？(y/n): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return ""


class Confirmer:
    """确认通道。**同步阻塞**，但交互方式可替换。

    Args:
        prompt_fn: 询问函数，收 ConfirmRequest 返回用户输入字符串。
            默认是 `input()`。接 UI 时换成自己的实现即可 ——
            确认逻辑不依赖终端。
        interactive: 是否允许真正阻塞询问。
            False 时**不询问**，直接返回 "unavailable"，由调用方按
            各自的保守策略处理（checkpoint 会因此不重跑，见下）。
    """

    def __init__(
        self,
        prompt_fn: Callable[[ConfirmRequest], str] | None = None,
        interactive: bool = True,
    ) -> None:
        self.prompt_fn = prompt_fn or _default_prompt
        self.interactive = interactive
        # 记录所有确认，便于事后审计（评审演示时也是很好的素材）
        self.history: list[tuple[ConfirmRequest, ConfirmResult]] = []
        self.unavailable_count = 0

    def ask(self, req: ConfirmRequest) -> ConfirmResult:
        """发出确认请求。**绝不抛异常** —— 确认通道坏了不该拖垮 agent。"""
        if not self.interactive:
            self.unavailable_count += 1
            res = ConfirmResult(
                decision="unavailable",
                note="非交互环境，未询问用户",
            )
            self.history.append((req, res))
            return res

        try:
            answer = (self.prompt_fn(req) or "").strip().lower()
        except Exception as exc:      # 回调是自己注入的，可能什么都抛
            res = ConfirmResult(decision="unavailable", note=f"询问失败: {exc}")
            self.history.append((req, res))
            return res

        approved = answer in ("y", "yes", "是", "1")
        res = ConfirmResult(
            decision="approve" if approved else "reject",
            note=f"用户回答: {answer!r}",
        )
        self.history.append((req, res))
        return res

    def confirm_safety(self, command: str, reason: str) -> ConfirmResult:
        """safety 拦到 DANGEROUS 命令时的确认入口。"""
        return self.ask(ConfirmRequest(
            kind="safety",
            summary="安全审查判定此命令为危险操作，需要你确认后才执行",
            detail=f"命令: {command}\n原因: {reason}",
        ))

    def confirm_unknown_tool_state(self, name: str, arguments: str,
                                   call_id: str) -> ConfirmResult:
        """checkpoint 恢复时，发现工具「执行了但结果未知」的确认入口。

        **这是不重跑的兜底**：宁可停下来问，也不盲目重跑 ——
        对真实工作目录来说，重跑一条 rm -rf 的代价远大于中断一次。
        """
        return self.ask(ConfirmRequest(
            kind="checkpoint_unknown",
            summary=(
                "上一步执行到一半就中断了，无法判断它是否已经完成。"
                "盲目重跑可能有重复副作用（如重复删除、重复提交）"
            ),
            detail=(
                f"工具: {name}\n"
                f"参数: {arguments}\n"
                f"调用 id: {call_id}\n\n"
                "回答 y = 认为它没完成，重新执行一次\n"
                "回答 n = 认为它已完成或要跳过，不重跑"
            ),
        ))


# 进程级默认实例。评测/CI 里可整体换成 non-interactive。
_default: Confirmer | None = None


def get_confirmer() -> Confirmer:
    """取全局 Confirmer。

    默认交互模式由环境变量 `OPENCLAW_NONINTERACTIVE` 决定：
    评测/CI 设成 1，`ask()` 就返回 unavailable 而不挂死等输入。
    """
    global _default
    if _default is None:
        import os
        non_interactive = os.environ.get("OPENCLAW_NONINTERACTIVE", "").strip() not in ("", "0", "off")
        _default = Confirmer(interactive=not non_interactive)
    return _default


def set_confirmer(c: Confirmer | None) -> None:
    """替换全局 Confirmer（接 UI / 写测试用）。"""
    global _default
    _default = c
