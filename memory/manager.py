"""三挡记忆管理器 — MEMORY.md 索引 + Topic 文件 + History 归档.

设计目标:
  Tier 1 (永久索引): MEMORY.md — 每次会话必加载，只放指针不放内容
  Tier 2 (按需深度): topics/*.md — Agent 调用 memory_read 时才加载
  Tier 3 (历史归档): history/YYYY-MM-DD.md — 只 grep 搜索，永不自动加载

项目隔离: 每个项目拥有独立的 memory/ 目录，通过 project_root 参数区分。

使用:
    mm = MemoryManager(project_root)
    mm.write_topic("user-profile", "...", description="用户偏好", type_="user")
    mm.read_topic("user-profile")
    mm.search("编码规范")
"""

from __future__ import annotations

import fnmatch
import re
import subprocess
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 文件格式常量
# ---------------------------------------------------------------------------

_INDEX_HEADER = "# Memory Index\n\n"
_INDEX_FOOTER = (
    "\n<!--\n"
    "MEMORY.md 是索引文件，只放指针不放内容。\n"
    "实际记忆内容在 topics/ 目录下各自的 .md 文件中。\n"
    "LLM 看到此索引后，用 memory_read 工具加载具体主题。\n"
    "-->\n"
)

_FRONTMATTER_TEMPLATE = """---
name: {name}
description: {description}
metadata:
  type: {type_}
  updated: {updated}
  created: {created}
  frequency: {frequency}
  recency: {recency}
---

"""

# ---------------------------------------------------------------------------
# 遗忘 / 淘汰配置 — 冷热度评分参数
# ---------------------------------------------------------------------------

RECENCY_HALF_LIFE_DAYS = 30     # 访问价值半衰期：每 30 天衰减一半
RECENCY_WEIGHT = 0.6            # recency 在冷热度评分中的权重
FREQUENCY_WEIGHT = 0.4          # frequency 权重（互补）
FREQ_SATURATION = 5             # 频率饱和常数：freq/(freq+5)，避免高频霸榜
MISSING_RECENCY_DAYS = 365      # 无 recency 的旧文件视为 365 天未访问

# ---------------------------------------------------------------------------
# 历史归档压缩配置 — history/ 的"忘过程、记结论"分级降级
# ---------------------------------------------------------------------------

HISTORY_SUMMARIZE_DAYS = 30      # 日归档满 30 天 → 摘要化（原地，逐字→要点）
HISTORY_MERGE_DAYS = 90          # 日归档满 90 天 → 并入月度桶 YYYY-MM.md 后删除
HISTORY_DELETE_DAYS = 180        # 月度归档满 180 天 → 删除（年龄按月份本身算）
HISTORY_DELETE_ENABLED = False   # 删除默认关闭（物理删不可逆，保守起见留开关）
HISTORY_SUMMARIZE_INPUT_CHARS = 12000  # 摘要 LLM 输入上限，防超长归档撑爆

_HISTORY_SUMMARIZED_MARK = "<!-- summarized -->"  # 已摘要文件的哨兵标记

# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class TopicMeta:
    """主题文件元数据，从 YAML frontmatter 解析。"""
    name: str
    description: str
    type_: str          # user | feedback | project | reference
    updated: str        # YYYY-MM-DD
    created: str        # 首次创建日期 YYYY-MM-DD（淘汰 tie-break 用）
    frequency: int      # 累计访问次数（memory_read 命中时 +1）
    recency: str        # 最近访问日期 YYYY-MM-DD（空 = 从未主动访问）
    file_path: str      # 相对于 memory/ 的路径，如 "topics/coding-rules.md"

    @classmethod
    def from_frontmatter(cls, raw: dict[str, Any], file_path: str) -> "TopicMeta":
        md = raw.get("metadata", {})
        return cls(
            name=raw.get("name", ""),
            description=raw.get("description", ""),
            type_=md.get("type", "reference"),
            updated=md.get("updated", ""),
            created=md.get("created", "") or md.get("updated", "") or "",
            frequency=_to_int(md.get("frequency"), 0),
            recency=md.get("recency", "") or "",
            file_path=file_path,
        )


# ---------------------------------------------------------------------------
# 归档文本预处理
# ---------------------------------------------------------------------------


def _strip_tool_messages(text: str) -> str:
    """本地过滤归档中的 tool 原始输出（零 LLM 成本）。

    归档消息以 "**Label**:" 开头（User/Assistant/Tool/System）。
    tool 的 content 可能含换行（命令输出、JSON、文件内容），
    所以按"消息边界"整段删除，而不是按物理行删——
    否则会漏掉 tool 输出中后续的普通行。

    Returns:
        过滤后的文本（tool 消息段被移除，其余原样保留）。
    """
    kept: list[str] = []
    in_tool = False
    for line in text.split("\n"):
        m = re.match(r"^\*\*([A-Za-z]+)\*\*:", line)
        if m:
            in_tool = m.group(1).lower() == "tool"
        if in_tool:
            continue
        kept.append(line)
    return "\n".join(kept)


# ---------------------------------------------------------------------------
# MemoryManager
# ---------------------------------------------------------------------------


class MemoryManager:
    """三挡记忆管理器。"""

    def __init__(
        self,
        project_root: Path | str,
        max_index_entries: int = 40,
    ) -> None:
        self.root = Path(project_root) / "memory"
        self.index_path = self.root / "MEMORY.md"
        self.topics_dir = self.root / "topics"
        self.history_dir = self.root / "history"

        # ---- 索引容量控制 ----
        self.max_index_entries = max_index_entries
        self.similarity_threshold = 0.5  # Dice 系数阈值，超过即视为相似主题

        # 自动创建目录和索引文件
        self.topics_dir.mkdir(parents=True, exist_ok=True)
        self.history_dir.mkdir(parents=True, exist_ok=True)
        if not self.index_path.exists():
            self.index_path.write_text(_INDEX_HEADER + _INDEX_FOOTER, encoding="utf-8")

    # ===================================================================
    # Tier 1: 永久索引 (MEMORY.md)
    # ===================================================================

    def load_index(self) -> str:
        """读取 MEMORY.md 内容，供注入 system prompt。

        只返回索引条目部分，去掉 footer 注释。
        """
        if not self.index_path.exists():
            return ""
        raw = self.index_path.read_text(encoding="utf-8")
        # 切掉 HTML 注释 footer
        idx = raw.find("<!--")
        if idx != -1:
            raw = raw[:idx]
        # 切掉 header 行
        lines = raw.strip().split("\n")
        if lines and lines[0].startswith("#"):
            lines = lines[1:]
        return "\n".join(lines).strip()

    def _update_index_entry(self, name: str, file_rel: str, hook: str) -> None:
        """在 MEMORY.md 中添加或更新一条索引行。

        Args:
            name: 记忆名称（显示用）
            file_rel: 文件相对路径，如 "topics/user-profile.md"
            hook: 一行简介，如 "用户的基本信息、技能、偏好"
        """
        raw = self.index_path.read_text(encoding="utf-8")

        # 构造新行
        new_line = f"- [{name}]({file_rel}) — {hook}\n"

        # 如果已存在同名条目 → 替换
        pattern = rf"- \[[^\]]*\]\({re.escape(file_rel)}\) — .*"
        if re.search(pattern, raw):
            raw = re.sub(pattern, new_line.rstrip(), raw)
        else:
            # 新条目 → 插入到 footer 之前
            footer_idx = raw.find("<!--")
            if footer_idx == -1:
                raw += new_line
            else:
                # 确保 footer 前有空行
                before = raw[:footer_idx].rstrip()
                after = raw[footer_idx:]
                raw = before + "\n" + new_line + "\n" + after

        self.index_path.write_text(raw, encoding="utf-8")

    def _remove_index_entry(self, file_rel: str) -> None:
        """从 MEMORY.md 中删除一条索引行。"""
        raw = self.index_path.read_text(encoding="utf-8")
        pattern = rf"- \[[^\]]*\]\({re.escape(file_rel)}\) — .*\n?"
        raw = re.sub(pattern, "", raw)
        self.index_path.write_text(raw, encoding="utf-8")

    def _count_index_entries(self) -> int:
        """统计 MEMORY.md 中当前索引条目数。"""
        if not self.index_path.exists():
            return 0
        raw = self.index_path.read_text(encoding="utf-8")
        return len(re.findall(r"^- \[.+\]\(topics/.+\.md\) — .+", raw, re.MULTILINE))

    # ===================================================================
    # Tier 2: 主题文件 (topics/*.md)
    # ===================================================================

    def read_topic(self, name_or_path: str) -> str | None:
        """读取一个主题文件的完整内容。

        Args:
            name_or_path: 主题名（如 "user-profile"）或相对路径（如 "topics/user-profile.md"）

        Returns:
            文件内容字符串，不存在时返回 None。
        """
        file_path = self._resolve_topic_path(name_or_path)
        if file_path is None or not file_path.exists():
            return None
        return file_path.read_text(encoding="utf-8")

    def record_access(self, name_or_path: str) -> None:
        """记录一次主动访问：frequency += 1，recency = 今天。

        只在"主动回忆"路径调用（memory_read 命中），
        内部读（合并、搜索扫描、去重）不调用，避免污染访问统计。
        """
        file_path = self._resolve_topic_path(name_or_path)
        if file_path is None or not file_path.exists():
            return
        raw = file_path.read_text(encoding="utf-8")
        fm = _parse_frontmatter(raw)
        if not fm:
            return
        md = fm.get("metadata", {})
        freq = _to_int(md.get("frequency"), 0) + 1
        today = date.today().isoformat()
        created = md.get("created", "") or md.get("updated", "") or today
        body = _strip_frontmatter(raw)
        frontmatter = _FRONTMATTER_TEMPLATE.format(
            name=fm.get("name", name_or_path),
            description=fm.get("description", ""),
            type_=md.get("type", "reference"),
            updated=md.get("updated", today),
            created=created,
            frequency=freq,
            recency=today,
        )
        file_path.write_text(frontmatter + body, encoding="utf-8")

    def write_topic(
        self,
        name: str,
        content: str,
        description: str = "",
        type_: str = "reference",
    ) -> str:
        """创建或更新一个主题文件，同时更新 MEMORY.md 索引。

        去重策略：
        1. 完全同名 → 合并内容到已有文件
        2. 名称/描述高度相似 → 合并到最相似的已有主题（不建新条目）
        3. 无关新主题 → 正常创建
        创建/合并后自动检查容量，超限则合并最相似 pair。

        Args:
            name: 主题名（kebab-case slug），用作文件名
            content: 记忆正文（不含 frontmatter，会自动生成）
            description: 一行简介，会出现在 MEMORY.md 索引中
            type_: 类型 — user | feedback | project | reference

        Returns:
            文件的相对路径字符串，如 "topics/user-profile.md"
        """
        file_name = f"{name}.md" if not name.endswith(".md") else name
        file_rel = f"topics/{file_name}"
        file_path = self.topics_dir / file_name

        today = date.today().isoformat()
        if not description:
            description = name

        # ---- Case 1: 完全同名 → 追加合并 ----
        if file_path.exists():
            existing_raw = file_path.read_text(encoding="utf-8")
            body = _strip_frontmatter(existing_raw)
            freq, recency, created = _read_access_stats(existing_raw)
            merged = body.rstrip() + "\n\n---\n\n" + content
            frontmatter = _FRONTMATTER_TEMPLATE.format(
                name=name, description=description,
                type_=type_, updated=today,
                created=created or today,
                frequency=freq, recency=recency or today,
            )
            file_path.write_text(frontmatter + merged, encoding="utf-8")
            self._update_index_entry(name, file_rel, description)
            self._auto_compact_if_needed()
            return file_rel

        # ---- Case 2: 相似主题 → 合并到已有主题 ----
        similar = self._find_similar_topic(name, description)
        if similar is not None:
            existing_file = self._resolve_topic_path(similar["name"])
            if existing_file and existing_file.exists():
                existing_raw = existing_file.read_text(encoding="utf-8")
                body = _strip_frontmatter(existing_raw)
                freq, recency, created = _read_access_stats(existing_raw)
                merged = body.rstrip() + "\n\n---\n\n" + content
                # 保留更详细的描述
                old_desc = similar.get("description", "")
                new_desc = description if len(description) > len(old_desc) else old_desc
                frontmatter = _FRONTMATTER_TEMPLATE.format(
                    name=similar["name"], description=new_desc,
                    type_=similar.get("type", type_), updated=today,
                    created=created or today,
                    frequency=freq, recency=recency or today,
                )
                existing_file.write_text(frontmatter + merged, encoding="utf-8")
                self._update_index_entry(similar["name"], similar["file"], new_desc)
                self._auto_compact_if_needed()
                return similar["file"]

        # ---- Case 3: 全新主题 ----
        frontmatter = _FRONTMATTER_TEMPLATE.format(
            name=name, description=description,
            type_=type_, updated=today,
            created=today,
            frequency=0, recency=today,
        )
        file_path.write_text(frontmatter + content, encoding="utf-8")
        self._update_index_entry(name, file_rel, description)
        self._auto_compact_if_needed()
        return file_rel

    def _auto_compact_if_needed(self) -> None:
        """容量检查 wrapper：超限时先融合相似主题，仍超限则淘汰最冷的。

        两阶段顺序很重要：
          阶段1 融合 — 解决"重复"（相似度达标的 pair 合并）
          阶段2 淘汰 — 解决"太多"（融合后仍超限，按冷热度降级最冷的）
        融合优先，因为融合不丢信息；淘汰是最后手段。
        """
        count = self._count_index_entries()
        if count <= self.max_index_entries:
            return

        print(
            f"  [Memory] 索引条目 {count} > 上限 {self.max_index_entries}，"
            f"先融合相似主题..."
        )
        self._auto_compact()

        remaining = self._count_index_entries()
        if remaining > self.max_index_entries:
            overflow = remaining - self.max_index_entries
            print(
                f"  [Memory] 融合后仍 {remaining} 条，无相似主题可合并，"
                f"按冷热度淘汰 {overflow} 条..."
            )
            evicted = self._evict_coldest(overflow)
            print(f"  [Memory] 淘汰完成：降级 {evicted} 条冷记忆到历史归档")

        final = self._count_index_entries()
        print(f"  [Memory] 容量控制完成：{count} → {final} 条")

    def list_topics(self) -> list[dict]:
        """列出所有主题文件的元数据（不含正文）。

        Returns:
            [{"name": ..., "description": ..., "type": ..., "updated": ..., "file": ...}, ...]
        """
        topics = []
        if not self.topics_dir.exists():
            return topics
        for f in sorted(self.topics_dir.glob("*.md")):
            raw = f.read_text(encoding="utf-8")
            fm = _parse_frontmatter(raw)
            meta = fm.get("metadata", {})
            topics.append({
                "name": fm.get("name", f.stem),
                "description": fm.get("description", ""),
                "type": meta.get("type", "reference"),
                "updated": meta.get("updated", ""),
                "created": meta.get("created", "") or meta.get("updated", "") or "",
                "frequency": _to_int(meta.get("frequency"), 0),
                "recency": meta.get("recency", "") or "",
                "file": f"topics/{f.name}",
            })
        return topics

    def delete_topic(self, name_or_path: str) -> bool:
        """删除一个主题文件及其索引条目。

        Returns:
            True 表示删除成功，False 表示文件不存在。
        """
        file_path = self._resolve_topic_path(name_or_path)
        if file_path is None or not file_path.exists():
            return False

        file_rel = f"topics/{file_path.name}"
        file_path.unlink()
        self._remove_index_entry(file_rel)
        return True

    # ===================================================================
    # Tier 3: 历史归档 (history/*.md)
    # ===================================================================

    def archive_conversation(
        self,
        summary: str,
        date_str: str | None = None,
    ) -> str:
        """将对话摘要追加写入每日归档文件。

        Args:
            summary: 对话摘要文本
            date_str: 日期字符串（YYYY-MM-DD），默认今天

        Returns:
            归档文件的相对路径
        """
        if date_str is None:
            date_str = date.today().isoformat()

        file_name = f"{date_str}.md"
        file_path = self.history_dir / file_name
        file_rel = f"history/{file_name}"

        timestamp = date_str
        entry = f"\n---\n\n## {timestamp}\n\n{summary}\n"

        if file_path.exists():
            with file_path.open("a", encoding="utf-8") as f:
                f.write(entry)
        else:
            file_path.write_text(
                f"# 对话归档 — {date_str}\n\n{entry}",
                encoding="utf-8",
            )

        return file_rel

    def read_history(self, date_str: str) -> str | None:
        """读取指定日期的归档文件。"""
        file_path = self.history_dir / f"{date_str}.md"
        if not file_path.exists():
            return None
        return file_path.read_text(encoding="utf-8")

    # ===================================================================
    # 历史归档压缩（惰性 GC）
    # ===================================================================

    def compact_history(self) -> str:
        """惰性历史归档压缩：摘要化 → 月度合并 → 过期删除。

        检查是零 LLM 的本地操作（毫秒级）——日期编码在文件名里，
        只需 listdir + 做减法，不读文件内容即可判断是否超龄。
        只有真正超龄的日文件才触发一次 utility 档 LLM 摘要。

        每个日文件一生只摘要一次（哨兵标记防重复），
        满 90 天并入月度桶后删除，月度桶按月份本身计算删除年龄。

        Returns:
            本次处理的说明字符串（多个操作用 "; " 连接），无操作返回空串。
        """
        if not self.history_dir.exists():
            return ""

        today = date.today()
        actions: list[str] = []

        for f in sorted(self.history_dir.glob("*.md")):
            d = _parse_daily_date(f.stem)
            if d is None:
                continue  # 跳过月度文件 / 非日归档名
            age = (today - d).days

            if age >= HISTORY_MERGE_DAYS:
                self._merge_daily_file(f, d, actions)
            elif age >= HISTORY_SUMMARIZE_DAYS:
                self._summarize_daily_file(f, d, actions)

        if HISTORY_DELETE_ENABLED:
            self._delete_expired_monthly(actions)

        return "; ".join(actions)

    def _summarize_history_text(self, text: str) -> str:
        """调用 LLM 把逐字对话归档压缩为要点摘要（utility 档，不烧主模型）。

        摘要规则体现"忘过程、记结论"：丢弃 tool 原始输出和检索过程，
        只保留用户意图、最终结论、产生的成果。

        截断前的预处理（顺序不可颠倒）：
        1. 先本地过滤 **Tool:** 消息 — 摘要规则本就要求丢弃 tool 输出，
           先删掉能把配额腾给有效信息（零 LLM 成本）。
        2. 再头尾各留一半 — 保留开头的目标/上下文与结尾的结论，
           避免单纯取前 N 字符把最新结论丢掉。
        """
        text = _strip_tool_messages(text)

        if len(text) > HISTORY_SUMMARIZE_INPUT_CHARS:
            half = HISTORY_SUMMARIZE_INPUT_CHARS // 2
            text = text[:half] + "\n…（中间内容过长，已省略）…\n" + text[-half:]

        try:
            from core.llm import call_llm
            response = call_llm(
                messages=[{
                    "role": "user",
                    "content": (
                        "以下是某一天的对话归档（逐字记录，含 user/assistant/tool 消息）。\n"
                        "请压缩为一段中文要点摘要（300 字以内）。\n\n"
                        "规则：\n"
                        "- 丢弃 tool 的原始输出（搜索结果 JSON、工具返回内容）和 assistant 的检索过程\n"
                        "- 只保留：用户问了什么、最终结论/回答要点、产生了什么成果（新记忆/规则/代码改动）\n"
                        "- 用分点列表呈现，不要 Markdown 代码块\n"
                        "只返回摘要文本。\n\n"
                        "归档内容：\n" + text
                    ),
                }],
                tier="utility",
            )
            return (response.get("content") or "").strip()
        except Exception:
            return ""

    def _summarize_daily_file(
        self, f: Path, d: date, actions: list[str]
    ) -> None:
        """把满 30 天的日归档原地压缩为要点摘要（每文件一生只做一次）。"""
        text = f.read_text(encoding="utf-8")
        if _HISTORY_SUMMARIZED_MARK in text:
            return  # 已摘要，跳过
        summary = self._summarize_history_text(text)
        if not summary:
            return  # LLM 失败，保持原样，下次再试
        out = (
            f"{_HISTORY_SUMMARIZED_MARK}\n\n"
            f"# 对话归档 — {d.isoformat()}（摘要）\n\n"
            f"{summary}\n"
        )
        f.write_text(out, encoding="utf-8")
        actions.append(f"摘要 {f.name}")

    def _merge_daily_file(
        self, f: Path, d: date, actions: list[str]
    ) -> None:
        """把满 90 天的日归档并入对应月度桶 YYYY-MM.md，然后删除日文件。

        归桶看的是文件自己文件名里的月份，不是合并发生时刻的月份；
        月度桶是增量构建的——第一个满 90 天的文件创建桶，后续追加。
        """
        text = f.read_text(encoding="utf-8")
        if _HISTORY_SUMMARIZED_MARK in text:
            body = text.replace(_HISTORY_SUMMARIZED_MARK, "")
        else:
            body = self._summarize_history_text(text) or text
        # 去掉标题行（`# 对话归档 — ...`），避免月度桶里嵌套 h1
        body = "\n".join(
            line for line in body.splitlines()
            if not line.strip().startswith("# 对话归档")
        ).strip()

        month_key = f"{d.year:04d}-{d.month:02d}"
        month_file = self.history_dir / f"{month_key}.md"
        entry = f"\n\n## {d.isoformat()}\n\n{body}\n"

        if month_file.exists():
            with month_file.open("a", encoding="utf-8") as fh:
                fh.write(entry)
        else:
            month_file.write_text(
                f"# 月度归档 — {month_key}\n\n{entry}", encoding="utf-8"
            )

        f.unlink()
        actions.append(f"合并 {f.name} → {month_key}.md")

    def _delete_expired_monthly(self, actions: list[str]) -> None:
        """删除满 HISTORY_DELETE_DAYS 天的月度归档。

        年龄按月份本身算（月末为参考），不按最后一次追加时间——
        否则晚到的文件会不断给桶"续命"，删除形同虚设。
        """
        today = date.today()
        for f in sorted(self.history_dir.glob("*.md")):
            ref = _month_last_day(f.stem)
            if ref is None:
                continue
            if (today - ref).days >= HISTORY_DELETE_DAYS:
                f.unlink()
                actions.append(f"删除 {f.name}")

    # ===================================================================
    # 搜索 & 相关性
    # ===================================================================

    def search(self, pattern: str, include_history: bool = True) -> list[str]:
        """双路径记忆搜索，智能排序。

        Path 1 — topics: 两级检索
          L1: find_relevant() 按 name/description 粗筛 top-5 主题
          L2: 在命中主题的正文中逐行匹配，每主题最多 3 行
          补充: name/description 含关键词但 find_relevant 遗漏的主题，每主题最多 2 行

        Path 2 — history: 拆词 + 命中词数 + 时间衰减
          用 _extract_keywords 拆词，至少命中 2 词才计匹配（单关键词则 1 词；
          拆不出词时退化为整串匹配）。命中词数越多越靠前，命中数相同则近期优先。
          每文件最多 3 行，总共最多 15 行。

        Returns:
            带来源标注的匹配行，topics 在前 history 在后，中间用分隔符隔开。
            无匹配时返回空列表。
        """
        pattern_lower = pattern.lower()
        results: list[str] = []

        # ===================================================================
        # Path 1: Topics — 两级检索
        # ===================================================================
        relevant = self.find_relevant(pattern, limit=5, min_score=10)
        seen: set[str] = {t["name"] for t in relevant}

        for topic in relevant:
            content = self.read_topic(topic["name"])
            if not content:
                continue
            hits = 0
            for line in content.splitlines():
                stripped = line.strip()
                if not stripped or pattern_lower not in stripped.lower():
                    continue
                # 跳过 frontmatter 键行 (name/description 已在索引中可见)
                if stripped.startswith(("name:", "description:", "metadata:", "type:", "updated:")):
                    continue
                results.append(f"[topics/{topic['name']}.md] {stripped[:150]}")
                hits += 1
                if hits >= 3:
                    break

        # 补充: find_relevant 遗漏但 name/description 含关键词的主题
        for topic in self.list_topics():
            if topic["name"] in seen:
                continue
            name_lower = topic["name"].lower()
            desc_lower = topic.get("description", "").lower()
            if pattern_lower not in name_lower and pattern_lower not in desc_lower:
                continue
            seen.add(topic["name"])  # 不重复处理
            content = self.read_topic(topic["name"])
            if not content:
                continue
            hits = 0
            for line in content.splitlines():
                stripped = line.strip()
                if not stripped or pattern_lower not in stripped.lower():
                    continue
                if stripped.startswith(("name:", "description:", "metadata:", "type:", "updated:")):
                    continue
                results.append(f"[topics/{topic['name']}.md] {stripped[:150]}")
                hits += 1
                if hits >= 2:
                    break

        topic_count = len(results)

        # ===================================================================
        # Path 2: History — 拆词 + 命中词数 + 时间衰减
        # ===================================================================
        if include_history and self.history_dir.exists():
            today = date.today()
            scored: list[dict] = []

            # 复用 topics 的分词函数，history 不再整串匹配
            keywords = _extract_keywords(pattern)
            required = min(2, len(keywords))  # 至少 2 词命中；单关键词则 1

            for f in sorted(self.history_dir.glob("*.md"), reverse=True):
                # 解析文件日期
                try:
                    file_date = date.fromisoformat(f.stem)
                    days_old = max(0, (today - file_date).days)
                except ValueError:
                    days_old = 90

                weight = max(0.1, 1.0 - days_old / 90)

                try:
                    text = f.read_text(encoding="utf-8")
                except Exception:
                    continue

                file_hits = 0
                for line in text.splitlines():
                    stripped = line.strip()
                    if not stripped:
                        continue
                    # 跳过分隔符和过短的行
                    if len(stripped) < 10:
                        continue
                    line_lower = stripped.lower()
                    if keywords:
                        hits = sum(1 for kw in keywords if kw in line_lower)
                        if hits < required:
                            continue
                    else:
                        # 拆不出词（query 全是停用词/太短）→ 退化为整串匹配
                        if pattern_lower not in line_lower:
                            continue
                        hits = 1
                    age_tag = f"({days_old}d ago)" if days_old > 0 else "(today)"
                    scored.append({
                        "line": f"[history/{f.name}] {age_tag} {stripped[:150]}",
                        "weight": weight,
                        "hits": hits,
                    })
                    file_hits += 1
                    if file_hits >= 3:
                        break

            # 命中词数越多越靠前；命中数相同则近期优先
            scored.sort(key=lambda x: (x["hits"], x["weight"]), reverse=True)
            history_lines = [s["line"] for s in scored[:15]]

            # 拼接: topics + 分隔符 + history
            if history_lines:
                if topic_count > 0:
                    results.append("")
                results.append(f"── history 匹配 ({len(history_lines)} 条) ──")
                results.extend(history_lines)

        # 纯分隔符无实质结果 → 视为无匹配
        if not results or all(r == "" or r.startswith("──") for r in results):
            return []

        return results

    def find_relevant(self, query: str, limit: int = 5, min_score: int = 5) -> list[dict]:
        """关键词匹配找出最相关的主题文件。

        按匹配得分排序：名称命中(10) > 描述命中(5) > 正文命中(2)。
        低于 min_score 的主题不会返回，即使排名在 limit 之内。

        Args:
            query: 用户查询或对话内容
            limit: 返回的最大主题数
            min_score: 最低分数阈值，低于此值视为不相关

        Returns:
            同 list_topics() 格式的元数据列表，按相关性降序
        """
        keywords = _extract_keywords(query)
        if not keywords:
            return self.list_topics()[:limit]

        scored = []
        for topic in self.list_topics():
            score = 0
            name_lower = topic["name"].lower()
            desc_lower = topic.get("description", "").lower()

            for kw in keywords:
                if kw in name_lower:
                    score += 10          # 名称匹配权重最高
                elif kw in desc_lower:
                    score += 5           # 描述匹配中等

            # 正文匹配: 只在 name/desc 已有命中的情况下加深 (避免读所有文件)
            if score > 0:
                content = self.read_topic(topic["name"])
                if content:
                    body = _strip_frontmatter(content).lower()
                    for kw in keywords:
                        if kw in body:
                            score += 2   # 正文命中加分

            if score >= min_score:
                scored.append((score, topic))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [t for _, t in scored[:limit]]

    # ===================================================================
    # 去重 & 容量控制
    # ===================================================================

    def _compute_similarity(self, topic_a: dict, topic_b: dict) -> float:
        """计算两个主题之间的相似度（0.0 ~ 1.0）。

        基于加权 Dice 系数：名称（60%）+ 描述（40%）。
        分词策略：英文单词(>=3 chars) + 中文字符二元组。
        同名直接返回 1.0。
        """
        if topic_a["name"] == topic_b["name"]:
            return 1.0

        # 不同类型不合并 — user/project/feedback/reference 分属不同维度
        if topic_a.get("type") != topic_b.get("type"):
            return 0.0

        def _tokenize(s: str) -> set[str]:
            s = s.lower().replace("-", " ").replace("_", " ")
            tokens: set[str] = set()
            # 英文单词 >= 3 chars
            for w in re.findall(r"[a-z]{3,}", s):
                tokens.add(w)
            # 中文字符二元组
            zh_chars = re.findall(r"[一-鿿]", s)
            for i in range(len(zh_chars) - 1):
                tokens.add(zh_chars[i] + zh_chars[i + 1])
            # 都没提到 → 回退到字符二元组
            if not tokens and s:
                for i in range(len(s) - 1):
                    tokens.add(s[i:i + 2])
            return tokens

        name_a = _tokenize(topic_a["name"])
        name_b = _tokenize(topic_b["name"])
        desc_a = _tokenize(topic_a.get("description", ""))
        desc_b = _tokenize(topic_b.get("description", ""))

        def dice(sa: set[str], sb: set[str]) -> float:
            if not sa and not sb:
                return 0.0
            return 2.0 * len(sa & sb) / (len(sa) + len(sb))

        return 0.6 * dice(name_a, name_b) + 0.4 * dice(desc_a, desc_b)

    def _find_similar_topic(self, name: str, description: str) -> dict | None:
        """查找与候选主题相似的已有主题。

        Returns:
            最相似的 topic 元数据（来自 list_topics），或 None。
        """
        candidate = {"name": name, "description": description}
        best: dict | None = None
        best_score = 0.0
        for topic in self.list_topics():
            score = self._compute_similarity(candidate, topic)
            if score >= self.similarity_threshold and score > best_score:
                best = topic
                best_score = score
        return best

    def _auto_compact(self) -> None:
        """超额时融合相似主题，直到不超限或没有达标的相似 pair。

        只合并相似度 >= threshold 的 pair；找不到达标 pair 就停止，
        把剩余的超额交给 _evict_coldest 按冷热度淘汰。
        避免把不同类、不相似的主题强行合并（信息污染）。
        """
        max_iterations = 20
        iteration = 0
        while self._count_index_entries() > self.max_index_entries:
            topics = self.list_topics()
            if len(topics) < 2:
                break

            # 寻找相似度最高的 pair
            best_pair: tuple | None = None
            best_score = 0.0
            for i in range(len(topics)):
                for j in range(i + 1, len(topics)):
                    score = self._compute_similarity(topics[i], topics[j])
                    if score > best_score:
                        best_score = score
                        best_pair = (topics[i], topics[j])

            # 没有相似度达标的 pair → 融合停止，交给淘汰逻辑
            if best_pair is None or best_score < self.similarity_threshold:
                break

            self._merge_topics(best_pair[0], best_pair[1])

            iteration += 1
            if iteration >= max_iterations:
                break  # 安全阀，防止死循环

    def _forget_score(self, topic: dict) -> float:
        """计算冷热度分（0~1，越高越该保留）。

        recency — 最近访问越近分越高，按半衰期指数衰减；
        frequency — 访问次数越多分越高，用饱和曲线避免高频霸榜。
        两者加权求和（而非乘积），避免"新写入但从未被读(freq=0)"与
        "旧且从未被读"同分为 0、无法区分谁更冷。
        """
        freq = _to_int(topic.get("frequency"), 0)
        freq_factor = freq / (freq + FREQ_SATURATION)

        recency = topic.get("recency", "") or ""
        days = MISSING_RECENCY_DAYS
        if recency:
            try:
                days = max(0, (date.today() - date.fromisoformat(recency)).days)
            except ValueError:
                days = MISSING_RECENCY_DAYS
        recency_factor = 0.5 ** (days / RECENCY_HALF_LIFE_DAYS)

        return RECENCY_WEIGHT * recency_factor + FREQUENCY_WEIGHT * freq_factor

    def _evict_coldest(self, n: int) -> int:
        """淘汰最冷的 n 条主题（按冷热度升序）。返回实际淘汰条数。

        tie-break：冷热度分相同时，created 更早的排前面（优先淘汰），
        让新写入的主题获得"保护期"——同冷度下后创建的后淘汰。
        """
        if n <= 0:
            return 0
        topics = sorted(
            self.list_topics(),
            key=lambda t: (self._forget_score(t), t.get("created", "") or ""),
        )
        evicted = 0
        for topic in topics:
            if evicted >= n:
                break
            if self._evict_topic(topic):
                evicted += 1
        return evicted

    def _evict_topic(self, topic: dict) -> bool:
        """将单个主题降级淘汰：正文写入历史归档 + 删除文件与索引。

        软删除：正文落盘到 history/YYYY-MM-DD.md，可被 memory_search 复活；
        硬删除：topics 文件与 MEMORY.md 索引行移除，不再注入 system prompt。
        """
        name = topic["name"]
        content = self.read_topic(name) or ""
        body = _strip_frontmatter(content).strip()
        if not body:
            body = topic.get("description", "") or name

        summary = (
            f"## 记忆淘汰归档：{name}\n\n"
            f"- 类型: {topic.get('type', 'reference')}\n"
            f"- 创建时间: {topic.get('created', '') or '未知'}\n"
            f"- 访问次数: {topic.get('frequency', 0)}\n"
            f"- 最近访问: {topic.get('recency', '') or '从未'}\n"
            f"- 淘汰原因: 索引超上限，冷热度最低\n\n"
            f"{body}"
        )
        self.archive_conversation(summary=summary)
        return self.delete_topic(name)

    def _merge_topics(self, topic_a: dict, topic_b: dict) -> None:
        """将 topic_b 合并到 topic_a，删除 topic_b。

        topic_a 保留，topic_b 的文件和索引被移除。
        """
        content_a = self.read_topic(topic_a["name"]) or ""
        content_b = self.read_topic(topic_b["name"]) or ""

        body_a = _strip_frontmatter(content_a)
        body_b = _strip_frontmatter(content_b)

        merged = body_a.rstrip() + "\n\n---\n\n" + body_b

        # 合并描述
        desc_a = topic_a.get("description", "")
        desc_b = topic_b.get("description", "")
        if desc_a and desc_b and desc_a != desc_b:
            merged_desc = f"{desc_a}; {desc_b}"
        else:
            merged_desc = desc_a or desc_b

        # 保留 topic_a 的 type（因为 type 是 metadata 标签，合并后仍有效）
        type_a = topic_a.get("type", "reference")
        today = date.today().isoformat()
        freq_a, recency_a, created_a = _read_access_stats(content_a)
        _, _, created_b = _read_access_stats(content_b)
        # 合并后 created 取两者更早的——代表这个主题的"最早起源"
        created = _earlier_date(created_a, created_b) or today

        file_name = topic_a["file"].split("/")[-1]
        file_path = self.topics_dir / file_name
        frontmatter = _FRONTMATTER_TEMPLATE.format(
            name=topic_a["name"],
            description=merged_desc,
            type_=type_a,
            updated=today,
            created=created,
            frequency=freq_a,
            recency=recency_a or today,
        )
        file_path.write_text(frontmatter + merged, encoding="utf-8")
        self._update_index_entry(topic_a["name"], topic_a["file"], merged_desc)

        # 删除 topic_b
        self.delete_topic(topic_b["name"])

    # ===================================================================
    # 辅助方法
    # ===================================================================

    def _resolve_topic_path(self, name_or_path: str) -> Path | None:
        """将主题名或路径解析为实际文件 Path。

        "user-profile"  → topics/user-profile.md
        "topics/user-profile.md" → topics/user-profile.md
        """
        if name_or_path.startswith("topics/"):
            return self.root / name_or_path
        file_name = name_or_path if name_or_path.endswith(".md") else f"{name_or_path}.md"
        return self.topics_dir / file_name


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _to_int(value: Any, default: int = 0) -> int:
    """安全转 int，失败回退默认值。frontmatter 里的值都是字符串。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_daily_date(stem: str) -> date | None:
    """'2026-08-12' → date；非日归档名（如月度 '2026-08'）返回 None。"""
    try:
        return date.fromisoformat(stem)
    except ValueError:
        return None


def _month_last_day(stem: str) -> date | None:
    """'2026-08' → 该月最后一天（作为月度桶的删除年龄参考）；非月归档返回 None。"""
    if len(stem) != 7 or stem[4] != "-":
        return None
    try:
        y, m = int(stem[:4]), int(stem[5:7])
    except ValueError:
        return None
    if m == 12:
        return date(y, 12, 31)
    return date(y, m + 1, 1) - timedelta(days=1)


def _read_access_stats(raw: str) -> tuple[int, str, str]:
    """从 frontmatter 读取 (frequency, recency, created)。

    旧文件缺失时回退 (0, "", updated)：created 缺失用 updated 近似，
    避免旧文件在淘汰 tie-break 里因空 created 被误判为"最新"。
    """
    fm = _parse_frontmatter(raw)
    md = fm.get("metadata", {})
    created = md.get("created", "") or md.get("updated", "") or ""
    return (
        _to_int(md.get("frequency"), 0),
        md.get("recency", "") or "",
        created,
    )


def _earlier_date(a: str, b: str) -> str:
    """返回两个 YYYY-MM-DD 日期中更早的那个（空串视为未知，取另一侧）。"""
    if not a:
        return b
    if not b:
        return a
    return a if a <= b else b


def _parse_frontmatter(raw: str) -> dict[str, Any]:
    """解析 YAML frontmatter，返回 dict。简陋但无依赖。"""
    if not raw.startswith("---"):
        return {}
    end = raw.find("---", 3)
    if end == -1:
        return {}
    block = raw[3:end].strip()
    result: dict[str, Any] = {}
    current_section: dict[str, Any] = result
    for line in block.split("\n"):
        line_stripped = line.strip()
        if not line_stripped or line_stripped.startswith("#"):
            continue
        # 简单 key: value
        m = re.match(r"^(\w[\w_-]*)\s*:\s*(.*)", line_stripped)
        if m:
            key, val = m.group(1), m.group(2).strip()
            # 去掉引号
            if val.startswith('"') and val.endswith('"'):
                val = val[1:-1]
            elif val.startswith("'") and val.endswith("'"):
                val = val[1:-1]
            if key == "metadata":
                current_section = {}
                result[key] = current_section
            else:
                current_section[key] = val
    return result


def _strip_frontmatter(raw: str) -> str:
    """切除 YAML frontmatter，返回正文部分。"""
    if not raw.startswith("---"):
        return raw
    end = raw.find("---", 3)
    if end == -1:
        return raw
    return raw[end + 3:].lstrip()


def _grep_search(pattern: str, *dirs: Path | None) -> list[str]:
    """用系统 grep/findstr 搜索文件内容。

    优先用 grep（Git Bash 自带），回退到 findstr（Windows cmd）。
    """
    results = []
    for d in dirs:
        if d is None or not d.exists():
            continue
        try:
            # 尝试 grep -rni（Git Bash / Linux）
            proc = subprocess.run(
                ["grep", "-rni", "-E", pattern, str(d)],
                capture_output=True,
                text=True,
                timeout=10,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode in (0, 1):  # 0=match, 1=no match
                for line in proc.stdout.strip().split("\n"):
                    if line:
                        # 截断到路径+前100字符
                        short = line
                        if len(short) > 200:
                            short = short[:200] + "..."
                        results.append(short)
            else:
                raise OSError("grep failed")
        except (FileNotFoundError, OSError):
            # 回退到 findstr（Windows cmd）
            try:
                proc = subprocess.run(
                    ["findstr", "/s", "/i", "/n", pattern, str(d / "*.md")],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    encoding="utf-8",
                    errors="replace",
                )
                if proc.returncode in (0, 1):
                    for line in proc.stdout.strip().split("\n"):
                        if line and len(line) > 0:
                            results.append(line[:200])
            except Exception:
                raise
    return results


def _extract_keywords(text: str) -> list[str]:
    """从中文/英文混合文本中提取关键词。"""
    # 提取英文单词 3 字符以上
    en_words = re.findall(r"[a-zA-Z]{3,}", text)
    # 提取中文 2-6 字词组（粗糙但不依赖 jieba）
    zh_words = re.findall(r"[一-鿿]{2,6}", text)
    keywords = [w.lower() for w in en_words] + zh_words
    # 去重并去停用词
    stop = {"the", "and", "for", "that", "this", "with", "you", "your", "can", "are", "has", "was", "not", "but", "all", "will", "from", "have"}
    return [w for w in keywords if w not in stop]
