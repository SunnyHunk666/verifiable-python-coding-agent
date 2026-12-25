"""Structured E2E v1: 18 adapted module tasks + 12 new, authored tasks.

The case records are controller-only. Only workspace files and the user request
are handed to the agent. No benchmark is a claim of unseen-repository ability.
"""
from dataclasses import dataclass, replace
from .cases import Case, CASES
from .transfer_cases import TRANSFER_CASES, source


@dataclass(frozen=True)
class Scenario:
    case: Case
    mode: str  # implementation / compound / test_generation
    request: str
    implementations: tuple[str, ...]
    tests: tuple[str, ...] = ()  # Explicit test destinations; empty = discovery.
    extra_files: tuple[tuple[str, str], ...] = ()
    extra_oracles: tuple[tuple[str, str], ...] = ()
    test_subjects: tuple[tuple[str, str], ...] = ()  # (destination, subject) for a compound group
    pathless: bool = False
    multi_action: bool = False

    @property
    def id(self):
        return self.case.id

    @property
    def kind(self):
        return self.case.kind

    def route_contract(self):
        flow = 'bugfix' if self.kind == 'fix' else 'feature'
        if self.mode == 'test_generation':
            return {'steps': [{'workflow': 'test_generation', 'target': p, 'subject': self.case.module} for p in self.tests] or [{'workflow': 'test_generation', 'target': '', 'subject': self.case.module}],
                    'writes': list(self.tests)}
        steps = [{'workflow': flow, 'target': '' if self.pathless else p} for p in self.implementations]
        if self.mode == 'compound':
            steps.extend({'workflow': 'test_generation', 'target': p, 'subject': subject} for p, subject in self.test_subjects)
        return {'steps': steps, 'writes': [*(() if self.pathless else self.implementations), *self.tests],
                'references': [name for name, _ in self.extra_files if name not in self.implementations]}


def adapt(c, index):
    if c.kind == 'test_generation':
        prompt = c.goal.removesuffix('。') + '，新测试写入 tests/test_submission.py。'
        if index in (3, 5):
            return Scenario(c, 'test_generation', c.goal, ())
        return Scenario(c, 'test_generation', prompt, (), ('tests/test_submission.py',))
    first = c.goal.removesuffix('。').removesuffix('，并补测试')
    if index % 2 == 0:
        return Scenario(c, 'implementation', f'{first}。只修改 {c.module}，保留已有测试。', (c.module,))
    prompt = f'{first}，再给 {c.module} 编写测试，写入 tests/test_submission.py。'
    return Scenario(c, 'compound', prompt, (c.module,), ('tests/test_submission.py',),
                    test_subjects=(('tests/test_submission.py', c.module),))


ADAPTED = tuple(adapt(c, index) for kind in ('fix', 'feature', 'test_generation')
                for index, c in enumerate(c for c in CASES + TRANSFER_CASES if c.kind == kind))


def impl(id, kind, module, prompt, spec, initial, oracle, visible, hidden, **kwargs):
    case = Case(id, kind, module, prompt, spec, source(initial), source(oracle), source(visible), source(hidden))
    return Scenario(case, kwargs.pop('mode', 'implementation'), prompt, (module, *kwargs.pop('other_impl', ())), **kwargs)


def tests_case(id, module, prompt, spec, original, visible, tests, mutations, equivalent):
    original = source(original)
    mutants = []
    for old, new in mutations:
        if original.count(old) != 1:
            raise ValueError(f'{id}: mutation must replace exactly one expression: {old}')
        mutants.append(original.replace(old, new))
    case = Case(id, 'test_generation', module, prompt, spec, original, original, source(visible), '',
                source(tests), tuple(mutants), (source(equivalent),))
    return Scenario(case, 'test_generation', prompt, (), ('tests/test_submission.py',))


NEW = (
    impl('structured-fix-dedupe', 'fix', 'unique_values.py',
         '修复 unique_values.py 的 unique 函数，它错误地重新排列元素。只修改这个文件。',
         'unique(values) 返回按首次出现顺序去重的整数列表，不修改输入。支持空列表。',
         'def unique(values):\n    return sorted(set(values))',
         'def unique(values):\n    return list(dict.fromkeys(values))',
         'from unique_values import unique\ndef test_existing(): assert unique([1,1,2]) == [1,2]',
         'from unique_values import unique\ndef test_order():\n    a = [3,1,3,2,1]\n    assert unique(a) == [3,1,2]\n    assert a == [3,1,3,2,1]\n    assert unique([]) == []'),
    impl('structured-fix-pagination', 'fix', 'pages.py',
         '修复 pages.py 的 page_count 向下取整的问题；再给 pages.py 写回归测试到 tests/test_submission.py。',
         'page_count(total, size) 返回总页数（向上取整），total 为非负整数，size 为正整数，非法值抛 ValueError；空结果为 0。',
         'def page_count(total, size):\n    if total < 0 or size <= 0: raise ValueError\n    return total // size',
         'def page_count(total, size):\n    if total < 0 or size <= 0: raise ValueError\n    return (total + size - 1) // size',
         'from pages import page_count\ndef test_existing(): assert page_count(12, 3) == 4',
         'import pytest\nfrom pages import page_count\ndef test_partial():\n    assert page_count(13, 3) == 5\n    assert page_count(1, 20) == 1\n    assert page_count(0, 20) == 0\n    with pytest.raises(ValueError): page_count(1, 0)\n    with pytest.raises(ValueError): page_count(-1, 2)',
         mode='compound', tests=('tests/test_submission.py',), test_subjects=(('tests/test_submission.py','pages.py'),)),
    impl('structured-fix-csv-discovery', 'fix', 'export_rows.py',
         '修复 CSV 导出时名字带逗号会多出一列的问题。',
         'export_customer(name, city) 产生 CSV 数据的一行，使用标准 csv.reader 读取应得到原姓名和城市两列。支持逗号、引号和普通字符串。',
         'def export_customer(name, city):\n    return f"{name},{city}\\n"',
         'import csv, io\ndef export_customer(name, city):\n    out = io.StringIO()\n    csv.writer(out).writerow([name, city])\n    return out.getvalue()',
         'import csv\nfrom export_rows import export_customer\ndef test_existing(): assert next(csv.reader([export_customer("Ada", "NY")])) == ["Ada", "NY"]',
         '''import csv
from export_rows import export_customer
def test_escaped():
    for name, city in [('Doe, Jane', 'NY'), ('A"B', 'X,Y'), ('', '')]:
        assert next(csv.reader([export_customer(name, city)])) == [name, city]
''', pathless=True),
    impl('structured-fix-two-files', 'fix', 'totals.py',
         '修复 totals.py 的 total 对折扣扣减错误的问题，修复 labels.py 的 label 丢失编号0的问题。再给 totals.py 编写测试到 tests/test_totals.py，给 labels.py 编写测试到 tests/test_labels.py。',
         'total(amount, discount) 返回 amount-discount（最小为0）；label(number) 返回 f"ID-{number}"，None 返回 "unknown"。两项修复都要覆盖。',
         'def total(amount, discount):\n    return max(0, amount + discount)',
         'def total(amount, discount):\n    return max(0, amount - discount)',
         'from totals import total\nfrom labels import label\ndef test_existing():\n    assert total(5, 0) == 5\n    assert label(3) == "ID-3"',
         'from totals import total\nfrom labels import label\ndef test_total():\n    assert total(15, 4) == 11\n    assert total(3, 5) == 0\ndef test_label():\n    assert label(0) == "ID-0"\n    assert label(None) == "unknown"',
         mode='compound', other_impl=('labels.py',), tests=('tests/test_totals.py','tests/test_labels.py'),
         extra_files=(('labels.py','def label(number):\n    return f"ID-{number}" if number else "unknown"\n'),),
         extra_oracles=(('labels.py','def label(number):\n    return f"ID-{number}" if number is not None else "unknown"\n'),),
         test_subjects=(('tests/test_totals.py','totals.py'),('tests/test_labels.py','labels.py')), multi_action=True),
    impl('structured-feature-histogram', 'feature', 'histogram.py',
         '补全 histogram.py 中 histogram 函数，实现按值统计次数。只修改 histogram.py。',
         'histogram(values) 返回整数值到出现次数的字典，空输入返回空字典，支持迭代器，不修改输入。',
         'def histogram(values):\n    raise NotImplementedError',
         'def histogram(values):\n    result = {}\n    for v in values: result[v] = result.get(v,0)+1\n    return result',
         'from histogram import histogram\ndef test_existing(): assert callable(histogram)',
         'from histogram import histogram\ndef test_frequency():\n    a = [2,1,2,-1]\n    assert histogram(a) == {2:2,1:1,-1:1}\n    assert a == [2,1,2,-1]\n    assert histogram(iter(a)) == {2:2,1:1,-1:1}\n    assert histogram([]) == {}'),
    impl('structured-feature-reference', 'feature', 'text_format.py',
         '参考 style_rules.py 和 examples.py，在 text_format.py 中补全 format_label 函数。不要改两个参考文件。再给 text_format.py 编写测试到 tests/test_submission.py。',
         'format_label(text) 先去首尾空白，再将连续空白替换为一个短横线，统一小写。参考文件不可修改；空白输入返回空串。',
         'def format_label(text):\n    raise NotImplementedError',
         'def format_label(text):\n    return "-".join(text.strip().lower().split())',
         'from text_format import format_label\ndef test_existing(): assert callable(format_label)',
         'from text_format import format_label\ndef test_items():\n    assert format_label("  ALPHA   Beta ") == "alpha-beta"\n    assert format_label("  ") == ""\n    assert format_label("A\\tB") == "a-b"',
         mode='compound', tests=('tests/test_submission.py',), test_subjects=(('tests/test_submission.py','text_format.py'),),
         extra_files=(('style_rules.py','def canonical_parts(text):\n    return text.lower().split()\n'),('examples.py','EXAMPLES = [(" A B ", "a-b"), ("  ", "")]\n'))),
    impl('structured-feature-two-requirements', 'feature', 'summaries.py',
         '在 summaries.py 中补全 average 函数，空列表返回 None；再补全 span 函数，返回最大值减最小值，空列表返回0。只修改 summaries.py。',
         'average(values) 返回算术平均值，空列表 None；span(values) 返回数值跨度，空列表 0。不得修改输入。',
         'def average(values):\n    raise NotImplementedError\ndef span(values):\n    raise NotImplementedError',
         'def average(values):\n    return sum(values)/len(values) if values else None\ndef span(values):\n    return max(values)-min(values) if values else 0',
         'from summaries import average,span\ndef test_existing(): assert callable(average) and callable(span)',
         'from summaries import average,span\ndef test_both():\n    a = [-3,1,5]\n    assert average(a) == 1\n    assert span(a) == 8\n    assert average([]) is None and span([]) == 0\n    assert a == [-3,1,5]\n    assert span([2]) == 0', multi_action=True),
    impl('structured-feature-two-files', 'feature', 'orders.py',
         '补全 orders.py 的 subtotal 函数，再补全 inventory.py 的 available 函数；给 orders.py 写测试到 tests/test_orders.py，再给 inventory.py 写测试到 tests/test_inventory.py。',
         'subtotal(items) 对 (单价, 数量) 对求总价，空输入返回0；available(stock, reserved) 返回剩余库存（最小为0）。',
         'def subtotal(items):\n    raise NotImplementedError',
         'def subtotal(items):\n    return sum(price * count for price,count in items)',
         'from orders import subtotal\nfrom inventory import available\ndef test_existing(): assert callable(subtotal) and callable(available)',
         'from orders import subtotal\nfrom inventory import available\ndef test_order():\n    assert subtotal([(4,3),(2,5)]) == 22\n    assert subtotal([]) == 0\ndef test_stock():\n    assert available(5,2) == 3\n    assert available(1,3) == 0',
         mode='compound', other_impl=('inventory.py',), tests=('tests/test_orders.py','tests/test_inventory.py'),
         extra_files=(('inventory.py','def available(stock, reserved):\n    raise NotImplementedError\n'),),
         extra_oracles=(('inventory.py','def available(stock, reserved):\n    return max(0, stock-reserved)\n'),),
         test_subjects=(('tests/test_orders.py','orders.py'),('tests/test_inventory.py','inventory.py')), multi_action=True),
    tests_case('structured-tests-rotate', 'rotation.py', '给 rotation.py 的 rotate 写边界测试到 tests/test_submission.py，只修改测试。',
               'rotate(values,k) 向右循环移动整数列表 k 位，k 可为负数（向左），支持任意整数和空列表；不修改输入。',
               'def rotate(values,k):\n    if not values: return []\n    k %= len(values)\n    return values[-k:] + values[:-k]',
               'from rotation import rotate\ndef test_existing(): assert rotate([1],0) == [1]',
               'from rotation import rotate\ndef test_rotations():\n    a=[1,2,3,4]\n    assert rotate(a,1)==[4,1,2,3]\n    assert rotate(a,-1)==[2,3,4,1]\n    assert rotate(a,6)==[3,4,1,2]\n    assert rotate([],5)==[]\n    assert a==[1,2,3,4]',
               (('k %= len(values)','k = abs(k) % len(values)'),('values[-k:] + values[:-k]','values[k:] + values[:k]'),('if not values: return []','if not values: return [0]')),
               'def rotate(values,k):\n    out=list(values)\n    if out:\n        for _ in range(k % len(out)): out.insert(0,out.pop())\n    return out'),
    tests_case('structured-tests-bools', 'bool_text.py', '为 bool_text.py 的 parse_bool 编写测试到 tests/test_submission.py，不修改实现。',
               'parse_bool 接受字符串，忽略大小写与首尾空白；true/yes/1 返回 True，false/no/0 返回 False，其他输入抛 ValueError；非字符串抛 TypeError。',
               'def parse_bool(text):\n    if not isinstance(text,str): raise TypeError\n    s=text.strip().lower()\n    if s in ("true","yes","1"): return True\n    if s in ("false","no","0"): return False\n    raise ValueError',
               'from bool_text import parse_bool\ndef test_existing(): assert parse_bool("true") is True',
               'import pytest\nfrom bool_text import parse_bool\ndef test_values():\n    for s in (" TRUE ","yes","1"): assert parse_bool(s) is True\n    for s in (" FALSE ","no","0"): assert parse_bool(s) is False\n    with pytest.raises(ValueError): parse_bool("maybe")\n    with pytest.raises(TypeError): parse_bool(None)',
               (('text.strip().lower()','text.lower()'),('("false","no","0")','("false","0")'),('raise ValueError','return False')),
               'def parse_bool(text):\n    if not isinstance(text,str): raise TypeError("expected text")\n    table={"true":True,"yes":True,"1":True,"false":False,"no":False,"0":False}\n    key=text.strip().lower()\n    if key not in table: raise ValueError("unknown")\n    return table[key]'),
    tests_case('structured-tests-safe-index', 'indexing.py', '给 indexing.py 的 safe_index 写边界测试到 tests/test_submission.py。只写测试。',
               'safe_index(values,i,default=None) 遵循 Python 列表整数索引（含负索引），越界返回 default，不修改列表。',
               'def safe_index(values,i,default=None):\n    if -len(values) <= i < len(values): return values[i]\n    return default',
               'from indexing import safe_index\ndef test_existing(): assert safe_index([5],0)==5',
               'from indexing import safe_index\ndef test_indices():\n    a=[4,5,6]\n    assert safe_index(a,-3)==4\n    assert safe_index(a,-1)==6\n    assert safe_index(a,3,"missing")=="missing"\n    assert safe_index(a,-4)==None\n    assert safe_index([],0,9)==9\n    assert a==[4,5,6]',
               (('-len(values) <= i','0 <= i'),('i < len(values)','i <= len(values)'),('return default','return None')),
               'def safe_index(values,i,default=None):\n    try: return values[i]\n    except IndexError: return default'),
    tests_case('structured-tests-leap', 'calendar_rules.py', '给 calendar_rules.py 的 is_leap 生成单元测试到 tests/test_submission.py，不修改实现。',
               'is_leap(year) 按公历闰年规则：能被4整除且不被100整除，或能被400整除的正整数年份为闰年。',
               'def is_leap(year):\n    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)',
               'from calendar_rules import is_leap\ndef test_existing(): assert is_leap(2024)',
               'from calendar_rules import is_leap\ndef test_centuries():\n    assert is_leap(2000) is True\n    assert is_leap(1900) is False\n    assert is_leap(2023) is False\n    assert is_leap(2024) is True',
               (('year % 100 != 0 or year % 400 == 0','True'),(' or year % 400 == 0',''),('year % 4 == 0','True')),
               'def is_leap(year):\n    if year % 400 == 0: return True\n    if year % 100 == 0: return False\n    return year % 4 == 0'),
)

SCENARIOS = ADAPTED + NEW
SMOKE_IDS = ('fix-empty-mean', 'structured-fix-pagination', 'structured-feature-two-requirements', 'structured-tests-rotate')
