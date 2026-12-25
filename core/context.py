"""Agent 运行时上下文 —— 一次运行的全部可变状态。

为什么需要它：
    原先 `core/node.py` 里是一个模块级 `shared = {}`。单 agent 时没问题，
    但它把「这一次运行的状态」和「进程的状态」绑在了一起：
      - 两个 agent 实例会共享同一份 conv_mem / executor / verify_ledger；
      - 并行评测要靠子进程隔离，同一进程内无法跑两个任务；
      - 子 agent 一旦出现，就会直接污染主 agent 的消息和账本。

    所以这里把状态收成一个对象，由 `_build_agent` 创建、显式传给节点。
    节点拿到的 ctx 是固定的，不再去全局里查。

兼容层：
    `shared` 仍然可用，但它现在是一个转发到「当前上下文」的代理。
    evals/、examples/、既有测试大量使用 `shared[...]`，M1 的目标是
    「状态可被隔离」，不是「改遍所有调用方」。新代码请直接用 ctx。
"""

from __future__ import annotations

from collections.abc import Iterator, MutableMapping
from typing import Any


class RuntimeContext(dict[str, Any]):
    """一次 agent 运行的状态容器。

    刻意做成 dict 子类而不是 dataclass：现有代码全部是 `ctx["conv_mem"]`
    和 `ctx.get(...)`，改成属性访问会把「拆全局」变成「重写调用方」。
    """

    # 「一次运行」才有的状态。fork 给子 agent 时必须重置：
    #   conv_mem        消息历史（子 agent 不该看到主 agent 的全部对话）
    #   tool_executor   执行器（重放缓存、计数器都绑定单次运行）
    #   verify_ledger   验证状态（子 agent 的探索不能算主 agent 已验证）
    #   metrics_collector / _ask_counter / _goal_iteration  同上
    RUNTIME_KEYS = frozenset({
        "conv_mem",
        "tool_executor",
        "verify_ledger",
        "metrics_collector",
        "_ask_counter",
        "_goal_iteration",
    })

    def fork(self) -> "RuntimeContext":
        """给子 agent 开一份新上下文：继承配置，丢弃运行态。

        子 agent 需要 system_prompt / tools / cwd / memory_manager 这些
        配置，但消息、执行器和账本必须各走各的 —— 否则一次探索会把
        主 agent 的对话和验证状态一起改写。

        **不会切换全局当前上下文**：调用方把返回的 ctx 显式传给子 agent
        的节点即可。这样两个子 agent 可以同时存在，而不会互相把
        `shared` 指向对方。工具集合也允许在 fork 后按类型覆盖
        （例如只读子 agent 换成 read/grep/glob）。
        """
        return RuntimeContext({
            key: value for key, value in self.items()
            if key not in self.RUNTIME_KEYS
        })


# 当前上下文。刻意用普通全局而不是 ContextVar：
#   memory/tools.py 在 ToolExecutor 的工作线程里读 shared["memory_manager"]，
#   而 ContextVar 不会自动传播到线程池 —— 换过去会让记忆工具在新线程里
#   拿到空上下文。M1 靠「节点持有显式 ctx」隔离，不靠线程局部存储。
_current_context: RuntimeContext = RuntimeContext()


def get_context() -> RuntimeContext:
    """返回当前上下文。节点应优先使用构造时注入的 ctx。"""
    return _current_context


def set_context(context: RuntimeContext) -> RuntimeContext:
    """把 context 设为当前上下文（兼容层 shared 会转发到它）。"""
    global _current_context
    _current_context = context
    return context


def new_context(**values: Any) -> RuntimeContext:
    """创建一份新上下文，并设为当前上下文。"""
    return set_context(RuntimeContext(**values))


class SharedProxy(MutableMapping[str, Any]):
    """`shared[...]` 的兼容代理 —— 读写都落到「当前上下文」。

    只给旧调用方用。新代码请持有 `RuntimeContext` 并显式传递，
    这样即使当前上下文被切换，节点看到的仍然是它自己那份状态。
    """

    def __getitem__(self, key: str) -> Any:
        return get_context()[key]

    def __setitem__(self, key: str, value: Any) -> None:
        get_context()[key] = value

    def __delitem__(self, key: str) -> None:
        del get_context()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(get_context())

    def __len__(self) -> int:
        return len(get_context())

    def __contains__(self, key: object) -> bool:
        return key in get_context()

    def get(self, key: str, default: Any = None) -> Any:
        return get_context().get(key, default)

    def clear(self) -> None:
        get_context().clear()

    def __repr__(self) -> str:
        return f"shared -> {get_context()!r}"


shared = SharedProxy()
