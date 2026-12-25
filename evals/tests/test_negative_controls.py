"""负向控制里「改名校验」部分的单元测试。

污染控制只有在改名本身不改变语义时才成立；改错了，agent 通过率下降
就无法归因。这里锁住三件事：
  ① 顶层函数/类名被一致替换（定义与引用一起改）
  ② 非标识符子串不被误替换（"Parser" 不能命中 "ArgParser"）
  ③ 改名后的代码行为与原文一致
"""

from __future__ import annotations

import negative_controls as nc


SOURCE = '''\
def parse_thing(value):
    return value + 1


class Holder:
    def __init__(self, item):
        self.item = item


def use_all():
    return Holder(parse_thing(1)).item
'''


def test_top_level_names_extracted():
    assert nc._top_level_names(SOURCE) == ["parse_thing", "Holder", "use_all"]


def test_rename_is_consistent_for_definition_and_reference():
    mapping = {"parse_thing": "sym_1", "Holder": "sym_2", "use_all": "sym_3"}
    renamed = nc._rename_src(SOURCE, mapping)

    assert "def sym_1(" in renamed
    assert "class sym_2" in renamed
    assert "def sym_3(" in renamed
    assert "sym_2(sym_1(1))" in renamed
    assert "parse_thing" not in renamed
    assert "Holder" not in renamed


def test_rename_preserves_behaviour():
    mapping = {"parse_thing": "sym_1", "Holder": "sym_2", "use_all": "sym_3"}
    original_ns: dict = {}
    renamed_ns: dict = {}
    exec(SOURCE, original_ns)                    # noqa: S102 - 测试固定源码
    exec(nc._rename_src(SOURCE, mapping), renamed_ns)  # noqa: S102

    assert original_ns["use_all"]() == renamed_ns["sym_3"]() == 2
    assert original_ns["parse_thing"](4) == renamed_ns["sym_1"](4) == 5


def test_replace_words_respects_boundaries():
    text = "ArgParser and Parser and Parser.parse"
    out = nc._replace_words(text, {"Parser": "sym_1"})
    assert out == "ArgParser and sym_1 and sym_1.parse"


def test_unparsable_source_is_returned_unchanged():
    broken = "def broken(:\n"
    assert nc._rename_src(broken, {"broken": "sym_1"}) == broken


def test_names_used_in_strings_are_detected():
    """靠 __name__ / 字符串字段名工作的类不能改名（pytest-5980 的坑）。"""
    src = (
        "class TestReport:\n"
        "    pass\n"
        "\n"
        "def serialize(report):\n"
        "    return {'$report_type': report.__class__.__name__}\n"
        "\n"
        "assert TestReport.__name__ == 'TestReport'\n"
    )
    assert "TestReport" in nc._names_used_in_strings(src)
    assert "serialize" not in nc._names_used_in_strings(src)
