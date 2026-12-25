"""Transport observational pytest metadata without changing workspace mounts."""
from dataclasses import dataclass
import json
from pathlib import Path
from uuid import uuid4


@dataclass
class ObservedResult:
    code: int
    output: str
    observation: dict

    def __iter__(self):
        return iter((self.code, self.output))


def instrument(argv, *, behavior_profile=None, failure_locations=False, trace_files=()):
    marker = "OPENCLAW_PYTEST_" + uuid4().hex + "="
    source = Path(__file__).with_name("pytest_observer.py").read_text(encoding="utf-8")
    if trace_files and behavior_profile is None:
        source += "\n" + Path(__file__).with_name("pytest_quality_observer.py").read_text(encoding="utf-8")
        source += f"\nraise SystemExit(observe_quality(sys.argv[1], sys.argv[2:], {tuple(trace_files)!r}))"
    elif behavior_profile == "pytest-dynamic-xfail":
        source += "\n" + Path(__file__).with_name("pytest_xfail_observer.py").read_text(encoding="utf-8")
        source += "\nraise SystemExit(observe(sys.argv[1], sys.argv[2:], XfailBehaviorObserver))"
    elif behavior_profile is None:
        source += f"\nraise SystemExit(observe(sys.argv[1], sys.argv[2:], failure_locations={bool(failure_locations)}))"
    else:
        raise ValueError("Unknown public behavior profile")
    return [argv[0], "-c", source, marker, *argv[3:]], marker


def command_result(process, marker=None):
    stdout = process.stdout or ""
    stderr = process.stderr or ""
    if marker:
        prefix, found, payload = stdout.rstrip("\r\n").rpartition(marker)
        if found and (not prefix or prefix.endswith("\n")):
            try:
                record = json.loads(payload)
                if _valid_observation(record):
                    return ObservedResult(process.returncode, prefix + stderr, record)
            except ValueError:
                pass
    return process.returncode, stdout + stderr


def _valid_observation(record):
    if not isinstance(record, dict) or not isinstance(record.get("items"), list):
        return False
    errors = record.get("collection_errors")
    if not isinstance(errors, list) or not all(isinstance(error, str) for error in errors):
        return False
    for item in record["items"]:
        if (not isinstance(item, dict) or not isinstance(item.get("nodeid"), str)
                or not isinstance(item.get("file"), str) or not isinstance(item.get("phases"), dict)):
            return False
        if "behavior_review" in item:
            review = item["behavior_review"]
            if (not isinstance(review, dict) or type(review.get("complete")) is not bool
                    or not isinstance(review.get("witnesses"), list)):
                return False
            for witness in review["witnesses"]:
                if (not isinstance(witness, dict) or not isinstance(witness.get("behavior"), str)
                        or not isinstance(witness.get("file"), str) or type(witness.get("line")) is not int
                        or witness["line"] < 1 or witness.get("assertion") not in ("passed", "failed")
                        or not isinstance(witness.get("inner_events"), dict) or not witness["inner_events"]
                        or not isinstance(witness.get("counts"), dict)):
                    return False
        for stage, phase in item["phases"].items():
            if (stage not in ("setup", "call", "teardown") or not isinstance(phase, dict)
                    or phase.get("outcome") not in ("passed", "skipped", "failed")
                    or type(phase.get("xfail")) is not bool):
                return False
    return True
