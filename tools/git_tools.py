"""git 版本控制集成 — 把「代码历史」交给 git，记忆系统只管「决策/对话历史」。

分工：
  - git 管「代码内容」的版本演进（哪一版、diff、谁改的）
  - memory_search 管「当时为什么这么改、结论是什么」
  二者通过 commit 信息里的语义（而不是互相替代）衔接。

自动提交由已完成任务的产物和文件基线限定，需显式启用。
显式提交工具和原有辅助函数保留本地提交入口。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

from tools.builtins.tool_def import PARALLEL_EXCLUSIVE, Tool, ToolOutput
from tools.verification.verify import VERIFY_TOOL_TIMEOUT


def auto_commit_enabled() -> bool:
    return os.environ.get("OPENCLAW_AUTO_COMMIT", "").strip().lower() in {"1", "true", "yes", "on"}


def commit_task_artifacts(message, root, baselines, artifacts):
    """Commit changed task-owned paths while preserving unrelated staged changes."""
    from tools.git_boundary import verify_git_root

    root = Path(root).resolve()
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}

    def run(*args):
        return subprocess.run(["git", "--literal-pathspecs", *args], cwd=root, env=env,
                              capture_output=True, timeout=15)

    selected = []
    staged = False
    try:
        verify_git_root(root, env=env)
        if run("rev-parse", "--verify", "HEAD").returncode != 0:
            return "自动提交需要已有的 Git 基线。", False
        for name, digest in artifacts.items():
            if name not in baselines:
                continue
            path = Path(name)
            target = (root / path).resolve()
            if path.is_absolute() or target != root / path or not target.is_relative_to(root) or not target.is_file():
                continue
            data = target.read_bytes()
            if hashlib.sha256(data).hexdigest() != digest:
                continue
            relative = path.as_posix()
            head = run("show", "HEAD:" + relative)
            baseline = baselines[name]
            if head.returncode == 0:
                if baseline != hashlib.sha256(head.stdout).hexdigest():
                    continue
                if data == head.stdout:
                    continue
                summary = run("diff", "--summary", "HEAD", "--", relative)
                if summary.returncode != 0 or summary.stdout:
                    continue
            elif baseline is not None:
                continue
            if run("diff", "--cached", "--quiet", "--", relative).returncode != 0:
                continue
            selected.append(relative)
        if not selected:
            return "没有符合本任务提交范围的改动。", False
        # --only prevents previously staged unrelated files from joining the commit.
        staged = True
        added = run("add", "--", *selected)
        if added.returncode != 0:
            return "自动提交暂存失败。", False
        committed = run("commit", "--only", "-m", message, "--", *selected)
        if committed.returncode != 0:
            return "自动提交失败，改动已留在工作区。", False
        staged = False
        return "已提交本任务产物：" + "、".join(selected), True
    except subprocess.TimeoutExpired as exc:
        from tools.executor import UncertainToolTimeout

        staged = False
        raise UncertainToolTimeout("Git timed out. Inspect the index and HEAD before retrying.") from exc
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return f"自动提交未完成：{exc}", False
    finally:
        if staged:
            try:
                run("reset", "-q", "HEAD", "--", *selected)
            except (OSError, subprocess.SubprocessError):
                pass


def _run_git(args: list[str], project_root: Path) -> subprocess.CompletedProcess:
    """在 project_root 下执行 git 命令（list 传参，不经过 shell，message 无注入风险）。"""
    return subprocess.run(
        ["git", *args],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def commit_if_repo(message: str, project_root: Path | str) -> str:
    """在 project_root 下执行 git add -A + commit（本地，无 push）。

    安全兜底：非 git 仓库 / 无改动 / git 不存在 / 命令失败时，
    都不抛异常，返回描述性文本，供调用方打印或忽略。

    Returns:
        状态描述，如「已提交 abc123: 修复 xxx」或「没有文件改动，跳过提交。」
    """
    return _commit_if_repo(message, project_root)[0]


def _commit_if_repo(message: str, project_root: Path | str) -> tuple[str, bool]:
    """commit_if_repo 的内部实现，额外返回**是否真的提交了**。

    git_commit 工具需要这个布尔来区分「提交了」和「没东西可提交」，
    才能把「验证红了但仍然提交」记为 committed_while_red。
    对外仍保留 commit_if_repo 的字符串签名，不动已有调用方。
    """
    root = Path(project_root)
    if not (root / ".git").exists():
        return "不是 git 仓库，跳过提交。", False

    msg = (message or "").strip() or "auto commit"

    try:
        st = _run_git(["status", "--porcelain"], root)
        if st.returncode != 0:
            return f"git status 失败，跳过提交：{st.stderr.strip()[:200]}", False
        if not st.stdout.strip():
            return "没有文件改动，跳过提交。", False

        add = _run_git(["add", "-A"], root)
        if add.returncode != 0:
            return f"git add 失败，跳过提交：{add.stderr.strip()[:200]}", False

        cm = _run_git(["commit", "-m", msg], root)
        if cm.returncode != 0:
            return f"git commit 失败，跳过提交：{cm.stderr.strip()[:200]}", False

        rev = _run_git(["rev-parse", "--short", "HEAD"], root)
        short = rev.stdout.strip() if rev.returncode == 0 else "?"
        return f"已提交 {short}: {msg}", True
    except FileNotFoundError:
        return "未找到 git 可执行文件，跳过提交。", False
    except Exception as e:  # noqa: BLE001 — 任何失败都不应打断记忆/会话流程
        return f"git 提交失败，跳过：{e}", False


def commit_with_verify(
    message: str,
    project_root: Path | str,
    blocking: bool = False,
) -> str:
    """自动提交路径（goal 完成 / 会话结束）用的入口：验证 + 提交。

    与 make_git_commit_tool 的区别是**这里的验证永不阻断**：
    这两条路径没有 LLM 在等着响应，失败也没有人能去修 ——
    把提交卡住只会让改动永远留在工作区、下次覆盖时更容易丢。
    失败信息照常写进返回文本，供报告和日志采集（这就是第 4 步的输入）。

    验证过程本身出任何问题都不影响提交 —— 最坏情况退化成纯提交。
    """
    return commit_with_verify_status(message, project_root, blocking)[0]


def commit_with_verify_status(
    message: str,
    project_root: Path | str,
    blocking: bool = False,
) -> tuple[str, dict]:
    """commit_with_verify 的内部实现，额外返回可埋点的提交结论。

    自动提交发生在 goal_complete 里，没有 git_commit 工具调用；
    要统计「验证红了但仍然提交」，就必须把这个结论带回工具 metadata。
    """
    report = None
    try:
        from tools.verification.verify import verify_changes
        report = verify_changes(project_root, blocking=blocking)
        verification = report.summary()
    except Exception as e:                              # noqa: BLE001
        verification = f"验证未能执行：{type(e).__name__}: {e}"

    commit_result, committed = _commit_if_repo(message, project_root)
    meta = {
        "committed": committed,
        "committed_while_red": bool(
            committed and report is not None and not report.ok),
        "verification_ok": (
            report.ok if report is not None and report.ran else None),
    }
    if commit_result.startswith("没有文件改动") or commit_result.startswith("不是 git 仓库"):
        return commit_result, meta
    return f"{commit_result}\n验证：{verification}", meta


def make_git_commit_tool(project_root: Path | str) -> Tool:
    """返回受控的 git_commit 工具（只暴露 message，内部只做本地 add+commit）。

    提交前会跑一遍改动相关的验证（见 tools/verification/verify.py）。
    verify=False 可关掉 —— 有些仓库没有可跑的检查命令，或用户就想要纯提交。
    """

    def git_commit(message: str, verify: bool = True) -> str:
        if not verify:
            text, committed = _commit_if_repo(message, project_root)
            return ToolOutput(text, {
                "committed": committed,
                # 没跑验证 → 既不能说红也不能说绿。None = 没观测到。
                "committed_while_red": False,
                "verification_ok": None,
            })
        from tools.verification.verify import verify_and_commit
        text, report, committed = verify_and_commit(project_root, message)
        # committed_while_red：验证有失败、但仍然提交了。
        # 默认 blocking=False 时这是常态（文本里只写「仅供参考，未阻止提交」），
        # 以前这个事实只活在自然语言里，报告统计不到。
        return ToolOutput(text, {
            "committed": committed,
            "committed_while_red": bool(committed and not report.ok),
            # 一条命令都没跑（纯文档改动等）→ None，不要记成 True 冒充「验证过」。
            "verification_ok": report.ok if report.ran else None,
        })

    return Tool(
        name="git_commit",
        description=(
            "把当前工作目录的代码改动提交到本地 git 仓库（git add -A + commit，不推送）。"
            "提交前会自动跑一遍针对本次改动的语法/测试检查，结果附在返回里。"
            "仅当你完成一次有意义的代码改动、想主动留下一个版本快照时调用。"
            "该调用会提交工作树中的所有改动，仅在用户明确要求时使用。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": "提交信息，一句话说明这次改了什么（如「修复 Blueprint 空 name 校验」）",
                },
                "verify": {
                    "type": "boolean",
                    "description": "是否在提交前跑验证（默认 true）。仅当明确知道无需验证时才传 false。",
                },
            },
            "required": ["message"],
        },
        fn=git_commit,
        parallelism=PARALLEL_EXCLUSIVE,
        # 和 goal_complete 同一条验证链路：verify_before_commit 会跑
        # pytest，单条命令预算 120s。声明为 30s 的默认值会让验证被腰斩。
        timeout=VERIFY_TOOL_TIMEOUT,
    )
