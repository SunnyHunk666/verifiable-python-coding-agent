"""记忆系统（memory/manager.py）的单元测试。

聚焦确定性逻辑，全部不依赖真实 LLM：
  - 归档预处理（_strip_tool_messages）
  - 日期解析（_parse_daily_date / _month_last_day）
  - history 检索（拆词匹配、命中词数排序、时间衰减、命中上限、include_history 开关）
  - 历史压缩（哨兵幂等、摘要、月度合并）
  - 主题读写、相关性打分、相似度、冷热度

涉及 LLM 摘要的路径（compact_history）用 monkeypatch mock 掉 _summarize_history_text。
文件系统操作全部落在 pytest 的 tmp_path 临时目录，不污染真实 memory/。
"""

from datetime import date, timedelta

from memory.manager import (
    MemoryManager,
    _strip_tool_messages,
    _parse_daily_date,
    _month_last_day,
    _HISTORY_SUMMARIZED_MARK,
)


# ---------------------------------------------------------------------------
# 归档预处理 _strip_tool_messages
# ---------------------------------------------------------------------------

def test_strip_tool_messages_removes_whole_block():
    # tool 输出含多行（无 **Label** 前缀的后续行），应整段删除
    text = "\n".join([
        "**User**: 用户提问",
        "**Assistant**: 我先搜索",
        "**Tool**: {",
        '  "results": ["a", "b"],',
        '  "count": 2',
        "}",
        "**Assistant**: 找到答案了",
    ])
    result = _strip_tool_messages(text)
    assert "用户提问" in result
    assert "我先搜索" in result
    assert "找到答案了" in result
    # tool 块被整段删除（含没有 label 前缀的后续行）
    assert "results" not in result
    assert "**Tool**:" not in result


# ---------------------------------------------------------------------------
# 日期解析
# ---------------------------------------------------------------------------

def test_parse_daily_date():
    assert _parse_daily_date("2026-08-12") == date(2026, 8, 12)
    assert _parse_daily_date("2026-08") is None      # 月度归档名不是日归档
    assert _parse_daily_date("not-a-date") is None


def test_month_last_day():
    assert _month_last_day("2026-08") == date(2026, 8, 31)
    assert _month_last_day("2026-02") == date(2026, 2, 28)  # 非闰年
    assert _month_last_day("2024-02") == date(2024, 2, 29)  # 闰年
    assert _month_last_day("2026-08-12") is None    # 日归档名不是月度
    assert _month_last_day("junk") is None


# ---------------------------------------------------------------------------
# search() — history 路径（grep + 时间衰减）
# ---------------------------------------------------------------------------

def test_search_history_basic(tmp_path):
    mm = MemoryManager(tmp_path)
    today = date.today()
    mm.archive_conversation(summary="**User**: 关于编码规范的问题", date_str=today.isoformat())
    results = mm.search("编码规范")
    assert any("[history/" in r for r in results)


def test_search_history_time_decay(tmp_path):
    mm = MemoryManager(tmp_path)
    today = date.today()
    old = today - timedelta(days=90)
    # 旧文件（90 天前）和新文件（今天）都含关键词，但新文件权重高
    mm.archive_conversation(summary="**User**: 编码规范相关问题", date_str=old.isoformat())
    mm.archive_conversation(summary="**User**: 编码规范相关问题", date_str=today.isoformat())

    results = mm.search("编码规范")
    history_lines = [r for r in results if "[history/" in r]
    # 新的（today）排前面，旧的（90d ago）排后面
    assert "(today)" in history_lines[0]
    assert "90d ago" in history_lines[-1]


def test_search_history_per_file_cap(tmp_path):
    mm = MemoryManager(tmp_path)
    today = date.today()
    lines = [
        "**User**: 编码规范问题一",
        "**User**: 编码规范问题二",
        "**User**: 编码规范问题三",
        "**User**: 编码规范问题四",
        "**User**: 编码规范问题五",
    ]
    mm.archive_conversation(summary="\n".join(lines), date_str=today.isoformat())
    results = mm.search("编码规范")
    history_lines = [r for r in results if "[history/" in r]
    assert len(history_lines) <= 3  # 每文件最多 3 行


def test_search_exclude_history(tmp_path):
    mm = MemoryManager(tmp_path)
    today = date.today()
    mm.archive_conversation(summary="**User**: 编码规范问题", date_str=today.isoformat())
    results = mm.search("编码规范", include_history=False)
    assert results == []  # 不搜 history，也没有 topic 命中


def test_search_history_keyword_split_hits_interleaved(tmp_path):
    # 拆词后，原文「夹字」（flask 的 bug 修复）也能命中；旧整串匹配会 miss
    mm = MemoryManager(tmp_path)
    today = date.today()
    mm.archive_conversation(
        summary="**Assistant**: flask 的 bug 修复了 Blueprint 的空 name 校验",
        date_str=today.isoformat(),
    )
    results = mm.search("flask bug 修复")
    history_lines = [r for r in results if "[history/" in r]
    assert any("flask" in r for r in history_lines)


def test_search_history_more_hits_ranked_first(tmp_path):
    # 命中 3 词的旧行排在命中 2 词的新行之前（命中词数优先于时间衰减）
    mm = MemoryManager(tmp_path)
    today = date.today()
    old = today - timedelta(days=90)
    mm.archive_conversation(summary="**User**: flask bug 修复方案", date_str=old.isoformat())
    mm.archive_conversation(summary="**User**: flask bug 相关问题", date_str=today.isoformat())

    results = mm.search("flask bug 修复")
    history_lines = [r for r in results if "[history/" in r]
    assert "90d ago" in history_lines[0]
    assert "(today)" in history_lines[-1]


def test_search_history_requires_two_keywords(tmp_path):
    # 只命中 1 个词（flask）不满足 required=2，被过滤
    mm = MemoryManager(tmp_path)
    today = date.today()
    mm.archive_conversation(summary="**User**: flask 是一个 web 框架", date_str=today.isoformat())
    results = mm.search("flask bug 修复")
    history_lines = [r for r in results if "[history/" in r]
    assert history_lines == []


def test_search_history_single_keyword_still_hits(tmp_path):
    # 单关键词 query 的 required 降为 1，仍能命中（不因 required=2 失效）
    mm = MemoryManager(tmp_path)
    today = date.today()
    mm.archive_conversation(summary="**User**: flask 框架的使用问题", date_str=today.isoformat())
    results = mm.search("flask")
    history_lines = [r for r in results if "[history/" in r]
    assert history_lines


# ---------------------------------------------------------------------------
# compact_history — 摘要化 / 月度合并 / 哨兵幂等
# ---------------------------------------------------------------------------

def test_compact_summarize_idempotent(tmp_path, monkeypatch):
    # 已带哨兵的文件 → 不重复摘要（幂等）
    mm = MemoryManager(tmp_path)
    old = date.today() - timedelta(days=30)
    f = mm.history_dir / f"{old.isoformat()}.md"
    f.write_text(f"{_HISTORY_SUMMARIZED_MARK}\n\n# 对话归档 — 旧\n\n旧摘要", encoding="utf-8")

    called = {"n": 0}
    monkeypatch.setattr(mm, "_summarize_history_text", lambda text: called.update({"n": called["n"] + 1}) or "新摘要")

    mm.compact_history()
    assert called["n"] == 0  # 带哨兵，摘要函数没被调用
    assert _HISTORY_SUMMARIZED_MARK in f.read_text(encoding="utf-8")


def test_compact_summarize_writes_mark(tmp_path, monkeypatch):
    # 满 30 天且无哨兵 → 摘要并写哨兵，原文被替换
    mm = MemoryManager(tmp_path)
    old = date.today() - timedelta(days=30)
    f = mm.history_dir / f"{old.isoformat()}.md"
    f.write_text("# 对话归档 — 旧\n\n**User**: 一些旧对话内容", encoding="utf-8")

    monkeypatch.setattr(mm, "_summarize_history_text", lambda text: "这是摘要")

    result = mm.compact_history()
    assert "摘要" in result
    content = f.read_text(encoding="utf-8")
    assert _HISTORY_SUMMARIZED_MARK in content
    assert "这是摘要" in content
    assert "一些旧对话内容" not in content  # 逐字原文被替换


def test_compact_merge(tmp_path, monkeypatch):
    # 满 90 天 → 并入月度桶 YYYY-MM.md 并删除日文件
    mm = MemoryManager(tmp_path)
    old = date.today() - timedelta(days=90)
    f = mm.history_dir / f"{old.isoformat()}.md"
    # 带哨兵 → merge 时不会调 LLM
    f.write_text(f"{_HISTORY_SUMMARIZED_MARK}\n\n# 对话归档 — 旧\n\n合并的正文", encoding="utf-8")

    monkeypatch.setattr(mm, "_summarize_history_text", lambda text: "不该被调用")

    mm.compact_history()
    assert not f.exists()  # 日文件被删除

    month_key = f"{old.year:04d}-{old.month:02d}"
    month_file = mm.history_dir / f"{month_key}.md"
    assert month_file.exists()
    content = month_file.read_text(encoding="utf-8")
    assert "合并的正文" in content
    assert _HISTORY_SUMMARIZED_MARK not in content  # 哨兵被去掉


# ---------------------------------------------------------------------------
# 主题读写 / 相关性 / 相似度 / 冷热度
# ---------------------------------------------------------------------------

def test_write_read_topic_and_index(tmp_path):
    mm = MemoryManager(tmp_path)
    rel = mm.write_topic(
        "python-rules",
        "正文：变量命名用下划线",
        description="Python 编码规范",
        type_="reference",
    )
    assert rel == "topics/python-rules.md"

    content = mm.read_topic("python-rules")
    assert content is not None
    assert "变量命名" in content

    assert "python-rules" in mm.load_index()  # 索引里出现新条目


def test_find_relevant_name_scores_higher(tmp_path):
    mm = MemoryManager(tmp_path)
    # name 命中关键词
    mm.write_topic("python-coding", "正文", description="别的", type_="reference")
    # description 命中关键词
    mm.write_topic("other", "正文", description="python 相关", type_="reference")

    relevant = mm.find_relevant("python", min_score=5)
    # name 命中（10 分）应排在 description 命中（5 分）之前
    assert relevant[0]["name"] == "python-coding"


def test_similarity_same_name(tmp_path):
    mm = MemoryManager(tmp_path)
    a = {"name": "x", "description": "d1", "type": "reference"}
    b = {"name": "x", "description": "d2", "type": "reference"}
    assert mm._compute_similarity(a, b) == 1.0


def test_similarity_different_type(tmp_path):
    # 注意：_compute_similarity 里同名判断在类型判断之前，
    # 所以这里用不同名 + 不同类型，专门验证「类型不同 → 不合并」
    mm = MemoryManager(tmp_path)
    a = {"name": "a-name", "description": "d", "type": "user"}
    b = {"name": "b-name", "description": "d", "type": "project"}
    assert mm._compute_similarity(a, b) == 0.0  # 不同类型不合并


def test_forget_score_recent_higher(tmp_path):
    mm = MemoryManager(tmp_path)
    today = date.today().isoformat()
    fresh = {"frequency": 5, "recency": today}
    stale = {"frequency": 5, "recency": "2000-01-01"}
    assert mm._forget_score(fresh) > mm._forget_score(stale)


# ---------------------------------------------------------------------------
# 归档读写
# ---------------------------------------------------------------------------

def test_archive_and_read_history(tmp_path):
    mm = MemoryManager(tmp_path)
    rel = mm.archive_conversation(summary="测试归档内容", date_str="2026-08-12")
    assert rel == "history/2026-08-12.md"

    content = mm.read_history("2026-08-12")
    assert content is not None
    assert "测试归档内容" in content
