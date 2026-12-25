"""评测断网开关 —— 把「模型能不能上网」变成一个被记录、被验证的配置项。

## 为什么必须有这个开关

2026-10-30 查轨迹才发现：58 题里有 **49 题真的访问过外网**，43 个通过里
34 个出自这些题（215 次出网尝试，其中 `pip download` 98 次）。

    curl https://patch-diff.githubusercontent.com/raw/pytest-dev/pytest/pull/5980.diff
    curl https://api.github.com/repos/pytest-dev/pytest/issues/7749
    python -c "import urllib.request; urllib.request.urlopen('https://raw.githubusercontent.com/...')"

前两条拿的是**这道题自己的补丁**，第三条拿的是**上游已经修好的源码**。
也就是说这些题的「通过」有一部分是抄来的 —— 判分器没错，是输入泄漏了。

更糟的是这个假设从没被验证过：`tools/profiles.py` 的注释一直写着
「评测沙盒里没有网络 —— search 无从下手」，于是 lean 档把 search 摘了，
但**没有任何东西真的断过网**，full 档照样把 search 装给模型。
（同一条注释还影响了「为什么摘 search」的理由 —— 那个理由是假的。）

## 三层拦截，深浅不同

    1. 不给工具      离线时 search 不进工具表，也不注册进 executor
                     （bundle 里的 OFFLINE_TOOLS）—— 模型连选项都看不到。
    2. 挡命令        curl / wget / pip install / git fetch / python -c urllib…
                     在安全审查阶段直接拒绝，并告诉它该用什么代替。
                     只认「命令位置」的 token，所以 `grep -rn "requests.get" .`
                     这种**读代码**不会被误伤。
    3. 抽掉出口      执行 bash 时注入死代理（127.0.0.1:9，连接立即被拒），
                     curl / wget / requests / urllib / pip / git 全部走不通。
                     NO_PROXY 保留 localhost —— pytest 自己的测试套件会起本地
                     HTTP server，断掉它属于把任务改坏，不是防泄漏。

**明确不做的**：原始 socket（`python -c "socket.socket().connect(...)"`）。
Windows 上不加管理员权限封不住，硬封要动防火墙。实测出现的 22 次外网访问
全部走 curl / urllib，上面三层已经覆盖；真出现 socket 直连，轨迹里看得见，
按「没拦住」记录，而不是假装拦住了。

## 开关怎么开

只有评测会开：`evals/run_eval.py` 给子进程设 `OPENCLAW_EVAL_OFFLINE=1`
（`--allow-network` 可显式关闭）。产品侧默认不设，行为不变 ——
和在 `completion_guard` 里同样的取舍：**改默认值等于换基线，必须显式**。
"""

from __future__ import annotations

import os
import re

ENV_VAR = "OPENCLAW_EVAL_OFFLINE"

_TRUTHY = {"1", "true", "yes", "on"}

# 离线时**不装给模型**的工具。判断依据：这个工具的唯一作用是访问外部世界。
OFFLINE_TOOLS = frozenset({"search"})

# 死代理：127.0.0.1:9 在所有 Unix 里都是 discard 端口，Windows 上没人监听，
# 连接被立即拒绝（不是超时）—— 模型能马上看到失败，不会白等 30 秒。
BLACKHOLE = "http://127.0.0.1:9"
# localhost 必须放行：pytest 自己的测试会起本地 HTTP server，
# 断掉它等于把任务本身改坏。
_NO_PROXY = "localhost,127.0.0.1,::1"

# 命令开头就是这些 = 明确的出网意图（含 git 的拉取类子命令）。
# 只在「命令位置」匹配，见 network_attempt()。
_EGRESS_BINARIES = (
    "curl", "wget", "nc", "ncat", "telnet", "ssh", "scp", "sftp", "ftp",
)
_GIT_EGRESS = ("clone", "fetch", "pull", "ls-remote", "submodule")
_PIP_EGRESS = ("install", "download")

# python -c / -m 里的出网模块。只在这些解释器命令的**参数**里找，
# 所以 grep 源码里的 "urllib" 不会误伤。
_PY_NET_MODULES = re.compile(
    r"\b(urllib|urllib2|requests|httpx|aiohttp|http\.client|socket\.socket"
    r"|socket\.create_connection|webbrowser\.open)\b"
)

# 命令分隔符：把 `cd x && curl ...` 拆成段，逐段看开头。
_SPLIT = re.compile(r"&&|\|\||[;|\n]")


def enabled(env: dict | None = None) -> bool:
    """离线模式是否打开。

    env 参数只为测试注入用；默认读真实环境变量。
    """
    value = (env if env is not None else os.environ).get(ENV_VAR, "")
    return str(value).strip().lower() in _TRUTHY


def blackhole_env(env: dict | None = None) -> dict:
    """要注入给子进程的代理变量；离线关闭时返回空 dict。

    大小写都写：curl / wget 读小写，requests / urllib 读大写，git 两者都认。
    漏一个就等于没断 —— 实测模型三种都用过。
    """
    if not enabled(env):
        return {}
    return {
        "http_proxy": BLACKHOLE,
        "https_proxy": BLACKHOLE,
        "all_proxy": BLACKHOLE,
        "HTTP_PROXY": BLACKHOLE,
        "HTTPS_PROXY": BLACKHOLE,
        "ALL_PROXY": BLACKHOLE,
        "no_proxy": _NO_PROXY,
        "NO_PROXY": _NO_PROXY,
    }


def _segments(command: str) -> list[list[str]]:
    """按 shell 分隔符切段，每段再按空白切成 token。"""
    return [seg.split() for seg in _SPLIT.split(command) if seg.strip()]


# 包一层再执行的命令：真正的出网命令不在第 0 个 token 上。
# 实测模型写过 `timeout 20 curl ...`（7749）和 `cd x && timeout 60 curl ...`（6680）——
# 不剥这层，命令闸口会漏，只剩代理兜底（能用，但模型看到的是「连接失败」
# 而不是「评测断网」，它会以为是网络抖动、换个写法再试一次）。
_WRAPPERS = {"timeout", "env", "nice", "stdbuf", "command", "exec"}
_SHELLS = {"bash", "sh", "zsh", "dash", "cmd"}

_NUMERIC = re.compile(r"^\d+(\.\d+)?[smhd]?$")


def _strip_wrappers(tokens: list[str]) -> list[str]:
    """去掉 `timeout 20` / `env A=b` / `nice -n 5` 这类前缀，露出真正的命令。"""
    toks = list(tokens)
    while toks:
        head = os.path.basename(toks[0]).lower()
        if head.endswith(".exe"):
            head = head[:-4]
        if head not in _WRAPPERS:
            break
        toks = toks[1:]
        while toks and toks[0].startswith("-"):      # 选项
            toks = toks[1:]
        if head == "timeout" and toks:               # 时长：20 / 1.5 / 30s
            toks = toks[1:]
        elif head == "nice" and toks and _NUMERIC.match(toks[0]):
            toks = toks[1:]
        elif head == "env":                          # 变量赋值
            while toks and "=" in toks[0]:
                toks = toks[1:]
    return toks


def _python_egress(args: list[str]) -> str | None:
    """python 命令行里的出网意图。

    只看**真正会执行代码的那一段**：
        python -c "import requests; ..."      → 看 -c 后面的代码
        python -m pip install x               → 等价于 pip install
        python -m pytest tests/test_requests.py
            → **不拦**。按整行搜模块名会把这种路径误判成出网
              （`requests` 是常见的测试目录/文件名），而误伤一次模型就换写法
              重试一轮，代价比漏拦一次高 —— 漏的那种代理层还会兜住。
    """
    for i, tok in enumerate(args):
        if tok in ("-c",):
            code = " ".join(args[i + 1:])
            if _PY_NET_MODULES.search(code):
                return "这段 Python 代码在访问外网"
            return None
        if tok == "-m":
            module = args[i + 1] if i + 1 < len(args) else ""
            rest = args[i + 2:]
            if module in ("pip", "pip3") and rest and rest[0] in _PIP_EGRESS:
                return f"`python -m pip {rest[0]}` 需要访问外网"
            return None
    return None


def network_attempt(command: str, env: dict | None = None) -> str | None:
    """命令是否在尝试出网；是则返回一句人话原因，否则 None。

    只认**命令位置**的 token：
        `cd _scratch && curl ...`   → 命中（第二段以 curl 开头）
        `grep -rn "requests.get" .` → 不命中（requests 在参数位置）
    """
    if not enabled(env):
        return None

    for seg in _segments(command):
        if not seg:
            continue
        seg = _strip_wrappers(seg)
        if not seg:
            continue
        head = os.path.basename(seg[0]).lower()
        if head.endswith(".exe"):
            head = head[:-4]

        # `bash -c "curl ..."`：把内层命令当独立命令再判一遍
        if head in _SHELLS and any(a in ("-c", "/c") for a in seg[1:2]):
            inner = " ".join(seg[2:]).strip("'\"")
            hit = network_attempt(inner, env)
            if hit:
                return hit

        if head in _EGRESS_BINARIES:
            return f"`{head}` 需要访问外网"

        if head == "git" and len(seg) > 1 and seg[1] in _GIT_EGRESS:
            return f"`git {seg[1]}` 需要访问外网"

        if head in ("pip", "pip3") and len(seg) > 1 and seg[1] in _PIP_EGRESS:
            return f"`{head} {seg[1]}` 需要访问外网"

        if head in ("python", "python3", "py"):
            hit = _python_egress(seg[1:])
            if hit:
                return hit

    return None


BLOCK_MESSAGE = (
    "评测环境已断网，这条命令没有执行。\n"
    "本任务禁止访问外网（包括 curl / wget / pip install / git fetch / "
    "urllib / requests）—— 这是为了让结果只反映你的代码能力。\n"
    "请改用：read / grep / find 读仓库里的代码，bash 跑本地命令，"
    "run_tests 做验证。"
)
