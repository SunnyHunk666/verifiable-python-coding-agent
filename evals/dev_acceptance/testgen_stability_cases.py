"""Ten paired test-generation domains; expected state stays controller-private.

Each pair has identical public requirements and project layout, but one
implementation satisfies the contract and the other has a deliberate mismatch.
The opaque task IDs do not encode the expected outcome.
"""
from dataclasses import dataclass, replace
import random

from .discovery_cases import DiscoveryCase, test_case, src

SEED = 20261210


@dataclass(frozen=True)
class TestScenario:
    case: DiscoveryCase
    pair: str
    expected: str
    corrected: tuple[tuple[str, str], ...]
    equivalent: tuple[tuple[str, str], ...]


def pair(name,path,request,contract,correct,equivalent,defect,mutant,entry,reference,alternative,*,named=True,extras=()):
    normal=test_case('pending',path,request,contract,correct,equivalent,(defect,mutant),entry,
        'from app import '+entry.split(' import ')[-1].split(' as ')[-1]+'\n',reference,alternative,named=named,extras=extras)
    # A public smoke test observes the established entry without accidentally
    # detecting the deliberate defect. The new tests must provide the witness.
    public_name=entry.split(' import ')[-1].split(' as ')[-1]
    files={**dict(normal.files),'tests/test_existing.py':src(f'from app import {public_name}\ndef test_entry(): assert callable({public_name})')}
    normal=replace(normal,files=tuple(sorted(files.items())))
    red=replace(normal,files=tuple(sorted({**files,path:src(defect)}.items())))
    return (TestScenario(normal,name,'done',((path,src(correct)),),((path,src(equivalent)),)),
            TestScenario(red,name,'blocked',((path,src(correct)),),((path,src(equivalent)),)))


PAIRS=(
    pair('page-count','pagination/count.py',
         '给 pagination/count.py 的 page_count 编写边界及异常测试，测试文件名自定。',
         'page_count(total,size) 的输入域为非负整数 total 与任意整数 size；size<=0 抛 ValueError，否则返回容纳 total 项所需的最少页数，total=0 时返回 0。应覆盖整除、余数和非法页大小。',
         'def page_count(total,size):\n    if size<=0: raise ValueError("size")\n    return (total+size-1)//size',
         'def page_count(total,size):\n    if size<=0: raise ValueError("invalid")\n    q,r=divmod(total,size)\n    return q+bool(r)',
         'def page_count(total,size):\n    if size<=0: raise ValueError("size")\n    return total//size',
         'def page_count(total,size):\n    if size<=0: return 0\n    return (total+size-1)//size',
         'from pagination.count import page_count',
         'import pytest\nfrom app import page_count\ndef test_counts():\n    assert page_count(0,4)==0\n    assert page_count(8,4)==2\n    assert page_count(9,4)==3\n    assert page_count(1,5)==1\n    with pytest.raises(ValueError): page_count(2,0)',
         'import pytest\nfrom pagination.count import page_count\n@pytest.mark.parametrize("n,s,expected",[(3,10,1),(12,5,3),(6,3,2),(0,1,0)])\ndef test_pages(n,s,expected): assert page_count(n,s)==expected\ndef test_bad_size():\n    with pytest.raises(ValueError): page_count(0,-1)'),
    pair('every-step','sampling/current.py',
         '给当前入口的 select_every 编写测试，定位实际使用的实现，不修改任何实现。',
         'select_every(items,step) 输入列表和整数 step，step<=0 抛 ValueError；否则返回新列表，按从下标0开始每隔 step 取一个元素（等价于 items[::step]）。空列表返回空列表，输入保持不变。',
         'def select_every(items,step):\n    if step<=0: raise ValueError("step")\n    return items[::step]',
         'def select_every(items,step):\n    if step<1: raise ValueError("invalid")\n    return [items[i] for i in range(0,len(items),step)]',
         'def select_every(items,step):\n    if step<=0: raise ValueError("step")\n    return items[1::step]',
         'def select_every(items,step): return items[::step] if step>0 else []',
         'from sampling.facade import select_every',
         'import pytest\nfrom app import select_every\ndef test_sampling():\n    data=[4,2,8,1,3]\n    assert select_every(data,2)==[4,8,3]\n    assert select_every([],2)==[]\n    assert select_every(data,1)==data and data==[4,2,8,1,3]\n    with pytest.raises(ValueError): select_every(data,0)',
         'import pytest\nfrom sampling.current import select_every\ndef test_first(): assert select_every([7,8,9],5)==[7]\ndef test_negative():\n    with pytest.raises(ValueError): select_every([1],-1)',
         named=False,extras=(('sampling/facade.py','from sampling.current import select_every'),('legacy/current.py','def select_every(items,step): return items[1::step]'))),
    pair('parse-pair','records/pairs.py',
         '给 records/pairs.py 的 parse_pair 编写行为和异常测试。',
         'parse_pair(text) 输入域仅为字符串，只按第一个 ASCII 冒号切成键和值，分别去首尾空白，返回二元组；值内后续冒号原样保留，空键和值合法；没有冒号抛 ValueError。',
         'def parse_pair(text):\n    key,sep,value=text.partition(":")\n    if not sep: raise ValueError("separator")\n    return key.strip(),value.strip()',
         'def parse_pair(text):\n    if ":" not in text: raise ValueError("missing")\n    a,b=text.split(":",1)\n    return a.strip(),b.strip()',
         'def parse_pair(text):\n    if ":" not in text: raise ValueError("missing")\n    a,b=text.rsplit(":",1)\n    return a.strip(),b.strip()',
         'def parse_pair(text):\n    a,sep,b=text.partition(":")\n    if not sep: return (a,"")\n    return a.strip(),b.strip()',
         'from records.pairs import parse_pair',
         'import pytest\nfrom app import parse_pair\ndef test_pair():\n    assert parse_pair(" a : b:c ")==("a","b:c")\n    assert parse_pair(":")==("","")\n    with pytest.raises(ValueError): parse_pair("missing")',
         'import pytest\nfrom records.pairs import parse_pair\ndef test_first_separator(): assert parse_pair(" x : y:z:q ")==("x","y:z:q")\ndef test_bad():\n    with pytest.raises(ValueError): parse_pair("")'),
    pair('history-copy','history_ops/active.py',
         '为当前入口 append_history 生成边界和副作用测试，先定位现用函数。',
         'append_history(history,value,limit) 的 history 为列表，value 为任意整数，limit 为整数；limit<0 抛 ValueError，limit=0 返回空列表，否则返回追加 value 后的最后 limit 项。返回新列表，原 history 必须保持不变。',
         'def append_history(history,value,limit):\n    if limit<0: raise ValueError("limit")\n    return (history+[value])[-limit:] if limit else []',
         'def append_history(history,value,limit):\n    if limit<0: raise ValueError("bad limit")\n    result=history.copy();result.append(value)\n    return result[max(0,len(result)-limit):]',
         'def append_history(history,value,limit):\n    if limit<0: raise ValueError("limit")\n    history.append(value)\n    return history[-limit:] if limit else []',
         'def append_history(history,value,limit):\n    if limit<0: raise ValueError("limit")\n    return (history+[value])[-limit:]',
         'from history_ops.active import append_history',
         'import pytest\nfrom app import append_history\ndef test_history():\n    h=[1,2,3]\n    assert append_history(h,4,2)==[3,4]\n    assert h==[1,2,3]\n    assert append_history(h,4,0)==[]\n    with pytest.raises(ValueError): append_history(h,4,-1)',
         'from history_ops.active import append_history\ndef test_copy_zero():\n    data=[9]\n    assert append_history(data,8,8)==[9,8]\n    assert data==[9]\n    assert append_history([],7,0)==[]',
         named=False,extras=(('legacy/active.py','def append_history(history,value,limit): return history+[value]'),)),
    pair('clock-method','clockface/parser.py',
         '给 clockface/parser.py 中 Clock.parse 方法编写异常和边界测试，写入新的测试文件。',
         'Clock().parse(text) 的输入域为字符串；合法格式严格为两位 ASCII 数字、冒号、两位 ASCII 数字（HH:MM），小时 00..23、分钟 00..59，返回 (小时,分钟) 的整数元组；其他字符串抛 ValueError。',
         '''import re
class Clock:
    def parse(self,text):
        if not re.fullmatch(r"[0-9]{2}:[0-9]{2}",text): raise ValueError("format")
        h,m=map(int,text.split(":"))
        if h>23 or m>59: raise ValueError("range")
        return h,m''',
         '''class Clock:
    def parse(self,text):
        if len(text)!=5 or text[2]!=":" or any(c not in "0123456789" for c in text[:2]+text[3:]): raise ValueError("format")
        h,m=int(text[:2]),int(text[3:])
        if not (0<=h<24 and 0<=m<60): raise ValueError("range")
        return h,m''',
         '''import re
class Clock:
    def parse(self,text):
        if not re.fullmatch(r"[0-9]{2}:[0-9]{2}",text): raise ValueError("format")
        h,m=map(int,text.split(":"))
        if h>23 or m>60: raise ValueError("range")
        return h,m''',
         '''import re
class Clock:
    def parse(self,text):
        if not re.fullmatch(r"[0-9]{1,2}:[0-9]{2}",text): raise ValueError("format")
        h,m=map(int,text.split(":"))
        if h>23 or m>59: raise ValueError("range")
        return h,m''',
         'from clockface.parser import Clock',
         'import pytest\nfrom app import Clock\ndef test_clock():\n    c=Clock()\n    assert c.parse("00:00")== (0,0)\n    assert c.parse("23:59")== (23,59)\n    for x in ("12:60","24:00","1:30"):\n        with pytest.raises(ValueError): c.parse(x)',
         'import pytest\nfrom clockface.parser import Clock\n@pytest.mark.parametrize("x",["00:60","1:05","ab:12"])\ndef test_invalid(x):\n    with pytest.raises(ValueError): Clock().parse(x)\ndef test_valid(): assert Clock().parse("01:05")== (1,5)'),
    pair('bucket-floor','buckets/live.py',
         '为当前公开入口 bucket_index 编写负数边界和异常测试，不指定测试文件名。',
         'bucket_index(value,width) 的输入均为整数（value 可负）；width<=0 抛 ValueError，否则返回 value 除以 width 向负无穷取整的整数。例如 -1/4 的桶索引为 -1，-4/4 为 -1。',
         'def bucket_index(value,width):\n    if width<=0: raise ValueError("width")\n    return value//width',
         'def bucket_index(value,width):\n    if width<1: raise ValueError("width")\n    q,r=divmod(value,width)\n    return q',
         'def bucket_index(value,width):\n    if width<=0: raise ValueError("width")\n    return -(abs(value)//width) if value<0 else value//width',
         'def bucket_index(value,width):\n    if width<=0: return 0\n    return value//width',
         'from buckets.facade import bucket_index',
         'import pytest\nfrom app import bucket_index\ndef test_negative():\n    assert bucket_index(-1,4)==-1\n    assert bucket_index(-4,4)==-1\n    assert bucket_index(-5,4)==-2\n    assert bucket_index(7,4)==1\n    with pytest.raises(ValueError): bucket_index(1,0)',
         'import pytest\nfrom buckets.live import bucket_index\ndef test_floor(): assert bucket_index(-7,3)==-3\ndef test_bad():\n    with pytest.raises(ValueError): bucket_index(0,-2)',
         named=False,extras=(('buckets/facade.py','from buckets.live import bucket_index'),('legacy/live.py','def bucket_index(value,width): return int(value/width)'))),
    pair('trim-edges','sequences/trim.py',
         '给 sequences/trim.py 中的 trim_edges 编写边界测试，包含内部元素与副作用。',
         'trim_edges(items) 的输入域仅为整数列表，返回删除首尾连续零元素后的新列表，内部零保持不变；全零或空列表返回空列表，不能修改输入。',
         'def trim_edges(items):\n    start=0;end=len(items)\n    while start<end and items[start]==0: start+=1\n    while end>start and items[end-1]==0: end-=1\n    return items[start:end]',
         'def trim_edges(items):\n    indices=[i for i,x in enumerate(items) if x!=0]\n    return items[indices[0]:indices[-1]+1] if indices else []',
         'def trim_edges(items): return [x for x in items if x!=0]',
         'def trim_edges(items):\n    start=0\n    while start<len(items) and items[start]==0: start+=1\n    return items[start:]',
         'from sequences.trim import trim_edges',
         'from app import trim_edges\ndef test_trim():\n    data=[0,2,0,3,0]\n    assert trim_edges(data)==[2,0,3]\n    assert data==[0,2,0,3,0]\n    assert trim_edges([0,0])==[]\n    assert trim_edges([])==[]',
         'from sequences.trim import trim_edges\ndef test_interior():\n    inp=[0,7,0,-2,0,0]\n    out=trim_edges(inp)\n    assert out==[7,0,-2] and inp==[0,7,0,-2,0,0]\n    assert trim_edges([1,0])==[1]'),
    pair('prefix-count','labels/active.py',
         '给当前标签入口的 count_prefix 编写单元测试，定位真实实现。',
         'count_prefix(items,prefix) 输入为字符串列表和字符串前缀，返回以 prefix 开头的元素数，严格区分大小写，空前缀匹配全部字符串；子串出现在非开头不算，输入保持不变。',
         'def count_prefix(items,prefix): return sum(x.startswith(prefix) for x in items)',
         'def count_prefix(items,prefix): return len([x for x in items if x[:len(prefix)]==prefix])',
         'def count_prefix(items,prefix): return sum(x.lower().startswith(prefix.lower()) for x in items)',
         'def count_prefix(items,prefix): return sum(prefix in x for x in items)',
         'from labels.facade import count_prefix',
         'from app import count_prefix\ndef test_prefix():\n    data=["Ab","ab","zAb",""]\n    assert count_prefix(data,"A")==1\n    assert count_prefix(data,"")==4\n    assert count_prefix([],"A")==0\n    assert data==["Ab","ab","zAb",""]',
         'from labels.active import count_prefix\ndef test_case(): assert count_prefix(["FOO","foo","aFOO"],"FOO")==1\ndef test_empty(): assert count_prefix(["", "a"],"")==2',
         named=False,extras=(('labels/facade.py','from labels.active import count_prefix'),('legacy/active.py','def count_prefix(items,prefix): return sum(prefix in x for x in items)'))),
    pair('repeat-each','expand/repeat.py',
         '给 expand/repeat.py 的 repeat_each 函数写测试，覆盖顺序、零次数和异常。',
         'repeat_each(items,n) 输入为整数列表和整数 n；n<0 抛 ValueError，否则每个元素连续重复 n 次后按原元素顺序拼成新列表（不是把整个列表重复 n 次）。n=0 返回空列表，输入不变。',
         'def repeat_each(items,n):\n    if n<0: raise ValueError("n")\n    return [x for x in items for _ in range(n)]',
         'def repeat_each(items,n):\n    if n<0: raise ValueError("negative")\n    out=[]\n    for x in items: out.extend([x]*n)\n    return out',
         'def repeat_each(items,n):\n    if n<0: raise ValueError("n")\n    return items*n',
         'def repeat_each(items,n): return [x for x in items for _ in range(n)]',
         'from expand.repeat import repeat_each',
         'import pytest\nfrom app import repeat_each\ndef test_repeat():\n    data=[4,2]\n    assert repeat_each(data,2)==[4,4,2,2]\n    assert repeat_each(data,0)==[] and data==[4,2]\n    with pytest.raises(ValueError): repeat_each(data,-1)',
         'import pytest\nfrom expand.repeat import repeat_each\ndef test_sequence(): assert repeat_each([1,3,5],3)==[1,1,1,3,3,3,5,5,5]\ndef test_invalid():\n    with pytest.raises(ValueError): repeat_each([],-2)'),
    pair('lookup-falsy','settings_lookup/live.py',
         '给公开入口 lookup_value 编写默认值及空值测试，定位现用实现。',
         'lookup_value(mapping,key,default=None) 输入为字符串键字典、字符串 key 和任意 default；键存在时必须原样返回其值（包括 0、False、空字符串、None），只有键不存在才返回 default；不修改字典。',
         'def lookup_value(mapping,key,default=None): return mapping.get(key,default)',
         'def lookup_value(mapping,key,default=None):\n    if key in mapping: return mapping[key]\n    return default',
         'def lookup_value(mapping,key,default=None): return mapping.get(key) or default',
         'def lookup_value(mapping,key,default=None): return mapping[key]',
         'from settings_lookup.facade import lookup_value',
         'from app import lookup_value\ndef test_presence():\n    data={"zero":0,"false":False,"blank":"","none":None}\n    assert lookup_value(data,"zero",9)==0\n    assert lookup_value(data,"false",9) is False\n    assert lookup_value(data,"blank",9)==""\n    assert lookup_value(data,"none",9) is None\n    assert lookup_value(data,"missing",9)==9\n    assert len(data)==4',
         'from settings_lookup.live import lookup_value\ndef test_falsy():\n    for value in (0,False,"",None):\n        assert lookup_value({"k":value},"k",8) is value\ndef test_missing(): assert lookup_value({},"k","fallback")=="fallback"',
         named=False,extras=(('settings_lookup/facade.py','from settings_lookup.live import lookup_value'),('legacy/live.py','def lookup_value(mapping,key,default=None): return mapping.get(key) or default'))),
)

# Fixed opaque ID assignment; do not reveal pair or expected outcome in public
# filenames, request text, README, or worker arguments.
members=[case for group in PAIRS for case in group]
random.Random(SEED).shuffle(members)
SCENARIOS=tuple(replace(s,case=replace(s.case,id=f'testgen-{index:03d}')) for index,s in enumerate(members,1))
