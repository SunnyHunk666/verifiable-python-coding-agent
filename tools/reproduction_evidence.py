"""Attach a public reproduction receipt to the verified revision."""
import json
from zipfile import BadZipFile

from agent.contracts import public_reproduction_profile, reproduction_rejection
from tools.builtins.tool_def import ToolOutput


def record_reproduction(result, goal, ledger, runner, deadline, force):
    bound = ledger.workspace_evidence
    if not result.metadata.get("test_ok") or not bound:
        ledger.public_reproduction = None
        return result
    generation, revision = goal.generation, ledger.revision
    reused = not force and reproduction_rejection(goal, ledger) is None
    if not reused:
        ledger.public_reproduction = None
        try:
            receipt = runner(bound[1], deadline, force) if runner else {"verdict": "runner_unavailable"}
        except (OSError, ValueError, BadZipFile) as exc:
            receipt = {"verdict": "unusable_execution", "detail": str(exc)}
        if (generation, revision, bound) != (goal.generation, ledger.revision, ledger.workspace_evidence):
            receipt = {"verdict": "inputs_changed"}
        else:
            receipt = {**receipt, "generation": generation, "revision": revision, "workspace": bound[1],
                       "profile": public_reproduction_profile(goal.spec)}
            ledger.public_reproduction = receipt
    else:
        receipt = ledger.public_reproduction
    lines = ["Public reproduction: " + receipt["verdict"]]
    for key in ("base", "current"):
        if entry := receipt.get(key):
            lines.append(f"{key}: {entry['status']} (exit {entry.get('exit')})")
            if "observed" in entry:
                lines.append(json.dumps(entry.get("feedback", entry["observed"]), ensure_ascii=False)[:1600])
            lines.append(entry.get("output_tail") or entry.get("detail", ""))
    if receipt.get("detail"):
        lines.append(receipt["detail"])
    return ToolOutput("\n".join([*lines, result]), {**result.metadata, "public_reproduction": receipt,
                                                      "reproduction_reused": reused})
