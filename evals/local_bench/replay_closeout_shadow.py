"""Compare the published closeout, the same submission today, and a calibrated reference."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from agent.create_agent import _build_agent
from evals.dev_acceptance.repository_runtime import configure_repository_tools, public_validation_runner, repository_spec
from evals.dev_acceptance.run import save
from tools.executor import ToolCall
from tools.workspace_policy import WorkspacePolicy
from .closeout_shadow import ISSUE, inspect_closeout
from .data import load_candidates
from .fetch import apply_patch
from .repo_pilot import fresh_workspace, manifest


def replay_version(case, public, folder, files):
    root = fresh_workspace(case, folder / "workspace", folder / "unused").repo_dir
    repo = public["repository_workflow"]
    policy = WorkspacePolicy.from_dict(public["file_policy"])
    spec = repository_spec(root, public["goal"], policy, repo)
    with patch.dict(os.environ, OPENCLAW_SANDBOX_ROOT=str(root), OPENCLAW_NONINTERACTIVE="1"):
        runtime = _build_agent(root, root)
        runtime.goal.reset(spec.objective, spec)
        configure_repository_tools(runtime, spec, repo, folder)
        runtime.context.update(public_validation_paths=tuple(repo["public_tests"]),
                               public_validation_runner=public_validation_runner(root, repo, folder))

        def call(name, **kwargs):
            result = runtime.executor.execute(ToolCall(f"shadow-{name}", name, kwargs))
            if result.is_error:
                raise RuntimeError(result.content)
            return result

        for name, data in files.items():
            call("write", path=name, content=data.decode("utf-8"))
            if (root / name).read_bytes() != data:
                raise ValueError(f"Replay write differs from the submitted bytes: {name}")
        run = call("run_tests")
        if not run.metadata.get("test_ok"):
            raise RuntimeError(run.content)
        step = call("complete_task", step_id=0, artifacts=list(files), require_passing_tests=True)
        if not step.metadata.get("step_receipt"):
            raise RuntimeError(step.content)
        call("complete_task", step_id=1, require_passing_tests=True)
        finish = call("goal_complete")
        if runtime.goal.outcome != "done":
            raise RuntimeError(finish.content)
        agent = {"outcome": runtime.goal.outcome, "completion": runtime.goal.completion}
    return inspect_closeout(case, root, repo["docker_image"], agent, folder)


def replay(archive, output):
    case = next(c for c in load_candidates(max_patch_files=4, max_f2p=10, max_p2p=130) if c.instance_id == ISSUE)
    folder = archive.resolve() / ISSUE
    def read(name):
        return json.loads((folder / name).read_bytes())
    public, agent, calibration = read("public.json"), read("agent.json"), read("calibration.json")
    image = public["repository_workflow"]["docker_image"]
    ref_digest = hashlib.sha256((folder / "grader/reference.patch").read_bytes()).hexdigest()
    if (not calibration["eligible"] or calibration["base_commit"] != case.base_commit
            or calibration["docker_image_id"] != image or calibration["reference_sha256"] != ref_digest):
        raise ValueError("Calibration does not match the archived repository")
    output.mkdir(parents=True, exist_ok=True)
    root = folder / "agent_workspace"
    archived = inspect_closeout(case, root, image, agent, output)
    report = {"archive": archive.name, "reference_patch_sha256": ref_digest, "archived": archived}
    save(output / "shadow.json", report)
    with tempfile.TemporaryDirectory(dir=output) as temp:
        temp = Path(temp)
        if archived.get("submission"):
            files = {p: (root / p).read_bytes() for p in archived["artifacts"]}
            if any(hashlib.sha256(data).hexdigest() != archived["artifacts"][p] for p, data in files.items()):
                raise ValueError("Archived files changed between observations")
            report["submission_replay"] = replay_version(case, public, temp / "agent", files)
            save(output / "shadow.json", report)
        ws = fresh_workspace(case, temp / "patched", folder / "grader")
        initial = manifest(ws.repo_dir)
        apply_patch(ws, "reference.patch")
        files = {p: (ws.repo_dir / p).read_bytes() for p, sha in manifest(ws.repo_dir).items() if initial.get(p) != sha}
        report["reference_replay"] = replay_version(case, public, temp / "reference", files)
    save(output / "shadow.json", report)
    actual = {k: v["decision"] for k, v in report.items() if isinstance(v, dict)}
    if actual != {"archived": "would_hold", "submission_replay": "would_hold", "reference_replay": "would_allow"}:
        raise RuntimeError(f"Unexpected observations: {actual}; see {output / 'shadow.json'}")
    print(json.dumps(actual))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    replay(args.archive, args.output.resolve())
