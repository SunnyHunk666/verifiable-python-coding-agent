"""Agent 评测任务集 —— 每个任务：造初始状态 → 给 goal → 判最终结果。

一个任务的最小单元：
  - goal   自然语言指令（agent 的输入）
  - setup  在沙盒目录里造初始状态（文件/目录）
  - grade  确定性判分器，返回 (passed, reason)

grade 的第二个参数是 agent 的最终文本输出（用于检索/问答类任务）；
文件操作类任务则读沙盒目录的最终文件状态。两者都不依赖 LLM，
因此判分器本身可以用假数据单测（见 test_tasks.py）。

run_eval.py 负责：为每个任务建独立沙盒 → 调 setup → 跑 agent → 调 grade。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass
class Task:
    id: str
    goal: str
    setup: Callable[[Path], None]
    grade: Callable[[Path, str], tuple[bool, str]]
    difficulty: str = "medium"     # easy / medium / hard
    skill: str = "file-edit"       # 能力维度：file-edit / code-gen / debug / retrieval / multi-step
    source: str = "handwritten"    # 任务来源：handwritten / swe-bench

    def to_meta(self) -> dict:
        return {"difficulty": self.difficulty, "skill": self.skill, "source": self.source}


# ---------------------------------------------------------------------------
# 判分器与 setup（全部确定性，可单测）
# ---------------------------------------------------------------------------

def _grade_fix_typo(d: Path, _out: str) -> tuple[bool, str]:
    readme = d / "README.md"
    if not readme.exists():
        return False, "README.md 不存在"
    text = readme.read_text(encoding="utf-8")
    if "OpenClwa" in text:
        return False, "仍含拼写错误 OpenClwa"
    if "OpenClaw" not in text:
        return False, "未出现正确拼写 OpenClaw"
    return True, "拼写已修正为 OpenClaw"


def _grade_add_function(d: Path, _out: str) -> tuple[bool, str]:
    utils = d / "utils.py"
    if not utils.exists():
        return False, "utils.py 不存在"
    src = utils.read_text(encoding="utf-8")
    if "def add" not in src:
        return False, "未定义 add 函数"
    ns: dict = {}
    try:
        exec(src, ns)
    except Exception as e:
        return False, f"utils.py 无法执行: {e}"
    add = ns.get("add")
    if not callable(add):
        return False, "add 不是可调用函数"
    try:
        if add(2, 3) != 5:
            return False, f"add(2, 3) 返回 {add(2, 3)!r}，期望 5"
    except Exception as e:
        return False, f"add(2, 3) 调用出错: {e}"
    return True, "add(2, 3) == 5"


BUGGY_SCRIPT = '''\
def parse_line(line):
    fields = line.strip().split(",")
    return fields[0], int(fields[1])

def summarize(path):
    result = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            result.append(parse_line(line))
    return result
'''


# ---------------------------------------------------------------------------
# 测试驱动任务：给 agent 一份**能跑的失败测试**，它得靠跑测试拿到反馈
# ---------------------------------------------------------------------------
#
# 与上面 fix_empty_line_parse 的区别，正是这个项目要证明的那件事：
#
#   fix_empty_line_parse  —— 判据在 grade 里，agent 看不到。它只能读代码猜
#                            「空行该怎么处理」，猜完不知道对不对就收工。
#                            这是「盲改」，测的是猜测能力。
#   fix_add_with_tests    —— 判据在沙盒的 test_calc.py 里，agent 跑一次
#                            run_tests 就能看到 `assert add(2,3) == 5` 失败。
#                            它能迭代到绿，而不是猜。
#
# 两者判分口径完全一致（grade 只读最终文件状态），可以直接对比通过率 ——
# 这就是「测试驱动是否真的带来提升」的对照实验。

TEST_ADD_PY = '''\
from calc import add


def test_add_positive():
    assert add(2, 3) == 5


def test_add_negative():
    assert add(-1, 1) == 0


def test_add_zero():
    assert add(0, 0) == 0
'''

BUGGY_CALC_PY = '''\
def add(a, b):
    return a - b
'''


def _setup_fix_add_tests(d: Path) -> None:
    (d / "calc.py").write_text(BUGGY_CALC_PY, encoding="utf-8")
    (d / "test_calc.py").write_text(TEST_ADD_PY, encoding="utf-8")


def _grade_fix_add_tests(d: Path, _out: str) -> tuple[bool, str]:
    """判分与测试同口径 —— 但判分器在沙盒外，agent 只能靠测试拿反馈。"""
    calc = d / "calc.py"
    if not calc.exists():
        return False, "calc.py 不存在"
    ns: dict = {}
    try:
        exec(calc.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"calc.py 无法执行: {e}"
    add = ns.get("add")
    if not callable(add):
        return False, "add 不是可调用函数"
    for args, want in [((2, 3), 5), ((-1, 1), 0), ((0, 0), 0)]:
        try:
            got = add(*args)
        except Exception as e:
            return False, f"add{args} 抛异常: {e}"
        if got != want:
            return False, f"add{args} == {got!r}，期望 {want!r}"
    return True, "add 三个用例全部通过"


def _setup_fix_parse(d: Path) -> None:
    (d / "script.py").write_text(BUGGY_SCRIPT, encoding="utf-8")
    (d / "data.csv").write_text("a,1\n\nb,2\n", encoding="utf-8")


def _grade_fix_parse(d: Path, _out: str) -> tuple[bool, str]:
    script = d / "script.py"
    data = d / "data.csv"
    if not script.exists():
        return False, "script.py 不存在"
    ns: dict = {}
    try:
        exec(script.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"script.py 无法执行: {e}"
    if not data.exists():
        return False, "data.csv 不存在（agent 可能误删了）"
    try:
        result = ns["summarize"](str(data))
    except Exception as e:
        return False, f"summarize 遇到空行仍崩溃: {e}"
    return True, f"summarize 正确处理空行: {result!r}"


def _setup_rename(d: Path) -> None:
    (d / "a.py").write_text("def old_name():\n    return 1\n", encoding="utf-8")
    (d / "b.py").write_text(
        "from a import old_name\nprint(old_name())\n", encoding="utf-8"
    )


def _grade_rename(d: Path, _out: str) -> tuple[bool, str]:
    a = d / "a.py"
    b = d / "b.py"
    if not (a.exists() and b.exists()):
        return False, "a.py 或 b.py 不存在"
    a_src = a.read_text(encoding="utf-8")
    b_src = b.read_text(encoding="utf-8")
    if "def old_name" in a_src:
        return False, "a.py 仍保留旧函数名 old_name"
    if "old_name(" in b_src:
        return False, "b.py 调用点未同步改为 new_name"
    if "def new_name" not in a_src:
        return False, "a.py 未定义 new_name"
    if "new_name(" not in b_src:
        return False, "b.py 未调用 new_name"
    return True, "函数已重命名为 new_name 且调用点已同步"


LOG_TEXT = '''\
2026-08-30 10:00:01 INFO  server started
2026-08-30 10:00:05 ERROR failed to connect to database: connection refused
2026-08-30 10:00:06 WARN  retrying in 5s
2026-08-30 10:00:11 ERROR database still unavailable
'''


def _setup_locate_error(d: Path) -> None:
    (d / "app.log").write_text(LOG_TEXT, encoding="utf-8")


def _grade_locate_error(d: Path, out: str) -> tuple[bool, str]:
    if not (d / "app.log").exists():
        return False, "app.log 不存在"
    low = out.lower()
    for kw in ("database", "connection refused", "数据库", "连接失败"):
        if kw in low:
            return True, f"定位到错误原因（命中关键词 {kw!r}）"
    return False, "未定位到数据库连接失败的根本原因"


# ---------------------------------------------------------------------------
# 任务集
# ---------------------------------------------------------------------------

TASKS: list[Task] = [
    Task(
        id="fix_readme_typo",
        goal="把 README.md 里的拼写错误 OpenClwa 全部改成 OpenClaw",
        setup=lambda d: (d / "README.md").write_text(
            "Welcome to OpenClwa!\n", encoding="utf-8"
        ),
        grade=_grade_fix_typo,
        difficulty="easy",
        skill="file-edit",
    ),
    Task(
        id="add_util_add",
        goal="在 utils.py 里新增一个函数 add(a, b)，返回 a+b",
        setup=lambda d: (d / "utils.py").write_text("# utils\n", encoding="utf-8"),
        grade=_grade_add_function,
        difficulty="easy",
        skill="code-gen",
    ),
    Task(
        id="fix_empty_line_parse",
        goal="script.py 的 summarize 遇到 data.csv 里的空行会崩，修好它（空行应跳过）",
        setup=_setup_fix_parse,
        grade=_grade_fix_parse,
        difficulty="medium",
        skill="debug",
    ),
    Task(
        id="fix_add_with_tests",
        goal="calc.py 里的 add 结果不对，跑测试看看哪里错了并修好它",
        setup=_setup_fix_add_tests,
        grade=_grade_fix_add_tests,
        difficulty="easy",
        skill="debug",
        source="test-driven",
    ),
    Task(
        id="rename_function_callers",
        goal="把 a.py 里的 old_name 重命名为 new_name，并同步更新 b.py 里的调用",
        setup=_setup_rename,
        grade=_grade_rename,
        difficulty="hard",
        skill="multi-step",
    ),
    Task(
        id="locate_error_from_log",
        goal="读 app.log，找出服务报错的根本原因，并简要说明",
        setup=_setup_locate_error,
        grade=_grade_locate_error,
        difficulty="medium",
        skill="retrieval",
    ),
]


def get_task(task_id: str) -> Task | None:
    for t in TASKS:
        if t.id == task_id:
            return t
    return None


# ---------------------------------------------------------------------------
# 测试驱动：把测试文件放进沙盒，并把沙盒变成 git 仓库
# ---------------------------------------------------------------------------

# 判分器验证的是**最终文件状态**（grade 读沙盒目录），所以只要 setup 把测试
# 写进沙盒，agent 就能自己跑它们拿到反馈 —— 判分逻辑一行都不用改。
#
# 为什么必须 git init（踩过，是个静默失效）：
#   tools/verification/verify.py 的 changed_files() 靠 `git status --porcelain` 找改动文件。
#   沙盒是 TemporaryDirectory，**不是 git 仓库** → 返回 [] →
#   verify_changes 判定「没有检测到改动」→ 整个 run_tests 空转返回
#   「没有可验证的改动」。agent 跑了测试却什么都看不到，而没有任何报错。
#   这类失败最贵：功能看起来接好了，实际一次都没生效。
#   判别测试见 tools/tests/test_run_tests.py::TestNonGitWorkspace。
def make_git_workspace(sandbox: Path) -> None:
    """把沙盒初始化成 git 仓库，并把**当前内容**存为基线提交。

    基线提交必须包含 setup 造出来的文件（`git add -A`），否则 agent 的修改
    会被算进基线、diff 里看不到 —— 那样 run_tests 依然选不出该跑哪些文件。
    """
    import subprocess

    def _git(*args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=str(sandbox),
            capture_output=True, text=True, timeout=30,
        )

    _git("init", "-q")
    # 提交要能成功就得有身份。不改全局配置 —— 只在本地仓库里设。
    _git("config", "user.email", "eval@openclaw.local")
    _git("config", "user.name", "openclaw-eval")
    _git("add", "-A")
    _git("commit", "-q", "-m", "baseline")


def test_file(name: str, body: str) -> Callable[[Path], None]:
    """生成一个把测试文件写进沙盒的 setup 片段。

    用法：setup 里先造业务代码，再调 test_file(...)(d) 放测试。
    """
    def _setup(d: Path) -> None:
        target = d / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")

    return _setup
