"""验证 `tools/paths.py` —— 覆盖实测摸出来的每一种输入分型。

为什么单独写测试而不是"跑一下看看"：
    入口一旦成为唯一通道，**它没覆盖的输入就是所有工具一起坏**。
    所以每种分型都要有断言，包括"应该报错的那些"。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from tools.paths import (  # noqa: E402
    SCRATCH_DIR_NAME,
    PathResolutionError,
    resolve_tool_path,
)

SANDBOX = "D:/sandbox"
ok = bad = 0


def check(label: str, got, want) -> None:
    global ok, bad
    if got == want:
        ok += 1
        print(f"  ✅ {label:34} {got}")
    else:
        bad += 1
        print(f"  ❌ {label:34}")
        print(f"       期望: {want}")
        print(f"       实际: {got}")


def check_raises(label: str, path: str) -> None:
    global ok, bad
    try:
        got = resolve_tool_path(path, SANDBOX)
        bad += 1
        print(f"  ❌ {label:34} 应该报错，却返回了 {got}")
    except PathResolutionError as e:
        ok += 1
        print(f"  ✅ {label:34} 正确报错: {str(e)[:52]}…")
    except Exception as e:
        bad += 1
        print(f"  ❌ {label:34} 报了错的异常类型 {type(e).__name__}: {e}")


print("=" * 78)
print("  1. 相对路径 → 拼到 cwd")
print("=" * 78)
check("x.txt", resolve_tool_path("x.txt", SANDBOX), Path("D:/sandbox/x.txt"))
check("./x.txt", resolve_tool_path("./x.txt", SANDBOX), Path("D:/sandbox/x.txt"))
check("../x", resolve_tool_path("../x", SANDBOX), Path("D:/x"))
check("sub/dir/x.py", resolve_tool_path("sub/dir/x.py", SANDBOX), Path("D:/sandbox/sub/dir/x.py"))

print()
print("=" * 78)
print("  2. Windows 绝对路径 → 原样")
print("=" * 78)
check("C:/Windows/x", resolve_tool_path("C:/Windows/x", SANDBOX), Path("C:/Windows/x"))
check("D:\\a\\b", resolve_tool_path("D:\\a\\b", SANDBOX), Path("D:/a/b"))

print()
print("=" * 78)
print("  3. UNC 网络路径 → 原样（**不能被当成 Unix 路径**）")
print("=" * 78)
check("//server/share/x", resolve_tool_path("//server/share/x", SANDBOX),
      Path("//server/share/x"))

print()
print("=" * 78)
print("  4. Git Bash 盘符挂载 /c/... → C:\\...")
print("=" * 78)
check("/c/Users/x", resolve_tool_path("/c/Users/x", SANDBOX), Path("C:/Users/x"))
check("/d/data/f.txt", resolve_tool_path("/d/data/f.txt", SANDBOX), Path("D:/data/f.txt"))
# 反例：/cpp/ 不是盘符挂载（c 后面不是 /）
check_raises("/cpp/x （不是盘符挂载）", "/cpp/x")

print()
print("=" * 78)
print("  5. /tmp → 沙盒内 _scratch（**不映射到系统临时目录**）")
print("=" * 78)
check("/tmp/x.txt", resolve_tool_path("/tmp/x.txt", SANDBOX),
      Path(f"D:/sandbox/{SCRATCH_DIR_NAME}/x.txt"))
check("/tmp/a/b/c.py", resolve_tool_path("/tmp/a/b/c.py", SANDBOX),
      Path(f"D:/sandbox/{SCRATCH_DIR_NAME}/a/b/c.py"))
check("裸 /tmp", resolve_tool_path("/tmp", SANDBOX),
      Path(f"D:/sandbox/{SCRATCH_DIR_NAME}"))

print()
print("=" * 78)
print("  6. 空 / 空白 → 明确报错（**不能静默变成 cwd**）")
print("=" * 78)
check_raises("空串", "")
check_raises("纯空白", "   ")
check_raises("制表符", "\t")
check_raises("None", None)

print()
print("=" * 78)
print("  7. 其他 Unix 绝对路径 → 报错 + 给替代写法")
print("=" * 78)
check_raises("裸 /", "/")
check_raises("/home/user/x", "/home/user/x")
check_raises("/var/log/x", "/var/log/x")
check_raises("/usr/bin/x", "/usr/bin/x")

print()
print("=" * 78)
print("  8. 回归：旧行为必须保持（相对路径语义没变）")
print("=" * 78)
# 旧代码 cwd=None 时是 Path(path) —— 先看新入口一致不一致
old_none = Path("x.txt").resolve()
new_none = resolve_tool_path("x.txt", None)
check("cwd=None 相对路径 ≡ 旧行为", new_none, old_none)

print()
print("=" * 78)
print(f"  结果：{ok} 通过 / {bad} 失败")
print("=" * 78)
sys.exit(1 if bad else 0)
