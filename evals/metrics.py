"""Agent-level 评测的指标采集与汇总（纯逻辑，不依赖 LLM / 工具 / Flow）。

和 test_*.py 的单元测试不同，这里面向「跑真实任务」的过程指标。三件事：
  1. MetricsCollector —— 挂在 agent loop 里，记录工具调用与错误，做软死循环检测
  2. TaskReport —— 单次任务运行的完整指标快照
  3. summarize —— 把一批 TaskReport 汇总成指标 dict（支持按 meta 分桶）

MetricsCollector 只记录 + 计算，不主动发起任何工具或 LLM 调用，
因此可以用假数据直接单测（见 test_metrics.py）。

接入真实 loop 时（见 run_eval.py）：
    mc = MetricsCollector()
    for tc, result in zip(tool_calls, results):
        mc.record_tool_call(tc.name, tc.arguments, result.is_error,
                            tool_exists=(tc.name in executor.tool_map),
                            result_content=result.content)
    level = mc.note_turn()   # 推进 streak 并返回 loop_level（0-3）
    if level >= 3:
        # 硬断本轮，避免继续烧 token
        ...
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from collections import Counter
from dataclasses import dataclass, field
from typing import Any


def _verification_trace(value):
    """Retain command facts, not repeated full-suite output/node payloads."""
    if not isinstance(value, dict) or not isinstance(value.get("commands"), list):
        return None
    commands = []
    for command in value["commands"]:
        if not isinstance(command, dict):
            continue
        row = {key: deepcopy(command[key]) for key in ("command", "exit_code", "status", "ok", "skipped", "counts")
               if key in command}
        observed = command.get("pytest")
        if isinstance(observed, dict):
            items = observed.get("items", [])
            errors = observed.get("collection_errors", [])
            if isinstance(items, list) and isinstance(errors, list):
                outcomes = Counter()
                for item in items:
                    phases = item.get("phases", {}) if isinstance(item, dict) else {}
                    call = phases.get("call", {}) if isinstance(phases, dict) else {}
                    status = call.get("outcome") if isinstance(call, dict) else None
                    outcomes[status if isinstance(status, str) else "not_executed"] += 1
                row["pytest"] = {"collected_nodes": len(items), "collection_error_count": len(errors),
                                 "collection_errors": list(errors)[:20], "collection_errors_truncated": len(errors) > 20,
                                 "call_outcomes": dict(outcomes)}
        commands.append(row)
    return {"commands": commands}


@dataclass
class TaskReport:
    """单次任务运行结束后汇总的指标快照。"""

    task_id: str
    passed: bool                       # 判分器结论
    grader_reason: str = ""            # 判分器给的说明（为什么过/不过）

    # meta 用于分桶（难度/能力维度等），如 {"difficulty": "hard", "skill": "debug"}
    meta: dict[str, Any] = field(default_factory=dict)

    # ---- 过程指标 ----
    # done / done_unverified / blocked / stalled / max_steps / error /
    # incomplete / loop_break / timeout / extract_failed
    # done_unverified 和 done 必须分开：前者是「改过文件但从未验证通过」
    # 的收工声明，混进 done 会高估成功率。
    outcome: str = "done"
    # 仅 outcome == "blocked" 时有值：agent 自述的阻塞原因。
    # 它不是给统计用的，是给人看的 —— 「卡在哪」决定了下一步该修框架
    # 还是该补环境。
    block_reason: str = ""
    # ⚠️ 两个「步数」口径不同，别混着读（实测 6214 就踩过）：
    #   steps       —— Flow **节点跃迁**次数。一次 LLM 轮次 = ChatNode +
    #                  ToolCallNode 两次跃迁，所以它约等于「轮次 × 2」。
    #   trace_steps —— **LLM 轮次**数，即 trace 的条目数。
    # 6214 的 steps=49 / trace=24 不是矛盾，是 49 ≈ 2×24+1。
    # 效率指标看 steps，排查看 trace_steps，两者不可互相换算。
    steps: int = 0                     # Flow 节点跃迁次数（非轮次）
    iterations: int = 0                # 外层 goal 迭代数
    # 空转干预被插入的次数（见 evals/runner/stall_guard.py）。
    # 0 不代表「没空转」——没空转和干预未接线在报告上长得一样，
    # 所以这个字段要和 outcome 一起看：stalled 且 nudges=0，说明提醒没生效
    # 或者根本没走到；outcome=stalled 且 nudges>0 才是「提醒了还是不动手」。
    stall_nudges: int = 0
    # 收工提醒次数（A/B 开关 OPENCLAW_COMPLETION_NUDGE，默认关）。
    # 为 0 可能是「没触发」也可能是「开关没开」—— 看 report.summary.settings
    # 里的 completion_nudge（off 时这个字段恒为 0，不能当「没被重喂过」读）。
    completion_nudges: int = 0
    # 验证闸门拒绝收工的次数（goal_complete 回「你还不能收工」）。
    # 和 completion_nudges 是两回事：后者受 OPENCLAW_COMPLETION_NUDGE 控制
    # （默认关），前者只要改过文件就会触发。60 题批次里 completion_nudges=0
    # 是开关没开，不是闸门没拦 —— 要看闸门行为就得看这个字段。
    verify_gate_rejections: int = 0
    # 本任务最强的一次绿信号来源："full"（全量套件）/ "targeted"（指定文件）
    # / "none"（没绿过）。ever_green 是布尔，答不了「绿的是不是全量」；
    # 这个字段让「跑过全量」和「只跑了一个定向文件」在统计上分开 ——
    # 不猜覆盖关系（只有测试框架知道），只如实记录命令范围。
    green_scope: str = "none"
    # git_commit 实际产生的提交数，以及「验证红了但仍然提交」的次数。
    # 后者是默认 blocking=False 下的常态（工具文本里只写一句「仅供参考，
    # 未阻止提交」）；不记成字段，这个行为在报告里完全看不见。
    git_commits: int = 0
    committed_while_red: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    tool_errors_by_name: dict[str, int] = field(default_factory=dict)
    hallucinated_tools: int = 0        # 调用了不存在的工具
    loop_detected: bool = False        # 软信号：死循环（原地打转/周期/无进展）
    loop_pattern: str = ""             # 卡住时重复的 (tool, args)

    # ---- 经济指标 ----
    tokens_input: int = 0
    tokens_output: int = 0
    # 前缀缓存：tokens_input 是**原始计数**，命中缓存的那部分实际按 1/10
    # 左右计费。三个字段必须一起看：
    #   cache_reported_calls == 0 → 供应商不报，命中率未知
    #   否则 hit_rate = hit / (hit + miss)，才是真正被复用的比例
    tokens_cache_hit: int = 0
    tokens_cache_miss: int = 0
    cache_reported_calls: int = 0
    llm_calls: int = 0
    duration_s: float = 0.0

    # ---- 逐步骤轨迹 ----
    # 每个元素是一次「LLM 回复 → 工具批量执行」：
    #   {"seq", "iteration", "content", "reasoning", "tokens": {input,output},
    #    "tool_calls": [{name, arguments, is_error, exists, result_preview,
    #                    result_tail_preview, duration_ms, exit_code,
    #                    error_kind, file_effect, test_ok, verify_scope,
    #                    committed, committed_while_red, verification_ok}],
    #    "loop_level", "note"}
    # exit_code / error_kind / file_effect 可能为 None：None = 没观测到，
    # 尤其不要当成 0（exit_code=0 表示命令成功）。
    # 单独存一份而不是塞进 meta：这是排查用的流水，不该参与分桶统计，
    # 也方便报告里把它剥掉再落盘（见 run_eval._strip_trace）。
    trace: list[dict[str, Any]] = field(default_factory=list)

    # 这条记录的轨迹在哪个目录。默认为空 = 「和报告 meta.traces_dir 同一次运行」。
    # 非空只出现在**跨运行拼接**的记录上：--resume 跨了一次运行时，早先的
    # 记录仍在旧 run_id 的目录里，报告 meta 只指向新的那一份。
    # 不记它，体检脚本会在新目录里找不到这些题的轨迹，报成「轨迹缺失」——
    # 和落盘缺陷长得一模一样（见 check_traces._find）。
    traces_dir: str = ""


class MetricsCollector:
    """挂在 agent loop 里的过程指标收集器。

    只负责记录 + 计算，不主动发起任何工具或 LLM 调用。
    """

    LOOP_WINDOW = 3        # 原地打转：连续 N 次 (tool, args) 完全相同
    REPEAT_WINDOW = 6      # 周期循环：滑动窗口大小（A→B→A→B 这类）
    REPEAT_THRESHOLD = 3   # 周期循环：窗口内同一 (tool, args) 出现 ≥N 次
    RESULT_WINDOW = 4      # 无进展：连续 N 次结果内容指纹相同
    CYCLE_MAX_PERIOD = 6   # 真周期检测：最大周期 p（ABCABC 这类 p≥3 的盲区）
    CYCLE_REPEATS = 2      # 真周期检测：至少连续重复 2 个完整周期

    def __init__(self) -> None:
        self.tool_calls = 0
        self.tool_errors = 0
        self.hallucinated_tools = 0
        self.tool_errors_by_name: dict[str, int] = {}
        self.tool_trace: list[tuple[str, str]] = []   # (name, canonical_args)
        self.result_trace: list[str | None] = []      # 结果指纹，与 tool_trace 对齐
        self._loop_streak = 0                         # 连续命中循环的轮数（时间升级用）
        self.trace: list[dict[str, Any]] = []         # 逐步轨迹，见 TaskReport.trace
        self._trace_seq = 0                           # 全局步骤计数（跨 iteration 累加）
        self._pending: dict[str, Any] | None = None   # 已开步、尚未收步的那一步
        self._last_iteration: int = 0                 # 最近一次 begin_step 的轮次
        # 已收步的条数。落盘线程只写到这里为止 —— 一步在 begin_step 时
        # tool_calls 还是空的，工具要等执行完才挂上去；此时若已经把这一步
        # 写进 JSONL，写下的就是一个**永远缺工具调用的假轮次**。
        # 详见 task_worker._spawn_trace_writer 里的实测数据。
        self.closed_steps: int = 0

    @staticmethod
    def _preview(text: str, limit: int) -> str:
        """截断成单行预览。

        工具结果最长可到 MAX_RESULT_CHARS（12000 字符 ≈ 3000 token），
        整段塞进 trace 会让结果文件膨胀到几 MB。这里按字符截断并压成一行，
        足够定位「哪一步出了什么错」，真要全文还有沙盒和 worker.log。
        """
        if not text:
            return ""
        flat = " ".join(text.split())
        if len(flat) <= limit:
            return flat
        return flat[:limit] + f"…(+{len(flat) - limit} 字)"

    def begin_step(self, iteration: int, content: str = "",
                   reasoning: str = "") -> dict[str, Any]:
        """开一步：记下 LLM 这一步说了什么、想调哪些工具。

        必须由 begin/end 成对调用，因为一次 LLM 回复里的多个工具调用要归到
        同一步下 —— 否则 trace 里会出现若干条只有工具、没有模型意图的孤儿记录，
        排查时看不出模型当时在想什么。
        """
        # 上一步没显式 end_step（record_tool_result_step 补的孤儿步）：
        # 开新步说明它已经不可能再变，按已收计，否则落盘会一直卡在那一条。
        if self._pending is not None:
            self.closed_steps += 1
        self._trace_seq += 1
        self._last_iteration = iteration      # 补步时沿用，避免孤儿记录 iteration 为 0
        step = {
            "seq": self._trace_seq,
            "iteration": iteration,
            "content": self._preview(content, 2000),
            "reasoning": self._preview(reasoning, 1000),
            "tool_calls": [],
            "loop_level": 0,
            "note": "",
            # 这一步 LLM 调用本身的用量（不含工具）。任务总数不够用：
            # 评审里要回答「哪一步在烧钱」，必须能在 step 级别归因。
            "tokens": {"input": 0, "output": 0},
        }
        self.trace.append(step)
        self._pending = step
        return step

    @staticmethod
    def _tail(text: str, limit: int) -> str:
        """保留结果**末尾**的预览，不压成一行。

        `_preview` 从前面截断，适合看「模型说了什么」；但测试输出、栈信息
        的关键结论都在最后（pytest 的 summary、`exit code`）。旧 trace 里
        pytest 的失败信息就是这样丢掉的 —— 只留了前 600 字。
        这里保留换行，让人一眼看到最后几行。
        """
        if not text:
            return ""
        text = str(text).strip()
        if len(text) <= limit:
            return text
        return "…" + text[-limit:]

    def note_step_usage(self, input_tokens: int, output_tokens: int) -> None:
        """把这次 LLM 调用的用量挂到当前步的 `tokens` 上。

        用 provider 返回的 `usage`，而不是全局累计值做差 —— 后者会混入
        记忆提取等 utility 调用，按步归因就假了。
        """
        if self._pending is None:
            return
        tokens = self._pending.setdefault("tokens", {"input": 0, "output": 0})
        tokens["input"] += max(0, int(input_tokens or 0))
        tokens["output"] += max(0, int(output_tokens or 0))

    def record_tool_result(self, preview: str) -> None:
        """把工具结果挂到当前步的最后一个工具调用上。

        与 record_tool_call 分开：那边是统计口径（只记计数和指纹），
        这边是排查口径（要保留可读的结果片段）。
        """
        if self._pending is None:
            return
        calls = self._pending["tool_calls"]
        if calls:
            calls[-1]["result_preview"] = preview

    def record_tool_result_step(self, name: str, arguments: str,
                                is_error: bool, exists: bool,
                                preview: str,
                                metadata: dict[str, Any] | None = None,
                                duration_ms: float = 0.0,
                                result_tail: str = "") -> None:
        """把一个工具调用挂到**当前步**（_pending）。

        为什么需要它（踩过的坑）：
          原先埋点在 ToolCallNode 里用 `trace[-1] is not _pending` 判断
          「要不要开新步」。但 ChatNode 无工具时已经 end_step() 把 _pending
          置 None，trace[-1] 是**已收步**的那条 —— 两个条件一撞，工具调用
          要么挂错步、要么整个丢掉。实测 6214 就这么丢了 13 次调用
          （含 3 次 search 报错），轨迹残缺到没法用来排查。

        现在改成：_pending 在就挂上去；不在（说明调用方没按 begin/end 成对
        使用）就自己补一步，**绝不静默丢弃** —— 宁可多一条孤儿记录，
        也不能让排查依据凭空少一截。

        结构化字段（`exit_code` / `error_kind` / `file_effect`）来自
        `ToolResult.metadata`。旧调用方不传，字段为 None —— 明确表示
        「没观测到」，而不是 0（0 对 exit_code 意味着测试通过，会被算反）。
        """
        if self._pending is None:
            self.begin_step(iteration=self._last_iteration)
        md = metadata or {}
        self._pending["tool_calls"].append({
            "name": name,
            "arguments": arguments,
            "is_error": is_error,
            "exists": exists,
            "result_preview": preview,
            # 尾部预览：测试/栈的结论在最后
            "result_tail_preview": self._tail(result_tail, 400),
            "duration_ms": round(float(duration_ms or 0.0), 2),
            "exit_code": md.get("exit_code"),
            "error_kind": md.get("error_kind"),
            "file_effect": md.get("file_effect"),
            # run_tests 的结论。None = 不是 run_tests 或旧埋点。
            "test_ok": md.get("test_ok"),
            "tests_ran": md.get("tests_ran"),
            "verification_reused": md.get("verification_reused"),
            # run_tests 这次绿的范围（full/targeted）。
            "verify_scope": md.get("verify_scope"),
            **{key: deepcopy(md[key]) for key in (
                "build_ok", "reopened_step", "matched_requested_file", "workspace_scope_violations", "scratch_check",
                "test_quality", "test_quality_reused", "test_quality_duration_ms", "ordinary_verification_duration_ms", "paired_verification_duration_ms", "script_runtime", "script_runtime_stage",
                "script_test_runs", "script_test_environment_blocked", "revision", "inputs_stable", "tested_nothing",
                "test_commands", "test_failures", "side_effect_unknown", "step_receipt", "step_rejection", "completion_gate",
                "test_delivery", "requirement_evidence", "paired_tests", "paired_reused", "structured_pairs",
                "structured_pairs_reused", "structured_pair_reused_steps", "public_reproduction", "public_reproduction_reused"
            ) if key in md},
            **({"verification": _verification_trace(md["verification"])} if "verification" in md else {}),
            # git_commit 的结论。None = 不是 git_commit（不是 False）。
            # committed_while_red = 验证红了仍然提交了 —— 这是
            # 「（仅供参考，未阻止提交）」在数据上的样子。
            "committed": md.get("committed"),
            "committed_while_red": md.get("committed_while_red"),
            "verification_ok": md.get("verification_ok"),
        })

    def record_runtime_event_step(self, event: dict[str, Any]) -> None:
        """Record runtime decisions without inventing extra model tool calls."""
        if self._pending is None:
            self.begin_step(iteration=self._last_iteration)
        self._pending.setdefault("runtime_events", []).append(deepcopy(event))

    def end_step(self, loop_level: int = 0, note: str = "") -> None:
        """收步：写入该轮的死循环等级（L1/L2/L3）与备注。

        同时把 `closed_steps` 推一格：这之后这条记录的内容才算定稿，
        落盘线程才可以安全地把它写成 JSONL（见 closed_steps 的说明）。
        """
        if self._pending is None:
            return
        self._pending["loop_level"] = loop_level
        self._pending["note"] = note
        self._pending = None
        self.closed_steps += 1

    @staticmethod
    def _canonical_args(arguments: dict[str, Any]) -> str:
        """把参数序列化成稳定字符串，键顺序无关（sort_keys），用于去重比对。"""
        return json.dumps(arguments, sort_keys=True, ensure_ascii=False)

    @staticmethod
    def _hash_content(content: str) -> str:
        """工具结果内容指纹：内容相同 → 指纹相同（判「无进展」用）。"""
        return hashlib.md5(content.encode("utf-8")).hexdigest()

    def record_tool_call(
        self,
        name: str,
        arguments: dict[str, Any],
        is_error: bool,
        tool_exists: bool = True,
        result_content: str | None = None,
    ) -> None:
        """记录一次工具调用。

        is_error 来自 ToolResult.is_error；result_content 为工具结果原文，
        传了则额外记录内容指纹，用于检测「工具在换、结果不变」的假进展。
        """
        self.tool_calls += 1
        if not tool_exists:
            self.hallucinated_tools += 1
        if is_error:
            self.tool_errors += 1
            self.tool_errors_by_name[name] = self.tool_errors_by_name.get(name, 0) + 1
        self.tool_trace.append((name, self._canonical_args(arguments)))
        self.result_trace.append(
            self._hash_content(result_content) if result_content is not None else None
        )

    # ------------------------------------------------------------------
    # 三类循环信号（正交，任一命中都算「卡住」）
    # ------------------------------------------------------------------

    def _exact_loop(self, window: int | None = None) -> bool:
        """原地打转：连续 window 次 (tool, args) 完全相同。"""
        window = window if window is not None else self.LOOP_WINDOW
        if len(self.tool_trace) < window:
            return False
        return len(set(self.tool_trace[-window:])) == 1

    def _repeat_loop(self) -> bool:
        """周期循环：滑动窗口内同一 (tool, args) 反复出现（A→B→A→B 这类）。"""
        if len(self.tool_trace) < self.REPEAT_WINDOW:
            return False
        recent = self.tool_trace[-self.REPEAT_WINDOW:]
        counts: dict[tuple[str, str], int] = {}
        for item in recent:
            counts[item] = counts.get(item, 0) + 1
        return max(counts.values(), default=0) >= self.REPEAT_THRESHOLD

    def _no_progress_loop(self) -> bool:
        """无进展：连续 RESULT_WINDOW 次结果指纹相同（None 不参与判定）。"""
        recent = [h for h in self.result_trace[-self.RESULT_WINDOW:] if h is not None]
        if len(recent) < self.RESULT_WINDOW:
            return False
        return len(set(recent)) == 1

    def _cycle_loop(self) -> bool:
        """真周期循环：最近两个完整周期完全一致（周期 p = 2..CYCLE_MAX_PERIOD）。

        为什么需要它（实测盲区）：
            `_repeat_loop` 只看「窗口内单个调用出现次数」。ABCABC 这种每个
            调用只出现 2 次的周期，`REPEAT_THRESHOLD=3` 永远够不到 ——
            9 月的 58 题主对比里 `loop_detected` 只在 1 题触发、17 个失败里
            0 次，而 10 个失败题跑了 65~110 步，典型的「工具在换、原地转圈」。
            这里直接比对周期块，p≥3 也能认出来。

        为什么要求结果指纹也一致：
            重跑测试是合法行为 —— 改了代码再跑，参数相同但结果变了。只看参数
            会把「验证循环」误判成死循环。两边都有指纹时必须完全一致；
            指纹缺失（旧调用只传 3 个参数）时退化为只看调用，保持向后兼容。
        """
        n = len(self.tool_trace)
        for p in range(2, self.CYCLE_MAX_PERIOD + 1):
            if n < p * self.CYCLE_REPEATS:
                break
            if self.tool_trace[-p:] != self.tool_trace[-2 * p:-p]:
                continue
            recent = self.result_trace[-p:]
            prev = self.result_trace[-2 * p:-p]
            known = [h for h in recent + prev if h is not None]
            if len(known) == 2 * p and recent != prev:
                continue        # 结果在变 → 是在推进，不是循环
            return True
        return False

    def detect_loop(self, window: int | None = None) -> bool:
        """软死循环检测：任一信号命中即判卡住。

        四类信号：
          ① 原地打转 —— 连续相同 (tool, args)
          ② 周期循环 —— 滑动窗口内反复出现同一 (tool, args)（A→B→A→B）
          ③ 任意周期 —— 最近两个完整周期完全一致（ABCABC，p≥3）
          ④ 无进展   —— 连续多轮结果内容指纹相同（工具在换、世界没变）
        向后兼容：原语义只看「连续相同」，现在扩成四类。
        """
        return (
            self._exact_loop(window)
            or self._repeat_loop()
            or self._cycle_loop()
            or self._no_progress_loop()
        )

    def loop_level(self) -> int:
        """返回循环严重度 0-3（纯查询，无副作用）。

        0 = 正常
        1 = 软提醒（周期循环 / 重复刚出现）
        2 = 强制收敛（重复持续 2 轮）
        3 = 硬断（结果不变的假进展，或重复持续 3 轮）
        """
        if self._no_progress_loop():
            return 3
        if self._exact_loop() or self._repeat_loop() or self._cycle_loop():
            if self._loop_streak >= 3:
                return 3
            if self._loop_streak >= 2:
                return 2
            return 1
        return 0

    def note_turn(self) -> int:
        """一轮结束调用：推进 streak 并返回 loop_level。

        调用方（ToolCallNode）每执行完一次工具批后调用一次，
        拿到 level 后决定分级响应（L1 提醒 / L2 强制收敛 / L3 硬断）。
        """
        if self.detect_loop():
            self._loop_streak += 1
        else:
            self._loop_streak = 0
        return self.loop_level()

    def loop_pattern(self) -> tuple[str, str] | None:
        """当前卡住时重复的 (name, canonical_args)，未卡住返回 None。"""
        if not self.detect_loop():
            return None
        return self.tool_trace[-1]

    @property
    def tool_error_rate(self) -> float:
        return self.tool_errors / self.tool_calls if self.tool_calls else 0.0

    @property
    def hallucination_rate(self) -> float:
        return self.hallucinated_tools / self.tool_calls if self.tool_calls else 0.0


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------

def _summarize_one(reports: list[TaskReport]) -> dict[str, Any]:
    n = len(reports)
    if n == 0:
        return {}

    passed = sum(1 for r in reports if r.passed)
    # 死循环 = 软信号（原地打转/周期/无进展）或 硬信号（步数上限 / 死循环硬断）
    loops = sum(1 for r in reports if r.loop_detected or r.outcome in ("max_steps", "loop_break"))
    total_calls = sum(r.tool_calls for r in reports)
    total_errors = sum(r.tool_errors for r in reports)
    total_halluc = sum(r.hallucinated_tools for r in reports)

    errors_by_name: dict[str, int] = {}
    for r in reports:
        for name, cnt in r.tool_errors_by_name.items():
            errors_by_name[name] = errors_by_name.get(name, 0) + cnt

    # 错误恢复率：过程中发生过工具错误、但最终通过的任务占比
    err_tasks = [r for r in reports if r.tool_errors > 0]
    recovered = sum(1 for r in err_tasks if r.passed)

    # 终止分类分布 —— 与 pass rate 分开看才有意义：
    #   done_unverified 多 → 验证闸门没被采纳（改完不验证就收工）
    #   stalled 多        → 模型失去了动作能力（典型：被闸门拒绝后只会说话）
    #   blocked 多        → 环境/信息缺口，是框架该补的，不是模型该背的
    #   max_steps/incomplete/timeout 多 → 预算不足，与能力无关
    from collections import Counter as _Counter
    outcomes = Counter(r.outcome for r in reports)

    # steps 只对「指标完整」的报告求均值。
    # 超时/崩溃的报告是从增量轨迹回填的：Flow 的节点跃迁计数随子进程
    # 一起消失，报告里写的是占位 0（见 run_eval._report_from_partial_trace）。
    # 把占位 0 放进分母，等于把「没测到」算成「一步没走」—— 而且方向
    # 永远向下，会系统性低估步数。宁可少一个样本，也不要一个假样本。
    steps_measured = [
        r for r in reports if not (r.meta or {}).get("metrics_partial")
    ]
    avg_steps = (
        sum(r.steps for r in steps_measured) / len(steps_measured)
        if steps_measured else None
    )

    return {
        "n_tasks": n,
        "task_pass_rate": passed / n,
        "loop_rate": loops / n,
        "outcomes": dict(outcomes),
        "done_unverified_rate": outcomes.get("done_unverified", 0) / n,
        "blocked_rate": outcomes.get("blocked", 0) / n,
        "stalled_rate": outcomes.get("stalled", 0) / n,
        "tool_error_rate": total_errors / total_calls if total_calls else 0.0,
        "hallucination_rate": total_halluc / total_calls if total_calls else 0.0,
        "recovery_rate": recovered / len(err_tasks) if err_tasks else 1.0,
        "tool_errors_by_name": errors_by_name,
        # None = 没有任何一道题的 steps 是可测的（全是 partial 报告），
        # 不是「平均 0 步」。两个计数让读者知道这个均值覆盖了多少题。
        "avg_steps": avg_steps,
        "steps_measured_tasks": len(steps_measured),
        "steps_unmeasured_tasks": n - len(steps_measured),
        "avg_tool_calls": total_calls / n,
        "stall_nudges": sum(r.stall_nudges for r in reports),
        "tasks_nudged": sum(1 for r in reports if r.stall_nudges),
        "completion_nudges": sum(r.completion_nudges for r in reports),
        "tasks_completion_nudged": sum(1 for r in reports if r.completion_nudges),
        "verify_gate_rejections": sum(r.verify_gate_rejections for r in reports),
        "tasks_gate_rejected": sum(1 for r in reports if r.verify_gate_rejections),
        # 绿信号来源分桶：分母是「绿过的任务」，没绿过的不进这两个桶。
        "green_full": sum(1 for r in reports if r.green_scope == "full"),
        "green_targeted": sum(1 for r in reports if r.green_scope == "targeted"),
        "git_commits": sum(r.git_commits for r in reports),
        "committed_while_red": sum(r.committed_while_red for r in reports),
        "tasks_committed_while_red": sum(
            1 for r in reports if r.committed_while_red),
        "total_tokens_input": sum(r.tokens_input for r in reports),
        "total_tokens_output": sum(r.tokens_output for r in reports),
        # 缓存命中率：只在**有报告**的任务上算。
        # 分母是 hit+miss 而不是 tokens_input —— prompt_tokens 的口径各供应商
        # 不同（Anthropic 的 input_tokens 不含 cache_read），混着除会算出一个
        # 没有意义的百分比。
        **_cache_summary(reports),
    }


def _cache_summary(reports: list[TaskReport]) -> dict[str, Any]:
    hit = sum(r.tokens_cache_hit for r in reports)
    miss = sum(r.tokens_cache_miss for r in reports)
    reported = sum(r.cache_reported_calls for r in reports)
    total_calls = sum(r.llm_calls for r in reports)
    return {
        "tokens_cache_hit": hit,
        "tokens_cache_miss": miss,
        "cache_reported_calls": reported,
        "llm_calls": total_calls,
        # None = 没有任何调用报告过缓存字段（不是 0%）
        "cache_hit_rate": (hit / (hit + miss)) if (hit + miss) else None,
    }


def summarize(
    reports: list[TaskReport],
    group_by: str | None = None,
) -> dict[str, Any]:
    """汇总指标。group_by 传 meta 里的键（如 "difficulty"）则分桶返回。

    分桶的目的：整体 pass rate 会被简单任务稀释，按难度/能力维度分开看
    才能定位 agent 到底哪类任务、哪个难度不行。
    """
    if group_by is None:
        return _summarize_one(reports)

    buckets: dict[str, list[TaskReport]] = {}
    for r in reports:
        key = r.meta.get(group_by, "unknown")
        buckets.setdefault(key, []).append(r)
    return {
        key: _summarize_one(rs)
        for key, rs in sorted(buckets.items())
    }
