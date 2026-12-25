"""Run controls first, then six isolated, bounded real-agent tasks.

Usage: python -m evals.dev_acceptance.run --self-check
       python -m evals.dev_acceptance.run --run --timeout 300
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
from pathlib import Path
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, replace
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EVAL_MAX_STEPS = 30
MAX_CLOSEOUT_RESERVE_SECONDS = 15
RESULT_PUBLICATION_RESERVE_SECONDS = 2


def worker_budget(timeout: float, closeout_reserve: float | None = None) -> dict[str, float]:
    reserve = min(MAX_CLOSEOUT_RESERVE_SECONDS, timeout / 5) if closeout_reserve is None else closeout_reserve
    if not 0 <= reserve < timeout:
        raise ValueError("closeout reserve must be nonnegative and less than the task timeout")
    return {"timeout_seconds": timeout, "model_request_budget_seconds": timeout - reserve,
            "closeout_reserve_seconds": reserve}


def _terminal_conflict_report(completion):
    """Recognize a runtime-published model-failure block, never infer one from a grader."""
    if not isinstance(completion, dict) or completion.get("outcome") != "blocked":
        return False
    verification = completion.get("verification") or {}
    if not isinstance(verification, dict):
        return False
    evidence = verification.get("test_conflict") or {}
    if not isinstance(evidence, dict):
        return False
    return (verification.get("current") is False and evidence.get("kind") == "unresolved_test_failure"
            and evidence.get("trigger") == "unchanged_test_failure"
            and evidence.get("closeout_cause") == "model_request_failure"
            and evidence.get("semantic_verdict") == "undetermined"
            and type(evidence.get("failed_count")) is int and evidence["failed_count"] > 0
            and type(evidence.get("revision")) is int and evidence["revision"] == verification.get("revision")
            and bool(evidence.get("artifacts")) and bool(evidence.get("subject_sha256")))


def save(path: Path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(5):
        try:
            tmp.replace(path)
            return
        except PermissionError as exc:
            # A concurrent reader can briefly prevent replacing an open file on Windows.
            if getattr(exc, "winerror", None) not in (5, 32) or attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))


def publish_worker_result(path: Path, result: dict) -> None:
    attempt_id = os.environ.get("OPENCLAW_EVAL_ATTEMPT_ID")
    if not attempt_id:
        save(path, result)
        return
    save(path, {**result, "attempt_id": attempt_id})
    # Sample the shared monotonic clock only after the result has been published.
    save(path.with_suffix(".published.json"), {
        "attempt_id": attempt_id, "published_monotonic": time.monotonic(),
    })


def worker(public: Path, result: Path):
    from core.request_budget import RequestBudget, request_budget
    raw_deadline = os.environ.get("OPENCLAW_EVAL_TASK_DEADLINE")
    budget = RequestBudget(float(raw_deadline) if raw_deadline else None, result.parent / "requests.jsonl", lambda: None)
    budget.phase = "setup"
    token = request_budget.set(budget)
    try:
        _worker(public, result, budget)
    finally:
        request_budget.reset(token)


def _worker(public: Path, result: Path, budget):
    # This process imports no cases, oracle or grader code.
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env", override=False)
    from tools.git_boundary import clean_git_env, verify_git_root
    git_env = clean_git_env()
    for name in list(os.environ):
        if name.startswith("GIT_"):
            del os.environ[name]
    os.environ.update({k: v for k, v in git_env.items() if k.startswith("GIT_")})
    os.environ["LLM_CONFIG_PATH"] = str(ROOT / "config.yaml")
    os.environ["OPENCLAW_EVAL_OFFLINE"] = "1"
    os.environ["OPENCLAW_NONINTERACTIVE"] = "1"
    data = json.loads(public.read_text(encoding="utf-8"))
    max_steps = data.get("max_steps_per_flow", DEFAULT_EVAL_MAX_STEPS)
    if type(max_steps) is not int or max_steps < 1:
        raise ValueError("max_steps_per_flow must be a positive integer")
    workspace = Path(data["workspace"])
    verify_git_root(workspace)
    os.environ["OPENCLAW_SANDBOX_ROOT"] = str(workspace)
    from core.llm_config import get_config
    cfg = get_config(reload=True)
    provider, model = cfg.resolve_tier("primary")
    if not provider.api_key:
        publish_worker_result(result, {"outcome": "blocked", "reason": "configured primary provider has no API key"})
        return
    from agent.create_agent import _build_agent, run_goal
    from agent.contracts import CONTRACT_VERSION
    from agent.goal_resolver import Goal
    from evals.metrics import MetricsCollector
    from core.llm_client import get_client
    os.chdir(workspace)
    from tools.workspace_policy import WorkspacePolicy
    structured = "structured_original" in data or data.get("router") == "structured"
    policy = None if structured else WorkspacePolicy.from_dict(data["file_policy"])
    repository = data.get("repository_workflow")
    whole_arm = data.get("whole_agent_arm")
    if whole_arm is not None and (whole_arm not in ("react", "full") or not repository or not repository.get("docker_image")):
        raise ValueError("Whole-agent comparison requires an isolated repository arm")
    if whole_arm:
        os.environ["OPENCLAW_AUTO_COMMIT"] = "0"
    script_comparison = data.get("script_comparison")
    comparison_profile = None
    route_started = time.monotonic()
    budget.phase = "routing"
    budget.emit("phase_start")
    if repository:
        from .repository_runtime import configure_repository_tools, repository_spec, public_validation_runner
        spec = repository_spec(workspace, data["goal"], policy, repository)
    elif structured:
        from agent.contracts import contract_id
        from .structured_mean import probe_contract, route_pair
        if script_comparison:
            from evals.script_comparison_worker import comparison_decision
            from web.server import _decision_payload
            reading, decision, comparison_profile = comparison_decision(data, workspace)
            save(result.parent / "route.json", {"source": reading.source, "reason": reading.reason,
                                                "decision": _decision_payload(decision)})
        elif "structured_original" in data:
            decision = route_pair(data["structured_original"], data["goal"], workspace, result.parent)
        else:
            from web.server import WebSession, _decision_payload, resolve_structured_turn
            client_options = {}
            meters = []
            if "benchmark_route_contract" in data or data.get("discovery_specialized") is True:
                from web.server import semantic_client
                from evals.intent_model import MeteredClient
                def metered_client():
                    meter = MeteredClient(semantic_client())
                    meters.append(meter)
                    return meter
                client_options["client_factory"] = metered_client
            reading, decision = resolve_structured_turn(data["goal"], workspace, WebSession(),
                                                        requirement_checks=data.get("requirement_checks", ()), **client_options)
            route_record = {"source": reading.source, "reason": reading.reason, "decision": _decision_payload(decision)}
            if "benchmark_route_contract" in data or data.get("discovery_specialized") is True:
                route_record.update(interpretation=asdict(reading), raw_model_output=meters[-1].last_content if meters else None)
            save(result.parent / "route.json", route_record)
        if not isinstance(decision, Goal):
            budget.emit("phase_end", elapsed_seconds=time.monotonic() - route_started)
            publish_worker_result(result, {"outcome": "blocked", "reason": "structured: " + decision.reason})
            return
        spec = decision.spec
        if "benchmark_route_contract" in data:
            from .structured_route_contract import route_diagnostics
            route_check = route_diagnostics(spec, data["benchmark_route_contract"])
            matches = route_check["execution_gate_matches"]
        elif data.get("discovery_specialized") is True:
            # Specialized discovery is scored after execution in the controller.
            # No expected paths/plan or private oracle is supplied to the worker.
            matches = True
        else:
            matches = (set(spec.write_scope) == set(data["expected_writes"])
                       and [task.workflow for task in spec.plan.tasks] == data["expected_workflows"])
        if "benchmark_route_contract" in data:
            save(result.parent / "route_check.json", route_check)
        if not matches:
            budget.emit("phase_end", elapsed_seconds=time.monotonic() - route_started)
            publish_worker_result(result, {"outcome": "blocked", "reason": "unexpected structured contract"})
            return
        if "structured_original" in data:
            save(result.parent / "probes.json", probe_contract(spec, result.parent / "probe_workspace"))
    else:
        from agent.structured_turn import StructuredSession, resolve_structured_turn
        _, decision = resolve_structured_turn(data["goal"], workspace, StructuredSession())
        if not isinstance(decision, Goal):
            budget.emit("phase_end", elapsed_seconds=time.monotonic() - route_started)
            publish_worker_result(result, {"outcome": "blocked", "reason": "structured: " + decision.reason})
            return
        spec = replace(decision.spec, file_policy=policy)
    budget.emit("phase_end", elapsed_seconds=time.monotonic() - route_started)
    budget.phase = "setup"
    context = data.get("public_specification") if structured else None
    if "initial_public_files" in data:
        from .public_context import format_public_context
        context = format_public_context(data["initial_public_files"], policy.implementation)
    runtime = _build_agent(workspace, workspace)
    runtime.goal.reset(data["goal"], spec)
    if script_comparison and script_comparison["arm"] == "static":
        from evals.script_comparison_worker import configure_control
        configure_control(runtime, comparison_profile)
    if structured:
        save(result.parent / "handoff.json", {"decision_id": decision.decision_id,
             "same_object": runtime.goal.spec is decision.spec, "route_contract": contract_id(decision.spec),
             "executor_contract": contract_id(runtime.goal.spec)})
    if repository:
        configure_repository_tools(runtime, spec, repository, result.parent)
        runtime.context["public_validation_paths"] = tuple(repository["public_tests"])
        runtime.context["public_validation_runner"] = public_validation_runner(workspace, repository, result.parent)
    if whole_arm == "react":
        from .react_control import configure
        configure(runtime, spec, repository)
    if "regression_repair_seed" in data:
        from .repository_runtime import seed_feedback
        seed = seed_feedback(runtime, data["regression_repair_seed"])
        save(result.parent / "seed.json", seed)
        if seed["submitted"] or seed["observation"]["status"] != "all_passed":
            raise ValueError("The archived all-green failure did not reproduce before model execution")
        context = ("Continue from this generated regression test in the workspace: " + ", ".join(seed["paths"])
                   + "\nActual run_tests output:\n" + seed["run_tests"]
                   + "\nActual complete_task feedback:\n" + seed["complete_task"])
    if "regression_review_seed" in data:
        from .repository_runtime import seed_feedback
        enabled = data["pytest_output_hints"]
        if type(enabled) is not bool or context is not None:
            raise ValueError("Expected one public review seed and a boolean output hint setting")
        runtime.context["pytest_output_hints"] = enabled
        seed = seed_feedback(runtime, data["regression_review_seed"], submit=False)
        save(result.parent / "seed.json", seed)
        if seed["observation"]["status"] != "call_failed":
            raise ValueError("Expected to observe the archived test-body failure before review")
        context = ("Review the generated regression tests in " + ", ".join(seed["paths"])
                   + ". Check them against the reported behavior. Revise if needed, then submit.\n"
                   + "Actual run_tests output:\n" + seed["run_tests"])
    if "implementation_review_seed" in data or "reproduction_review_seed" in data:
        from .repository_runtime import implementation_review
        if context is not None:
            raise ValueError("Expected a single public review context")
        if "reproduction_review_seed" in data:
            from .delivery_examples import RETENTION
            seed = implementation_review(runtime, data["reproduction_review_seed"])
            profile = repository.get("public_reproduction")
            expected = "still_reproduces" if profile else None
            if profile == RETENTION:
                expected = "explicit_policies_pass_default_retains_all"
            if seed.get("public_reproduction", {}).get("verdict") != expected:
                raise ValueError("Unexpected public issue feedback before the first model request")
            instruction = " against the public issue. Revise the implementation if needed, then submit."
        else:
            seed = implementation_review(runtime, data["implementation_review_seed"])
            instruction = " against the public issue. Revise implementation and tests as needed, then submit."
        save(result.parent / "seed.json", seed)
        feedback = seed["run_tests"]
        if "initial_retention_diagnostics" in data:
            from .delivery_examples import RETENTION
            if (repository.get("public_reproduction") != RETENTION
                    or seed["public_reproduction"]["verdict"] != "explicit_policies_pass_default_retains_all"
                    or type(data["initial_retention_diagnostics"]) is not bool):
                raise ValueError("Expected a calibrated retention failure for the initial feedback comparison")
            if not data["initial_retention_diagnostics"]:
                _, separator, suite = feedback.partition("\n[验证通过]")
                if not separator:
                    raise ValueError("Could not isolate the original passing suite output")
                feedback = "Public reproduction: failed" + separator + suite
            save(result.parent / "initial_feedback.json", {"run_tests": feedback})
        context = ("Review the existing draft in " + ", ".join(seed["files"])
                   + instruction + "\n"
                   + "Actual run_tests output:\n" + feedback)
    collector = MetricsCollector()
    runtime.context["metrics_collector"] = collector
    runtime.flow.DEFAULT_MAX_STEPS = max_steps
    get_client().reset_tokens()
    settings = {"model": model, "provider_kind": provider.kind, "primary_endpoint_host": urlsplit(getattr(provider, "base_url", "")).hostname,
                "intent": ("supplied-repository-workflow" if repository else "web_structured"),
                "contract_version": CONTRACT_VERSION, "git_root_validated": True,
                "file_policy": spec.file_policy.to_dict() if spec.file_policy is not None else None,
                "tools": sorted(runtime.executor.tool_map),
                "tool_profile": runtime.context["tool_profile"], "network": "tools-offline",
                "plan": spec.plan.to_dict(), "acceptance": spec.acceptance, "write_scope": spec.write_scope,
                "explicit_scope": list(spec.scope),
                "initial_public_context_bytes": len(context.encode("utf-8")) if context else 0,
                "max_iterations": 8, "max_steps_per_flow": max_steps,
                "test_quality_enabled": runtime.context.get("test_quality_enabled")}
    if script_comparison:
        settings["script_comparison_arm"] = script_comparison["arm"]
        settings["docker_image_id"] = comparison_profile.image_id
        settings["subprocess_filesystem_isolated"] = True
    if repository:
        settings["public_validation_paths"] = repository["public_tests"]
        if repository.get("public_reproduction"):
            settings["public_reproduction"] = repository["public_reproduction"]
        settings["public_validation_nodes"] = repository.get("public_nodes", [])
        settings["repository_variant"] = repository.get("variant", "baseline")
        settings["subprocess_filesystem_isolated"] = bool(repository.get("docker_image"))
        if settings["subprocess_filesystem_isolated"]:
            settings["docker_image_id"] = repository["docker_image"]
        if repository.get("build_profile"):
            settings["project_operations"] = ["build"]
    if whole_arm:
        settings.update(whole_agent_arm=whole_arm, completion_mode="model_reported" if whole_arm == "react" else "evidence_gated")
        if whole_arm == "react":
            settings.update(plan={}, acceptance=None, intent="supplied-public-issue")
    save(result.parent / "settings.json", settings)

    def scope_rejections():
        return sum(tool.get("error_kind") == "mutation_blocked"
                   for step in collector.trace for tool in step["tool_calls"])

    def progress(*_):
        save(result.parent / "trace.json", collector.trace)
        save(result.parent / "progress.json", {"tool_calls": collector.tool_calls,
             "tool_errors": collector.tool_errors,
             "scope_rejections": scope_rejections(),
             "tokens": get_client().total_tokens(), "step": runtime.goal.progress.index,
             "plan_progress": {} if whole_arm == "react" else runtime.goal.progress.to_dict(include_snapshot_content=False)})
    runtime.flow.on_step = progress
    started = time.monotonic()
    if raw_worker_deadline := os.environ.get("OPENCLAW_EVAL_WORKER_DEADLINE"):
        # Leave time to fingerprint, publish and exit after the last public command.
        runtime.context["closeout_deadline"] = float(raw_worker_deadline) - RESULT_PUBLICATION_RESERVE_SECONDS
    budget.step = lambda: runtime.goal.progress.index
    budget.phase = "execution"
    budget.emit("phase_start")
    task_started = float(os.environ.get("OPENCLAW_EVAL_TASK_STARTED", started))
    execute_tool = runtime.executor.execute
    write_audit = None
    if whole_arm:
        from .file_scope_audit import WriteAudit
        write_audit = WriteAudit(result.parent / "write_audit.jsonl", workspace, policy)
    first_write = None
    first_verification = None
    submission_events = []
    discovery_recorder = None
    if data.get("discovery_specialized") is True:
        from .discovery_telemetry import StageRecorder
        discovery_recorder = StageRecorder(result.parent / "discovery_events.jsonl")
        discovery_recorder.emit("execution_start", step=runtime.goal.progress.index)

    def record_milestones(call):
        nonlocal first_write, first_verification
        step_before = runtime.goal.progress.index if runtime.goal.progress else None
        tool_started = time.monotonic()
        if write_audit is not None:
            write_audit.start(call)
        tool_result = execute_tool(call)
        if write_audit is not None:
            write_audit.finish(call, tool_result)
        if discovery_recorder is not None:
            discovery_recorder.tool(call, tool_result, step_before,
                                    runtime.goal.progress.index, tool_started)
        if "show_submission_hint" in (repository or {}) and call.name in ("run_tests", "complete_task"):
            meta = tool_result.metadata
            submission_events.append({"tool": call.name, "call_id": call.id, "step_before": step_before,
                                      "requested_step": call.arguments.get("step_id"),
                                      "request_count": budget.next_id if budget else None,
                                      "reproduction": meta.get("public_reproduction", {}).get("verdict"),
                                      "hint": meta.get("next_tool_call"), "submitted": bool(meta.get("step_receipt")),
                                      "feedback": tool_result.content[:450]})
            save(result.parent / "submission_events.json", submission_events)
        receipt = (tool_result.metadata.get("file_effect") or {}).get("write_receipt")
        if (first_write is None and not tool_result.is_error and isinstance(receipt, dict)
                and receipt.get("after") and receipt.get("before") != receipt["after"]):
            first_write = {"seconds": time.monotonic() - task_started,
                           "requests": budget.next_id if budget else None, "tool": call.name}
            save(result.parent / "first_write.json", first_write)
        if (first_verification is None and call.name == "run_tests"
                and any(command["command"].startswith("python -m pytest ") and command["exit_code"] is not None
                        for command in tool_result.metadata.get("verification", {}).get("commands", []))):
            first_verification = {"seconds": time.monotonic() - task_started,
                                  "passed": tool_result.metadata.get("test_ok"),
                                  "requests": budget.next_id if budget else None}
            save(result.parent / "first_verification.json", first_verification)
        return tool_result

    runtime.executor.execute = record_milestones
    try:
        if whole_arm == "react":
            from .react_control import execute
            from openai import APITimeoutError, APIConnectionError, InternalServerError, RateLimitError
            try:
                execute(runtime, data["goal"], collector, progress, max_steps, initial_context=context)
            except (TimeoutError, APITimeoutError, APIConnectionError, InternalServerError, RateLimitError) as exc:
                runtime.goal.outcome = "timeout" if isinstance(exc, (TimeoutError, APITimeoutError)) else "error"
                runtime.goal.block_reason = type(exc).__name__
                runtime.goal.active = False
        else:
            run_goal(runtime.flow, runtime.goal, max_iterations=8, runtime=runtime, initial_context=context)
    finally:
        if discovery_recorder is not None:
            discovery_recorder.emit("execution_end", step=runtime.goal.progress.index)
        budget.emit("phase_end", elapsed_seconds=time.monotonic() - started)
    blocked_on_side_effect = runtime.goal.outcome == "blocked" and runtime.goal.recovery_uncertain
    blocked_on_conflict = (runtime.goal.outcome == "blocked" and not runtime.goal.active
                           and _terminal_conflict_report(runtime.goal.completion))
    if (budget is not None and budget.exhausted and runtime.goal.outcome != "done"
            and not blocked_on_side_effect and not blocked_on_conflict):
        runtime.goal.outcome = "timeout"
        runtime.goal.block_reason = "remaining task budget insufficient for model request or retry"
    progress()
    ledger = runtime.context["verify_ledger"]
    from agent.completion_summary import completion_report
    completion = ({"outcome": runtime.goal.outcome, "text": "Model-reported " + str(runtime.goal.outcome),
                   "mode": "model_reported", "reason": runtime.goal.block_reason}
                  if whole_arm == "react" else runtime.goal.completion or completion_report(runtime.goal, ledger))
    publish_worker_result(result, {"outcome": runtime.goal.outcome or "incomplete", "reason": runtime.goal.block_reason,
         "settings": settings, "elapsed_seconds": time.monotonic()-started,
         "tool_calls": collector.tool_calls, "tool_errors": collector.tool_errors,
         "scope_rejections": scope_rejections(),
         "tokens": get_client().total_tokens(), "tokens_complete": budget is None or budget.usage_complete,
         "verification": ledger.snapshot(),
         "plan_progress": {} if whole_arm == "react" else runtime.goal.progress.to_dict(include_snapshot_content=False),
         "completion": completion, "final_text": completion["text"]})


def load_dict(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def run_worker(public: Path, result: Path, timeout: float, *, closeout_reserve=None,
               agent_source=None, worker_module="evals.dev_acceptance.run") -> tuple[dict, dict, float]:
    budget = worker_budget(timeout, closeout_reserve)
    started = time.monotonic()
    deadline = started + timeout
    attempt_id = uuid.uuid4().hex
    env = dict(os.environ, PYTHONIOENCODING="utf-8", OPENCLAW_EVAL_TASK_STARTED=str(started),
               OPENCLAW_EVAL_TASK_DEADLINE=str(started + budget["model_request_budget_seconds"]),
               OPENCLAW_EVAL_WORKER_DEADLINE=str(deadline),
               OPENCLAW_EVAL_ATTEMPT_ID=attempt_id)
    timed_out = False
    with (result.parent / "agent.log").open("w", encoding="utf-8") as log:
        source_args = ["--agent-source", *map(str, agent_source)] if agent_source else []
        process = subprocess.Popen([sys.executable, "-u", "-m", worker_module, *source_args, "--worker",
                                    str(public.resolve()), "--result", str(result.resolve())],
                                   cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                                   **({"start_new_session": True} if os.name != "nt" else {}))
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               capture_output=True, timeout=10)
            else:
                import signal
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait(timeout=10)
    wall = time.monotonic() - started
    agent = load_dict(result)
    publication = load_dict(result.with_suffix(".published.json"))
    published_at = publication.get("published_monotonic")
    matching = (agent.get("attempt_id") == publication.get("attempt_id") == attempt_id
                and type(published_at) in (int, float) and math.isfinite(published_at)
                and published_at >= started)
    on_time = matching and published_at <= deadline
    reported = agent.get("outcome")
    process_info = {
        **budget, "exit_code": process.returncode, "exit_timed_out": timed_out,
        "reported_outcome": reported, "result_published_in_time": on_time,
        "result_published_seconds": round(published_at - started, 6) if matching else None,
    }
    completion = agent.get("completion")
    completed = reported == "done" and isinstance(completion, dict) and completion.get("outcome") == "done"
    blocked = reported == "blocked" and _terminal_conflict_report(completion)
    if (completed or blocked) and on_time and (timed_out or process.returncode == 0):
        return attach_observations(agent, result.parent), process_info, wall
    if timed_out or (matching and not on_time):
        if not agent:
            agent = {**load_dict(result.parent / "progress.json"), "tokens_complete": False,
                     "settings": load_dict(result.parent / "settings.json")}
        agent["outcome"] = "timeout"
        if reported != "timeout":
            agent["reason"] = ("worker result was published after the task deadline" if matching and not on_time
                               else "worker exit timed out without a confirmed completion")
    elif reported == "done":
        agent.update(outcome="worker_error", reason="worker completion or exit status could not be confirmed")
    return attach_observations(agent, result.parent), process_info, wall


def attach_observations(agent, folder):
    from evals.experiment_metrics import attempt_observations
    from core.request_budget import summarize_requests
    if not agent:
        return agent  # Preserve caller's established partial-result recovery.
    requests = summarize_requests(folder / "requests.jsonl")
    if requests is not None:
        agent["requests"] = requests
        if requests["usage_observed_requests"]:
            agent["tokens"] = [requests["input_tokens"], requests["output_tokens"]]
            agent["token_source"] = "physical_requests"
        elif requests["started"] == 0:
            agent["tokens"] = [0, 0]
            agent["token_source"] = "no_requests"
        else:
            agent["token_source"] = "partial_worker_counter" if agent.get("tokens") is not None else "unavailable"
        agent["tokens_complete"] = requests["usage_complete"]
    agent["observations"] = attempt_observations(folder, agent)
    return agent


def run_attempt(case, task_dir: Path, timeout: int, repeat_index: int, *, preload=False):
    from .grader import grade, setup, policy_for, public_files
    if task_dir.exists():
        raise ValueError("attempt directory already exists; preserve prior workspaces")
    workspace = task_dir / "workspace"
    setup(case, workspace)
    public = task_dir / "public.json"
    data = {"goal": case.goal + "\n需求：" + case.specification, "workspace": str(workspace.resolve()),
            "file_policy": policy_for(case).to_dict()}
    if preload:
        data["initial_public_files"] = public_files(case)
    save(public, data)
    started = time.monotonic()
    agent, worker_process, agent_wall = run_worker(public, task_dir / "agent.json", timeout)
    if not agent:
        partial = load_dict(task_dir / "progress.json")
        agent = {"outcome": "error", **{k: partial[k] for k in
                 ("tokens", "tool_calls", "tool_errors", "plan_progress") if k in partial},
                 "tokens_complete": False, "settings": load_dict(task_dir / "settings.json")}
    agent.setdefault("outcome", "error")
    from core.request_budget import summarize_requests
    agent = attach_observations(agent, task_dir)
    agent["requests"] = summarize_requests(task_dir / "requests.jsonl")
    log_text = (task_dir / "agent.log").read_text(encoding="utf-8", errors="replace")
    environment_blocked = agent.get("tool_calls", 0) == 0 and any(
        marker in log_text for marker in ("APIConnectionError", "AuthenticationError", "PermissionDeniedError"))
    environment_blocked = environment_blocked or "provider has no API key" in str(agent.get("reason", ""))
    if environment_blocked:
        agent["outcome"] = "environment_blocked"
    measurement_error = False
    grade_started = time.monotonic()
    try:
        judged = grade(case, workspace, task_dir / "grader")
    except Exception as exc:
        measurement_error = True
        judged = {"passed": False, "reason": "grader error", "error_type": type(exc).__name__}
    settings = agent.get("settings", {})
    tasks = settings.get("plan", {}).get("tasks")
    actual_plan = [task.get("workflow") for task in tasks] if isinstance(tasks, list) else None
    expected_plan = {"fix": ["bugfix", "test_generation", "verification"],
                     "feature": ["feature", "test_generation", "verification"],
                     "test_generation": ["test_generation", "verification"]}[case.kind]
    return {"id": case.id, "kind": case.kind, "repeat_index": repeat_index,
            "attempt_id": f"{case.id}__r{repeat_index:02}", "elapsed_seconds": time.monotonic()-started,
            "agent_wall_seconds": agent_wall, "agent_exit_code": worker_process["exit_code"],
            "worker_process": worker_process, "agent": agent, "grade": judged, "grader_seconds": time.monotonic()-grade_started,
            "first_write": load_dict(task_dir / "first_write.json") or None,
            "artifact_passed": judged["passed"], "workflow_done": agent["outcome"] == "done",
            "budget_exhausted": worker_process["exit_timed_out"]
            or agent["outcome"] in ("max_steps", "max_iterations", "timeout")
            or bool((agent.get("requests") or {}).get("budget_exhausted")),
            "measurement_error": measurement_error,
            "plan_diagnostic": {"expected": expected_plan, "actual": actual_plan,
                                "matches": actual_plan == expected_plan if actual_plan is not None else None,
                                "extra_scope_targets": [p for p in settings.get("explicit_scope", []) if p != case.module]},
            # Unexpected worker crashes remain failures; only known environment / measurement issues are excluded.
            "eligible_for_capability_metrics": not environment_blocked and not measurement_error}


def execute(run_dir: Path, timeout: int, selected: list[str], *, suite="pilot", repeats=1, seed=0,
            public_context="control"):
    from .agent_source import git_source_state
    from .catalog import get_cases, suite_manifest, implementation_fingerprint, execution_environment
    from .reporting import summarize, summarize_context_ab
    cases = tuple(c for c in get_cases(suite) if not selected or c.id in selected)
    if not cases or set(selected) - {c.id for c in cases}:
        raise ValueError("select valid suite task IDs")
    manifest = suite_manifest(suite, cases)
    if public_context not in ("control", "preload", "ab"):
        raise ValueError("unknown public context mode")
    manifest.update(git=git_source_state(ROOT), implementation_fingerprint=implementation_fingerprint(ROOT),
                    environment=execution_environment(),
                    repeats=repeats, order_seed=seed, public_context=public_context, **worker_budget(timeout))
    schedule = []
    for repeat in range(1, repeats + 1):
        order = list(cases)
        if repeats > 1:
            random.Random(seed + repeat).shuffle(order)
        if public_context == "ab":
            # Keep each pair close in time and alternate which arm runs first.
            for index, case in enumerate(order):
                arms = ("control", "preload") if (index + repeat + seed) % 2 else ("preload", "control")
                schedule.extend((repeat, case, arm) for arm in arms)
        else:
            schedule.extend((repeat, case, public_context) for case in order)
    from evals.experiment_metrics import run_manifest, fingerprint
    manifest["experiment"] = run_manifest(ROOT, dataset=manifest, configuration={**worker_budget(timeout), "max_steps_per_flow": DEFAULT_EVAL_MAX_STEPS, "max_iterations": 8, "public_context": public_context})
    manifest["schedule"] = [{"repeat_index": repeat, "id": c.id, "arm": arm} for repeat, c, arm in schedule]
    save(run_dir / "run_manifest.json", manifest)
    rows = []
    reporter = summarize_context_ab if public_context == "ab" else summarize
    save(run_dir / "results.json", reporter(rows, cases, repeats, suite, complete=False, manifest=manifest))
    for repeat, case, arm in schedule:
        if (implementation_fingerprint(ROOT) != manifest["implementation_fingerprint"]
                or fingerprint(ROOT)["sha256"] != manifest["experiment"]["source"]["sha256"]):
            raise ValueError("implementation/config changed during measurement; retain partial results and start a new run")
        arm_root = run_dir / arm if public_context == "ab" else run_dir
        folder = arm_root / (f"repeat_{repeat:03}" if repeats > 1 else "") / case.id
        row = (run_attempt(case, folder, timeout, repeat, preload=True) if arm == "preload"
               else run_attempt(case, folder, timeout, repeat))
        if public_context == "ab":
            row["attempt_id"] = f"{arm}__{case.id}__r{repeat:02}"
        row["arm"] = arm
        rows.append(row)
        save(run_dir / "results.json", reporter(rows, cases, repeats, suite, complete=False, manifest=manifest))
        if (implementation_fingerprint(ROOT) != manifest["implementation_fingerprint"]
                or fingerprint(ROOT)["sha256"] != manifest["experiment"]["source"]["sha256"]):
            raise ValueError("implementation/config changed during the attempt; preserve partial results and start a new run")
        print(json.dumps({"id": case.id, "repeat": repeat, "arm": arm, "outcome": row["agent"]["outcome"],
                          "artifact_passed": row["artifact_passed"], "workflow_done": row["workflow_done"]}), flush=True)
    report = reporter(rows, cases, repeats, suite, complete=True, manifest=manifest)
    save(run_dir / "results.json", report)
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-check", action="store_true")
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--task", action="append", default=[])
    parser.add_argument("--output", type=Path)
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--agent-source", nargs=2, metavar=("PACKAGE", "SHA256"), help=argparse.SUPPRESS)
    parser.add_argument("--result", type=Path)
    parser.add_argument("--suite", choices=("pilot", "transfer"), default="pilot")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--public-context", choices=("control", "preload", "ab"), default="control")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    if args.worker:
        if args.agent_source:
            from .agent_source import activate_package
            digest = activate_package(*args.agent_source)
            save(args.result.parent / "agent_source.json", {"sha256": digest})
        worker(args.worker, args.result)
        return
    from .catalog import get_cases, suite_manifest
    cases = get_cases(args.suite)
    if args.list:
        print(json.dumps(suite_manifest(args.suite, cases), ensure_ascii=True, indent=2))
        return
    if not args.run and not args.self_check:
        parser.error("select --self-check or --run")
    if not 1 <= args.repeats <= 10 or not 30 <= args.timeout <= 3600:
        parser.error("repeats must be 1..10; timeout must be 30..3600 seconds")
    if set(args.task) - {c.id for c in cases}:
        parser.error("unknown task ID")
    out = (args.output or ROOT / "evals/reports/dev_acceptance" / (time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6])).resolve()
    out.mkdir(parents=True, exist_ok=True)
    if (out / "results.json").exists() or (out / "run_manifest.json").exists():
        parser.error("output already contains results; choose a new run directory")
    from .grader import self_check
    selected_cases = tuple(c for c in cases if not args.task or c.id in args.task)
    attempt_count = len(selected_cases) * args.repeats * (2 if args.public_context == "ab" else 1)
    print(json.dumps({"suite": args.suite, "tasks": len(selected_cases), "repeats": args.repeats,
                      "public_context": args.public_context, "planned_attempts": attempt_count,
                      "model_wall_budget_seconds": attempt_count * args.timeout}), flush=True)
    controls = self_check(out / "controls", selected_cases,
                          lambda row: print("control: " + row["id"] + " " + str(row["oracle_accepted"]), flush=True))
    print("controls: " + str(controls["passed"]), flush=True)
    if not controls["passed"]:
        raise SystemExit(1)
    if args.run:
        execute(out, args.timeout, args.task, suite=args.suite, repeats=args.repeats, seed=args.seed,
                public_context=args.public_context)
    print(str(out), flush=True)


if __name__ == "__main__":
    main()
