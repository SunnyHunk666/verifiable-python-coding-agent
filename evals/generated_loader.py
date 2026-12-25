"""把 reduce_pipeline 降维出的合格任务 JSON 接成 eval Task。

reduce_pipeline.py 落盘的每个 JSON 含：
    instance_id / repo / difficulty / file_name
    buggy_src / fixed_src / assertions / goal / skill / source

本文件负责把每个 JSON 变成 run_eval 能直接吃的 Task：
  - setup(d):  把 buggy_src 写进沙盒的 file_name（agent 从 bug 态出发去修）
  - grade(d, out): 读 agent 改完的文件 exec，再跑 assertions（跑通 = 修复正确）

判分语义与 pipeline 校验器、以及手写 tasks_swe.py 完全一致：
  grade = exec(agent 改完的文件) + exec(assertions)，不抛异常即通过。

注意：fixed_src 是「官方标准答案」，只用于降维时保证任务合格，
对本文件对 agent 完全不暴露、也绝不参与判分 —— 判分只认断言。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from tasks import Task

# 允许用环境变量指向另一套任务目录（如 negative_controls.py 生成的改名副本）。
# 默认仍是仓库里的标准 58 题；改目录必须显式声明，避免误跑一份来源不明的任务。
_TASKS_DIR = Path(
    os.environ.get("OPENCLAW_GENERATED_DIR")
    or (Path(__file__).parent / "generated" / "tasks")
)


# SWE-bench 的 difficulty 是「人工修复耗时」，映射到 eval 的档次便于分桶
def _map_difficulty(raw: str) -> str:
    raw = (raw or "").strip()
    if raw in ("<15 min fix", "easy"):
        return "easy"
    if raw in ("15 min - 1 hour", "medium"):
        return "medium"
    if raw in ("1-4 hours", "4+ hours", "hard"):
        return "hard"
    return "medium"  # 绝大多数 pytest 实例无 difficulty 标注，按中等处理


def _make_setup(file_name: str, buggy_src: str):
    def setup(d: Path) -> None:
        (d / file_name).write_text(buggy_src, encoding="utf-8")
    return setup


def _make_grade(file_name: str, assertions: str):
    def grade(d: Path, _out: str) -> tuple[bool, str]:
        f = d / file_name
        if not f.exists():
            return False, f"{file_name} 不存在（agent 可能误删了）"
        ns: dict = {}
        # ⚠️ 两处都必须抓 BaseException，不能只抓 Exception。
        # pytest 的 Skipped / OutcomeException 直接继承 BaseException，
        # 而 agent 改的恰恰可能是 skip() 这类函数。实测 8950：判分器在
        # exec(assertions) 处被 Skipped 打断，worker exit=1，任务被记成
        # `error`，连它已经跑过的 30 步指标都一起丢了 —— 判分器**不能**
        # 被提交的代码弄崩，它必须给出一个结论（这里就是 False）。
        try:
            exec(f.read_text(encoding="utf-8"), ns)
        except BaseException as e:
            return False, f"{file_name} 无法执行: {type(e).__name__}: {e}"
        try:
            exec(assertions, ns)
        except AssertionError as e:
            return False, f"断言失败: {str(e) or '(无消息)'}"
        except BaseException as e:
            return False, f"断言抛 {type(e).__name__}: {e}"
        return True, "全部断言通过"
    return grade


def load_generated_tasks(tasks_dir: Path | None = None) -> list[Task]:
    """读 tasks 目录下全部合格 JSON，转成 Task 列表（按 instance_id 排序）。

    目录不存在或无 JSON 时返回空列表，不抛错 —— run_eval 可安全默认加载。
    """
    d = tasks_dir or _TASKS_DIR
    if not d.is_dir():
        return []

    tasks: list[Task] = []
    for p in sorted(d.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        required = ("file_name", "buggy_src", "assertions", "goal")
        if any(not isinstance(data.get(k), str) or not data[k].strip() for k in required):
            continue
        tasks.append(
            Task(
                id=data.get("instance_id") or p.stem,
                goal=data["goal"].strip(),
                setup=_make_setup(data["file_name"], data["buggy_src"]),
                grade=_make_grade(data["file_name"], data["assertions"]),
                difficulty=_map_difficulty(data.get("difficulty", "")),
                skill=data.get("skill") or "debug",
                source=data.get("source") or "swe-bench-auto",
            )
        )
    return tasks


if __name__ == "__main__":
    tasks = load_generated_tasks()
    print(f"load_generated_tasks: {len(tasks)} 个任务")
    for t in tasks[:5]:
        print(f"  - {t.id:<32} {t.difficulty:<8} {t.skill}")
