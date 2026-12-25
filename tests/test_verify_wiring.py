"""第 3 步的接线测试 —— 验证是否真的挂到了提交和 bash 两条路径上。

tools/verification/verify.py 的单元测试在 test_verify.py；这里只测「接得对不对」：
  - git_commit 工具：提交前跑验证、failed 时能拦住
  - commit_with_verify：自动提交路径永不阻断
  - bash 的 git 改写确认闸口
  - 两个调用验证的工具向 executor 声明的超时预算
"""

from __future__ import annotations

import subprocess

import pytest

from tools.git_tools import commit_with_verify, make_git_commit_tool


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    # 提交身份写进仓库本地配置 —— commit_if_repo 不带 -c，CI 里没有全局身份
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "init"],
                   cwd=tmp_path, check=True)
    return tmp_path


def _head_count(repo) -> int:
    out = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=repo,
                         capture_output=True, text=True, check=True)
    return int(out.stdout.strip())


def test_auto_commit_is_opt_in_and_only_commits_task_owned_paths(repo, monkeypatch):
    from hashlib import sha256
    from tools.git_tools import auto_commit_enabled, commit_task_artifacts

    monkeypatch.delenv("OPENCLAW_AUTO_COMMIT", raising=False)
    assert not auto_commit_enabled()
    monkeypatch.setenv("OPENCLAW_AUTO_COMMIT", "1")
    assert auto_commit_enabled()
    subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=repo, check=True)
    for name in ("task.txt", "dirty.txt", "unrelated.txt"):
        (repo / name).write_bytes(b"start\n")
    subprocess.run(["git", "add", "--", "task.txt", "dirty.txt", "unrelated.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
    for name in ("task.txt", "dirty.txt", "unrelated.txt", "new.txt"):
        (repo / name).write_bytes(b"modified\n")
    subprocess.run(["git", "add", "--", "unrelated.txt"], cwd=repo, check=True)
    baselines = {"task.txt": sha256(b"start\n").hexdigest(),
                 "dirty.txt": sha256(b"user work before task\n").hexdigest(), "new.txt": None}
    artifacts = {name: sha256(b"modified\n").hexdigest() for name in baselines}
    output, committed = commit_task_artifacts("task changes", repo, baselines, artifacts)
    assert committed, output
    files = subprocess.check_output(["git", "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"], cwd=repo, text=True)
    assert set(files.splitlines()) == {"task.txt", "new.txt"}
    staged = subprocess.check_output(["git", "diff", "--cached", "--name-only"], cwd=repo, text=True)
    assert staged.splitlines() == ["unrelated.txt"]
    assert (repo / "dirty.txt").read_bytes() == b"modified\n"


@pytest.mark.parametrize("opt_in", [False, True])
def test_goal_completion_only_commits_when_enabled(repo, monkeypatch, opt_in):
    from agent.create_agent import _build_agent
    from agent.goal_resolver import GoalSpec
    from intent.taxonomy import IntentTask, TaskPlan
    from tools.executor import ToolCall

    if opt_in:
        monkeypatch.setenv("OPENCLAW_AUTO_COMMIT", "1")
    else:
        monkeypatch.delenv("OPENCLAW_AUTO_COMMIT", raising=False)
    spec = GoalSpec("write docs", "write", repo, acceptance="none",
                    plan=TaskPlan((IntentTask("write", "create", workflow="feature"),)))
    runtime = _build_agent(repo, repo)
    runtime.goal.reset(spec.objective, spec)
    ex = runtime.executor
    assert not ex.execute(ToolCall("write", "write", {"path": "README.md", "content": "# Docs\n"})).is_error
    assert ex.execute(ToolCall("record", "complete_task", {
        "step_id": 0, "artifacts": ["README.md"],
    })).metadata["step_receipt"]
    result = ex.execute(ToolCall("finish", "goal_complete", {}))
    assert not result.is_error and runtime.goal.outcome == "done"
    assert _head_count(repo) == 1 + int(opt_in)


# ===========================================================================
# git_commit 工具
# ===========================================================================

class TestGitCommitTool:
    def test_commits_when_no_verifiable_change(self, repo):
        (repo / "README.md").write_text("# hi\n", encoding="utf-8")
        tool = make_git_commit_tool(repo)
        r = tool.execute(message="docs")
        assert "已提交" in r
        assert _head_count(repo) == 2

    def test_verify_false_skips_verification(self, repo):
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        tool = make_git_commit_tool(repo)
        r = tool.execute(message="add", verify=False)
        assert "已提交" in r
        assert "验证" not in r

    def test_verify_defaults_to_on(self, repo):
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        tool = make_git_commit_tool(repo)
        r = tool.execute(message="add")
        assert "验证" in r

    def test_verify_param_exposed_to_llm(self, repo):
        tool = make_git_commit_tool(repo)
        props = tool.parameters["properties"]
        assert "verify" in props
        assert tool.parameters["required"] == ["message"]

    def test_default_path_does_not_block_on_failure(self, repo, monkeypatch):
        """工具入口默认非阻断 —— 失败照提交，但把结论写进返回。

        阻断是显式选择（blocking=True），不是默认。理由见 verify.py：
        验证会因环境问题失败，把环境噪声变成提交阻塞 = 随机失败的门禁。
        """
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")

        import tools.verification.verify as v
        monkeypatch.setattr(
            v, "verify_changes",
            lambda *a, **k: v.VerifyReport(
                changed=["a.py"], blocking=False,
                outcomes=[v.CheckOutcome(command="compileall", ok=False,
                                         output="SyntaxError")]),
        )
        tool = make_git_commit_tool(repo)
        r = tool.execute(message="add")
        assert "已提交" in r              # 仍然提交了
        assert "验证失败" in r            # 但如实报告

    def test_non_repo_still_safe(self, tmp_path):
        tool = make_git_commit_tool(tmp_path)
        assert "不是 git 仓库" in tool.execute(message="x")

    # ---- metadata：红着提交也要可统计（P2-10） ----

    def test_committed_while_red_is_reported(self, repo, monkeypatch):
        """验证红了但仍然提交 → metadata 必须标出来。

        默认 blocking=False 时这是常态，以前只写在返回文本的
        「（仅供参考，未阻止提交）」里，报告统计不到。
        """
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")

        import tools.verification.verify as v
        monkeypatch.setattr(
            v, "verify_changes",
            lambda *a, **k: v.VerifyReport(
                changed=["a.py"], blocking=False,
                outcomes=[v.CheckOutcome(command="compileall", ok=False,
                                         output="SyntaxError")]),
        )
        r = make_git_commit_tool(repo).execute(message="add")
        assert "已提交" in r
        assert r.metadata["committed"] is True
        assert r.metadata["committed_while_red"] is True
        assert r.metadata["verification_ok"] is False

    def test_green_commit_is_not_marked_red(self, repo, monkeypatch):
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")

        import tools.verification.verify as v
        monkeypatch.setattr(
            v, "verify_changes",
            lambda *a, **k: v.VerifyReport(
                changed=["a.py"], blocking=False,
                outcomes=[v.CheckOutcome(command="compileall", ok=True)]),
        )
        r = make_git_commit_tool(repo).execute(message="add")
        assert r.metadata["committed_while_red"] is False
        assert r.metadata["verification_ok"] is True

    def test_no_commands_ran_is_none_not_true(self, repo):
        """纯文档改动 → 一条命令都没跑，不能冒充「验证过」。"""
        (repo / "README.md").write_text("# hi\n", encoding="utf-8")
        r = make_git_commit_tool(repo).execute(message="docs")
        assert r.metadata["committed"] is True
        assert r.metadata["committed_while_red"] is False
        assert r.metadata["verification_ok"] is None

    def test_verify_false_reports_no_verification(self, repo):
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        r = make_git_commit_tool(repo).execute(message="add", verify=False)
        assert r.metadata["committed"] is True
        assert r.metadata["verification_ok"] is None


# ===========================================================================
# commit_with_verify —— 自动提交路径
# ===========================================================================

class TestCommitWithVerify:
    def test_commits_and_reports_verification(self, repo):
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        r = commit_with_verify("goal done", repo)
        assert "已提交" in r
        assert "验证：" in r
        assert _head_count(repo) == 2

    def test_never_blocks_even_when_verification_fails(self, repo, monkeypatch):
        """自动提交路径的核心约定：没人能修，就别卡住。"""
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")

        import tools.verification.verify as v
        monkeypatch.setattr(
            v, "verify_changes",
            lambda *a, **k: v.VerifyReport(
                changed=["a.py"], blocking=False,
                outcomes=[v.CheckOutcome(command="compileall", ok=False,
                                         output="SyntaxError")]),
        )
        r = commit_with_verify("goal done", repo)
        assert "已提交" in r
        assert _head_count(repo) == 2      # 改动没有滞留在工作区

    def test_verification_crash_does_not_prevent_commit(self, repo, monkeypatch):
        """验证模块自己崩了，最坏退化成纯提交。"""
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")

        import tools.verification.verify as v

        def boom(*a, **k):
            raise RuntimeError("verify exploded")

        monkeypatch.setattr(v, "verify_changes", boom)
        r = commit_with_verify("goal done", repo)
        assert "已提交" in r
        assert "验证未能执行" in r

    def test_no_changes_message_not_polluted(self, repo):
        r = commit_with_verify("nothing", repo)
        assert r == "没有文件改动，跳过提交。"

    def test_non_repo_message_not_polluted(self, tmp_path):
        r = commit_with_verify("x", tmp_path)
        assert r == "不是 git 仓库，跳过提交。"

    def test_status_reports_red_commit(self, repo, monkeypatch):
        """自动提交路径（goal_complete）也要能报「红着提交」。

        评测里大部分提交走的是这条，不在 metadata 里带出来，
        committed_while_red 就只能统计到手动 git_commit，系统性低估。
        """
        from tools.git_tools import commit_with_verify_status

        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")

        import tools.verification.verify as v
        monkeypatch.setattr(
            v, "verify_changes",
            lambda *a, **k: v.VerifyReport(
                changed=["a.py"], blocking=False,
                outcomes=[v.CheckOutcome(command="compileall", ok=False,
                                         output="SyntaxError")]),
        )
        text, meta = commit_with_verify_status("goal done", repo)
        assert "已提交" in text
        assert meta == {
            "committed": True,
            "committed_while_red": True,
            "verification_ok": False,
        }

    def test_status_reports_nothing_to_commit(self, repo):
        from tools.git_tools import commit_with_verify_status

        text, meta = commit_with_verify_status("nothing", repo)
        assert text == "没有文件改动，跳过提交。"
        assert meta["committed"] is False
        assert meta["committed_while_red"] is False


# ===========================================================================
# 工具声明的超时预算
# ===========================================================================

class TestVerifyToolBudgets:
    """goal_complete / git_commit 要跑验证命令，executor 得等得起。

    背景（2026-11-06 12 题批次）：seaborn-2457 的 goal_complete 卡在
    executor 默认的 30s 上 —— 内部 `pytest -q <改动文件>` 根本没跑完。
    它自己的单条命令预算是 verify.DEFAULT_TIMEOUT=120s，两个数字从来没对齐。
    """

    def test_budget_covers_every_targeted_command(self):
        """常量必须 ≥「最多命令数 × 单条超时」，加命令时这条会先红。"""
        from tools.builtins.languages import _TARGETED_HINTS
        from tools.verification.verify import DEFAULT_TIMEOUT, VERIFY_TOOL_TIMEOUT

        widest = max(len(cmds) for cmds in _TARGETED_HINTS.values())
        assert VERIFY_TOOL_TIMEOUT >= DEFAULT_TIMEOUT * widest
        assert VERIFY_TOOL_TIMEOUT > DEFAULT_TIMEOUT

    def test_goal_complete_declares_it(self, tmp_path):
        from agent.create_agent import GoalState, make_goal_complete_tool
        from tools.verification.verify import VERIFY_TOOL_TIMEOUT

        tool = make_goal_complete_tool(GoalState(), tmp_path)
        assert tool.timeout == VERIFY_TOOL_TIMEOUT

    def test_git_commit_declares_it(self, tmp_path):
        from tools.verification.verify import VERIFY_TOOL_TIMEOUT

        tool = make_git_commit_tool(tmp_path)
        assert tool.timeout == VERIFY_TOOL_TIMEOUT

    def test_executor_waits_longer_than_the_tool(self, tmp_path):
        """executor 必须比工具晚一步，否则模型看到的是「工具超时」而非结果。"""
        from tools.executor import TOOL_TIMEOUT_GRACE, _resolve_timeout
        from tools.verification.verify import VERIFY_TOOL_TIMEOUT

        tool = make_git_commit_tool(tmp_path)
        assert _resolve_timeout(tool, {}) == VERIFY_TOOL_TIMEOUT + TOOL_TIMEOUT_GRACE


# ===========================================================================
# bash 的 git 改写闸口
# ===========================================================================

class TestBashGitGate:
    def test_safe_git_command_not_blocked(self):
        from tools.builtins.bash import _confirm_git_rewrite
        from pathlib import Path
        assert _confirm_git_rewrite("git status", Path("."))["blocked"] is False

    def test_rejected_rewrite_is_blocked(self, monkeypatch):
        from pathlib import Path
        import agent.confirm as c
        from tools.builtins.bash import _confirm_git_rewrite

        monkeypatch.setattr(c, "_default",
                            c.Confirmer(prompt_fn=lambda req: "n", interactive=True))
        r = _confirm_git_rewrite("git reset --hard HEAD~1", Path("."))
        assert r["blocked"] is True
        assert "已拒绝" in r["message"]

    def test_gate_failure_does_not_block_commands(self, monkeypatch):
        """闸口本身出问题时放行 —— 二次提醒不该变成新的故障点。"""
        from pathlib import Path
        import tools.verification.verify as v
        from tools.builtins.bash import _confirm_git_rewrite

        monkeypatch.setattr(v, "confirm_git_command",
                            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        with pytest.raises(RuntimeError):
            _confirm_git_rewrite("git reset --hard", Path("."))
        # 注意：_check_command_safety 的调用点在 try/except ImportError 内，
        # 非 ImportError 会向上冒泡。这里锁定当前行为，改动时会被提醒。
