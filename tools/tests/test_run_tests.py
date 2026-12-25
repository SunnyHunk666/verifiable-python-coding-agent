"""测试驱动反馈循环的测试。

分四组：
  1. VerifyLedger —— 判据账本的判定逻辑
  2. run_tests 工具 —— 中途跑验证的输出与记账
  3. 收工闸门 —— 只拦一次、放行路径、非 git 环境
  4. 沙盒准备 —— 非 git 工作区这个静默失效的回归锁

第 4 组最重要：那一组锁住的是「功能看起来接好了、实际一次都没生效」
那类失败 —— 没有报错，只是永远拿不到反馈。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tools.verification.run_tests import (
    RUN_TESTS_TIMEOUT,
    VerifyLedger,
    _parse_paths,
    make_run_tests_tool,
)


def _git_repo(path: Path) -> Path:
    """建一个真 git 仓库并提交当前内容。"""
    def g(*a):
        subprocess.run(["git", *a], cwd=str(path), capture_output=True,
                       text=True, timeout=30)
    g("init", "-q")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    g("add", "-A")
    g("commit", "-q", "-m", "baseline")
    return path


# ===========================================================================
# 1. VerifyLedger
# ===========================================================================

class TestVerifyLedger:
    def test_fresh_ledger_needs_nothing(self):
        """全新账本不该要求验证 —— 什么都没改的时候催人跑测试是噪声。"""
        assert not VerifyLedger().needs_verification()

    def test_write_marks_dirty(self):
        led = VerifyLedger()
        led.note_mutation("write", {"path": "a.py"})
        assert led.needs_verification()

    def test_edit_marks_dirty(self):
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        assert led.needs_verification()

    def test_readonly_bash_is_not_a_mutation(self):
        """只读命令不算改动 —— 否则 agent 看一眼文件就被要求跑测试。"""
        led = VerifyLedger()
        for cmd in ("ls -la", "cat a.py", "git status", "git diff HEAD",
                    "pwd", "grep -r foo .", "python --version"):
            led.note_mutation("bash", {"command": cmd})
        assert not led.dirty

    def test_mutating_bash_is_a_mutation(self):
        """判错方向安全，但仍要抓住明显的写操作。"""
        for cmd in ("rm a.py", "mv a b", "python fix.py",
                    "pip install foo", "git commit -m x", "sed -i s/a/b/ f"):
            led = VerifyLedger()
            led.note_mutation("bash", {"command": cmd})
            assert led.dirty, f"应判为改动: {cmd}"

    def test_redirect_is_a_mutation_even_with_readonly_first_word(self):
        """`echo x > a.py` 首词是 echo（只读表里），但它确实在写文件。

        只看首词会漏掉这一类 —— 而 agent 用重定向写文件很常见。
        """
        for cmd in ("echo x > a.py", "cat a > b.py", "ls > listing.txt"):
            led = VerifyLedger()
            led.note_mutation("bash", {"command": cmd})
            assert led.dirty, f"重定向应判为改动: {cmd}"

    def test_read_tool_does_not_dirty(self):
        """read/grep 是工具级调用，不是 bash —— 不该弄脏账本。"""
        led = VerifyLedger()
        led.note_mutation("read", {"path": "a.py"})
        led.note_mutation("grep", {"pattern": "x"})
        assert not led.dirty

    def test_green_verification_clears_dirty(self):
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        led.note_verification(True)
        assert not led.dirty
        assert led.ever_green
        assert not led.needs_verification()

    def test_failed_verification_keeps_dirty(self):
        """验证失败不算通过 —— 不能把「跑过一次」当成「验证过了」。"""
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        led.note_verification(False)
        assert led.dirty
        assert not led.ever_green
        assert led.needs_verification()

    def test_mutation_after_green_re_arms(self):
        """绿过之后又改了一笔 → 必须重新验证。"""
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        led.note_verification(True)
        assert not led.needs_verification()
        led.note_mutation("edit", {"path": "b.py"})
        assert led.needs_verification()

    def test_nudged_flag_stops_repeat_nagging(self):
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        led.nudged = True
        assert not led.needs_verification()

    def test_bash_pytest_success_counts_as_verified(self):
        """agent 常用 bash 手敲 pytest —— 那也算验证过了。

        不认这条的话，agent 明明跑绿了、闸门却说「你还没验证」，
        是一条**说谎**的系统消息，比不说更坏。
        """
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "calc.py"})
        led.note_bash_result(
            "python -m pytest test_calc.py -q",
            '{"stdout": "3 passed in 0.02s", "stderr": "", "exit_code": 0}',
        )
        assert not led.dirty and led.ever_green

    def test_bash_test_failure_does_not_count(self):
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "calc.py"})
        led.note_bash_result(
            "pytest -q",
            '{"stdout": "1 failed", "stderr": "", "exit_code": 1}',
        )
        assert led.dirty and not led.ever_green

    def test_bash_with_zero_tests_does_not_count(self):
        """退出码 0 但一条测试都没跑 —— 没有行为被验证。"""
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "calc.py"})
        led.note_bash_result(
            "pytest -q -k nothing_matches",
            '{"stdout": "no tests ran in 0.01s", "stderr": "", "exit_code": 0}',
        )
        assert led.dirty and not led.ever_green

    def test_non_test_bash_success_does_not_count(self):
        """`python fix.py` 退出码 0 不代表验证过了 —— 无法判断它做了什么。"""
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "calc.py"})
        led.note_bash_result("python fix.py", '{"stdout": "ok", "exit_code": 0}')
        assert led.dirty and not led.ever_green

    @pytest.mark.parametrize("command", [
        "pytest --collect-only",
        "pytest --collect-only -q",
        "python -m pytest --collect-only",
        "pytest --co -q",
        "pytest --version",
        "pytest -V",
        "pytest --fixtures",
        # 引号不改变参数含义，不能靠加引号绕过。
        "pytest \"--collect-only\"",
        "python -m pytest '--version'",
        "pytest \"-V\"",
    ])
    def test_non_executing_test_command_does_not_count(self, command):
        """只收集/只打印元信息 ≠ 验证。

        `pytest --collect-only` 退出码 0、输出 "collected 5 items"，
        但一条测试体都没执行；记成绿会让闸门放行一个没验证的改动。
        """
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "calc.py"})
        led.note_bash_result(
            command,
            '{"stdout": "collected 5 items", "stderr": "", "exit_code": 0}',
        )
        assert led.dirty
        assert not led.ever_green
        assert led.green_scope == "none"

    def test_pytest_verbose_still_counts(self):
        """`-v` 是 verbose，不是 version；修 collect-only 不能误伤它。"""
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "calc.py"})
        led.note_bash_result(
            "pytest -v",
            '{"stdout": "3 passed in 0.02s", "exit_code": 0}',
        )
        assert not led.dirty and led.ever_green

    def test_test_file_named_collect_only_still_counts(self):
        """路径里带 collect_only 的普通测试文件不能被误判成 --collect-only。"""
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "calc.py"})
        led.note_bash_result(
            "pytest -q tests/test_collect_only.py",
            '{"stdout": "3 passed in 0.02s", "exit_code": 0}',
        )
        assert not led.dirty and led.ever_green

    def test_malformed_bash_content_is_ignored(self):
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "calc.py"})
        led.note_bash_result("pytest -q", "not json at all")
        assert led.dirty and not led.ever_green

    # ---- 绿信号来源（P2-9）：只记录，不改变放行判断 ----

    @pytest.mark.parametrize("command,expected", [
        ("python -m pytest -q", "full"),
        ("pytest -q", "full"),
        ("npm test", "full"),
        ("npm run test", "full"),
        ("go test ./...", "full"),
        ("bundle exec rspec", "full"),
        ("python -m pytest -q tests/test_calc.py", "targeted"),
        ("pytest -q calc.py", "targeted"),
        ("python -m pytest -q -k add", "targeted"),
    ])
    def test_green_scope_is_recorded_from_command(self, command, expected):
        """ever_green 说不了「绿的是不是全量」，green_scope 说得了。

        判不准时算定向（保守）—— 这条锁住的是**不虚报全量**。
        """
        led = VerifyLedger()
        led.note_bash_result(command, '{"stdout": "3 passed", "exit_code": 0}')
        assert led.ever_green
        assert led.green_scope == expected

    def test_green_scope_full_wins_over_targeted(self):
        """先定向后全量 → 最强证据是 full；反过来也是 full。"""
        led = VerifyLedger()
        led.note_verification(True, scope="targeted")
        led.note_verification(True, scope="full")
        assert led.green_scope == "full"

        led2 = VerifyLedger()
        led2.note_verification(True, scope="full")
        led2.note_verification(True, scope="targeted")
        assert led2.green_scope == "full"

    def test_green_scope_none_without_green(self):
        led = VerifyLedger()
        led.note_verification(False, scope="full")
        assert led.green_scope == "none"

    def test_failed_verification_records_no_evidence(self):
        """失败不记来源 —— 否则 green_scope 会把一次红当成绿。"""
        led = VerifyLedger()
        led.note_verification(False, scope="full")
        assert led.green_evidence == []

    def test_mutation_invalidates_previous_green_evidence(self):
        """改了又不再验证 → 之前的绿不能代表当前代码。

        ever_green 保持不变（闸门的终止分类口径，不改行为）；
        清掉的只是测量字段，否则「先跑基线全绿、改完不验证」会被
        报告记成「做过全量验证」。
        """
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        led.note_verification(True, scope="full")
        assert led.green_scope == "full"
        led.note_mutation("edit", {"path": "b.py"})
        assert led.green_scope == "none"
        assert led.ever_green        # 闸门口径没变


# ===========================================================================
# 2. run_tests 工具
# ===========================================================================

class TestRunTestsTool:
    @pytest.fixture
    def repo(self, tmp_path):
        (tmp_path / "calc.py").write_text(
            "def add(a, b):\n    return a - b\n", encoding="utf-8")
        (tmp_path / "test_calc.py").write_text(
            "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
            encoding="utf-8")
        return _git_repo(tmp_path)

    def test_failing_test_reports_failure_with_output(self, repo):
        """核心：失败时必须把断言原文给出来。

        只说「失败了」等于没说 —— agent 要看到 `assert -1 == 5`
        才知道该改什么。
        """
        (repo / "calc.py").write_text(
            "def add(a, b):\n    return a - b\n", encoding="utf-8")
        out = make_run_tests_tool(repo).execute(paths="")
        assert "[验证失败]" in out
        assert "assert" in out or "AssertionError" in out

    def test_unchanged_test_file_is_still_run(self, repo):
        """修 bug 时测试文件**没有改动** —— 定向命令会漏掉它并假绿。

        这是本组最重要的一条：`python -m pytest -q calc.py`（只带实现文件）
        pytest 收不到测试、退出码 5、被当通过 —— agent 看到「验证通过」
        就收工，而测试一次都没跑。留空参数必须是「跑全套」。
        """
        # 只改实现，不动 test_calc.py（它在基线提交里）
        (repo / "calc.py").write_text(
            "def add(a, b):\n    return a - b\n", encoding="utf-8")
        out = make_run_tests_tool(repo).execute(paths="")
        assert "python -m pytest -q" in out, f"应跑整个套件: {out}"
        assert "[验证失败]" in out, f"未跑到的测试 = 假绿: {out}"

    def test_ledger_not_green_when_suite_actually_fails(self, repo):
        """假绿的直接后果：账本被误标为绿，闸门就放行了。"""
        (repo / "calc.py").write_text(
            "def add(a, b):\n    return a - b\n", encoding="utf-8")
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "calc.py"})
        make_run_tests_tool(repo, led).execute(paths="")
        assert not led.ever_green

    def test_fix_turns_it_green(self, repo):
        (repo / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n", encoding="utf-8")
        assert "[验证通过]" in make_run_tests_tool(repo).execute(paths="")

    def test_tool_is_exclusive(self, repo):
        """Project tests can change files and verification state."""
        assert make_run_tests_tool(repo).parallelism == "exclusive"

    def test_tool_has_its_own_timeout_budget(self, repo):
        """必须自带预算，否则 executor 的 30s 会先砍掉它。

        超时抛的是 TimeoutError，agent 看到「工具超时」而不是「测试失败」——
        反馈循环拿到的信号就是错的。
        """
        tool = make_run_tests_tool(repo)
        assert tool.timeout and tool.timeout > 30
        assert tool.timeout > RUN_TESTS_TIMEOUT   # 要留收尾余量

    def test_ledger_goes_green_on_pass(self, repo):
        (repo / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n", encoding="utf-8")
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "calc.py"})
        make_run_tests_tool(repo, led).execute(paths="")
        assert led.ever_green and not led.dirty

    def test_ledger_stays_dirty_on_failure(self, repo):
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "calc.py"})
        make_run_tests_tool(repo, led).execute(paths="")
        assert led.dirty and not led.ever_green

    def test_explicit_paths_accepted(self, repo):
        out = make_run_tests_tool(repo).execute(paths="calc.py")
        assert "calc.py" in out

    def test_no_paths_marks_full_scope(self, repo):
        """留空 = 全量套件 → 绿信号来源必须是 full。"""
        (repo / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n", encoding="utf-8")
        led = VerifyLedger()
        out = make_run_tests_tool(repo, led).execute(paths="")
        assert out.metadata["verify_scope"] == "full"
        assert led.green_scope == "full"

    def test_explicit_paths_mark_targeted_scope(self, repo):
        """指定文件 = 定向 → 不能冒充全量验证。"""
        (repo / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n", encoding="utf-8")
        led = VerifyLedger()
        out = make_run_tests_tool(repo, led).execute(paths="test_calc.py")
        assert out.metadata["verify_scope"] == "targeted"
        assert led.green_scope == "targeted"

    def test_extra_arguments_swallowed(self, repo):
        """模型会自造参数；抛 TypeError 会被 LoopGuard 判成死循环。"""
        assert make_run_tests_tool(repo).execute(
            paths="", unrelated={"x": 1}) is not None

    def test_output_has_no_unencodable_symbols(self, repo):
        """Windows 控制台是 GBK，ToolCallNode 会 print 工具结果 ——
        一个编码不出来的字符就让整个 agent loop 抛 UnicodeEncodeError。

        踩过：最早用了 ✅/❌，实测直接崩。
        """
        for text in (make_run_tests_tool(repo).execute(paths=""),):
            text.encode("gbk")   # 编不出来就抛异常


class TestParsePaths:
    def test_empty(self):
        assert _parse_paths("") == []
        assert _parse_paths(None) == []

    def test_spaces(self):
        assert _parse_paths("a.py b.py") == ["a.py", "b.py"]

    def test_commas(self):
        """模型有时会给逗号分隔。"""
        assert _parse_paths("a.py,b.py") == ["a.py", "b.py"]

    def test_json_array(self):
        """有时会给 JSON 数组字符串。"""
        assert _parse_paths('["a.py", "b.py"]') == ["a.py", "b.py"]

    def test_quoted_parameterized_node(self):
        node = "test_calc.py::test_value[alpha, beta]"
        assert _parse_paths(f'"{node}" test_calc.py::test_other') == [node, "test_calc.py::test_other"]


def test_run_tests_executes_exact_node_and_caches_by_node(tmp_path, monkeypatch):
    import os
    import shlex
    import sys

    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""))
    test = tmp_path / "test_sample.py"
    test.write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('value', [1], ids=['alpha, beta'])\n"
        "def test_pass(value):\n    assert value == 1\n"
        "def test_fail():\n    assert False\n", encoding="utf-8",
    )
    tool = make_run_tests_tool(tmp_path, VerifyLedger(), reuse=True, bind_workspace=True)
    selected = "test_sample.py::test_pass[alpha, beta]"
    passed = tool.execute(paths=f'"{selected}"')
    assert passed.metadata["test_ok"] and passed.metadata["verify_scope"] == "targeted"
    commands = passed.metadata["verification"]["commands"]
    assert shlex.split(commands[0]["command"])[-1] == "test_sample.py"
    assert shlex.split(commands[1]["command"])[-1] == selected
    assert tool.execute(paths=[str(test) + "::test_pass[alpha, beta]"]).metadata["verification_reused"]
    failed = tool.execute(paths=["test_sample.py::test_fail"])
    assert not failed.metadata["verification_reused"]
    assert failed.metadata["tests_ran"] and not failed.metadata["test_ok"]


# ===========================================================================
# 3. 收工闸门
# ===========================================================================

class TestGoalGate:
    @pytest.fixture
    def repo(self, tmp_path):
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        return _git_repo(tmp_path)

    def _goal(self, root, ledger):
        from agent.create_agent import GoalState, make_goal_complete_tool
        g = GoalState(text="do the thing", active=True)
        return g, make_goal_complete_tool(g, root, ledger)

    def test_refuses_once_when_dirty_and_unverified(self, repo):
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        g, tool = self._goal(repo, led)
        out = tool.execute()
        assert "run_tests" in out
        assert g.active, "第一次应拒绝收工"

    def test_second_call_yields(self, repo):
        """只拦一次 —— 硬拦会让 agent 在「收不了工」和「再跑一次同样的
        验证」之间无限循环，直到耗尽 max_iterations。那比没验证更糟：
        把「可能没验证」换成了「必然超时没结果」。"""
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        g, tool = self._goal(repo, led)
        tool.execute()
        tool.execute()
        assert not g.active, "第二次应放行"

    def test_no_gate_when_nothing_changed(self, repo):
        """纯问答目标不该被要求跑测试。"""
        g, tool = self._goal(repo, VerifyLedger())
        tool.execute()
        assert not g.active

    def test_no_gate_after_green_run(self, repo):
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        led.note_verification(True)
        g, tool = self._goal(repo, led)
        tool.execute()
        assert not g.active, "验证过了就该直接放行"

    def test_no_ledger_still_works(self, repo):
        """不传账本时退化成旧行为，不能崩。"""
        from agent.create_agent import GoalState, make_goal_complete_tool
        g = GoalState(text="x", active=True)
        make_goal_complete_tool(g, repo).execute()
        assert not g.active

    def test_inactive_goal_is_noop(self, repo):
        from agent.create_agent import GoalState, make_goal_complete_tool
        g = GoalState(text=None, active=False)
        assert "No active goal" in make_goal_complete_tool(g, repo).execute()


# ===========================================================================
# 3b. 终止分类 —— 「收工」和「未验证的收工」必须分开
# ===========================================================================

class TestGoalOutcome:
    """outcome 决定这个任务在统计里算什么。

    混在一起的两个后果方向相反：done_unverified 记成 done 会高估成功率，
    记成失败会低估模型能力。所以它必须是独立的一档。
    """

    @pytest.fixture
    def repo(self, tmp_path):
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        return _git_repo(tmp_path)

    def _tool(self, repo, ledger):
        from agent.create_agent import GoalState, make_goal_complete_tool
        g = GoalState(text="do the thing", active=True)
        return g, make_goal_complete_tool(g, repo, ledger)

    def test_clean_goal_is_done(self, repo):
        g, tool = self._tool(repo, VerifyLedger())
        tool.execute()
        assert g.outcome == "done"

    def test_verified_dirty_goal_is_done(self, repo):
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        led.note_verification(True)
        g, tool = self._tool(repo, led)
        tool.execute()
        assert g.outcome == "done"

    def test_ignored_nudge_is_done_unverified(self, repo):
        """闸门拒绝过一次、模型仍坚持收工 → 未验证的成功声明。"""
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        g, tool = self._tool(repo, led)
        tool.execute()                       # 第一次：拒绝
        assert led.nudged and g.active
        tool.execute()                       # 第二次：放行，但打标
        assert not g.active
        assert g.outcome == "done_unverified"

    def test_nudge_that_was_actually_verified_is_done(self, repo):
        """被拒之后老实跑了测试并通过 —— 这时当然是 done，不能打标。"""
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        g, tool = self._tool(repo, led)
        tool.execute()                       # 拒绝
        led.note_verification(True)          # 跑了，绿了
        tool.execute()
        assert g.outcome == "done"
        assert led.gate_rejections == 1

    def test_gate_rejections_are_counted_separately(self, repo):
        """闸门拒绝收工必须单独计数。

        为什么不复用 completion_nudges：那是 OPENCLAW_COMPLETION_NUDGE 的
        A/B 提醒（默认关）。60 题批次里 completion_nudges=0，但轨迹里
        确实有 20 次「你还不能收工」—— 不分开记，报告会得出「闸门没工作」
        这个错误结论。
        """
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        g, tool = self._tool(repo, led)
        tool.execute()                       # 闸门拒绝
        assert led.gate_rejections == 1
        tool.execute()                       # 放行，不再计数
        assert led.gate_rejections == 1

    def test_gate_rejection_not_counted_without_gate(self, repo):
        led = VerifyLedger()
        g, tool = self._tool(repo, led)
        tool.execute()
        assert led.gate_rejections == 0

    def test_failed_verification_still_counts_as_unverified(self, repo):
        """跑过但挂了 = 没验证通过。不能因为「跑过」就当成 done。"""
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        led.note_verification(False)
        g, tool = self._tool(repo, led)
        tool.execute()                       # 拒绝
        tool.execute()                       # 坚持收工
        assert g.outcome == "done_unverified"

    def test_no_ledger_is_plain_done(self, repo):
        from agent.create_agent import GoalState, make_goal_complete_tool
        g = GoalState(text="x", active=True)
        make_goal_complete_tool(g, repo).execute()
        assert g.outcome == "done"

    def test_goal_complete_exposes_commit_metadata(self, repo):
        """收尾自动提交的结论要挂在工具 metadata 上，供评测统计。"""
        g, tool = self._tool(repo, VerifyLedger())
        out = tool.execute()
        md = getattr(out, "metadata", {})
        assert {"committed", "committed_while_red", "verification_ok"} <= set(md)


# ===========================================================================
# 3c. 卡住出口 —— goal_complete(status="blocked", reason=...)
# ===========================================================================

class TestBlockedExit:
    """出口只有两条路：正常收工、承认卡住。两者共用 goal_complete。

    为什么不做成独立工具（2026-10-29 改的）：两者共享全部前置条件
    （有没有 active goal、要不要跳过闸门、要不要提交），拆开就是把同一套
    判定写两遍；而且工具描述随**每次请求**发出，多一个工具就多一份常驻
    token 和多一次选错的机会。参数化只多两个可选字段，零参调用照旧等于收工。
    """

    def _goal(self, ledger=None):
        from agent.create_agent import GoalState, make_goal_complete_tool
        g = GoalState(text="do the thing", active=True)
        return g, make_goal_complete_tool(g, None, ledger)

    def test_reason_stops_the_goal(self):
        g, tool = self._goal()
        out = tool.execute(status="blocked", reason="缺 requests 包，pip 不可用")
        assert not g.active
        assert g.outcome == "blocked"
        assert "requests" in g.block_reason
        assert "requests" in out

    def test_empty_reason_is_refused(self):
        """空理由必须被打回 —— 否则它就成了静默收工按钮。"""
        g, tool = self._goal()
        out = tool.execute(status="blocked", reason="  ")
        assert g.active, "空理由不该关闭 goal"
        assert g.outcome is None
        assert "reason" in out

    def test_status_without_reason_does_not_stop(self):
        g, tool = self._goal()
        tool.execute(status="blocked")
        assert g.active

    def test_unknown_status_falls_back_to_done(self):
        """模型拼错/自造状态时按收工处理，不能把任务误判成卡死。"""
        g, tool = self._goal()
        tool.execute(status="finished!")
        assert not g.active
        assert g.outcome == "done"

    def test_blocked_bypasses_verification_gate(self):
        """卡住的 agent 跑测试只会得到同样的错误 —— 别让它在闸门前再撞一次。"""
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        g, tool = self._goal(led)
        out = tool.execute(status="blocked", reason="环境里没有 pytest")
        assert not g.active
        assert g.outcome == "blocked"
        assert "run_tests" not in out          # 没有那句「先去跑测试」
        assert led.nudged is False             # 也不算「被提醒过」

    def test_inactive_goal_is_noop(self):
        from agent.create_agent import GoalState, make_goal_complete_tool
        g = GoalState(text=None, active=False)
        out = make_goal_complete_tool(g).execute(status="blocked", reason="x")
        assert "No active goal" in out

    def test_it_does_not_commit_code(self):
        """blocked 不等于 done：不能借它触发自动提交。"""
        from agent.create_agent import GoalState, make_goal_complete_tool
        g = GoalState(text="x", active=True)
        out = make_goal_complete_tool(g).execute(status="blocked", reason="no network")
        assert "commit" not in out.lower()

    def test_reset_clears_previous_outcome(self):
        """交互模式下一个 agent 连跑多个 goal，旧 outcome 会污染新目标。"""
        from agent.create_agent import GoalState
        g = GoalState(text="old", active=True, outcome="blocked",
                      block_reason="old reason")
        g.reset("new goal")
        assert g.text == "new goal" and g.active
        assert g.outcome is None and g.block_reason is None

    def test_no_extra_tool_is_registered(self, tmp_path):
        """出口是参数不是新工具 —— 工具数量必须保持原样（回归锁）。"""
        from agent.create_agent import _build_agent
        rt = _build_agent(tmp_path, tmp_path)
        assert "report_blocked" not in rt.executor.tool_map
        names = [t.name for t in rt.executor.tools]
        assert len(names) == len(set(names)), "工具名重复"
        gc = rt.executor.tool_map["goal_complete"]
        assert set(gc.parameters["properties"]) == {"status", "reason"}
        assert gc.parameters.get("required") in (None, []), (
            "不能设必填 —— 零参调用必须还是「收工」")


# ===========================================================================
# 4. 沙盒准备 —— 非 git 工作区的静默失效回归锁
# ===========================================================================

class TestNonGitWorkspace:
    """锁住一个**没有报错**的失效。

    verify.changed_files() 靠 `git status --porcelain` 找改动文件。
    沙盒不是 git 仓库时它返回 []，于是 verify_changes 判定
    「没有检测到改动」，run_tests 空转返回「没有可验证的改动」。
    整条反馈链一次都没生效，而日志里没有任何异常。
    """

    def test_non_git_dir_with_explicit_paths_still_works(self, tmp_path):
        """非 git 目录下**显式给路径**仍能跑 —— 这是上一版的补救路径。

        但 agent 不知道要显式给（见下一条），所以真正的修法是让沙盒变成
        git 仓库，而不是指望它每次都传路径。
        """
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        out = make_run_tests_tool(tmp_path).execute(paths="a.py")
        assert "没有跑任何命令" not in out, f"显式路径应能跑: {out}"

    def test_non_git_dir_blank_paths_still_gets_signal(self, tmp_path):
        """非 git 目录 + 不留路径，**仍然有反馈** —— 全量模式兜住了。

        曾经是静默失效：changed_files 返回空 → 「没有可验证的改动」。
        full_when_no_paths 让留空走「探测技术栈 → 跑全套」，不再依赖
        git 是否可用。这里锁住这个兜底。
        """
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        out = make_run_tests_tool(tmp_path).execute(paths="")
        assert "没有跑任何命令" not in out, f"不该再静默空转: {out}"
        assert "a.py" not in out or "compileall" in out

    def test_ledger_refuses_to_go_green_on_empty_run(self, tmp_path):
        """空转不算通过。跑了 0 条命令却说「验证过了」，是最坏的假信号。"""
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        make_run_tests_tool(tmp_path, led).execute(paths="")
        assert not led.ever_green
        assert led.dirty, "空转后仍应保持待验证"

    def test_no_tests_collected_is_not_evidence(self, tmp_path):
        """语法过了但没收集到测试 → 不算验证通过。

        这是最容易骗过闸门的一种「假绿」：退出码 5 不是失败，于是
        report.ok 为真。但没有任何**行为**被验证过。
        """
        from evals.tasks import make_git_workspace
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        make_git_workspace(tmp_path)
        led = VerifyLedger()
        led.note_mutation("edit", {"path": "a.py"})
        out = make_run_tests_tool(tmp_path, led).execute(paths="")
        assert "仅语法检查" in out, f"应说明只是语法检查: {out}"
        assert not led.ever_green, "没测到行为不能算已验证"

    def test_git_workspace_enables_feedback(self, tmp_path):
        """修好之后：同一个目录，变成 git 仓库就能拿到反馈。"""
        from evals.tasks import make_git_workspace
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        make_git_workspace(tmp_path)
        # 留空 = 跑全套，所以即使什么都没改也会跑出真信号
        out = make_run_tests_tool(tmp_path).execute(paths="")
        assert "没有跑任何命令" not in out, f"git 仓库里应能跑: {out}"

    def test_git_workspace_baselines_existing_files(self, tmp_path):
        """基线提交必须包含 setup 造出来的文件。

        否则 agent 的改动会被算进基线、diff 里看不到 —— 显式路径那条路
        仍然能用，但留空这条路会失效。
        """
        from evals.tasks import make_git_workspace
        from tools.verification.verify import changed_files
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        make_git_workspace(tmp_path)
        assert changed_files(tmp_path) == [], "基线应把已有文件收进去"
        (tmp_path / "a.py").write_text("x = 2\n", encoding="utf-8")
        assert "a.py" in changed_files(tmp_path), "改动应被追踪到"

    def test_git_workspace_creates_repo(self, tmp_path):
        from evals.tasks import make_git_workspace
        make_git_workspace(tmp_path)
        assert (tmp_path / ".git").exists()


# ===========================================================================
# 5. 装配正确性 —— 两个「接好了但没生效」的坑
# ===========================================================================

class TestWiringIntoSandbox:
    """锁住装配环节的两个静默失效。

    两个都是**没有报错**的那一类：工具造出来了、注册进 executor 了，
    看起来一切都对，但 agent 拿不到它 / 共享状态被抹掉。
    """

    @pytest.fixture
    def runtime(self, tmp_path):
        from agent.create_agent import _build_agent
        return _build_agent(tmp_path, tmp_path)

    def test_ledger_survives_shared_clear(self, runtime):
        """shared.clear() 会抹掉 clear 之前写进去的一切。

        踩过：账本在 clear() 之前登记，于是每次 build 完都消失 ——
        goal_complete 拿到的永远是 None，闸门形同不存在。
        """
        from core.node import shared
        assert shared.get("verify_ledger") is not None, (
            "账本被 shared.clear() 抹掉了 —— 闸门会静默失效"
        )

    def test_run_tests_is_visible_to_the_llm(self, runtime):
        """只注册进 executor 是不够的。

        shared["tools"] 决定 LLM **看得见**哪些工具；executor.tools 决定
        「怎么执行」。踩过：run_tests 只进了后者，于是 agent 全程用 bash
        手敲 pytest，从未被告知有这个工具存在。
        """
        from core.node import shared
        names = [t["function"]["name"] for t in shared["tools"]]
        assert "run_tests" in names, f"LLM 看不到 run_tests: {names}"

    def test_run_tests_is_executable(self, runtime):
        """看得见 + 跑得动，两个都要。"""
        assert "run_tests" in runtime.executor.tool_map

    def test_gate_is_bound_to_the_live_ledger(self, tmp_path):
        """goal_complete 必须绑到 shared 里那个账本实例，不是另一个。"""
        from core.node import shared
        from agent.create_agent import _build_agent
        rt = _build_agent(tmp_path, tmp_path)
        live = shared["verify_ledger"]
        live.note_mutation("edit", {"path": "a.py"})
        assert live.needs_verification(), "账本没被接上"
        del rt


# ===========================================================================
# 6. 测试驱动任务本身
# ===========================================================================

class TestTestDrivenTask:
    def test_setup_writes_a_failing_test(self, tmp_path):
        from evals.tasks import get_task
        task = get_task("fix_add_with_tests")
        assert task is not None
        task.setup(tmp_path)
        assert (tmp_path / "test_calc.py").exists()
        passed, reason = task.grade(tmp_path, "")
        assert not passed, "初始状态必须是失败的 —— 否则没什么可驱动"

    def test_grade_passes_after_fix(self, tmp_path):
        from evals.tasks import get_task
        task = get_task("fix_add_with_tests")
        task.setup(tmp_path)
        (tmp_path / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n", encoding="utf-8")
        passed, reason = task.grade(tmp_path, "")
        assert passed, reason

    def test_agent_can_see_the_same_failure(self, tmp_path):
        """判分器与测试同口径 —— agent 跑测试看到的失败，
        就是判分器会判它失败的理由。这是「测试驱动」成立的前提。"""
        from evals.tasks import get_task
        task = get_task("fix_add_with_tests")
        task.setup(tmp_path)
        out = make_run_tests_tool(tmp_path).execute(paths="test_calc.py calc.py")
        assert "[验证失败]" in out
        assert "assert" in out
