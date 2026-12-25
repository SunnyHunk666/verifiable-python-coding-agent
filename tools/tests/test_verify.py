"""提交前验证（tools/verification/verify.py）的单元测试。

分四组：
  1. 改动文件收集 —— 只看该看的
  2. 命令生成 —— 定向 vs 全量、跳过文档改动
  3. 执行与判定 —— 失败/超时/命令不存在的语义
  4. 与提交、确认的衔接 —— 阻断时机、非交互下的取舍

全部不真的跑 pytest / 不碰真实仓库（用注入的 runner 和临时 git 仓）。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tools.verification.verify import (
    CheckOutcome,
    VerifyReport,
    _is_pytest,
    _needs_git_confirmation,
    changed_files,
    confirm_git_command,
    verify_changes,
)


def _fake_runner(results: dict[str, tuple[int, str]]):
    """构造一个按命令前缀返回预设结果的 runner。"""
    calls: list[str] = []

    def run(cmd: str, cwd: str, timeout: int):
        calls.append(cmd)
        for prefix, res in results.items():
            if cmd.startswith(prefix):
                return res
        return 0, ""

    run.calls = calls
    return run


# ===========================================================================
# 0. pytest 识别 —— 退出码 5 的豁免只该给真正的 pytest
# ===========================================================================

class TestIsPytest:
    @pytest.mark.parametrize("cmd", [
        "pytest -q",
        "py.test -q",
        "pytest.exe -q",
        # 推荐写法：走当前解释器/venv 里的 pytest，而不是 PATH 上全局那个
        "python -m pytest -q",
        "python3 -m pytest tests/test_a.py",
        '"C:\\repo\\.venv\\Scripts\\python.exe" -m pytest -q',
    ])
    def test_recognizes_pytest_invocations(self, cmd):
        assert _is_pytest(cmd)

    @pytest.mark.parametrize("cmd", [
        "",
        "python -m compileall -q .",
        "python -m pip install pytest",
        "npm test",
    ])
    def test_rejects_non_pytest(self, cmd):
        assert not _is_pytest(cmd)


# ===========================================================================
# 1. 改动文件收集
# ===========================================================================

class TestChangedFiles:
    @pytest.fixture
    def repo(self, tmp_path):
        """建一个真的 git 仓库 —— changed_files 读的是 git 的输出。"""
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "init"],
                       cwd=tmp_path, check=True)
        return tmp_path

    def test_non_git_dir_returns_empty(self, tmp_path):
        assert changed_files(tmp_path) == []

    def test_clean_repo_returns_empty(self, repo):
        assert changed_files(repo) == []

    def test_modified_file_detected(self, repo):
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-q", "-m", "add"], cwd=repo, check=True)
        (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
        assert "a.py" in changed_files(repo)

    def test_untracked_file_detected(self, repo):
        """关键：agent 新建的文件默认是 untracked，不能漏。"""
        (repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        assert "new.py" in changed_files(repo)

    def test_untracked_excluded_on_request(self, repo):
        (repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        assert changed_files(repo, include_untracked=False) == []

    def test_nested_path_preserved(self, repo):
        """新建嵌套目录里的文件必须被列出。

        踩过：`git status --porcelain` 默认把整个未跟踪目录折叠成
        一行「pkg/」，于是新建的 pkg/sub/m.py 完全看不见 ——
        而这正是 agent 最常产出的东西。必须带 -uall。
        """
        d = repo / "pkg" / "sub"
        d.mkdir(parents=True)
        (d / "m.py").write_text("x = 1\n", encoding="utf-8")
        files = [p.replace("\\", "/") for p in changed_files(repo)]
        assert "pkg/sub/m.py" in files

    def test_untracked_dir_is_not_collapsed(self, repo):
        """同上的显式断言：结果里不该出现「pkg/」这种目录名。"""
        d = repo / "pkg"
        d.mkdir()
        (d / "m.py").write_text("x = 1\n", encoding="utf-8")
        for f in changed_files(repo):
            assert not f.endswith("/"), f"目录被折叠进来了: {f}"

    def test_deleted_file_detected(self, repo):
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-q", "-m", "add"], cwd=repo, check=True)
        (repo / "a.py").unlink()
        assert "a.py" in changed_files(repo)


# ===========================================================================
# 2. 命令生成
# ===========================================================================

class TestCommandGeneration:
    @pytest.fixture
    def repo(self, tmp_path):
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "init"],
                       cwd=tmp_path, check=True)
        return tmp_path

    def _commands_for(self, repo, paths):
        for p in paths:
            f = repo / p
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x = 1\n", encoding="utf-8")
        runner = _fake_runner({})
        verify_changes(repo, run_command=runner)
        return runner.calls

    def test_python_change_runs_compileall(self, repo):
        cmds = self._commands_for(repo, ["a.py"])
        assert any("compileall" in c for c in cmds)

    def test_changed_file_appears_in_command(self, repo):
        cmds = self._commands_for(repo, ["a.py"])
        assert any("a.py" in c for c in cmds)

    def test_markdown_change_runs_nothing(self, repo):
        assert self._commands_for(repo, ["README.md"]) == []

    def test_text_change_runs_nothing(self, repo):
        assert self._commands_for(repo, ["notes.txt"]) == []

    def test_png_change_runs_nothing(self, repo):
        assert self._commands_for(repo, ["logo.png"]) == []

    def test_unknown_language_runs_nothing(self, repo):
        assert self._commands_for(repo, ["a.qqq"]) == []

    def test_mixed_change_only_verifies_code(self, repo):
        cmds = self._commands_for(repo, ["a.py", "README.md"])
        assert any("a.py" in c for c in cmds)
        assert not any("README" in c for c in cmds)

    def test_multiple_languages_both_covered(self, repo):
        cmds = self._commands_for(repo, ["a.py", "main.go"])
        assert any("python" in c or "compileall" in c for c in cmds)
        assert any("go" in c for c in cmds)

    def test_docs_only_change_is_skipped_not_failed(self, repo):
        (repo / "README.md").write_text("# hi\n", encoding="utf-8")
        report = verify_changes(repo, run_command=_fake_runner({}))
        assert report.ok                    # 跳过 ≠ 失败
        assert report.ran == []
        assert "跳过" in report.summary() or "没有" in report.summary()


# ===========================================================================
# 3. 执行与判定
# ===========================================================================

class TestExecution:
    @pytest.fixture
    def repo(self, tmp_path):
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "init"],
                       cwd=tmp_path, check=True)
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        return tmp_path

    def test_all_pass_reports_ok(self, repo):
        report = verify_changes(repo, run_command=_fake_runner({}))
        assert report.ok and report.failures == []

    def test_full_suite_ignores_stacks_not_in_change(self, repo):
        """仓库里有 package.json、但改的是 .py —— 不该跑 npx tsc。

        sphinx-11550 的真实噪声：没装 typescript 的项目跑 `npx tsc --noEmit`
        输出 "This is not the tsc command you are looking for"、退出码非 0，
        被记成验证失败。技术栈必须由**本次改动**决定，而不是仓库里
        碰巧存在哪些 manifest。
        """
        (repo / "pyproject.toml").write_text("", encoding="utf-8")
        (repo / "package.json").write_text("{}", encoding="utf-8")
        (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
        runner = _fake_runner({})
        verify_changes(repo, run_command=runner, full_when_no_paths=True)
        assert any(c.startswith("python -m pytest") for c in runner.calls)
        assert not any("tsc" in c for c in runner.calls)

    def test_full_suite_falls_back_to_project_stacks_without_code_changes(self, repo):
        """没有可识别的代码改动时仍按项目探测 —— 基线跑全套的行为不变。"""
        (repo / "a.py").unlink()          # 去掉 fixture 的未跟踪 a.py
        (repo / "package.json").write_text("{}", encoding="utf-8")
        runner = _fake_runner({})
        verify_changes(repo, run_command=runner, full_when_no_paths=True)
        assert any("npm test" in c for c in runner.calls)

    def test_failure_captured(self, repo):
        runner = _fake_runner({"python -m compileall": (1, "SyntaxError: bad")})
        report = verify_changes(repo, run_command=runner)
        assert not report.ok
        assert "SyntaxError" in report.failures[0].output

    def test_fail_fast_stops_after_first_failure(self, repo):
        """语法都没过就不该再跑测试 —— 后者只会更难读、更慢。"""
        runner = _fake_runner({"python -m compileall": (1, "boom"),
                               "python -m pytest": (0, "")})
        verify_changes(repo, run_command=runner)
        assert not any(c.startswith("python -m pytest") for c in runner.calls)

    def test_pytest_no_tests_collected_is_not_failure(self, repo):
        """pytest 退出码 5 =「没收集到测试」，不是失败。

        踩过：`python -m pytest -q a.py`（a.py 不是测试文件）退出码 5。
        当成失败的话，任何不碰测试文件的改动都会被判验证失败 ——
        门禁立刻变成噪声。
        """
        runner = _fake_runner({"python -m compileall": (0, ""),
                               "python -m pytest": (5, "no tests ran in 0.02s")})
        report = verify_changes(repo, run_command=runner)
        assert report.ok
        assert "未收集到测试" in report.summary() or report.failures == []

    def test_pytest_real_failure_still_fails(self, repo):
        """退出码 1 是真的测试失败，不能被上一条豁免掉。"""
        runner = _fake_runner({"python -m compileall": (0, ""),
                               "python -m pytest": (1, "1 failed")})
        assert not verify_changes(repo, run_command=runner).ok

    def test_pytest_internal_error_fails(self, repo):
        """退出码 3 = pytest 内部错误，属于真失败。"""
        runner = _fake_runner({"python -m compileall": (0, ""),
                               "python -m pytest": (3, "internal error")})
        assert not verify_changes(repo, run_command=runner).ok

    def test_non_pytest_exit5_is_failure(self, repo):
        """退出码 5 只对 pytest 有特殊含义，别的命令仍是失败。"""
        runner = _fake_runner({"python -m compileall": (5, "boom")})
        assert not verify_changes(repo, run_command=runner).ok

    def test_timeout_is_failure_with_message(self, repo):
        def exploding(cmd, cwd, timeout):
            raise subprocess.TimeoutExpired(cmd, timeout)

        report = verify_changes(repo, run_command=exploding)
        assert not report.ok
        assert "超时" in report.failures[0].output

    def test_missing_tool_is_not_a_failure(self, repo):
        """环境缺工具 ≠ 代码有罪。不能因为没装 ruff 就判失败。"""
        def missing(cmd, cwd, timeout):
            raise FileNotFoundError("no such tool")

        report = verify_changes(repo, run_command=missing)
        assert report.ok
        assert "跳过" in report.ran[0].output or "跳过" in report.outcomes[0].output

    def test_unexpected_exception_does_not_propagate(self, repo):
        def boom(cmd, cwd, timeout):
            raise RuntimeError("runner exploded")

        report = verify_changes(repo, run_command=boom)   # 不抛异常即通过
        assert report.ok

    def test_no_changes_returns_ok(self, tmp_path):
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        report = verify_changes(tmp_path, run_command=_fake_runner({}))
        assert report.ok and report.ran == []

    def test_non_repo_does_not_crash(self, tmp_path):
        report = verify_changes(tmp_path, run_command=_fake_runner({}))
        assert report.ok

    def test_failure_output_is_truncated(self, repo):
        runner = _fake_runner({"python -m compileall": (1, "x" * 50000)})
        report = verify_changes(repo, run_command=runner)
        assert len(report.summary()) < 4000


class TestBlocking:
    @pytest.fixture
    def repo(self, tmp_path):
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "init"],
                       cwd=tmp_path, check=True)
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        return tmp_path

    def test_default_is_not_blocking(self, repo):
        """默认只告警不阻断 —— 环境噪声不该变成随机失败的门禁。"""
        runner = _fake_runner({"python -m compileall": (1, "boom")})
        report = verify_changes(repo, run_command=runner)
        assert not report.ok
        assert not report.should_block

    def test_blocking_enabled_blocks_on_failure(self, repo):
        runner = _fake_runner({"python -m compileall": (1, "boom")})
        report = verify_changes(repo, run_command=runner, blocking=True)
        assert report.should_block

    def test_blocking_enabled_passes_when_ok(self, repo):
        report = verify_changes(repo, run_command=_fake_runner({}), blocking=True)
        assert not report.should_block

    def test_summary_says_whether_blocked(self, repo):
        runner = _fake_runner({"python -m compileall": (1, "boom")})
        warn = verify_changes(repo, run_command=runner).summary()
        hard = verify_changes(repo, run_command=runner, blocking=True).summary()
        assert "未阻止" in warn
        assert "已阻止" in hard


# ===========================================================================
# 4. git 命令确认
# ===========================================================================

class TestGitConfirmation:
    def test_no_verify_commit_needs_confirmation(self):
        needed, reason = _needs_git_confirmation("git commit --no-verify -m x")
        assert needed and "hook" in reason

    def test_reset_hard_needs_confirmation(self):
        needed, _ = _needs_git_confirmation("git reset --hard HEAD~1")
        assert needed

    def test_checkout_discard_needs_confirmation(self):
        needed, _ = _needs_git_confirmation("git checkout -- .")
        assert needed

    def test_clean_fd_needs_confirmation(self):
        needed, _ = _needs_git_confirmation("git clean -fd")
        assert needed

    def test_plain_commit_is_fine(self):
        assert not _needs_git_confirmation("git commit -m 'fix'")[0]

    def test_status_is_fine(self):
        assert not _needs_git_confirmation("git status")[0]

    def test_diff_is_fine(self):
        assert not _needs_git_confirmation("git diff HEAD")[0]

    def test_log_is_fine(self):
        assert not _needs_git_confirmation("git log --oneline -5")[0]

    def test_non_git_command_is_fine(self):
        assert not _needs_git_confirmation("rm -rf --no-verify")[0]

    def test_case_insensitive(self):
        assert _needs_git_confirmation("GIT RESET --HARD")[0]


class TestGitConfirmChannel:
    def _confirmer(self, answer: str):
        from agent.confirm import Confirmer
        return Confirmer(prompt_fn=lambda req: answer, interactive=True)

    def test_approved_passes_through(self, monkeypatch):
        import agent.confirm as c
        monkeypatch.setattr(c, "_default", self._confirmer("y"))
        assert confirm_git_command("git reset --hard")["blocked"] is False

    def test_rejected_blocks(self, monkeypatch):
        import agent.confirm as c
        monkeypatch.setattr(c, "_default", self._confirmer("n"))
        r = confirm_git_command("git reset --hard")
        assert r["blocked"] is True
        assert "已拒绝" in r["message"]

    def test_noninteractive_allows(self, monkeypatch):
        """非交互下问不到人 —— 按放行处理（safety 已经放行过这条命令）。

        与 _confirm_dangerous 的「问不到就拒绝」相反，理由见 verify.py 注释：
        这里只是二次提醒，误拦会让评测里的正常 git 操作全部失败。
        """
        from agent.confirm import Confirmer
        import agent.confirm as c
        monkeypatch.setattr(c, "_default", Confirmer(interactive=False))
        assert confirm_git_command("git reset --hard")["blocked"] is False

    def test_safe_command_never_asks(self, monkeypatch):
        import agent.confirm as c
        called = []
        monkeypatch.setattr(c, "_default", c.Confirmer(
            prompt_fn=lambda req: called.append(req) or "n", interactive=True))
        assert confirm_git_command("git status")["blocked"] is False
        assert called == []
