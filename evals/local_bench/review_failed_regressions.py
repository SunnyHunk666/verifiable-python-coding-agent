"""Read-only Docker controls for the five archived suites that failed on both versions."""
import argparse
from collections import Counter
import difflib
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from evals.dev_acceptance.repository_container import _mount, command
from evals.dev_acceptance.run import ROOT, save
from tools.verification.pytest_capture import command_result, instrument


REPORTS = ROOT / "evals/reports"


def read(path):
    return json.loads(path.read_bytes())


def replace_once(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f"Archived source no longer matches {old!r}")
    return source.replace(old, new)


def outcomes_only_7490(test, second):
    if second:
        return replace_once(test, '    result.stdout.fnmatch_lines(["*XPASS*test_xpass_test*", "*xfail*"])\n', "")
    revised = replace_once(test, '    result.stdout.fnmatch_lines(["XPASS*test_xpass_test*"])\n', "")
    return replace_once(revised, '    result.stdout.fnmatch_lines(\n        [\n'
                        '            "FAILED*test_wrong_exception*",\n'
                        '            "XFAIL*test_expected_exception*",\n        ]\n    )', "")


def run_probe(workspace, repo, target, overlay, temporary, expected):
    argv, marker = instrument(["python", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                               "--rootdir", "/workspace", "--confcutdir", "/workspace", target])
    cmd = command(workspace, repo["docker_image"], argv[1:], 55, package_root=repo["package_root"])
    delta = []
    if overlay:
        name, replacement = overlay
        previous = (workspace / name).read_text(encoding="utf-8")
        file = temporary / "overlay.py"
        file.write_bytes(replacement.encode())
        at = cmd.index("--entrypoint")
        cmd[at:at] = ["--mount", _mount(file, "/workspace/" + name, readonly=True)]
        delta = list(difflib.unified_diff(previous.splitlines(), replacement.splitlines(), lineterm="",
                                          fromfile=name, tofile=name))
    process = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=65)
    result = command_result(process, marker)
    if not hasattr(result, "observation") or result.observation["collection_errors"]:
        raise RuntimeError((process.stderr + process.stdout)[-1500:])
    outcomes = {}
    for item in result.observation["items"]:
        phases = item["phases"]
        if (any(phases[s] != {"outcome": "passed", "xfail": False} for s in ("setup", "teardown"))
                or phases["call"]["xfail"]):
            raise ValueError(f"Unusable execution of {item['nodeid']}")
        outcomes[item["nodeid"]] = phases["call"]["outcome"]
    counts = Counter(outcomes.values())
    if (counts["passed"], counts["failed"]) != expected or process.returncode != int(bool(expected[1])):
        raise RuntimeError(f"{target}: {counts}, exit {process.returncode}\n{result.output[-3500:]}")
    return {"target": target, "exit": process.returncode, "nodes": outcomes, "overlay_diff": delta}


def review(row, temporary):
    folder = REPORTS / row["directory"]
    grade = next(r["grade"] for r in read(folder.parent / "results.json")["tasks"] if r["id"] == row["issue"])
    repo = read(folder / "public.json")["repository_workflow"]
    name, = grade["changed"]
    raw = (folder / "agent_workspace" / name).read_bytes()
    digests = {k.replace("\\", "/"): v for k, v in read(folder / "agent.json")["completion"]["artifacts"].items()}
    digest = hashlib.sha256(raw).hexdigest()
    if digests[name] != digest:
        raise ValueError(f"Archived submission differs: {name}")
    versions = {v: folder / "grading" / v / "workspace" for v in ("buggy", "fixed")}
    if any((ws / name).read_bytes() != raw for ws in versions.values()):
        raise ValueError(f"Paired grader used different submission bytes: {name}")
    nodes = {}
    for version, trial in grade["trials"].items():
        if trial["infrastructure_errors"] or trial["exit_code"] != 1:
            raise ValueError("Expected two usable red suites")
        for i in trial["items"]:
            phases = i["phases"]
            if (i["file"] != name or any(phases[s] != {"outcome": "passed", "xfail": False}
                                         for s in ("setup", "teardown")) or phases["call"]["xfail"]):
                raise ValueError("Unexpected archived execution")
            nodes.setdefault(i["nodeid"], {})[version] = phases["call"]["outcome"]
    if any(set(pair) != versions.keys() for pair in nodes.values()):
        raise ValueError("Different nodes collected across versions")
    probes = {}

    def probe(label, version, target, overlay, expected):
        ws = versions[version] if version in versions else folder / version / "workspace"
        probes[label] = {"version": version, **run_probe(ws, repo, target, overlay, temporary, expected)}

    test = (versions["fixed"] / name).read_text(encoding="utf-8")
    if row["issue"].endswith("-11160"):
        impl = "src/_pytest/recwarn.py"
        original = (versions["buggy"] / impl).read_text(encoding="utf-8")
        exact_only = replace_once(original, "if issubclass(w.category, cls):", "if w.category is cls:")
        probe("issue_suggested_implementation", "buggy", name, (impl, exact_only), (2, 0))
        if "30_baseline_" in row["directory"]:
            target = "testing/test_recwarn.py::TestSubclassWarningPop::test_pop_finds_best_inexact_match"
            probe("upstream_fallback", "reference", target, None, (1, 0))
            probe("upstream_fallback_exact_only", "reference", target, (impl, exact_only), (0, 1))
    elif row["issue"].endswith("-7490"):
        second = "v2/" in row["directory"]
        revised = outcomes_only_7490(test, second)
        expected = ((0, 2), (2, 0)) if second else ((1, 4), (5, 0))
        for version, counts in zip(versions, expected):
            probe("outcomes_only_" + version, version, name, (name, revised), counts)
    elif row["issue"].endswith("-7571"):
        revised = replace_once(test, '            caplog.set_level(logging.DEBUG, logger="some.logger")\n', "")
        probe("keep_intentional_failure_one_set_level", "fixed", name, (name, revised), (3, 0))
        impl = "src/_pytest/logging.py"
        source = (versions["fixed"] / impl).read_text(encoding="utf-8")
        corrected = replace_once(source, "        self._initial_handler_level = self.handler.level",
                                 "        if self._initial_handler_level is None:\n"
                                 "            self._initial_handler_level = self.handler.level")
        probe("keep_original_tests_save_level_only_once", "fixed", name, (impl, corrected), (3, 0))
    return {"directory": row["directory"], "file": name, "sha256": digest, "image": repo["docker_image"],
            "historical_nodes": nodes, "controls": probes}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    output = parser.parse_args().output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    rows = read(REPORTS / "regression_seed_inventory/audit.json")["attempts"]
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        results = [review(row, Path(directory)) for row in rows if row["category"] == "both_suites_failed"]
    save(output, {"submissions": results})
    print(f"Verified {len(results)} submissions and {sum(len(r['controls']) for r in results)} controls.")
