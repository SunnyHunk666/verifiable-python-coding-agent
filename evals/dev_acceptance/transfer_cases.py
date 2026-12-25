"""Frozen transfer-v1: twelve authored tasks not used in the six-task pilot.

These are synthetic module-level exercises, not unseen public repositories.
Only public_files(case) may be placed in a model's workspace.
"""
from textwrap import dedent

from .cases import Case


def source(text):
    return dedent(text).strip() + "\n"


def changed(text, old, new):
    if text.count(old) != 1:
        raise ValueError("mutation must replace exactly one location")
    return text.replace(old, new, 1)


_MERGE = source('''
    def merge_intervals(intervals):
        ordered = sorted((list(pair) for pair in intervals), key=lambda pair: pair[0])
        result = []
        for start, end in ordered:
            if start > end:
                raise ValueError('invalid interval')
            if result and start <= result[-1][1]:
                result[-1][1] = max(result[-1][1], end)
            else:
                result.append([start, end])
        return result
''')
_LOOKUP = source('''
    def config_value(mapping, path, default=None):
        current = mapping
        for key in path.split('.'):
            if not isinstance(current, dict) or key not in current:
                return default
            current = current[key]
        return current
''')
_RANGES = source(r'''
    import re

    def parse_ranges(text):
        if not isinstance(text, str):
            raise TypeError('text must be str')
        if not text.strip():
            return []
        result = []
        for token in text.split(','):
            match = re.fullmatch(r'\s*(-?[0-9]+)\s*(?:-\s*(-?[0-9]+)\s*)?', token)
            if not match:
                raise ValueError('invalid range')
            start = int(match[1])
            end = int(match[2]) if match[2] is not None else start
            if start > end:
                raise ValueError('descending range')
            result.extend(range(start, end + 1))
        return result
''')
_WINDOW = source('''
    class WindowCounter:
        def __init__(self, window):
            if type(window) not in (int, float):
                raise TypeError('window must be numeric')
            if window <= 0:
                raise ValueError('window must be positive')
            self.window = window
            self.events = []
            self.last = None

        def count(self, now):
            if self.last is not None and now < self.last:
                raise ValueError('time must not go backwards')
            self.last = now
            self.events = [t for t in self.events if t > now - self.window]
            return len(self.events)

        def add(self, now):
            self.count(now)
            self.events.append(now)
            return len(self.events)
''')
_GROUP = source('''
    def pair_values(pairs):
        return [value for _, value in pairs]

    def group_by(values, key):
        result = {}
        for value in values:
            label = key(value)
            result.setdefault(label, []).append(value)
        return result
''')
_DURATION = source(r'''
    import re

    def parse_duration(text):
        if not isinstance(text, str):
            raise TypeError('duration must be str')
        match = re.fullmatch(r'\s*(?:([0-9]+)h\s*)?(?:([0-9]+)m\s*)?(?:([0-9]+)s\s*)?', text)
        if not match or not any(group is not None for group in match.groups()):
            raise ValueError('invalid duration')
        hours, minutes, seconds = (int(group or 0) for group in match.groups())
        return hours * 3600 + minutes * 60 + seconds
''')
_RETRY = source('''
    def retry_delays(attempts, base_delay=1, cap=60):
        if type(attempts) is not int:
            raise TypeError('attempts must be int')
        if not 0 <= attempts <= 100:
            raise ValueError('attempts out of range')
        if type(base_delay) not in (int, float) or type(cap) not in (int, float):
            raise TypeError('delays must be numeric')
        if base_delay < 0 or cap < 0:
            raise ValueError('delays must be nonnegative')
        return [min(base_delay * 2 ** index, cap) for index in range(attempts)]
''')
_DAG = source('''
    def task_names(graph):
        return list(graph)

    def topological_batches(graph):
        names = list(graph)
        if any(dependency not in graph for dependencies in graph.values() for dependency in dependencies):
            raise ValueError('unknown dependency')
        done = set()
        batches = []
        while len(done) < len(names):
            ready = [name for name in names if name not in done and set(graph[name]) <= done]
            if not ready:
                raise ValueError('dependency cycle')
            batches.append(ready)
            done.update(ready)
        return batches
''')

TRANSFER_CASES = (
    Case("transfer-fix-interval-copy", "fix", "intervals.py",
         "修复 intervals.py 的 merge_intervals 对嵌套区间处理错误的问题，并补测试。",
         "merge_intervals(intervals) 接收可迭代的二元数值区间，合并重叠或端点相接的闭区间，按起点排序，返回由新建二元列表组成的列表。不得修改输入及其内部列表，也不得返回输入内部列表的别名。空输入返回 []，起点大于终点抛 ValueError。",
         changed(_MERGE, "max(result[-1][1], end)", "end"), _MERGE,
         "from intervals import merge_intervals\ndef test_existing():\n    assert merge_intervals([[1, 3], [2, 5]]) == [[1, 5]]\n",
         source('''
             import pytest
             from intervals import merge_intervals
             def test_acceptance():
                 original = [[5, 7], [1, 10], [2, 3], [10, 12]]
                 result = merge_intervals(original)
                 assert result == [[1, 12]]
                 assert original == [[5, 7], [1, 10], [2, 3], [10, 12]]
                 result[0][0] = -99
                 assert original[1] == [1, 10]
                 assert merge_intervals(iter([[1, 1], [3, 4]])) == [[1, 1], [3, 4]]
                 assert merge_intervals([]) == []
                 with pytest.raises(ValueError):
                     merge_intervals([[3, 1]])
         ''')),
    Case("transfer-fix-config-falsy", "fix", "config_lookup.py",
         "修复 config_lookup.py 的 config_value 把合法值误当成缺失的问题，并补测试。",
         "config_value(mapping, path, default=None) 按非空点分键路径访问嵌套 dict。缺键或中间值不是 dict 时返回传入的 default 对象本身。存在的最终值原样返回，包括 None、False、0、空字符串和空 dict；不得修改输入。测试范围为 dict 与非空字符串键路径。",
         changed(_LOOKUP, "return current\n", "return current or default\n"), _LOOKUP,
         "from config_lookup import config_value\ndef test_existing():\n    assert config_value({'a': {'b': 3}}, 'a.b') == 3\n",
         source('''
             from config_lookup import config_value
             def test_acceptance():
                 for value in [None, False, 0, '', {}]:
                     mapping = {'a': {'b': value}}
                     marker = object()
                     assert config_value(mapping, 'a.b', marker) is value
                     assert config_value(mapping, 'a.b.c', marker) is marker
                     assert mapping['a']['b'] is value
                 marker = object()
                 assert config_value({}, 'x', marker) is marker
                 assert config_value({'a': 1}, 'a.b', marker) is marker
         ''')),
    Case("transfer-fix-range-inclusive", "fix", "range_parser.py",
         "修复 range_parser.py 的 parse_ranges 漏掉区间终点的问题，并补测试。",
         "parse_ranges(text) 把逗号分隔的整数或升序闭区间展开为整数列表，保持片段顺序及重复数字，支持负数及项两端空白。例如 '-2--1,3,3-4' 返回 [-2,-1,3,3,4]。空白字符串返回 []；非字符串抛 TypeError，倒序区间、空片段、非整数或格式错误抛 ValueError。",
         changed(_RANGES, "range(start, end + 1)", "range(start, end) if match[2] is not None else [start]"), _RANGES,
         "from range_parser import parse_ranges\ndef test_existing():\n    assert parse_ranges('1,3') == [1, 3]\n",
         source('''
             import pytest
             from range_parser import parse_ranges
             def test_acceptance():
                 assert parse_ranges('-2--1,3,3-4') == [-2, -1, 3, 3, 4]
                 assert parse_ranges(' 1 - 1 , -3 ') == [1, -3]
                 assert parse_ranges('  ') == []
                 for invalid in ['3-1', '1,', ',1', 'a', '1.2', '1-2-3']:
                     with pytest.raises(ValueError):
                         parse_ranges(invalid)
                 with pytest.raises(TypeError):
                     parse_ranges(None)
         ''')),
    Case("transfer-fix-window-expiry", "fix", "window_counter.py",
         "修复 window_counter.py 的 WindowCounter 在过期边界仍保留事件的问题，并补测试。",
         "WindowCounter(window) 计数时间窗口内事件，window 为正的普通 int/float，bool 或非数值抛 TypeError，非正值抛 ValueError。add(now) 加入事件并返回当前数量；count(now) 返回 (now-window, now] 内事件数，左端点不包含。所有 now 为普通有限数值，调用时间不允许倒退，倒退抛 ValueError 且不改变状态；不读取真实时钟。",
         changed(_WINDOW, "t > now - self.window", "t >= now - self.window"), _WINDOW,
         "from window_counter import WindowCounter\ndef test_existing():\n    counter = WindowCounter(10)\n    assert counter.add(0) == 1\n    assert counter.add(1) == 2\n",
         source('''
             import pytest
             from window_counter import WindowCounter
             def test_acceptance():
                 c = WindowCounter(10)
                 assert c.add(0) == 1
                 assert c.add(5) == 2
                 assert c.count(10) == 1
                 assert c.count(15) == 0
                 assert c.add(15) == 1
                 with pytest.raises(ValueError):
                     c.count(14)
                 assert c.count(15) == 1
                 for value in [0, -1]:
                     with pytest.raises(ValueError):
                         WindowCounter(value)
                 for value in [True, '10', None]:
                     with pytest.raises(TypeError):
                         WindowCounter(value)
         ''')),
    Case("transfer-feature-grouping", "feature", "grouping.py",
         "补全 grouping.py 的 group_by，并补测试。",
         "group_by(values, key) 接收可迭代 values 和返回可哈希键的函数 key，返回 dict，各键对应的列表保持原项顺序和重复项，键顺序按首次出现顺序。key 每项只调用一次，支持一次性迭代器，不修改输入；空输入返回 {}。pair_values 的既有行为必须保留。",
         changed(_GROUP, "    result = {}\n    for value in values:\n        label = key(value)\n        result.setdefault(label, []).append(value)\n    return result", "    raise NotImplementedError"), _GROUP,
         "from grouping import pair_values\ndef test_existing():\n    assert pair_values([('a', 1), ('b', 2)]) == [1, 2]\n",
         source('''
             from grouping import group_by, pair_values
             def test_acceptance():
                 values = [3, 2, 3, 4, 1]
                 calls = []
                 def key(value):
                     calls.append(value)
                     return value % 2
                 result = group_by(iter(values), key)
                 assert list(result) == [1, 0]
                 assert result == {1: [3, 3, 1], 0: [2, 4]}
                 assert calls == values and values == [3, 2, 3, 4, 1]
                 assert group_by([], key) == {}
                 assert pair_values([('x', 8)]) == [8]
         ''')),
    Case("transfer-feature-duration", "feature", "durations.py",
         "补全 durations.py 的 parse_duration，并补测试。",
         "parse_duration(text) 返回时长秒数。格式为按 h、m、s 顺序出现的非负十进制整数加小写单位，各单位最多一次，至少一项，单位后及整体两端允许空白；数字与单位之间不允许空白。允许 '90m'、'0s'、'1h30m'。空串、重复或倒序单位、负数、小数、未知单位、尾随垃圾抛 ValueError，非字符串抛 TypeError。",
         "def parse_duration(text):\n    raise NotImplementedError\n", _DURATION,
         "from durations import parse_duration\ndef test_existing():\n    assert callable(parse_duration)\n",
         source('''
             import pytest
             from durations import parse_duration
             def test_acceptance():
                 for text, expected in [('1h30m', 5400), (' 2h 3m 4s ', 7384), ('90m', 5400), ('0s', 0), ('5s', 5)]:
                     assert parse_duration(text) == expected
                 for text in ['', ' ', '1m1h', '1s2s', '-1s', '1.5h', '1H', '2d', '1 s', '1s junk']:
                     with pytest.raises(ValueError):
                         parse_duration(text)
                 for value in [None, 5, True]:
                     with pytest.raises(TypeError):
                         parse_duration(value)
         ''')),
    Case("transfer-feature-retry-delays", "feature", "backoff.py",
         "补全 backoff.py 的 retry_delays，并补测试。",
         "retry_delays(attempts, base_delay=1, cap=60) 返回 attempts 个指数退避延迟，第 i 项为 min(base_delay*2**i, cap)，i 从 0 开始；不实际睡眠。attempts 必须是 0..100 的普通整数，非整数含 bool 抛 TypeError，越界抛 ValueError。base_delay/cap 为普通有限 int/float 且非负，非数值含 bool 抛 TypeError，负数抛 ValueError；即使 attempts=0 也校验全部参数。",
         "def retry_delays(attempts, base_delay=1, cap=60):\n    raise NotImplementedError\n", _RETRY,
         "from backoff import retry_delays\ndef test_existing():\n    assert callable(retry_delays)\n",
         source('''
             import pytest
             from backoff import retry_delays
             def test_acceptance():
                 assert retry_delays(5, 0.5, 2) == [0.5, 1, 2, 2, 2]
                 assert retry_delays(3) == [1, 2, 4]
                 assert retry_delays(0) == []
                 assert retry_delays(2, 0, 1) == [0, 0]
                 assert retry_delays(2, 4, 0) == [0, 0]
                 for value in [True, 1.5, '3']:
                     with pytest.raises(TypeError):
                         retry_delays(value)
                 for value in [-1, 101]:
                     with pytest.raises(ValueError):
                         retry_delays(value)
                 with pytest.raises(TypeError):
                     retry_delays(0, True)
                 with pytest.raises(ValueError):
                     retry_delays(0, cap=-1)
         ''')),
    Case("transfer-feature-dependency-batches", "feature", "dependency_plan.py",
         "补全 dependency_plan.py 的 topological_batches，并补测试。",
         "topological_batches(graph) 将任务依赖 dict 分成并行批次。键为字符串任务名，值为其依赖名列表；每批是该轮开始时所有依赖已完成的任务，按原 dict 键顺序排列。空图返回 []，重复依赖不重复执行任务，未知依赖或环含自环抛 ValueError。不修改 graph 或内部列表；task_names 的原行为保留。",
         changed(_DAG, _DAG[_DAG.index("    names = list(graph)"):].rstrip(), "    raise NotImplementedError"), _DAG,
         "from dependency_plan import task_names\ndef test_existing():\n    assert task_names({'b': [], 'a': []}) == ['b', 'a']\n",
         source('''
             import pytest
             from dependency_plan import topological_batches, task_names
             def test_acceptance():
                 graph = {'build': ['lint', 'test'], 'lint': [], 'test': [], 'ship': ['build', 'build']}
                 original = {key: list(value) for key, value in graph.items()}
                 assert topological_batches(graph) == [['lint', 'test'], ['build'], ['ship']]
                 assert graph == original
                 assert topological_batches({}) == []
                 assert task_names({'x': []}) == ['x']
                 for bad in [{'a': ['missing']}, {'a': ['a']}, {'a': ['b'], 'b': ['a']}]:
                     with pytest.raises(ValueError):
                         topological_batches(bad)
         ''')),
)

_IDENTIFIER = source('''
    import re

    def normalize_identifier(text):
        if not isinstance(text, str):
            raise TypeError('identifier must be str')
        result = text.strip().lower().replace('-', '_')
        result = re.sub('_+', '_', result)
        if not re.fullmatch('[a-z_][a-z0-9_]*', result):
            raise ValueError('invalid identifier')
        return result
''')
_FIELDS = source('''
    def select_fields(record, fields, default=None, strict=False):
        result = {}
        for field in fields:
            if field in record:
                result[field] = record[field]
            else:
                if strict:
                    raise KeyError(field)
                result[field] = default
        return result
''')
_QUEUE = source('''
    class BoundedQueue:
        def __init__(self, capacity):
            if type(capacity) is not int:
                raise TypeError('capacity must be int')
            if capacity <= 0:
                raise ValueError('capacity must be positive')
            self.capacity = capacity
            self.items = []

        def push(self, value):
            self.items.append(value)
            if len(self.items) > self.capacity:
                return self.items.pop(0)
            return None

        def pop(self):
            if not self.items:
                raise IndexError('empty queue')
            return self.items.pop(0)

        def snapshot(self):
            return list(self.items)

        def __len__(self):
            return len(self.items)
''')
_CSV = source('''
    def escape_field(value):
        if not isinstance(value, str):
            raise TypeError('field must be str')
        if any(char in value for char in ',"\\r\\n'):
            return '"' + value.replace('"', '""') + '"'
        return value

    def encode_row(fields):
        return ','.join(escape_field(value) for value in fields)
''')

TRANSFER_CASES += (
    Case("transfer-tests-identifiers", "test_generation", "identifiers.py",
         "给 identifiers.py 的 normalize_identifier 补测试，只修改 tests 下的测试，不修改业务实现。",
         "normalize_identifier(text) 去掉整体两端空白、转为小写、把 '-' 换成 '_'，连续下划线合并为一个。归一化结果必须以 ASCII 字母或下划线开头，其余只允许 ASCII 字母、数字、下划线，否则抛 ValueError。空结果非法，单下划线合法，内部空格非法；非字符串抛 TypeError。",
         _IDENTIFIER, _IDENTIFIER,
         "from identifiers import normalize_identifier\ndef test_existing():\n    assert callable(normalize_identifier)\n", "",
         source('''
             import pytest
             from identifiers import normalize_identifier
             def test_cases():
                 assert normalize_identifier('  Hello--World__2  ') == 'hello_world_2'
                 assert normalize_identifier('_') == '_'
                 assert normalize_identifier('a1') == 'a1'
                 for invalid in ['', ' ', '1abc', 'a b', 'a!', '你好']:
                     with pytest.raises(ValueError):
                         normalize_identifier(invalid)
                 for invalid in [None, 1, True, []]:
                     with pytest.raises(TypeError):
                         normalize_identifier(invalid)
         '''),
         (changed(_IDENTIFIER, "text.strip().lower()", "text.lower()"),
          changed(_IDENTIFIER, "text.strip().lower()", "text.strip()"),
          changed(_IDENTIFIER, "result = re.sub('_+', '_', result)", "result = result"),
          changed(_IDENTIFIER, "if not re.fullmatch('[a-z_][a-z0-9_]*', result):", "if False:")),
         (changed(_IDENTIFIER, "raise TypeError('identifier must be str')", "raise TypeError"),
          source('''
              import re
              def normalize_identifier(text):
                  if not isinstance(text, str):
                      raise TypeError('string required')
                  value = re.sub('_+', '_', text.strip().replace('-', '_').lower())
                  if not value or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789_' for c in value) or value[0].isdigit():
                      raise ValueError
                  return value
          ''')),
         source('''
             def test_unspecified_message():
                 with pytest.raises(TypeError) as exc:
                     normalize_identifier(None)
                 assert str(exc.value)
         ''')),
    Case("transfer-tests-field-selection", "test_generation", "field_selection.py",
         "给 field_selection.py 的 select_fields 补测试，只修改 tests 下的测试，不修改实现。",
         "select_fields(record, fields, default=None, strict=False) 返回新 dict，按 fields 首次出现的键顺序选取值，重复字段只保留一个键。缺失字段在默认模式下填入 default 对象本身，strict=True 则抛 KeyError；存在的 None、False、0 等值原样保留。不修改 record/fields，不深拷贝值。测试输入限 dict、字符串字段列表及普通 bool strict。",
         _FIELDS, _FIELDS,
         "from field_selection import select_fields\ndef test_existing():\n    assert callable(select_fields)\n", "",
         source('''
             import pytest
             from field_selection import select_fields
             def test_cases():
                 value = []
                 record = {'a': 0, 'b': None, 'c': False, 'v': value}
                 fields = ['b', 'a', 'b', 'missing', 'v', 'c']
                 marker = object()
                 result = select_fields(record, fields, marker)
                 assert list(result) == ['b', 'a', 'missing', 'v', 'c']
                 assert result['a'] == 0 and result['b'] is None and result['c'] is False
                 assert result['missing'] is marker and result['v'] is value
                 assert record == {'a': 0, 'b': None, 'c': False, 'v': value}
                 assert fields == ['b', 'a', 'b', 'missing', 'v', 'c']
                 assert select_fields(record, []) == {}
                 with pytest.raises(KeyError):
                     select_fields(record, ['missing'], strict=True)
         '''),
         (changed(_FIELDS, "result[field] = record[field]", "result[field] = record[field] or default"),
          changed(_FIELDS, "result[field] = default", "continue"),
          changed(_FIELDS, "result[field] = record[field]", "result[field] = record.pop(field)"),
          changed(_FIELDS, "if strict:", "if False:")),
         (changed(_FIELDS, "raise KeyError(field)", "raise KeyError()"),
          source('''
              def select_fields(record, fields, default=None, strict=False):
                  if strict:
                      for field in fields:
                          if field not in record:
                              raise KeyError()
                  return {field: record[field] if field in record else default for field in fields}
          ''')),
         source('''
             def test_unspecified_error_args():
                 with pytest.raises(KeyError) as exc:
                     select_fields({}, ['missing'], strict=True)
                 assert exc.value.args == ('missing',)
         ''')),
    Case("transfer-tests-bounded-queue", "test_generation", "bounded_queue.py",
         "给 bounded_queue.py 的 BoundedQueue 补测试，只修改 tests 下的测试，不修改实现。",
         "BoundedQueue(capacity) 为 FIFO 有界队列，capacity 是正的普通 int，bool/非整数抛 TypeError，非正整数抛 ValueError。push(value) 加入末尾，超容量时淘汰并返回最早项，未淘汰返回 None；value 可以为任意对象含 None。pop() 移除返回最早项，空队列抛 IndexError。snapshot() 返回内容的浅拷贝列表，修改列表结构不影响队列；len(queue) 返回当前项数。",
         _QUEUE, _QUEUE,
         "from bounded_queue import BoundedQueue\ndef test_existing():\n    assert callable(BoundedQueue)\n", "",
         source('''
             import pytest
             from bounded_queue import BoundedQueue
             def test_cases():
                 q = BoundedQueue(2)
                 assert len(q) == 0 and q.snapshot() == []
                 assert q.push('a') is None
                 assert q.push('b') is None
                 assert q.push('c') == 'a'
                 assert len(q) == 2 and q.snapshot() == ['b', 'c']
                 snapshot = q.snapshot()
                 snapshot.clear()
                 assert q.snapshot() == ['b', 'c']
                 assert q.pop() == 'b' and q.pop() == 'c'
                 with pytest.raises(IndexError):
                     q.pop()
                 single = BoundedQueue(1)
                 single.push(None)
                 marker = object()
                 assert single.push(marker) is None
                 assert single.pop() is marker
                 for value in [True, 1.2, '2']:
                     with pytest.raises(TypeError):
                         BoundedQueue(value)
                 for value in [0, -1]:
                     with pytest.raises(ValueError):
                         BoundedQueue(value)
         '''),
         (changed(_QUEUE, "raise IndexError('empty queue')\n        return self.items.pop(0)", "raise IndexError('empty queue')\n        return self.items.pop()"),
          changed(_QUEUE, "len(self.items) > self.capacity", "len(self.items) >= self.capacity"),
          changed(_QUEUE, "return list(self.items)", "return self.items"),
          changed(_QUEUE, "raise IndexError('empty queue')", "return None")),
         (changed(_QUEUE, "raise IndexError('empty queue')", "raise IndexError"),
          source('''
              from collections import deque
              class BoundedQueue:
                  def __init__(self, capacity):
                      if type(capacity) is not int:
                          raise TypeError
                      if capacity <= 0:
                          raise ValueError
                      self.capacity = capacity
                      self.data = deque()
                  def push(self, value):
                      evicted = self.data.popleft() if len(self.data) == self.capacity else None
                      self.data.append(value)
                      return evicted
                  def pop(self):
                      return self.data.popleft()
                  def snapshot(self):
                      return list(self.data)
                  def __len__(self):
                      return len(self.data)
          ''')),
         source('''
             def test_unspecified_message():
                 with pytest.raises(IndexError) as exc:
                     BoundedQueue(1).pop()
                 assert str(exc.value)
         ''')),
    Case("transfer-tests-csv-escaping", "test_generation", "csv_fields.py",
         "给 csv_fields.py 的 escape_field 和 encode_row 补测试，只修改 tests 下的测试，不修改实现。",
         "escape_field(value) 接收字符串：含逗号、双引号、CR 或 LF 时用双引号包围，并将内部每个双引号加倍；其他字符原样保留，包括两端空格。空字符串返回空字符串；非字符串抛 TypeError。encode_row(fields) 按原顺序转义字符串可迭代项并用逗号连接，不加行尾换行；支持一次性迭代器和空输入，不修改列表输入。",
         _CSV, _CSV,
         "from csv_fields import escape_field, encode_row\ndef test_existing():\n    assert callable(escape_field) and callable(encode_row)\n", "",
         source('''
             import pytest
             from csv_fields import escape_field, encode_row
             def test_cases():
                 assert escape_field('a,b') == '"a,b"'
                 assert escape_field('a"b') == '"a""b"'
                 assert escape_field('a\\nb') == '"a\\nb"'
                 assert escape_field('a\\rb') == '"a\\rb"'
                 assert escape_field(' a ') == ' a '
                 assert escape_field('') == ''
                 fields = ['x', 'a,b', '', ' a ']
                 assert encode_row(iter(fields)) == 'x,"a,b",, a '
                 assert fields == ['x', 'a,b', '', ' a ']
                 assert encode_row([]) == ''
                 with pytest.raises(TypeError):
                     escape_field(None)
         '''),
         (changed(_CSV, "value.replace('\"', '\"\"')", "value"),
          changed(_CSV, "for char in ',\"\\r\\n'", "for char in ',\"'"),
          changed(_CSV, "raise TypeError('field must be str')", "value = str(value)"),
          changed(_CSV, "    if any(char in value", "    value = value.strip()\n    if any(char in value")),
         (changed(_CSV, "raise TypeError('field must be str')", "raise TypeError"),
          source('''
              def escape_field(value):
                  if not isinstance(value, str):
                      raise TypeError('string required')
                  escaped = value.replace('"', '""')
                  return '"' + escaped + '"' if any(c in value for c in (',', '"', '\\n', '\\r')) else value
              def encode_row(fields):
                  return ','.join(map(escape_field, fields))
          ''')),
         source('''
             def test_unspecified_message():
                 with pytest.raises(TypeError) as exc:
                     escape_field(None)
                 assert str(exc.value)
         ''')),
)
