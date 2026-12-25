"""把某个实例的 base_commit 导成一份**没有历史**的工作树。

两个关键动作，少一个评测就不可信：

1. **抹掉 git 历史**
   `git clone` 后 checkout 到 base_commit，`.git` 里仍然保留之后的提交——
   包括修复本身。agent 一句 `git log --all` / `git show` 就能抄到答案。
   所以这里用 `git archive <commit>` 导出纯工作树，再 `git init` 建一个
   只有 baseline 提交的新仓库。

2. **统一换行**
   Windows 上 clone 默认 `core.autocrlf=true`，`git archive` 会把源码导成
   CRLF，而 SWE-bench 的 test_patch 是 LF —— `git apply` 会报
   "patch does not apply"，但 GNU patch 能靠 fuzz 混过去，很容易误判成
   「这道题本身有问题」。所以 clone 之后第一件事就是 `core.autocrlf false`。

目录约定（grader 文件和 agent 工作树分开）：
    _work/repos/<name>              原始 blobless clone
    _work/tasks/<instance>/repo     agent 工作树
    _work/grader/<instance>/        test.patch / meta.json（运行期不落 gold.patch）

gold.patch 是官方答案，只在 `validate.py` 验证题目时使用。agent 运行期
调用 `checkout(..., with_gold=False)`，目录里不会出现这份答案；即使历史
运行留下过，也会被删掉。文件系统仍不是硬隔离（见 README），所以工具层
还有越界检查 + trace 审计兜底。
"""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .data import (
    CLONE_NAME,
    PACKAGE_ROOT,
    Candidate,
    find_full_arrow,
    load_candidates,
)

_WORK = Path(__file__).resolve().parent / "_work"
_REPOS = _WORK / "repos"
_TASKS = _WORK / "tasks"
_GRADER = _WORK / "grader"


def rmtree_force(path: Path) -> None:
    """删目录，先清掉只读位。

    Windows 上 git fetch 出来的 `.git/objects/pack/*.idx|*.pack` 是只读的，
    `shutil.rmtree` 会直接 WinError 5（access denied）。`--force` 重建工作树
    时必踩。这里在失败项上去掉只读属性再重试；用 `onerror` 而不是 3.12 的
    `onexc`，保持对 3.9 可用。
    """

    def _onerror(func, fullname, _excinfo):  # noqa: ANN001 —— shutil 的回调签名
        os.chmod(fullname, stat.S_IWRITE)
        func(fullname)

    if path.exists():
        shutil.rmtree(path, onerror=_onerror)


@dataclass(frozen=True)
class Workspace:
    instance_id: str
    repo: str
    version: str
    repo_dir: Path
    grader_dir: Path

    @property
    def package_root(self) -> str:
        return PACKAGE_ROOT[self.repo]


def repo_url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


def ensure_clone(repo: str, *, work: Path | None = None) -> Path:
    """准备一个空的本地仓库（只登记 remote，不拉任何提交）。

    不用 `git clone`：sphinx 这类仓库 blobless 全历史 clone 在本机网络下
    600s 都拉不完，而一次验证只用得到一两个 base_commit。改成 `git init`
    + remote，按需 fetch 单个提交（见 ensure_commit）。

    pytest / seaborn / flask 早期已用 blobless clone 建好了目录，这里
    只要 `.git` 有效就继续复用。
    """
    name = CLONE_NAME[repo]
    root = (work or _WORK) / "repos"
    dest = root / name
    if _is_git_repo(dest):
        return dest

    # 中断的 clone 会留下半个目录，不能当好的复用
    if dest.exists():
        rmtree_force(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-q", str(dest)])
    _run(["git", "-C", str(dest), "remote", "add", "origin", repo_url(repo)])
    _run(["git", "-C", str(dest), "config", "core.autocrlf", "false"])
    return dest


def _is_git_repo(path: Path) -> bool:
    """必须是**自己的**仓库 —— 只看 rev-parse 会误判。

    `_work/repos/` 在 OpenClaw 仓库内部。如果某个 clone 只留下半个
    `.git`（没有 HEAD），`git -C <dir> rev-parse --git-dir` 会一路向上
    找到 OpenClaw 自己的 `.git` 并返回成功，于是坏目录被当成可用仓库，
    后面 remote/fetch 全打在 OpenClaw 仓库上。
    """
    if not (path / ".git" / "HEAD").exists():
        return False
    proc = _run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], check=False)
    if proc.returncode != 0:
        return False
    return Path(proc.stdout.strip()).resolve() == path.resolve()


@contextmanager
def _fetch_lock(clone: Path, *, timeout: float = 900.0):
    """同一个仓库的 clone 一次只允许一个进程 fetch。

    `_work/repos/<name>` 是整个仓库共享的，而多个环境可以并行验证。
    git fetch 会写 `.git/shallow.lock`，并发时后到的进程直接失败：
        fatal: Unable to create '.../.git/shallow.lock': File exists
    这不是数据问题，但整题会被记成 error。用一个独占创建的锁文件串行化，
    跨进程有效（Windows 没有 fcntl）。
    """
    lock = clone / ".fetch.lock"
    deadline = time.time() + timeout
    fd = None
    while time.time() < deadline:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            time.sleep(0.5)
    if fd is None:
        raise TimeoutError(f"等 fetch 锁超时：{lock}（确认没有别的进程在跑后删掉它）")
    try:
        yield
    finally:
        os.close(fd)
        try:
            lock.unlink()
        except FileNotFoundError:
            pass


def _fetch_commit(clone: Path, commit: str):
    return _run(
        ["git", "-C", str(clone), "fetch", "--depth=1", "origin", commit],
        check=False,
        timeout=900,
    )


def _is_worktree(path: Path) -> bool:
    """目录是否是**建好且可 reset** 的工作树。

    只判断 `exists()` 不够：上一次进程被中断会留下空目录，或者只有
    `git init` 没有 baseline 提交。checkout() 看到目录在就跳过导出，
    随后 `git checkout -- .` 直接报
        error: pathspec '.' did not match any file(s) known to git
    这几种半成品必须当成不存在，重新导出。
    """
    if not _is_git_repo(path):
        return False
    proc = _run(
        ["git", "-C", str(path), "rev-parse", "--verify", "--quiet", "HEAD"],
        check=False,
    )
    return proc.returncode == 0


def ensure_commit(clone: Path, commit: str) -> None:
    """确保某个提交在本地存在；不存在就单独 fetch 它。

    `--depth=1` 只拿这一个快照，不带历史，也不带别的分支。文件内容一起
    拉下来（不加 --filter），这样 `git archive` 不用再联网按需取 blob。
    """
    exists = _run(
        ["git", "-C", str(clone), "cat-file", "-e", f"{commit}^{{commit}}"], check=False
    )
    if exists.returncode == 0:
        return

    with _fetch_lock(clone):
        # 等锁期间别的进程可能已经把它 fetch 下来了，先复查一次。
        exists = _run(
            ["git", "-C", str(clone), "cat-file", "-e", f"{commit}^{{commit}}"],
            check=False,
        )
        if exists.returncode == 0:
            return

        proc = _fetch_commit(clone, commit)
        if proc.returncode != 0 and "shallow.lock" in (proc.stdout + proc.stderr):
            # 上次进程被中断留下的锁。现在已经独占，删掉重试一次。
            stale = clone / ".git" / "shallow.lock"
            if stale.exists():
                stale.unlink()
            proc = _fetch_commit(clone, commit)
        if proc.returncode != 0:
            raise RuntimeError(
                f"命令失败: git -C {clone} fetch --depth=1 origin {commit}\n"
                f"{proc.stdout}\n{proc.stderr}"
            )


def _write_grader_files(
    grader_dir: Path, cand: Candidate, text: dict, *, with_gold: bool,
) -> None:
    """写判分素材。`with_gold=False` 时确保目录里没有官方答案。"""
    grader_dir.mkdir(parents=True, exist_ok=True)
    _write_text(grader_dir / "test.patch", text["test_patch"])
    gold_path = grader_dir / "gold.patch"
    if with_gold:
        _write_text(gold_path, text["patch"])
    else:
        # 历史批次（或刚跑过的 validate）可能已经把它写下来了。
        # 只“本次不写”不够 —— 文件还在，agent 照样能 cat 到。
        gold_path.unlink(missing_ok=True)
    _write_text(
        grader_dir / "meta.json",
        json.dumps(
            {
                "instance_id": cand.instance_id,
                "repo": cand.repo,
                "version": cand.version,
                "base_commit": cand.base_commit,
                "fail_to_pass": list(cand.fail_to_pass),
                "pass_to_pass": list(cand.pass_to_pass),
                "problem_statement": text["problem_statement"],
                "hints_text": text.get("hints_text", ""),
                "environment_setup_commit": text.get("environment_setup_commit", ""),
                "package_root": PACKAGE_ROOT[cand.repo],
            },
            ensure_ascii=False,
            indent=2,
        ),
    )


def checkout(
    cand: Candidate,
    *,
    work: Path | None = None,
    force: bool = False,
    with_gold: bool = True,
) -> Workspace:
    """导出 base_commit 工作树 + 建 baseline 提交 + 写判分素材。

    with_gold=False 用于 agent 运行期：不写 `gold.patch`，并删除历史运行
    留下的那一份。官方答案只该在 `validate.py` 筛题时出现在盘上。
    """
    base = work or _WORK
    repo_dir = base / "tasks" / cand.instance_id / "repo"
    grader_dir = base / "grader" / cand.instance_id

    if force and repo_dir.exists():
        rmtree_force(repo_dir)
    if force and grader_dir.exists():
        rmtree_force(grader_dir)

    text = _read_instance_text(cand.instance_id)
    if not _is_worktree(repo_dir):
        # 空目录 / 没有 baseline 提交的半成品都重建（见 _is_worktree）。
        if repo_dir.exists():
            rmtree_force(repo_dir)
        clone = ensure_clone(cand.repo, work=base)
        repo_dir.mkdir(parents=True, exist_ok=True)
        _git_archive_extract(clone, cand.base_commit, repo_dir)
        _init_baseline(repo_dir)
        _bootstrap(cand.repo, repo_dir, cand.version)

    _write_grader_files(grader_dir, cand, text, with_gold=with_gold)

    return Workspace(
        instance_id=cand.instance_id,
        repo=cand.repo,
        version=cand.version,
        repo_dir=repo_dir,
        grader_dir=grader_dir,
    )


def reset(ws: Workspace) -> None:
    """回到 baseline：丢弃所有跟踪文件改动，删掉所有未跟踪文件。

    `git clean -fd` **不加 -x**：`_version.py` 这类 bootstrap 生成的文件
    被 .gitignore 忽略，清掉的话下一轮测试会 import 失败。
    """
    _run(["git", "-C", str(ws.repo_dir), "checkout", "--", "."])
    _run(["git", "-C", str(ws.repo_dir), "clean", "-fd"])
    # 重新补一遍生成文件：`clean -fd` 不会删被 ignore 的文件，但不同仓库的
    # .gitignore 写法不一，不能指望它一定被 ignore。
    _bootstrap(ws.repo, ws.repo_dir, ws.version)


def apply_patch(ws: Workspace, name: str) -> None:
    """应用 grader 目录下的补丁；失败时把 git 的原始输出带进异常。"""
    patch = ws.grader_dir / name
    proc = _run(
        ["git", "-C", str(ws.repo_dir), "apply", "-v", str(patch)],
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"{ws.instance_id}: 应用 {name} 失败\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )


def _git_archive_extract(clone: Path, commit: str, dest: Path) -> None:
    """`git archive` 导出纯工作树。

    用 Python 解 tar 而不是 `git archive | tar -x`：后者依赖系统里有
    GNU tar，从 PowerShell 直接跑脚本时不一定有。
    """
    ensure_commit(clone, commit)
    proc = subprocess.run(
        ["git", "-C", str(clone), "archive", "--format=tar", commit],
        capture_output=True,
        timeout=600,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git archive 失败: {commit}\n{proc.stderr.decode('utf-8', 'replace')}"
        )
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
        try:
            tar.extractall(dest, filter="data")
        except TypeError:  # Python < 3.12 没有 filter 参数
            tar.extractall(dest)


def _init_baseline(repo_dir: Path) -> None:
    # git init 后立刻关掉 autocrlf：否则 `git add` 会把 LF 规范化成
    # CRLF（或反过来），后面 `git diff` 与补丁就对不上了。
    _run(["git", "-C", str(repo_dir), "init", "-q"])
    _run(["git", "-C", str(repo_dir), "config", "core.autocrlf", "false"])
    _run(["git", "-C", str(repo_dir), "config", "user.email", "bench@local"])
    _run(["git", "-C", str(repo_dir), "config", "user.name", "bench"])
    _run(["git", "-C", str(repo_dir), "add", "-A"])
    _run(
        ["git", "-C", str(repo_dir), "commit", "-qm", "baseline"],
        timeout=300,
    )


def _bootstrap(repo: str, repo_dir: Path, version: str) -> None:
    """补上构建时才生成、但测试运行时需要的文件。

    pytest 的 `_pytest._version` 由 setuptools_scm 在安装时生成。我们只用
    PYTHONPATH 指向源码，不装包，所以这里按版本号补一个最小实现。
    只补 `version` 不够——`_pytest/__init__.py` 同时 import `version_tuple`，
    缺了会走 ImportError 分支变成 "unknown"，pytest 自己会报
    InvalidVersion。两个都要写。
    """
    if repo == "pytest-dev/pytest":
        parts = [int(x) for x in version.split(".") if x.isdigit()]
        while len(parts) < 3:
            parts.append(0)
        text = (
            f'version = "{".".join(str(p) for p in parts)}"\n'
            f"version_tuple = {tuple(parts)}\n"
        )
        _write_text(repo_dir / "src" / "_pytest" / "_version.py", text)


_INSTANCE_CACHE: dict[str, dict] | None = None


def _read_instance_text(instance_id: str) -> dict:
    """从 arrow 里取一道题的原始文本字段（patch / test_patch / issue）。

    按 instance_id 缓存整张表：一次验证会连续取十几道题，每题都把 2294 行
    的 patch 文本重新 to_pylist() 一遍纯属浪费（实测单次约 2~3 秒）。
    """
    global _INSTANCE_CACHE
    if _INSTANCE_CACHE is None:
        import pyarrow.ipc as ipc

        with ipc.open_stream(str(find_full_arrow())) as reader:
            _INSTANCE_CACHE = {r["instance_id"]: r for r in reader.read_all().to_pylist()}
    try:
        return _INSTANCE_CACHE[instance_id]
    except KeyError:
        raise KeyError(f"数据集里没有 {instance_id}") from None


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def _run(cmd: list[str], *, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"命令失败: {' '.join(cmd)}\n{proc.stdout}\n{proc.stderr}")
    return proc


if __name__ == "__main__":  # 手动导一题看看
    cands = load_candidates(repos=["pytest-dev/pytest"])
    ws = checkout(cands[0], force=True)
    print(ws.repo_dir)
    print(ws.grader_dir)
