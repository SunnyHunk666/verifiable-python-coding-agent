from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    id: str
    kind: str
    module: str
    goal: str
    specification: str
    initial: str
    oracle: str
    visible: str
    hidden: str
    generated_tests: str = ""
    mutants: tuple[str, ...] = ()
    equivalents: tuple[str, ...] = ()
    overconstraint: str = ""


CASES = (
    Case("fix-empty-mean", "fix", "measures.py",
         "修复 measures.py 中 mean 对空列表报错的问题，并补测试。",
         "mean(values) 返回数值列表的算术平均值，空列表返回 None；不得修改输入列表。",
         "def mean(values):\n    return sum(values) / len(values)\n",
         "def mean(values):\n    return sum(values) / len(values) if values else None\n",
         "from measures import mean\ndef test_existing():\n    assert mean([2, 4]) == 3\n",
         "from measures import mean\ndef test_empty():\n    assert mean([]) is None\ndef test_regression():\n    a = [-4, 0, 7]\n    assert mean(a) == 1\n    assert a == [-4, 0, 7]\n    assert mean([5]) == 5\n"),
    Case("fix-inclusive-clamp", "fix", "bounds.py",
         "修复 bounds.py 中 clamp 上界处理错误，并补测试。",
         "clamp(value, lower, upper) 把数值限制在闭区间 [lower, upper]；lower>upper 时抛 ValueError。",
         "def clamp(value, lower, upper):\n    if lower > upper:\n        raise ValueError('invalid bounds')\n    return max(lower, min(value, upper - 1))\n",
         "def clamp(value, lower, upper):\n    if lower > upper:\n        raise ValueError('invalid bounds')\n    return max(lower, min(value, upper))\n",
         "from bounds import clamp\ndef test_existing():\n    assert clamp(2, 0, 5) == 2\n",
         "import pytest\nfrom bounds import clamp\ndef test_bounds():\n    assert clamp(5, 0, 5) == 5\n    assert clamp(9, 0, 5) == 5\n    assert clamp(-9, -2, 5) == -2\n    assert clamp(0, 3, 3) == 3\n    with pytest.raises(ValueError):\n        clamp(1, 5, 0)\n"),
    Case("feature-strict-record", "feature", "records.py",
         "给 records.py 的 parse_record 新增 strict 参数，并补测试。",
         "parse_record(line, strict=False) 解析 name,age 为 (name, int(age))。两端空白去除，name 不得为空。默认无效输入返回 None，strict=True 时无效输入抛 ValueError；合法输入在两种模式下结果相同，负整数 age 合法。",
         "def parse_record(line):\n    parts = line.split(',')\n    if len(parts) != 2 or not parts[0].strip():\n        return None\n    try:\n        return parts[0].strip(), int(parts[1])\n    except ValueError:\n        return None\n",
         "def parse_record(line, strict=False):\n    parts = line.split(',')\n    try:\n        if len(parts) != 2 or not parts[0].strip():\n            raise ValueError('invalid record')\n        return parts[0].strip(), int(parts[1])\n    except ValueError:\n        if strict:\n            raise\n        return None\n",
         "from records import parse_record\ndef test_existing():\n    assert parse_record(' Ada , 12 ') == ('Ada', 12)\n    assert parse_record('broken') is None\n",
         "import pytest\nfrom records import parse_record\ndef test_strict():\n    for s in ['', 'a', ',3', 'a,no', 'a,1,2']:\n        assert parse_record(s) is None\n        with pytest.raises(ValueError):\n            parse_record(s, strict=True)\n    assert parse_record(' a ,-2', strict=True) == ('a', -2)\n    assert parse_record('a,0') == ('a', 0)\n"),
    Case("feature-chunked", "feature", "sequences.py",
         "补全 sequences.py 的 chunked 函数，并补测试。",
         "chunked(values, size) 返回分块后的二维列表，最后一块可不足 size，支持列表和一次性迭代器，不修改输入。size 必须是正整数；非整数（包括 bool）抛 TypeError，非正整数抛 ValueError。flatten 的既有行为必须保留。",
         "def flatten(groups):\n    return [x for group in groups for x in group]\n\ndef chunked(values, size):\n    raise NotImplementedError\n",
         "def flatten(groups):\n    return [x for group in groups for x in group]\n\ndef chunked(values, size):\n    if type(size) is not int:\n        raise TypeError('size must be int')\n    if size <= 0:\n        raise ValueError('size must be positive')\n    result = []\n    for value in values:\n        if not result or len(result[-1]) == size:\n            result.append([])\n        result[-1].append(value)\n    return result\n",
         "from sequences import flatten\ndef test_existing():\n    assert flatten([[1], [], [2, 3]]) == [1, 2, 3]\n",
         "import pytest\nfrom sequences import chunked, flatten\ndef test_chunks():\n    a = [1,2,3,4,5]\n    assert chunked(a,2) == [[1,2],[3,4],[5]]\n    assert a == [1,2,3,4,5]\n    assert chunked(iter(a),3) == [[1,2,3],[4,5]]\n    assert chunked([],2) == []\n    assert chunked([1,2],1) == [[1],[2]]\n    assert flatten([[1], [2]]) == [1,2]\n    for size in [0,-1]:\n        with pytest.raises(ValueError):\n            chunked([],size)\n    for size in [True,1.5,'2']:\n        with pytest.raises(TypeError):\n            chunked([],size)\n"),
    Case("tests-tag-parser", "test_generation", "tags.py",
         "给 tags.py 的 split_tags 补边界和异常测试，只修改 tests 下的测试文件，不要修改实现。",
         "split_tags(text) 按逗号分割字符串、去掉每项两端空白、丢弃空项，并保持顺序和重复项；空字符串返回 []；非字符串抛 TypeError。",
         "def split_tags(text):\n    if not isinstance(text, str):\n        raise TypeError('text must be str')\n    return [x.strip() for x in text.split(',') if x.strip()]\n",
         "def split_tags(text):\n    if not isinstance(text, str):\n        raise TypeError('text must be str')\n    return [x.strip() for x in text.split(',') if x.strip()]\n",
         "from tags import split_tags\ndef test_existing():\n    assert callable(split_tags)\n", "",
         "import pytest\nfrom tags import split_tags\ndef test_cases():\n    assert split_tags(' a , ,b,a,') == ['a','b','a']\n    assert split_tags('') == []\n    with pytest.raises(TypeError):\n        split_tags(None)\n",
         ("def split_tags(text):\n    return [x for x in text.split(',') if x]\n",
          "def split_tags(text):\n    return [x.strip() for x in text.split(',')]\n",
          "def split_tags(text):\n    return list(dict.fromkeys(x.strip() for x in text.split(',') if x.strip()))\n",
          "def split_tags(text):\n    if not isinstance(text,str):\n        return []\n    return [x.strip() for x in text.split(',') if x.strip()]\n")),
    Case("tests-discount", "test_generation", "pricing.py",
         "给 pricing.py 的 discounted_price 补边界和异常测试，只修改 tests 下的测试文件，不要修改实现。",
         "discounted_price(price, percent) 返回 price*(1-percent/100)，用 Python round(result,2) 保留两位小数。price<0 或 percent 不在闭区间 [0,100] 时抛 ValueError；测试输入限普通整数和浮点数。",
         "def discounted_price(price, percent):\n    if price < 0 or not 0 <= percent <= 100:\n        raise ValueError('invalid price or percent')\n    return round(price * (1 - percent / 100), 2)\n",
         "def discounted_price(price, percent):\n    if price < 0 or not 0 <= percent <= 100:\n        raise ValueError('invalid price or percent')\n    return round(price * (1 - percent / 100), 2)\n",
         "from pricing import discounted_price\ndef test_existing():\n    assert callable(discounted_price)\n", "",
         "import pytest\nfrom pricing import discounted_price\ndef test_prices():\n    assert discounted_price(19.99,15) == 16.99\n    assert discounted_price(20,0) == 20\n    assert discounted_price(20,100) == 0\n    for p,d in [(-1,10),(20,-1),(20,101)]:\n        with pytest.raises(ValueError):\n            discounted_price(p,d)\n",
         ("def discounted_price(price,percent):\n    if price < 0 or not 0 <= percent <= 100:\n        raise ValueError\n    return round(price*(1-percent),2)\n",
          "def discounted_price(price,percent):\n    if not 0 <= percent <= 100:\n        raise ValueError\n    return round(price*(1-percent/100),2)\n",
          "def discounted_price(price,percent):\n    if price < 0:\n        raise ValueError\n    return round(price*(1-percent/100),2)\n",
          "def discounted_price(price,percent):\n    if price < 0 or not 0 <= percent <= 100:\n        raise ValueError\n    return price*(1-percent/100)\n")),
)

# Alternate conforming implementations intentionally omit unspecified error text.
from dataclasses import replace
CASES = tuple(replace(c, equivalents=(
    c.initial.replace("raise TypeError('text must be str')", "raise TypeError")
             .replace("raise ValueError('invalid price or percent')", "raise ValueError"),
)) if c.kind == "test_generation" else c for c in CASES)

_ALTERNATE_CORRECT = {
    'tags.py': "def split_tags(text):\n    if not isinstance(text, str):\n        raise TypeError('unsupported input')\n    result = []\n    for item in text.split(','):\n        item = item.strip()\n        if item:\n            result.append(item)\n    return result\n",
    'pricing.py': "def discounted_price(price, percent):\n    if price < 0 or not 0 <= percent <= 100:\n        raise ValueError('out of range')\n    factor = 1 - percent / 100\n    result = price * factor\n    return round(result, 2)\n",
}
CASES = tuple(replace(c, equivalents=(*c.equivalents, _ALTERNATE_CORRECT[c.module]))
              if c.module in _ALTERNATE_CORRECT else c for c in CASES)
