"""Agent 状态快照（checkpoint）—— 每轮 ReAct 结束后落盘，崩溃后可恢复。

## 设计要点（先说清楚不做什么，免得后人误解）

**① 快照不存 messages，只存游标。**
    消息体已经在 ConversationMemory 的历史里了，快照存 `messages_len`。
    这样「消息」永远只有一个真相（历史文件），快照只记「读到第几条」。
    如果把 messages 也拷进快照，就变成双写 —— 两份状态一旦不一致，
    排查时根本分不清哪份是对的。

**② 存 node_id 不存节点对象。**
    Node 实例里有 LLM client、文件句柄，pickle 不了；而且 `_build_agent()`
    本来就每次都重建整张图，按 id 定位几乎白送。

**③ done 标记是安全恢复的前提，不是可选项。**
    快照记录「最后完成的工具调用 id」。恢复时 ToolCallNode 遇到已完成的
    调用直接用快照里的结果，**不重跑** —— 否则退回一轮会重复执行
    write / git commit / rm，把一个「崩溃」变成「重复副作用」，
    比不恢复更糟。

## 为什么写在这里而不是 core/

    `core/node.py` 的 Flow 循环只需要开一个**空实现**的钩子；
    快照逻辑全部挂在 agent 侧。这样 core 保持零依赖，
    和现有 metrics_collector 的注入方式一致，不破坏分层。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

CHECKPOINT_VERSION = 1
_FILENAME = "checkpoint.json"

# 副作用审计日志的文件名。和 checkpoint.json 放同一目录。
JOURNAL_FILENAME = "side_effects.jsonl"


class CheckpointLease:
    """OS-backed single writer lease; process death releases the lock."""

    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.handle = (directory / ".checkpoint.lock").open("a+b")
        if self.handle.seek(0, 2) == 0:
            self.handle.write(b"0")
            self.handle.flush()
        self.handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.handle.close()
            raise ValueError("checkpoint directory is already in use") from exc

    def close(self):
        if not self.handle.closed:
            self.handle.close()


class SideEffectJournal:
    """有副作用工具的执行审计日志 —— append-only JSONL，**不 fsync**。

    ## 它补的是 checkpoint.json 的一个时间窗

    checkpoint.json 只在 **Flow 循环边界** 写一次，而工具是在
    ToolCallNode.exec() **内部** 跑的：

        ToolCallNode 开始
          ├─ executor.execute_all()   ← 工具真跑了（副作用已发生）
          │                              ← 崩在这里 = 副作用没被记录
          └─ 返回 → Flow 记 step → 存 checkpoint.json

    这个窗口内崩溃，恢复时看不到那条调用，**就会重跑**。对真实工作目录
    意味着重复 rm / 重复 git commit。

    本日志把记录点下沉到**单个工具的前后**，窗口从「一整轮」缩到
    「单条工具」。记 intent + done 两行是为了区分三种状态：

        intent 有、done 无  →  执行了但结果未知（崩在中途）→ 问用户
        intent 有、done 有  →  确实完成了 → 用记录的结果，不重跑
        都没有              →  没跑过 → 正常执行

    每条 intent/done 记录 flush 并 fsync。intent 持久化失败时执行器拒绝
    执行副作用，避免生成没有恢复证据的写入。done 可附带任务状态，
    用来恢复“步骤已推进、轮次快照尚未落盘”的窗口。

    ## 为什么它和 checkpoint.json 是"双写"且可以接受

    两者用途不同：本日志是**崩溃安全的细粒度流水**，checkpoint.json 是
    **恢复用的汇总视图**。冲突时**以本日志为准**（它更细、更接近真相）。
    这是有意的冗余，不是疏忽 —— 但恢复逻辑必须明确这个优先级。
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._fh = None
        self.on_close = None

    def _write(self, record: dict[str, Any]) -> bool:
        """追加一行。失败只告警，不影响主流程。"""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self._fh is None or self._fh.closed:
                self._fh = self.path.open("a", encoding="utf-8")
            self._fh.write(json.dumps({**record, "ts": time.time()},
                                      ensure_ascii=False) + "\n")
            self._fh.flush()
            os.fsync(self._fh.fileno())
            return True
        except Exception as exc:
            print(f"[Checkpoint] 副作用日志写入失败（不影响主流程）: {exc}")
            return False

    def record_intent(self, call_id: str, name: str, arguments: Any) -> bool:
        return self._write({"id": call_id, "name": name, "phase": "intent",
                     "arguments": _brief(arguments)})

    def record_done(self, call_id: str, content: str, is_error: bool,
                    name: str = "", state: dict | None = None) -> None:
        """记一行完成。name 可选 —— unresolved() 只按 id 配对，不依赖它。"""
        self._write({"id": call_id, "name": name, "phase": "done",
                     "is_error": is_error, "content": _clip(content),
                     **({"state": state} if state is not None else {})})

    def close(self) -> None:
        if self._fh is not None and not self._fh.closed:
            try:
                self._fh.close()
            except OSError:
                pass
            finally:
                self._fh = None
        if self.on_close is not None:
            callback, self.on_close = self.on_close, None
            callback()

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------

    def replayable(self) -> dict[str, dict[str, Any]]:
        """能安全重放的调用：intent + done 都齐 → {id: {content, is_error}}。"""
        out: dict[str, dict[str, Any]] = {}
        for rec in self._records():
            if rec.get("phase") == "done" and rec.get("id"):
                out[rec["id"]] = {
                    "content": rec.get("content", ""),
                    "is_error": bool(rec.get("is_error")),
                }
        return out

    def unresolved(self) -> list[dict[str, Any]]:
        """**执行了但结果未知的调用**：有 intent、没有配对 done。

        这是本日志存在的核心理由 —— checkpoint.json 看不出这种状态，
        它只知道"完成了哪些"，不知道"哪些跑了一半"。
        """
        intents: dict[str, dict[str, Any]] = {}
        dones: set[str] = set()
        for rec in self._records():
            cid = rec.get("id")
            if not cid:
                continue
            if rec.get("phase") == "intent":
                intents[cid] = rec
            elif rec.get("phase") == "done":
                dones.add(cid)
        return [rec for cid, rec in intents.items() if cid not in dones]

    def latest_state(self) -> dict | None:
        for record in reversed(self._records()):
            if record.get("phase") == "done" and isinstance(record.get("state"), dict):
                return record["state"]
        return None

    def _records(self) -> list[dict[str, Any]]:
        """读全部记录。坏行跳过（日志可能被截断，不该因此全废）。"""
        if not self.path.exists():
            return []
        out: list[dict[str, Any]] = []
        try:
            for line in self.path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                    if (isinstance(record, dict) and isinstance(record.get("id"), str)
                            and record.get("phase") in ("intent", "done")):
                        out.append(record)
                except json.JSONDecodeError:
                    # 崩在写一半时会留下半行 —— 跳过它，别让整份日志失效
                    continue
        except OSError as exc:
            print(f"[Checkpoint] 副作用日志读取失败: {exc}")
        return out


def _clip(text: str, limit: int = 2000) -> str:
    if not text:
        return ""
    return text if len(text) <= limit else text[:limit] + f"…(+{len(text)-limit}字)"


def _brief(arguments: Any, limit: int = 500) -> str:
    try:
        s = json.dumps(arguments, ensure_ascii=False)
    except (TypeError, ValueError):
        s = str(arguments)
    return s if len(s) <= limit else s[:limit] + "…"


class CheckpointStore:
    """把 agent 的一轮状态原子地写入磁盘。

    「原子」指：先写临时文件再 `os.replace`（同目录内的 rename，
    Windows 上也是原子的）。否则进程正好在写一半时被杀，
    留下一个**截断的 JSON** —— 恢复时解析失败，快照反而变成新的故障源。
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)

    # ------------------------------------------------------------------
    # 写
    # ------------------------------------------------------------------

    def save(self, snapshot: dict[str, Any]) -> bool:
        """原子写入。失败返回 False（**不抛异常**）。

        为什么吞异常：快照是**旁路**能力，磁盘满/权限错不应该让
        agent 主流程崩掉 —— 那是「为了健壮性反而更脆弱」。
        但失败会打印，不静默。
        """
        snapshot = {**snapshot, "version": CHECKPOINT_VERSION, "ts": time.time()}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # 临时文件必须和目标同目录：跨盘 rename 不是原子操作
            fd, tmp = tempfile.mkstemp(
                dir=str(self.path.parent), prefix=".ckpt-", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(snapshot, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())   # 落到盘上，不只停在 OS 缓冲
                os.replace(tmp, self.path)
            except BaseException:
                # 写失败要把临时文件清掉，否则沙盒里堆一堆 .ckpt-*.tmp
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return True
        except Exception as exc:
            print(f"[Checkpoint] 写快照失败（不影响主流程）: {exc}")
            return False

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------

    def load(self) -> dict[str, Any] | None:
        """读回快照。不存在返回 None；损坏返回 None 并告警。"""
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeError, OSError) as exc:
            print(f"[Checkpoint] 快照损坏，忽略并从头开始: {exc}")
            return None

        if not isinstance(data, dict):
            return None
        for key in ("step", "messages_len"):
            if key in data and (type(data[key]) is not int or data[key] < 0):
                return None
        for key in ("counters", "done_tool_calls"):
            if key in data and not isinstance(data[key], dict):
                return None
        if any(type(v) not in (int, float) or v < 0 or v != v or v == float("inf")
               for v in data.get("counters", {}).values()):
            return None
        if any(not isinstance(v, dict) for v in data.get("done_tool_calls", {}).values()):
            return None
        ver = data.get("version")
        if ver != CHECKPOINT_VERSION:
            # 版本不匹配宁可不用，也不要按错的结构恢复出诡异状态
            print(f"[Checkpoint] 快照版本 {ver} ≠ {CHECKPOINT_VERSION}，忽略")
            return None
        return data

    def clear(self) -> None:
        """清理快照（任务成功结束时调用，避免下次误恢复）。"""
        try:
            self.path.unlink(missing_ok=True)
        except OSError as exc:
            print(f"[Checkpoint] 快照清理失败: {exc}")

    def clear_all(self, journal: "SideEffectJournal | None" = None) -> None:
        """把一份完整的断点状态（快照 + 日志）一起清掉。

        **日志必须先关句柄再删** —— Windows 上删除被打开的文件会
        WinError 32。原先只删 checkpoint.json、从不 close 日志句柄，
        结果是：任务正常跑完，日志却一直留着，下一次运行读到的是
        上一次的旧记录（实测就是这个问题）。
        """
        if journal is not None:
            journal.close()
        self.clear()
        if journal is not None:
            try:
                journal.path.unlink(missing_ok=True)
            except OSError as exc:
                print(f"[Checkpoint] 副作用日志清理失败: {exc}")
