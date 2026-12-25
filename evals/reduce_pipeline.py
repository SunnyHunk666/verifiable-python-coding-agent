"""SWE-bench 实例 → 自包含单文件 debug 任务的自动降维流水线。

第一步验证脚本：从本地 arrow 文件中读真实 issue + gold patch，
用 LLM 把每个 bug 降维成一个「可独立 exec + assert 判分」的单文件任务，
再用一个确定性校验器（fail-before / pass-after）自动筛掉不合格的降维结果，
最终输出「合格任务 JSON」 + 「产出率汇总」。

判分语义与手写的 tasks_swe.py 完全一致：
    grade = exec(buggy 文件) + 跑 assertions，不抛异常即通过。

用法：
    python evals/reduce_pipeline.py --repo pytest-dev/pytest --limit 5   # 先跑 5 个看质量
    python evals/reduce_pipeline.py --repo pytest-dev/pytest            # 仓库全量，输出产出率

降维用 default tier（强模型，产出率优先，一次性成本高于便宜模型）。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import pyarrow.ipc as ipc

from core.llm import call_llm
from core.llm_client import _repair_json_string

# ---------------------------------------------------------------------------
# 本地 arrow 文件路径（hash 目录名会变，用 glob 兜底，实测路径优先）
# ---------------------------------------------------------------------------

ARROW_FILES: dict[str, str] = {
    "verified": "dataset/swebench/**/swe-bench_verified-test.arrow",
    "swe_test": "dataset/swebenchall/**/swe-bench-test.arrow",
    "swe_dev": "dataset/swebenchall/**/swe-bench-dev.arrow",
}

OUT_DIR = _PROJECT_ROOT / "evals" / "generated"
TASKS_DIR = OUT_DIR / "tasks"
SUMMARY_PATH = OUT_DIR / "reduce_summary.json"

# 上下文截断上限（省钱 + 防超长撑爆 utility 输入）
PROBLEM_CHARS = 2500
PATCH_CHARS = 6000

SYSTEM_PROMPT = """你是 SWE-bench 任务降维器。给定一个真实 bug 的 issue 描述和 gold patch（官方修复），
把 bug 降维成一个「自包含单文件」的可判分任务。

必须遵守：
1. 从 patch 中找出 bug 所在的最小自包含代码单元（一个函数或一个小类），
   连同必要的少量上下文，写成一个独立 Python 文件。只允许 import 标准库。
2. buggy_src 是「修复前」状态，必须能独立 exec() 成功、不报错。
3. fixed_src 是应用 gold patch 修复后的状态，也必须能独立 exec() 成功。
4. assertions 是一段仅用 assert 的 Python 代码，放在 fixed_src 的命名空间下执行应「通过」，
   放在 buggy_src 的命名空间下执行应「抛出 AssertionError」。
   - 如果你断言「该抛异常却抛了/该抛却没抛」，用 try/except + assert 写出。
5. 不要 import 仓库内部模块；代码尽量短（目标 < 80 行）。

只输出一个 JSON 对象（不要 markdown 围栏、不要任何解释文字），字段：
{"file_name": "xxx.py", "buggy_src": "...", "fixed_src": "...", "assertions": "..."}"""


# ---------------------------------------------------------------------------
# 数据读取
# ---------------------------------------------------------------------------

def _find_arrow(name: str) -> Path:
    key = name
    if key not in ARROW_FILES:
        raise KeyError(f"unknown dataset '{name}'，可选: {list(ARROW_FILES)}")
    matches = sorted(_PROJECT_ROOT.glob(ARROW_FILES[key]))
    if not matches:
        raise FileNotFoundError(f"未找到 {key} 的 arrow 文件（glob: {ARROW_FILES[key]}）")
    return matches[0]


def load_instances(dataset: str, repo: str | None = None) -> list[dict]:
    """读 arrow 全部实例，返回 dict 列表；repo 非空则过滤。"""
    with ipc.open_stream(str(_find_arrow(dataset))) as reader:
        table = reader.read_all()
    rows = [
        {c: table.column(c)[i].as_py() for c in table.column_names}
        for i in range(table.num_rows)
    ]
    if repo:
        rows = [r for r in rows if r.get("repo") == repo]
    return rows


# ---------------------------------------------------------------------------
# LLM 生成 + 解析
# ---------------------------------------------------------------------------

def _extract_json_obj(text: str) -> dict | None:
    """从 LLM 输出里抠出第一个完整 JSON 对象。"""
    if not text:
        return None
    s = text.strip()
    # 去 markdown 围栏
    if s.startswith("```"):
        s = s.split("```", 2)[1] if s.count("```") >= 2 else s[3:]
    s = s.strip()
    if s.startswith("json"):
        s = s[4:].strip()
    # 截到第一个 { 到最后一个 }
    start, end = s.find("{"), s.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    s = s[start:end + 1]
    try:
        obj = json.loads(s)
    except json.JSONDecodeError:
        obj = json.loads(_repair_json_string(s))
    if not isinstance(obj, dict):
        return None
    return obj


def generate_reduction(inst: dict) -> dict | None:
    """调 LLM 把一个 instance 降维成 {"file_name","buggy_src","fixed_src","assertions"}。"""
    problem = (inst.get("problem_statement") or "")[:PROBLEM_CHARS]
    patch = (inst.get("patch") or "")[:PATCH_CHARS]
    user = f"## issue\n{problem}\n\n## gold patch\n{patch}\n\n请按 system 要求生成 JSON。"
    resp = call_llm(
        messages=[{"role": "user", "content": user}],
        system_prompt=SYSTEM_PROMPT,
    )
    obj = _extract_json_obj(resp.get("content", ""))
    if obj is None:
        return None
    for key in ("file_name", "buggy_src", "fixed_src", "assertions"):
        if not isinstance(obj.get(key), str) or not obj[key].strip():
            return None
    return obj


# ---------------------------------------------------------------------------
# 确定性校验器 — fail-before / pass-after，决定去留
# ---------------------------------------------------------------------------

def _check_assertions(src: str, assertions: str) -> tuple[str, str]:
    """在 src 的命名空间下执行 assertions，返回 (状态, 详情)。

    状态：'pass' | 'assert_fail' | 'error'

    在独立子进程里执行 —— LLM 生成的代码不可信，可能：
      - 修改全局状态（如 logging.basicConfig(stream=None)）污染后续校验；
      - 死循环 / 无限递归拖死父进程。
    独立子进程 + 超时把两类风险一起隔离掉。
    """
    runner = r"""
import sys, json
src, asserts = sys.stdin.read().split("\n<<<ASSERTION-SPLIT>>>\n", 1)
ns: dict = {}
try:
    exec(src, ns)
except SystemExit:
    raise
except Exception as e:
    print(json.dumps({"status": "error", "detail": f"src exec 失败: {type(e).__name__}: {e}",
                      "kind": 1})); sys.exit(0)
try:
    exec(asserts, ns)
except AssertionError as e:
    print(json.dumps({"status": "assert_fail", "detail": str(e) or "(无消息)",
                      "kind": 2})); sys.exit(0)
except Exception as e:
    print(json.dumps({"status": "error", "detail": f"assertions 抛 {type(e).__name__}: {e}",
                      "kind": 3})); sys.exit(0)
print(json.dumps({"status": "pass", "detail": "", "kind": 0}))
"""
    payload = src + "\n<<<ASSERTION-SPLIT>>>\n" + assertions
    try:
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", runner],
            input=payload.encode("utf-8"),
            capture_output=True,
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        return "error", "校验超时(>15s)，疑似死循环"
    except Exception as e:
        return "error", f"子进程启动失败: {type(e).__name__}: {e}"
    out = proc.stdout.decode("utf-8", "replace").strip()
    if not out:
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        return "error", f"子进程无输出(exit={proc.returncode}); stderr: {tail[-1] if tail else '(空)'}"
    try:
        result = json.loads(out)
    except json.JSONDecodeError:
        return "error", f"子进程输出非 JSON: {out[:80]}"
    return result["status"], result["detail"]


def validate_reduction(gen: dict) -> list[str]:
    """返回问题列表；空列表 = 合格。

    合格标准（四条同时满足）：
      1. buggy_src 能 exec（不崩）
      2. fixed_src 能 exec（不崩）
      3. buggy_src 上 assertions ≡ assert_fail（确实抓到了 bug）
      4. fixed_src 上 assertions ≡ pass（修复确实让断言通过）
    """
    problems: list[str] = []
    b, bd = _check_assertions(gen["buggy_src"], gen["assertions"])
    f, fd = _check_assertions(gen["fixed_src"], gen["assertions"])
    if b == "error":
        problems.append(f"buggy 状态异常({bd})")
    elif b != "assert_fail":
        problems.append(f"buggy 上断言应失败，实际 {b}")
    if f != "pass":
        problems.append(f"fixed 上断言应通过，实际 {f}({fd})")
    # 补充：buggy 与 fixed 必须真的有别（防止 LLM 复制粘贴出一样的两份）
    if gen["buggy_src"].strip() == gen["fixed_src"].strip():
        problems.append("buggy 与 fixed 内容完全相同")
    return problems


# ---------------------------------------------------------------------------
# 产出物落盘
# ---------------------------------------------------------------------------

def _task_json(inst: dict, gen: dict) -> dict:
    """合格降维 → 供第二步接成 evals Task 的 JSON 结构。"""
    problem = (inst.get("problem_statement") or "").strip()
    first_lines = "\n".join(problem.splitlines()[:6])
    goal = (
        f"{first_lines}\n\n"
        f"文件 {gen['file_name']} 存在一个 bug。读它、修好它，"
        f"使得行为符合 issue 描述（无需新增依赖，只用标准库）。"
    )
    return {
        "instance_id": inst.get("instance_id", ""),
        "repo": inst.get("repo", ""),
        "difficulty": inst.get("difficulty", ""),
        "file_name": gen["file_name"],
        "buggy_src": gen["buggy_src"],
        "fixed_src": gen["fixed_src"],
        "assertions": gen["assertions"],
        "goal": goal,
        "skill": "debug",
        "source": "swe-bench-auto",
    }


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def run(dataset: str, repo: str | None, limit: int | None) -> None:
    instances = load_instances(dataset, repo)
    if limit is not None:
        instances = instances[:limit]
    print(f"[pipeline] dataset={dataset} repo={repo or 'ALL'} 共 {len(instances)} 个实例\n", flush=True)

    TASKS_DIR.mkdir(parents=True, exist_ok=True)

    # 断点续跑：已落盘的实例跳过（大幅节省重跑成本）
    saved = {p.stem for p in TASKS_DIR.glob("*.json")}
    ok, failed, skipped = 0, 0, 0
    fail_reasons: Counter[str] = Counter()

    MAX_ATTEMPTS = 2  # 校验失败重试一次（多数是 LLM 生成瑕疵，重试可救回）

    for i, inst in enumerate(instances, 1):
        iid = inst.get("instance_id", f"#{i}")

        if iid in saved:
            skipped += 1
            print(f"[{i}/{len(instances)}] {iid:<32} ⏭ 已存在，跳过", flush=True)
            continue

        gen, problems = None, ["未生成"]
        for attempt in range(1, MAX_ATTEMPTS + 1):
            gen = generate_reduction(inst)
            if gen is None:
                problems = ["llm_parse_fail"]
            else:
                problems = validate_reduction(gen)
            if not problems:
                break
            if attempt < MAX_ATTEMPTS:
                print(f"[{i}/{len(instances)}] {iid:<32} ↻ 第{attempt}次失败({problems[0][:40]})，重试...", flush=True)

        if problems:
            failed += 1
            fail_reasons.update(p[:p.find("(")].strip() for p in problems)
            print(f"[{i}/{len(instances)}] {iid:<32} ✗ 校验不通过: {'; '.join(problems[:2])}", flush=True)
            continue

        ok += 1
        out_path = TASKS_DIR / f"{iid}.json"
        out_path.write_text(
            json.dumps(_task_json(inst, gen), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"[{i}/{len(instances)}] {iid:<32} ✓ 合格 → {out_path.name}", flush=True)

    summary = {
        "dataset": dataset,
        "repo": repo or "ALL",
        "total": len(instances),
        "ok": ok,
        "failed": failed,
        "skipped": skipped,
        "yield_rate": round((ok + skipped) / len(instances), 4) if instances else 0.0,
        "fail_reasons": dict(fail_reasons),
    }
    SUMMARY_PATH.parent.mkdir(parents=True, exist_ok=True)
    SUMMARY_PATH.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("\n" + "=" * 60)
    print(f"本次合格: {ok}  已跳过: {skipped}  失败: {failed}")
    print(f"累计产出率: {ok + skipped}/{len(instances)} = {summary['yield_rate']:.1%}")
    if fail_reasons:
        print("失败原因分布:")
        for reason, n in fail_reasons.most_common():
            print(f"  {reason:<28s} {n}")
    print(f"合格任务已写入: {TASKS_DIR}")
    print(f"汇总已写入: {SUMMARY_PATH}")


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="SWE-bench 降维流水线（第一步）")
    parser.add_argument("--dataset", default="swe_test",
                        choices=list(ARROW_FILES), help="数据源，默认 swe_test")
    parser.add_argument("--repo", default=None, help="只处理该 repo，如 pytest-dev/pytest")
    parser.add_argument("--limit", type=int, default=None, help="最多处理 N 个实例（先小样本验证）")
    args = parser.parse_args()

    run(args.dataset, args.repo, args.limit)


if __name__ == "__main__":
    main()
