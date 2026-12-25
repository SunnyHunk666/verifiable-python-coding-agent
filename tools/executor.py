"""Tool executor for parsing and running LLM tool calls.

Supports grouped parallel execution:
  - "safe" tools (read/grep/find/ls) — run concurrently, no side effects
  - "caution" tools (search) — run concurrently with semaphore throttling
  - "exclusive" tools (write/edit/bash) — run serially after safe/caution complete
"""

from __future__ import annotations

import json
import hashlib
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from pathlib import Path
from threading import Semaphore
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent))

from tools.builtins import get_builtin_tools
from tools.builtins.tool_def import MAX_RESULT_CHARS, PARALLEL_EXCLUSIVE

# ---------------------------------------------------------------------------
# 并行执行配置
# ---------------------------------------------------------------------------

MAX_PARALLEL_WORKERS = 8          # 线程池上限（工具是 IO-bound，8 个足够）
CAUTION_SEMAPHORE = 4             # caution 工具的并发信号量（限流网络/资源调用）
PER_CALL_TIMEOUT = 30             # 单次工具执行（不含重试）超时（秒）
# 调用级 timeout 的硬上限。模型可以要更长时间，但不能没有上限：
# 外层（评测/CLI）还有整任务超时，这里不封顶等于把 kill 权交给外层，
# 结果从「工具超时」变成「进程被杀」，连输出都拿不到。
MAX_CALL_TIMEOUT = 1800
# 工具自己也会超时（bash 的 subprocess timeout、run_tests 的 verify）。
# 声明了具体预算时多等一点，让工具先触发 —— 它能把「命令超时」作为
# 结构化结果交回来，executor 先砍就只剩一句没有输出的 TimeoutError。
TOOL_TIMEOUT_GRACE = 15
TOOL_MAX_RETRIES = 2              # 可重试错误的最大重试次数（exclusive 工具不重试）
RETRY_BASE_DELAY = 1.0            # 指数退避基数（秒）
# 单个 execute 最坏耗时 ≈ PER_CALL_TIMEOUT × (1 + TOOL_MAX_RETRIES) + 退避总和(1s+2s) ≈ 93s
# 整体并行阶段超时取 120s 兜底，防止极端情况下拖死主流程。
PARALLEL_TIMEOUT = 120.0          # 并行阶段整体超时（秒）

# ---------------------------------------------------------------------------
# 层 2 兜底截断 — 保护上下文不被单个工具的大结果撑爆
# 各工具内部已有层 1 截断（read 2000行、grep 100条 等），
# 此处是最后的安全红线，任何工具结果都不能超过此上限。
# ---------------------------------------------------------------------------

class UncertainToolTimeout(TimeoutError):
    """A state-changing call was still running when the deadline elapsed."""


@dataclass(slots=True)
class ToolCall:
    """A normalized tool call parsed from an assistant message."""

    id: str
    name: str
    arguments: dict[str, Any]

    @classmethod
    def from_openai_item(cls, item: dict[str, Any]) -> "ToolCall":
        """Parse one OpenAI-style tool call item."""
        function = item.get("function", {})
        arguments = function.get("arguments", {})
        if isinstance(arguments, str):
            arguments = _safe_json_loads(arguments)
        if not isinstance(arguments, dict):
            arguments = {}
        return cls(
            id=item.get("id", ""),
            name=function.get("name", ""),
            arguments=arguments,
        )


@dataclass(slots=True)
class ToolResult:
    """Result of one tool execution.

    `metadata` 是给**评测/轨迹**用的结构化事实，不是给 LLM 的内容：
    bash 的 exit_code、write/edit 的 file_effect、异常类型。放在这里而不是
    解析 content 字符串，因为 content 会被截断、会被包装成自然语言，
    下游再正则反推既不可靠也和后端实现耦合。

    字段全部有默认值：老代码 `ToolResult(id, content, is_error)` 的写法不变。
    """

    tool_call_id: str
    content: str
    is_error: bool = False
    duration_ms: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_message(self) -> dict[str, str]:
        """Convert to a standard tool message for conversation history."""
        return {
            "role": "tool",
            "tool_call_id": self.tool_call_id,
            "content": self.content,
        }


class ToolExecutor:
    """Parse assistant messages and execute referenced tools.

    execute_all() uses grouped parallel execution:
      1. safe + caution tools  run in parallel (ThreadPoolExecutor)
      2. exclusive tools      run serially, after parallel group completes
      Results are always returned in the original tool_calls order.
    """

    def __init__(self) -> None:
        self.tools = get_builtin_tools()
        self.tool_map = {tool.name: tool for tool in self.tools}
        # 断点恢复用：{tool_call_id: ToolResult}。
        # 挂在这里而不是全局 shared，是因为它天然属于「执行器」的职责 ——
        # execute() 是唯一的执行入口，也应该是唯一的「跳过」入口。
        self.replay_cache: dict[str, ToolResult] = {}
        self.replayed: list[str] = []   # 本次运行跳过了哪些调用（供报告展示）
        # 本次运行实际执行过的调用结果。存它是为了快照能拿到 is_error ——
        # 对话历史里的 tool 消息**不含**错误位，只从历史重建会把失败的
        # 工具调用当成成功的，恢复后 agent 的判断依据就错了。
        self._last_results: dict[str, ToolResult] = {}
        self.total_executed = 0
        # 副作用审计日志（可选）。由 checkpoint 层注入；None = 不记。
        # 放在 executor 上而不是全局，理由同 replay_cache：execute() 是
        # 唯一的执行入口，也应该是唯一的"记账"入口。
        self.side_effect_journal = None
        # 写操作守卫（可选）。签名 (ToolCall) -> str | None：
        # 返回非空字符串 = 拒绝执行，字符串就是给模型看的理由。
        # 放在 execute() 是因为它是单调用/并行/串行三条路径的唯一汇合点；
        # 只在 execute_all 拦会漏掉并行分支。
        self.mutation_guard = None
        self.before_execute = None
        self.after_execute = None
        self.uncertain_call: str | None = None
        self.serial_dispatch = None
        self.state_snapshot = None
        self.replay_signatures: dict[str, str] = {}
        self._request_signatures: dict[str, str] = {}

    # ------------------------------------------------------------------
    # 解析
    # ------------------------------------------------------------------

    def parse_tool_calls(self, assistant_message: dict[str, Any]) -> list[ToolCall]:
        """
        Parse tool calls from a single assistant message.

        Supported format:
        - OpenAI: message.tool_calls
        """
        openai_calls = assistant_message.get("tool_calls")
        if isinstance(openai_calls, list):
            return [ToolCall.from_openai_item(item) for item in openai_calls]

        return []

    # ------------------------------------------------------------------
    # 工具分类
    # ------------------------------------------------------------------

    @staticmethod
    def _classify_calls(
        tool_calls: list[ToolCall],
        tool_map: dict,
    ) -> tuple[list[tuple[int, ToolCall]], list[tuple[int, ToolCall]], list[tuple[int, ToolCall]]]:
        """将 tool_calls 按 parallelism 级别分为三组。

        每组保存 (原始下标, ToolCall)，用于结果按序落位。

        Returns:
            (safe_calls, caution_calls, exclusive_calls)
        """
        safe: list[tuple[int, ToolCall]] = []
        caution: list[tuple[int, ToolCall]] = []
        exclusive: list[tuple[int, ToolCall]] = []

        for idx, tc in enumerate(tool_calls):
            tool = tool_map.get(tc.name)
            level = getattr(tool, "parallelism", "safe") if tool else "safe"
            if level == "exclusive":
                exclusive.append((idx, tc))
            elif level == "caution":
                caution.append((idx, tc))
            else:
                safe.append((idx, tc))

        return safe, caution, exclusive

    # ------------------------------------------------------------------
    # 单工具执行（线程安全）
    # ------------------------------------------------------------------

    def _execute_with_timeout(self, tool: Any, arguments: dict[str, Any]) -> Any:
        """在独立线程中执行工具，单次执行超时抛内建 TimeoutError。

        用一次性线程池 + future.result(timeout=...) 实现跨平台超时
        （signal.alarm 仅 Unix 可用）。超时后 shutdown(wait=False) 立即返回，
        后台线程自然结束，结果被丢弃。
        """
        # 工具可以自带预算（Tool.timeout），模型也可以在调用参数里指定。
        # 跑测试这类工具必须能超过 30s，否则超时抛的是 TimeoutError，
        # LLM 看到「工具超时」而非「测试失败」—— 反馈循环拿到的信号就错了。
        budget = _resolve_timeout(tool, arguments)

        pool = ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(tool.execute, **arguments)
            try:
                return future.result(timeout=budget)
            except FutureTimeoutError:
                cancelled = future.cancel()
                if future.done() and not cancelled:
                    return future.result()
                if not cancelled and _changes_state(tool):
                    hint = ' Adjust "timeout" only after reconciling this call.' if _declares_timeout(tool) else ""
                    raise UncertainToolTimeout(
                        f"Tool '{tool.name}' timed out after {budget:g}s. Its effects are unknown. "
                        "Inspect the workspace before retrying." + hint
                    )
                # 只报「超时了」不够：模型不知道这个参数存在时会原样重试同一
                # 条命令。三次运行 5 次 30s 超时里，2 次根本没传 timeout。
                hint = ("；如果命令确实需要更久，在调用参数里传 "
                        '"timeout": <秒>') if _declares_timeout(tool) else ""
                raise TimeoutError(
                    f"Tool '{tool.name}' timed out after {budget:g}s{hint}"
                )
        finally:
            pool.shutdown(wait=False)

    def execute(self, tool_call: ToolCall) -> ToolResult:
        """执行单个工具调用，带错误分类 + 超时 + 可重试错误的自动重试。

        时间性错误（超时 / 网络抖动）会在本层重试 TOOL_MAX_RETRIES 次，
        确定性错误（参数错 / 文件不存在 / 权限拒绝）立即返回错误。
        exclusive 工具（可能不幂等）不重试。
        重试耗尽后返回 is_error 结果（回传 LLM 决策），绝不抛异常。

        Thread-safe: each call creates its own result object with no shared state.
        """
        # ---- 断点恢复：这一步在崩溃前已经执行过，直接用当时的结果 ----
        # **必须在这里拦，而且必须在 tool_map 查找之前。**
        # 放在 execute() 而不是 execute_all()：execute_all 有「单调用快速路径」
        # 和并行分支两条路，只拦一条会漏；而 execute() 是所有路径的唯一汇合点。
        # 漏拦的后果不是少个结果，是**重复副作用**（write/rm/git commit 跑两次）。
        # Guards may normalize cwd/path; never mutate the saved assistant request.
        tool_call = ToolCall(tool_call.id, tool_call.name, dict(tool_call.arguments))
        tool = self.tool_map.get(tool_call.name)
        if self.uncertain_call is not None and tool is not None and _changes_state(tool):
            return ToolResult(tool_call.id, "A previous tool timed out with unknown effects. Inspect the workspace first.",
                              is_error=True, metadata={"error_kind": "uncertain_side_effect"})
        signature = hashlib.sha256(json.dumps(
            {"name": tool_call.name, "arguments": tool_call.arguments},
            sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        cached = self.replay_cache.get(tool_call.id)
        if cached is not None:
            expected = self.replay_signatures.get(tool_call.id)
            if expected is not None and expected != signature:
                return ToolResult(tool_call.id, "Replay call ID reused with different arguments",
                                  is_error=True, metadata={"error_kind": "replay_conflict"})
            self.replayed.append(tool_call.id)
            return cached

        # ---- 只读边界：普通对话里拒绝任何会写文件的调用 ----
        # 必须在 journal.record_intent 之前：一次被拒绝的调用没有发生，
        # 不能留下「执行过但结果未知」的审计记录，否则崩溃恢复会把它
        # 当成可能需要重跑的副作用。
        guard = self.mutation_guard
        if guard is not None:
            refused = guard(tool_call)
            if refused:
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=refused,
                    is_error=True,
                    metadata={
                        "error_kind": "mutation_blocked",
                        "blocked_tool": tool_call.name,
                    },
                )

        if self.before_execute is not None:
            self.before_execute(tool_call)
        self._request_signatures[tool_call.id] = signature

        # ---- 副作用审计日志：有副作用的工具，执行前后各记一行 ----
        # 为什么只给 exclusive 记（用户提的分流思路）：
        #   只读工具（read/grep/ls…）重跑无害，攒到循环边界统一写快照就够了；
        #   有副作用的工具（write/edit/bash/git_commit）一旦"跑了但没记住"，
        #   恢复时就会重跑 —— 对真实工作目录意味着重复删除 / 重复提交。
        #   按 parallelism 分流，把落盘成本只花在有风险的地方。
        #
        # 为什么记 intent（而不只是记 done）：
        #   只记 done 的话，「崩在工具执行中途」和「根本没跑过」看起来一样，
        #   恢复时只能盲重跑。有了 intent 就能区分出第三种状态 ——
        #   **执行了但结果未知** —— 交给用户确认，而不是替你赌一把。
        journal = self.side_effect_journal
        guarded = tool is not None and _changes_state(tool)
        if journal is not None and guarded and not tool_call.id:
            return ToolResult("", "Checkpointed side effects require a call ID", is_error=True,
                              metadata={"error_kind": "missing_call_id"})
        if journal is not None and guarded and tool_call.id:
            if journal.record_intent(tool_call.id, tool_call.name, tool_call.arguments) is False:
                return ToolResult(tool_call.id, "Checkpoint journal unavailable; side effect not executed",
                                  is_error=True, metadata={"error_kind": "journal_unavailable"})

        started = time.perf_counter()
        result = self._execute_uncached(tool_call)
        # 计时放在 execute()：它是所有路径（单调用 / 并行 / 串行）的唯一汇合点，
        # 也把重试与超时等待算进去 —— 那才是这次调用真实占用的墙钟时间。
        result.duration_ms = round((time.perf_counter() - started) * 1000, 2)
        self.total_executed += 1
        if self.after_execute is not None:
            self.after_execute(tool_call, result)
        if tool_call.id:
            self._last_results[tool_call.id] = result
        if journal is not None and guarded and tool_call.id and not result.metadata.get("side_effect_unknown"):
            if self.state_snapshot is not None:
                journal.record_done(tool_call.id, result.content, result.is_error,
                                    state=self.state_snapshot())
            else:
                journal.record_done(tool_call.id, result.content, result.is_error)
        return result

    def _execute_uncached(self, tool_call: ToolCall) -> ToolResult:
        """真正的执行逻辑（不含重放跳过）。见 execute() 的说明。"""
        tool = self.tool_map.get(tool_call.name)
        if not tool:
            return ToolResult(
                tool_call_id=tool_call.id,
                content=f"Tool '{tool_call.name}' not found",
                is_error=True,
                metadata={"error_kind": "tool_not_found"},
            )

        # 在工具跑之前取一次文件状态。write 的返回值只有一句自然语言，
        # 事后无法区分「新建复现脚本」和「改仓库文件」——而这两者
        # 对行为指标的含义完全相反（前者是验证脚手架，后者是代码改动）。
        pre_meta = _pre_call_metadata(tool_call)

        # 只有非 exclusive 工具才自动重试（exclusive 可能不幂等，重复执行有副作用）
        if _changes_state(tool):
            max_retries = 0
        else:
            max_retries = TOOL_MAX_RETRIES

        for attempt in range(max_retries + 1):
            try:
                raw_result = self._execute_with_timeout(tool, tool_call.arguments)
            except Exception as exc:
                if isinstance(exc, UncertainToolTimeout) or not _is_retryable_tool_error(exc) or attempt == max_retries:
                    # 不可重试，或重试次数耗尽 → 返回错误回传 LLM
                    meta = dict(pre_meta)
                    meta["error_kind"] = type(exc).__name__
                    if isinstance(exc, UncertainToolTimeout):
                        meta["side_effect_unknown"] = True
                        self.uncertain_call = tool_call.id or tool_call.name
                    return ToolResult(
                        tool_call_id=tool_call.id,
                        content=f"Error: {exc}",
                        is_error=True,
                        metadata=meta,
                    )
                # 可重试且还有次数 → 指数退避后重试
                time.sleep(_retry_delay(attempt))
                continue

            # ---- 成功：转字符串 + 层 2 兜底截断 ----
            # 工具可以在 dict 里显式给 is_error=True 表示「工具跑了，但这次调用
            # 没做成」（bash 的安全层拦截就是这样返回的）。不认这个标记的话，
            # 命令根本没执行也会被记成成功，错误率指标静默失真。
            explicit_error = False
            if isinstance(raw_result, dict) and raw_result.get("is_error"):
                explicit_error = True
            meta = _result_metadata(tool_call, raw_result, pre_meta)
            if isinstance(raw_result, dict) and tool_call.name in _WRITE_TOOLS and "file_change" in raw_result:
                raw_result = dict(raw_result)
                raw_result.pop("file_change")
            if _changes_state(tool) and meta.get("side_effect_unknown"):
                self.uncertain_call = tool_call.id or tool_call.name
                explicit_error = True
            if explicit_error:
                meta["explicit_error"] = True
                if isinstance(raw_result, dict):
                    raw_result = {k: v for k, v in raw_result.items() if k != "is_error"}
            content = _stringify_result(raw_result)

            # 各工具内部已有层 1 截断，此处是安全红线
            if len(content) > MAX_RESULT_CHARS:
                meta["truncated"] = True
                meta["content_chars"] = len(content)
                truncated = content[:MAX_RESULT_CHARS]
                suffix = (
                    f"\n\n[截断] 原始结果共 {len(content)} 字符，"
                    f"已截断至前 {MAX_RESULT_CHARS} 字符。"
                    "请缩小参数范围（如 grep 加 limit、read 加 offset/limit）后重试。"
                )
                content = truncated + suffix

            return ToolResult(
                tool_call_id=tool_call.id,
                content=content,
                is_error=explicit_error,
                metadata=meta,
            )

        # 理论不可达（循环最后一次要么返回成功、要么返回错误）
        return ToolResult(
            tool_call_id=tool_call.id,
            content=f"Error: max retries ({max_retries}) exhausted",
            is_error=True,
            metadata={"error_kind": "max_retries"},
        )

    # ------------------------------------------------------------------
    # 分组并行执行（核心）
    # ------------------------------------------------------------------

    def execute_all(self, tool_calls: list[ToolCall]) -> list[ToolResult]:
        """Execute all tool calls with grouped parallelism.

        Execution plan:
          Phase 1 (parallel):   safe calls run unbounded
                                caution calls run with semaphore throttling
          Phase 2 (serial):     exclusive calls run one-by-one in original order

        Results are assembled in original tool_calls order regardless of
        completion time — LLM sees tool results matching its call order.

        Single-call fast path: no thread pool overhead.
        """
        if not tool_calls:
            return []
        if self.serial_dispatch is not None and self.serial_dispatch():
            return [self.execute(call) for call in tool_calls]

        # ---- 单调用快速路径 ----
        if len(tool_calls) == 1:
            return [self.execute(tool_calls[0])]

        safe, caution, exclusive = self._classify_calls(tool_calls, self.tool_map)

        # ---- 预分配结果数组 ----
        results: list[ToolResult | None] = [None] * len(tool_calls)

        # ---- Phase 1: 并行执行 safe + caution ----
        parallel_group = safe + caution
        if parallel_group:
            # caution 工具需要信号量限流，safe 工具不受限
            caution_names = {tc.name for _, tc in caution}
            semaphore = Semaphore(CAUTION_SEMAPHORE) if caution else None

            self._run_parallel(
                calls=parallel_group,
                results=results,
                caution_names=caution_names,
                semaphore=semaphore,
            )

        # ---- Phase 2: 串行执行 exclusive ----
        for idx, tc in exclusive:
            results[idx] = self.execute(tc)

        # 所有结果都应该非 None（除非 execute 抛了异常但被捕获了）
        return [r if r is not None else ToolResult(
            tool_call_id="",
            content="Internal error: execution slot unfilled",
            is_error=True,
        ) for r in results]

    def _run_parallel(
        self,
        calls: list[tuple[int, ToolCall]],
        results: list[ToolResult | None],
        caution_names: set[str],
        semaphore: Semaphore | None,
    ) -> None:
        """在线程池中并发执行一组工具调用，结果按原始下标落位。

        单个工具的「超时 + 重试」已在 execute() 内部处理（有界），
        这里只负责并发调度 + 一个宽松的整体阶段超时兜底。

        Args:
            calls: [(原始下标, ToolCall), ...]
            results: 预分配的结果数组（原地修改）
            caution_names: caution 工具名集合（需要限流）
            semaphore: caution 工具的并发信号量，None 表示无限流
        """
        with ThreadPoolExecutor(max_workers=MAX_PARALLEL_WORKERS) as pool:
            futures: dict[Any, int] = {}  # future → 原始下标

            for idx, tc in calls:
                if tc.name in caution_names and semaphore is not None:
                    future = pool.submit(self._execute_with_semaphore, tc, semaphore)
                else:
                    future = pool.submit(self.execute, tc)
                futures[future] = idx

            try:
                # 阶段超时不能比这一批里任何一个工具的预算还短，否则
                # 声明了 900s 的 run_tests 会被 120s 的阶段兜底先砍掉
                # （同 `_resolve_timeout` 修的是同一类问题：声明的预算没生效）。
                for future in as_completed(futures, timeout=_stage_timeout(calls, self.tool_map)):
                    idx = futures[future]
                    try:
                        results[idx] = future.result()
                    except Exception as exc:
                        results[idx] = ToolResult(
                            tool_call_id="",
                            content=f"Parallel execution error: {exc}",
                            is_error=True,
                        )
            except FutureTimeoutError:
                # 整体阶段超时（极端兜底）：把尚未落位的结果标记为超时
                for future, idx in futures.items():
                    if results[idx] is None:
                        results[idx] = ToolResult(
                            tool_call_id="",
                            content="Tool execution timed out (parallel stage)",
                            is_error=True,
                        )

            # ---- 取消尚未完成的 future（不阻塞主流程） ----
            for future in futures:
                if not future.done():
                    future.cancel()

    def _execute_with_semaphore(
        self, tool_call: ToolCall, semaphore: Semaphore
    ) -> ToolResult:
        """带信号量限流的工具执行 — 用于 caution 级别工具。"""
        acquired = semaphore.acquire(timeout=PER_CALL_TIMEOUT)
        if not acquired:
            return ToolResult(
                tool_call_id=tool_call.id,
                content="Tool execution throttled: semaphore timeout",
                is_error=True,
            )
        try:
            return self.execute(tool_call)
        finally:
            semaphore.release()


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _stage_timeout(calls: list[tuple[int, "ToolCall"]], tool_map: dict) -> float:
    """并行阶段的兜底超时：取该批调用里最长的预算，且不低于 PARALLEL_TIMEOUT。

    并行阶段原先固定 120s，但 run_tests 声明的是 RUN_TESTS_TIMEOUT + 15。
    只要它和别的工具被同一轮调用，就会被阶段兜底先砍 —— 模型看到的又是
    「工具超时」，而不是测试结果。最坏情况与串行执行一致（等最长那个）。
    """
    budgets = [_resolve_timeout(tool_map.get(tc.name), tc.arguments)
               for _, tc in calls]
    return max([PARALLEL_TIMEOUT, *budgets])


def _as_seconds(value: Any) -> float | None:
    """把 timeout 解析成正的秒数；不认识的一律当「没给」。

    `bool` 要单独排除（`True` 是 `int` 的子类）；NaN/0/负数都当没给 ——
    模型偶尔会传 `"timeout": "30s"` 或 `0`，静默退回默认值比抛错好：
    这个参数只影响调度，不该让调用本身失败。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not (0 < seconds < float("inf")):
        return None
    return seconds


def _changes_state(tool: Any) -> bool:
    return getattr(tool, "parallelism", "safe") == PARALLEL_EXCLUSIVE


def _declares_timeout(tool: Any) -> bool:
    """调用参数里的 timeout，这个工具**认不认**。

    只看工具对 LLM 暴露的 schema：参数没声明却在预算里认它，等于让一个
    会抛 TypeError 的参数影响调度。bash 声明了，所以它的 timeout 生效。
    """
    params = getattr(tool, "parameters", None)
    if not isinstance(params, dict):
        return False
    props = params.get("properties")
    return isinstance(props, dict) and "timeout" in props


def _resolve_timeout(tool: Any, arguments: dict[str, Any]) -> float:
    """本次调用该等多久：调用参数 / 工具声明，取大的，再兜底默认值。

    2026-11-05 实测：agent 传 `timeout: 1800` 跑测试，仍被
    `Tool 'bash' timed out after 30s` 砍掉。bash() 实现了这个参数、
    schema 也暴露了它，只有 executor 没看 —— 接口上「可配」不等于
    链路真的生效。

    取 max 而不是「参数优先」：工具声明的是**下限**（run_tests 知道自己
    至少要 RUN_TESTS_TIMEOUT），模型要更多时间可以加，但把它改小没有
    意义，只会让工具内部的超时更早被 executor 抢先。
    """
    requested = (_as_seconds(arguments.get("timeout"))
                 if _declares_timeout(tool) else None)
    declared = _as_seconds(getattr(tool, "timeout", None))
    chosen = max((v for v in (requested, declared) if v is not None), default=None)
    if chosen is None:
        return PER_CALL_TIMEOUT
    return min(chosen, MAX_CALL_TIMEOUT) + TOOL_TIMEOUT_GRACE


def _is_retryable_tool_error(exc: Exception) -> bool:
    """判断工具异常是否可重试。

    可重试 = 时间性错误（超时 / 网络抖动），同样的请求过一会儿可能成功；
    确定性错误（参数错 / 文件不存在 / 权限拒绝）重试一万次也是同样的失败。
    """
    return isinstance(exc, (TimeoutError, ConnectionError))


def _retry_delay(attempt: int) -> float:
    """指数退避 + 随机抖动（复用 llm_client 的退避思想）。"""
    delay = RETRY_BASE_DELAY * (2 ** attempt) * random.uniform(0.5, 1.5)
    return min(delay, 60.0)


def _safe_json_loads(value: str) -> Any:
    """Load JSON safely and fall back to empty dict."""
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return {}


_WRITE_TOOLS = {"write", "edit", "apply_patch"}


def _pre_call_metadata(tool_call: ToolCall) -> dict[str, Any]:
    """执行前能确定的事实：目标路径、文件是不是这次新建的。

    只看 path 参数，不需要工具配合返回结构化结果 —— 因此对第三方/自定义
    工具也成立（只要它遵守 write/edit 的 path 约定）。
    """
    if tool_call.name not in _WRITE_TOOLS:
        return {}
    path = tool_call.arguments.get("path")
    if not isinstance(path, str) or not path.strip():
        return {}
    try:
        target = Path(path).expanduser()
        if not target.is_absolute():
            base = tool_call.arguments.get("cwd") or Path.cwd()
            target = Path(base) / target
        created = not target.exists()
    except (OSError, TypeError):
        created = None
    return {"path": path.replace("\\", "/"), "created": created}


def _result_metadata(
    tool_call: ToolCall, raw_result: Any, pre_meta: dict[str, Any],
) -> dict[str, Any]:
    """从工具返回值里抽结构化事实，供 trace / 行为指标使用。

    只抽**确定**的东西：bash 的 exit_code、write/edit 的文件效果。
    不从 content 文本里正则猜「测试过没过」——那条路在截断面前必然失效。
    """
    meta = dict(pre_meta)
    name = tool_call.name
    args = tool_call.arguments

    # 工具自带的结构化事实（ToolOutput.metadata）。对 LLM 仍是普通字符串，
    # 但执行器能把 run_tests 的 test_ok 之类带进轨迹。
    extra = getattr(raw_result, "metadata", None)
    if isinstance(extra, dict):
        meta.update(extra)

    if isinstance(raw_result, dict):
        exit_code = raw_result.get("exit_code")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            meta["exit_code"] = exit_code
        if raw_result.get("timed_out") is True:
            meta["error_kind"] = "timeout"
        if raw_result.get("side_effect_unknown") is True:
            meta["side_effect_unknown"] = True

    if name == "write" and isinstance(args.get("content"), str):
        meta["file_effect"] = {
            "path": meta.get("path"),
            "created": meta.get("created"),
            "bytes": len(args["content"].encode("utf-8")),
        }
    elif name in ("edit", "apply_patch"):
        effect: dict[str, Any] = {
            "path": meta.get("path"),
            "created": meta.get("created", False),
        }
        if name == "edit":
            old = str(args.get("old_text", ""))
            new = str(args.get("new_text", ""))
            delta = new.count("\n") - old.count("\n")
            result = raw_result if isinstance(raw_result, dict) else {}
            effect["lines_added"] = result.get("lines_added", max(0, delta))
            effect["lines_removed"] = result.get("lines_removed", max(0, -delta))
        if isinstance(raw_result, dict) and raw_result.get("first_changed_line") is not None:
            effect["first_changed_line"] = raw_result["first_changed_line"]
        meta["file_effect"] = effect
    change = raw_result.get("file_change") if isinstance(raw_result, dict) else meta.pop("file_change", None)
    if name in _WRITE_TOOLS and "file_effect" in meta and isinstance(change, dict):
        meta["file_effect"]["write_receipt"] = change
    return meta


def _stringify_result(value: Any) -> str:
    """Convert tool return value to a printable string."""
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def demo() -> None:
    """演示解析和执行"""
    print("=" * 60)
    print("Tool 执行器演示")
    print("=" * 60)

    executor = ToolExecutor()

    # 模拟 LLM 返回的 assistant 消息
    assistant_message: dict[str, Any] = {
        "role": "assistant",
        "content": "我来查看目录",
        "tool_calls": [
            {
                "id": "call_abc123",
                "type": "function",
                "function": {
                    "name": "ls",
                    "arguments": '{"path": "tools"}'
                }
            },
            {
                "id": "call_def456",
                "type": "function",
                "function": {
                    "name": "bash",
                    "arguments": '{"command": "pwd"}'
                }
            }
        ]
    }

    print("\n1. LLM 返回的消息:")
    print(f"   Content: {assistant_message['content']}")
    print(f"   Tool calls: {len(assistant_message['tool_calls'])}")

    # 解析 tool calls
    print("\n2. 解析 tool calls:")
    tool_calls = executor.parse_tool_calls(assistant_message)
    for tc in tool_calls:
        print(f"   - {tc.name}({tc.arguments})")

    # 执行工具
    print("\n3. 执行工具（分组并行）:")
    results = executor.execute_all(tool_calls)
    for tc, r in zip(tool_calls, results):
        status = "ERROR" if r.is_error else "OK"
        print(f"   [{status}] {tc.name} -> {r.content[:80]}...")

    # 转换为 messages
    print("\n4. 转换为 messages 追加到 context:")
    for r in results:
        msg = r.to_message()
        print(f"   {msg}")


if __name__ == "__main__":
    demo()
