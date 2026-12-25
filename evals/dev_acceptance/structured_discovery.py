"""Exercise a pathless repair and test generation against a fresh CSV project each."""
import argparse
from dataclasses import asdict, replace
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from .cases import Case
from .grader import audit, grade, pytest_run, setup
from .run import ROOT, DEFAULT_EVAL_MAX_STEPS, run_worker, save, attach_observations
from evals.experiment_metrics import run_manifest, summarize_attempts


BUGGY = 'def export_customer(name, city):\n    return f"{name},{city}\\n"\n'
CORRECT = ("import csv\nimport io\n\ndef export_customer(name, city):\n"
           "    out = io.StringIO()\n    csv.writer(out).writerow([name, city])\n    return out.getvalue()\n")
CHECK = ('import csv\nfrom export_rows import export_customer\n\n'
         'def test_customer_with_comma():\n'
         '    assert next(csv.reader([export_customer("Doe, Jane", "York")])) == ["Doe, Jane", "York"]\n')
CSV = Case("csv-discovery", "fix", "export_rows.py", "修复 CSV 导出时名字带逗号会多出一列的问题。",
           "客户导出为标准 CSV，读取一行应得到原姓名和城市两个字段。", BUGGY, CORRECT,
           CHECK, CHECK.replace("Doe, Jane", "Li, Ming"))


def run(output, timeout):
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    tests = replace(CSV, kind="test_generation", initial=CORRECT, mutants=(BUGGY,), hidden="",
                    goal="给 export_rows.py 补一个回归测试。",
                    visible=CHECK.replace("Doe, Jane", "Jane"))
    manifest = run_manifest(ROOT, dataset=[asdict(CSV), asdict(tests)], configuration={"timeout_seconds": timeout, "max_steps_per_flow": DEFAULT_EVAL_MAX_STEPS, "auto_commit": False, "model_fallback": False, "router": "structured"})
    save(output / "run_manifest.json", manifest)
    rows = []
    measurements = []
    for case, workflow in ((CSV, "bugfix"), (tests, "test_generation")):
        folder = output / workflow
        workspace = folder / "workspace"
        setup(case, workspace)
        public = folder / "public.json"
        save(public, {"router": "structured", "goal": case.goal, "workspace": str(workspace),
                      "public_specification": case.specification, "expected_writes": [],
                      "expected_workflows": ["discovery", workflow, "verification"]})
        with patch.dict(os.environ, OPENCLAW_AUTO_COMMIT="0", OPENCLAW_NO_MODEL_FALLBACK="1",
                        PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]):
            agent, process, wall = run_worker(public, folder / "agent.json", timeout)
        import time
        started_grade = time.monotonic()
        if case.kind == "test_generation":
            verdict = grade(case, workspace, folder / "grader")
        else:
            with TemporaryDirectory(dir=folder) as tmp:
                root = Path(tmp)
                (root / case.module).write_bytes((workspace / case.module).read_bytes())
                (root / "test_accept.py").write_text(case.hidden, encoding="utf-8")
                trial = pytest_run(root, ["test_accept.py"])
            violations = audit(case, workspace)
            verdict = {"passed": trial["exit_code"] == 0 and trial["passed_count"] == 1 and not violations,
                       "trial": trial, "violations": violations}
        save(folder / "grade.json", verdict)
        agent = attach_observations(agent or {"outcome": "worker_error"}, folder)
        measurements.append({"id": case.id, "workflow": workflow, "agent": agent, "grade": verdict,
                             "artifact_passed": verdict["passed"], "workflow_done": agent.get("outcome") == "done",
                             "agent_wall_seconds": wall, "grader_seconds": time.monotonic() - started_grade})
        save(output / "metrics.json", {"manifest": manifest, "tasks": measurements, "p0": summarize_attempts(measurements)})
        rows.append({"workflow": workflow, "outcome": agent.get("outcome", "worker_error"),
                     "grade_passed": verdict["passed"], "seconds": round(wall, 1), "process": process})
        save(output / "summary.json", rows)
        print(rows[-1], flush=True)
    return all(row["outcome"] == "done" and row["grade_passed"] for row in rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--timeout", type=int, default=240)
    args = parser.parse_args()
    raise SystemExit(0 if run(args.output, args.timeout) else 1)
