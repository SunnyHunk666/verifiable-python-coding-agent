"""Hold an Agent run's state and attach checkpoint recovery."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent.runtime.goal_state import GoalState
from core.context import RuntimeContext, get_context
from core.memory import ConversationMemory
from core.node import Flow
from memory import MemoryManager
from tools.executor import ToolExecutor, ToolResult


@dataclass
class AgentRuntime:
    """一次 agent 初始化的完整产物，供交互模式（run_chat）和评测 runner 共用。

    把「怎么初始化 agent」（记忆/工具/Flow）和「谁驱动循环」
    （交互的 input 循环 vs 评测的 goal 循环）解耦。
    """

    flow: Flow
    goal: GoalState
    conv_mem: ConversationMemory
    executor: ToolExecutor
    memory_manager: MemoryManager
    system_prompt: str

    # 本次运行的状态容器。节点持有同一个引用，子 agent 用 fork() 另起一份。
    # 保留默认值是为了兼容旧调用方（它们会用全局当前上下文兜底）。
    context: RuntimeContext | None = None

    # ---- 断点续跑（可选，默认关闭）----
    # 挂在这一层而不是 core：core 只提供一个 on_step 空钩子，
    # 快照怎么存、存什么，全由 agent 侧决定。和 metrics_collector 的
    # 注入方式一致，不破坏分层。
    checkpoint_dir: Path | None = None
    # 从快照恢复时，开始时已经走过的步数。0 表示全新运行。
    # 调用方（评测 runner）用它把 steps 接着累计，而不是从 0 重算 ——
    # 否则续跑出来的步数会低估，效率指标失去可比性。
    resumed_step: int = 0
    # 续跑前的计数基线（tool_calls / tool_errors / tokens_* 等）。
    # `_counters()` 用「基线 + 本次增量」保证续跑后累计值不丢；
    # 单跑时它是空 dict，行为与加基线之前完全一致。
    _counter_baseline: dict[str, Any] = field(default_factory=dict)
    # 恢复时「执行了但结果未知、且未重跑」的调用。非空说明本次运行建立在
    # 一个不确定的前提上 —— 评测报告该据此标记结果不完全可信，而不是
    # 把它当一次干净运行参与统计。
    _uncertain_calls: list[dict[str, Any]] = field(default_factory=list)
    # 副作用审计日志（启用 checkpoint 时才有）
    _journal: Any = None

    def enable_checkpoint(self, directory: str | Path, *, resume: bool = True) -> "AgentRuntime":
        from agent.persistence.checkpoint import CheckpointLease
        if self._journal is not None:
            self._journal.close()
        lease = CheckpointLease(Path(directory))
        try:
            result = self._enable_checkpoint(directory, resume=resume)
        except BaseException:
            lease.close()
            raise
        self._journal.on_close = lease.close
        return result

    def _enable_checkpoint(self, directory: str | Path, *, resume: bool = True) -> "AgentRuntime":
        """开启断点续跑：每步结束后把状态原子落盘到 directory/checkpoint.json。

        Returns self，便于链式调用（`_build_agent(...).enable_checkpoint(d)`）。
        """
        from agent.persistence.checkpoint import (
            JOURNAL_FILENAME,
            CheckpointStore,
            SideEffectJournal,
        )

        self.checkpoint_dir = Path(directory)
        self.context["verification_checkpoint_files"] = tuple(
            self.checkpoint_dir.resolve() / name for name in ("checkpoint.json", JOURNAL_FILENAME, ".checkpoint.lock")
        )
        if self._journal is not None:
            self._journal.close()
        if not resume:
            # Preserve old evidence, but never load it into a new evaluation run.
            token = uuid.uuid4().hex
            for name in ("checkpoint.json", JOURNAL_FILENAME):
                old = self.checkpoint_dir / name
                if old.exists():
                    backup = self.checkpoint_dir / f"{name}.previous.{token}"
                    backup.resolve().relative_to(self.checkpoint_dir.resolve())
                    old.replace(backup)
        store = CheckpointStore(self.checkpoint_dir / "checkpoint.json")
        from agent.persistence.contract_identity import contract_id
        from agent.persistence.recovery import checkpoint_state, restore_state, validate_files, validate_state
        spec = getattr(getattr(self, "goal", None), "spec", None)
        self._contract_identity = contract_id(spec) if getattr(spec, "plan", None) is not None else None
        # 副作用审计日志：有副作用的工具执行前后各记一行。
        # 它比 checkpoint.json 更细，能区分「跑完了」和「跑了一半」。
        journal = SideEffectJournal(self.checkpoint_dir / JOURNAL_FILENAME)
        self.executor.side_effect_journal = journal
        self._journal = journal

        # ---- 恢复：先把已完成工具调用的结果灌回 executor，再定起点 ----
        snap = store.load()
        if snap is not None:
            validate_state(self, snap)
            latest = journal.latest_state()
            if latest is not None:
                validate_state(self, latest)
                if latest.get("counters", {}).get("tool_calls", 0) > snap.get("counters", {}).get("tool_calls", 0):
                    snap = {**snap, **latest}
            validate_files(snap)
        if snap is not None and not self._workspace_matches(snap):
            # 快照属于**另一个工作目录** → 绝不能恢复。
            # 实测踩到过：评测任务每次 setup() 都会重建沙盒文件，而快照
            # 记录「edit utils.py 已经做完了」。于是恢复后 agent 被告知
            # 「这步已完成」，但 utils.py 其实是刚写出来的初始内容 ——
            # agent 基于一个不成立的前提继续跑，还会把已经"完成"的步骤
            # 当成不用再做。这比不恢复更危险：**状态和现实不一致**。
            print("[Checkpoint] 快照的工作目录与当前不符，忽略该快照（从头开始）")
            snap = None
        if self._contract_identity and snap is None and journal.path.exists() and journal.path.stat().st_size:
            raise ValueError("side-effect journal exists without a matching checkpoint; reconcile before resuming")
        if snap is not None:
            # 两个来源合并，**日志优先** —— 它粒度更细（单工具级 vs 轮次级），
            # 更接近真相。checkpoint.json 里的 done_tool_calls 可能落后一整轮。
            merged: dict[str, dict[str, Any]] = dict(snap.get("done_tool_calls") or {})
            merged.update(journal.replayable())
            if merged:
                self.executor.replay_cache = {
                    k: ToolResult(
                        tool_call_id=k,
                        content=v.get("content", ""),
                        is_error=bool(v.get("is_error")),
                    )
                    for k, v in merged.items()
                }
            # 消息游标：把历史截断回快照记录的长度。
            # **注意**：截断的是「回到那一刻」的语义，不是「丢弃」——
            # 崩溃后重新加载的历史里，快照之后的消息可能是半成品。
            resume_from = int(snap.get("messages_len", 0))
            self.resumed_step = int(snap.get("step", 0))
            self.conv_mem.truncate(resume_from)
            if getattr(self, "context", None) is not None:
                restore_state(self, snap)
            # 计数回灌。**必须在 truncate 之后**：_done_tool_calls 从历史里
            # 捞调用，而它只该统计「活下来的那部分历史」对应的计数。
            restored = self._restore_counters(snap.get("counters") or {})
            print(
                f"[Checkpoint] 从快照恢复：第 {self.resumed_step} 步 / "
                f"{resume_from} 条消息 / 已跳过 {len(self.executor.replay_cache)} 个工具调用"
                f" / 计数 {restored}"
            )
            # ---- 第三种状态：执行了但结果未知 ----
            paused = (not self.goal.active and self.goal.outcome == "blocked" and self.goal.recovery_uncertain)
            self._resolve_unknown_side_effects(journal)
            if paused and not self.goal.recovery_uncertain:
                self.goal.active = True
                self.goal.outcome = None
                self.goal.block_reason = None
                self.goal.completion = None

        def _on_step(step: int, last_action: str) -> None:
            store.save({
                "step": step,
                "last_action": last_action,
                "messages_len": len(self.conv_mem.messages),
                # 工作区指纹：这份快照描述的状态，是在哪个工作目录下成立的。
                # 恢复前会比对，不一致就拒绝恢复（见 _workspace_matches）。
                "workspace": self._workspace_fingerprint(),
                # 已完成的工具调用 → 恢复时跳过，防止重复副作用
                "done_tool_calls": self._done_tool_calls(),
                # 计数：token / 轮次 / 工具次数 —— 恢复后能接着累计，
                # 而不是从 0 重算（否则成本指标会低估）
                "counters": self._counters(),
                **(checkpoint_state(self) if getattr(self, "context", None) is not None else {}),
            })

        self.flow.on_step = _on_step
        if getattr(self, "context", None) is not None:
            self.executor.state_snapshot = lambda: checkpoint_state(self)
        return self

    def _workspace_fingerprint(self) -> str:
        """当前工作目录的指纹 —— 用来判断快照是不是属于这个工作区。

        为什么需要它：快照存的是「agent 走到哪了」，隐含一个前提 ——
        「它当时操作的那个工作区还在原样」。这个前提经常不成立
        （评测每次 setup() 重建沙盒；用户换了目录；临时目录被系统清了）。
        前提不成立时恢复，等于让 agent 相信一份**与现实不符**的状态。

        指纹使用运行时工作区的绝对路径、设备与文件身份，避免普通文件新增
        导致目录 mtime 变化而误拒绝恢复。已修改文件另用 SHA256 校验；
        这不是对整个依赖环境的内容快照。
        """
        try:
            ctx = getattr(self, "context", None)
            cwd = Path(ctx.get("cwd", Path.cwd()) if ctx is not None else Path.cwd()).resolve()
            info = cwd.stat()
            return f"{cwd}|{info.st_dev}:{info.st_ino}"
        except OSError:
            return ""

    def _workspace_matches(self, snap: dict[str, Any]) -> bool:
        """快照记录的工作区指纹是否和当前一致。

        老快照没有这个字段（版本升级前写的）→ 返回 True，
        即**沿用旧行为**，不因为这个改动把已有快照全部作废。
        """
        recorded = snap.get("workspace")
        if not recorded:
            return True
        return recorded == self._workspace_fingerprint()

    def _resolve_unknown_side_effects(self, journal) -> None:
        """处理「执行了但结果未知」的副作用 —— **问用户，不替他赌**。

        这是三段式恢复里最容易被忽略、但最要命的一支：

            done 有记录        → 用记录，不重跑          （安全）
            intent 有、done 无 → **这里**：问用户
            都没有             → 正常执行              （安全）

        为什么必须问、不能默认任一选择：
            默认重跑 → 对真实工作目录可能是第二次 rm -rf / 第二个 commit，
                       **不可逆**；
            默认跳过 → 如果它其实没跑完（比如 cp 到一半），文件处于半成品
                       状态，agent 会基于错误的前提继续，**错误会传播**。
            两个默认都错，所以把决策交回用户。

        用户回答 y（认为没完成）→ 从 replay_cache 里**移除**该 id，
        让它这轮正常执行一次；回答 n → 保留在 cache 里，重放旧结果（跳过）。
        非交互环境拿不到答复 → **不重跑**（保守），并记入报告。
        """
        unknown = journal.unresolved()
        if not unknown:
            return
        if getattr(self, "goal", None) is not None:
            self.goal.file_changes_partial = True

        try:
            from agent.safety.confirm import get_confirmer
            confirmer = get_confirmer()
        except ImportError:
            print(f"[Checkpoint] ⚠️ {len(unknown)} 个工具结果未知，但确认通道不可用 → 一律不重跑")
            self._uncertain_calls = unknown
            return

        print(f"\n[Checkpoint] ⚠️ 发现 {len(unknown)} 个副作用工具执行到一半就中断了：")
        for rec in unknown:
            print(f"    · {rec.get('name')}({_short_json(rec.get('arguments'))})")

        unresolved_kept: list[dict[str, Any]] = []
        for rec in unknown:
            cid = rec.get("id")
            res = confirmer.confirm_unknown_tool_state(
                name=rec.get("name", "?"),
                arguments=str(rec.get("arguments", "")),
                call_id=str(cid),
            )
            if res.decision == "approve":
                # 用户认为它没完成 → 撤掉重放缓存，让它这轮真跑一次
                self.executor.replay_cache.pop(cid, None)
                print(f"    → {cid}: 将重新执行一次")
            else:
                # 拒绝 / 拿不到答复 → 保留重放缓存（跳过），并记下来
                self.executor.replay_cache.setdefault(
                    cid, ToolResult(tool_call_id=str(cid),
                                    content="[恢复] 该调用结果未知，按用户选择跳过未重跑",
                                    is_error=False))
                unresolved_kept.append(rec)
                print(f"    → {cid}: 跳过，不重跑")

        # 挂到 runtime 上，供评测报告标记「本次运行结果不完全可信」
        self._uncertain_calls = unresolved_kept
        if getattr(self, "goal", None) is not None:
            self.goal.recovery_uncertain = bool(unresolved_kept)

    def _done_tool_calls(self) -> dict[str, dict[str, Any]]:
        """从对话历史里收出「已执行完」的工具调用及其结果。

        为什么从历史里捞而不是另建一张表：
            历史本来就是唯一真相（tool 消息按 tool_call_id 回填）。
            再维护一张并行表 = 双写，两者不一致时无从判断谁对。
        """
        out: dict[str, dict[str, Any]] = {}
        for msg in self.conv_mem.messages:
            if msg.get("role") == "tool" and msg.get("tool_call_id"):
                out[msg["tool_call_id"]] = {
                    "content": msg.get("content", ""),
                    "is_error": False,   # 历史里没有 error 位，见下
                }
        # 错误位从 executor 的执行记录补：历史消息不含 is_error 字段，
        # 而对错误结果的重放要保住 is_error，否则恢复后 agent 会把
        # 一个失败的工具调用当成成功，判断依据就错了。
        if hasattr(self.executor, "_last_results"):
            for cid, res in self.executor._last_results.items():
                if cid in out:
                    if res.metadata.get("side_effect_unknown"):
                        del out[cid]
                    else:
                        out[cid]["is_error"] = res.is_error
        return out

    def _counters(self) -> dict[str, Any]:
        """token / 工具调用次数等累计量，供恢复后接着累计。

        **每个字段都是「基线 + 本次增量」。** 单跑（基线为 0）时结果和不加
        基线时完全一样，所以这个改动对现有行为零影响 —— 只有续跑才会
        看到差别。基线在 `_restore_counters` 里从快照灌入。

        为什么必须加基线（修复的 bug）：
            原先这些量全部从**当前内存对象**现算：`executor.total_executed`、
            `mc.tool_errors`、`get_client().total_tokens()`。续跑时这些都是
            新进程里的全新对象，从 0 开始 —— 于是快照里辛苦存下的 counters
            **没有任何人读**，续跑的 token / 工具计数从 0 重算，成本指标
            静默低估。写了一份没人读的状态，比不写更坏：它看起来是对的。
        """
        b = self._counter_baseline
        # ---- 工具调用：executor 的实测值 ----
        c: dict[str, Any] = {
            "tool_calls": b.get("tool_calls", 0) + getattr(self.executor, "total_executed", 0),
            # replayed 是「本次运行跳过了多少」，不累计 —— 它是排查信息，
            # 不是进度指标（续跑时它恰好说明恢复起了作用，累加反而失真）。
            "replayed": len(getattr(self.executor, "replayed", [])),
        }
        mc = (
            self.context if self.context is not None else get_context()
        ).get("metrics_collector")
        if mc is not None:
            c.update({
                "tool_errors": b.get("tool_errors", 0) + mc.tool_errors,
                "hallucinated_tools": b.get("hallucinated_tools", 0) + mc.hallucinated_tools,
                "iterations": len(mc.trace),
            })
        else:
            # 没有 collector 时也要把基线带出去，否则下一次快照会把它们丢掉
            for k in ("tool_errors", "hallucinated_tools"):
                if k in b:
                    c[k] = b[k]
        try:
            from core.llm_client import get_client
            # ⚠️ token **不加基线** —— 它和上面几个量的性质不同：
            # 累加器在恢复时已被 _restore_counters 灌入了基线（见那里的说明），
            # total_tokens() 返回的**已经是**「续跑前 + 续跑后」的总量。
            # 这里再加一次基线就是重复计数（实测会得到 3500 而非 2000）。
            # 换句话说：tool_calls 的源从 0 开始所以要加基线，
            # token 的源已经被抬到基线了，所以不能加。
            tin, tout = get_client().total_tokens()
            c["tokens_input"], c["tokens_output"] = tin, tout
            # 前缀缓存：跟 token 一样是**全局累加器**，所以同样不加基线。
            # reported_calls 用来区分「命中 0」和「供应商不报」——
            # 没有它，hit_rate=0 会被误读成「缓存完全没用」。
            _cs = get_client().cache_stats()
            c["tokens_cache_hit"] = _cs["hit_tokens"]
            c["tokens_cache_miss"] = _cs["miss_tokens"]
            c["cache_reported_calls"] = _cs["reported_calls"]
            c["llm_calls"] = _cs["calls"]
        except Exception:
            # 拿不到就沿用基线，别把已有的值写没
            for k in ("tokens_input", "tokens_output"):
                if k in b:
                    c[k] = b[k]
        return c

    def _restore_counters(self, counters: dict[str, Any]) -> dict[str, Any]:
        """把快照里的计数灌回本进程，返回实际生效的字段（供日志展示）。

        两类计数的恢复方式**不同**，因为它们的数据源性质不同：

        ① 累加型（tool_calls / tool_errors / tokens_*）
           源是计数器，本进程从 0 开始 → 记成**基线**，由 `_counters()`
           做「基线 + 增量」。这样续跑期间新产生的量会正确叠加上去。

        ② 派生型（iterations）
           源是 `len(mc.trace)`，而 trace 是**本进程内**的列表，恢复后
           天然从 0 重新计。灌基线会让它变成「旧轮次 + 新轮次」的混合数，
           和 trace 的实际长度对不上 → **不灌，保持 0**，由本次运行重新累计。

        token 要特殊处理：`total_tokens()` 是**进程内累加器**的求和，
        评测在任务开始前会 `reset_tokens()` 拿「本任务净消耗」。所以这里
        先 reset 再灌基线，让累加器初值 = 续跑前的总量 —— 这样评测末尾
        那次 `total_tokens()` 读到的仍然是「整个任务」的净消耗，
        **评测侧那行代码不用动**。
        """
        applied: dict[str, Any] = {}
        for k in ("tool_calls", "tool_errors", "hallucinated_tools",
                  "tokens_input", "tokens_output"):
            if k in counters:
                self._counter_baseline[k] = counters[k]
                applied[k] = counters[k]

        try:
            from core.llm_client import get_client
            if "tokens_input" in applied or "tokens_output" in applied:
                client = get_client()
                client.reset_tokens()
                # 把基线直接塞回累加器，使 total_tokens() 从续跑前的值开始加。
                # 累加器结构是 {model: [entries]}，这里造一条「汇总条目」而非
                # 伪造多次调用 —— 它只被 total_tokens() 求和，不参与别的统计。
                client._accumulator.setdefault("__resumed__", []).append({
                    "prompt_tokens": applied.get("tokens_input", 0),
                    "completion_tokens": applied.get("tokens_output", 0),
                })
        except Exception as exc:
            print(f"[Checkpoint] token 基线未能恢复（计数会从 0 重算）: {exc}")

        return applied


def _short_json(raw: Any, limit: int = 90) -> str:
    """把参数摘要成一行，用于确认提示和日志。"""
    import json as _json
    try:
        s = raw if isinstance(raw, str) else _json.dumps(raw, ensure_ascii=False)
    except (TypeError, ValueError):
        s = str(raw)
    return s if len(s) <= limit else s[:limit] + "…"
