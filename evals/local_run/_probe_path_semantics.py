"""设计统一入口前，先把路径解析的边界情况摸清。

为什么先做这个（踩过的教训）：
    写"单一入口"最容易犯的错，是**只处理想到的那一种输入**。
    入口一旦成为唯一通道，它没覆盖的情况就是**所有工具一起坏**——
    比现在"六个地方各写一遍"更危险。

所以先把输入分型，再决定每种怎么处理。
"""

from pathlib import Path

cwd = Path("D:/sandbox")

CASES = [
    ("相对文件名",      "x.txt"),
    ("显式相对",        "./x.txt"),
    ("父目录相对",      "../x"),
    ("空串",            ""),
    ("空白",            "  "),
    ("Unix /tmp",       "/tmp/x"),
    ("Unix 裸 /",       "/"),
    ("GitBash 挂载",    "/c/Users/x"),
    ("Windows 绝对",    "C:/Windows/x"),
    ("Windows 反斜杠",  "D:\\a\\b"),
    ("UNC 网络路径",    "//server/share/x"),
]


def main() -> None:
    print("=" * 78)
    print("  边界 1：`Path(cwd) / path` 对各类输入的实际行为")
    print("=" * 78)
    print(f"  cwd = {cwd}")
    print()
    print(f"  {'输入':22} {'拼接结果':30} {'resolve 后'}")
    print("-" * 78)
    for label, p in CASES:
        try:
            joined = (cwd / p) if p else cwd
            print(f"  {label:22} {str(joined):30} {joined.resolve()}")
        except Exception as e:
            print(f"  {label:22} EXC {type(e).__name__}: {e}")

    print()
    print("=" * 78)
    print("  边界 2：三种「绝对路径」在 Python 里各自落到哪")
    print("=" * 78)
    print("  Git Bash 的挂载语法（/c/...）在 Python 里【不被识别】：")
    print(f"    Path('/c/Users/x').resolve() = {Path('/c/Users/x').resolve()}")
    print("    → 被当成「当前盘符根 + c\\Users\\x」，一个不存在的路径")
    print()
    print("  同一个字符串在两种 shell 下：")
    print(f"    Git Bash: /c/Users/x  →  C:\\Users\\x        （MSYS2 挂载表）")
    print(f"    Python  : /c/Users/x  →  {Path('/c/Users/x').resolve()}    （盘符相对）")

    print()
    print("=" * 78)
    print("  边界 3：cwd=None 分支是不是冗余的")
    print("=" * 78)
    a = Path("x.txt").resolve()
    b = (Path.cwd() / "x.txt").resolve()
    print(f"    Path('x.txt').resolve()      = {a}")
    print(f"    Path(Path.cwd()) / 'x.txt'   = {b}")
    print(f"    相同? {a == b}")
    print("    → cwd=None 时 Path(path) 就是「相对进程 cwd」——")
    print("      而传了 cwd 时也是「相对 cwd」。唯一区别是进程 cwd 可能不是沙盒。")

    print()
    print("=" * 78)
    print("  边界 4：空串与纯空白（会静默变成 cwd 本身！）")
    print("=" * 78)
    print(f"    Path(cwd) / ''    = {cwd / ''}     ← 空串被吞掉，返回 cwd")
    print("    ⚠️ 所以 read(path='') 会去读【目录】，报 'Not a file' 而不是 '路径为空'")
    print("       实测 trace 里就有这个：Error: Not a file: rules")

    print()
    print("=" * 78)
    print("  结论：入口必须处理的分型")
    print("=" * 78)
    print("""
    ① 相对路径（x.txt / ./x / ../x）  → 拼到 cwd
    ② Windows 绝对（C:/... / D:\\...）→ 原样
    ③ UNC（//server/share）           → 原样，**但注意它以 / 开头**
    ④ Unix 绝对（/tmp / /c/... / /）  → **唯一的争议区，必须显式决策**
    ⑤ 空 / 空白                       → 明确报错，不要静默变 cwd

    关键：③ 和 ④ 都以 "/" 开头，但处理方式**相反**
    （UNC 要原样，Unix 绝对要映射）——只按 startswith("/") 判断会误伤 UNC。
""")


if __name__ == "__main__":
    main()
