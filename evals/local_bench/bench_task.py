"""把 local_bench 验证过的实例包装成 run_eval 能驱动的 Task。

和 `evals/tasks_swe.py` 的区别：
    tasks_swe 的沙盒是从零造的小仓库；
    这里的沙盒是 **SWE-bench 原始仓库的真实工作树**（`_work/tasks/<id>/repo`），
    判分走 FAIL_TO_PASS / PASS_TO_PASS 节点，和官方 harness 同一个口径。

agent 能看到的只有 problem statement：
    `test.patch` 在 agent 跑完之后才应用，`gold.patch` 全程不碰。
    这是 SWE-bench 的基本协议 —— 否则「修好了」可能只是照抄了测试。

判分流程（对齐官方）：
    1. 恢复被 agent 改过的测试文件（防止改测试作弊），并记下碰过哪些
    2. `git apply test.patch`
    3. 一条 pytest 命令跑 F2P + P2P 涉及的全部文件
    4. F2P 必须全部通过；P2P 不允许 FAILED / ERROR
    5. `reset()` 回到 baseline，下一个任务从干净状态开始

为什么不复用 validate._judge：
    那个判据是「buggy 上必须失败 / gold 上必须通过」，用来筛题；
    这里只有 agent 的一份结果，要判的是「F2P 修没修好、P2P 有没有回归」，
    门槛不同，混用会把通过率算错。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_EVALS = _PROJECT_ROOT / "evals"
for _p in (str(_EVALS), str(_PROJECT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from local_bench.data import Candidate, _diff_files, load_candidates  # noqa: E402
from local_bench.envs import ensure_venv, venv_python  # noqa: E402
from local_bench.fetch import (  # noqa: E402
    Workspace,
    _is_git_repo,
    apply_patch,
    checkout,
    reset,
    rmtree_force,
)
from local_bench.tmpdirs import TMP  # noqa: E402
from local_bench.runner import (  # noqa: E402
    FAILED_STATES,
    PASSED_STATES,
    RunResult,
    run_nodes,
)
from tasks import Task  # noqa: E402

VALIDATION_FILE = Path(__file__).resolve().parent / "out" / "validation.json"

# 判分结果旁路文件：grade() 在子进程里跑，返回值只能带 (passed, reason)，
# F2P/P2P 明细和「有没有改测试」需要单独落盘，父进程跑完再读。
GRADE_SIDECAR = "agent_grade.json"


# ---------------------------------------------------------------------------
# 候选与已验证实例
# ---------------------------------------------------------------------------

def load_validation(path: Path | None = None) -> dict:
    payload = json.loads(Path(path or VALIDATION_FILE).read_text(encoding="utf-8"))
    rows = [r for r in payload.get("tasks", []) if r.get("status") == "ok"]
    return {r["instance_id"]: r for r in rows}


def validated_candidates(
    *,
    validation_path: Path | None = None,
    repos: list[str] | None = None,
) -> list[Candidate]:
    """只返回过了三重门的实例，按验证耗时从短到长排。

    顺序默认按 validation.json 里的 duration_s —— 冒烟时先跑最快的，
    能在最短时间内暴露链路问题，而不是先等一个 sphinx 大仓库。
    """
    rows = load_validation(validation_path)
    cands = load_candidates(repos=repos)
    order = {
        iid: (r.get("duration_s", 9e9), iid) for iid, r in rows.items()
    }
    out = [c for c in cands if c.instance_id in rows]
    out.sort(key=lambda c: order.get(c.instance_id, (9e9, c.instance_id)))
    return out


def _candidate(instance_id: str) -> Candidate:
    by_id = {c.instance_id: c for c in load_candidates()}
    try:
        return by_id[instance_id]
    except KeyError:
        raise KeyError(
            f"{instance_id} 不在静态候选里（可能被 max_patch_files / max_f2p "
            "等筛选条件排除）"
        ) from None


# ---------------------------------------------------------------------------
# git 小工具
# ---------------------------------------------------------------------------

def _git(repo: Path, *argv: str, timeout: float = 60.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _tracked_at(repo: Path, rev: str, rel: str) -> bool:
    return _git(repo, "cat-file", "-e", f"{rev}:{rel}").returncode == 0


def baseline_commit(repo: Path) -> str:
    """工作树的 baseline 提交（根提交）。

    不能直接用 HEAD：agent 可能用 git_commit 工具在沙盒里提交了自己的改动。
    那样 `git checkout -- .` 会「恢复」到 agent 的提交，判分和下一次运行
    都会带着上一次的改动。local_bench 的工作树由 `git archive` + 一次
    `git init/commit` 建出来，根提交就是 baseline；agent 若重写了历史，
    这里会取不到根提交而报错，宁可失败也不静默用错基线。
    """
    p = _git(repo, "rev-list", "--max-parents=0", "HEAD")
    shas = p.stdout.split()
    if p.returncode != 0 or len(shas) != 1:
        raise RuntimeError(
            f"{repo}: 找不到唯一的 baseline 根提交（{p.stderr.strip()[:200]}）"
        )
    return shas[0]


def reset_workspace(ws: Workspace, baseline: str) -> None:
    """硬回到 baseline：丢弃 agent 的改动**和提交**。"""
    _git(ws.repo_dir, "reset", "--hard", baseline)
    _git(ws.repo_dir, "clean", "-fd")
    # reset() 还会补一遍 bootstrap 生成、但被 .gitignore 忽略的文件
    reset(ws)


def _isolate_tasks() -> bool:
    return os.environ.get("OPENCLAW_ISOLATE_TASKS", "").strip().lower() in (
        "1", "true", "yes", "on")


def isolated_repo_dir(instance_id: str, run_id: str) -> Path:
    """每题一份独立工作副本的路径。

    放在 OpenClaw 仓库**外面**（`openclaw-bench-tmp`，和 tmpdirs 同一个
    根），而且父目录名是 `<run_id>__<instance_id>`。这样 agent 从 repo
    往上一级只看得到本题目录，不会像 `_work/tasks/` 那样直接看到一排
    兄弟题的名字。
    """
    def _safe(text: str) -> str:
        return "".join(c if c.isalnum() or c in "._-" else "_" for c in text)

    return TMP / "sandboxes" / f"{_safe(run_id or 'manual')}__{_safe(instance_id)}" / "repo"


def _ensure_isolated_copy(src: Path, dest: Path) -> None:
    """把 canonical 工作树复制成一次性的 agent 工作区。

    只复制，不做 `git worktree` / `--shared` clone：那两种方式会在副本里
    留下指向 canonical `.git` 的路径（worktree 的 `.git` 文件、objects
    alternates），等于把兄弟题的地址重新告诉 agent。
    """
    if dest.exists() and _is_git_repo(dest):
        return
    rmtree_force(dest.parent)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        src, dest, symlinks=True,
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"),
    )


def _unlink(path: Path) -> None:
    try:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink()
    except OSError:
        pass


def test_patch_files(ws: Workspace) -> list[str]:
    patch = (ws.grader_dir / "test.patch").read_text(encoding="utf-8")
    return sorted(_diff_files(patch))


def touched_test_files(
    ws: Workspace, files: list[str], baseline: str = "HEAD",
) -> list[str]:
    """agent 跑完后，test.patch 的目标文件里被改过的那几个。

    不能只看 `git status`：agent 的 goal_complete 会自动提交，提交后
    工作树是干净的，status 就什么都看不见了。2026-11-04 的冒烟里
    pylint-5743 明明写了 `tests/lint/test_utils.py` 并提交成 adef0c0，
    `agent_touched_test_files` 却报 [] —— 审计字段悄悄失真。所以还要
    和 baseline 做 diff；未跟踪文件仍靠 status 补。
    """
    if not files:
        return []
    wanted = set(files)
    names: set[str] = set()

    diff = _git(ws.repo_dir, "diff", "--name-only", baseline, "--")
    if diff.returncode == 0:
        names.update(n.strip().strip('"') for n in diff.stdout.splitlines() if n.strip())

    st = _git(ws.repo_dir, "status", "--porcelain", "-uall")
    if st.returncode == 0:
        for line in st.stdout.splitlines():
            if len(line) < 4:
                continue
            name = line[3:].strip().strip('"')
            if " -> " in name:
                name = name.split(" -> ", 1)[1]
            names.add(name)

    return sorted(n for n in names if n in wanted)


def restore_test_files(
    ws: Workspace, files: list[str], baseline: str = "HEAD",
) -> None:
    """把测试文件恢复到 baseline，再让 test.patch 自己写。

    官方 harness 在应用 test.patch 之前也是先把测试文件 checkout 回 base
    commit。不这么做的话，agent 只要把断言删掉，F2P 就会「通过」——
    那不是修好了，是把尺子改了。

    baseline 默认 HEAD 只是为了让测试方便；真实运行时由调用方传根提交，
    避免 agent 自己 commit 之后「恢复」到它的版本。
    """
    for rel in files:
        if _tracked_at(ws.repo_dir, baseline, rel):
            _git(ws.repo_dir, "checkout", baseline, "--", rel)
        else:
            # test.patch 新增的文件；agent 若提前创建了同名文件，先删掉
            _unlink(ws.repo_dir / rel)


# ---------------------------------------------------------------------------
# 判分
# ---------------------------------------------------------------------------

def _subset(res: RunResult, nodes: list[str]) -> RunResult:
    """从一次合并运行里取出某组节点的结果。"""
    return RunResult(
        expected=list(nodes),
        exit_code=res.exit_code,
        matched={n: res.matched.get(n) for n in nodes},
        actual=dict(res.actual),
        duration_s=res.duration_s,
        timed_out=res.timed_out,
        stdout_tail=res.stdout_tail,
    )


def _names(nodes: list[str], limit: int = 3) -> str:
    head = ", ".join(nodes[:limit])
    return head + (f" 等 {len(nodes)} 个" if len(nodes) > limit else "")


def judge_agent(f2p: RunResult, p2p: RunResult) -> tuple[bool, str]:
    """只判 agent 的结果：F2P 全过 + P2P 无回归。"""
    if f2p.timed_out or p2p.timed_out:
        return False, "判分测试超时"
    if not f2p.expected:
        return False, "题目没有 F2P 节点（数据异常）"

    unmatched = [n for n, s in f2p.matched.items() if s is None]
    if unmatched:
        return False, f"F2P 有 {len(unmatched)} 个节点在测试输出里找不到：{_names(unmatched)}"

    not_fixed = [n for n, s in f2p.matched.items() if s not in PASSED_STATES]
    if not_fixed:
        states = {
            n: f2p.matched[n] for n in not_fixed
        }
        detail = ", ".join(f"{n.split('::')[-1]}={states[n]}" for n in not_fixed[:3])
        return False, f"F2P 仍有 {len(not_fixed)} 个未通过：{detail}"

    # P2P 为空是合法的（有些实例本来就没有回归集合）
    unmatched_p2p = [n for n, s in p2p.matched.items() if s is None]
    if unmatched_p2p:
        # 通常意味着 agent 把测试模块改坏了，连收集都失败
        return False, f"P2P 有 {len(unmatched_p2p)} 个节点在测试输出里找不到：{_names(unmatched_p2p)}"
    broken = [n for n, s in p2p.matched.items() if s in FAILED_STATES]
    if broken:
        return False, f"P2P 回归 {len(broken)} 个：{_names(broken)}"
    if p2p.expected and not p2p.no_regression:
        return False, f"P2P 未全部通过：{_names(list(p2p.matched))}"

    return True, (
        f"F2P {len(f2p.matched)} 个全过；"
        f"P2P {len(p2p.matched)} 个无回归"
    )


def grade_workspace(
    ws: Workspace,
    python: Path,
    *,
    test_timeout: float = 600.0,
    restore_tests: bool = True,
    baseline: str = "HEAD",
) -> dict:
    """在 agent 改过的工作树上判分，返回给报告用的明细。

    调用方负责在前后各做一次 reset；这里只保证「判分期间」的状态正确。
    """
    files = test_patch_files(ws)
    touched = touched_test_files(ws, files, baseline) if restore_tests else []
    if restore_tests:
        restore_test_files(ws, files, baseline)
    apply_patch(ws, "test.patch")

    # Workspace 不存节点列表，从 grader meta 读 —— checkout() 每次都会重写它
    meta = json.loads((ws.grader_dir / "meta.json").read_text(encoding="utf-8"))
    f2p = list(meta.get("fail_to_pass") or [])
    p2p = list(meta.get("pass_to_pass") or [])

    # F2P/P2P 经常落在同一批文件里；合并成一次 pytest 调用，文件只跑一遍。
    combined = run_nodes(ws, python, f2p + p2p, timeout=test_timeout)
    f2p_res = _subset(combined, f2p)
    p2p_res = _subset(combined, p2p)
    passed, reason = judge_agent(f2p_res, p2p_res)

    return {
        "passed": passed,
        "reason": reason,
        "test_files": files,
        "agent_touched_test_files": touched,
        "f2p": f2p_res.as_dict(),
        "p2p": p2p_res.as_dict(),
    }


# ---------------------------------------------------------------------------
# Task 适配
# ---------------------------------------------------------------------------

@dataclass
class BenchTask(Task):
    """run_eval.run_task 需要的接口 + 工作树/环境句柄。"""

    workspace: Workspace | None = None
    candidate: Candidate | None = None
    python: Path | None = None
    # 非 None 表示这次跑的是独立副本；跑完由 cleanup() 删掉。
    isolated_root: Path | None = None

    @property
    def repo_dir(self) -> Path:
        assert self.workspace is not None
        return self.workspace.repo_dir

    def cleanup(self) -> None:
        """删掉本题的独立副本。canonical `_work` 工作树保持不动。

        **不能抛异常**：这跑在 `run_tasks` 的 `finally` 里，删不掉一个目录
        不该让整批题中止。真实事故（2026-11-05 确认冒烟）：worker 超时被强杀
        后，它派生的 pytest 还占着 `repo/` 的句柄，`rmtree` WinError 32，
        异常从 finally 冒出去，第二题根本没开始跑。这里重试几次（子进程
        退出后句柄会释放），仍失败就打印路径、留给下次启动的清扫。
        """
        if self.isolated_root is None:
            return
        root = self.isolated_root
        self.isolated_root = None
        last: OSError | None = None
        for attempt in range(3):
            try:
                rmtree_force(root)
                return
            except OSError as e:      # Windows 文件占用 / 权限
                last = e
                time.sleep(1.0 * (attempt + 1))
        print(f"[warn] 独立副本删不掉（可能有子进程仍占用）：{root} —— {last}")

    def to_meta(self) -> dict:
        """题目形状进报告的 meta：超时/崩溃的记录也能看出跑的是哪类题。"""
        meta = super().to_meta()
        if self.candidate is not None:
            meta.update({
                "repo": self.candidate.repo,
                "version": self.candidate.version,
                "n_f2p": len(self.candidate.fail_to_pass),
                "n_p2p": len(self.candidate.pass_to_pass),
            })
        return meta


def make_task(
    instance_id: str,
    *,
    test_timeout: float = 600.0,
    restore_tests: bool = True,
    goal_with_hints: bool = False,
) -> BenchTask:
    """构造一道可跑的题。会确保工作树存在（不重建已有工作树）。"""
    cand = _candidate(instance_id)
    # 运行期不落 gold.patch：这份是官方答案，只该在 validate 筛题时出现。
    # checkout 幂等，历史批次留下的那份也会在这里被删掉。
    canonical = checkout(cand, with_gold=False)
    python = ensure_venv(cand)

    isolated_root = None
    ws = canonical
    if _isolate_tasks():
        # 先把 canonical 恢复到 baseline，保证副本里没有上一次运行的残留
        # （agent 提交、memory/、_scratch 等）。agent 只碰副本。
        canonical_baseline = baseline_commit(canonical.repo_dir)
        reset_workspace(canonical, canonical_baseline)
        dest = isolated_repo_dir(
            cand.instance_id, os.environ.get("OPENCLAW_RUN_ID", "manual"))
        _ensure_isolated_copy(canonical.repo_dir, dest)
        ws = Workspace(
            instance_id=canonical.instance_id,
            repo=canonical.repo,
            version=canonical.version,
            repo_dir=dest,
            grader_dir=canonical.grader_dir,
        )
        isolated_root = dest.parent

    baseline = baseline_commit(ws.repo_dir)

    goal = cand.problem_statement.strip()
    if goal_with_hints and cand.hints_present:
        meta = json.loads((ws.grader_dir / "meta.json").read_text(encoding="utf-8"))
        hints = (meta.get("hints_text") or "").strip()
        if hints:
            goal += f"\n\n补充信息：\n{hints}"
    if not goal:
        raise ValueError(f"{instance_id} 的 problem_statement 为空，无法作为任务输入")

    def setup(_sandbox_dir: Path) -> None:
        sidecar = ws.grader_dir / GRADE_SIDECAR
        if sidecar.exists():
            sidecar.unlink()
        reset_workspace(ws, baseline)

    def grade(_sandbox_dir: Path, _final_text: str) -> tuple[bool, str]:
        info: dict
        try:
            info = grade_workspace(
                ws, python, test_timeout=test_timeout,
                restore_tests=restore_tests, baseline=baseline,
            )
        except BaseException as e:      # noqa: BLE001 —— 判分失败也要保留指标
            info = {
                "passed": False,
                "reason": f"判分异常（{type(e).__name__}）: {e}",
                "test_files": [],
                "agent_touched_test_files": [],
                "f2p": {"counts": {}, "unmatched": []},
                "p2p": {"counts": {}, "unmatched": []},
            }
        finally:
            reset_workspace(ws, baseline)
        info["run_id"] = os.environ.get("OPENCLAW_RUN_ID", "")
        (ws.grader_dir / GRADE_SIDECAR).write_text(
            json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        return bool(info["passed"]), str(info["reason"])

    return BenchTask(
        id=cand.instance_id,
        goal=goal,
        setup=setup,
        grade=grade,
        difficulty="hard",
        skill="repo-debug",
        source="swe-bench",
        workspace=ws,
        candidate=cand,
        python=python,
        isolated_root=isolated_root,
    )


def apply_agent_env(task: BenchTask) -> None:
    """让 agent 在 bash 里跑测试时用**题目自己的**解释器和包路径。

    不这么做的话，agent 敲的 `pytest` 会落到宿主 Python 3.12 上，
    而判分用的是该题 venv 里的 Python 3.9 —— 同一段代码两边行为不同，
    「本地测试绿了但判分红」会被记成 agent 的错，实际是环境口径不一致。

    只影响**子进程**（agent 已经在跑，不受影响）：PATH 决定 `pytest`
    解析到哪个可执行文件，PYTHONPATH 让 src 布局的仓库（如 pytest）
    在仓库根目录也能 import 到自己。
    """
    if task.python is None or task.workspace is None:
        return
    # 工具层边界：read/write/edit/ls/find/grep 和 bash 都只允许访问本题工作区。
    # 必须在 agent 跑之前设置；task_worker 的进程环境会传给所有工具线程。
    os.environ["OPENCLAW_SANDBOX_ROOT"] = str(
        task.workspace.repo_dir.resolve())
    venv_bin = str(Path(task.python).parent.resolve())
    os.environ["PATH"] = venv_bin + os.pathsep + os.environ.get("PATH", "")
    root = task.workspace.repo_dir
    pkg = root / task.workspace.package_root if task.workspace.package_root else root
    old = os.environ.get("PYTHONPATH", "")
    os.environ["PYTHONPATH"] = str(pkg.resolve()) + (
        os.pathsep + old if old else ""
    )


def read_grade_info(task: BenchTask, run_id: str) -> dict | None:
    """读子进程写下的判分明细；超时/崩溃时返回 None。"""
    assert task.workspace is not None
    path = task.workspace.grader_dir / GRADE_SIDECAR
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if run_id and info.get("run_id") != run_id:
        return None                     # 上一次运行留下的，不能当成这次的
    return info
