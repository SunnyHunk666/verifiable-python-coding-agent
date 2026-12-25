"""tasks.py 的单元测试 —— 验证判分器与 setup 的正确性。

判分器是 eval 的「尺子」，尺子本身错了，完成率就是噪音。
所以这里专门验证每个 grade 在「正确 / 错误」两种终态下都能给出正确结论。
"""

from tasks import TASKS, get_task


# ---------------------------------------------------------------------------
# 任务集元数据
# ---------------------------------------------------------------------------

def test_tasks_non_empty_and_unique_ids():
    ids = [t.id for t in TASKS]
    assert len(ids) == len(set(ids))
    assert len(TASKS) >= 5


def test_get_task():
    assert get_task("fix_readme_typo") is not None
    assert get_task("no_such_task") is None


def test_difficulties_covered():
    diffs = {t.difficulty for t in TASKS}
    assert "easy" in diffs and "medium" in diffs and "hard" in diffs


# ---------------------------------------------------------------------------
# fix_readme_typo（file-edit / easy）
# ---------------------------------------------------------------------------

def test_grade_typo_pass(tmp_path):
    t = get_task("fix_readme_typo")
    t.setup(tmp_path)
    (tmp_path / "README.md").write_text("Welcome to OpenClaw!", encoding="utf-8")
    passed, reason = t.grade(tmp_path, "")
    assert passed, reason


def test_grade_typo_fail_still_wrong(tmp_path):
    t = get_task("fix_readme_typo")
    t.setup(tmp_path)
    # 保持初始错误态，不应判过
    passed, _ = t.grade(tmp_path, "")
    assert passed is False


# ---------------------------------------------------------------------------
# add_util_add（code-gen / easy）
# ---------------------------------------------------------------------------

def test_grade_add_pass(tmp_path):
    t = get_task("add_util_add")
    t.setup(tmp_path)
    (tmp_path / "utils.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    passed, reason = t.grade(tmp_path, "")
    assert passed, reason


def test_grade_add_fail(tmp_path):
    t = get_task("add_util_add")
    t.setup(tmp_path)
    passed, _ = t.grade(tmp_path, "")
    assert passed is False


# ---------------------------------------------------------------------------
# fix_empty_line_parse（debug / medium）
# ---------------------------------------------------------------------------

def test_grade_fix_parse_fail_on_buggy(tmp_path):
    t = get_task("fix_empty_line_parse")
    t.setup(tmp_path)
    # 初始 buggy 版本：空行会崩
    passed, reason = t.grade(tmp_path, "")
    assert passed is False
    assert "空行" in reason or "崩溃" in reason


def test_grade_fix_parse_pass_after_fix(tmp_path):
    t = get_task("fix_empty_line_parse")
    t.setup(tmp_path)
    fixed = '''\
def parse_line(line):
    fields = line.strip().split(",")
    return fields[0], int(fields[1])

def summarize(path):
    result = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                result.append(parse_line(line))
    return result
'''
    (tmp_path / "script.py").write_text(fixed, encoding="utf-8")
    passed, reason = t.grade(tmp_path, "")
    assert passed, reason


# ---------------------------------------------------------------------------
# rename_function_callers（multi-step / hard）
# ---------------------------------------------------------------------------

def test_grade_rename_pass(tmp_path):
    t = get_task("rename_function_callers")
    t.setup(tmp_path)
    (tmp_path / "a.py").write_text("def new_name():\n    return 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text(
        "from a import new_name\nprint(new_name())\n", encoding="utf-8"
    )
    passed, reason = t.grade(tmp_path, "")
    assert passed, reason


def test_grade_rename_fail_incomplete(tmp_path):
    t = get_task("rename_function_callers")
    t.setup(tmp_path)
    # 只改了 a.py，没同步 b.py → 应判失败
    (tmp_path / "a.py").write_text("def new_name():\n    return 1\n", encoding="utf-8")
    passed, reason = t.grade(tmp_path, "")
    assert passed is False
    assert "b.py" in reason


# ---------------------------------------------------------------------------
# locate_error_from_log（retrieval / medium）
# ---------------------------------------------------------------------------

def test_grade_locate_error_pass(tmp_path):
    t = get_task("locate_error_from_log")
    t.setup(tmp_path)
    out = "根本原因是 database connection refused，服务连不上数据库。"
    passed, reason = t.grade(tmp_path, out)
    assert passed, reason


def test_grade_locate_error_fail(tmp_path):
    t = get_task("locate_error_from_log")
    t.setup(tmp_path)
    passed, _ = t.grade(tmp_path, "不知道，可能重启一下就好了。")
    assert passed is False
