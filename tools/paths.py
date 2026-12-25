"""路径解析与**沙盒边界**的公共实现 —— 所有文件工具都要经过这里。

文件工具目前各自保留原来的解析语义（相对路径拼 cwd、Windows 绝对路径
原样），但 `.resolve()` 之后必须调用 `require_inside_sandbox` 做越界检查。
`resolve_tool_path` 是更完整的语义入口（还处理 /tmp 映射、UNC、Unix
路径拒绝），供新工具或后续统一改造使用。

## 为什么需要这个模块（不是洁癖，是修一个真实的洞）

原来六个工具各写一遍同样的代码：

    if cwd:
        file_path = Path(cwd) / path
    else:
        file_path = Path(path)
    file_path = file_path.resolve()

`read.py:83` / `write.py:20` / `edit.py:21` / `ls.py:24` / `find.py:31` / `grep.py:41`
—— **一模一样，复制粘贴出来的**。

问题不是"重复"本身，是**重复的语义会分叉**。实测（2026-09-14）：

    bash 层：echo x > /tmp/probe.txt
             → 真写到 C:\\Users\\demo\\AppData\\Local\\Temp\\probe.txt  ✅
    Python 层：Path("/tmp/probe.txt")
             → 解析成 D:\\tmp\\probe.txt                              ❌ 读不到

**同一个字符串，两个答案。** 因为 Windows 把以 `/` 开头的路径解释为
「当前盘符根」，而 Git Bash 有它自己的 MSYS2 挂载表。

## 实测的输入分型（写入口前先摸清的，见 `_probe_path_semantics.py`）

    | 输入                | 现在的结果              | 该怎么处理        |
    |---------------------|------------------------|-------------------|
    | x.txt / ./x / ../x  | 拼到 cwd ✅            | 拼到 cwd          |
    | C:/... / D:\\...     | 原样 ✅                | 原样              |
    | //server/share      | 原样 ✅（UNC）         | **原样**（别拦！）|
    | /tmp/x              | → D:\\tmp\\x  ❌         | **交给 _MAP_TMP** |
    | /c/Users/x          | → D:\\c\\Users\\x ❌     | **映射到 C:\\**    |
    | /                   | → D:\\  ❌              | 报错（见下）      |
    | "" / "  "           | → cwd（**静默吞掉**）  | **明确报错**      |

**关键陷阱**：UNC（`//server/share`）和 Unix 绝对路径（`/tmp`）**都以 `/` 开头**，
但处理方式相反。只按 `startswith("/")` 判断会误伤 UNC —— 所以下面用
`//` 前缀先把 UNC 摘出去。
"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = [
    "resolve_tool_path",
    "require_inside_sandbox",
    "PathResolutionError",
    "SCRATCH_DIR_NAME",
]

# 沙盒内临时区目录名。/tmp 会被映射到这里（而不是系统临时目录）——
# 因为系统临时目录是**全局共享**的：A 任务写的 /tmp/x 和 B 任务的会撞车，
# 而且那等于给"越界读沙盒外"开了个后门。
SCRATCH_DIR_NAME = "_scratch"

# 评测沙盒的任务根。设置后，所有文件工具只能访问它下面的路径。
# 产品默认不设置 —— 这是评测隔离开关，不是全局文件系统限制。
SANDBOX_ROOT_ENV = "OPENCLAW_SANDBOX_ROOT"


class PathResolutionError(ValueError):
    """路径无法安全解析 —— 工具应把它转成给 LLM 看的错误文案，而不是抛栈。"""


def _enforce_sandbox(resolved: Path, raw: str) -> Path:
    """把「越出任务工作区」的路径挡在工具层。

    为什么在这里做：`require_inside_sandbox` 由 read/write/edit/ls/find/grep
    各自在 resolve 之后调用，边界判定只此一份。bash 的路径检查在
    `tools/builtins/safety.py`，两条路都要有，因为 agent 可以绕过文件工具
    直接敲 shell；反过来，只拦 bash 不拦文件工具同样等于没拦（8987）。

    仍然不是硬隔离：`python -c "open('../x')"` 这类内联代码不经过这里。
    """
    root_raw = os.environ.get(SANDBOX_ROOT_ENV, "").strip()
    if not root_raw:
        return resolved
    root = Path(root_raw).resolve()
    if resolved == root or root in resolved.parents:
        return resolved
    raise PathResolutionError(
        f"路径 `{raw}` 越出当前任务工作区（{root}）；"
        "只能访问工作区内的文件。"
    )


def require_inside_sandbox(resolved: Path | str, raw: str = "") -> Path:
    """文件工具的统一边界检查：只校验沙盒根，不改写路径语义。

    为什么单独暴露这个，而不是让六个工具都改调 `resolve_tool_path`：
    后者还带 /tmp 映射、Unix 路径拒绝等语义，一次全切会改变所有工具的
    解析行为。这里只补「越界读」这个已经被真实轨迹证明的洞 ——
    pytest-8987 里 bash 读 site-packages 被 BLOCKED，`read` 却直接读成功，
    agent 把全局 pytest 8.x 当基准，最终改错了方向。

    未设置 `OPENCLAW_SANDBOX_ROOT` 时原样返回（产品模式不限制文件系统）。
    调用方应在路径 `.resolve()` 之后调用。
    """
    return _enforce_sandbox(Path(resolved), str(raw or resolved))


# Git Bash 的盘符挂载前缀：/c/Users/x -> C:\Users\x
# 只认单字母，且后面必须跟 / 或结尾（否则 /cpp/ 会被误判成 C 盘）
def _is_drive_mount(p: str) -> bool:
    return (len(p) >= 2 and p[0] == "/" and p[1].isalpha()
            and (len(p) == 2 or p[2] in "/\\"))


def resolve_tool_path(path: str, cwd: str | os.PathLike[str] | None = None) -> Path:
    """把工具收到的路径字符串解析成绝对 Path。**所有工具的唯一入口。**

    Args:
        path: LLM 传来的原始路径（可能是相对、Windows 绝对、Unix 风格）
        cwd: 工作目录（沙盒）。None 表示用进程 cwd。

    Returns:
        解析后的绝对路径（已 resolve，符号链接和 .. 都已展开）。

    Raises:
        PathResolutionError: 路径为空/空白，或是不支持的形式。
            调用方应捕获并转成错误文案（**不要抛栈给 LLM**）。
    """
    if path is None:
        raise PathResolutionError("路径为空（path 是 None）")

    raw = str(path)

    # ---- 0. 空 / 纯空白：**必须明确报错** ----
    # 实测 `Path(cwd) / ""` 会**静默返回 cwd 本身** —— 于是 read("") 去读目录，
    # 报出「Not a file」，让 LLM 以为是文件类型问题，实际是它没给路径。
    if not raw.strip():
        raise PathResolutionError(
            "路径为空或只有空白字符。请给出具体路径"
            "（相对于工作目录，如 `src/main.py`）。"
        )

    base = Path(cwd) if cwd is not None else Path.cwd()

    # ---- 1. UNC 网络路径：先摘出去 ----
    # `//server/share/x` 以 `/` 开头，但**不是** Unix 路径。
    # 不先处理它，第 3 步会把它误当 Unix 绝对路径。
    if raw.startswith(("//", "\\\\")):
        return _enforce_sandbox(Path(raw).resolve(), raw)

    # ---- 2. Windows 绝对路径：原样 ----
    # `C:\x`、`D:/x` 这类。注意 `Path("C:/x").is_absolute()` 在 Windows 上为 True，
    # 所以用 is_absolute() 判断即可 —— 但要在 Unix 分支之前。
    if Path(raw).is_absolute() and not raw.startswith("/"):
        return _enforce_sandbox(Path(raw).resolve(), raw)

    # ---- 3. Unix 风格绝对路径：唯一的争议区 ----
    if raw.startswith("/"):

        # 3a. 裸 `/` —— 在 Git Bash 里是【Git 安装目录】，在 Python 里是【盘符根】。
        #     两边都不是"整个硬盘"，而且实测 agent 从 `/` 全盘搜会 30s 超时。
        #     直接拒绝，并给出替代写法（只拒绝不如给替代 —— 见 bash.py 的教训）。
        if raw in ("/", "\\"):
            raise PathResolutionError(
                "不支持从根目录搜索 —— 在本环境里 `/` 不是整个硬盘"
                "（Git Bash 下它是 Git 安装目录）。请指定具体目录，"
                f"例如 `{SCRATCH_DIR_NAME}` 或某个子目录。"
            )

        # 3b. Git Bash 盘符挂载：/c/Users/x -> C:\Users\x
        if _is_drive_mount(raw):
            drive = raw[1].upper()
            rest = raw[2:].lstrip("/\\")
            resolved = (Path(f"{drive}:/{rest}").resolve()
                        if rest else Path(f"{drive}:/").resolve())
            return _enforce_sandbox(resolved, raw)

        # 3c. /tmp/... -> 沙盒内的 _scratch/...
        #     **为什么不映射到系统临时目录**：那是全局共享的，
        #     会让不同任务互相污染，而且绕过了沙盒隔离。
        if raw == "/tmp" or raw.startswith(("/tmp/", "/tmp\\")):
            rest = raw[4:].lstrip("/\\")
            scratch = base / SCRATCH_DIR_NAME
            resolved = (scratch / rest).resolve() if rest else scratch.resolve()
            return _enforce_sandbox(resolved, raw)

        # 3d. 其他 Unix 绝对路径（/home、/var、/usr…）—— 本环境不存在。
        #     报错并给替代，而不是让它静默落到 D:\home 这种地方。
        raise PathResolutionError(
            f"不支持 Unix 绝对路径 `{raw}` —— 本环境是 Windows。"
            f"请用相对路径（相对于工作目录），或完整的 Windows 路径"
            f"（如 `D:\\\\dir\\\\file.py`）。"
        )

    # ---- 4. 相对路径：拼到 cwd，然后交给沙盒边界检查 ----
    return _enforce_sandbox((base / raw).resolve(), raw)
