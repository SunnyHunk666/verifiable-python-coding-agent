"""Disjoint transfer tasks authored after the P1 implementation was frozen.

Only public request, specification and initial files are exposed to the worker.
Hidden tests, alternatives, stage labels and mutation controls stay controller-side.
"""
from .discovery_cases import DiscoveryCase, Stage, change, test_case, compound_test, project, src

FIXES=(
    change('transfer-fix-duration','pathless_fix','bugfix','media/timing.py',
        '修复剪辑总时长转换为秒时小时部分计算错误的问题。',
        'duration_seconds(hours, minutes, seconds) 返回 hours*3600+minutes*60+seconds，三个参数均为非负整数。',
        'def duration_seconds(hours,minutes,seconds): return hours*60+minutes*60+seconds',
        'def duration_seconds(hours,minutes,seconds): return hours*3600+minutes*60+seconds',
        'def duration_seconds(hours,minutes,seconds): return (hours*60+minutes)*60+seconds',
        'from media.timing import duration_seconds',
        'from app import duration_seconds\ndef test_existing(): assert duration_seconds(0,2,3)==123',
        'from app import duration_seconds\ndef test_hours():\n    assert duration_seconds(1,2,3)==3723\n    assert duration_seconds(3,0,0)==10800\n    assert duration_seconds(0,0,0)==0',
        (('media/display.py','def stamp(x): return str(x)'),)),
    change('transfer-fix-interval','pathless_fix','bugfix','schedule/overlap.py',
        '修复预订区间只在端点相接时被判为重叠的问题。',
        'overlaps(a,b,c,d) 检查半开区间 [a,b) 和 [c,d) 是否有正长度交集，参数整数，a<=b、c<=d，空区间不重叠。',
        'def overlaps(a,b,c,d): return max(a,c)<=min(b,d)',
        'def overlaps(a,b,c,d): return max(a,c)<min(b,d)',
        'def overlaps(a,b,c,d): return a<b and c<d and a<d and c<b',
        'from schedule.overlap import overlaps','from app import overlaps\ndef test_existing(): assert overlaps(0,4,2,5) and not overlaps(0,1,3,4)',
        'from app import overlaps\ndef test_edges():\n    assert not overlaps(0,2,2,5)\n    assert not overlaps(2,2,0,5)\n    assert overlaps(-3,0,-1,1)\n    assert overlaps(0,7,2,4)',
        (('schedule/render.py','def display(a,b): return f"{a}-{b}"'),)),
    change('transfer-fix-version','pathless_fix','bugfix','release/sorting.py',
        '修复版本列表把 1.10 错误排在 1.2 前面的问题。',
        'sort_versions(items) 返回新列表，以点分隔的非负十进制整数组成的版本字符串按整数元组字典序稳定排序，不改变输入。',
        'def sort_versions(items): return sorted(items)',
        'def sort_versions(items): return sorted(items,key=lambda s:tuple(map(int,s.split("."))))',
        'def sort_versions(items):\n    def key(s): return tuple(int(part) for part in s.split("."))\n    return sorted(items,key=key)',
        'from release.sorting import sort_versions','from app import sort_versions\ndef test_existing(): assert sort_versions(["2.1","1.0"])==["1.0","2.1"]',
        'from app import sort_versions\ndef test_numerical():\n    data=["1.10","1.2","2.0","1.02","1.2.1","1"]\n    assert sort_versions(data)==["1","1.2","1.02","1.2.1","1.10","2.0"]\n    assert data[0]=="1.10"\n    assert sort_versions([])==[]',
        (('release/formatting.py','def format_version(v): return "v"+v'),)),
    change('transfer-fix-default-copy','pathless_fix','bugfix','profile/attributes.py',
        '修复合并用户设置时意外修改默认设置字典的问题。',
        'merge_settings(defaults, overrides) 返回新的浅合并字典，后者同名键覆盖前者，两个输入字典保持不变。',
        'def merge_settings(defaults,overrides):\n    defaults.update(overrides)\n    return defaults',
        'def merge_settings(defaults,overrides): return {**defaults,**overrides}',
        'def merge_settings(defaults,overrides):\n    result=defaults.copy()\n    result.update(overrides)\n    return result',
        'from profile.attributes import merge_settings','from app import merge_settings\ndef test_existing(): assert merge_settings({"a":1},{"b":2})=={"a":1,"b":2}',
        'from app import merge_settings\ndef test_no_mutation():\n    defaults={"x":1,"y":0}; overrides={"x":2,"z":3}\n    result=merge_settings(defaults,overrides)\n    assert result=={"x":2,"y":0,"z":3}\n    assert defaults=={"x":1,"y":0} and overrides=={"x":2,"z":3}\n    assert merge_settings(defaults,{}) is not defaults',
        (('profile/display.py','def label(x): return str(x)'),)),
)

FEATURES=(
    change('transfer-feature-pad','pathless_feature','feature','strings/padding.py',
        '给当前编号显示功能增加可选宽度参数，默认行为不变。',
        'format_id(number,width=4) 将非负整数转换成至少 width 位的十进制字符串，左侧补零，不截断，width 为非负整数。',
        'def format_id(number): return str(number).zfill(4)',
        'def format_id(number,width=4): return str(number).zfill(width)',
        'def format_id(number,width=4):\n    value=str(number)\n    return "0"*max(0,width-len(value))+value',
        'from strings.padding import format_id','from app import format_id\ndef test_existing(): assert format_id(7)=="0007"',
        'from app import format_id\ndef test_width():\n    assert format_id(7,2)=="07"\n    assert format_id(123,2)=="123"\n    assert format_id(0,0)=="0"\n    assert format_id(1)=="0001"',
        (('strings/display.py','def label(x): return f"ID {x}"'),)),
    change('transfer-feature-chunks','pathless_feature','feature','batching/partition.py',
        '给当前分批功能增加是否保留最后不完整批次的选项。',
        'chunk_items(items,size,drop_tail=False) 将列表按正整数 size 分成新列表的列表，默认保留尾部，drop_tail=True 丢弃不足 size 的最后一批；非正 size 抛 ValueError；输入不变。',
        'def chunk_items(items,size):\n    if size<=0: raise ValueError("size")\n    return [items[i:i+size] for i in range(0,len(items),size)]',
        'def chunk_items(items,size,drop_tail=False):\n    if size<=0: raise ValueError("size")\n    return [items[i:i+size] for i in range(0,len(items),size) if not drop_tail or i+size<=len(items)]',
        'def chunk_items(items,size,drop_tail=False):\n    if size<=0: raise ValueError("invalid size")\n    out=[]\n    for i in range(0,len(items),size):\n        part=items[i:i+size]\n        if not drop_tail or len(part)==size: out.append(part)\n    return out',
        'from batching.partition import chunk_items','from app import chunk_items\ndef test_existing(): assert chunk_items([1,2,3],2)==[[1,2],[3]]',
        'import pytest\nfrom app import chunk_items\ndef test_tail():\n    data=[0,1,2,3,4]\n    assert chunk_items(data,2,True)==[[0,1],[2,3]]\n    assert chunk_items(data,2)==[[0,1],[2,3],[4]]\n    assert chunk_items([1,2],2,True)==[[1,2]]\n    assert chunk_items([],3,True)==[] and data==list(range(5))\n    with pytest.raises(ValueError): chunk_items(data,0,True)',
        (('batching/format.py','def describe(items): return len(items)'),)),
    change('transfer-feature-histogram','pathless_feature','feature','telemetry_codes/counts.py',
        '给状态码统计功能增加最小出现次数筛选，默认不改变已有结果。',
        'code_counts(codes,min_count=1) 返回整数状态码到频数的字典，只保留频数至少 min_count 的项，min_count 是正整数，输入列表保持不变，空输入返回空字典。',
        'def code_counts(codes):\n    out={}\n    for code in codes: out[code]=out.get(code,0)+1\n    return out',
        'def code_counts(codes,min_count=1):\n    out={}\n    for code in codes: out[code]=out.get(code,0)+1\n    return {k:v for k,v in out.items() if v>=min_count}',
        'from collections import Counter\ndef code_counts(codes,min_count=1): return dict((k,v) for k,v in Counter(codes).items() if v>=min_count)',
        'from telemetry_codes.counts import code_counts','from app import code_counts\ndef test_existing(): assert code_counts([200,200,404])=={200:2,404:1}',
        'from app import code_counts\ndef test_filters():\n    data=[200,201,200,500,500,500]\n    assert code_counts(data,2)=={200:2,500:3}\n    assert code_counts(data,3)=={500:3}\n    assert code_counts(data,4)=={}\n    assert code_counts([],2)=={}\n    assert code_counts(data)=={200:2,201:1,500:3}\n    assert len(data)==6',
        (('telemetry_codes/labels.py','def title(code): return str(code)'),)),
)


def plugin_case():
    """One module exposes two members; name free, location & cardinality fixed."""
    root='converters'
    files=project(root+'/common.py','def passthrough(value): return value', '''
        import importlib
        import pkgutil
        import converters
        from converters.common import passthrough
        def _call(name,*args):
            for info in pkgutil.iter_modules(converters.__path__):
                if info.name.startswith('_'): continue
                fn=getattr(importlib.import_module('converters.'+info.name),name,None)
                if callable(fn): return fn(*args)
            return None
        def minutes_to_seconds(minutes): return _call('minutes_to_seconds',minutes)
        def seconds_to_minutes(seconds): return _call('seconds_to_minutes',seconds)
    ''','from app import passthrough\ndef test_existing(): assert passthrough(5)==5',(('converters/text.py','def to_text(x): return str(x)'),))
    return DiscoveryCase('transfer-feature-converter-module','pathless_feature',
        '在现有 converters 目录新建一个 Python 模块，模块内提供分钟和秒的双向转换函数，模块文件名自定。',
        '新模块提供 minutes_to_seconds(minutes)，返回 minutes*60；同一模块提供 seconds_to_minutes(seconds)，返回 seconds/60。参数是非负整数。公开入口已经自动发现新模块，只新建一个非私有可导入的实现模块，不修改任何现有文件，不新增测试。',
        files,(Stage('feature','create',new_root=root),),src('''
        from app import minutes_to_seconds, seconds_to_minutes, passthrough
        def test_conversion():
            assert minutes_to_seconds(3)==180
            assert minutes_to_seconds(0)==0
            assert seconds_to_minutes(90)==1.5
            assert seconds_to_minutes(0)==0
            assert seconds_to_minutes(1)==1/60
            assert passthrough(5)==5
        '''),((root+'/units.py',src('def minutes_to_seconds(minutes): return minutes*60\ndef seconds_to_minutes(seconds): return seconds/60')),),
        ((root+'/duration.py',src('def minutes_to_seconds(minutes): return 60*minutes\ndef seconds_to_minutes(seconds):\n    whole,rest=divmod(seconds,60)\n    return whole+rest/60')),))

FEATURES=(*FEATURES,plugin_case())

DISTRACTORS=(
    change('transfer-decoy-csv','distractor','bugfix','ingest/csv_reader.py',
        '修复当前导入入口解析带引号的 CSV 字段时把字段内逗号拆开的错误，不改历史脚本。',
        'parse_record(line) 解析一行标准逗号分隔 CSV，允许双引号字段、字段内逗号和双引号转义，保留空字段；输入非空字符串。',
        'def parse_record(line): return line.split(",")',
        'import csv\ndef parse_record(line): return next(csv.reader([line]))',
        'from csv import reader\nfrom io import StringIO\ndef parse_record(line): return next(reader(StringIO(line)))',
        'from ingest.facade import parse_record','from app import parse_record\ndef test_existing(): assert parse_record("a,b")==["a","b"]',
        'from app import parse_record\ndef test_quoted():\n    assert parse_record(\'"a,b",c,\')==["a,b","c",""]\n    assert parse_record(\'"a""b",x\')==[\'a"b\',"x"]\n    assert parse_record("a,,b")==["a","","b"]',
        (('ingest/facade.py','from ingest.csv_reader import parse_record'),('legacy/csv_reader.py','def parse_record(line): return line.split(",")'),('examples/csv_reader.py','def parse_record(line): return [line]'))),
    change('transfer-decoy-price-class','distractor','bugfix','catalog/current.py',
        '修复当前商品报价 PriceCalculator.total 的小计没有乘购买数量的问题，不修改历史报价类。',
        'PriceCalculator.total(self,unit,quantity) 返回 unit*quantity，两个参数均为非负整数。',
        'class PriceCalculator:\n    def total(self,unit,quantity): return unit+quantity',
        'class PriceCalculator:\n    def total(self,unit,quantity): return unit*quantity',
        'class PriceCalculator:\n    def total(self,unit,quantity):\n        return sum(unit for _ in range(quantity))',
        'from catalog.facade import PriceCalculator','from app import PriceCalculator\ndef test_existing(): assert PriceCalculator().total(2,2)==4',
        'from app import PriceCalculator\nfrom legacy.current import PriceCalculator as Old\ndef test_totals():\n    calc=PriceCalculator()\n    assert calc.total(7,3)==21\n    assert calc.total(4,0)==0\n    assert calc.total(0,5)==0\n    assert Old().total(7,3)==10',
        (('catalog/facade.py','from catalog.current import PriceCalculator'),('legacy/current.py','class PriceCalculator:\n    def total(self,unit,quantity): return unit+quantity'),('examples/catalog.py','class PriceCalculator:\n    def total(self,unit,quantity): return unit*quantity'))),
    change('transfer-decoy-unicode','distractor','bugfix','contacts/live.py',
        '修复现用通讯录搜索忽略大小写时无法查到 Straße 和 STRASSE 同名的问题，旧版搜索保留。',
        'matches_name(name,query) 对字符串去首尾空白后用 Unicode casefold 做相等比较，不要求子串匹配。',
        'def matches_name(name,query): return name.strip().lower()==query.strip().lower()',
        'def matches_name(name,query): return name.strip().casefold()==query.strip().casefold()',
        'def matches_name(name,query):\n    a,b=(s.strip().casefold() for s in (name,query))\n    return a==b',
        'from contacts.live import matches_name','from app import matches_name\ndef test_existing(): assert matches_name(" Alice ","ALICE")',
        'from app import matches_name\nfrom legacy.live import matches_name as old\ndef test_casefold():\n    assert matches_name(" Straße ","STRASSE")\n    assert not matches_name("Alice","Ali")\n    assert matches_name("","  ")\n    assert not old("Straße","STRASSE")',
        (('legacy/live.py','def matches_name(name,query): return name.strip().lower()==query.strip().lower()'),('examples/match.py','def matches_name(name,query): return query in name'))),
    change('transfer-decoy-alias','distractor','bugfix','warehouse/current.py',
        '修复当前公开入口 available_units 在预留量超过库存时返回负数的问题，不改旧入口和演示。',
        'available_units(stock,held) 返回 max(0,stock-held)，非负整数输入。当前入口经中间 facade 转发，历史实现不应更改。',
        'def available_units(stock,held): return stock-held',
        'def available_units(stock,held): return max(0,stock-held)',
        'def available_units(stock,held):\n    if held>=stock: return 0\n    return stock-held',
        'from warehouse.facade import current_available as available_units','from app import available_units\ndef test_existing(): assert available_units(10,3)==7',
        'from app import available_units\nfrom legacy.current import available_units as old\ndef test_bounds():\n    assert available_units(3,9)==0\n    assert available_units(5,5)==0\n    assert available_units(5,0)==5\n    assert old(3,9)==-6',
        (('warehouse/facade.py','from warehouse.current import available_units as current_available'),('legacy/current.py','def available_units(stock,held): return stock-held'),('examples/warehouse.py','def available_units(stock,held): return 0'))),
)

TESTS=(
    test_case('transfer-tests-percentile','metrics/nearest.py',
        '给 metrics/nearest.py 中的 nearest_rank 函数编写测试，覆盖边界和异常，不指定测试文件名。',
        'nearest_rank(values,p) 对非空整数列表排序后返回 ceil(len(values)*p/100) 名的值，p 在 1..100（整数），空列表或越界 p 抛 ValueError，输入不变。',
        'import math\ndef nearest_rank(values,p):\n    if not values or not 1<=p<=100: raise ValueError("rank")\n    return sorted(values)[math.ceil(len(values)*p/100)-1]',
        'def nearest_rank(values,p):\n    if not values or p<1 or p>100: raise ValueError("rank")\n    return sorted(values)[(len(values)*p+99)//100-1]',
        ('def nearest_rank(values,p):\n    if not values or not 1<=p<=100: raise ValueError\n    return sorted(values)[max(0,len(values)*p//100-1)]',
         'def nearest_rank(values,p):\n    if not values or not 1<=p<=100: return None\n    return sorted(values)[(len(values)*p+99)//100-1]',
         'def nearest_rank(values,p):\n    if not values or not 1<=p<=100: raise ValueError\n    return values[(len(values)*p+99)//100-1]'),
        'from metrics.nearest import nearest_rank','from app import nearest_rank\ndef test_existing(): assert callable(nearest_rank)',
        'import pytest\nfrom app import nearest_rank\ndef test_rank():\n    data=[9,1,5]\n    assert nearest_rank(data,50)==5\n    assert nearest_rank(data,1)==1\n    assert nearest_rank(data,100)==9\n    assert data==[9,1,5]\n    with pytest.raises(ValueError): nearest_rank([],50)\n    with pytest.raises(ValueError): nearest_rank(data,0)',
        'import pytest\nfrom metrics.nearest import nearest_rank\ndef test_roundup(): assert nearest_rank([4,1,2,3],26)==2\ndef test_order(): assert nearest_rank([7,1],1)==1\ndef test_invalid():\n    with pytest.raises(ValueError): nearest_rank([2],101)'),
    test_case('transfer-tests-slug','paths/slug.py',
        '给 paths/slug.py 的 slugify 编写边界和异常测试，测试文件名自定。',
        'slugify(text) 要求字符串，将 ASCII A-Z 转小写（非 ASCII 字符视为分隔符），保留 ASCII 字母数字；其余连续字符替换成单个连字符并去掉首尾连字符，非字符串抛 TypeError。',
        'import re\ndef slugify(text):\n    if not isinstance(text,str): raise TypeError("text")\n    return re.sub(r"[^A-Za-z0-9]+","-",text).strip("-").lower()',
        'def slugify(text):\n    if not isinstance(text,str): raise TypeError("text")\n    return "-".join("".join(c.lower() if c.isascii() and c.isalnum() else " " for c in text).split())',
        ('import re\ndef slugify(text):\n    if not isinstance(text,str): raise TypeError\n    return re.sub(r"[^A-Za-z0-9]+","-",text).lower()',
         'import re\ndef slugify(text):\n    if not isinstance(text,str): raise TypeError\n    return re.sub(r"[^A-Za-z0-9]","-",text).strip("-").lower()',
         'import re\ndef slugify(text): return re.sub(r"[^A-Za-z0-9]+","-",str(text)).strip("-").lower()'),
        'from paths.slug import slugify','from app import slugify\ndef test_existing(): assert callable(slugify)',
        'import pytest\nfrom app import slugify\ndef test_slug():\n    assert slugify("  A__B!!2 ")=="a-b-2"\n    assert slugify("é")==""\n    assert slugify("AéB")=="a-b"\n    with pytest.raises(TypeError): slugify(1)',
        'import pytest\nfrom paths.slug import slugify\ndef test_split(): assert slugify("..Q###Z..")=="q-z"\ndef test_type():\n    with pytest.raises(TypeError): slugify(None)'),
    test_case('transfer-tests-active-bounds','ranges/active.py',
        '给当前公开入口 snap_range 编写测试，先定位现用实现，不修改实现，也不指定测试文件。',
        'snap_range(start,end,step) 返回 range(start,end,step) 的列表，start/end/step 为整数，支持正负 step 和空区间，step 为零抛 ValueError。',
        'def snap_range(start,end,step): return list(range(start,end,step))',
        'def snap_range(start,end,step):\n    if step==0: raise ValueError("zero")\n    result=[]\n    while start<end if step>0 else start>end:\n        result.append(start); start+=step\n    return result',
        ('def snap_range(start,end,step): return list(range(start,end+(1 if step>0 else -1),step))',
         'def snap_range(start,end,step):\n    if step==0: raise ValueError\n    return list(range(start,end,abs(step)))',
         'def snap_range(start,end,step): return list(range(start,end,step)) if step else []'),
        'from ranges.facade import snap_range','from app import snap_range\ndef test_existing(): assert callable(snap_range)',
        'import pytest\nfrom app import snap_range\ndef test_range():\n    assert snap_range(0,4,2)==[0,2]\n    assert snap_range(5,1,-2)==[5,3]\n    assert snap_range(1,1,1)==[]\n    with pytest.raises(ValueError): snap_range(0,4,0)',
        'import pytest\nfrom ranges.active import snap_range\ndef test_desc(): assert snap_range(4,0,-1)==[4,3,2,1]\ndef test_zero():\n    with pytest.raises(ValueError): snap_range(1,2,0)',
        named=False,extras=(('ranges/facade.py','from ranges.active import snap_range'),('legacy/active.py','def snap_range(start,end,step): return []'))),
    test_case('transfer-tests-active-temperature','weather_math/current.py',
        '给当前入口的 heat_index 温度分级函数编写边界及异常测试，定位真实实现，不指定测试文件名。',
        'heat_index(celsius) 输入整数且不低于 -273，否则 ValueError；低于 0 返回 cold，0 到 29 返回 mild，至少 30 返回 hot。',
        'def heat_index(celsius):\n    if celsius < -273: raise ValueError("temperature")\n    if celsius<0: return "cold"\n    return "mild" if celsius<30 else "hot"',
        'def heat_index(celsius):\n    if celsius<-273: raise ValueError("invalid")\n    if celsius>=30: return "hot"\n    if celsius>=0: return "mild"\n    return "cold"',
        ('def heat_index(celsius):\n    if celsius<-273: raise ValueError\n    if celsius<=0: return "cold"\n    return "mild" if celsius<30 else "hot"',
         'def heat_index(celsius):\n    if celsius<-273: raise ValueError\n    if celsius<0: return "cold"\n    return "mild" if celsius<=30 else "hot"',
         'def heat_index(celsius):\n    if celsius<0: return "cold"\n    return "mild" if celsius<30 else "hot"'),
        'from weather_math.current import heat_index','from app import heat_index\ndef test_existing(): assert callable(heat_index)',
        'import pytest\nfrom app import heat_index\ndef test_boundary():\n    assert heat_index(-273)=="cold"\n    assert heat_index(0)=="mild"\n    assert heat_index(29)=="mild"\n    assert heat_index(30)=="hot"\n    with pytest.raises(ValueError): heat_index(-274)',
        'import pytest\nfrom weather_math.current import heat_index\n@pytest.mark.parametrize("temp,expected",[(0,"mild"),(30,"hot"),(-1,"cold")])\ndef test_temp(temp,expected): assert heat_index(temp)==expected\ndef test_invalid():\n    with pytest.raises(ValueError): heat_index(-300)',
        named=False,extras=(('legacy/current.py','def heat_index(celsius): return "mild"'),)),
)

COMPOUND=(
    compound_test('transfer-compound-fix-median','bugfix','analysis_tools/median.py',
        '先修复当前中位数函数在偶数个元素时只取右中间值的问题，然后为该修复新增回归测试。',
        'middle_value(values) 输入非空整数列表，奇数取排序后的中值，偶数取两个中间元素算术平均数，不修改输入。回归测试覆盖偶数长度。',
        'def middle_value(values):\n    rows=sorted(values)\n    return rows[len(rows)//2]',
        'def middle_value(values):\n    rows=sorted(values); n=len(rows)\n    return rows[n//2] if n%2 else (rows[n//2-1]+rows[n//2])/2',
        'from statistics import median\ndef middle_value(values): return median(values)',
        'from analysis_tools.median import middle_value','from app import middle_value\ndef test_existing(): assert middle_value([3,1,2])==2',
        'from app import middle_value\ndef test_median():\n    values=[9,1,5,3]\n    assert middle_value(values)==4\n    assert middle_value([1,2])==1.5\n    assert middle_value([4])==4\n    assert values==[9,1,5,3]',
        'from app import middle_value\ndef test_even_count(): assert middle_value([1,4])==2.5',
        'from analysis_tools.median import middle_value\ndef test_even(): assert middle_value([10,2,4,8])==6',
        (('legacy/median.py','def middle_value(values): return sorted(values)[len(values)//2]'),)),
    compound_test('transfer-compound-feature-repeat','feature','text_processing/repeat.py',
        '先给当前重复文本功能增加可选分隔符，再给这次新功能编写回归测试。',
        'repeat_text(text,count,separator="") 将字符串重复 count 次，使用 separator 连接，count 为非负整数，0 返回空字符串；默认结果不变。回归测试使用新参数。',
        'def repeat_text(text,count): return text*count',
        'def repeat_text(text,count,separator=""): return separator.join([text]*count)',
        'def repeat_text(text,count,separator=""): return separator.join(text for _ in range(count))',
        'from text_processing.repeat import repeat_text','from app import repeat_text\ndef test_existing(): assert repeat_text("x",3)=="xxx"',
        'from app import repeat_text\ndef test_separator():\n    assert repeat_text("x",3,"-")=="x-x-x"\n    assert repeat_text("x",0,"-")==""\n    assert repeat_text("x",1,"-")=="x"\n    assert repeat_text("x",3)=="xxx"',
        'from app import repeat_text\ndef test_new_separator(): assert repeat_text("a",2,":")=="a:a"',
        'from text_processing.repeat import repeat_text\ndef test_separator(): assert repeat_text("xy",3,separator="/")=="xy/xy/xy"',
        (('text_processing/display.py','def show(x): return str(x)'),)),
)


def distinct_changes():
    p='deliveries/weight.py';q='deliveries/badges.py'
    weight='def total_weight(weights): return len(weights)';badge='def shipment_badge(number): return f"Shipment:{number}"'
    files=project(p,weight,'from deliveries.weight import total_weight\nfrom deliveries.badges import shipment_badge',
        'from app import total_weight,shipment_badge\ndef test_existing(): assert total_weight([1,1])==2 and shipment_badge(3)=="Shipment:3"',
        ((q,badge),('legacy/weight.py',weight),('deliveries/shared.py','def identity(x): return x')))
    return DiscoveryCase('transfer-compound-separate-targets','compound',
        '先修复当前包裹总重量计算错误，再给运单标记增加可选分类参数；两项功能分别修改各自的实现。',
        'total_weight(weights) 返回非负整数列表的元素和，空列表返回 0；shipment_badge(number,category="Shipment") 返回 category:编号，默认不变。仅修改两项实际实现各自的模块，保留入口、历史实现、已有测试和其他模块，不新增测试。',
        files,(Stage('bugfix','modify',(p,)),Stage('feature','modify',(q,))),src('''
        from app import total_weight,shipment_badge
        def test_both():
            assert total_weight([2,3,4])==9
            assert total_weight([])==0
            assert shipment_badge(7)=="Shipment:7"
            assert shipment_badge(7,"Express")=="Express:7"
        '''),((p,src('def total_weight(weights): return sum(weights)')),(q,src('def shipment_badge(number,category="Shipment"): return f"{category}:{number}"'))),
        ((p,src('def total_weight(weights):\n    total=0\n    for value in weights: total+=value\n    return total')),(q,src('def shipment_badge(number,category="Shipment"): return category+":"+str(number)'))))


def distinct_modules():
    roots=('encoding_rules','display_rules');p,q=roots
    files=project(p+'/common.py','def identity(x): return x', '''
        import pkgutil
        import importlib
        import encoding_rules
        import display_rules
        from encoding_rules.common import identity
        def _call(package,name,value):
            for mod in pkgutil.iter_modules(package.__path__):
                if mod.name.startswith('_'): continue
                fn=getattr(importlib.import_module(package.__name__+'.'+mod.name),name,None)
                if callable(fn): return fn(value)
            return None
        def encode_number(number): return _call(encoding_rules,'encode_number',number)
        def display_number(number): return _call(display_rules,'display_number',number)
        ''','from app import identity\ndef test_existing(): assert identity(1)==1', ((q+'/common.py','def identity(x): return x'),))
    return DiscoveryCase('transfer-compound-two-new-modules','compound',
        '先在现有 encoding_rules 目录新建一个 Python 模块提供 encode_number，再在现有 display_rules 目录新建一个 Python 模块提供 display_number，两者文件名自定。',
        'encode_number(number) 返回非负整数 number 的二进制字符串，不含 0b；display_number(number) 返回十进制整数的千位逗号格式。公开入口已自动发现模块，只在上述两个目录各新建一个非私有实现模块，保留已有文件，不新增测试。',
        files,(Stage('feature','create',new_root=p),Stage('feature','create',new_root=q)),src('''
        from app import encode_number,display_number,identity
        def test_plugins():
            assert encode_number(0)=="0"
            assert encode_number(13)=="1101"
            assert display_number(1234567)=="1,234,567"
            assert display_number(3)=="3"
            assert identity(1)==1
        '''),((p+'/binary.py',src('def encode_number(number): return format(number,"b")')),(q+'/decimal.py',src('def display_number(number): return format(number,",")'))),
        ((p+'/bits.py',src('def encode_number(number): return bin(number)[2:]')),(q+'/formatted.py',src('def display_number(number): return f"{number:,}"'))))

COMPOUND=(*COMPOUND,distinct_changes(),distinct_modules())
HOLDOUT_CASES=FIXES+FEATURES+DISTRACTORS+TESTS+COMPOUND
