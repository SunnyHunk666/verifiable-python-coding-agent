from __future__ import annotations
from typing import Any, Callable, Dict, Optional, Tuple, Iterable
import time

# 兼容层：旧代码里的 shared 现在转发到 RuntimeContext。
# 状态本身不再住在这里 —— 见 core/context.py 的说明。
from core.context import RuntimeContext, get_context, set_context, shared

__all__ = [
    "Node",
    "Flow",
    "RuntimeContext",
    "get_context",
    "set_context",
    "shared",
]

class Node:
    """
    同步节点：exec(payload) 返回 (action, next_payload)，支持重试。
    """

    def __init__(self, max_retries: int = 1, wait: float = 0) -> None:
        self.successors: Dict[str, "Node"] = {}
        self._action: str = "default"
        self.max_retries, self.wait = max_retries, wait

    def exec(self, payload: Any) -> Tuple[str, Any]:  # pragma: no cover - 需要子类实现
        raise NotImplementedError

    def _exec(self, payload: Any) -> Tuple[str, Any]:
        for cur_retry in range(self.max_retries):
            try:
                return self.exec(payload)
            except Exception as e:
                if cur_retry == self.max_retries - 1:
                    raise e
                if self.wait > 0:
                    time.sleep(self.wait)
        raise RuntimeError("Unexpected error in Node._exec")

    def __rshift__(self, other: "Node") -> "Node":
        self.successors[self._action] = other
        self._action = "default"
        return other

    def __sub__(self, action: str) -> "Node":
        if not isinstance(action, str):
            raise TypeError("Action must be a string")
        self._action = action or "default"
        return self


class Flow:
    """
    同步编排器：按 action 依次执行节点。

    内置安全阀：max_steps 防止 ReAct 循环无限乒乓。
    单次 flow.run() 不会超过 max_steps 次节点跃迁。
    """

    # 默认最大步数，每次 ChatNode → ToolCallNode 跃迁算一步
    DEFAULT_MAX_STEPS = 50

    def __init__(self, start: Optional[Node] = None) -> None:
        self.start = start
        self.last_steps = 0  # 最近一次 run() 的节点跃迁步数（供评测统计 steps）
        # 每步结束后的回调，默认空实现 —— core 不知道快照/埋点的存在。
        # 挂在 Flow 而不是全局，是为了将来能把状态收成实例（多会话）时，
        # 钩子跟着实例走，不用再去全局里找。
        self.on_step: Optional[Callable[[int, str], None]] = None

    def run(
        self,
        payload: Any = None,
        max_steps: int | None = None,
    ) -> Tuple[Optional[str], Any]:
        """执行流程直到终端节点或超过 max_steps。

        Args:
            payload: 传给首节点的初始数据。
            max_steps: 最大节点跃迁次数，默认 DEFAULT_MAX_STEPS（50）。

        Returns:
            (last_action, payload) — 如果超限退出，last_action 为 "max_steps"。
        """
        limit = max_steps if max_steps is not None else self.DEFAULT_MAX_STEPS
        step = 0
        curr, last_action = self.start, "default"
        while curr:
            if step >= limit:
                self.last_steps = step
                print(
                    f"[Flow] 已执行 {step} 步，超过上限 {limit}，强制退出。"
                    f" 最后 action: {last_action!r}"
                )
                self._notify_step(step, "max_steps", curr)
                return "max_steps", payload
            try:
                last_action, payload = curr._exec(payload)
            except Exception as exc:
                self.last_steps = step
                print(
                    f"[Flow] 节点 {type(curr).__name__} 执行异常（第 {step + 1} 步）: {exc}"
                )
                self._notify_step(step, "error", curr)
                return "error", payload
            curr = curr.successors.get(last_action)
            step += 1
            # 循环边界 = 天然的安全点：此刻 conv_mem 已写、工具已跑完、
            # 没有半成品状态。快照只在这里存，绝不在 _exec() 中途存。
            self._notify_step(step, last_action, curr)
        self.last_steps = step
        return last_action, payload

    def _notify_step(self, step: int, last_action: str, curr: Optional["Node"]) -> None:
        """调用 on_step 回调。**回调异常绝不能影响主流程** ——
        快照/埋点是旁路能力，它坏了不该让 agent 整个崩掉。"""
        if self.on_step is None:
            return
        try:
            self.on_step(step, last_action)
        except Exception as exc:
            print(f"[Flow] on_step 回调异常（已忽略）: {exc}")
