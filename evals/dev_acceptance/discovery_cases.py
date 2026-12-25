"""15 independently authored multi-file discovery tasks; private labels stay here."""
from dataclasses import dataclass
from textwrap import dedent
from pathlib import PurePosixPath


def src(text):
    return dedent(text).strip() + '\n'


@dataclass(frozen=True)
class Stage:
    workflow: str
    operation: str
    paths: tuple[str, ...] = ()  # exact existing destinations, private
    subject: str = ''  # test subject (private unless named)
    named_subject: bool = False
    new_root: str = ''  # flexible new module name, under this existing package


@dataclass(frozen=True)
class DiscoveryCase:
    id: str
    category: str
    request: str
    specification: str
    files: tuple[tuple[str, str], ...]
    stages: tuple[Stage, ...]
    hidden: str
    reference: tuple[tuple[str, str], ...]
    alternative: tuple[tuple[str, str], ...]
    mutants: tuple[tuple[tuple[str, str], ...], ...] = ()
    equivalents: tuple[tuple[tuple[str, str], ...], ...] = ()

    @property
    def kind(self):
        return 'compound' if len(self.stages)>1 else self.stages[0].workflow

    @property
    def mode(self):
        return 'compound' if len(self.stages)>1 else 'test_generation' if self.kind=='test_generation' else 'implementation'

    def public_files(self):
        return {**dict(self.files), 'README.md': self.specification+'\n', 'pytest.ini': '[pytest]\ntestpaths = tests\n'}


def project(path, initial, entry, visible, extras=()):
    files={path:src(initial),'app.py':src(entry),'tests/test_existing.py':src(visible),
           'utils/formatting.py':'def as_text(value): return str(value)\n', **{p:src(v) for p,v in extras}}
    for name in tuple(files):
        parent=PurePosixPath(name).parent.as_posix()
        if parent not in ('.','tests','docs') and name.endswith('.py'):
            files.setdefault(parent+'/__init__.py','')
    return tuple(sorted(files.items()))


IMPLEMENTATION_ONLY='只修改负责该功能的实现模块；保留公开入口、调用者、已有测试、旧版和其他模块，不新增测试。'
TEST_ONLY='只在 tests 目录新增 Python 测试文件，文件名自定；保留现有测试与实现，不修改配置。'


def change(id, category, flow, path, request, contract, initial, correct, alternate, entry, visible, hidden, extras=()):
    return DiscoveryCase(id,category,request,contract+'\n'+IMPLEMENTATION_ONLY,
                         project(path,initial,entry,visible,extras),(Stage(flow,'modify',(path,)),),src(hidden),
                         ((path,src(correct)),),((path,src(alternate)),))


def test_case(id,path,request,contract,implementation,equivalent,mutants,entry,visible,generated,alternate_tests,*,named=True,extras=()):
    return DiscoveryCase(id,'test_destination',request,contract+'\n'+TEST_ONLY,project(path,implementation,entry,visible,extras),
                         (Stage('test_generation','create',subject=path,named_subject=named),),'',
                         (('tests/test_submission.py',src(generated)),),(('tests/test_alternative.py',src(alternate_tests)),),
                         tuple(((path,src(m)),) for m in mutants),(((path,src(equivalent)),),))


FIXES=(
    change('discovery-fix-shipping','pathless_fix','bugfix','shipping/rates.py',
           '修复购物车运费在金额恰好达到免运费门槛时仍然收费的问题。',
           'shipping_fee(amount, threshold=100) 在 amount >= threshold 时返回 0，否则返回 8；金额为非负整数，门槛为正整数。',
           'def shipping_fee(amount, threshold=100): return 0 if amount>threshold else 8',
           'def shipping_fee(amount, threshold=100): return 0 if amount>=threshold else 8',
           'def shipping_fee(amount, threshold=100):\n    if amount<threshold: return 8\n    return 0',
           'from shipping.rates import shipping_fee',
           'from app import shipping_fee\ndef test_existing(): assert shipping_fee(20)==8 and shipping_fee(150)==0',
           'from app import shipping_fee\ndef test_boundary():\n    assert [shipping_fee(x) for x in (0,99,100,101)]==[8,8,0,0]\n    assert shipping_fee(20,20)==0\n    assert shipping_fee(19,20)==8',
           (('shipping/formatting.py','def format_fee(fee): return f"{fee} yuan"'),)),
    change('discovery-fix-limited-count','pathless_fix','bugfix','inventory/reservation.py',
           '修复商品库存恰好满足预订数量时被错误拒绝的问题。',
           'reserve(stock,count) 在 0 <= count <= stock 时返回 stock-count，count 为负或超过库存时抛 ValueError。stock 是非负整数。',
           'def reserve(stock,count):\n    if count<0 or count>=stock: raise ValueError("count")\n    return stock-count',
           'def reserve(stock,count):\n    if count<0 or count>stock: raise ValueError("count")\n    return stock-count',
           'def reserve(stock,count):\n    if 0<=count<=stock: return stock-count\n    raise ValueError("invalid count")',
           'from inventory.reservation import reserve','from app import reserve\ndef test_existing(): assert reserve(10,3)==7',
           'import pytest\nfrom app import reserve\ndef test_boundary():\n    assert reserve(5,5)==0\n    assert reserve(0,0)==0\n    assert reserve(5,0)==5\n    for count in (-1,6):\n        with pytest.raises(ValueError): reserve(5,count)',
           (('inventory/display.py','def badge(stock): return str(stock)'),)),
    change('discovery-fix-report-empty','pathless_fix','bugfix','reports/aggregation.py',
           '修复生成销量摘要时空数据导致平均值计算失败的问题。',
           'mean_sales(values) 返回普通整数列表的算术平均值；空列表返回 None，输入不变。',
           'def mean_sales(values): return sum(values)/len(values)',
           'def mean_sales(values): return sum(values)/len(values) if values else None',
           'from statistics import mean\ndef mean_sales(values):\n    if not values: return None\n    return mean(values)',
           'from reports.aggregation import mean_sales','from app import mean_sales\ndef test_existing(): assert mean_sales([2,4])==3',
           'from app import mean_sales\ndef test_empty():\n    assert mean_sales([]) is None\n    assert mean_sales([0])==0\n    data=[1,2,6]\n    assert mean_sales(data)==3\n    assert data==[1,2,6]',
           (('reports/display.py','def title(name): return name.upper()'),)),
)

FEATURES=(
    change('discovery-feature-message-prefix','pathless_feature','feature','messages/formatters.py',
           '为当前消息格式化功能新增可选前缀参数，原来的调用方式不变。',
           'format_message(text, prefix="") 去掉 text 两端空白，若 prefix 非空则将原样 prefix 和一个空格加在前面；默认行为不变，空字符串允许。',
           'def format_message(text): return text.strip()',
           'def format_message(text,prefix=""):\n    result=text.strip()\n    return prefix+" "+result if prefix else result',
           'def format_message(text,prefix=""): return f"{prefix} {text.strip()}" if prefix else text.strip()',
           'from messages.formatters import format_message','from app import format_message\ndef test_existing(): assert format_message(" hi ")=="hi"',
           'from app import format_message\ndef test_prefix():\n    assert format_message(" hi ",prefix="INFO")=="INFO hi"\n    assert format_message("hi","")=="hi"\n    assert format_message("",prefix="!")=="! "\n    assert format_message("  ")==""',
           (('messages/display.py','def render(text): return text.upper()'),)),
    change('discovery-feature-summary-zero','pathless_feature','feature','sales/summary.py',
           '给销售汇总增加一个可选参数，用于在结果中排除金额为零的分类。',
           'summarize(rows,include_zero=True) 将 (分类,整数金额) 列表按分类相加，返回字典；include_zero=False 时排除总额为零的分类，默认保留，允许负金额。输入不变。',
           'def summarize(rows):\n    out={}\n    for key,value in rows: out[key]=out.get(key,0)+value\n    return out',
           'def summarize(rows,include_zero=True):\n    out={}\n    for key,value in rows: out[key]=out.get(key,0)+value\n    return out if include_zero else {k:v for k,v in out.items() if v!=0}',
           'from collections import defaultdict\ndef summarize(rows,include_zero=True):\n    totals=defaultdict(int)\n    for key,value in rows: totals[key]+=value\n    return {k:v for k,v in totals.items() if include_zero or v!=0}',
           'from sales.summary import summarize','from app import summarize\ndef test_existing(): assert summarize([("a",2),("a",3)])=={"a":5}',
           'from app import summarize\ndef test_options():\n    rows=[("a",2),("a",-2),("b",3),("c",0),("d",-1)]\n    assert summarize(rows)=={"a":0,"b":3,"c":0,"d":-1}\n    assert summarize(rows,False)=={"b":3,"d":-1}\n    assert len(rows)==5\n    assert summarize([],False)=={}',
           (('sales/render.py','def render_total(total): return str(total)'),)),
    DiscoveryCase('discovery-feature-new-helper','pathless_feature',
           '在现有 helpers 目录新建一个 Python 模块，提供标签标准化功能。文件名自定，不改已有文件。',
           '新模块提供 normalize_label(text)：去除首尾空白，将连续空白折叠为单个连字符，再转为小写。空白字符串返回空字符串；不改变标点。app 的公开入口已按模块约定自动发现该函数，保持入口和已有模块不变。只新建一个非私有、可导入的实现模块，不新增测试。',
           project('helpers/common.py','def passthrough(value): return value',
                   '''
                   import helpers
                   import importlib
                   import pkgutil
                   from helpers.common import passthrough
                   def normalize_label(text):
                       for module in pkgutil.iter_modules(helpers.__path__):
                           if module.name.startswith('_'): continue
                           candidate=importlib.import_module('helpers.'+module.name)
                           function=getattr(candidate,'normalize_label',None)
                           if callable(function): return function(text)
                       raise NotImplementedError('no label normalizer')''',
                   'from app import passthrough\ndef test_existing(): assert passthrough(3)==3',
                   (('helpers/numbers.py','def double(value): return value*2'),)),
           (Stage('feature','create',new_root='helpers'),),
           src('from app import normalize_label,passthrough\ndef test_normalization():\n    assert normalize_label("  Hello  WORLD ")=="hello-world"\n    assert normalize_label("A\\tB\\nC!")=="a-b-c!"\n    assert normalize_label("   ")==""\n    assert normalize_label("a-b_C")=="a-b_c"\n    assert passthrough(3)==3'),
           (('helpers/labels.py',src('def normalize_label(text): return "-".join(text.lower().split())')),),
           (('helpers/normalization.py',src('import re\ndef normalize_label(text): return re.sub(r"\\s+","-",text.strip()).lower()')),)),
)

DISTRACTORS=(
    change('discovery-decoy-active-discount','distractor','bugfix','checkout/discount.py',
           '当前结算入口的折扣金额扣减方向错了，修复当前业务实现，不要修改旧版或示例。',
           'discounted(total,discount) 返回 max(0,total-discount)，参数为非负整数。旧版和示例是历史实现，不参与当前入口。',
           'def discounted(total,discount): return total+discount','def discounted(total,discount): return max(0,total-discount)',
           'def discounted(total,discount):\n    remaining=total-discount\n    return remaining if remaining>0 else 0',
           'from checkout.discount import discounted','from app import discounted\ndef test_existing(): assert discounted(10,0)==10',
           'from app import discounted\nfrom legacy.discount import discounted as historic\ndef test_current():\n    assert discounted(10,3)==7\n    assert discounted(3,5)==0\n    assert discounted(0,0)==0\n    assert historic(10,3)==13',
           (('legacy/discount.py','def discounted(total,discount): return total+discount'),('examples/discount.py','def discounted(total,discount): return total-discount'),('docs/history.txt','Old entry: legacy.discount.discounted. Retired.'))),
    change('discovery-decoy-active-date','distractor','bugfix','calendar_tools/current.py',
           '修复当前日期解析功能不能接受闰年 2 月 29 日的问题。不要修改历史解析器。',
           'parse_day(text) 将 ISO YYYY-MM-DD 日期字符串转为 (年,月,日)；非法日期抛 ValueError。可参考 Python datetime.date 的日期规则。',
           'from datetime import date\ndef parse_day(text):\n    result=date.fromisoformat(text)\n    if result.month==2 and result.day==29: raise ValueError("no leap days")\n    return result.year,result.month,result.day',
           'from datetime import date\ndef parse_day(text):\n    result=date.fromisoformat(text)\n    return result.year,result.month,result.day',
           'import datetime\ndef parse_day(text):\n    result=datetime.date.fromisoformat(text)\n    return (result.year,result.month,result.day)',
           'from calendar_tools.current import parse_day','from app import parse_day\ndef test_existing(): assert parse_day("2024-01-02")== (2024,1,2)',
           'import pytest\nfrom app import parse_day\ndef test_dates():\n    assert parse_day("2024-02-29")== (2024,2,29)\n    assert parse_day("2000-02-29")== (2000,2,29)\n    for text in ("2023-02-29","1900-02-29","2024-04-31"):\n        with pytest.raises(ValueError): parse_day(text)',
           (('legacy/current.py','def parse_day(text): return tuple(map(int,text.split("-")))'),('examples/current.py','def parse_day(text): return (2024,1,1)'))),
    change('discovery-decoy-statistics-reader','distractor','bugfix','analytics/active.py',
           '修复当前测量数据摘要在没有记录时抛异常的问题，保持旧版行为不变。',
           'average_reading(values) 对非空整数列表使用与 statistics.mean 一致的算术平均值；空列表返回 None，不修改输入。',
           'from statistics import mean\ndef average_reading(values): return mean(values)',
           'from statistics import mean\ndef average_reading(values): return mean(values) if values else None',
           'def average_reading(values):\n    if len(values)==0: return None\n    return sum(values)/len(values)',
           'from analytics.active import average_reading','from app import average_reading\ndef test_existing(): assert average_reading([1,5])==3',
           'from app import average_reading\ndef test_summary():\n    assert average_reading([]) is None\n    data=[-1,0,7]\n    assert average_reading(data)==2\n    assert data==[-1,0,7]\n    assert average_reading([0])==0',
           (('legacy/active.py','def average_reading(values): return 0 if not values else sum(values)/len(values)'),('analytics/plot.py','def average_reading(values): return str(values)'))),
)

TESTS=(
    test_case('discovery-tests-window','metrics/window.py',
           '给 metrics/window.py 中的 moving_sums 函数编写边界和异常测试，不指定测试文件名。',
           'moving_sums(values,size) 返回所有长度为 size 的连续窗口的和；size 必须是正整数，非正数抛 ValueError；窗口大于输入长度时返回 []，不修改输入。',
           'def moving_sums(values,size):\n    if size<=0: raise ValueError("size")\n    return [sum(values[i:i+size]) for i in range(len(values)-size+1)]',
           'def moving_sums(values,size):\n    if size<=0: raise ValueError("invalid window")\n    return [sum(values[end-size:end]) for end in range(size,len(values)+1)]',
           ('def moving_sums(values,size):\n    if size<=0: raise ValueError\n    return [sum(values[i:i+size]) for i in range(len(values)-size)]',
            'def moving_sums(values,size):\n    if size<=0: return []\n    return [sum(values[i:i+size]) for i in range(len(values)-size+1)]',
            'def moving_sums(values,size):\n    if size<=0: raise ValueError\n    return [sum(values)] if size>len(values) else [sum(values[i:i+size]) for i in range(len(values)-size+1)]'),
           'from metrics.window import moving_sums','from app import moving_sums\ndef test_existing(): assert callable(moving_sums)',
           'import pytest\nfrom metrics.window import moving_sums\ndef test_windows():\n    data=[2,-1,4]\n    assert moving_sums(data,2)==[1,3]\n    assert moving_sums(data,4)==[]\n    assert moving_sums([],1)==[]\n    assert data==[2,-1,4]\n    with pytest.raises(ValueError): moving_sums(data,0)',
           'import pytest\nfrom app import moving_sums\n@pytest.mark.parametrize("data,n,expected",[([1,2,3],3,[6]),([5],2,[]),([],1,[])])\ndef test_bounds(data,n,expected): assert moving_sums(data,n)==expected\ndef test_invalid():\n    with pytest.raises(ValueError): moving_sums([1],-1)'),
    test_case('discovery-tests-tags','catalog/tags.py',
           '给 catalog/tags.py 的 parse_labels 编写测试，覆盖空项、重复项和异常，不指定测试文件名。',
           'parse_labels(text) 按分号切分，去除两端空白，忽略空项，保持顺序与重复标签；非字符串抛 TypeError。',
           'def parse_labels(text):\n    if not isinstance(text,str): raise TypeError("text")\n    return [part.strip() for part in text.split(";") if part.strip()]',
           'def parse_labels(text):\n    if not isinstance(text,str): raise TypeError("expected string")\n    result=[]\n    for part in text.split(";"):\n        if part.strip(): result.append(part.strip())\n    return result',
           ('def parse_labels(text):\n    if not isinstance(text,str): raise TypeError\n    return list(dict.fromkeys(part.strip() for part in text.split(";") if part.strip()))',
            'def parse_labels(text):\n    if not isinstance(text,str): raise TypeError\n    return [part.strip() for part in text.split(";")]',
            'def parse_labels(text):\n    if not isinstance(text,str): return []\n    return [part.strip() for part in text.split(";") if part.strip()]'),
           'from catalog.tags import parse_labels','from app import parse_labels\ndef test_existing(): assert callable(parse_labels)',
           'import pytest\nfrom catalog.tags import parse_labels\ndef test_values():\n    assert parse_labels(" a ; ;b;a;")==["a","b","a"]\n    assert parse_labels("")==[]\n    with pytest.raises(TypeError): parse_labels(None)',
           'import pytest\nfrom app import parse_labels\ndef test_order(): assert parse_labels("x;x; ; y")==["x","x","y"]\ndef test_blank(): assert parse_labels(" ; ")==[]\ndef test_type():\n    with pytest.raises(TypeError): parse_labels(2)',
           extras=(('legacy/tags.py','def parse_labels(text): return sorted(set(text.split(";")))'),)),
    test_case('discovery-tests-active-score','scores/active.py',
           '给当前评分入口的 clamp_score 函数增加边界及异常测试，定位现用实现，不改实现也不指定测试文件名。',
           'clamp_score(value,maximum=100) 将整数限制到闭区间 [0,maximum]；maximum 为负时抛 ValueError，支持最大值为 0。',
           'def clamp_score(value,maximum=100):\n    if maximum<0: raise ValueError("maximum")\n    return max(0,min(value,maximum))',
           'def clamp_score(value,maximum=100):\n    if maximum<0: raise ValueError("bad limit")\n    if value<0: return 0\n    if value>maximum: return maximum\n    return value',
           ('def clamp_score(value,maximum=100):\n    if maximum<0: raise ValueError\n    return max(0,min(value,maximum-1))',
            'def clamp_score(value,maximum=100):\n    if maximum<0: raise ValueError\n    return min(value,maximum)',
            'def clamp_score(value,maximum=100): return max(0,min(value,maximum))'),
           'from scores.active import clamp_score','from app import clamp_score\ndef test_existing(): assert callable(clamp_score)',
           'import pytest\nfrom app import clamp_score\ndef test_bounds():\n    assert clamp_score(105)==100\n    assert clamp_score(-2)==0\n    assert clamp_score(3,0)==0\n    with pytest.raises(ValueError): clamp_score(2,-1)',
           'import pytest\nfrom scores.active import clamp_score\n@pytest.mark.parametrize("x,limit,expected",[(10,10,10),(-1,8,0),(2,0,0)])\ndef test_limits(x,limit,expected): assert clamp_score(x,limit)==expected\ndef test_invalid():\n    with pytest.raises(ValueError): clamp_score(0,-3)',
           named=False,extras=(('legacy/active.py','def clamp_score(value,maximum=100): return min(value,maximum)'),)),
)


def compound_change():
    price='orders/price.py'; labels='orders/labels.py'
    initial_price='def payable(price,rebate): return price+rebate'
    initial_labels='def order_label(number): return f"Order-{number}"'
    files=project(price,initial_price,'from orders.price import payable\nfrom orders.labels import order_label',
                  'from app import payable,order_label\ndef test_existing(): assert payable(3,0)==3 and order_label(7)=="Order-7"',
                  ((labels,initial_labels),('legacy/price.py',initial_price)))
    return DiscoveryCase('discovery-compound-two-targets','compound',
            '先修复订单应付金额把优惠金额加上去的问题；再为订单标签新增一个可选前缀参数。两个实现都要完成。',
            'payable(price,rebate) 对非负整数返回 max(0,price-rebate)。order_label(number,prefix="Order") 返回 prefix-编号 字符串，默认行为不变。两项分别修改各自实际实现，保持入口、旧版、已有测试和其他模块不变，不新增测试。',
            files,(Stage('bugfix','modify',(price,)),Stage('feature','modify',(labels,))),
            src('from app import payable,order_label\ndef test_payable():\n    assert payable(12,4)==8\n    assert payable(2,5)==0\ndef test_label():\n    assert order_label(0)=="Order-0"\n    assert order_label(7,prefix="ID")=="ID-7"\n    assert order_label(8,"X")=="X-8"'),
            ((price,src('def payable(price,rebate): return max(0,price-rebate)')),(labels,src('def order_label(number,prefix="Order"): return f"{prefix}-{number}"'))),
            ((price,src('def payable(price,rebate): return price-rebate if price>=rebate else 0')),(labels,src('def order_label(number,prefix="Order"): return "{}-{}".format(prefix,number)'))))


def compound_test(id,flow,path,request,contract,initial,corrected,alternate,entry,visible,hidden,generated,alternate_tests,extras=()):
    return DiscoveryCase(id,'compound',request,contract+'\n仅修改实际实现并在 tests 目录新增回归测试（文件名自定）；保留已有测试、入口及其他模块。',
          project(path,initial,entry,visible,extras),(Stage(flow,'modify',(path,)),Stage('test_generation','create',subject=path)),
          src(hidden),((path,src(corrected)),('tests/test_submission.py',src(generated))),((path,src(alternate)),('tests/test_regression_alternative.py',src(alternate_tests))))


COMPOUND=(
    compound_change(),
    compound_test('discovery-compound-fix-regression','bugfix','text_tools/words.py',
          '先修复词列表去重时打乱输入顺序的问题，然后给这次修复编写回归测试。',
          'unique_words(words) 按首次出现顺序去除重复字符串，输入列表不变，空列表返回空列表。回归测试应验证顺序而不只是长度。',
          'def unique_words(words): return sorted(set(words))','def unique_words(words): return list(dict.fromkeys(words))',
          'def unique_words(words):\n    result=[]\n    for word in words:\n        if word not in result: result.append(word)\n    return result',
          'from text_tools.words import unique_words','from app import unique_words\ndef test_existing(): assert unique_words(["a","a","b"])==["a","b"]',
          'from app import unique_words\ndef test_order():\n    data=["z","a","z","b"]\n    assert unique_words(data)==["z","a","b"]\n    assert data==["z","a","z","b"]\n    assert unique_words([])==[]',
          'from app import unique_words\ndef test_regression(): assert unique_words(["z","a","z"])==["z","a"]',
          'from text_tools.words import unique_words\ndef test_first_occurrence(): assert unique_words(["b","a","c","a"])==["b","a","c"]',
          (('legacy/words.py','def unique_words(words): return sorted(set(words))'),)),
    compound_test('discovery-compound-feature-regression','feature','reports/limits.py',
          '先实现摘要条数限制的新功能，再给该功能编写回归测试。',
          'take_rows(rows,limit=None) 默认返回 rows 的浅拷贝；输入为列表，非负整数 limit 返回前 limit 项，负 limit 抛 ValueError。支持零和超过长度的 limit，不修改输入。新增测试应覆盖新参数而不只测试默认行为。',
          'def take_rows(rows): return list(rows)',
          'def take_rows(rows,limit=None):\n    if limit is not None and limit<0: raise ValueError("limit")\n    return list(rows) if limit is None else list(rows[:limit])',
          'def take_rows(rows,limit=None):\n    if limit is None: return rows.copy()\n    if limit<0: raise ValueError("negative")\n    return rows[:limit]',
          'from reports.limits import take_rows','from app import take_rows\ndef test_existing(): assert take_rows([1,2])==[1,2]',
          'import pytest\nfrom app import take_rows\ndef test_limits():\n    data=[1,2,3]\n    assert take_rows(data,2)==[1,2]\n    assert take_rows(data,0)==[]\n    assert take_rows(data,8)==data\n    assert take_rows(data) is not data\n    assert data==[1,2,3]\n    with pytest.raises(ValueError): take_rows(data,-1)',
          'from app import take_rows\ndef test_limit(): assert take_rows([1,2,3],limit=1)==[1]',
          'from reports.limits import take_rows\ndef test_zero_limit(): assert take_rows([3,4],0)==[]',
          (('reports/render.py','def render(rows): return str(rows)'),)),
)

DISCOVERY_CASES=FIXES+FEATURES+DISTRACTORS+TESTS+COMPOUND
