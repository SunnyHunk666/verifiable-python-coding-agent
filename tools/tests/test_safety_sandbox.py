"""安全层在评测沙盒里的行为 —— 白名单缺口与拦截可见性。

背景（真实踩过的坑，2026-10-28）：
    5 个生成任务的小批量验证里，28 次 bash 调用有 10 次被安全层拒绝 ——
    全是 agent 修 bug 时最常用的只读动作：`sed -n 40,130p x.py`、
    `diff -u a.py b.py`、`python -c "import pytest..."`。非交互环境下
    没人能确认，于是整段评测跑满超时（4/5）。
    更糟的是：拒绝只体现在 exit_code=-2，is_error 仍是 False，
    所以 tool_error_rate 一直是 0，问题在指标上完全不可见。

这里锁住四件事：
  ① 只读工具（diff / sed -n / nl / 校验和）不再被判 DANGEROUS
  ② sed -i 仍按写操作处理（CAUTION），没有把整条命令放成只读
  ③ 沙盒开关只放宽 DANGEROUS，BLOCKED 依然阻断；默认关闭
  ④ 被拒绝的 bash 调用 is_error=True，且执行器认这个标记
"""

from __future__ import annotations

import os

import pytest

from tools.builtins.bash import bash, _confirm_dangerous
from tools.builtins.safety import CommandCategory, RiskLevel, analyze
from tools.executor import ToolCall, ToolExecutor
from tools.paths import PathResolutionError, resolve_tool_path


# ---------------------------------------------------------------------------
# ① 只读白名单
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "diff -u a.py b.py",
    "sed -n 40,130p a.py",
    "sed 's/a/b/' a.py",
    "nl -ba a.py",
    "comm a.txt b.txt",
    "basename /x/y.py",
    "dirname /x/y.py",
    "realpath .",
    "readlink -f link",
    "md5sum a.py",
    "sha256sum a.py",
    "xxd a.bin",
    "tac a.txt",
])
def test_read_only_commands_are_safe(command):
    """这些命令只读；误判成 DANGEROUS 会让非交互评测静默拒掉 agent 的调用。"""
    assert analyze(command).risk_level is RiskLevel.SAFE, command


def test_awk_stays_dangerous():
    """awk 能通过 system() 执行任意命令，不能借只读白名单混进来。"""
    assert analyze("awk '{print}' a.py").risk_level is RiskLevel.DANGEROUS


# ---------------------------------------------------------------------------
# ② sed 按 -i 分流
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "sed -i 's/a/b/' a.py",
    "sed -ni '1p' a.py",
    "sed --in-place 's/a/b/' a.py",
])
def test_sed_in_place_is_file_write(command):
    res = analyze(command)
    assert res.risk_level is RiskLevel.CAUTION
    assert res.category is CommandCategory.FILE_WRITE


def test_sed_without_in_place_is_read_only():
    res = analyze("sed -n '1,5p' a.py")
    assert res.risk_level is RiskLevel.SAFE
    assert res.category is CommandCategory.READ_ONLY


# ---------------------------------------------------------------------------
# ② cd 特判：放行「留在工作目录内」的 cd，拦住越界
# ---------------------------------------------------------------------------

def test_cd_prefix_no_longer_taints_readonly_command(tmp_path):
    """`cd . && git log` 是纯只读命令，不该因为一个 cd 被整条拒绝。

    这是主实验 195 次拒绝里占 68%（133 次）的那一类。
    """
    res = analyze("cd . && git log --oneline -5 2>/dev/null", str(tmp_path))
    assert res.risk_level is RiskLevel.SAFE, res.reasons


def test_cd_into_subdir_then_explore(tmp_path):
    (tmp_path / "_scratch").mkdir()
    res = analyze("cd _scratch/pt && unzip -o -q a.whl -d x && grep -rn foo x", str(tmp_path))
    assert res.risk_level is RiskLevel.CAUTION, res.reasons


def test_cd_back_to_root_is_allowed(tmp_path):
    """`cd _scratch && cd ..` 回到根目录，仍在工作目录内。"""
    (tmp_path / "_scratch").mkdir()
    res = analyze("cd _scratch && cd .. && ls", str(tmp_path))
    assert res.risk_level in (RiskLevel.SAFE, RiskLevel.CAUTION), res.reasons


@pytest.mark.parametrize("command", [
    "cd .. && ls",                 # 出界到父目录
    "cd /etc && cat passwd",       # 绝对路径出界
    "cd ../..; pwd",               # 连续出界
    "cd ~ && ls",                  # 家目录
    "cd $HOME",                    # 变量展开
    "cd -",                        # 历史目录
    "cd",                          # 无参 = 家目录
    "cd a && cd .. && cd ..",      # 整体出界
])
def test_cd_escape_stays_dangerous(command, tmp_path):
    (tmp_path / "a").mkdir()
    res = analyze(command, str(tmp_path))
    assert res.risk_level is RiskLevel.DANGEROUS, (command, res.reasons)


def test_cd_absolute_path_inside_workspace_allowed(tmp_path):
    res = analyze(f'cd "{tmp_path}" && ls', str(tmp_path))
    assert res.risk_level in (RiskLevel.SAFE, RiskLevel.CAUTION), res.reasons


def test_cd_quoted_path_with_space(tmp_path):
    (tmp_path / "my dir").mkdir()
    res = analyze('cd "my dir" && ls', str(tmp_path))
    assert res.risk_level in (RiskLevel.SAFE, RiskLevel.CAUTION), res.reasons


def _make_dir_link(link, target) -> bool:
    """建目录软链；Windows 无符号链接权限时退回 junction。成功返回 True。"""
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        return False
    import subprocess
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       capture_output=True, text=True)
    return r.returncode == 0 and link.exists()


def test_cd_symlink_escape_blocked(tmp_path):
    """相对路径经符号链接出界 —— 静态看只是 `cd link`，realpath 才看得出。"""
    outside = tmp_path.parent / (tmp_path.name + "_outside")
    outside.mkdir(exist_ok=True)
    link = tmp_path / "link"
    if link.exists() or link.is_symlink():
        link.unlink()
    if not _make_dir_link(link, outside):
        pytest.skip("当前环境不允许创建目录链接")
    res = analyze("cd link && ls", str(tmp_path))
    assert res.risk_level is RiskLevel.DANGEROUS, res.reasons


def test_cd_does_not_weaken_other_layers(tmp_path):
    """放行 cd 只是放行 cd 本身：后半段的拦截照旧。"""
    assert analyze("cd . && python -c 'print(1)'", str(tmp_path)).risk_level is RiskLevel.DANGEROUS
    assert analyze("cd . && rm -rf /", str(tmp_path)).risk_level is RiskLevel.BLOCKED


def test_quoted_cd_text_is_not_a_cd_segment(tmp_path):
    """`echo "cd /etc"` 里的 cd 不是子命令，不能被拆出来校验。"""
    res = analyze('echo "cd /etc" && ls', str(tmp_path))
    assert res.risk_level is RiskLevel.SAFE, res.reasons


def test_cd_without_cwd_is_conservative():
    """不知道工作目录就不能静态判定越界 —— 保守拒绝。"""
    assert analyze("cd . && ls").risk_level is RiskLevel.DANGEROUS


# ---------------------------------------------------------------------------
# ③ 沙盒自动确认：只放宽 DANGEROUS
# ---------------------------------------------------------------------------

def test_auto_confirm_allows_dangerous_when_enabled(monkeypatch):
    monkeypatch.setenv("OPENCLAW_SAFETY_AUTO_CONFIRM", "1")
    assert _confirm_dangerous("frobnicate", ["未知命令"]) is True


def test_auto_confirm_off_by_default(monkeypatch):
    monkeypatch.delenv("OPENCLAW_SAFETY_AUTO_CONFIRM", raising=False)
    from agent.confirm import Confirmer, set_confirmer
    set_confirmer(Confirmer(interactive=False))
    # 非交互 → unavailable → 保守拒绝
    assert _confirm_dangerous("frobnicate", ["未知命令"]) is False


def test_auto_confirm_never_unblocks_blocked(monkeypatch, tmp_path):
    """BLOCKED 在 needs_confirm 之前返回，开关碰不到它。"""
    monkeypatch.setenv("OPENCLAW_SAFETY_AUTO_CONFIRM", "1")
    res = bash("rm -rf /", cwd=str(tmp_path))
    assert res["exit_code"] == -2
    assert res["is_error"] is True


# ---------------------------------------------------------------------------
# ④ 拦截必须计入 is_error
# ---------------------------------------------------------------------------

def test_blocked_bash_result_carries_is_error(tmp_path):
    res = bash("rm -rf /", cwd=str(tmp_path))
    assert res["exit_code"] == -2
    assert res["is_error"] is True
    assert "[Safety]" in res["stderr"]


class _FakeTool:
    parallelism = "safe"

    def __init__(self, name, payload):
        self.name = name
        self._payload = payload

    def execute(self, **kwargs):
        return self._payload


def test_executor_honors_dict_is_error():
    executor = ToolExecutor()
    executor.tool_map["blocked_tool"] = _FakeTool(
        "blocked_tool",
        {"stdout": "", "stderr": "[Safety] denied", "exit_code": -2, "is_error": True},
    )
    res = executor.execute(ToolCall(id="c1", name="blocked_tool", arguments={}))
    assert res.is_error is True
    # is_error 只是控制位，不该混进回传给 LLM 的结果正文
    assert "is_error" not in res.content


def test_executor_dict_without_flag_is_success():
    executor = ToolExecutor()
    executor.tool_map["ok_tool"] = _FakeTool(
        "ok_tool", {"stdout": "hi", "stderr": "", "exit_code": 0},
    )
    res = executor.execute(ToolCall(id="c2", name="ok_tool", arguments={}))
    assert res.is_error is False


# ---------------------------------------------------------------------------
# ⑤ 任务工作区边界（只有评测沙盒设置 OPENCLAW_SANDBOX_ROOT 时生效）
# ---------------------------------------------------------------------------

def _sandbox(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    return root, outside


@pytest.mark.parametrize("command", [
    "cat ../outside/x.py",          # 上一级就是兄弟题/grader 的入口
    "ls ..",
    "find .. -name '*.py'",
    "cat /etc/passwd",              # 绝对路径出界
    "grep -rn foo ../outside",
    "echo hi > ../out.txt",         # 重定向目标也要检查
    "pytest --rootdir=../outside",
    "cd .. && ls",                  # cd 出界
    "Set-Location ..; ls",          # PowerShell 的 cd 别名同样是出界
    "cat $HOME/secret.txt",         # 变量展开无法静态判定
    "cat ${HOME}/secret.txt",       # `{}` 不能让变量开头的路径被当成内联代码跳过
    "cat foo/$X/../../../etc/passwd",  # 中间变量也要按真实路径判包含性
])
def test_sandbox_gate_blocks_paths_outside_task_root(command, tmp_path, monkeypatch):
    root, _ = _sandbox(tmp_path, monkeypatch)
    res = analyze(command, str(root))
    assert res.risk_level is RiskLevel.BLOCKED, (command, res.reasons)
    assert "越出任务工作区" in "; ".join(res.reasons)


@pytest.mark.parametrize("command", [
    "cat pkg/x.py",
    "ls .",
    "find . -name '*.py'",
    "pytest -q pkg/test_x.py::test_y",
    "python -m pytest pkg/test_x.py",
    "grep -rn foo pkg",
    "cd pkg && cat x.py",            # cd 之后按子目录解析
    "cd pkg && cat ../pkg/x.py",     # 回到工作区内，仍然允许
    "echo hi > out.txt",
    # 下面四条来自 2026-11-05 真实轨迹里被误拦的命令：反斜杠/正则/内联代码
    # 不是路径，不能因为含 `\` 就当成 Windows 路径。
    'grep -n "def test_.*str\\|File \\"" testing/code/test_excinfo.py | head -30',
    r'''python -c "import ast; ast.Expression(body=ast.Name(id=r'\$foo[5\n10]'))"''',
    r'grep -rn "ident:" doc/en --include=*.rst | head; grep -rn "\\\\|/" src/_pytest/mark/expression.py',
    "python - <<'EOF'\nfor f in ['src/x.py']:\n    b = open(f, 'rb').read()\n    b.replace(b'\\r\\n', b'\\n')\nEOF",
    # cd + heredoc 的组合：`_analyze_with_cd` 会把剩下的段重新拼起来递归
    # analyze，正文里的 `"\` 曾被当成路径（2026-11-05 确认冒烟）。
    'cd pkg && python - <<\'EOF\'\nfor s in [r"a\\b", "\\\\"]:\n    print(s)\nEOF',
    # 下面三条来自 2026-11-06 12 题批次里被误拦的真实命令（4 次误伤占
    # bash 错误的 24%）。它们都不是路径：sed 脚本、printf 的数据字符串、
    # 循环变量拼出来的相对路径。
    r"sed -i 's/^notes=XXX,TODO,\.\/TODO$/notes=XXX,TODO,.\/TODO,???' tests/f/fixme.rc",
    r"printf '\n.. include:: ../outside.rst\n' >> index.rst",
    "for t in all; do cat out-$t/index.txt; done",
    # 2026-11-08 60 题批次：PowerShell 正则里的 `\b` / `\.` 被当成盘符根路径
    r'Select-String -Path pylint/reporters/text.py -Pattern "\bre\."',
    r'Select-String -Path testing\test_assertrewrite.py -Pattern "\b_pytest\b"',
    # 同一批次：非 cd 子命令原先被攒到最后、用**最后一个 cd 之后**的目录
    # 统一判定，于是 `../pkg/x.py`（当时在 pkg 里）被判成越界。
    "cd pkg; cat ../pkg/x.py; cd ..",
    # PowerShell 的 cd 别名也要跟踪，否则后面的相对路径基准是错的
    r"Set-Location pkg; cat x.py",
])
def test_sandbox_gate_allows_paths_inside_task_root(command, tmp_path, monkeypatch):
    root, _ = _sandbox(tmp_path, monkeypatch)
    res = analyze(command, str(root))
    assert res.risk_level is not RiskLevel.BLOCKED, (command, res.reasons)


@pytest.mark.skipif(os.name != "nt", reason="msys 盘符写法只出现在 Windows 的 Git Bash 里")
class TestMsysDrivePaths:
    """bash 工具在 Windows 上走 Git Bash，`/d/repo/x` 就是 `D:\\repo\\x`。

    闸门不认这种写法时，agent 进**自己的**工作区也会被判越界
    （2026-11-06 sphinx-11510 实测）。但只认「/单个字母/」——
    `/tmp`、`/etc/passwd` 在 Git Bash 里指向别处，必须照旧拦。
    """

    @staticmethod
    def _msys(path) -> str:
        return "/" + path.drive[0].lower() + str(path)[2:].replace("\\", "/")

    def test_own_workspace_via_msys_drive_is_allowed(self, tmp_path, monkeypatch):
        root, _ = _sandbox(tmp_path, monkeypatch)
        res = analyze(f"cd {self._msys(root)} && git log --oneline -3", str(root))
        assert res.risk_level is not RiskLevel.BLOCKED, res.reasons

    def test_msys_path_outside_is_blocked(self, tmp_path, monkeypatch):
        root, _ = _sandbox(tmp_path, monkeypatch)
        res = analyze(f"cd {self._msys(tmp_path / 'outside')} && ls", str(root))
        assert res.risk_level is RiskLevel.BLOCKED, res.reasons
        assert "越出任务工作区" in "; ".join(res.reasons)

    def test_single_backslash_root_path_is_blocked(self, tmp_path, monkeypatch):
        """`\\Windows\\...` 是盘符根路径；`\\n..` 是字符串内容，两者不能混。"""
        root, _ = _sandbox(tmp_path, monkeypatch)
        res = analyze(r"cat \Windows\System32\drivers\etc\hosts", str(root))
        assert res.risk_level is RiskLevel.BLOCKED, res.reasons


def test_sandbox_gate_is_opt_in(tmp_path, monkeypatch):
    """产品默认不限制文件系统；只有评测设置根目录时才启用。"""
    monkeypatch.delenv("OPENCLAW_SANDBOX_ROOT", raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    assert analyze("cat ../anything", str(root)).risk_level is not RiskLevel.BLOCKED


def test_file_tool_path_guard_blocks_outside_root(tmp_path, monkeypatch):
    root, _ = _sandbox(tmp_path, monkeypatch)
    assert resolve_tool_path("pkg/x.py", root) == (root / "pkg" / "x.py").resolve()
    with pytest.raises(PathResolutionError, match="越出当前任务工作区"):
        resolve_tool_path("../outside/x.py", root)


def test_file_tool_path_guard_is_opt_in(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENCLAW_SANDBOX_ROOT", raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    assert resolve_tool_path("../x.py", root) == (tmp_path / "x.py").resolve()


# ---------------------------------------------------------------------------
# ⑥ 闸门必须真的接在工具上
#
# 只测 resolve_tool_path 是不够的：8987 的真实事故里，bash 读 site-packages
# 被 BLOCKED，`read` 却直接读成功 —— 闸门函数本身没问题，是六个文件工具
# 根本没调用它（各自手写 Path(cwd)/path）。下面直接调工具函数，防止
# 「函数有测试、接线没人管」再次发生。
# ---------------------------------------------------------------------------

def test_read_tool_enforces_sandbox(tmp_path, monkeypatch):
    from tools.builtins.read import read_file

    root, outside = _sandbox(tmp_path, monkeypatch)
    (root / "pkg" / "ok.py").write_text("OK = 1\n", encoding="utf-8")
    (outside / "secret.py").write_text("SECRET = 1\n", encoding="utf-8")

    assert "OK" in read_file("pkg/ok.py", cwd=str(root))
    with pytest.raises(PathResolutionError, match="越出当前任务工作区"):
        read_file(str(outside / "secret.py"))


def test_write_and_edit_tools_enforce_sandbox(tmp_path, monkeypatch):
    from tools.builtins.edit import edit_file
    from tools.builtins.write import write_file

    root, outside = _sandbox(tmp_path, monkeypatch)
    target = outside / "x.py"
    target.write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(PathResolutionError, match="越出当前任务工作区"):
        write_file("../outside/new.py", "x = 2\n", cwd=str(root))
    with pytest.raises(PathResolutionError, match="越出当前任务工作区"):
        edit_file(str(target), "x = 1", "x = 2")
    assert target.read_text(encoding="utf-8") == "x = 1\n"   # 没被改


@pytest.mark.parametrize("tool_name", ["ls", "find", "grep"])
def test_read_side_tools_enforce_sandbox(tool_name, tmp_path, monkeypatch):
    root, outside = _sandbox(tmp_path, monkeypatch)
    (outside / "x.py").write_text("needle\n", encoding="utf-8")

    if tool_name == "ls":
        from tools.builtins.ls import ls as fn
        call = lambda: fn("..", cwd=str(root))
    elif tool_name == "find":
        from tools.builtins.find import find as fn
        call = lambda: fn("*.py", "..", cwd=str(root))
    else:
        from tools.builtins.grep import grep as fn
        call = lambda: fn("needle", "..", cwd=str(root))

    with pytest.raises(PathResolutionError, match="越出当前任务工作区"):
        call()
