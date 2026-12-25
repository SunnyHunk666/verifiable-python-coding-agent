"""Run the pinned mini-SWE-agent loop on one isolated repository task."""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess
import sys
import time

from .run import ROOT, publish_worker_result, save


VERSION = "2.4.6"
SETUP = ROOT / "evals/reports/mini_swe_setup01"
PILOT_CASES = (
    "mwaskom__seaborn-2853",
    "pallets__flask-4169",
    "psf__requests-5087",
    "pydata__xarray-6889",
    "pytest-dev__pytest-10624",
    "sphinx-doc__sphinx-10323",
)
QUALIFIED_COHORT = ROOT / "evals/reports/whole_agent_repository_first02/manifest.json"
EXCLUDED_CASES = {"pylint-dev__pylint-5743": "Prior policy exclusion in the whole-agent experiment"}


def load_mini():
    deps = SETUP / "deps"
    if not (deps / "minisweagent/__init__.py").is_file():
        raise RuntimeError(f"Install mini-swe-agent=={VERSION} into {deps}")
    sys.path.append(str(deps))
    os.environ["MSWEA_GLOBAL_CONFIG_DIR"] = str(SETUP / "config")
    os.environ["MSWEA_SILENT_STARTUP"] = "1"
    import minisweagent
    if (minisweagent.__version__ != VERSION
            or not Path(minisweagent.__file__).resolve().is_relative_to(deps.resolve())):
        raise RuntimeError("Expected the pinned, isolated mini-SWE-agent installation")
    return minisweagent


class SharedResponsesModel:
    """Keep mini's tool protocol and use the same inference transport as both internal arms."""

    def __init__(self, config, model, call):
        self.config = config
        self.model = model
        self.call = call

    def format_message(self, **kwargs):
        return kwargs

    def get_template_vars(self):
        return {}

    def serialize(self):
        return {"info": {"shared_responses_model": self.model}}

    @staticmethod
    def history(messages):
        rows = []
        for m in messages:
            if m.get("type") == "function_call_output":
                rows.append({"role": "tool", "tool_call_id": m["call_id"], "content": m["output"]})
            else:
                content = m.get("content") or ""
                if isinstance(content, list):
                    content = "\n".join(x["text"] for x in content if x.get("type") == "input_text")
                rows.append({"role": m["role"], "content": content,
                             **({"responses_output": m["responses_output"]} if "responses_output" in m else {})})
        return rows

    def query(self, messages):
        from minisweagent.exceptions import FormatError
        from minisweagent.models.utils.actions_toolcall_response import (
            BASH_TOOL_RESPONSE_API, parse_toolcall_actions_response,
        )

        function = {k: v for k, v in BASH_TOOL_RESPONSE_API.items() if k != "type"}
        response = self.call(messages=self.history(messages), tools=[{"type": "function", "function": function}],
                             tier="primary")
        output = response.get("responses_output", [])
        actions = parse_toolcall_actions_response(output, format_error_template=self.config["format_error_template"],
                                                  template_kwargs={"finish_reason": "completed"})
        if any(not isinstance(a["command"], str) or not a["command"].strip() or not a["tool_call_id"] for a in actions):
            raise FormatError(self.format_message(role="user", content="Call bash with a nonempty command string."))
        return {"role": "assistant", "content": response.get("content", ""), "responses_output": output,
                "extra": {"actions": actions, "usage": response.get("usage", {})}}

    def format_observation_messages(self, message, outputs, template_vars=None):
        from minisweagent.models.utils.actions_toolcall_response import format_toolcall_observation_messages

        return format_toolcall_observation_messages(actions=message["extra"]["actions"], outputs=outputs,
                                                    observation_template=self.config["observation_template"],
                                                    template_vars=template_vars)


def public_input(path, output):
    from tools.workspace_policy import WorkspacePolicy

    raw = json.loads(path.read_text(encoding="utf-8"))
    repo = raw["repository_workflow"]
    root = Path(raw["workspace"]).resolve(strict=True)
    catalog = json.loads(QUALIFIED_COHORT.read_text(encoding="utf-8"))["repository_catalog"]
    case = next((row for row in catalog if row["id"] == repo["instance_id"]), None)
    if (raw.get("whole_agent_arm") != "mini" or case is None or repo["instance_id"] in EXCLUDED_CASES
            or case["kind"] != repo["kind"] or case["qualification"]["image_id"] != repo["docker_image"]
            or root != output.parent.resolve() / "agent_workspace"
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", repo["docker_image"])):
        raise ValueError("Expected an eligible frozen task and its own workspace and image")
    policy = WorkspacePolicy.from_dict(raw["file_policy"])
    package = PurePosixPath(repo["package_root"])
    if (package.is_absolute() or ".." in package.parts or "\\" in repo["package_root"]
            or policy.tests_only != (case["kind"] == "test_generation")):
        raise ValueError("Unexpected repository package or file policy")
    return raw, repo, root, package, policy


def mini_issue(definition, repo, policy):
    goal = definition["goal"]
    common = " Keep disposable files in `/tmp`. The container is offline and dependencies are preinstalled."
    if policy.tests_only:
        instructions, separator, issue = goal.partition("\n\n")
        if not separator or "Record the new files and call goal_complete." not in instructions:
            raise ValueError("Expected the historical test-generation task instructions")
        instructions = instructions.replace("Record the new files and call goal_complete.",
                                            "Submit the new tests using the Bash marker below.")
        allowed = ", ".join(f"`{p}`" for p in policy.test_roots)
        return (instructions + separator + issue + f"\n\nAdd new `test_*.py` files only in {allowed}. "
                "Preserve all existing code and tests. Run the new files with `python -m pytest -q "
                "-p no:cacheprovider <new test paths>` on this checkout and confirm a failure in a test body." + common)
    targets = repo["public_nodes"] or repo["public_tests"]
    check = shlex.join(["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", *targets])
    return (goal + f"\n\nThe public validation command here is `{check}`. "
            f"Edit only Python source within `{policy.implementation}` or add requested `test_*.py` files "
            "in the public test directories. Preserve existing tests." + common)


def docker_environment(root, image, package, deadline):
    from minisweagent.environments.docker import DockerEnvironment
    from tools.execution.docker_runtime import docker_executable, mount, require_local_docker

    endpoint = require_local_docker()
    for name in ("DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
        os.environ.pop(name, None)
    os.environ["DOCKER_HOST"] = endpoint

    class LocalDockerEnvironment(DockerEnvironment):
        def execute(self, action, cwd="", *, timeout=None):
            remaining = int(deadline - time.monotonic()) - 6
            if remaining < 4:
                raise TimeoutError("Mini command budget exhausted")
            return super().execute(action, cwd, timeout=min(90, remaining, timeout or 90))

        def cleanup(self):
            container = getattr(self, "container_id", None)
            if not container:
                return True
            self.container_id = None
            if not re.fullmatch(r"[a-f0-9]{64}", container):
                return False
            try:
                done = subprocess.run([self.config.executable, "rm", "-f", container], capture_output=True,
                                      text=True, timeout=4)
                return done.returncode == 0 or "no such container" in done.stderr.lower()
            except (OSError, subprocess.TimeoutExpired):
                return False

    lifetime = int(deadline - time.monotonic()) - 5
    if lifetime < 12:
        raise TimeoutError("Insufficient time to start mini's container")
    return LocalDockerEnvironment(
        image=image, executable=docker_executable(), cwd="/workspace", interpreter=["bash", "-c"],
        container_timeout=str(lifetime), pull_timeout=10, forward_env=[],
        run_args=["--rm", "--pull", "never", "--network", "none", "--read-only", "--cap-drop", "ALL",
                  "--security-opt", "no-new-privileges", "--pids-limit", "128", "--memory", "1g", "--cpus", "2",
                  "--tmpfs", "/tmp:rw,nodev,nosuid,size=256m,mode=1777",
                  "--mount", mount(root, "/workspace", readonly=False)],
        env={"HOME": "/tmp", "PYTHONPATH": str(PurePosixPath("/workspace") / package),
             "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
             "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "/workspace"},
    )


def build_agent(env, call, model, *, steps, timeout, trace=None):
    from minisweagent.agents.default import DefaultAgent
    import yaml

    options = yaml.safe_load((load_mini().package_dir / "config/benchmarks/swebench.yaml").read_text(encoding="utf-8"))
    settings = options["agent"]
    return DefaultAgent(
        SharedResponsesModel(options["model"], model, call), env,
        system_template=settings["system_template"],
        instance_template=("{{task}}\n\nUse the bash tool to inspect, edit and check the repository. "
                           "After completing the work, run `echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT` as its own "
                           "bash action. Your workspace changes are the submission."),
        step_limit=steps, wall_time_limit_seconds=timeout, cost_limit=0, output_path=trace,
    )


def worker(public, result):
    from dotenv import load_dotenv
    from core.llm_config import get_config
    from core.request_budget import RequestBudget, request_budget, summarize_requests

    definition, repo, root, package, policy = public_input(public, result)
    load_dotenv(ROOT / ".env", override=False)
    _, model = get_config().resolve_tier("primary")
    from core.llm import call_llm

    load_mini()
    deadline = float(os.environ["OPENCLAW_EVAL_WORKER_DEADLINE"])
    budget = RequestBudget(float(os.environ["OPENCLAW_EVAL_TASK_DEADLINE"]), result.parent / "requests.jsonl", lambda: None)
    token = request_budget.set(budget)
    issue = mini_issue(definition, repo, policy)
    env = None
    clean = False
    answer = {}
    outcome = "worker_error"
    try:
        env = docker_environment(root, repo["docker_image"], package, deadline)
        budget.phase = "execution"
        agent = build_agent(env, call_llm, model, steps=8 * definition["max_steps_per_flow"],
                            timeout=max(1, int(deadline - time.monotonic()) - 6), trace=result.parent / "mini.traj.json")
        answer = agent.run(issue)
        status = answer.get("exit_status")
        outcome = {"Submitted": "done", "LimitsExceeded": "max_steps", "TimeExceeded": "timeout"}.get(status, "incomplete")
    except TimeoutError:
        outcome = "timeout"
    except Exception as exc:
        answer = {"exit_status": type(exc).__name__}
    finally:
        if env is not None:
            clean = env.cleanup()
        request_budget.reset(token)
    stats = summarize_requests(result.parent / "requests.jsonl") or {}
    settings = {"tool_profile": "mini-swe-agent", "tools": ["bash"], "model": model, "mini_version": VERSION,
                "docker_image_id": repo["docker_image"], "subprocess_filesystem_isolated": True}
    save(result.parent / "settings.json", settings)
    publish_worker_result(result, {"outcome": outcome, "mini_exit_status": answer.get("exit_status"),
                                   "container_cleanup_confirmed": clean, "settings": settings,
                                   "tokens": [stats.get("input_tokens", 0), stats.get("output_tokens", 0)],
                                   "tokens_complete": bool(stats.get("usage_complete")),
                                   **({"completion": {"outcome": "done"}} if outcome == "done" else {})})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args()
    worker(args.worker, args.result)
