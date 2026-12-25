"""评测断网（tools/execution/offline.py）—— 锁住「模型拿不到外网」这件事。

## 为什么这组测试必须先存在，再谈信任任何分数

2026-10-30 查 58 题基线轨迹：**49 道题访问过外网，43 个通过里 34 个出自这些题**
（215 次出网尝试：pip download 98 / search 63 / curl 51 / pip install 2 / git clone 1）。
其中直接的证据长这样：

    curl https://patch-diff.githubusercontent.com/raw/pytest-dev/pytest/pull/5980.diff
    python -c "import urllib.request; urllib.request.urlopen('https://raw.githubusercontent.com/...')"

第一条拿的是**这道题自己的补丁**。判分器判它 passed 没有错 ——
错的是输入，它把答案一起端上来了。

而这件事之所以能一直没被发现，是因为 `tools/profiles.py` 的注释里写着
「评测沙盒里没有网络」。**没有人验证过这句话**，于是 lean 档摘 search 的
理由也是假的，full 档照旧把 search 装给模型。

所以这里钉三件事，缺一件就等于没断网：
    ① 出网命令被拦住（且只拦命令位置，不误伤 grep 源码）
    ② 工具表里没有 search（看得见的和能执行的必须一致）
    ③ system prompt 里明说没有外网（否则模型要浪费一轮去撞墙）
"""

from __future__ import annotations

import pytest

from tools.execution import offline
from tools.execution.offline import ENV_VAR, BLACKHOLE


@pytest.fixture
def offline_on(monkeypatch):
    monkeypatch.setenv(ENV_VAR, "1")
    return None


@pytest.fixture
def offline_off(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    return None


# ---------------------------------------------------------------------------
# ① 命令识别
# ---------------------------------------------------------------------------

def test_disabled_means_no_detection(offline_off):
    """产品默认（评测之外）不能因为这条改动改变行为。"""
    assert offline.enabled() is False
    assert offline.network_attempt("curl https://example.com") is None
    assert offline.blackhole_env() == {}


def test_explicit_zero_disables(monkeypatch):
    """`--allow-network` 写的是 "0" 而不是删变量。

    _spawn_worker 用 setdefault(...,"1") 兜底非 CLI 入口，删变量会被反过来
    覆盖成断网 —— 于是「放行」的开关在子进程里失效，还查不出来。
    """
    monkeypatch.setenv(ENV_VAR, "0")
    assert offline.enabled() is False
    assert offline.network_attempt("curl https://x") is None


@pytest.mark.parametrize("cmd", [
    "curl https://patch-diff.githubusercontent.com/raw/pytest-dev/pytest/pull/5980.diff",
    "wget -q https://example.com/x.zip",
    "cd _scratch && curl -s https://api.github.com/repos/pytest-dev/pytest/issues/7749",
    "git fetch origin main",
    "git clone https://github.com/pytest-dev/pytest",
    "pip install requests",
    "pip download pytest==7.1.3 -d _scratch/pt",
    'python -c "import urllib.request; urllib.request.urlopen(\'https://x\')"',
    'python -c "import requests; requests.get(\'https://x\')"',
    # 包一层再执行：实测模型真的这么写过（7749 `timeout 20 curl`、
    # 6680 `cd x && timeout 60 curl`）。不剥这层会漏到只剩代理兜底，
    # 模型看到的是「连接失败」而不是「评测断网」，于是换个写法再试一次。
    "timeout 20 curl -s https://x",
    "cd _scratch && timeout 60 wget -q https://x",
    "python -m pip install requests",          # -m pip 等价于 pip
    "python -m pip download pytest==7.1.3 -d _scratch/pt",
    'bash -c "curl https://x"',
    "env FOO=1 curl https://x",
])
def test_egress_commands_are_detected(offline_on, cmd):
    assert offline.network_attempt(cmd), cmd


@pytest.mark.parametrize("cmd", [
    'grep -rn "requests.get" .',              # 读源码，不是出网
    'grep -rn "urllib" _pytest/',
    "python -m pytest tests/test_x.py -q",    # 本地测试
    # 文件名里带 requests 不等于在 import requests。按整行搜模块名会把它拦掉，
    # 模型只能换个写法重试一轮 —— 误伤的代价比漏拦高（漏的还有代理层兜）。
    "python -m pytest tests/test_requests.py -q",
    "python -m pytest _pytest/test_urllib_free.py",
    "python -m pip list",
    "python -m pip show pytest",
    "git status && git diff",
    "ls -la _scratch",
    "cat setup.cfg",
    # pip 的只读子命令不该被拦（列已安装包不需要网）
    "pip list",
    "pip show pytest",
])
def test_local_commands_are_not_blocked(offline_on, cmd):
    """误伤比漏拦更贵：模型被无关地拦一次会换写法重试，白烧轮次。"""
    assert offline.network_attempt(cmd) is None, cmd


def test_detection_only_looks_at_command_position(offline_on):
    """`echo curl` 不算出网；`cd x && curl` 算 —— 按段取首个 token。"""
    assert offline.network_attempt("echo curl") is None
    assert offline.network_attempt("cd _scratch && curl https://x") is not None
    assert offline.network_attempt("true; wget https://x") is not None


# ---------------------------------------------------------------------------
# ② 代理兜底
# ---------------------------------------------------------------------------

def test_blackhole_env_covers_both_cases_and_keeps_localhost(offline_on):
    """curl 读小写、requests/urllib 读大写、git 两个都认；漏一个等于没断。

    NO_PROXY 必须保留 localhost —— pytest 自己的测试会起本地 HTTP server，
    把本地也断掉不是防泄漏，是把任务改坏。
    """
    env = offline.blackhole_env()
    for key in ("http_proxy", "https_proxy", "all_proxy",
                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        assert env[key] == BLACKHOLE
    assert "localhost" in env["NO_PROXY"]
    assert "127.0.0.1" in env["no_proxy"]


# ---------------------------------------------------------------------------
# ③ 端到端：bash 工具真的拒绝
# ---------------------------------------------------------------------------

def test_bash_refuses_network_command(offline_on, tmp_path):
    from tools.builtins.bash import bash

    res = bash("curl https://example.com", cwd=str(tmp_path))
    text = str(res)
    assert "断网" in text
    # 不能只是「拒绝」而不给出路 —— 模型会换个写法再试一次
    assert "run_tests" in text or "read" in text


def test_bash_still_runs_local_commands(offline_on, tmp_path):
    from tools.builtins.bash import bash

    res = bash("echo hello-local", cwd=str(tmp_path))
    assert "hello-local" in str(res)


# ---------------------------------------------------------------------------
# ④ 工具表与 system prompt
# ---------------------------------------------------------------------------

def test_build_agent_drops_search_when_offline(offline_on, tmp_path):
    """看得见的和能执行的必须一起摘 —— 只摘一半的两种病见 test_tool_profiles。"""
    from agent.create_agent import _build_agent

    rt = _build_agent(tmp_path, tmp_path)
    visible = {t["function"]["name"] for t in rt.context["tools"]}
    assert "search" not in visible
    assert "search" not in set(rt.executor.tool_map)
    assert "search" in set(rt.context["tools_dropped"])
    assert rt.context["network"] == "off"


def test_build_agent_keeps_search_when_online(offline_off, tmp_path):
    from agent.create_agent import _build_agent

    rt = _build_agent(tmp_path, tmp_path)
    visible = {t["function"]["name"] for t in rt.context["tools"]}
    assert "search" in visible
    assert rt.context["network"] == "on"


def test_environment_prompt_says_offline(offline_on):
    """模型要在**第一次**尝试之前就知道没网，而不是撞墙一次才知道。"""
    from tools.builtins.bash import get_environment_prompt

    text = get_environment_prompt()
    assert "没有外网" in text
    # 断网时不能还教它 pip download —— 那是一条必然被拒的命令
    assert "pip download" not in text


def test_environment_prompt_online_keeps_original_example(offline_off):
    from tools.builtins.bash import get_environment_prompt

    text = get_environment_prompt()
    assert "没有外网" not in text
    assert "pip download" in text
