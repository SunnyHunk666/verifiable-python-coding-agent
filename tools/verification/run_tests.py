"""run_tests —— 让 agent 在**任务中途**就能跑一次验证，并拿到失败原文。

## 为什么需要它

`tools/verification/verify.py` 已经有完整管道（选命令 → 跑 → 判定 → 喂回 LLM），但它只挂在
**提交那一刻**（`verify_before_commit`）。也就是说：

    改代码 → 改代码 → 改代码 → [提交时才发现全错] → 提交被拦

真·测试驱动的顺序应该是：

    改代码 → **跑测试** → 看失败原文 → 再改 → **跑测试** → 绿了 → 提交

中间那个「跑测试」今天不存在 —— agent 只能拿 `bash` 手敲一条 pytest，
而它并不知道该跑哪条命令、退出码 5 是什么意思、输出该截到多长。
这个模块就是把它补上：一条工具，一个入口，复用 verify 的全部判定逻辑。

## 与「提交前验证」的分工

两者共用 `verify_changes`，但**时机和定位不同**：

    run_tests        任务中途，agent 主动要反馈    默认不阻断，给原文
    verify_before_commit  提交那一刻，最后一次把关  可配置阻断

共用同一份判定逻辑（含 pytest 退出码 5 的豁免）很重要 —— 否则中途跑说
「通过」、提交时说「失败」，agent 会被两个口径搞晕。

## 只读性

这个工具**不改任何东西**，只是跑命令看结果，因此 parallelism 是 safe，
可以和 read/grep 并行。给个 timeout 预算是因为跑测试天然慢，
executor 默认的 30s 会把「测试失败」变成「工具超时」。
"""

from __future__ import annotations

import re
from copy import deepcopy
import json
import shlex
from pathlib import Path
from typing import Callable

from tools.builtins.tool_def import PARALLEL_EXCLUSIVE, Tool, ToolOutput

# 跑测试的预算。比 verify.DEFAULT_TIMEOUT 略宽：中途跑的一次可能是全量测试，
# 而提交前那次已经 fail-fast 过一轮了。
RUN_TESTS_TIMEOUT = 120

# 验证闸门拒绝收工时的返回前缀。
# 产生方是 agent/create_agent.make_goal_complete_tool，消费方是
# evals/run_eval.py（超时后从轨迹回填）与两个轨迹回放脚本。
# 放在这里而不是各处复制字符串：改措辞时两边必须同时对得上，
# 否则报告里的 verify_gate_rejections 会静默变成 0。
GATE_REJECTION_MARKER = "你还不能收工"

# bash 里这些开头的命令不改文件，不算「改了东西」。
# 判错方向是安全的：把只读命令误判成改动，只会多问一次「跑测试了吗」；
# 把真正的改动漏判成只读，才会放过一个没验证就收工的目标。
_READONLY_BASH = (
    "ls", "cat", "pwd", "echo", "git status", "git diff", "git log",
    "git show", "which", "type", "find", "grep", "rg", "head", "tail",
    "wc", "tree", "python --version", "python -V", "pytest --collect-only",
    "python -m pytest --collect-only",
)


# bash 里这些片段说明它在跑测试。故意保守：只认明确的测试运行器，
# 不把 `python check.py` 这种自定义脚本算进来（无法判断它验证了什么）。
_TEST_RUNNER_HINTS = (
    "pytest", "py.test", "unittest", "npm test", "npm run test",
    "go test", "cargo test", "mvn test", "rspec", "phpunit", "tox",
)


def _looks_like_test_command(command: str) -> bool:
    cmd = (command or "").lower()
    return any(h in cmd for h in _TEST_RUNNER_HINTS)


# 这些 flag 让测试运行器只做「收集 / 打印元信息」，不执行任何测试体。
# 它们退出码 0，stdout 里往往还有 "collected N items"，最容易被误认成绿。
# 只在独立 token 上匹配，避免把 `tests/test_collect_only.py` 这种正常
# 测试路径误伤。
_NON_EXECUTING_LONG_FLAGS = (
    "--collect-only", "--co", "--version", "--help",
    "--fixtures", "--markers", "--trace-config",
)


def _is_non_executing_test_command(command: str) -> bool:
    """命令是不是只收集/只打印元信息，没有真正执行测试。

    典型：`pytest --collect-only` 退出码 0、输出 "collected 5 items"，
    但一条测试都没跑。它不能清掉 dirty，也不能记成 green。
    """
    text = command or ""
    # 引号在 shell 里不改变参数含义：`pytest "--collect-only"` 和
    # `pytest --collect-only` 等价。把引号换成空格再匹配，避免用引号绕过。
    lower = text.lower().replace('"', " ").replace("'", " ")
    for flag in _NON_EXECUTING_LONG_FLAGS:
        if re.search(rf"(?:^|\s){re.escape(flag)}(?:[=\s]|$)", lower):
            return True
    # `-V` 是 pytest 的版本开关；`-v` 是 verbose，不能误伤，
    # 所以这一条必须大小写敏感。
    norm = text.replace('"', " ").replace("'", " ")
    return bool(re.search(r"(?:^|\s)-V(?:[=\s]|$)", norm))


def _command_scope(command: str) -> str:
    """粗判一条测试命令是跑「全量」还是「定向」。

    只用来给一次绿信号**标注来源**，不参与放行判断（放行仍由 ever_green
    决定）。为什么要标：`ever_green` 只回答「绿过没有」，回答不了「绿的是
    不是改动的那部分」。agent 改了 `pkg/mod.py`、却跑
    `pytest tests/test_other.py` 绿了，闸门同样会放行 —— 这不是能用命令参数
    可靠推断的事（测试覆盖关系只有测试框架知道），所以这里不猜覆盖，只如实
    记下这次绿是「全量」还是「定向」，让报告能分开统计。

    判不准时保守地算定向 —— 宁可低估「全量验证过」，也不要虚报。
    """
    _RUNNER_TOKENS = {
        "python", "python3", "py", "pytest", "py.test",
        "python.exe", "python3.exe", "py.exe",
        "pytest.exe", "pytest.cmd", "pytest.bat", "py.test.exe",
        "npx", "npm", "yarn", "pnpm", "go", "cargo", "mvn",
        "bundle", "rspec", "phpunit", "tox", "uv", "poetry", "pipenv",
        "coverage", "test", "jest", "vitest", "mocha", "unittest",
        "manage.py", "discover",
        # 子命令 / 包模式：`npm run test`、`bundle exec rspec`、
        # `go test ./...` 都是全量，不能把 run/exec/./... 当成文件参数。
        "run", "exec", ".", "./...", "...",
    }
    for tok in (command or "").split():
        tok = tok.strip("\"'")
        if not tok or tok.startswith("-"):
            continue          # 选项（-q / -k foo 的值会被保守地算成定向）
        name = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if name in _RUNNER_TOKENS:
            continue
        return "targeted"
    return "full"


def _parse_bash_content(content: str) -> tuple[int, str]:
    """从 bash 工具的结果里取出 (exit_code, stdout)。

    bash 返回的是 JSON 字符串（{"stdout":..., "exit_code":...}）。
    解析失败就当作「不是一次能采信的验证」——返回 (1, "")。
    """
    import json

    try:
        data = json.loads(content)
    except (ValueError, TypeError):
        return 1, ""
    if not isinstance(data, dict):
        return 1, ""
    try:
        code = int(data.get("exit_code", 1))
    except (TypeError, ValueError):
        return 1, ""
    return code, str(data.get("stdout", ""))


class VerifyLedger:
    """记录「改了东西没有」和「最近一次验证绿了没有」。

    ## 为什么要单独有个账本

    goal_complete 需要一个**能核对的**判据，否则「已充分验证」只是一句话，
    模型说它验证了就信它。可用的信号有两个，都不完美：

      git status   —— 沙盒/临时目录里常常不是 git 仓库，直接失效
                      （eval 的沙盒就是这种，静默返回空）
      副作用日志    —— 只在开启 checkpoint 时才有，默认 None

    所以自己在工具执行路径上记一份最小的账：两个布尔值，不依赖 git、
    不依赖 checkpoint，任何环境都成立。

    ## 为什么只记「脏」不记「改了哪些文件」

    判据只需要回答「有没有可能没验证就收工」，不需要文件清单 ——
    文件清单交给 verify.py 的 changed_files 去算（它在 git 仓库里更准）。
    两个东西各管一段，职责不重叠。
    """

    def __init__(self) -> None:
        self.dirty = False        # 自上次验证通过以来，有没有改过东西
        self.ever_green = False   # 本次目标里有没有出现过一次验证通过
        self.nudged = False       # 提醒过没有（只提醒一次，见 goal_complete）
        # 验证闸门拒绝过几次收工（「你还不能收工」）。
        # 为什么不复用 completion_nudges：那是 OPENCLAW_COMPLETION_NUDGE
        # 控制的 A/B 提醒（默认关），这是只要改过文件就会触发的闸门。
        # 混在一起记，关掉 A/B 的批次里就永远看不出闸门拦过多少次 ——
        # 60 题批次正是这个状态：completion_nudges 全是 0，而轨迹里
        # 确实有 20 次「你还不能收工」。不分开记，「没提醒」和
        # 「提醒了但没接进报告」在数据上长得一模一样。
        self.gate_rejections = 0
        # 每次绿信号的来源："full"（全量套件）或 "targeted"（指定文件）。
        # 见 _command_scope 的说明：不猜覆盖，只如实记录。
        # 只对「最近一次改动之后」的绿有效 —— 见 _mark_dirty。
        self.green_evidence: list[str] = []
        self.revision = 0
        self.verified_revision: int | None = None
        self.last_verification: dict | None = None
        # Execution receipts are local to a live workspace. Recovery revalidates it.
        self.current_runs: dict[tuple, dict] = {}
        self._run_context = None
        self.workspace_evidence: tuple[Path, str, tuple[Path, ...], str] | None = None
        self.observed_workspace = None  # Stable inputs of the latest run, including a red test.
        self.project_build_evidence: tuple[str, int, str] | None = None
        self.paired_tests: dict | None = None
        self.structured_pairs: dict | None = None
        self.test_quality: dict | None = None
        self.script_runtime: dict | None = None
        self.public_reproduction: dict | None = None
        self._verification_cache: list[dict] = []  # Session-local; never restored from disk.

    def _mark_dirty(self) -> None:
        self.dirty = True
        self.revision += 1
        self.verified_revision = None
        self.observed_workspace = None
        self.workspace_evidence = None
        self.project_build_evidence = None
        self.paired_tests = None
        self.structured_pairs = None
        self.test_quality = None
        self.script_runtime = None
        self.public_reproduction = None
        # 改动会作废之前的绿证据：改了又不再验证时，改之前的绿不代表
        # 当前代码。ever_green 保留为历史事实；当前完成与验收使用
        # dirty 和 green_evidence，不能因为过去绿过就宣称当前已验证。
        self.green_evidence = []
        self.current_runs.clear()
        self._run_context = None
        self._verification_cache.clear()

    def _note_green(self, scope: str) -> None:
        self.dirty = False
        self.workspace_evidence = None
        self.ever_green = True
        self.green_evidence.append(scope)
        self.verified_revision = self.revision

    @property
    def green_scope(self) -> str:
        """本次目标里最强的一次绿：full > targeted > none。

        给报告用。ever_green 是布尔，说不出「绿的是不是全量」；
        这个字段让「全量验证过」和「只跑了某个定向文件」在统计上分开。
        """
        if "full" in self.green_evidence:
            return "full"
        if self.green_evidence:
            return "targeted"
        return "none"

    def note_gate_rejection(self) -> None:
        """goal_complete 的验证闸门拒绝了一次收工（见 create_agent 的闸门）。"""
        self.gate_rejections += 1

    def note_bash_result(self, command: str, content: str) -> None:
        """bash 跑测试成功时也算验证通过。

        ## 为什么需要这条

        agent 不一定用 run_tests —— 它很可能直接 `bash python -m pytest`。
        （实测：接好 run_tests 之前的那一版，它就是这么干的。）
        如果账本只认 run_tests，那 agent 明明验证过了、闸门却告诉它
        「本次目标里还没有出现过一次验证通过」—— 一条**说谎**的系统消息，
        比不说还坏：它会把一个已经做对的事又推翻一遍。

        所以这里从 bash 的结果里**保守地**捞一次真信号：命令像测试、
        退出码为 0、且输出来自 pytest 的「真的跑了测试」而非「没收集到」。

        宁可漏认（agent 再跑一次 run_tests 即可，代价一轮）也不误认 ——
        误认会让一个没验证过的改动被放行。`--collect-only` 这类
        只收集、不执行测试体的命令也属于「误认」，必须排除。
        """
        if not _looks_like_test_command(command):
            return
        # 只收集 / 只打印版本不是验证：退出码 0 且没有 "no tests ran"，
        # 但一条测试行为都没执行（见 _is_non_executing_test_command）。
        if _is_non_executing_test_command(command):
            return
        code, stdout = _parse_bash_content(content)
        if code != 0:
            return
        # pytest 退出码 0 也可能是一条测试都没跑（比如 -k 没匹配上）。
        # 那种绿没有验证到任何行为。
        if "no tests ran" in stdout or "collected 0 items" in stdout:
            return
        self._note_green(_command_scope(command))

    def note_mutation(self, tool_name: str, arguments: dict) -> None:
        """工具执行前调用：判断它是不是在改文件。"""
        if tool_name in ("write", "edit"):
            self._mark_dirty()
            return
        if tool_name == "bash":
            cmd = str(arguments.get("command", "")).strip().lower()
            if not cmd:
                return
            # 重定向先判：`echo x > a.py` 首词是 echo（在只读表里），
            # 但它确实在写文件。只看首词会漏掉这一类。
            if ">" in cmd:
                self._mark_dirty()
                return
            if not cmd.startswith(_READONLY_BASH):
                self._mark_dirty()

    def note_verification(self, ok: bool, scope: str = "targeted") -> None:
        """run_tests 跑完后调用。绿了就把「脏」清掉。

        scope 只记录来源（full/targeted），不改变放行判断。
        """
        if ok:
            self._note_green(scope)
        else:
            self._mark_dirty()

    def needs_verification(self) -> bool:
        """是否该提醒「你还没验证」。"""
        return self.dirty and not self.nudged

    def snapshot(self) -> dict:
        return {"dirty": self.dirty, "ever_green": self.ever_green,
                "nudged": self.nudged, "gate_rejections": self.gate_rejections,
                "green_evidence": list(self.green_evidence), "revision": self.revision,
                "verified_revision": self.verified_revision,
                "last_verification": deepcopy(self.last_verification),
                **({"public_reproduction": deepcopy(self.public_reproduction)} if self.public_reproduction else {}),
                **({"paired_tests": deepcopy(self.paired_tests)} if self.paired_tests is not None else {}),
                **({"structured_pairs": deepcopy(self.structured_pairs)} if self.structured_pairs is not None else {}),
                **({"test_quality": deepcopy(self.test_quality)} if self.test_quality is not None else {}),
                **({"script_runtime": {k: deepcopy(v) for k, v in self.script_runtime.items() if k != "exclude"}}
                   if self.script_runtime is not None else {})}

    def restore(self, state: dict) -> None:
        for name in ("dirty", "ever_green", "nudged"):
            if type(state.get(name)) is not bool:
                raise ValueError("invalid verification ledger")
        evidence = state.get("green_evidence", [])
        if not isinstance(evidence, list) or any(e not in ("targeted", "full") for e in evidence):
            raise ValueError("invalid verification evidence")
        if type(state.get("gate_rejections", 0)) is not int or state.get("gate_rejections", 0) < 0:
            raise ValueError("invalid gate count")
        for name in ("dirty", "ever_green", "nudged"):
            setattr(self, name, state[name])
        self.gate_rejections = state.get("gate_rejections", 0)
        self.green_evidence = list(evidence) if not self.dirty else []
        revision = state.get("revision", 0)
        verified = state.get("verified_revision")
        if type(revision) is not int or revision < 0 or (verified is not None and (type(verified) is not int or verified > revision or verified < 0)):
            raise ValueError("invalid verification revision")
        self.revision = revision
        self.verified_revision = verified if not self.dirty else None
        last = state.get("last_verification")
        if last is not None:
            if (not isinstance(last, dict) or type(last.get("revision")) is not int
                    or not 0 <= last["revision"] <= revision or type(last.get("test_ok")) is not bool
                    or last.get("verify_scope") not in ("full", "targeted")
                    or not isinstance(last.get("verification"), dict)
                    or not isinstance(last["verification"].get("commands"), list)
                    or not all(isinstance(c, dict) for c in last["verification"]["commands"])):
                raise ValueError("invalid last verification record")
        self.last_verification = deepcopy(last)
        self.observed_workspace = None
        self.current_runs.clear()
        self._run_context = None
        self.workspace_evidence = None
        self.project_build_evidence = None
        self.paired_tests = None
        self.structured_pairs = None
        self.test_quality = None
        self.script_runtime = None
        self.public_reproduction = None
        self._verification_cache.clear()


def verification_details(report) -> dict:
    from tools.verification.verify import _is_pytest
    commands = []
    for outcome in report.outcomes:
        counts = None
        if _is_pytest(outcome.command):
            for line in reversed(outcome.output.splitlines()):
                found = re.findall(r"\b(\d+) (passed|failed|skipped|xfailed|xpassed|errors?)\b", line)
                if found and " in " in line:
                    counts = {kind: int(count) for count, kind in found}
                    break
        status = ("skipped" if outcome.skipped else "timeout" if outcome.exit_code is None and "超时" in outcome.output
                  else "not_executed" if outcome.exit_code is None else "no_tests" if outcome.exit_code == 5
                  else "passed" if outcome.exit_code == 0 else "failed")
        if counts is not None and outcome.exit_code == 0 and not counts.get("passed", 0):
            status = "no_passed_tests"
        commands.append({"command": outcome.command, "exit_code": outcome.exit_code, "status": status,
                         "ok": outcome.ok, "skipped": outcome.skipped,
                         "counts": counts, "output_tail": outcome.output[-4000:]})
        if outcome.pytest_observation is not None:
            commands[-1]["pytest"] = outcome.pytest_observation
    return {"commands": commands}


def make_run_tests_tool(
    project_root: Path | str,
    ledger: "VerifyLedger | None" = None,
    *, reuse: bool = False, namespace: str = "", default_paths: tuple[str, ...] = (), run_command=None,
    bind_workspace: bool = False, exclude: tuple[Path, ...] = (),
    allows_write: Callable[[Path], bool] | None = None,
) -> Tool:
    """创建 run_tests 工具，绑定到 project_root。"""

    def run_tests(paths: str = "", force: bool = False, **_ignored) -> str:
        """跑一次验证并返回人话结论。

        Args:
            paths: 可选，空格分隔的相对路径。留空 = 跑整个测试套件。

        ## 为什么留空是「跑全套」而不是「按改动定向」

        定向命令（`python -m pytest -q calc.py`）在这里会漏掉最该跑的东西。
        测试驱动修 bug 时，**测试文件通常没有改动** —— 改的只有被修的实现。
        于是定向命令只带上 calc.py，pytest 收不到任何测试、退出码 5，
        而 5 被当成「通过」（那是对的，它确实不是失败）——
        结果是**假绿**：agent 看到验证通过就收工，而测试一次都没跑。

        提交前那次（verify_before_commit）仍然用定向 + fail-fast，
        因为那里要快、且改动文件已覆盖命令。两处口径不同是有意的：
        中途要的是「真的跑到了测试」，提交时要的是「快速拦截语法错」。

        **kwargs 吞掉 LLM 自造的参数 —— 与 goal_complete 同样的理由：
        零参/单参工具上模型常自行编参数，抛 TypeError 会触发重试并可能被
        LoopGuard 判成死循环。
        """
        from functools import partial
        from tools.verification.verify import _subprocess_runner, verify_changes
        from tools.verification.verification_cache import fingerprint, target_key

        if type(force) is not bool:
            raise ValueError("force must be a boolean")
        root = Path(project_root).resolve()
        extra = _parse_paths(paths)
        full_suite = not extra
        if full_suite and default_paths:
            extra = list(default_paths)
        expanded = []
        for target in extra:
            path = _test_target_path(target)
            directory = root / path
            if "::" not in target and directory.is_dir():
                for file in sorted(directory.rglob("*.py")):
                    file.resolve().relative_to(root.resolve())
                    expanded.append(str(file.relative_to(root)))
            else:
                expanded.append(target)
        extra = expanded or extra

        before_files = {} if bind_workspace and allows_write is not None else None
        before = (fingerprint(root, bounded=not bind_workspace, exclude=exclude, file_digests=before_files)
                  if ledger is not None and (reuse or bind_workspace) else None)
        key = (full_suite, target_key(root, extra))
        context = (root, namespace, before)
        if ledger is not None and ledger._run_context is not None and ledger._run_context != context:
            ledger._mark_dirty()
        if reuse and ledger is not None:
            records = [r for r in ledger._verification_cache if r["root"] == str(root) and r["namespace"] == namespace]
            if records and (before is None or any(r["fingerprint"] != before for r in records)):
                ledger._mark_dirty()  # Also catches changes made outside the file tools.
            if not force and before is not None and not ledger.dirty and ledger.verified_revision == ledger.revision:
                for record in reversed(records):
                    if record["fingerprint"] == before and record["key"] == key and record["revision"] == ledger.revision:
                        metadata = deepcopy(record["metadata"])
                        metadata.update(verification_reused=True, tests_ran=False, test_commands=0)
                        ledger.last_verification = deepcopy(metadata)
                        if bind_workspace:
                            ledger.workspace_evidence = (root, before, exclude, namespace)
                            ledger.observed_workspace = ledger.workspace_evidence
                        return ToolOutput("[复用已通过验证；本次未执行命令] 同一任务、目标、输入与环境未变化。"
                                          "使用 force=true 可强制重跑。\n" + record["output"], metadata)

        report = verify_changes(
            root,
            timeout=RUN_TESTS_TIMEOUT,
            blocking=False,          # 中途跑：给反馈，不阻断
            paths=extra or None,
            run_command=run_command or partial(_subprocess_runner, observe_pytest=True),
            # 留空 = 全量。见上面「为什么留空是跑全套」。
            full_when_no_paths=not extra,
        )
        # 只有**真的验证到了行为**才算绿。两种不算：
        #   跑了 0 条命令 —— 没有可验证的东西（比如沙盒不是 git 仓库）
        #   跑了但一条测试都没收集到 —— 语法过了，行为没被验证
        # 后者尤其重要：它会是一个完美的「假绿」，让闸门直接放行。
        verified_green = bool(report.ran) and not report.tested_nothing and report.ok
        details = verification_details(report)
        counts = [c["counts"] for c in details["commands"] if c["counts"] is not None]
        if counts and not any(c.get("passed", 0) > 0 for c in counts):
            verified_green = False
        if any(c["exit_code"] is None and not c["skipped"] for c in details["commands"]):
            verified_green = False
        after_files = {} if before_files is not None else None
        after = (fingerprint(root, bounded=not bind_workspace, exclude=exclude, file_digests=after_files)
                 if before is not None else None)
        inputs_stable = (before is not None and after == before) if reuse or bind_workspace else None
        scope_violations = []
        if (allows_write is not None and before_files is not None and after_files is not None
                and before is not None and after is not None and before_files != after_files):
            scope_violations = sorted(
                name for name in before_files.keys() | after_files.keys()
                if before_files.get(name) != after_files.get(name) and not allows_write(root / name)
            )
        workspace_error = None
        if scope_violations:
            paths_preview = ", ".join(repr(name) for name in scope_violations[:10])
            workspace_error = (f"[scope] Verification changed {len(scope_violations)} file(s) outside the current "
                               f"write scope: {paths_preview}. No passing verification was recorded. "
                               "Use pytest tmp_path for generated test data and inspect the affected files before retrying.")
        elif verified_green and bind_workspace:
            if before is None or after is None:
                workspace_error = "Could not fingerprint workspace inputs. The test result cannot verify this revision."
            elif before != after:
                workspace_error = "Workspace inputs changed during verification. Run tests again on a stable workspace."
        if workspace_error:
            verified_green = False
        # 留空 = 全量（full_when_no_paths=True），传了路径 = 定向。
        scope = "full" if full_suite else "targeted"
        if ledger is not None:
            ledger.note_verification(verified_green, scope=scope)

        # 把结论同时以结构化形式交给执行器：字符串是给 LLM 的，
        # metadata 是给 trace / 行为指标的。只解析文本的话，
        # 「跑了但失败」和「工具报错」在轨迹里又会被混成一类。
        output = _format(report, root)
        if workspace_error:
            output = workspace_error + "\n" + output
        timed_out = any(c["status"] == "timeout" for c in details["commands"])
        if timed_out:
            output += "\nTest execution timed out. Inspect the workspace before retrying."
        metadata = {
                "test_ok": verified_green,
                "verification": details,
                "inputs_stable": inputs_stable,
                "revision": ledger.revision if ledger is not None else None,
                "tests_ran": any(c["exit_code"] is not None for c in details["commands"]),
                "tested_nothing": bool(report.tested_nothing),
                "test_commands": len(report.outcomes),
                "test_failures": len(report.failures),
                # 这次绿是「全量套件」还是「指定文件」——见 _command_scope。
                "verify_scope": scope,
                "verification_reused": False,
            }
        if timed_out:
            metadata.update(error_kind="timeout", side_effect_unknown=True)
        if scope_violations:
            metadata["workspace_scope_violations"] = scope_violations
        if ledger is not None:
            ledger.last_verification = deepcopy(metadata)
            ledger.observed_workspace = (root, before, exclude, namespace) if bind_workspace and inputs_stable else None
            if inputs_stable is False:
                ledger.current_runs.clear()
            elif verified_green:
                ledger._run_context = context
                ledger.current_runs[key] = {
                    "scope": scope, "revision": ledger.revision,
                    "targets": [p.replace("\\", "/") for p in extra],
                    "commands": [{k: v for k, v in cmd.items() if k != "output_tail"}
                                 for cmd in deepcopy(details["commands"])],
                }
            ledger.workspace_evidence = (root, before, exclude, namespace) if bind_workspace and verified_green else None
            # Do not cache failures, skipped-only checks, or a workspace changed by tests.
            python_only = all(c["command"].startswith("python -m ") for c in details["commands"])
            if reuse and verified_green and python_only and before is not None and after == before:
                ledger._verification_cache.append({"root": str(root), "namespace": namespace,
                    "key": key, "fingerprint": before, "revision": ledger.revision,
                    "output": output, "metadata": deepcopy(metadata)})
                ledger._verification_cache[:] = ledger._verification_cache[-8:]
        return ToolOutput(output, metadata)

    return Tool(
        name="run_tests",
        description=(
            "Run the project's tests / syntax checks and see the result. "
            "Use this BEFORE calling goal_complete, and again after each fix, "
            "so that you are working from real output rather than assumption. "
            "With no arguments it runs the full test suite. "
            "For structured paired plans, after all implementation and test artifacts are registered, the full request also compares the associated versions. "
            "Pass `paths` to target files or pytest nodes such as tests/test_example.py::test_case. "
            "A passing record may be reused for the identical request in the same task when inputs are unchanged. "
            "Use force=true for a fresh run, time/network-dependent tests, or changed external dependencies. "
            "Zero collected tests are not completion evidence."
        ),
        parameters={
            "type": "object",
            "properties": {
                "paths": {
                    "type": "string",
                    "description": (
                        "Optional space-separated paths or pytest node IDs. Quote IDs containing spaces or commas. "
                        "Leave empty to run the full test suite."
                    ),
                },
                "force": {"type": "boolean", "description": "Force a fresh execution instead of reusing valid evidence.", "default": False},
            },
        },
        fn=run_tests,
        parallelism=PARALLEL_EXCLUSIVE,
        timeout=RUN_TESTS_TIMEOUT + 15,   # 留出收尾余量，别让 executor 先砍
    )


def _test_target_path(target: str) -> str:
    """Validate a test target and return the path portion used for file access."""
    path, separator, node = target.partition("::")
    if (not path or path.startswith("-") or any(c in path for c in ";&|><`$%")
            or any(c in target for c in "\x00\n\r")):
        raise ValueError("invalid test target path")
    if separator and (Path(path).suffix.lower() != ".py" or not node.strip()):
        raise ValueError("pytest node ID requires a Python file and a test name")
    return path


def _parse_paths(raw: str | list[str] | None) -> list[str]:
    """把 LLM 传的路径字符串拆成列表。容忍它传成 JSON 数组或逗号分隔。"""
    if not raw:
        return []
    if isinstance(raw, list):
        if not all(isinstance(p, str) for p in raw):
            raise ValueError("test paths must be strings")
        return raw
    text = str(raw).strip()
    if not text:
        return []
    # 有的模型会传 '["a.py", "b.py"]' 或 "a.py,b.py"
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            text = text.strip("[]")
        else:
            if not isinstance(parsed, list) or not all(isinstance(p, str) for p in parsed):
                raise ValueError("test paths must be a string array")
            return parsed
    lexer = shlex.shlex(text, posix=False)
    lexer.whitespace += ","
    lexer.whitespace_split = True
    lexer.commenters = ""
    parts = [p.strip().strip("'\"") for p in lexer]
    return [p for p in parts if p]


def _format(report, root: Path) -> str:
    """把 VerifyReport 转成 agent 能直接用的文本。

    关键：**失败时给原文**。只说「失败了」等于没说 —— agent 需要看到
    AssertionError 的那一行才知道该改什么。verify.summary() 已经做了
    尾部截断（报错在最后），这里直接沿用，不另造一份口径。
    """
    if report.ok and not report.ran:
        return (
            "没有跑任何命令：本次没有可验证的代码改动"
            "（可能只改了文档，或工作区本来就是干净的）。"
        )

    if report.ok:
        ran = "；".join(o.command for o in report.ran[:3])
        # 「没收集到测试」时不能说「通过」—— agent 会以为行为被验证过了。
        # 它确实没失败，但那是「没测」而不是「测过了」。
        if report.tested_nothing:
            return (
                f"[仅语法检查] {len(report.ran)} 条命令：{ran}\n"
                "没有收集到任何测试（pytest 退出码 5），所以**行为没有被验证**。\n"
                "如果目标是修 bug，请先弄清楚判据是什么——是自己写一个测试，"
                "还是这个仓库本来就没有测试。不要把这个结果当成「改对了」。"
            )
        details = verification_details(report)
        output = "\n".join(
            f"命令: {c['command']}\n退出码: {c['exit_code']}\n"
            f"计数: {c['counts'] if c['counts'] is not None else '未解析；以原始输出为准'}\n"
            f"实际输出:\n{c['output_tail'] or '(空输出)'}" for c in details["commands"])
        parsed = [c["counts"] for c in details["commands"] if c["counts"] is not None]
        label = "未验证：没有通过的测试" if parsed and not any(c.get("passed", 0) for c in parsed) else "验证通过"
        if any(c["exit_code"] is None and not c["skipped"] for c in details["commands"]):
            label = "未验证：命令未正常完成"
        return f"[{label}] {len(report.ran)} 条命令：{ran}\n{output}"

    # 不用 ✅/❌ 之类的符号：Windows 控制台默认 GBK，ToolCallNode 会 print
    # 工具结果，一个编码不出来的字符就让整个 agent loop 抛 UnicodeEncodeError。
    return "[验证失败]\n" + report.summary()
