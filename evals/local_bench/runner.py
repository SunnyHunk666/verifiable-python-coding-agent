"""在工作树里跑 pytest，把结果变成「每个期望节点是什么结局」。

为什么**按文件跑**而不是直接传节点 id：
    SWE-bench 数据集里的 PASS_TO_PASS / FAIL_TO_PASS 是从 pytest 输出里
    抽出来的，部分参数化 id 被截断了。实测 pytest-dev__pytest-10081：
        'testing/test_unittest.py::test_setup_inheritance_skipping[test_setup_skip.py-1'
                                                                    ↑ 少了 ']'
    直接把这个串传给 pytest 会 exit 4（not found）。官方评测脚本不传节点
    id，而是跑测试文件、再从日志里找测试名 —— 这里对齐官方口径：按文件跑，
    `-rA` 拿到实际节点，再用**前缀匹配**把期望 id 对到实际节点上。
    截断的 id 是实际 id 的前缀，正好能对上。

判分只看期望节点，不看整个文件的其它测试：同文件里无关测试失败不影响结论，
但文件收集失败会让所有期望节点「对不上」，会明确报成 bad_nodes。
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from .fetch import Workspace
from .tmpdirs import TMP as _TMP

# -rA 的输出行：PASSED path::test / FAILED path::test - 原因
_OUTCOME_LINE = re.compile(r"^(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS) (.+?)(?: - .*)?$", re.M)
# -v 的进度行：path::test[param] PASSED [ 50%]。
# 只有 `-v` 会输出这种带完整节点 id 的进度行 —— `-rA` 的汇总行对 skip 只给
# `file:line: 原因`。但**不能加 `-v`**：实测 pytest-dev__pytest-10081，
# 同一个工作树、同一条命令，只差一个 `-v` 就会出现两种结局
#     -rA      -> F2P 在 buggy 上 FAILED（正确，题目有区分性）
#     -v -rA   -> F2P 在 buggy 上 PASSED（假阳性，被记成 g1）
# 原因是仓库自己的 pytester 测试会在进程内再跑一遍 pytest，外层 -v 会改变
# 内层对 class 级 skip 的处理路径（内层那个 TestCaseFunction 在 setup 阶段
# 就被 skip 掉，根本没进 runtest）。这是评测器把测试跑在「整文件 + 详细模式」
# 下才出现的假象，不是代码本身的行为差异；官方 harness 同样只用 -rA。
# 代价是 skip 节点在汇总行里没有 id，只能逐个补跑（见 _probe 和下面的上限）。
_VERBOSE_LINE = re.compile(
    r"^(?P<node>\S.*?\.py::.*?)\s+"
    r"(?P<state>PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)(?=\s|\()",
    re.M,
)
# XFAIL / XPASS 的口径：
#   XFAIL —— 测试体确实没通过（被标记为 expected failure），对「门1：buggy
#            上 F2P 必须失败」算作失败证据；
#   XPASS —— 测试体实际通过了（只是标记过时），对「门2：gold 上 F2P 必须
#            全过」算作通过。
# 这两条在 Windows 上会真实出现：sphinx-10323 的目标测试带
# `xfail(..., reason="Not working on windows")`，buggy 上 XFAIL、gold 上 XPASS。
FAILED_STATES = {"FAILED", "ERROR", "XFAIL"}
PASSED_STATES = {"PASSED", "XPASS"}

# 默认把外部网络指向死端口，让请求「快速失败」而不是挂在没有超时的
# socket 上（seaborn 的 load_dataset 实测会挂满 300s）。但有些仓库的测试
# **必须联网才能通过**：sphinx 的 test_latex_images 要下载
# https://www.python.org/static/img/python-logo.png，断网时图片不会被复制，
# P2P 会误报成回归（sphinx-10435 / 9999）。这些仓库放开网络。
# requests 2.0~2.10 的测试默认访问 http://httpbin.org/（上游 CI 也这样跑），
# 断网时整批请求直接 connection refused，只能放开。
NETWORK_REPOS = {"sphinx-doc/sphinx", "psf/requests"}

# 宿主环境里会带一些「给终端上色」的开关，它们会直接改变被测代码的行为：
# Claude Code / VSCode 在这台机器上会设 `NO_COLOR=1`。实测
# pytest-dev__pytest-7481 的 P2P `test_should_do_markup_FORCE_COLOR`：
# 测试自己 monkeypatch 了 FORCE_COLOR=1，但实现里 NO_COLOR 优先级更高，
# 于是 hasmarkup 为 False，测试失败 —— 在 buggy 和 gold 上一样失败，
# 被误标成「gold 引入的回归」。这些变量不属于数据集，评测时必须清掉。
HOST_COLOR_ENV = ("NO_COLOR", "FORCE_COLOR", "PY_COLORS", "CLICOLOR", "CLICOLOR_FORCE")


def _pytest_config_args(ws: Workspace) -> list[str]:
    """把 pytest 的配置固定在被测仓库自己的配置上。

    工作树在 OpenClaw 仓库内部（`evals/local_bench/_work/tasks/...`）。
    pytest 找配置文件的顺序是「参数路径本身 → 各级祖先目录」，而祖先
    目录是**从盘符根往下**遍历的：先看到的是 `D:\\projects\\repo`
    的 `pytest.ini`，仓库自己的配置反而最后才轮到。实测 pytest 6.0 的
    自测因此丢掉了 `addopts = "-p pytester --strict-markers"`，`testdir`
    fixture 找不到「下一层」实现，全部报 recursive dependency；`rootdir`
    也变成外层项目，仓库里相对路径的 ini 项全部失效。

    显式 `-c` 指定仓库自己的配置文件并 `--rootdir` 到仓库根。仓库没有任何
    pytest 配置时，用 grader 目录下的空 `pytest.ini` 隔离外层配置 —— 放在
    grader 而不是工作树里，避免多出一个未跟踪文件混进 agent 的 diff。
    """
    root = ws.repo_dir.resolve()
    # 顺序与 pytest 自己的优先级一致（pytest.ini > pyproject.toml >
    # tox.ini > setup.cfg）。后三者的 section 头是判定条件。
    for name, marker in (
        ("pytest.ini", None),
        ("pyproject.toml", "[tool.pytest.ini_options]"),
        ("tox.ini", "[pytest]"),
        ("setup.cfg", "[tool:pytest]"),
    ):
        path = root / name
        if not path.is_file():
            continue
        if marker is None or marker in path.read_text(encoding="utf-8", errors="replace"):
            return ["-c", str(path), "--rootdir", str(root)]

    blank = ws.grader_dir / "pytest.ini"
    if not blank.exists():
        blank.write_text("", encoding="utf-8")
    return ["-c", str(blank.resolve()), "--rootdir", str(root)]


@dataclass
class RunResult:
    expected: list[str]
    exit_code: int
    matched: dict[str, str | None] = field(default_factory=dict)  # 期望节点 → 实际结局
    actual: dict[str, str] = field(default_factory=dict)          # 实际节点 → 结局
    duration_s: float = 0.0
    timed_out: bool = False
    stdout_tail: str = ""
    timeout_source: str | None = None

    @property
    def unmatched(self) -> list[str]:
        return [n for n, s in self.matched.items() if s is None]

    @property
    def any_failed(self) -> bool:
        return any(s in FAILED_STATES for s in self.matched.values())

    @property
    def all_passed(self) -> bool:
        return bool(self.matched) and all(s in PASSED_STATES for s in self.matched.values())

    @property
    def no_regression(self) -> bool:
        """P2P 的口径：只关心「测试有没有被真的弄坏」。

        - SKIPPED：平台不适用，测试没跑；
        - XFAIL：仓库自己声明的 expected failure。sphinx 的
          `xfail(os.name != 'posix')` 在 Windows 上就是这样：测试体失败了，
          但这是平台差异，不是回归；
        - XPASS：测试体实际通过，只是标签过时了。

        只有 FAILED / ERROR（以及超时）才算回归。严格口径会把整批
        Windows 上平台受限的题误杀；三种状态的条数都在 counts 里，仍然
        可以事后审计。
        """
        return bool(self.matched) and all(
            s in PASSED_STATES or s in {"SKIPPED", "XFAIL"} for s in self.matched.values()
        )

    @property
    def any_passed(self) -> bool:
        return any(s in PASSED_STATES for s in self.matched.values())

    def as_dict(self) -> dict:
        counts: dict[str, int] = {}
        for s in self.matched.values():
            key = s or "UNMATCHED"
            counts[key] = counts.get(key, 0) + 1
        return {
            "n_expected": len(self.expected),
            "counts": counts,
            "unmatched": self.unmatched[:20],
            "exit_code": self.exit_code,
            "duration_s": round(self.duration_s, 2),
            "timed_out": self.timed_out,
            "timeout_source": self.timeout_source,
            "stdout_tail": self.stdout_tail,
        }


def run_nodes(
    ws: Workspace,
    python: Path,
    nodes: list[str],
    *,
    timeout: float = 300.0,
    extra_env: dict[str, str] | None = None,
    probe_missing: bool = True,
    exact_nodes: bool = False,
    base_env: dict[str, str] | None = None,
    docker_image: str | None = None,
) -> RunResult:
    """跑这些节点所在的**文件**，返回每个期望节点的结局。"""
    if not nodes:
        return RunResult(expected=[], exit_code=0)

    files = nodes if exact_nodes else _files_of(nodes)
    pkg_root = ws.repo_dir / ws.package_root if ws.package_root else ws.repo_dir
    _TMP.mkdir(parents=True, exist_ok=True)
    env = {
        **(os.environ if base_env is None else base_env),
        "PYTHONPATH": str(pkg_root.resolve()),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "TEMP": str(_TMP),
        "TMP": str(_TMP),
        "TMPDIR": str(_TMP),
        "NO_PROXY": "localhost,127.0.0.1,::1",
        # seaborn / xarray 等仓库的测试会画图。不指定后端时 pyplot 在
        # Windows 上会去开 GUI 窗口，既慢又可能因为无桌面会话直接失败。
        # Agg 是纯内存后端，画得出图、不弹窗。
        "MPLBACKEND": "Agg",
        # 断网：外部请求打到 9 端口会立刻「连接被拒绝」，而不是卡在
        # 没有超时的 socket 上。实测 seaborn 的 load_dataset 在本机网络
        # 半通时会挂满 300s，把整次文件运行拖成 timeout；完全拒绝时它
        # 会按既有逻辑 skip。localhost 在 NO_PROXY 里，flask / werkzeug
        # 的本地服务器不受影响。
        #
        # NETWORK_REPOS 里的仓库例外：它们的测试必须真联网（见该常量的注释）。
        # requests 的旧版测试（2.0~2.10）直接用 `HTTPBIN_URL`（默认
        # http://httpbin.org/），上游 CI 也是这么跑的；断网会让所有请求
        # connection refused，F2P/P2P 成片误报。
    }
    if ws.repo not in NETWORK_REPOS:
        env["HTTP_PROXY"] = "http://127.0.0.1:9"
        env["HTTPS_PROXY"] = "http://127.0.0.1:9"
    env.pop("PYTEST_ADDOPTS", None)
    for _name in HOST_COLOR_ENV:
        env.pop(_name, None)
    if extra_env:
        env.update(extra_env)

    pytest_args = [
        "-m", "pytest",
        # 不要加 -v：它会让仓库自己的 pytester 测试（内层再跑一遍 pytest）
        # 走进不同的 skip 分支，把有区分性的题误判成 g1。见 _VERBOSE_LINE 的注释。
        "--tb=no", "-rA",
        "-p", "no:cacheprovider",
    ]
    if docker_image:
        from evals.dev_acceptance.repository_container import command

        if probe_missing:
            raise ValueError("Isolated verification cannot use host probes.")
        cmd = command(ws.repo_dir, docker_image, [
            *pytest_args, "--rootdir", "/workspace", "--confcutdir", "/workspace", *files
        ], max(1, int(timeout) - 5), package_root=ws.package_root, verbose_timeout=True)
    else:
        cmd = [str(python), *pytest_args, *_pytest_config_args(ws), *files]
    start = time.time()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(ws.repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
        )
        stdout, exit_code = proc.stdout, proc.returncode
        container_timeout = (docker_image is not None and exit_code == 137
                             and any(line.removeprefix("/usr/bin/").startswith(
                                 "timeout: sending signal KILL to command ")
                                     for line in proc.stderr.splitlines()))
        timeout_source = "container" if container_timeout else None
        # pytest 把「not found / conftest 导入失败」写在 stderr；不带上就
        # 只能看到 "no tests ran"，排查时看不到原因。
        if proc.stderr:
            stdout += "\n[stderr]\n" + proc.stderr
    except subprocess.TimeoutExpired as exc:
        timeout_source = "host"
        exit_code = -1
        raw = exc.stdout or ""
        stdout = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw

    duration = time.time() - start
    timed_out = timeout_source is not None
    actual = _parse_outcomes(stdout)
    matched = {n: _resolve(n, actual) for n in nodes}

    # 第一轮对不上的节点再单独跑一次。原因：pytest 的 -rA 对 **skip** 输出的是
    #     SKIPPED [1] testing/test_x.py:42: 原因
    # 只有文件+行号，没有节点 id，所以平台相关的 skip（Windows 上的 symlink /
    # Unix 权限测试）永远匹配不上。单独跑一个节点时，汇总行会明确给出
    # "1 skipped"，能精确判成 SKIPPED。
    if not timed_out and probe_missing:
        unmatched = [n for n, s in matched.items() if s is None]
        # 上限放宽到 300：现在主命令不带 -v，被 skip 的节点在 -rA 汇总里没有
        # 节点 id，全都落到这里。实测 xarray-7147 一次就有 72 条 P2P 是 skip，
        # 原来的 60 会漏掉一半，进而误报成 bad_nodes。
        if 0 < len(unmatched) <= 300:
            for node in unmatched:
                matched[node] = _probe(python, ws, env, node, timeout=min(timeout, 120))

    return RunResult(
        expected=nodes,
        exit_code=exit_code,
        matched=matched,
        actual=actual,
        duration_s=duration,
        timed_out=timed_out,
        timeout_source=timeout_source,
        stdout_tail=stdout[-4000:],
    )


def _probe(python: Path, ws: Workspace, env: dict[str, str], node: str, *, timeout: float) -> str | None:
    """单独跑一个节点，判断它到底是 passed / failed / skipped，还是根本不存在。"""
    try:
        proc = subprocess.run(
            [str(python), "-m", "pytest", "--tb=no", "-q", "-p", "no:cacheprovider",
             *_pytest_config_args(ws), node],
            cwd=str(ws.repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None
    out = proc.stdout + "\n" + proc.stderr
    if proc.returncode in (4, 5) or "not found" in out:
        return None
    for state, word in (("PASSED", "passed"), ("FAILED", "failed"), ("ERROR", "error"),
                        ("SKIPPED", "skipped"), ("XPASS", "xpassed"), ("XFAIL", "xfailed")):
        if re.search(rf"\b1 {word}\b", out):
            return state
    if proc.returncode == 0:
        return "PASSED"
    if proc.returncode == 1:
        return "FAILED"
    return None


def _files_of(nodes: list[str]) -> list[str]:
    files: list[str] = []
    for n in nodes:
        f = n.split("::", 1)[0]
        if f not in files:
            files.append(f)
    return files


def _parse_outcomes(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for state, node in _OUTCOME_LINE.findall(text):
        node = node.strip()
        # skip 的汇总行长这样：`SKIPPED [1] testing/test_x.py:42: 原因` ——
        # 没有节点 id，只有文件和行号。它不能当节点收进来（见 _probe）；
        # 节点 id 由 _VERBOSE_LINE 从 -v 进度行里补。
        if "::" not in node:
            continue
        out[node] = state
    for node, state in _VERBOSE_LINE.findall(text):
        node = node.strip()
        # 进度行里测试名带参数化时可能含空格，正则已用「状态词紧跟空白」
        # 定位；这里只收真正的节点 id。
        if "::" in node:
            out.setdefault(node, state)
    return out


def _resolve(expected: str, actual: dict[str, str]) -> str | None:
    """把期望 id 对到实际节点：先精确，再前缀（处理数据集里的截断 id）。"""
    norm = _norm(expected)
    if norm in actual:
        return actual[norm]
    candidates = [node for node in actual if _norm(node).startswith(norm)]
    if candidates:
        # 前缀命中多个时取最短的（最可能是被截断的那一个）
        return actual[min(candidates, key=len)]

    # 数据集还有另一种截断：参数里的路径被砍掉了前面几级。实测
    # pylint-6526 的 F2P 是 `..._nix[/test.py-1-...]`，实际节点是
    # `..._nix[/workspace/MyDir/test.py-1-...]`（原数据集记录就长这样）。
    # 按「测试函数 id 完全相同 + 参数串尾部相同」再找一次，且只接受
    # 唯一命中，避免把别的参数化用例错配过来。
    base, sep, params = norm.partition("[")
    if sep:
        tail = params.rstrip("]").rsplit("/", 1)[-1]
        fuzzy = [
            node
            for node in actual
            if _norm(node).partition("[")[0] == base
            and _norm(node).partition("[")[2].rstrip("]").endswith(tail)
        ]
        if len(fuzzy) == 1:
            return actual[fuzzy[0]]
    return None


def _norm(node: str) -> str:
    return node.replace("\\", "/").strip()
