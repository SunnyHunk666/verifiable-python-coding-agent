"""Mixed prose retains evidence but literal code cannot supply action words."""
import pytest

from intent.code_structure import is_bare_code_line
from intent.signals import detect, instruction_text, instruction_words


@pytest.mark.parametrize('text, expression', [
    ('结果等价于 items[::step]。空列表返回空列表。', 'items[::step]'),
    ('Clock().parse(text) 的输入域为字符串。', 'Clock().parse(text)'),
    ('请解释 print("修改源码") 是什么意思。', 'print("修改源码")'),
    ('这个调用 obj.read(data[0], "删除") 返回什么？', 'obj.read(data[0], "删除")'),
    ('请修复 def f(x) 相关的解析问题。', 'f(x)'),
    ('结果等价于 `items[::step]`。', '`items[::step]`'),
    ('\r\n结果等价于 items[::step]。\r\n请补测试。\r\n', 'items[::step]'),
])
def test_mixed_line_preserves_grounding_offsets(text, expression):
    assert instruction_text(text) == text
    words = instruction_words(text)
    start = text.index(expression)
    end = start + len(expression)
    assert words[start:end] == ' ' * len(expression)
    assert words[:start] == text[:start] and words[end:] == text[end:]


@pytest.mark.parametrize('line', [
    'def f(x):', '    return items[::step]', 'x = "删除源码"',
    'print("修改源码")', 'function f(x) {', 'int f(int x) {',
    'const value = "删除实现";', 'items[::step]', 'node->next',
])
def test_recognizable_code_is_not_prose(line):
    assert is_bare_code_line(line)
    assert not instruction_words(line).strip()


@pytest.mark.parametrize('line', [
    '结果等价于 items[::step]。', '请解释 A -> B 的流程。',
    '从 A => B 代表什么？', '    请只新增测试。', '请完善 {name} 的提示文本。',
    'def f(x) 的行为需要解释。',
])
def test_incidental_syntax_does_not_hide_prose(line):
    assert not is_bare_code_line(line)
    assert instruction_text(line) == line


def test_code_and_quoted_instructions_do_not_replace_actual_request():
    text = '请解释下面代码。\n```python\nprint("修改源码")\n```\n> 删除文件\nprint("新增功能")\n'
    assert instruction_words(text).strip() == '请解释下面代码。'
    assert detect(text).action == detect('请解释下面代码。').action
    text = '请解释 print("修改源码") 的输出。'
    assert detect(text).action == detect('请解释输出。').action
