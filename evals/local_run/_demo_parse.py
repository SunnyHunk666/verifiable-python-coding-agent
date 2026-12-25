"""把「模型返回 → 工具执行」这条链路的每一步中间值打出来。

不涉及真实 API：直接构造 API 会返回的那种结构，然后逐层走。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from tools.executor import ToolCall, ToolExecutor, _safe_json_loads

BAR = "=" * 78


def show(title, obj, note=""):
    print(f"\n{BAR}\n  {title}\n{BAR}")
    if isinstance(obj, str):
        print(f"  类型: str")
        print(f"  值:   {obj!r}")
    else:
        print(f"  类型: {type(obj).__name__}")
        print(f"  值:   {json.dumps(obj, ensure_ascii=False)}")
    if note:
        print(f"  ↑ {note}")


# =====================================================================
# 场景 1：模型完全守规矩（正常情况）
# =====================================================================
print("\n" + "#" * 78)
print("#  场景 1：模型按协议返回（正常）")
print("#" * 78)

api_response = {
    "role": "assistant",
    "content": "我来读一下这个文件",
    "tool_calls": [
        {
            "id": "call_abc123",
            "type": "function",
            "function": {
                "name": "read",
                "arguments": '{"path": "utils.py"}',   # ← 协议要求：JSON 字符串
            },
        }
    ],
}

show("① API 返回的 assistant message", api_response,
     "只有 arguments 是字符串，其余都是结构")

item = api_response["tool_calls"][0]
show("② 取出一个 tool_call item", item)

args_raw = item["function"]["arguments"]
show("③ arguments 的原始值", args_raw,
     "这是协议规定的『字符串形式的 JSON』")

args_dict = _safe_json_loads(args_raw)
show("④ json.loads 之后", args_dict, "★ 字符串 → 字典，就是这一步")

tc = ToolCall.from_openai_item(item)
show("⑤ ToolCall 对象", {
    "id": tc.id, "name": tc.name, "arguments": tc.arguments,
    "arguments_type": type(tc.arguments).__name__,
})

print(f"\n  ⑥ 最终怎么用：tool.execute(**tool_call.arguments)")
print(f"     展开成: read_file(path='utils.py')")

# =====================================================================
# 场景 2：arguments 是畸形 JSON → 降级成 {}
# =====================================================================
print("\n\n" + "#" * 78)
print("#  场景 2：arguments 不是合法 JSON（模型手抖）")
print("#" * 78)

for bad in ['{"path": "utils.py"',        # 少了闭合括号
            "not json at all",             # 根本不是 JSON
            '{"path": "a.py",}',           # 尾逗号
            "{'path': 'a.py'}",            # 单引号
            "",                            # 空字符串
            ]:
    got = _safe_json_loads(bad)
    print(f"  {bad!r:32} → {got!r}")

print("\n  ↑ 注意：全部返回 {}，没有一个抛异常")
print("    这就是『不炸整轮』—— 变成空参数，工具自己报缺参数错，")
print("    agent 拿到错误消息还能重试。")

# =====================================================================
# 场景 3：结构畸形 → _repair_tool_calls 拉回协议格式
# =====================================================================
print("\n\n" + "#" * 78)
print("#  场景 3：结构畸形（缺 function 嵌套 / arguments 给了 dict）")
print("#" * 78)

from core.llm_client import _repair_tool_calls, _repair_json_string

bad_structure = [
    {   # 模型直接给了对象，没有 function 这层嵌套
        "id": "1", "name": "read", "arguments": {"path": "a.py"},
    },
    {   # 有 function 嵌套，但 arguments 是 dict 而不是字符串
        "id": "2", "type": "function",
        "function": {"name": "write", "arguments": {"path": "b.py", "content": "hi"}},
    },
    {   # 连 id 都没有
        "function": {"name": "ls", "arguments": "{}"},
    },
]

for i, raw in enumerate(bad_structure, 1):
    show(f"③-{i} 修复前", raw)
    fixed = _repair_tool_calls([raw])[0]
    show(f"③-{i} 修复后", fixed,
         "arguments 被转回字符串、id 补上了、function 嵌套补上了")

print("\n  ↑ 修复层的职责是『把偏离协议的消息拉回规范格式』，")
print("    这样下游所有代码只需要认一种格式。")

# 修复后再走一次 json.loads，看能不能正常拿到字典
print(f"\n  修复后的 arguments 再 json.loads：")
fixed = _repair_tool_calls([bad_structure[0]])[0]
final_args = _safe_json_loads(fixed["function"]["arguments"])
print(f"      {fixed['function']['arguments']!r}")
print(f"    → {final_args}")

# =====================================================================
# 场景 4：端到端 —— 真跑一次 executor（工具被替换成假的）
# =====================================================================
print("\n\n" + "#" * 78)
print("#  场景 4：端到端跑 executor，看它最终拿到什么参数")
print("#" * 78)

captured = {}


def fake_read(path, offset=None, limit=None):
    # path 故意不给默认值 —— 真实的 read 也是这样（必填参数）。
    # 如果给成 path=None，畸形参数会被"静默接受"，演示就失真了：
    # 真实的工具会抛 TypeError，被 executor 转成 is_error=True 的结果。
    captured.update({"path": path, "offset": offset, "limit": limit})
    return f"[假 read] 读到了 {path}"


ex = ToolExecutor()
ex.tool_map["read"].fn = fake_read           # 换掉真实实现，避免真读文件

msg = {
    "role": "assistant",
    "content": "",
    "tool_calls": [
        {"id": "call_1", "type": "function",
         "function": {"name": "read",
                      "arguments": '{"path": "utils.py", "limit": 50}'}},
    ],
}

print(f"\n  输入 message 的 arguments: "
      f"{msg['tool_calls'][0]['function']['arguments']!r}")

parsed = ex.parse_tool_calls(msg)
print(f"  parse_tool_calls → ToolCall.arguments = {parsed[0].arguments}")
print(f"                    类型 = {type(parsed[0].arguments).__name__}")

results = ex.execute_all(parsed)
print(f"\n  工具函数实际收到的参数: {captured}")
print(f"  ↑ path/limit 被正确拆成了关键字参数（**kwargs 展开）")
print(f"\n  工具返回: {results[0].content!r}")
print(f"  is_error = {results[0].is_error}")

# =====================================================================
# 场景 5：参数畸形时，工具报错但不崩
# =====================================================================
print("\n\n" + "#" * 78)
print("#  场景 5：arguments 畸形 → 工具报错，但整轮不崩")
print("#" * 78)

captured.clear()
msg_bad = {
    "role": "assistant",
    "tool_calls": [
        {"id": "call_bad", "type": "function",
         "function": {"name": "read", "arguments": "这不是JSON"}},
    ],
}

parsed_bad = ex.parse_tool_calls(msg_bad)
print(f"  畸形 arguments → ToolCall.arguments = {parsed_bad[0].arguments}")

res_bad = ex.execute_all(parsed_bad)
print(f"  工具收到: {captured}")
print(f"  结果: {res_bad[0].content!r}")
print(f"  is_error = {res_bad[0].is_error}")
print(f"\n  ↑ 注意：没有抛异常。这个错误会作为 tool 消息回传给 LLM，")
print(f"    agent 看到『缺 path 参数』可以自己修正再来一次。")

print(f"\n{BAR}")
print("  完")
print(f"{BAR}")
