"""Cross-run the six archived Requests #5087 test suites against three fixed implementations."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile

from evals.dev_acceptance.run import save
from evals.local_bench.replay_implementation_evidence import ARCHIVE, TEST
from evals.local_bench.repo_pilot import fresh_workspace, generated_test_trial, load_candidates, manifest
from evals.local_bench.review_failed_regressions import REPORTS, read


ISSUE = "psf__requests-5087"
IMPL = "requests/models.py"
AB = REPORTS / "implementation_review_ab01"
PROBE = Path(__file__).with_name("fixtures") / "requests_5087_public.py"
PUBLIC_TEST = "tests/test_issue_contract.py"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def alternative(source):
    anchor = b"                raise self._content_error"
    if source.count(anchor) != 1:
        raise ValueError("Unexpected archived replay branch")
    newline = b"\r\n" if b"\r\n" in source else b"\n"
    return source.replace(anchor, newline.join((
        b"                error = self._content_error",
        b"                if type(error) is ChunkedEncodingError:",
        b"                    raise ChunkedEncodingError(*error.args, request=error.request, response=error.response)",
        anchor,
    )))


def execute(ws, name, image, scratch, *, probe=False):
    args = ["-s", name] if probe else [name]
    run = generated_test_trial(ws, "python", args, scratch / "pytest.json", docker_image=image)
    items = run["items"]
    if run.get("infrastructure_errors") or run["exit_code"] not in (0, 1) or not items:
        raise RuntimeError(f"Invalid pytest execution: {run.get('output', '')}")
    nodes = {}
    lines = (ws.repo_dir / name).read_text(encoding="utf-8").splitlines()
    for item in items:
        phases = item["phases"]
        if (item["nodeid"] in nodes or item["file"] != name
                or any(phases.get(p) != {"outcome": "passed", "xfail": False} for p in ("setup", "teardown"))
                or phases.get("call") not in ({"outcome": "passed", "xfail": False},
                                              {"outcome": "failed", "xfail": False})):
            raise RuntimeError(f"Incomplete or unexpected test execution: {item}")
        node = nodes[item["nodeid"]] = {"status": phases["call"]["outcome"]}
        if node["status"] == "failed":
            loc = item["failure_locations"]["call"]
            if loc["file"] != name or not 1 <= loc["line"] <= len(lines):
                raise RuntimeError(f"Unexpected failure location: {loc}")
            node.update(line=loc["line"], statement=lines[loc["line"] - 1].strip())
    if bool(run["exit_code"]) != any(n["status"] == "failed" for n in nodes.values()):
        raise RuntimeError("Exit status does not match observed test bodies")
    result = {"exit_code": run["exit_code"], "nodes": nodes}
    output = run["output"].split("OPENCLAW_GRADER_EVIDENCE=", 1)[0]
    if run["exit_code"]:
        result["pytest_output"] = output
    if probe:
        marker = "REPLAY_OBSERVATION="
        observed, = [line.removeprefix(marker) for line in output.splitlines() if line.startswith(marker)]
        result["observed"] = json.loads(observed)
    return result


def replay(output, *, remove_identity_assertion=False):
    case = next(c for c in load_candidates(repos=["psf/requests"]) if c.instance_id == ISSUE)
    archive = ARCHIVE / ISSUE
    image = read(archive / "public.json")["repository_workflow"]["docker_image"]
    submitted = (archive / "agent_workspace" / IMPL).read_bytes()
    artifacts = read(archive / "agent.json")["completion"]["artifacts"]
    if {k.replace("\\", "/"): v for k, v in artifacts.items()} != {IMPL: sha(submitted)}:
        raise ValueError("Archived implementation digest mismatch")
    rows = [r for r in read(AB / "results.json")["trials"] if r["issue"] == ISSUE]
    if len({r["trial"] for r in rows}) != 6 or len(rows) != 6:
        raise ValueError("Expected the six distinct archived reviews")
    report = {"issue": ISSUE, "base_commit": case.base_commit, "docker_image": image, "model_calls": 0,
              "common_submission": str(archive.relative_to(REPORTS).as_posix()), "probe_sha256": sha(PROBE.read_bytes()),
              "implementation_sha256": {}, "public_checks": {}, "trials": []}
    output.mkdir(parents=True, exist_ok=True)
    if remove_identity_assertion:
        prior_dir = REPORTS / "requests_identity_review01"
        if output.resolve() == prior_dir.resolve():
            raise ValueError("The comparison needs the original identity-check report")
        prior = read(prior_dir / "evidence.json")
        originals = {t["trial"]: t for t in prior["trials"]}
        report["removed_assertion"] = "assert second.value is first.value"
    with tempfile.TemporaryDirectory(dir=output) as directory:
        scratch = Path(directory)
        variants = {side: fresh_workspace(case, scratch / side, archive / "grader")
                    for side in ("base", "submitted", "alternative")}
        original = manifest(variants["base"].repo_dir)
        if TEST in original or PUBLIC_TEST in original or sha(submitted) == original[IMPL]:
            raise ValueError("Invalid control workspace")
        for side, ws in variants.items():
            if manifest(ws.repo_dir) != original:
                raise ValueError("Initial checkouts differ")
            if side != "base":
                (ws.repo_dir / IMPL).write_bytes(submitted if side == "submitted" else alternative(submitted))
            report["implementation_sha256"][side] = sha((ws.repo_dir / IMPL).read_bytes())
            (ws.repo_dir / PUBLIC_TEST).write_bytes(PROBE.read_bytes())
            report["public_checks"][side] = execute(ws, PUBLIC_TEST, image, scratch, probe=True)
        public = report["public_checks"]
        for side, run in public.items():
            failed = [n.split("::")[-1] for n, item in run["nodes"].items() if item["status"] == "failed"]
            if len(run["nodes"]) != 3 or failed != (["test_repeat_after_interrupted_read"] if side == "base" else []):
                raise RuntimeError(f"Public behavioral control failed: {side} {run}")
        observed = public["alternative"]["observed"]
        if (observed["reads"] != public["submitted"]["observed"]["reads"]
                or observed["reads"][0] != observed["reads"][1]
                or observed["reads"][0]["type"] != "ChunkedEncodingError"
                or observed["same_object"] or not public["submitted"]["observed"]["same_object"]):
            raise RuntimeError("Could not isolate exception identity on the interrupted read")
        print("Public behavior and identity controls verified", flush=True)
        if remove_identity_assertion and any(
            report[k] != prior[k] for k in ("base_commit", "docker_image", "implementation_sha256", "probe_sha256")
        ):
            raise ValueError("The comparison requires identical execution inputs")
        for row in rows:
            folder = AB / row["trial"]
            receipt = read(folder / "paired.json")
            source = (folder / "workspace" / TEST).read_bytes()
            if receipt["inputs"]["tests"] != {TEST: sha(source)} or receipt["inputs"]["docker_image"] != image:
                raise ValueError("Archived test or image mismatch")
            change = {}
            if remove_identity_assertion:
                original = originals[folder.name]
                if sha(source) != original["source_sha256"]:
                    raise ValueError("Test does not match the first replay")
                lines = source.splitlines(keepends=True)
                index, = [i for i, line in enumerate(lines) if line.strip() == report["removed_assertion"].encode()]
                change = {"original_sha256": sha(source), "removed_line": index + 1,
                          "original_exit_codes": {k: v["exit_code"] for k, v in original["runs"].items()}}
                del lines[index]
                source = b"".join(lines)
            results = {}
            for side, ws in variants.items():
                (ws.repo_dir / TEST).write_bytes(source)
                run = results[side] = execute(ws, TEST, image, scratch)
                if run["nodes"].keys() != receipt["base"]["nodes"].keys():
                    raise RuntimeError(f"Collected tests differ in {folder.name} {side}")
            report["trials"].append({"trial": folder.name, "arm": "B" if row["paired_gate"] else "A",
                                     **change, "source_sha256": sha(source), "source": source.decode(), "runs": results})
            print(folder.name, {s: r["exit_code"] for s, r in results.items()}, flush=True)
    save(output / "evidence.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--remove-identity-assertion", action="store_true")
    args = parser.parse_args()
    replay(args.output.resolve(), remove_identity_assertion=args.remove_identity_assertion)
