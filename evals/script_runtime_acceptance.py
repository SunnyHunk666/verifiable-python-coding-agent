"""Real Docker smoke controls for the registered Python script workflow.

No model API calls, no image pulls, no execution of fixture code on the host.
Run with a locally available Debian-based Python image (with /usr/bin/timeout).
"""
import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools.execution.docker_runtime import local_image_id, require_local_docker
from tools.execution.script_sandbox import ProjectRuntimeProfile


@dataclass(frozen=True)
class Case:
    name: str
    files: dict[str, str]
    baseline: str
    repair: tuple[str, str] | None = None
    final: str | None = None
    timeout: int = 10


CASES = (
    Case("syntax-error", {"main.py": "print(42\n"}, "script_failed", ("main.py", "print(42)\n"), "passed"),
    Case("configuration", {"main.py": "from config import port\nprint(port())\n",
                           "config.py": "def port(): return int('8000a')\n"}, "script_failed",
         ("config.py", "def port(): return int('8000')\n"), "passed"),
    Case("local-import-symbol", {"main.py": "from helper import value\nprint(value())\n",
                                "helper.py": "def other(): return 7\n"}, "script_failed",
         ("helper.py", "def value(): return 7\n"), "passed"),
    Case("missing-module", {"main.py": "import openclaw_missing_fixture_dependency\n"}, "environment_blocked"),
    Case("timeout", {"main.py": "import time\ntime.sleep(60)\n"}, "timeout_or_terminated", timeout=3),
    Case("already-works", {"main.py": "print('ok')\n"}, "passed"),
    Case("still-fails", {"main.py": "raise ValueError('original')\n"}, "script_failed",
         ("main.py", "raise ValueError('still broken')\n"), "script_failed"),
    Case("uncopied-data", {"main.py": "from pathlib import Path\nprint(Path('config.txt').read_text())\n",
                           "config.txt": "fixture data\n"}, "environment_blocked"),
)
PYTEST_CASE = Case("script-with-pytest", {"main.py": "from config import port\nprint(port())\n",
            "config.py": "def port(): return int('8000a')\n",
            "test_config.py": "from config import port\ndef test_port(): assert port() == 8000\n"},
            "script_failed", ("config.py", "def port(): return 8000\n"), "passed", timeout=15)


def run_case(case, image):
    from agent.create_agent import _build_agent
    from agent.goal_resolver import Goal
    from tools.executor import ToolCall
    from web.server import WebSession, resolve_structured_turn

    with TemporaryDirectory(prefix="openclaw-script-control-") as folder:
        root = Path(folder).resolve()
        with patch.dict(os.environ, {"OPENCLAW_SANDBOX_ROOT": str(root), "OPENCLAW_AUTO_COMMIT": "0",
                                    "OPENCLAW_NO_MODEL_FALLBACK": "1"}):
            for name, source in case.files.items():
                (root / name).write_bytes(source.encode())
            profile = ProjectRuntimeProfile("main.py", image, timeout=case.timeout)
            text = "项目运行不了，入口是 main.py，帮我修好。"
            def no_model():
                raise AssertionError("Control should not use a model")
            _, decision = resolve_structured_turn(text, root, WebSession(), runtime_profile=profile, client_factory=no_model)
            if not isinstance(decision, Goal):
                return {"case": case.name, "matched": False, "reason": str(decision)}
            runtime = _build_agent(root, root)
            runtime.goal.reset(text, decision.spec)
            seq = iter(range(30))
            def call(tool, **args):
                return runtime.executor.execute(ToolCall(str(next(seq)), tool, args))
            first = call("run_project")
            baseline = first.metadata.get("script_runtime", {})
            matched = baseline.get("status") == case.baseline or (case.baseline == "timeout_or_terminated" and baseline.get("status") == "timeout")
            unchanged = all((root / name).read_bytes() == content.encode() for name, content in case.files.items())
            row = {"case": case.name, "baseline": baseline, "expected_baseline": case.baseline, "baseline_inputs_unchanged": unchanged}
            if case.repair and baseline.get("status") == "script_failed":
                file, content = case.repair
                call("read", path=file)
                registered = call("complete_task", step_id=0, write_paths=[file], evidence="Read reported script source")
                written = call("write", path=file, content=content)
                submitted = call("complete_task", step_id=1, artifacts=[file])
                final = call("run_project")
                row["final"] = final.metadata.get("script_runtime", {})
                matched = matched and bool(registered.metadata.get("step_receipt")) and not written.is_error
                matched = matched and bool(submitted.metadata.get("step_receipt")) and row["final"].get("status") == case.final
                if decision.spec.acceptance == "tests" and case.final == "passed":
                    tests = call("run_tests")
                    row["pytest"] = tests.metadata
                    matched = matched and bool(tests.metadata.get("test_ok"))
                call("goal_complete")
                matched = matched and (runtime.goal.outcome == "done") == (case.final == "passed")
            else:
                call("read", path="main.py")
                registered = call("complete_task", step_id=0, write_paths=["main.py"], evidence="Read script")
                matched = matched and not bool(registered.metadata.get("step_receipt"))
                call("goal_complete", status="blocked", reason="Original failure cannot be reproduced or environment blocked")
            row.update(matched=bool(matched and unchanged), outcome=runtime.goal.outcome,
                       completion=runtime.goal.completion)
            return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="Already installed local image tag or ID; never pulled")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--include-pytest", action="store_true", help="Image must contain pytest")
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        try:
            image = local_image_id(args.image, endpoint=require_local_docker())
            ProjectRuntimeProfile("main.py", image)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            report = {"kind": "real_docker_script_controls", "status": "environment_blocked",
                      "error": getattr(exc, "stderr", None) or str(exc), "rows": []}
            json.dump(report, stream, indent=2, ensure_ascii=False)
            print(report["error"], flush=True)
            return 2
        rows = []
        for case in (*CASES, PYTEST_CASE) if args.include_pytest else CASES:
            row = run_case(case, image)
            rows.append(row)
            report = {"kind": "real_docker_script_controls", "status": "completed", "image_id": image,
                      "rows": rows, "matched": sum(r["matched"] for r in rows), "total": len(rows)}
            stream.seek(0)
            json.dump(report, stream, ensure_ascii=False, indent=2)
            stream.truncate()
            stream.flush()
            print(case.name, row.get("baseline", {}).get("status"), row.get("outcome"), row["matched"], flush=True)
        print(f"Matched {report['matched']}/{report['total']} controls", flush=True)
        return 0 if report["matched"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
