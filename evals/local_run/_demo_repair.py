"""把 _repair_tool_calls 的三个步骤逐个拆开跑，看每步改了什么。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from core.llm_client import _repair_json_string, _repair_tool_calls

BAR = "=" * 78


def show(t, o, note=""):
    print(f"\n  {t}")
    print(f"    {json.dumps(o, ensure_ascii=False)}")
    if note:
        print(f"    ↑ {note}")


print("#" * 78)
print("#  步骤 1：补全缺失的 function 嵌套")
print("#" * 78)
print("""
  协议要求的长相：
      {"id":..., "type":"function", "function":{"name":..., "arguments":"..."}}
                                       └──── 这一层叫 function 嵌套 ────┘

  模型可能省掉这一层，直接把 name/arguments 放顶层。
""")

before = {"id": "1", "name": "read", "arguments": {"path": "a.py"}}
show("修复前", before, "顶层直接有 name，没有 function 这层")
after = _repair_tool_calls([dict(before)])[0]
show("修复后", after, "补上了 function 嵌套")

print("\n  代码（第 116-124 行）：")
print("""      if "function" not in tc and "name" in tc:      # ← 两个条件
          tc = {"id": tc.get("id",""), "type": tc.get("type","function"),
                "function": {"name": tc.get("name",""),
                             "arguments": tc.get("arguments","{}")}}""")
print("""
  为什么条件是 `"function" not in tc AND "name" in tc` 两个：
    - 只看 "function" not in tc → 一个完全空/畸形的 item 也会被"补全"成
      一个 name 为空的假调用，反而制造出一次注定失败的工具调用
    - 加上 "name" in tc → 只有"信息确实在，只是放错层级"才补
  这是**保守修复**：宁可放过（留给后面报错），不要凭空造出不存在的调用。
""")

print("#" * 78)
print("#  步骤 2：arguments 标准化（三次判断）")
print("#" * 78)

cases = [
    ({"path": "a.py"},            "dict",   "模型直接给了对象"),
    ('{"path": "a.py"}',          "str",    "合法 JSON 字符串（正常）"),
    ('{"path": "a.py",}',         "str",    "字符串但尾逗号 → 需修复"),
    ("这不是JSON",                 "str",    "字符串但不是 JSON → 修复失败"),
    (12345,                       "int",    "既不是 dict 也不是 str"),
    (None,                        "None",   "None"),
    (["a", "b"],                  "list",   "列表"),
]

print(f"  {'输入':<28} {'类型':<6} {'→ 修复后 arguments':<34} 说明")
print("  " + "-" * 96)
for val, tname, desc in cases:
    tc = {"id": "x", "type": "function",
          "function": {"name": "read", "arguments": val}}
    out = _repair_tool_calls([tc])[0]["function"]["arguments"]
    ok = "✓"
    try:
        json.loads(out)
    except Exception:
        ok = "✗"
    print(f"  {str(val):<28} {tname:<6} {out!r:<34} {desc}  {ok}")

print("""
  代码（第 131-144 行）三段：
      ① isinstance(args, dict) → json.dumps(args)     dict 转成字符串
      ② not isinstance(args, str) → "{}"              其他类型（int/list/None）→ {}
      ③ json.loads 失败 → _repair_json_string(args)   字符串但非法 → 尝试修

  ★ 关键：修复后**一定是能 json.loads 的合法字符串**（看最后一列全是 ✓）。
    这才是这一步的真正目的 —— 不是"修好内容"，是**保证下游 json.loads
    不会炸**。内容对不对是工具该操心的事。
""")

print("#" * 78)
print("#  步骤 3：补 fallback id")
print("#" * 78)
print("""
  为什么 id 必须补：id 是 tool_call 的**身份标识**。
    - executor 用它把结果和调用配对（tool 消息要带 tool_call_id）
    - 我的副作用日志用它当 key 记账
    id 没了 → 恢复机制整个失效。
""")

id_cases = [
    ({"function": {"name": "ls", "arguments": "{}"}},           "完全没 id"),
    ({"id": "", "function": {"name": "ls", "arguments": "{}"}}, "id 是空字符串"),
    ({"id": "   ", "function": {"name": "ls", "arguments": "{}"}}, "id 只有空格"),
    ({"id": "call_real_1", "function": {"name": "ls", "arguments": "{}"}}, "有真 id"),
]

for tc, desc in id_cases:
    out = _repair_tool_calls([dict(tc)])[0]
    print(f"  {desc:<16} → id = {out['id']!r}")

print("""
  代码（第 147-148 行）：
      if not tc.get("id") or not str(tc.get("id","")).strip():
          tc["id"] = f"call_fallback_{i}"

  为什么用 `not str(...).strip()` 而不是只判断 `not id`：
      空字符串 "" 和纯空格 "   " 都是 falsy-adjacent 但 `not ""` 为 True
      而 `not "   "` 为 False —— 空格字符串会漏过去，变成一个"看起来有
      id 但实际无效"的状态，下游配对时静默失败。strip() 是为了堵这个。

  ⚠️ 用 i（下标）而不是 uuid：
      见下面的取舍讨论。
""")

print("#" * 78)
print("#  整体：一个真实的多重畸形例子")
print("#" * 78)

messy = [
    {"name": "read", "arguments": {"path": "a.py"}},                     # 缺嵌套+dict
    {"id": "", "function": {"name": "write", "arguments": '{"p":1,}'}},  # 空id+尾逗号
    {"id": "  ", "type": "function",
     "function": {"name": "bash", "arguments": "坏掉的"}},                # 空格id+非法
]

print("\n  修复前：")
print(json.dumps(messy, ensure_ascii=False, indent=4))

fixed = _repair_tool_calls([dict(x) for x in messy])

print("\n  修复后：")
print(json.dumps(fixed, ensure_ascii=False, indent=4))

print("\n  逐项验证（下游能不能直接用）：")
for tc in fixed:
    args = tc["function"]["arguments"]
    try:
        parsed = json.loads(args)
        status = f"json.loads OK → {parsed}"
    except Exception as e:
        status = f"✗ {e}"
    print(f"    id={tc['id']:<20} name={tc['function']['name']:<6} {status}")

print(f"\n{BAR}")
