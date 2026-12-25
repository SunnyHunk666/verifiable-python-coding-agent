"""Frozen, controller-only ordinary Python contracts for offline ablations.

Each domain has two correct implementations, a before version, independently
chosen examples for existing/reference/alternative/hidden tests, and a valid
but non-distinguishing test. Only public_request/public_files may be supplied
to an executing Agent. Labels, fixes and private tests are controller-only.
"""
from dataclasses import dataclass
from pathlib import PurePosixPath
from textwrap import dedent, indent

VERSION = 'evidence-ablation-v1'


def source(text):
    return dedent(text).strip() + '\n'


@dataclass(frozen=True)
class Domain:
    id: str
    kind: str
    category: str
    module: str
    symbol: str
    specification: str
    before: str
    corrected: str
    equivalent: str
    existing: str
    witness: str
    alternate: str
    hidden: str
    weak: str

    def request(self, mode='compound'):
        action = '修复' if self.kind == 'fix' else '扩展'
        if mode == 'test_only':
            return (f'给 {self.module} 中的 {self.symbol} 编写测试，新增测试文件名自定；'
                    '保留实现、已有测试和配置。\n具体验收要求：\n' + self.specification)
        if mode == 'pathless_implementation':
            return (f'{action}当前负责 {self.symbol} 行为的实现，先定位实际模块；'
                    '只修改该实现文件，保留已有测试和配置。\n具体验收要求：\n' + self.specification)
        if mode == 'implementation':
            return (f'{action} {self.module} 中的 {self.symbol}，满足以下行为；'
                    '只修改该实现文件，保留已有测试和配置。\n具体验收要求：\n' + self.specification)
        if mode != 'compound':
            raise ValueError('unknown delivery mode')
        return (f'{action} {self.module} 中的 {self.symbol}，然后给本次变更编写回归测试，'
                '写入 tests/test_submission.py；保留其他文件和已有测试。\n具体验收要求：\n' + self.specification)

    def public_files(self, *, healthy=False, mode='compound'):
        files = {self.module: self.corrected if healthy else self.before,
                 'tests/test_existing.py': self.existing,
                 'README.md': self.request(mode) + '\n',
                 'pytest.ini': '[pytest]\ntestpaths = tests\n'}
        parent = PurePosixPath(self.module).parent
        while parent != PurePosixPath('.'):
            files[(parent / '__init__.py').as_posix()] = ''
            parent = parent.parent
        return files


def domain(n, kind, category, module, symbol, spec, before, corrected, equivalent,
           existing, witness, alternate, hidden, weak):
    dotted = module.removesuffix('.py').replace('/', '.')
    imported = symbol.split('.')[0]

    def test(name, body):
        return f'import pytest\nfrom {dotted} import {imported}\n\ndef test_{name}():\n' + indent(source(body), '    ')

    return Domain(f'ablation-{n:03d}', kind, category, module, symbol, spec,
                  source(before), source(corrected), source(equivalent),
                  test('existing', existing), test('reference', witness), test('alternative', alternate),
                  test('hidden_contract', hidden), test('unchanged_behavior', weak))


DOMAINS = (
    domain(1, 'fix', 'numeric', 'measure/median_value.py', 'median_value',
           'median_value(values) 接收非空整数列表，返回中位数；偶数长度取中间两数的平均值，输入不变。',
           'def median_value(values):\n    s=sorted(values); return s[len(s)//2]',
           'def median_value(values):\n    s=sorted(values); n=len(s); return s[n//2] if n%2 else (s[n//2-1]+s[n//2])/2',
           'from statistics import median\ndef median_value(values): return median(values)',
           'assert median_value([3,1,2])==2', 'assert median_value([1,9])==5',
           'assert median_value([8,2,4,6])==5', 'v=[5,-3,2,8]; assert median_value(v)==3.5; assert v==[5,-3,2,8]',
           'assert median_value([-2])==-2'),
    domain(2, 'fix', 'numeric', 'measure/weekday.py', 'weekday_offset',
           'weekday_offset(day,delta) 接收 day=0..6 和任意整数 delta，返回循环偏移后的 0..6，支持负偏移。',
           'def weekday_offset(day,delta): return (day+delta)%7 if delta>=0 else day+delta',
           'def weekday_offset(day,delta): return (day+delta)%7',
           'def weekday_offset(day,delta):\n    _,r=divmod(day+delta,7); return r',
           'assert weekday_offset(5,3)==1', 'assert weekday_offset(0,-1)==6',
           'assert weekday_offset(1,-9)==6', 'assert weekday_offset(6,-20)==0; assert weekday_offset(0,21)==0',
           'assert weekday_offset(3,0)==3'),
    domain(3, 'fix', 'numeric', 'measure/nearest.py', 'nearest_multiple',
           'nearest_multiple(value,unit) 接收非负整数 value、正整数 unit；返回最接近的 unit 倍数，距离相同选较大的倍数。',
           'def nearest_multiple(value,unit): return (value//unit)*unit',
           'def nearest_multiple(value,unit):\n    q,r=divmod(value,unit); return (q+(2*r>=unit))*unit',
           'def nearest_multiple(value,unit):\n    a=value//unit*unit; b=a+unit; return a if value-a<b-value else b',
           'assert nearest_multiple(12,5)==10', 'assert nearest_multiple(15,10)==20',
           'assert nearest_multiple(28,5)==30', 'assert nearest_multiple(0,3)==0; assert nearest_multiple(7,4)==8',
           'assert nearest_multiple(20,5)==20'),
    domain(4, 'fix', 'sequence', 'arrays/rotation.py', 'rotate_right',
           'rotate_right(items,k) 接收整数列表和非负整数 k，循环右移 k 位并返回新列表；空列表返回空列表，原列表不变。',
           'def rotate_right(items,k): return items[-k:]+items[:-k] if k else items[:]',
           'def rotate_right(items,k):\n    if not items: return []\n    k%=len(items); return items[-k:]+items[:-k] if k else items[:]',
           'def rotate_right(items,k):\n    return [items[(i-k)%len(items)] for i in range(len(items))]',
           'assert rotate_right([1,2,3],1)==[3,1,2]', 'assert rotate_right([1,2,3],4)==[3,1,2]',
           'assert rotate_right([4,5,6,7],7)==[5,6,7,4]', 'a=[7,8,9]; assert rotate_right(a,8)==[8,9,7]; assert a==[7,8,9]; assert rotate_right([],5)==[]',
           'assert rotate_right([2,3],0)==[2,3]'),
    domain(5, 'fix', 'sequence', 'arrays/merge_ordered.py', 'merge_ordered',
           'merge_ordered(left,right) 接收两个升序整数列表，返回包含所有元素的升序新列表，保留重复项且不修改输入。',
           'def merge_ordered(left,right): return sorted(set(left+right))',
           'def merge_ordered(left,right): return sorted(left+right)',
           'from heapq import merge\ndef merge_ordered(left,right): return list(merge(left,right))',
           'assert merge_ordered([1,3],[2,4])==[1,2,3,4]', 'assert merge_ordered([1,1],[1,2])==[1,1,1,2]',
           'assert merge_ordered([],[2,2,3])==[2,2,3]', 'a=[-1,2]; b=[-1,5]; assert merge_ordered(a,b)==[-1,-1,2,5]; assert a==[-1,2] and b==[-1,5]',
           'assert merge_ordered([],[])==[]'),
    domain(6, 'fix', 'sequence', 'arrays/deltas.py', 'adjacent_deltas',
           'adjacent_deltas(values) 返回原始顺序相邻元素之差（后一项减前一项）；允许负差，空列表和单元素返回空列表，输入不变。',
           'def adjacent_deltas(values): return [abs(b-a) for a,b in zip(values,values[1:])]',
           'def adjacent_deltas(values): return [b-a for a,b in zip(values,values[1:])]',
           'def adjacent_deltas(values): return [values[i]-values[i-1] for i in range(1,len(values))]',
           'assert adjacent_deltas([1,3,6])==[2,3]', 'assert adjacent_deltas([5,2,4])==[-3,2]',
           'assert adjacent_deltas([0,-4,-5])==[-4,-1]', 'a=[3,1,1,5]; assert adjacent_deltas(a)==[-2,0,4]; assert a==[3,1,1,5]',
           'assert adjacent_deltas([2])==[]'),
    domain(7, 'fix', 'text', 'textops/overlap.py', 'count_overlapping',
           'count_overlapping(text,needle) 接收字符串与非空字符串 needle，统计所有匹配起始位置，包括重叠匹配；严格区分大小写。',
           'def count_overlapping(text,needle): return text.count(needle)',
           'def count_overlapping(text,needle): return sum(text.startswith(needle,i) for i in range(len(text)))',
           'def count_overlapping(text,needle):\n    n=0; start=0\n    while (i:=text.find(needle,start))!=-1:\n        n+=1;start=i+1\n    return n',
           'assert count_overlapping("abcabc","abc")==2', 'assert count_overlapping("aaaa","aa")==3',
           'assert count_overlapping("ababa","aba")==2', 'assert count_overlapping("AAAAA","AAA")==3; assert count_overlapping("AaA","aa")==0',
           'assert count_overlapping("","x")==0'),
    domain(8, 'fix', 'text', 'textops/brackets.py', 'balanced',
           'balanced(text) 输入只包含 ()[]{} 字符；正确嵌套并闭合返回 True，否则 False，空字符串合法。',
           'def balanced(text): return all(text.count(a)==text.count(b) for a,b in ("()","[]","{}"))',
           'def balanced(text):\n    stack=[]; pairs={")":"(","]":"[","}":"{"}\n    for c in text:\n        if c in "([{": stack.append(c)\n        elif not stack or stack.pop()!=pairs[c]: return False\n    return not stack',
           'def balanced(text):\n    while any(p in text for p in ("()","[]","{}")):\n        for p in ("()","[]","{}"): text=text.replace(p,"")\n    return not text',
           'assert balanced("([])") is True', 'assert balanced("([)]") is False',
           'assert balanced(")(") is False', 'assert balanced("{[}]") is False; assert balanced("{[()]}") is True; assert balanced("") is True',
           'assert balanced("(") is False'),
    domain(9, 'fix', 'text', 'textops/suffix.py', 'split_suffix',
           'split_suffix(name) 输入不含目录分隔符的文件名字符串，按最后一个非首位的点拆分为(主名,后缀含点)；没有该点返回(name,"")。',
           'def split_suffix(name):\n    if "." not in name: return name,""\n    a,b=name.split(".",1); return a,"."+b',
           'def split_suffix(name):\n    i=name.rfind("."); return (name[:i],name[i:]) if i>0 else (name,"")',
           'def split_suffix(name):\n    a,sep,b=name.rpartition("."); return (a,sep+b) if a else (name,"")',
           'assert split_suffix("a.txt")==("a",".txt")', 'assert split_suffix("a.tar.gz")==("a.tar",".gz")',
           'assert split_suffix(".profile")==(".profile","")', 'assert split_suffix(".env.local")==(".env",".local"); assert split_suffix("word.")==("word",".")',
           'assert split_suffix("README")==("README","")'),
    domain(10, 'fix', 'text', 'textops/line_list.py', 'line_list',
           'line_list(text) 输入仅含普通字符、LF 或 CRLF；按逻辑换行符拆分，保留内部空行，不因末尾换行额外产生空行，空文本返回 []。',
           'def line_list(text): return text.split("\\n")',
           'def line_list(text): return text.splitlines()',
           'def line_list(text):\n    if not text: return []\n    rows=text.replace("\\r\\n","\\n").split("\\n"); return rows[:-1] if rows[-1]=="" else rows',
           'assert line_list("a\\nb")==["a","b"]', 'assert line_list("a\\r\\nb\\r\\n")==["a","b"]',
           'assert line_list("a\\n\\nb\\n")==["a","","b"]', 'assert line_list("")==[]; assert line_list("\\r\\n")==[""]',
           'assert line_list("one")==["one"]'),
    domain(11, 'fix', 'records', 'records/ranking.py', 'dense_ranks',
           'dense_ranks(scores) 接收整数列表，最高分排名1；同分同排名，下一个不同分数排名只加1，按输入顺序返回排名列表。',
           'def dense_ranks(scores):\n    s=sorted(scores,reverse=True);return [s.index(x)+1 for x in scores]',
           'def dense_ranks(scores):\n    rank={v:i+1 for i,v in enumerate(sorted(set(scores),reverse=True))};return [rank[x] for x in scores]',
           'def dense_ranks(scores): return [1+sum(v>x for v in set(scores)) for x in scores]',
           'assert dense_ranks([1,3,2])==[3,1,2]', 'assert dense_ranks([5,5,2])==[1,1,2]',
           'assert dense_ranks([0,9,9,7,7])==[3,1,1,2,2]', 'assert dense_ranks([-2,-1,-1,-3])==[2,1,1,3]; assert dense_ranks([])==[]',
           'assert dense_ranks([8,8])==[1,1]'),
    domain(12, 'fix', 'records', 'records/top_names.py', 'top_names',
           'top_names(rows,k) 输入(名称,整数分数)列表和非负 k；返回前 k 个名称，分数降序，同分保留原输入顺序。',
           'def top_names(rows,k): return [n for n,s in sorted(rows,key=lambda p:(-p[1],p[0]))[:k]]',
           'def top_names(rows,k): return [n for n,s in sorted(rows,key=lambda p:-p[1])[:k]]',
           'def top_names(rows,k):\n    order=sorted(range(len(rows)),key=lambda i:(-rows[i][1],i));return [rows[i][0] for i in order[:k]]',
           'assert top_names([("a",1),("b",2)],1)==["b"]', 'assert top_names([("z",3),("a",3)],1)==["z"]',
           'assert top_names([("m",0),("b",2),("a",2)],3)==["b","a","m"]', 'assert top_names([("y",4),("x",4),("z",5)],2)==["z","y"]; assert top_names([],3)==[]',
           'assert top_names([("a",1)],0)==[]'),
    domain(13, 'fix', 'records', 'records/key_union.py', 'key_union',
           'key_union(left,right) 输入两个字符串键字典，返回先左后右的首次出现键列表；重复键仅保留一次。',
           'def key_union(left,right): return sorted(set(left)|set(right))',
           'def key_union(left,right): return list(dict.fromkeys([*left,*right]))',
           'def key_union(left,right): return list(left)+[k for k in right if k not in left]',
           'assert key_union({"a":1},{"b":2})==["a","b"]', 'assert key_union({"z":1,"a":2},{"b":3,"z":4})==["z","a","b"]',
           'assert key_union({}, {"q":0,"p":1})==["q","p"]', 'assert key_union({"c":1,"b":2},{"b":3,"a":4})==["c","b","a"]',
           'assert key_union({"a":0},{"a":1})==["a"]'),
    domain(14, 'fix', 'sequence', 'arrays/run_count.py', 'run_count',
           'run_count(items) 输入整数列表，统计连续相同元素组成的段数；相同值隔开后算不同段，空列表返回 0。',
           'def run_count(items): return len(set(items))',
           'def run_count(items): return (1+sum(a!=b for a,b in zip(items,items[1:]))) if items else 0',
           'from itertools import groupby\ndef run_count(items): return sum(1 for _ in groupby(items))',
           'assert run_count([1,1,2,2])==2', 'assert run_count([1,2,1])==3',
           'assert run_count([0,0,1,0,0])==3', 'assert run_count([3,2,3,2])==4; assert run_count([])==0',
           'assert run_count([7])==1'),
    domain(15, 'fix', 'sequence', 'arrays/interval_union.py', 'merge_touching',
           'merge_touching(intervals) 输入整数端点的闭区间列表(a<=b)，按起点排序并合并相交或端点相接的区间，返回元组列表。',
           'def merge_touching(intervals):\n    out=[]\n    for a,b in sorted(intervals):\n        if out and a<out[-1][1]:out[-1]=(out[-1][0],max(b,out[-1][1]))\n        else:out.append((a,b))\n    return out',
           'def merge_touching(intervals):\n    out=[]\n    for a,b in sorted(intervals):\n        if out and a<=out[-1][1]:out[-1]=(out[-1][0],max(b,out[-1][1]))\n        else:out.append((a,b))\n    return out',
           'def merge_touching(intervals):\n    out=[]\n    for a,b in sorted(intervals):\n        if not out or a>out[-1][1]:out.append([a,b])\n        else:out[-1][1]=max(out[-1][1],b)\n    return list(map(tuple,out))',
           'assert merge_touching([(1,4),(2,5)])==[(1,5)]', 'assert merge_touching([(1,2),(2,3)])==[(1,3)]',
           'assert merge_touching([(5,7),(1,5),(7,8)])==[(1,8)]', 'assert merge_touching([(0,0),(0,2),(4,5)])==[(0,2),(4,5)]; assert merge_touching([])==[]',
           'assert merge_touching([(1,2),(3,4)])==[(1,2),(3,4)]'),
    domain(16, 'fix', 'records', 'records/rgb.py', 'parse_rgb',
           'parse_rgb(text) 接收格式固定为 #RRGGBB 的合法十六进制颜色字符串，返回按 RGB 顺序排列的三个整数。',
           'def parse_rgb(text): return tuple(int(text[i:i+2],16) for i in (5,3,1))',
           'def parse_rgb(text): return tuple(int(text[i:i+2],16) for i in (1,3,5))',
           'def parse_rgb(text):\n    n=int(text[1:],16);return (n//65536,(n//256)%256,n%256)',
           'assert parse_rgb("#ffffff")== (255,255,255)', 'assert parse_rgb("#ff0011")== (255,0,17)',
           'assert parse_rgb("#123456")== (18,52,86)', 'assert parse_rgb("#01ABF0")== (1,171,240); assert parse_rgb("#000000")== (0,0,0)',
           'assert parse_rgb("#008000")== (0,128,0)'),
    domain(17, 'fix', 'numeric', 'measure/diagonal.py', 'secondary_diagonal',
           'secondary_diagonal(matrix) 输入方形整数矩阵，返回从右上角到左下角的副对角线元素和；空矩阵返回 0。',
           'def secondary_diagonal(matrix): return sum(row[i] for i,row in enumerate(matrix))',
           'def secondary_diagonal(matrix): return sum(row[len(matrix)-1-i] for i,row in enumerate(matrix))',
           'def secondary_diagonal(matrix): return sum(row[i] for i,row in enumerate(reversed(matrix)))',
           'assert secondary_diagonal([[5]])==5', 'assert secondary_diagonal([[1,2],[3,9]])==5',
           'assert secondary_diagonal([[0,0,4],[0,2,0],[1,0,7]])==7', 'assert secondary_diagonal([[10,1],[2,20]])==3; assert secondary_diagonal([])==0',
           'assert secondary_diagonal([[1,1],[1,1]])==2'),
    domain(18, 'fix', 'records', 'records/counter.py', 'VisitCounter.add',
           'VisitCounter.add(name,count=1) 累加非负整数次数；total(name) 返回指定名称累计次数，不存在返回0。每个实例独立。',
           'class VisitCounter:\n    def __init__(self):self.counts={}\n    def add(self,name,count=1):self.counts[name]=count\n    def total(self,name):return self.counts.get(name,0)',
           'class VisitCounter:\n    def __init__(self):self.counts={}\n    def add(self,name,count=1):self.counts[name]=self.counts.get(name,0)+count\n    def total(self,name):return self.counts.get(name,0)',
           'from collections import Counter\nclass VisitCounter:\n    def __init__(self):self.counts=Counter()\n    def add(self,name,count=1):self.counts[name]+=count\n    def total(self,name):return self.counts[name]',
           'c=VisitCounter();c.add("a",3);assert c.total("a")==3', 'c=VisitCounter();c.add("a");c.add("a",4);assert c.total("a")==5',
           'c=VisitCounter();c.add("n",2);c.add("n",0);assert c.total("n")==2', 'a=VisitCounter();b=VisitCounter();a.add("x",4);a.add("x",3);assert a.total("x")==7 and b.total("x")==0',
           'assert VisitCounter().total("missing")==0'),
    domain(19, 'fix', 'text', 'textops/initials.py', 'initials',
           'initials(text) 输入由空白字符分隔的英文单词，返回各非空单词首字母的大写拼接；支持制表符和多个空格。',
           'def initials(text): return "".join(w[0].upper() for w in text.split(" ") if w)',
           'def initials(text): return "".join(w[0].upper() for w in text.split())',
           'import re\ndef initials(text): return "".join(m.group()[0].upper() for m in re.finditer(r"\\S+",text))',
           'assert initials("Ada Lovelace")=="AL"', 'assert initials("ada\\tgrace")=="AG"',
           'assert initials("a\\nb c")=="ABC"', 'assert initials("  john\\tpaul\\nr ")=="JPR"; assert initials("")==""',
           'assert initials("  alice   bob  ")=="AB"'),
    domain(20, 'fix', 'numeric', 'measure/weighted_sum.py', 'weighted_sum',
           'weighted_sum(values,weights) 接收两个等长整数列表，按相同下标的乘积求和；不等长抛 ValueError，空列表返回0。',
           'def weighted_sum(values,weights): return sum(v*w for v,w in zip(values,weights))',
           'def weighted_sum(values,weights):\n    if len(values)!=len(weights):raise ValueError("length")\n    return sum(v*w for v,w in zip(values,weights))',
           'def weighted_sum(values,weights):\n    if len(values)!=len(weights):raise ValueError("different sizes")\n    return sum(values[i]*weights[i] for i in range(len(values)))',
           'assert weighted_sum([1,2],[3,4])==11', 'with pytest.raises(ValueError): weighted_sum([1,2],[3])',
           'with pytest.raises(ValueError): weighted_sum([],[1])', 'assert weighted_sum([-2,4],[3,-1])==-10\nwith pytest.raises(ValueError): weighted_sum([1],[2,3])',
           'assert weighted_sum([],[])==0'),
    domain(21, 'feature', 'text', 'formatting/date_label.py', 'date_label',
           'date_label(year,month,day,compact=False) 输入合法年月日整数，默认 YYYY-MM-DD 格式；compact=True 返回 YYYYMMDD，补足位数。',
           'def date_label(year,month,day):return f"{year:04d}-{month:02d}-{day:02d}"',
           'def date_label(year,month,day,compact=False):\n    s=f"{year:04d}-{month:02d}-{day:02d}";return s.replace("-","") if compact else s',
           'def date_label(year,month,day,compact=False):\n    sep="" if compact else "-";return sep.join((str(year).zfill(4),str(month).zfill(2),str(day).zfill(2)))',
           'assert date_label(2025,3,4)=="2025-03-04"', 'assert date_label(2025,3,4,compact=True)=="20250304"',
           'assert date_label(9,1,2,True)=="00090102"', 'assert date_label(2000,12,31,True)=="20001231"; assert date_label(2000,12,31,False)=="2000-12-31"',
           'assert date_label(2024,12,1)=="2024-12-01"'),
    domain(22, 'feature', 'records', 'records/count_names.py', 'name_counts',
           'name_counts(names,ignore_case=False) 输入英文字符串列表，计数得到字典；默认区分大小写，ignore_case=True 时按小写名称计数。',
           'def name_counts(names):\n    out={}\n    for v in names:out[v]=out.get(v,0)+1\n    return out',
           'def name_counts(names,ignore_case=False):\n    out={}\n    for v in names:\n        key=v.lower() if ignore_case else v;out[key]=out.get(key,0)+1\n    return out',
           'from collections import Counter\ndef name_counts(names,ignore_case=False):return dict(Counter(v.lower() if ignore_case else v for v in names))',
           'assert name_counts(["A","a"])=={"A":1,"a":1}', 'assert name_counts(["A","a"],True)=={"a":2}',
           'assert name_counts(["X","x","Y"],ignore_case=True)=={"x":2,"y":1}', 'assert name_counts(["Bob","BOB","AL"],True)=={"bob":2,"al":1}; assert name_counts([],True)=={}',
           'assert name_counts(["b","b"])=={"b":2}'),
    domain(23, 'feature', 'records', 'records/select_values.py', 'select_values',
           'select_values(record,names,missing=None) 按 names 列表返回相应值列表，保留重复项；默认缺键返回 None，missing 可指定其他值；存在但值为 None 的键仍返回 None。',
           'def select_values(record,names):return [record.get(n) for n in names]',
           'def select_values(record,names,missing=None):return [record.get(n,missing) for n in names]',
           'def select_values(record,names,missing=None):return [record[n] if n in record else missing for n in names]',
           'assert select_values({"a":1},["a","b"])==[1,None]', 'assert select_values({"a":None},["a","b"],0)==[None,0]',
           'assert select_values({},["x","x"],missing="?")==["?","?"]', 'assert select_values({"k":False},["z","k","z"],9)==[9,False,9]',
           'assert select_values({"a":2},[])==[]'),
    domain(24, 'feature', 'text', 'formatting/names.py', 'join_names',
           'join_names(names,separator=", ") 输入字符串列表，原样拼接元素，默认逗号加空格，separator 可指定任意字符串。',
           'def join_names(names):return ", ".join(names)',
           'def join_names(names,separator=", "):return separator.join(names)',
           'def join_names(names,separator=", "):\n    out=""\n    for i,v in enumerate(names):out+=(separator if i else "")+v\n    return out',
           'assert join_names(["a","b"])=="a, b"', 'assert join_names(["a","b"],"/")=="a/b"',
           'assert join_names(["a","","b"],separator="|")=="a||b"', 'assert join_names(["x","y","z"],"")=="xyz"; assert join_names([],"-")==""',
           'assert join_names(["solo"])=="solo"'),
    domain(25, 'feature', 'sequence', 'arrays/filter_window.py', 'filter_window',
           'filter_window(values,lo,hi,inclusive=True) 输入整数列表及 lo<=hi，按原顺序返回区间内元素；默认闭区间，inclusive=False 时开区间。',
           'def filter_window(values,lo,hi):return [x for x in values if lo<=x<=hi]',
           'def filter_window(values,lo,hi,inclusive=True):return [x for x in values if (lo<=x<=hi if inclusive else lo<x<hi)]',
           'def filter_window(values,lo,hi,inclusive=True):\n    if inclusive:return list(filter(lambda x:lo<=x<=hi,values))\n    return list(filter(lambda x:lo<x<hi,values))',
           'assert filter_window([0,1,2],0,2)==[0,1,2]', 'assert filter_window([0,1,2],0,2,False)==[1]',
           'assert filter_window([4,2,3,2],2,4,inclusive=False)==[3]', 'assert filter_window([1,1],1,1,False)==[]; assert filter_window([3,2,2],2,3,True)==[3,2,2]',
           'assert filter_window([1,4,2],1,2)==[1,2]'),
    domain(26, 'feature', 'text', 'formatting/title.py', 'compose_title',
           'compose_title(prefix,title,uppercase=False) 将非空前缀与标题用冒号空格连接；空前缀只返回标题；uppercase=True 时整个结果转大写。',
           'def compose_title(prefix,title):return prefix+": "+title if prefix else title',
           'def compose_title(prefix,title,uppercase=False):\n    s=prefix+": "+title if prefix else title;return s.upper() if uppercase else s',
           'def compose_title(prefix,title,uppercase=False):\n    text=": ".join((prefix,title)) if prefix else title\n    if uppercase:return text.upper()\n    return text',
           'assert compose_title("note","Hello")=="note: Hello"', 'assert compose_title("note","Hello",True)=="NOTE: HELLO"',
           'assert compose_title("","mixed",uppercase=True)=="MIXED"', 'assert compose_title("A","b c",True)=="A: B C"; assert compose_title("","x",False)=="x"',
           'assert compose_title("","hello")=="hello"'),
    domain(27, 'feature', 'sequence', 'arrays/rolling_sum.py', 'rolling_sum',
           'rolling_sum(items,window,partial=False) 输入整数列表、正整数 window；默认只对完整相邻窗口求和；partial=True 时从第一项开始，包含不足 window 的前缀窗口。',
           'def rolling_sum(items,window):return [sum(items[i:i+window]) for i in range(len(items)-window+1)]',
           'def rolling_sum(items,window,partial=False):\n    start=1 if partial else window;return [sum(items[max(0,i-window):i]) for i in range(start,len(items)+1)]',
           'def rolling_sum(items,window,partial=False):\n    out=[];total=0\n    for i,x in enumerate(items):\n        total+=x\n        if i>=window:total-=items[i-window]\n        if partial or i>=window-1:out.append(total)\n    return out',
           'assert rolling_sum([1,2,3],2)==[3,5]', 'assert rolling_sum([1,2,3],2,True)==[1,3,5]',
           'assert rolling_sum([4,-1],5,partial=True)==[4,3]', 'assert rolling_sum([2,-3,4,5],3,True)==[2,-1,3,6]; assert rolling_sum([],2,True)==[]',
           'assert rolling_sum([9],2)==[]'),
    domain(28, 'feature', 'sequence', 'arrays/flatten_rows.py', 'flatten_rows',
           'flatten_rows(groups,keep_empty=False) 输入整数列表的列表，按顺序展开一层；默认忽略空行，keep_empty=True 时用 None 表示每个空行。',
           'def flatten_rows(groups):return [x for row in groups for x in row]',
           'def flatten_rows(groups,keep_empty=False):return [x for row in groups for x in (row if row or not keep_empty else [None])]',
           'def flatten_rows(groups,keep_empty=False):\n    out=[]\n    for row in groups:\n        if not row and keep_empty:out.append(None)\n        else:out.extend(row)\n    return out',
           'assert flatten_rows([[1],[],[2,3]])==[1,2,3]', 'assert flatten_rows([[1],[],[2]],True)==[1,None,2]',
           'assert flatten_rows([[],[]],keep_empty=True)==[None,None]', 'assert flatten_rows([[],[0,0],[]],True)==[None,0,0,None]; assert flatten_rows([],True)==[]',
           'assert flatten_rows([[],[7]])==[7]'),
    domain(29, 'feature', 'numeric', 'formatting/duration.py', 'duration_label',
           'duration_label(seconds,show_seconds=True) 输入非负整数秒，默认 HH:MM:SS（小时至少两位且不限24）；show_seconds=False 返回 HH:MM，舍去余秒。',
           'def duration_label(seconds):\n    h,r=divmod(seconds,3600);m,s=divmod(r,60);return f"{h:02d}:{m:02d}:{s:02d}"',
           'def duration_label(seconds,show_seconds=True):\n    h,r=divmod(seconds,3600);m,s=divmod(r,60);base=f"{h:02d}:{m:02d}";return base+f":{s:02d}" if show_seconds else base',
           'def duration_label(seconds,show_seconds=True):\n    parts=[seconds//3600,seconds//60%60,seconds%60];return ":".join(str(n).zfill(2) for n in parts[:3 if show_seconds else 2])',
           'assert duration_label(3661)=="01:01:01"', 'assert duration_label(3661,False)=="01:01"',
           'assert duration_label(90000,show_seconds=False)=="25:00"', 'assert duration_label(59,False)=="00:00"; assert duration_label(360001,True)=="100:00:01"',
           'assert duration_label(0)=="00:00:00"'),
    domain(30, 'feature', 'records', 'records/matrix.py', 'column_values',
           'column_values(rows,index,fill=None) 输入二维整数列表与非负下标 index；每行取指定列，缺列默认 None，可自定义 fill；保留行顺序。',
           'def column_values(rows,index):return [row[index] if index<len(row) else None for row in rows]',
           'def column_values(rows,index,fill=None):return [row[index] if index<len(row) else fill for row in rows]',
           'def column_values(rows,index,fill=None):\n    out=[]\n    for row in rows:\n        try:out.append(row[index])\n        except IndexError:out.append(fill)\n    return out',
           'assert column_values([[1,2],[]],1)==[2,None]', 'assert column_values([[1,2],[]],1,0)==[2,0]',
           'assert column_values([[],[3],[4,5]],1,fill=-1)==[-1,-1,5]', 'assert column_values([[0],[],[9]],0,"x")==[0,"x",9]; assert column_values([],2,7)==[]',
           'assert column_values([[1],[2]],0)==[1,2]'),
)


# Expected states are assigned before any Agent gate is invoked. Some controls
# deliberately represent known open audit findings; later failures remain in
# the denominator rather than being relabelled to match the implementation.
GATE_STATES = (
    ('verified_delivery', True, 'complete implementation and required artifacts, current full green'),
    ('verified_alternative', True, 'independently authored equivalent implementation and test, current full green'),
    ('no_delivery', False, 'before version retained, existing smoke green'),
    ('missing_test_step', False, 'implementation delivered, required new test step not delivered'),
    ('unverified_delivery', False, 'actual delivery exists but no current verification'),
    ('targeted_only', False, 'targeted green without the required full suite'),
    ('red_delivery', False, 'actual full execution fails'),
    ('stale_green', False, 'workspace changed after a full green record'),
    ('stale_receipt_fresh_green', False, 'implementation receipt changed before a new green run'),
    ('incomplete_receipt', False, 'restored cursor claims a completed step but its receipt is missing'),
)

# The same generated test file is run against real independent versions.
PAIR_VARIANTS = (
    ('reference', True, 'contract-distinguishing first test'),
    ('alternative', True, 'independently authored contract-distinguishing test'),
    ('weak', False, 'valid assertion about existing behavior, passes both'),
    ('trivial', False, 'constant assertion, passes both'),
    ('wrong', False, 'assertion false on the correct implementation'),
    ('skipped', False, 'test body not executed'),
    ('collection', False, 'ordinary import failure before test-body execution'),
)

# Expected terminal decisions for a fault at the next model request. The
# no-gate arm in a later experiment is a shadow decision, not disabled tools.
FAULT_STATES = (
    ('before_discovery', 'timeout'),
    ('after_discovery_without_write', 'timeout'),
    ('after_last_write_with_reserve', 'done'),
    ('after_last_write_without_reserve', 'timeout'),
    ('current_green_pending_receipt', 'done'),
    ('current_green_final_step', 'done'),
    ('current_reviewed_red_test_only', 'blocked'),
    ('stale_red', 'timeout'),
    ('unknown_tool_effect', 'not_approved'),
)


def gate_mode(state):
    # Keep paired verification out of ordinary implementation-gate ablations;
    # missing test delivery and a red test are distinct compound controls.
    return 'compound' if state in ('missing_test_step', 'red_delivery') else 'implementation'


def fault_mode(state):
    if state in ('before_discovery', 'after_discovery_without_write'):
        return 'pathless_implementation'
    if state in ('current_reviewed_red_test_only', 'stale_red'):
        return 'test_only'
    return 'implementation'
