"""Inspect selected completed but independently failing archived submissions from the 30-task suite."""
import argparse
from collections import Counter
import hashlib
from pathlib import Path
import subprocess
import tempfile

from evals.dev_acceptance.repository_container import command
from evals.dev_acceptance.run import save
from evals.local_bench.replay_implementation_evidence import ARCHIVE
from evals.local_bench.review_failed_regressions import REPORTS, read, replace_once, run_probe


def docker_run(workspace, repo, args):
    argv = command(workspace, repo["docker_image"], args, 55, package_root=repo["package_root"])
    proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=65)
    if proc.returncode not in (0, 1, 2, 3):
        raise RuntimeError((proc.stderr + proc.stdout)[-2000:])
    return {"exit": proc.returncode, "output": (proc.stdout + proc.stderr)[-12000:]}


def controls(issue, folder, repo, tmp):
    submitted = folder / "grading/submission/workspace"
    if issue.endswith("-7749"):
        # A temporary standalone file reproduces the public example, separate from the upstream test.
        code = ("import os, pathlib, pytest, tempfile; d=tempfile.mkdtemp(); os.chdir(d); "
                "pathlib.Path('test_example.py').write_text('@deco\\ndef test():\\n    pass\\n'); "
                "raise SystemExit(pytest.main(['-q','--tb=short','test_example.py']))")
        runs = {k: docker_run(ws, repo, ["-c", code]) for k, ws in (
            ("base", folder / "before/workspace"), ("submission", submitted), ("reference", folder / "reference/workspace"))}
        if any(runs[k]["exit"] != 3 or "INTERNALERROR> IndexError" not in runs[k]["output"]
               for k in ("base", "submission")) or runs["reference"]["exit"] != 2 or "NameError" not in runs["reference"]["output"]:
            raise RuntimeError("Unexpected decorator collection results")
        return runs
    if issue.endswith("-9064"):
        name = "src/_pytest/stepwise.py"
        source = (submitted / name).read_text(encoding="utf-8")
        revised = replace_once(source, "enable stepwise mode, ignoring the first failure but stopping on the next failure",
                               "ignore the first failure but stop on the next failure. This implicitly enables --stepwise.")
        suite = "testing/test_stepwise.py"
        return {"original": run_probe(submitted, repo, suite, None, tmp, (11, 1)),
                "help_text_only": run_probe(submitted, repo, suite, (name, revised), tmp, (12, 0))}
    if issue.endswith("-8124"):
        prefix = "testing/test_skipping.py::TestEvaluation::test_skipif_markeval_namespace_"
        run = docker_run(submitted, repo, ["-m", "pytest", "-p", "no:cacheprovider", "-q", "--tb=short",
                                           prefix + "multiple", prefix + "ValueError"])
        if run["exit"] != 1 or "2 failed" not in run["output"]:
            raise RuntimeError("Did not reproduce both namespace failures cleanly: " + run["output"])
        return {"upstream_failures": run}
    if issue.endswith("-7673"):
        name = "testing/logging/test_caplog_handler_level.py"
        source = (folder / "agent_workspace" / name).read_text(encoding="utf-8")
        record = replace_once(source, "            caplog.set_level(logging.INFO)",
                              "            global original_level\n            original_level = caplog.handler.level\n"
                              "            caplog.set_level(logging.INFO)")
        record = replace_once(record, "== logging.WARNING", "== original_level")
        result = {}
        for version in ("buggy", "fixed"):
            ws = folder / "grading" / version / "workspace"
            for configured in (True, False):
                variant = record if configured else replace_once(record, 'runpytest("--log-level=WARNING")', "runpytest()")
                green = version == "fixed" or configured
                result[f"{version}_configured_{configured}"] = run_probe(
                    ws, repo, name, (name, variant), tmp, (int(green), int(not green)))
        return result
    if issue.endswith("-4992"):
        return read(REPORTS / "pytest_evidence_and_flask_audit/replay.json")[issue]["public_api_probe"]
    return next(r for r in read(REPORTS / "regression_both_red_review/controls.json")["submissions"]
                if r["directory"] == folder.relative_to(REPORTS).as_posix())["controls"]


def review(output):
    primary = read(ARCHIVE / "results.json")["tasks"]
    other = REPORTS / "repo_docker30_baseline_live600"
    selected = [(ARCHIVE, t) for t in primary if t["id"].split("-")[-1] in ("7749", "9064", "8124", "4992", "7673")]
    selected.append((other, next(t for t in read(other / "results.json")["tasks"] if t["id"].endswith("-11160"))))
    eligible = [t for t in primary if t["workflow_done"] and not t["artifact_passed"]]
    report = {"archive": ARCHIVE.name, "tasks": len(primary), "workflow_done": sum(t["workflow_done"] for t in primary),
              "eligible": {t["id"]: t["workflow"] for t in eligible},
              "eligible_by_workflow": dict(Counter(t["workflow"] for t in eligible)), "cases": {}}
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temp:
        for archive, task in selected:
            issue = task["id"]
            folder = archive / issue
            grade = task["grade"]
            if not task["workflow_done"] or grade["passed"] or task["artifact_passed"]:
                raise ValueError(f"Ineligible submission: {folder}")
            repo = read(folder / "public.json")["repository_workflow"]
            artifacts = {k.replace("\\", "/"): v for k, v in read(folder / "agent.json")["completion"]["artifacts"].items()}
            digest = {name: hashlib.sha256((folder / "agent_workspace" / name).read_bytes()).hexdigest()
                      for name in grade["changed"]}
            if any(artifacts.get(k) != v for k, v in digest.items()):
                raise ValueError("Archived delivery digest mismatch")
            for side in grade["trials"]:
                ws = folder / "grading" / side / "workspace"
                if any(hashlib.sha256((ws / k).read_bytes()).hexdigest() != v for k, v in digest.items()):
                    raise ValueError("Grader used different artifacts")
            report["cases"][issue] = {"archive": archive.name, "workflow": task["workflow"],
                                      "image": repo["docker_image"], "artifacts": digest,
                                      "target": {s: t.get("target", t.get("exit_code")) for s, t in grade["trials"].items()},
                                      "controls": controls(issue, folder, repo, Path(temp))}
            print(issue, "reviewed", flush=True)
    save(output / "audit.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    review(parser.parse_args().output.resolve())
