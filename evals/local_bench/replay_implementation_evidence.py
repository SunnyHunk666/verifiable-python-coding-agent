"""Offline controls for Requests #5087 and Flask #4992 using archived Agent implementations."""
import argparse
import hashlib
from pathlib import Path
import tempfile

from evals.dev_acceptance.run import save
from evals.local_bench.implementation_evidence import measure, receipt_current
from evals.local_bench.repo_pilot import fresh_workspace, load_candidates, manifest
from evals.local_bench.review_failed_regressions import REPORTS, read


ARCHIVE = REPORTS / "gpt62_sol_docker30_live01"
TEST = "tests/test_submission_behavior.py"
REQUESTS_WEAK = '''from types import SimpleNamespace

import pytest
from requests import Response
from requests.exceptions import ChunkedEncodingError
from urllib3.exceptions import ProtocolError


def test_read_error():
    def interrupted_body():
        yield b"partial"
        raise ProtocolError("read interrupted")

    body = interrupted_body()
    response = Response()
    response.status_code = 200
    response.raw = SimpleNamespace(stream=lambda *args, **kwargs: body)
    with pytest.raises(ChunkedEncodingError):
        response.content
'''
FLASK_SETUP = '''import tomllib
from flask.config import Config


def test_load_config(tmp_path):
    (tmp_path / "settings.toml").write_bytes(b"ANSWER = 42")
    config = Config(str(tmp_path))
'''
CONTROLS = {
    "psf__requests-5087": {
        "implementation": "requests/models.py",
        "strong": REQUESTS_WEAK + "    with pytest.raises(ChunkedEncodingError):\n        response.content\n",
        "weak": REQUESTS_WEAK,
        "error": "def test_read_error(unavailable_response_fixture):\n    assert unavailable_response_fixture\n",
        "error_status": "fixture_error",
    },
    "pallets__flask-4992": {
        "implementation": "src/flask/config.py",
        "strong": FLASK_SETUP + '    config.from_file("settings.toml", tomllib.load, mode="b")\n    assert config["ANSWER"] == 42\n',
        "weak": FLASK_SETUP + '    config.from_file("settings.toml", lambda f: tomllib.loads(f.read()))\n    assert config["ANSWER"] == 42\n',
        "error": "from absent_submission_dependency import load_config\n\ndef test_load_config():\n    assert load_config()\n",
        "error_status": "collection_error",
    },
}


def exercise(case, grade, folder):
    instance = case.instance_id
    control = CONTROLS[instance]
    archive = ARCHIVE / instance
    repo = read(archive / "public.json")["repository_workflow"]
    image = repo["docker_image"]
    impl = control["implementation"]
    artifacts = read(archive / "agent.json")["completion"]["artifacts"]
    submitted = (archive / "agent_workspace" / impl).read_bytes()
    if (grade["changed"] != [impl] or {k.replace("\\", "/"): v for k, v in artifacts.items()}
            != {impl: hashlib.sha256(submitted).hexdigest()}):
        raise ValueError(f"Archived implementation does not match the recorded delivery: {instance}")
    base, candidate = [fresh_workspace(case, folder / side, archive / "grader") for side in ("base", "submitted")]
    if manifest(base.repo_dir) != manifest(candidate.repo_dir) or (base.repo_dir / TEST).exists():
        raise ValueError("Expected matching clean base checkouts and a new test path")
    candidate_impl = candidate.repo_dir / impl
    original = candidate_impl.read_bytes()
    if submitted == original:
        raise ValueError("Archived implementation equals base")
    candidate_impl.write_bytes(submitted)
    files = [TEST]
    results = {}
    stale = {}
    for name, expected in (("strong", "distinguishes_change"), ("weak", "passes_both"),
                           ("error", "unusable_execution"), ("unchanged_implementation", "both_failed")):
        source = control["strong" if name == "unchanged_implementation" else name]
        if name == "unchanged_implementation":
            candidate_impl.write_bytes(original)
        for ws in (base, candidate):
            (ws.repo_dir / TEST).write_bytes(source.encode())
        if name in ("weak", "unchanged_implementation"):
            key = "test_changed" if name == "weak" else "implementation_changed"
            stale[key] = not receipt_current(results["strong"], base, candidate, files, image)
        receipt = results[name] = measure(base, candidate, files, image, folder / name)
        if receipt["verdict"] != expected or not receipt_current(receipt, base, candidate, files, image):
            raise RuntimeError(f"{instance} {name}: unexpected paired evidence {receipt}")
        if name == "error" and any(receipt[s]["status"] != control["error_status"] for s in ("base", "submitted")):
            raise RuntimeError(f"{instance}: incorrect failure phase")
        print(instance, name, receipt["verdict"], flush=True)
    if not all(stale.values()):
        raise RuntimeError("Changed delivery inputs incorrectly reused earlier evidence")
    return {"base_commit": case.base_commit, "archive": ARCHIVE.name + "/" + instance, "implementation": impl,
            "implementation_sha256": hashlib.sha256(submitted).hexdigest(),
            "archived_upstream_grade": grade["passed"], "stale_rejected": stale, "controls": results,
            "test_sources": {k: control[k] for k in ("strong", "weak", "error")}}


def replay(output):
    cases = {c.instance_id: c for c in load_candidates(repos=["psf/requests", "pallets/flask"])}
    grades = {r["id"]: r["grade"] for r in read(ARCHIVE / "results.json")["tasks"] if r["id"] in CONTROLS}
    output.mkdir(parents=True, exist_ok=True)
    report = {"model_calls": 0, "test_file": TEST, "cases": {}}
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        for name in CONTROLS:
            report["cases"][name] = exercise(cases[name], grades[name], Path(tmp) / name)
    save(output / "evidence.json", report)
    lines = ["# 实现修改与新增测试的离线对照", "",
             "从相同的历史基线创建两个工作区，在提交侧还原经摘要校验的 Agent 实现。两边加入本次编写的同一份测试，"
             "使用固定的本地 Docker 镜像分别运行。未修复对照单独将提交侧实现还原到基线，继续使用强测试。",
             "", "| 任务 | 对照 | 原始实现 | 提交侧 | 结论 |", "|---|---|---|---|---|"]
    labels = {"strong": "强测试", "weak": "弱测试", "error": "运行错误", "unchanged_implementation": "未修复实现"}
    states = {"call_failed": "测试体失败", "all_passed": "通过", "collection_error": "收集错误",
              "fixture_error": "fixture 出错"}
    verdicts = {"distinguishes_change": "能区分", "passes_both": "两版都通过", "unusable_execution": "缺少有效执行证据",
                "both_failed": "两版都失败"}
    for issue, row in report["cases"].items():
        for name, receipt in row["controls"].items():
            lines.append(f"| {issue} | {labels[name]} | {states[receipt['base']['status']]} | "
                         f"{states[receipt['submitted']['status']]} | {verdicts[receipt['verdict']]} |")
    lines.extend(["", "Requests 的强测试连续读取同一响应两次，弱测试只检查第一次读取抛出的异常。"
                  "Flask 的强测试调用题面示例中的 `mode=\"b\"`，用 `tomllib.load` 读取配置并核对值。"
                  "弱测试用文本加载器完成同一项配置读取，旧实现也能通过。",
                  "", "历史上游验收中 Requests 通过，Flask 未通过。Flask 的公开题面举例使用 `mode=\"b\"`，"
                  "上游测试调用 `text=False`。本次行为对照和历史上游验收分别记录。",
                  "", "两项任务均确认测试内容变化或提交侧实现变化后，原强测试回执失效。"
                  "完整记录包含用例源码、两侧工作区摘要、镜像 ID、节点、失败阶段、行号及输出。",
                  "", "[逐项执行证据](evidence.json)"])
    (output / "review.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    replay(parser.parse_args().output.resolve())
