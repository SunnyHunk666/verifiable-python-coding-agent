"""Observe a public behavior after a repository worker publishes its completion."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from evals.dev_acceptance.examples import sphinx_include
from evals.dev_acceptance.paired_tests import _read
from evals.dev_acceptance.repository_container import command
from .repo_pilot import fresh_workspace, manifest


ISSUE = "sphinx-doc__sphinx-11510"
PROFILE = "sphinx-source-read-included-html-v1"


def classify(result):
    if not isinstance(result, dict) or result.get("code") != 0 or result.get("module") != "/workspace/sphinx/__init__.py":
        return "unusable"
    replaced = sphinx_include.REPLACEMENT
    placeholder = sphinx_include.PLACEHOLDER
    if (result.get("sites") == {"Main": replaced, "Included": replaced}
            and (result.get("placeholders"), result.get("replacements")) == (0, 2)):
        return "expected_behavior"
    if (result.get("sites") == {"Main": replaced, "Included": placeholder}
            and (result.get("placeholders"), result.get("replacements")) == (1, 1)):
        return "reported_bug"
    return "unexpected_output"


def observe(root, image, driver):
    proc = subprocess.run(command(root, image, ["-c", driver], 40), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=50)
    lines = proc.stdout.splitlines()
    if proc.returncode or not lines or not lines[-1].startswith("SPHINX_SHADOW="):
        return {"status": "unusable", "exit": proc.returncode, "detail": (proc.stdout + proc.stderr)[-500:]}
    result = json.loads(lines[-1].split("=", 1)[1])
    return {"status": classify(result), "observed": result}


def shadow_decision(base, submitted):
    if base != "reported_bug":
        return "inconclusive"
    return {"reported_bug": "would_hold", "expected_behavior": "would_allow"}.get(submitted, "inconclusive")


def inspect_closeout(case, root, image, agent, folder):
    """Recreate the revision from the ledger's published artifacts, outside the agent's time budget."""
    completion = agent["completion"] if isinstance(agent.get("completion"), dict) else {}
    verification = completion["verification"] if isinstance(completion.get("verification"), dict) else {}
    receipt = {"mode": "shadow", "profile": PROFILE, "id": case.instance_id, "base_commit": case.base_commit,
               "image": image, "workflow_outcome": agent.get("outcome"), "revision": verification.get("revision"),
               "verified_revision": verification.get("verified_revision"), "decision": "inconclusive"}
    if case.instance_id != ISSUE or agent.get("outcome") != "done":
        return {**receipt, "decision": "not_applicable"}
    if (not re.fullmatch(r"sha256:[0-9a-f]{64}", image or "") or completion.get("outcome") != "done"
            or verification.get("current") is not True or verification.get("scope") != "full"
            or type(receipt["revision"]) is not int or receipt["verified_revision"] != receipt["revision"]):
        return {**receipt, "reason": "missing_current_verification"}
    recorded = completion.get("artifacts")
    if not isinstance(recorded, dict) or not recorded:
        return {**receipt, "reason": "missing_delivery_manifest"}
    try:
        root = root.resolve()
        artifacts = {p.replace("\\", "/"): h for p, h in recorded.items()}
        source = Path(sphinx_include.__file__).read_bytes()
        driver = source.decode("utf-8")
        receipt.update(artifacts=artifacts, probe_sha256=hashlib.sha256(source).hexdigest())
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            work = Path(temp)
            ws = fresh_workspace(case, work / "source", work / "unused")
            initial, delivered = manifest(ws.repo_dir), manifest(root)
            changes = {p: delivered.get(p) for p in initial.keys() | delivered.keys() if initial.get(p) != delivered.get(p)}
            if len(artifacts) != len(recorded) or changes != artifacts:
                return {**receipt, "reason": "delivery_manifest_mismatch"}
            receipt["base"] = observe(ws.repo_dir, image, driver)
            if receipt["base"]["status"] != "reported_bug":
                return {**receipt, "reason": "baseline_not_reproduced"}
            for name, digest in artifacts.items():
                target = ws.repo_dir / name
                data = _read(root, name, digest)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            receipt["submission"] = observe(ws.repo_dir, image, driver)
        receipt["decision"] = shadow_decision(receipt["base"]["status"], receipt["submission"]["status"])
    except (KeyError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        receipt["reason"] = f"{type(exc).__name__}: {exc}"
    return receipt
