"""结构化摘要（StructuredSummary）的单元测试。

锁住六件事：
  ① 渲染 / 解析可逆，旧版自由文本摘要不丢
  ② 合并语义：缺段继承、写「（无）」清空
  ③ 改动文件从工具调用确定性抽取，且跨多轮压缩累积
  ④ 模型不按格式输出时降级到备注，而不是清空摘要
  ⑤ 行锚点：edit 的首个改动行来自配对的工具结果
  ⑥ 陈旧标记：文件又改了但模型没更新描述时，旧描述必须被标注

全部不依赖真实 LLM。
"""

from __future__ import annotations

import json

import core.memory as mem_mod
from core.memory import (
    ConversationMemory,
    StructuredSummary,
    _extract_file_events,
    _extract_files_from_messages,
    parse_summary,
)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def _call(name: str, call_id: str, **arguments) -> dict:
    import json
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def _patch_llm(monkeypatch, content: str):
    calls = {"n": 0}

    def fake(**_kwargs):
        calls["n"] += 1
        return {"role": "assistant", "content": content}

    monkeypatch.setattr(mem_mod, "call_llm", fake)
    return calls


SECTIONED = """## 目标
修好 calc.py 的加法
## 用户约束
不要改测试文件
## 已完成
定位到 add 写成了减法
## 关键决策
直接改实现，不绕过测试
## 未解决问题
（无）
## 关键报错
AssertionError: 1 + 1 == 0
## 下一步
跑 pytest -q
"""

SECTIONED_WITH_FILES = SECTIONED + """## 改动文件
- a.py — 修复 add 的符号错误
- ghost.py — 模型编出来的路径
"""

ROUND_TWO = """## 目标
修好 calc.py 的加法
## 改动文件
- a.py — 新增了符号修复
- b.py — 补了边界判断
"""


# ---------------------------------------------------------------------------
# ① 渲染 / 解析
# ---------------------------------------------------------------------------

def test_render_parse_roundtrip():
    summary = StructuredSummary(
        goal="修 bug",
        done="改了 a.py",
        next_steps="跑测试",
        files=["a.py", "b.py"],
    )
    text = summary.render()

    assert text.startswith("对话历史摘要：")
    assert "## 目标" in text
    assert "- a.py" in text

    back = parse_summary(text)
    assert back.goal == "修 bug"
    assert back.done == "改了 a.py"
    assert back.next_steps == "跑测试"
    assert back.files == ["a.py", "b.py"]


def test_file_note_rendered_and_parsed():
    summary = StructuredSummary(
        files=["a.py", "b.py"],
        file_notes={"a.py": "修复 add 的符号错误"},
    )
    text = summary.render()

    assert "- a.py — 修复 add 的符号错误" in text
    assert "- b.py" in text          # 没有说明就不写分隔符

    back = parse_summary(text)
    assert back.files == ["a.py", "b.py"]
    assert back.file_notes == {"a.py": "修复 add 的符号错误"}


def test_legacy_file_line_without_note_still_parses():
    back = parse_summary("对话历史摘要：\n## 改动文件\n- a.py\n- b.py\n")
    assert back.files == ["a.py", "b.py"]
    assert back.file_notes == {}


def test_windows_path_with_drive_colon_is_not_split():
    """说明分隔符不能用 ':' —— 否则 C:\\repo\\a.py 会在盘符处截断。"""
    summary = StructuredSummary(files=["C:\\repo\\a.py"],
                                file_notes={"C:\\repo\\a.py": "改了解析"})
    back = parse_summary(summary.render())
    assert back.files == ["C:\\repo\\a.py"]
    assert back.file_notes["C:\\repo\\a.py"] == "改了解析"


def test_legacy_free_text_summary_is_kept():
    """旧会话里是自由文本，升级后不能把它丢了。"""
    back = parse_summary("对话历史摘要：\n这是旧版的一段自由文本")
    assert back.notes == "这是旧版的一段自由文本"
    assert back.goal == ""


def test_empty_fields_are_omitted_from_render():
    text = StructuredSummary(goal="只写了目标").render()
    assert "## 目标" in text
    assert "## 已完成" not in text


# ---------------------------------------------------------------------------
# ② 合并语义
# ---------------------------------------------------------------------------

def test_missing_section_inherits_previous():
    """模型这轮漏了某一段 → 继承旧值，信息不会静默蒸发。"""
    previous = StructuredSummary(goal="目标 X", errors="KeyError at a.py:10")
    merged = previous.merged_with({"done": "完成了第一步"})

    assert merged.goal == "目标 X"
    assert merged.errors == "KeyError at a.py:10"
    assert merged.done == "完成了第一步"


def test_empty_marker_clears_previous_section():
    """写「（无）」= 这件事已经不存在，必须清空而不是继承。"""
    previous = StructuredSummary(open_issues="测试还失败")
    merged = previous.merged_with({"open_issues": "（无）"})
    assert merged.open_issues == ""


def test_merge_does_not_mutate_previous():
    previous = StructuredSummary(goal="旧目标")
    previous.merged_with({"goal": "新目标"})
    assert previous.goal == "旧目标"


# ---------------------------------------------------------------------------
# ③ 改动文件：确定性抽取
# ---------------------------------------------------------------------------

def test_extract_files_from_write_edit_and_redirect():
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            _call("write", "1", path="pkg/a.py", content="x"),
            _call("edit", "2", path="pkg/b.py", old_text="a", new_text="b"),
        ]},
        {"role": "assistant", "content": "", "tool_calls": [
            _call("bash", "3", command="echo hi > out.txt"),
            _call("bash", "4", command="pytest -q 2>&1"),
            _call("bash", "5", command="cat a.py"),
            _call("bash", "7", command='python -c "if a >= b: pass"'),
            _call("read", "6", path="pkg/c.py"),
        ]},
    ]

    files = _extract_files_from_messages(messages)

    assert files == ["pkg/a.py", "pkg/b.py", "out.txt"]


def test_files_accumulate_across_compressions(tmp_path, monkeypatch):
    _patch_llm(monkeypatch, SECTIONED)
    memory = ConversationMemory(tmp_path)

    memory.add_message({"role": "user", "content": "任务"})
    memory.add_message({
        "role": "assistant", "content": "写文件",
        "tool_calls": [_call("write", "1", path="a.py", content="x")],
    })
    memory.add_message({"role": "tool", "tool_call_id": "1", "content": "ok"})
    for i in range(4):
        memory.add_message({"role": "assistant", "content": f"中间 {i}"})

    memory.compress(force=True)
    assert memory._structured.files == ["a.py"]

    memory.add_message({
        "role": "assistant", "content": "改文件",
        "tool_calls": [_call("edit", "2", path="b.py", old_text="x", new_text="y")],
    })
    memory.add_message({"role": "tool", "tool_call_id": "2", "content": "ok"})
    for i in range(4):
        memory.add_message({"role": "assistant", "content": f"后续 {i}"})

    memory.compress(force=True)
    assert memory._structured.files == ["a.py", "b.py"]


# ---------------------------------------------------------------------------
# ④ 模型输出解析 / 降级
# ---------------------------------------------------------------------------

def test_structured_output_is_parsed_into_fields(tmp_path, monkeypatch):
    _patch_llm(monkeypatch, SECTIONED)
    memory = ConversationMemory(tmp_path)

    memory.add_message({"role": "user", "content": "任务"})
    for i in range(5):
        memory.add_message({"role": "assistant", "content": f"消息 {i}"})

    memory.compress(force=True)

    summary = memory._structured
    assert summary.goal == "修好 calc.py 的加法"
    assert summary.constraints == "不要改测试文件"
    assert summary.errors.startswith("AssertionError")
    assert summary.open_issues == ""          # （无）被清空
    assert "## 目标" in memory.messages[0]["content"]


def test_malformed_output_falls_back_to_notes(tmp_path, monkeypatch):
    """模型不按格式输出：整段进备注，旧字段保留，压缩仍然算成功。"""
    _patch_llm(monkeypatch, "我压缩了一下，大概就是修了个 bug。")
    memory = ConversationMemory(tmp_path)

    memory.add_message({"role": "user", "content": "任务"})
    for i in range(5):
        memory.add_message({"role": "assistant", "content": f"消息 {i}"})

    result = memory.compress(force=True)

    assert result.startswith("已压缩")
    assert memory._structured.notes == "我压缩了一下，大概就是修了个 bug。"
    assert memory.messages[0]["content"].startswith("对话历史摘要：")


def test_malformed_output_keeps_previous_fields(tmp_path, monkeypatch):
    memory = ConversationMemory(tmp_path)
    memory._structured = StructuredSummary(goal="旧目标", errors="旧报错")
    memory._summary = memory._structured.render()
    memory.messages = [{"role": "system", "content": memory._summary}]

    memory.add_message({"role": "user", "content": "任务"})
    for i in range(5):
        memory.add_message({"role": "assistant", "content": f"消息 {i}"})

    _patch_llm(monkeypatch, "格式不正确的输出")
    memory.compress(force=True)

    assert memory._structured.goal == "旧目标"
    assert memory._structured.errors == "旧报错"
    assert "格式不正确的输出" in memory._structured.notes


# ---------------------------------------------------------------------------
# ⑤ 文件说明：路径由系统定，描述由模型补
# ---------------------------------------------------------------------------

def test_llm_description_overrides_fallback_and_ghost_is_dropped(
    tmp_path, monkeypatch
):
    _patch_llm(monkeypatch, SECTIONED_WITH_FILES)
    memory = ConversationMemory(tmp_path)

    memory.add_message({"role": "user", "content": "任务"})
    memory.add_message({
        "role": "assistant", "content": "写文件",
        "tool_calls": [_call("write", "1", path="a.py", content="x")],
    })
    memory.add_message({"role": "tool", "tool_call_id": "1", "content": "ok"})
    for i in range(4):
        memory.add_message({"role": "assistant", "content": f"消息 {i}"})

    memory.compress(force=True)

    assert memory._structured.files == ["a.py"]
    assert memory._structured.file_notes == {
        "a.py": "修复 add 的符号错误"
    }
    # ghost.py 不在确定性路径集合里 → 连路径带描述一起丢掉
    assert "ghost.py" not in memory._structured.files
    assert "ghost.py" not in memory._structured.file_notes


def test_fallback_note_when_llm_gives_no_description(tmp_path, monkeypatch):
    """模型没给「改动文件」→ 用确定的动作次数兜底，不能留空。"""
    _patch_llm(monkeypatch, SECTIONED)
    memory = ConversationMemory(tmp_path)

    memory.add_message({"role": "user", "content": "任务"})
    memory.add_message({
        "role": "assistant", "content": "改两次",
        "tool_calls": [
            _call("edit", "1", path="a.py", old_text="x", new_text="y"),
            _call("edit", "2", path="a.py", old_text="y", new_text="z"),
        ],
    })
    memory.add_message({"role": "tool", "tool_call_id": "1", "content": "ok"})
    memory.add_message({"role": "tool", "tool_call_id": "2", "content": "ok"})
    for i in range(4):
        memory.add_message({"role": "assistant", "content": f"消息 {i}"})

    memory.compress(force=True)

    assert memory._structured.files == ["a.py"]
    assert memory._structured.file_notes == {"a.py": "修改 2 次"}


def test_description_can_target_file_from_previous_summary(tmp_path, monkeypatch):
    """第二轮压缩可以更新第一轮已经记录的文件说明。"""
    outputs = [SECTIONED, ROUND_TWO]

    def fake(**_kwargs):
        return {"role": "assistant", "content": outputs.pop(0)}

    monkeypatch.setattr(mem_mod, "call_llm", fake)
    memory = ConversationMemory(tmp_path)

    # 第一轮：只改了 a.py
    memory.add_message({"role": "user", "content": "任务"})
    memory.add_message({
        "role": "assistant", "content": "写文件",
        "tool_calls": [_call("write", "1", path="a.py", content="x")],
    })
    memory.add_message({"role": "tool", "tool_call_id": "1", "content": "ok"})
    for i in range(4):
        memory.add_message({"role": "assistant", "content": f"消息 {i}"})
    memory.compress(force=True)
    assert memory._structured.file_notes == {"a.py": "写入 1 次"}

    # 第二轮：改了 b.py，并在描述里同时更新 a.py
    memory.add_message({
        "role": "assistant", "content": "改 b",
        "tool_calls": [_call("edit", "2", path="b.py", old_text="x", new_text="y")],
    })
    memory.add_message({"role": "tool", "tool_call_id": "2", "content": "ok"})
    for i in range(4):
        memory.add_message({"role": "assistant", "content": f"后续 {i}"})
    memory.compress(force=True)

    assert memory._structured.files == ["a.py", "b.py"]
    assert memory._structured.file_notes == {
        "a.py": "新增了符号修复",
        "b.py": "补了边界判断",
    }


# ---------------------------------------------------------------------------
# ⑤ 行锚点：来自配对的 tool 结果
# ---------------------------------------------------------------------------

def test_edit_line_number_comes_from_paired_tool_result():
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            _call("edit", "1", path="a.py", old_text="x", new_text="y"),
        ]},
        {"role": "tool", "tool_call_id": "1", "content": json.dumps({
            "message": "已修改 a.py",
            "first_changed_line": 42,
        })},
    ]

    events = _extract_file_events(messages)

    assert [(e.path, e.kind, e.line) for e in events] == [("a.py", "edit", 42)]


def test_edit_error_result_is_not_listed_as_change():
    """失败的 edit 也在消息里留了 path 参数，但文件其实没变。"""
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            _call("edit", "1", path="a.py", old_text="x", new_text="y"),
        ]},
        {"role": "tool", "tool_call_id": "1",
         "content": "Error: old_text not found in a.py"},
    ]

    assert _extract_files_from_messages(messages) == []


def test_line_number_rendered_and_parsed():
    summary = StructuredSummary(
        files=["a.py"],
        file_notes={"a.py": "修复 add 的符号错误"},
        file_lines={"a.py": 42},
    )
    text = summary.render()

    assert "- a.py:42 — 修复 add 的符号错误" in text

    back = parse_summary(text)
    assert back.files == ["a.py"]
    assert back.file_lines == {"a.py": 42}
    assert back.file_notes == {"a.py": "修复 add 的符号错误"}


def test_windows_path_with_drive_colon_and_line():
    path = "C:\\repo\\a.py"
    summary = StructuredSummary(
        files=[path], file_notes={path: "改了解析"}, file_lines={path: 7},
    )
    text = summary.render()

    assert f"- {path}:7 — 改了解析" in text
    back = parse_summary(text)
    assert back.files == [path]
    assert back.file_lines == {path: 7}


def _seed_memory(memory, summary, messages):
    memory._structured = summary
    memory._summary = summary.render()
    memory.messages = [{"role": "system", "content": memory._summary}, *messages]


def _edit_round(path="a.py", call_id="e1", line=None):
    result = {"message": "已修改"}
    if line is not None:
        result["first_changed_line"] = line
    return [
        {"role": "assistant", "content": "改文件", "tool_calls": [
            _call("edit", call_id, path=path, old_text="x", new_text="y"),
        ]},
        {"role": "tool", "tool_call_id": call_id,
         "content": json.dumps(result, ensure_ascii=False)},
    ]


def test_edit_line_reaches_structured_summary(tmp_path, monkeypatch):
    _patch_llm(monkeypatch, SECTIONED)
    memory = ConversationMemory(tmp_path)
    _seed_memory(
        memory,
        StructuredSummary(files=["a.py"]),
        [*_edit_round(line=42), *(
            {"role": "assistant", "content": f"消息 {i}"} for i in range(6)
        )],
    )

    memory.compress(force=True)

    assert memory._structured.file_lines == {"a.py": 42}
    assert "- a.py:42" in memory.messages[0]["content"]


def test_write_clears_old_line_anchor(tmp_path, monkeypatch):
    """整文件重写后，旧行号指向的内容已经不存在了。"""
    _patch_llm(monkeypatch, SECTIONED)
    memory = ConversationMemory(tmp_path)
    _seed_memory(
        memory,
        StructuredSummary(
            files=["a.py"], file_notes={"a.py": "修复"},
            file_lines={"a.py": 42},
        ),
        [
            {"role": "assistant", "content": "重写", "tool_calls": [
                _call("write", "w1", path="a.py", content="new"),
            ]},
            {"role": "tool", "tool_call_id": "w1", "content": "ok"},
            *(
                {"role": "assistant", "content": f"消息 {i}"} for i in range(6)
            ),
        ],
    )

    memory.compress(force=True)

    assert memory._structured.file_lines == {}
    assert "a.py:42" not in memory.messages[0]["content"]


# ---------------------------------------------------------------------------
# ⑥ 陈旧标记
# ---------------------------------------------------------------------------

def test_stale_marker_added_when_touched_without_new_description(
    tmp_path, monkeypatch
):
    _patch_llm(monkeypatch, SECTIONED)          # 没有「改动文件」段
    memory = ConversationMemory(tmp_path)
    _seed_memory(
        memory,
        StructuredSummary(
            files=["a.py"], file_notes={"a.py": "修复 add 的符号错误"},
        ),
        [
            *_edit_round(line=42),
            *(
                {"role": "assistant", "content": f"消息 {i}"} for i in range(6)
            ),
        ],
    )

    memory.compress(force=True)

    assert memory._structured.file_notes == {
        "a.py": "修复 add 的符号错误（此后又有 1 次改动）"
    }


def test_stale_marker_count_accumulates_across_rounds(tmp_path, monkeypatch):
    _patch_llm(monkeypatch, SECTIONED)
    memory = ConversationMemory(tmp_path)
    _seed_memory(
        memory,
        StructuredSummary(
            files=["a.py"], file_notes={"a.py": "修复 add 的符号错误"},
        ),
        [
            *_edit_round(call_id="e1"),
            *(
                {"role": "assistant", "content": f"消息 {i}"} for i in range(6)
            ),
        ],
    )
    memory.compress(force=True)

    for message in _edit_round(call_id="e2"):
        memory.add_message(message)
    for i in range(6):
        memory.add_message({"role": "assistant", "content": f"后续 {i}"})
    memory.compress(force=True)

    assert memory._structured.file_notes == {
        "a.py": "修复 add 的符号错误（此后又有 2 次改动）"
    }


def test_new_description_clears_stale_marker(tmp_path, monkeypatch):
    """模型这轮补了新描述 → 标记消失，而不是叠在旧标记上。"""
    _patch_llm(monkeypatch, ROUND_TWO)          # a.py — 新增了符号修复
    memory = ConversationMemory(tmp_path)
    _seed_memory(
        memory,
        StructuredSummary(
            files=["a.py"],
            file_notes={"a.py": "修复 add 的符号错误（此后又有 2 次改动）"},
        ),
        [
            *_edit_round(call_id="e1"),
            *(
                {"role": "assistant", "content": f"消息 {i}"} for i in range(6)
            ),
        ],
    )

    memory.compress(force=True)

    assert memory._structured.file_notes["a.py"] == "新增了符号修复"


def test_fallback_counts_accumulate_instead_of_resetting(
    tmp_path, monkeypatch
):
    """没有模型描述时，兜底计数只能涨，不能因为新一轮归零。"""
    _patch_llm(monkeypatch, SECTIONED)
    memory = ConversationMemory(tmp_path)
    _seed_memory(
        memory,
        StructuredSummary(files=["a.py"], file_notes={"a.py": "修改 2 次"}),
        [
            *_edit_round(call_id="e1"),
            *(
                {"role": "assistant", "content": f"消息 {i}"} for i in range(6)
            ),
        ],
    )

    memory.compress(force=True)

    assert memory._structured.file_notes == {"a.py": "修改 3 次"}
