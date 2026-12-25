"""每个 (repo, version) 一个 venv —— 只装依赖，不装被测包。

为什么不直接 `pip install -e .` 到工作树：
    一个环境要服务同一版本的十几道题，editable 安装只能指向**一个**目录。
    这里改成：在模板工作树里装好依赖后把被测包卸掉，测试时用
    `PYTHONPATH=<该题工作树>` 让源码生效。这样环境可以复用，题与题之间
    也不会互相污染。

为什么钉 Python 3.9：
    本机现成有 3.9 和 3.12。这批仓库的版本（pytest 6.x/7.x、flask 2.x、
    pylint 2.14、xarray 2022.x）都支持 3.9；用 3.12 反而会因为
    `collections` ABC、`distutils` 移除等问题装不上老版本。

环境变量：
    OPENCLAW_BENCH_PYTHON —— 指定解释器；不设则自动找 3.9。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from .data import CLONE_NAME, INSTALL_EXTRAS, Candidate
from .fetch import _git_archive_extract, ensure_clone, rmtree_force
from .tmpdirs import TMP as _TMP

_WORK = Path(__file__).resolve().parent / "_work"
_RUNNER_PYTEST = "pytest==7.4.4"

# 被测包在 pip 里的名字（卸载模板用）
PIP_NAME = {
    "pytest-dev/pytest": "pytest",
    "pallets/flask": "flask",
    "mwaskom/seaborn": "seaborn",
    "pylint-dev/pylint": "pylint",
    "pydata/xarray": "xarray",
    "sphinx-doc/sphinx": "sphinx",
    "psf/requests": "requests",
}

# 需要额外装 pytest 当测试运行器的仓库（pytest 自己不需要——它就是被测包）
NEEDS_RUNNER = {repo for repo in PIP_NAME if repo != "pytest-dev/pytest"}

# 依赖不能只按 setup.cfg 的区间装 —— pip 会拿到「当前最新且满足区间」的版本，
# 而那些版本可能比这个 commit 晚好几年，行为已经变了。
# 实例：pytest 7.2 允许 pluggy<2.0，pip 装了 1.6.0；1.6 对 old-style
# hookwrapper 抛的 PluggyTeardownRaisedWarning 会让
# `test_no_conftest` 返回 INTERNAL_ERROR 而不是 USAGE_ERROR，
# 看上去像「题目坏了」，其实是环境没钉住。
PINS: dict[tuple[str, str], list[str]] = {
    # pytest 6.x/7.x 的 setup.cfg 都只写了 pluggy 的区间，pip 会装到 1.6+。
    # 1.x 对 old-style hookwrapper 的 teardown 异常处理变了，pytest 自己的
    # 测试会从 USAGE_ERROR 变成 PluggyTeardownRaisedWarning / INTERNAL_ERROR。
    # 按各版本发布时的配套版本钉。
    # hypothesis 的插件从 6.x 后期开始用 `collection_path` 形参，pytest<7.1
    # 的 hookspec 只认 `path`，注册会直接 PluginValidationError。6.54.6 是
    # 最后一版仍用 `path` 的常用版本。
    ("pytest-dev/pytest", "6.0"): [
        "pluggy==0.13.1", "py==1.10.0", "hypothesis==6.54.6",
        # tox.ini 的 testing 依赖里有 pygments（不写版本，pip 按区间会装到
        # 2025 年的 2.21）。`testing/io/test_terminalwriter.py` 的
        # test_code_highlight 依赖它做语法高亮；没装时输出是纯文本，
        # `[with markup and code_highlight]` 直接失败 —— 这是环境缺依赖，
        # 不是代码回归。按 6.0 发布窗口（2020-07）钉。
        "pygments==2.6.1",
        # 6.0 的 environment_setup_commit 已经把 python_api.py 里的
        # `more_itertools.always_iterable` 换成了本地实现，setup.cfg 也删掉了
        # 这个依赖；但实例的 base_commit 早于这个提交，代码仍然 import
        # more_itertools。按环境提交装依赖就会缺它，7 道题全部 import 失败。
        "more-itertools==8.14.0",
    ],
    ("pytest-dev/pytest", "6.2"): ["pluggy==0.13.1", "py==1.10.0", "hypothesis==6.54.6"],
    ("pytest-dev/pytest", "6.3"): ["pluggy==0.13.1", "py==1.10.0", "hypothesis==6.54.6"],
    # hypothesis 的 pytest 插件从 6.x 某版起改用 `collection_path` 形参，
    # pytest 7.0 的 hookspec 里还没有这个名字，插件注册直接
    # PluginValidationError。pytest 自己的测试又确实会用到 hypothesis。
    ("pytest-dev/pytest", "7.0"): ["pluggy==1.0.0", "hypothesis==6.54.6"],
    ("pytest-dev/pytest", "7.1"): ["pluggy==1.0.0"],
    # 7.2 开发期中间有一个提交把 `py` 依赖去掉、改成自带的 `_pytest._py`。
    # 环境是按 environment_setup_commit（去掉之后）装的，没有 py；但 10482
    # 之前的实例 base_commit 还早于那个提交，`_pytest/compat.py` 里仍有
    # `import py`，一启动就 ModuleNotFoundError，整题节点全成 FAILED。
    # 补回 py 后新旧两拨实例都能跑。
    # atomicwrites 也是同一个提交窗口里被去掉的依赖：环境提交之后的
    # setup.cfg 不再声明它，但早期 base_commit 的 assertion/rewrite.py
    # 还在 `from atomicwrites import atomic_write`。
    ("pytest-dev/pytest", "7.2"): [
        "pluggy==1.0.0", "py==1.10.0", "atomicwrites==1.4.0",
    ],
    # pytest 8.0 要求 pluggy>=1.3.0；7.4 用 1.3 也能覆盖。
    ("pytest-dev/pytest", "7.4"): ["pluggy==1.3.0"],
    ("pytest-dev/pytest", "8.0"): ["pluggy==1.3.0"],
    # pylint 3.0 的依赖是按 environment_setup_commit（2023-08）解析的，pip
    # 装上 astroid 3.0.0a9；但实例的 base_commit（2023-05）代码还引用
    # `astroid.nodes.TryExcept`，这个别名在 a9 里已经删掉，conftest 导入
    # 直接 AttributeError，整批节点被当成「对不上」。a2 是 base_commit 的
    # pyproject 允许的最低版本，仍然保留 TryExcept（实测可用）。
    ("pylint-dev/pylint", "3.0"): ["astroid==3.0.0a2"],
    # seaborn 0.12 的开发期（2021~2022）没有锁科学栈版本，pip 会装到
    # 2025 年的 numpy/matplotlib。matplotlib 3.9 删掉了 `mpl.cm.get_cmap`
    # 和 `register_cmap`，seaborn 0.12 还在用，整套图相关测试会直接报错。
    # 这里按 0.12.0 发布前后（2022 年末）的版本钉住。
    #
    # pandas 必须 <1.5：`Categorical.fillna("white")` 在 1.4 及以前**即使
    # 没有缺失值**也会校验 fill value 是否在 categories 里并抛 TypeError，
    # 1.5 起改为没有 NA 就直接返回。seaborn-2389 修的就是这个问题，用
    # pandas 1.5.3 跑时 buggy 代码也能通过，题目会失去区分性（实测）。
    ("mwaskom/seaborn", "0.12"): [
        "numpy==1.23.5",
        "scipy==1.9.3",
        "pandas==1.4.4",
        "matplotlib==3.6.3",
        "statsmodels==0.13.5",
    ],
    # 0.13（2023-08）的依赖区间同样只有下界。按发布窗口钉到 pandas 2.0 /
    # matplotlib 3.7：pandas 2.1+ 对 MultiIndex/groupby 的改动会让 matrix 和
    # relational 的对照测试出现额外差异，matplotlib 3.8 改过 colorbar 接口。
    ("mwaskom/seaborn", "0.13"): [
        "numpy==1.23.5",
        "scipy==1.10.1",
        "pandas==2.0.3",
        "matplotlib==3.7.2",
        "statsmodels==0.14.0",
    ],
    # xarray 的 setup.cfg 只写了 numpy/pandas 的下界，pip 会装 numpy 2.x +
    # pandas 2.2 —— xarray 2022.x 用到 `numpy.core`、pandas 的旧索引类，直接
    # import 失败。按两个版本发布窗口分别钉在 numpy 1.23 / pandas 1.5。
    ("pydata/xarray", "2022.06"): ["numpy==1.23.5", "pandas==1.5.3"],
    ("pydata/xarray", "2022.09"): ["numpy==1.23.5", "pandas==1.5.3"],
    # sphinx 的 install_requires 只锁了 docutils 的上界（<0.18），其余
    # Jinja2/Pygments/alabaster 都是开区间。2025 年的 Jinja2 3.1.x 和行为
    # 有变化的 sphinxcontrib-* 会让 Sphinx 5.0 的构建测试成片失败。
    # 按 5.0.0 发布（2022-05）时的版本钉住。
    ("sphinx-doc/sphinx", "5.0"): [
        "Jinja2==3.1.2",
        # 必须 >=0.18。sphinx/util/docutils.py 在 docutils 0.17 上给 Node
        # 打了一个 `findall = iter(self.traverse(...))` 的兼容补丁；0.17 的
        # traverse 返回列表，迭代时插入新节点不会出事。0.18 原生的 findall
        # 才是惰性生成器 —— sphinx-10504 的 bug（KeyboardTransform 边遍历边
        # 插入 :kbd: 节点导致 IndexError）只有用 0.18 才复现。用 0.17.1 时
        # buggy 代码也能通过，题目直接失去区分性。
        "docutils==0.18.1",
        "Pygments==2.13.0",
        "alabaster==0.7.12",
        "babel==2.11.0",
        "snowballstemmer==2.2.0",
        "imagesize==1.4.1",
        "requests==2.28.1",
        "packaging==23.0",
        "sphinxcontrib-applehelp==1.0.2",
        "sphinxcontrib-devhelp==1.0.2",
        "sphinxcontrib-jsmath==1.0.1",
        "sphinxcontrib-htmlhelp==2.0.0",
        "sphinxcontrib-serializinghtml==1.1.5",
        "sphinxcontrib-qthelp==1.0.3",
        "importlib-metadata==5.0.0",
    ],
    ("sphinx-doc/sphinx", "5.1"): [
        "Jinja2==3.1.2",
        "docutils==0.18.1",
        "Pygments==2.13.0",
        "alabaster==0.7.12",
        "babel==2.11.0",
        "snowballstemmer==2.2.0",
        "imagesize==1.4.1",
        "requests==2.28.1",
        "packaging==23.0",
        "sphinxcontrib-applehelp==1.0.2",
        "sphinxcontrib-devhelp==1.0.2",
        "sphinxcontrib-jsmath==1.0.1",
        "sphinxcontrib-htmlhelp==2.0.0",
        "sphinxcontrib-serializinghtml==1.1.5",
        "sphinxcontrib-qthelp==1.0.3",
        "importlib-metadata==5.0.0",
    ],
    # 5.2/5.3 与 5.1 的依赖区间一致（docutils<0.20），共用同一组版本。
    ("sphinx-doc/sphinx", "5.2"): [
        "Jinja2==3.1.2", "docutils==0.18.1", "Pygments==2.13.0",
        "alabaster==0.7.12", "babel==2.11.0", "snowballstemmer==2.2.0",
        "imagesize==1.4.1", "requests==2.28.1", "packaging==23.0",
        "sphinxcontrib-applehelp==1.0.2", "sphinxcontrib-devhelp==1.0.2",
        "sphinxcontrib-jsmath==1.0.1", "sphinxcontrib-htmlhelp==2.0.0",
        "sphinxcontrib-serializinghtml==1.1.5", "sphinxcontrib-qthelp==1.0.3",
        "importlib-metadata==5.0.0",
    ],
    ("sphinx-doc/sphinx", "5.3"): [
        "Jinja2==3.1.2", "docutils==0.18.1", "Pygments==2.13.0",
        "alabaster==0.7.12", "babel==2.11.0", "snowballstemmer==2.2.0",
        "imagesize==1.4.1", "requests==2.28.1", "packaging==23.0",
        "sphinxcontrib-applehelp==1.0.2", "sphinxcontrib-devhelp==1.0.2",
        "sphinxcontrib-jsmath==1.0.1", "sphinxcontrib-htmlhelp==2.0.0",
        "sphinxcontrib-serializinghtml==1.1.5", "sphinxcontrib-qthelp==1.0.3",
        "importlib-metadata==5.0.0",
    ],
    # 6.2 起 docutils 上界到 <0.20；7.x 到 <0.21。按各自发布窗口钉。
    ("sphinx-doc/sphinx", "6.2"): [
        "Jinja2==3.1.2", "docutils==0.19", "Pygments==2.14.0",
        "alabaster==0.7.13", "babel==2.12.1", "snowballstemmer==2.2.0",
        "imagesize==1.4.1", "requests==2.28.1", "packaging==23.0",
        "sphinxcontrib-applehelp==1.0.4", "sphinxcontrib-devhelp==1.0.2",
        "sphinxcontrib-jsmath==1.0.1", "sphinxcontrib-htmlhelp==2.0.2",
        "sphinxcontrib-serializinghtml==1.1.7", "sphinxcontrib-qthelp==1.0.3",
        "importlib-metadata==5.0.0",
    ],
    ("sphinx-doc/sphinx", "7.1"): [
        "Jinja2==3.1.2", "docutils==0.20.1", "Pygments==2.15.1",
        "alabaster==0.7.13", "babel==2.12.1", "snowballstemmer==2.2.0",
        "imagesize==1.4.1", "requests==2.31.0", "packaging==23.1",
        "sphinxcontrib-applehelp==1.0.4", "sphinxcontrib-devhelp==1.0.2",
        "sphinxcontrib-jsmath==1.0.1", "sphinxcontrib-htmlhelp==2.0.6",
        "sphinxcontrib-serializinghtml==1.1.7", "sphinxcontrib-qthelp==1.0.3",
        "importlib-metadata==6.8.0",
    ],
    ("sphinx-doc/sphinx", "7.2"): [
        "Jinja2==3.1.2", "docutils==0.20.1", "Pygments==2.15.1",
        "alabaster==0.7.13", "babel==2.12.1", "snowballstemmer==2.2.0",
        "imagesize==1.4.1", "requests==2.31.0", "packaging==23.1",
        "sphinxcontrib-applehelp==1.0.4", "sphinxcontrib-devhelp==1.0.2",
        "sphinxcontrib-jsmath==1.0.1", "sphinxcontrib-htmlhelp==2.0.6",
        "sphinxcontrib-serializinghtml==1.1.7", "sphinxcontrib-qthelp==1.0.3",
        "importlib-metadata==6.8.0",
    ],
    # flask 2.3 只写了下界（Werkzeug>=2.2.2 / Jinja2>=3.0 / click>=8.0），
    # Werkzeug 3.x 换了 Request/Response 的一批内部实现，而且 flask 的
    # pytest 配置是 `filterwarnings = error` —— 新版依赖的弃用警告会直接
    # 变成测试失败。按 2.3.x 发布时的版本钉。
    ("pallets/flask", "2.3"): [
        "Werkzeug==2.3.7",
        "Jinja2==3.1.2",
        "click==8.1.7",
        "itsdangerous==2.1.2",
        "importlib-metadata==5.0.0",
        # flask/signals.py 直接 `from blinker import Namespace`。2.3 的
        # setup.py 漏写了这个依赖（2.3.2 起才补进 install_requires），
        # 不装的话整个 tests/conftest.py 导入失败，所有节点都对不上。
        "blinker==1.6.2",
    ],
    # flask 2.0/2.1 的 install_requires 全是下界，不钉会装到 Werkzeug 3.x /
    # Jinja2 3.1.x 之后的版本，内部 API 变化会让老测试成片失败。
    ("pallets/flask", "2.0"): [
        "Werkzeug==2.0.3", "Jinja2==3.0.3", "click==8.0.3",
        "itsdangerous==2.0.1", "asgiref==3.5.2", "python-dotenv==0.19.2",
    ],
    ("pallets/flask", "2.1"): [
        "Werkzeug==2.1.2", "Jinja2==3.1.2", "click==8.1.3",
        "itsdangerous==2.1.2", "asgiref==3.5.2", "python-dotenv==0.20.0",
    ],
    # pylint 的测试套件要求 astroid 与 pylint 版本严格配套（仓库自己的
    # requirements_test_min.txt 就把它钉在 2.11.2）。pip 按 setup.cfg 的
    # 区间会装 2.11.7，两者在部分节点行为上有差异，直接按仓库的钉法来。
    # pytest-benchmark / pytest-timeout 是 tests 里用到的 fixture 和标记；
    # 不装的话 `--strict-markers` 会直接报错。
    ("pylint-dev/pylint", "2.13"): [
        "astroid==2.11.2",
        "pytest-benchmark==4.0.0",
        "pytest-timeout==2.1.0",
        "gitpython==3.1.27",
        "tomlkit==0.11.4",
        # 和 pytest 6.0 的 more-itertools 同一类问题：2.13 的 base_commit
        # 里 option_manager_mixin.py 还 `import toml`，但 environment_setup
        # commit 之后的依赖清单已经删掉了它；按环境提交装出来就缺模块，
        # tests/conftest.py 导入失败，整批节点对不上。
        "toml==0.10.2",
        # 5613 的 tests/test_pylint_runners.py 还 `from py._path.local import
        # LocalPath`。pytest 7.4 自带的 `py.py` 是「pylib 消失后的垫片」，
        # 只有 py 包不存在时才会生效成模块，`py._path` 解析不了；装回真正的
        # py 1.11 后 `py/` 包优先，路径才存在。
        "py==1.11.0",
    ],
    ("pylint-dev/pylint", "2.14"): [
        "astroid==2.11.2",
        # 3.4.x 还在用 `py.io.TerminalWriter`，而 `py` 1.11 删掉了 py.io，
        # pytest 7 + pytest-benchmark 3.4 会在 session 初始化时
        # INTERNALERROR，整个文件一个节点都出不来。4.0 不再依赖 py。
        "pytest-benchmark==4.0.0",
        "pytest-timeout==2.1.0",
        "gitpython==3.1.27",
        "tomlkit==0.11.4",
        "py==1.11.0",
    ],
    # 2.15 起 requirements_test_min.txt 的 astroid 固定值是 2.12.13 /
    # 2.14.2 / 3.0.0a9，和 pylint 版本一一对应；测试里大量断言依赖 astroid
    # 的具体行为，不能让它按区间漂移。
    ("pylint-dev/pylint", "2.15"): [
        "astroid==2.12.13",
        "pytest-benchmark==4.0.0",
        "pytest-timeout==2.1.0",
        "gitpython==3.1.27",
        "tomlkit==0.11.4",
        "py==1.11.0",
    ],
    ("pylint-dev/pylint", "2.16"): [
        "astroid==2.14.2",
        "pytest-benchmark==4.0.0",
        "pytest-timeout==2.1.0",
        "gitpython==3.1.27",
        "tomlkit==0.11.4",
        "py==1.11.0",
    ],
    ("pylint-dev/pylint", "3.0"): [
        # 仓库自己钉的是 pre-release（3.0.0a9），要显式带上才能装上
        "astroid==3.0.0a9",
        "pytest-benchmark==4.0.0",
        "pytest-timeout==2.1.0",
        "gitpython==3.1.27",
        "tomlkit==0.11.4",
        "py==1.11.0",
    ],
}

# 个别 (repo, version) 必须换解释器才能和数据集的口径对齐。
PYTHON_TAG: dict[tuple[str, str], str] = {
    # flask 2.3 的 F2P 里有 `test_config_from_file_toml`：tomllib 是 3.11
    # 才有的标准库，3.9/3.10 上这条测试直接 skip，题目就失去了区分性。
    # 3.12 也不行：它把 pkgutil.get_loader 标成 DeprecationWarning，而
    # flask 的 setup.cfg 是 `filterwarnings = error`，test_blueprints 里
    # 57 个测试会集体报 ERROR，buggy 和 gold 都跑不出结果。官方镜像的
    # 基础就是 Miniconda3-py311，这里对齐到 3.11。
    ("pallets/flask", "2.3"): "3.11",
}

_PY_PATHS: dict[str, list[Path]] = {
    "3.9": [Path(r"C:\Users\demo\AppData\Local\Programs\Python\Python39\python.exe")],
    "3.11": [Path(r"D:\Python311\python.exe"),
             Path(r"C:\Users\demo\AppData\Local\Programs\Python\Python311\python.exe")],
    "3.12": [Path(r"C:\Users\demo\AppData\Local\Programs\Python\Python312\python.exe")],
}


def env_key(cand: Candidate) -> str:
    return f"{CLONE_NAME[cand.repo]}-{cand.version}"


def venv_dir(cand: Candidate, *, work: Path | None = None) -> Path:
    return (work or _WORK) / "envs" / env_key(cand)


def venv_python(cand: Candidate, *, work: Path | None = None) -> Path:
    base = venv_dir(cand, work=work)
    if os.name == "nt":
        return base / "Scripts" / "python.exe"
    return base / "bin" / "python"


def ensure_venv(cand: Candidate, *, work: Path | None = None, force: bool = False) -> Path:
    """建/复用环境，返回 venv 里的 python.exe。"""
    base = venv_dir(cand, work=work)
    py = venv_python(cand, work=work)
    python = find_python(python_tag(cand))
    # env.json 是最后一步写的 —— 用它当「装完了」的标记，而不是只看
    # python.exe：venv 建好后 pip install 失败会留下一个能启动但没依赖的
    # 半成品，只看 exe 会把坏环境当成好的复用。
    # 同时核对解释器：换了 Python 版本后旧 venv 不能复用。
    setup_commit = cand.env_setup_commit or cand.base_commit
    if py.exists() and (base / "env.json").exists() and not force:
        if (
            _recorded_tag(base) == python_tag(cand)
            and _recorded_template(base) == setup_commit
        ):
            return py

    if base.exists() and (force or py.exists()):
        # venv 里有只读文件（pip 的 dist-info / .exe），和 git pack 一样
        # 会让普通 rmtree 报 WinError 5。
        rmtree_force(base)
        if base.exists():
            raise RuntimeError(f"删不掉旧环境：{base}，请手动删除后重试")
    _run([str(python), "-m", "venv", str(base)], timeout=300)
    _run([str(py), "-m", "pip", "-q", "install", "--upgrade", "pip"], timeout=300)

    # 模板工作树：只用来解析依赖，装完就把被测包卸掉。
    # 用 environment_setup_commit 而不是 base_commit —— 这正是 SWE-bench
    # 官方建镜像的做法：PR 的 base 可能早于「依赖补全」的那个提交，
    # 按 base 的 setup 装会漏掉代码已经 import 的包。
    template = (work or _WORK) / "templates" / env_key(cand)
    if template.exists():
        rmtree_force(template)
    template.mkdir(parents=True)
    clone = ensure_clone(cand.repo, work=work)
    _git_archive_extract(clone, setup_commit, template)

    extra = INSTALL_EXTRAS.get(cand.repo)
    target = f".[{extra}]" if extra else "."
    _TMP.mkdir(parents=True, exist_ok=True)
    env = dict(
        os.environ,
        SETUPTOOLS_SCM_PRETEND_VERSION=_pep440(cand.version),
        TEMP=str(_TMP),
        TMP=str(_TMP),
        TMPDIR=str(_TMP),
    )

    def _install(*flags: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(py), "-m", "pip", "install", *flags, "-e", target],
            cwd=str(template),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=1800,
        )

    proc = _install()
    if proc.returncode != 0 and "build_editable" in (proc.stdout + proc.stderr):
        # pylint 2.15 的 pyproject 把构建期 setuptools 钉在 `~=62.6`，
        # 62.x 还没有 PEP 660 的 build_editable 钩子，pip 会直接拒绝
        # `-e` 安装。这里只在**构建阶段**换成新版 setuptools 并关掉构建
        # 隔离；运行时依赖仍由 pip 正常解析，被测仓库的 pyproject 不动。
        _run([str(py), "-m", "pip", "install", "-q", "setuptools>=64", "wheel"], timeout=600)
        proc = _install("--no-build-isolation")
    if proc.returncode != 0:
        raise RuntimeError(
            f"{env_key(cand)}: 安装依赖失败（{target}）\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}"
        )

    _run([str(py), "-m", "pip", "uninstall", "-y", PIP_NAME[cand.repo]], timeout=300)

    pins = PINS.get((cand.repo, cand.version))
    if pins:
        # 网络慢时 5 个科学栈 wheel（numpy/scipy/pandas/matplotlib/...）
        # 实测能跑 10 分钟以上，600s 会在下载中途被杀、留下没有 env.json
        # 的半成品。只装二进制 wheel，避免因为找不到 wheel 去源码编译。
        _run(
            [str(py), "-m", "pip", "install", "--only-binary=:all:", "-q", *pins],
            timeout=1800,
        )

    if cand.repo in NEEDS_RUNNER:
        _run([str(py), "-m", "pip", "install", "-q", _RUNNER_PYTEST], timeout=600)

    freeze = _run([str(py), "-m", "pip", "freeze"], timeout=120).stdout
    (base / "requirements.lock.txt").write_text(freeze, encoding="utf-8")
    # 用 json.dumps 而不是手拼：Windows 路径里的反斜杠会让手拼出来的
    # JSON 非法，`_recorded_python` 解析失败 → 每次都被当成半成品重建。
    (base / "env.json").write_text(
        json.dumps(
            {
                "repo": cand.repo,
                "version": cand.version,
                "tag": python_tag(cand),
                "python": str(python),
                "template_commit": setup_commit,
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    return py


def python_tag(cand: Candidate) -> str:
    return PYTHON_TAG.get((cand.repo, cand.version), "3.9")


def find_python(tag: str = "3.9") -> Path:
    override = os.environ.get("OPENCLAW_BENCH_PYTHON")
    if override:
        p = Path(override)
        if not p.exists():
            raise FileNotFoundError(f"OPENCLAW_BENCH_PYTHON 指向的文件不存在: {p}")
        return p
    for p in _PY_PATHS.get(tag, []):
        if p.exists():
            return p
    # 当前解释器正好是这个版本时直接用（项目本身跑在 3.12 上）
    if tag == f"{sys.version_info.major}.{sys.version_info.minor}":
        return Path(sys.executable)
    # 兜底：py launcher
    try:
        out = subprocess.run(
            ["py", f"-{tag}", "-c", "import sys; print(sys.executable)"],
            capture_output=True, text=True, timeout=30,
        )
        if out.returncode == 0:
            return Path(out.stdout.strip())
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    raise RuntimeError(
        f"找不到 Python {tag}。装一个，或设置 OPENCLAW_BENCH_PYTHON 指向可用的解释器。"
    )


def _recorded_template(base: Path) -> str | None:
    """这个环境是按哪个 commit 的 setup 文件装的依赖。

    `environment_setup_commit` 是每个实例自带的；同一个 (repo, version)
    在数据集里是同一个值，所以共享环境能对得上。老环境没记这一项就
    当作不匹配重建 —— 依赖装自哪个 commit 直接决定它缺不缺包。
    """
    try:
        return json.loads((base / "env.json").read_text(encoding="utf-8")).get(
            "template_commit"
        )
    except (OSError, ValueError):
        return None


def _recorded_tag(base: Path) -> str | None:
    """这个 venv 是用哪个 Python 小版本建的；半成品返回 None。

    优先读 env.json 的 tag；老环境没写 tag 时退回 `pyvenv.cfg` 的
    `version = 3.9.13` 行 —— 注意不能用 venv 里的 `sys.executable`，
    它指向 venv 自己，永远不等于用来建它的基础解释器。
    """
    try:
        meta = json.loads((base / "env.json").read_text(encoding="utf-8"))
        if meta.get("tag"):
            return meta["tag"]
    except (OSError, ValueError):
        pass
    try:
        for line in (base / "pyvenv.cfg").read_text(encoding="utf-8").splitlines():
            key, _, val = line.partition("=")
            if key.strip() == "version":
                return ".".join(val.strip().split(".")[:2])
    except OSError:
        pass
    return None


def _pep440(version: str) -> str:
    """数据集里写 7.2，setuptools_scm 需要 7.2.0 这种三段式。"""
    parts = version.split(".")
    while len(parts) < 3:
        parts.append("0")
    return ".".join(parts)


def _run(cmd: list[str], *, timeout: int = 120) -> subprocess.CompletedProcess:
    _TMP.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env={**os.environ, "TEMP": str(_TMP), "TMP": str(_TMP), "TMPDIR": str(_TMP)},
    )
    if proc.returncode != 0:
        raise RuntimeError(f"命令失败: {' '.join(cmd)}\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")
    return proc
