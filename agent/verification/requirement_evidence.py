"""Bind known requirements to exact pytest nodes and derive current evidence."""
from dataclasses import dataclass, replace
from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath


@dataclass(frozen=True)
class RequirementCheck:
    step_id: int
    requirement_id: int
    nodeid: str
    test_sha256: str
    requirement_sha256: str

    @property
    def file(self):
        return self.nodeid.split("::", 1)[0]

    def to_dict(self):
        return {"step_id": self.step_id, "requirement_id": self.requirement_id,
                "nodeid": self.nodeid, "test_sha256": self.test_sha256,
                "requirement_sha256": self.requirement_sha256}


def _requirement_digest(task, requirement):
    return sha256(json.dumps([task.target_file, requirement.to_dict()],
                             sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _test_digest(root, nodeid):
    if not isinstance(nodeid, str) or "::" not in nodeid:
        raise ValueError("require an exact pytest node ID")
    name, selector = nodeid.split("::", 1)
    relative = Path(name)
    if (not selector or not name or "\\" in name or PureWindowsPath(name).anchor
            or relative.as_posix() != name or ".." in relative.parts or relative.suffix != ".py"):
        raise ValueError("invalid requirement test node")
    path = root / relative
    if path.resolve() != path or not path.is_file() or not path.is_relative_to(root):
        raise ValueError("requirement test must be an existing workspace file")
    return sha256(path.read_bytes()).hexdigest()


def bind_requirement_checks(spec, declarations):
    """Trusted caller supplies target file, literal requirement and exact node ID.

    Bind before execution. The model cannot register its own acceptance tests.
    The source file is pinned and excluded from write permissions.
    """
    from agent.safety.access_scope import AccessScope, is_test_path
    root = Path(spec.workspace_root).resolve()
    checks, protected = list(spec.requirement_checks), set(spec.protected_files)
    writes = AccessScope(root, write=spec.write_scope, file_policy=spec.file_policy)
    for declaration in declarations:
        if (not isinstance(declaration, dict)
                or set(declaration) - {"target_file", "target_symbol", "requirement", "nodeid", "step_id"}
                or not {"target_file", "requirement", "nodeid"} <= set(declaration)
                or not isinstance(declaration["target_file"], str)
                or not isinstance(declaration["requirement"], str) or not declaration["requirement"].strip()):
            raise ValueError("require a declared file, literal requirement and pytest node ID")
        matches = [(step_id, req_id, task, requirement)
                   for step_id, task in enumerate(spec.plan.tasks if spec.plan else ())
                   if task.target_file == declaration["target_file"]
                   and ("step_id" not in declaration or step_id == declaration["step_id"])
                   for req_id, requirement in enumerate(task.requirements)
                   if declaration["requirement"] in requirement.value
                   and ("target_symbol" not in declaration or requirement.target_symbol == declaration["target_symbol"])]
        if len(matches) != 1:
            raise ValueError("the declared requirement must match exactly one planned requirement")
        step_id, requirement_id, task, requirement = matches[0]
        nodeid = declaration["nodeid"]
        digest = _test_digest(root, nodeid)
        check = RequirementCheck(step_id, requirement_id, nodeid, digest, _requirement_digest(task, requirement))
        path = root / check.file
        if not is_test_path(path, root) or writes.permits(path, write=True):
            raise ValueError("a requirement check must use protected, pre-existing tests")
        if check not in checks:
            checks.append(check)
        protected.add(check.file)
    return replace(spec, requirement_checks=tuple(checks),
                   protected_files=tuple(sorted(protected)),
                   read_scope=tuple(dict.fromkeys((*spec.read_scope, *(c.file for c in checks)))))


def validate_requirement_checks(spec):
    import re
    checks = spec.requirement_checks
    if not isinstance(checks, tuple) or any(not isinstance(c, RequirementCheck) for c in checks):
        raise ValueError("invalid requirement checks")
    if not checks:
        return
    if spec.plan is None or spec.acceptance != "tests":
        raise ValueError("requirement checks need a test-validated task plan")
    from agent.safety.access_scope import AccessScope, is_test_path
    root = Path(spec.workspace_root).resolve()
    scope = AccessScope(root, write=spec.write_scope, file_policy=spec.file_policy)
    seen = set()
    for check in checks:
        if (type(check.step_id) is not int or not 0 <= check.step_id < len(spec.plan.tasks)
                or type(check.requirement_id) is not int):
            raise ValueError("invalid requirement index")
        task = spec.plan.tasks[check.step_id]
        if (task.workflow not in ("feature", "bugfix")
                or not 0 <= check.requirement_id < len(task.requirements)):
            raise ValueError("requirement check must refer to an implementation requirement")
        if check.requirement_sha256 != _requirement_digest(task, task.requirements[check.requirement_id]):
            raise ValueError("requirement check belongs to a different requirement")
        if not isinstance(check.nodeid, str):
            raise ValueError("invalid requirement test node")
        key = (check.step_id, check.requirement_id, check.nodeid)
        if (key in seen or not isinstance(check.test_sha256, str)
                or not re.fullmatch(r"[0-9a-f]{64}", check.test_sha256)):
            raise ValueError("invalid or duplicate requirement check")
        seen.add(key)
        if _test_digest(root, check.nodeid) != check.test_sha256:
            raise ValueError("requirement test no longer matches its registered source")
        if (check.file not in spec.protected_files or not is_test_path(root / check.file, root)
                or scope.permits(root / check.file, write=True)):
            raise ValueError("requirement check must be protected from writes")


def _node_status(item):
    phases = item["phases"]
    if not all(phases.get(phase) == {"outcome": "passed", "xfail": False}
               for phase in ("setup", "teardown")):
        return "not_passed"
    call = phases.get("call", {})
    if call == {"outcome": "passed", "xfail": False}:
        return "passed"
    if call.get("outcome") == "failed" and not call.get("xfail"):
        return "failed"
    return "not_passed"


def current_pytest_observations(goal, ledger, *, spec=None, check_workspace=True):
    """Read only stable, current-generation pytest observations from the ledger."""
    spec = spec if spec is not None else getattr(goal, "spec", None)
    root = Path(spec.workspace_root).resolve()
    bound = getattr(ledger, "observed_workspace", None)
    current = bool(bound and bound[0] == root and bound[3] == str(goal.generation)
                   and not getattr(goal, "recovery_uncertain", False))
    if current and check_workspace:
        from tools.verification.verification_cache import fingerprint
        current = fingerprint(root, bounded=False, exclude=bound[2]) == bound[1]
    runs = []
    if current:
        runs.extend(run for run in ledger.current_runs.values() if run["revision"] == ledger.revision)
        last = ledger.last_verification or {}
        if (last.get("revision") == ledger.revision and last.get("inputs_stable") is True
                and not last.get("side_effect_unknown") and not last.get("workspace_scope_violations")):
            runs.append(last["verification"])
    observed = {}
    for run in runs:
        for command in run["commands"]:
            pytest = command.get("pytest") or {}
            if (command.get("exit_code") not in (0, 1) or pytest.get("infrastructure_errors")
                    or pytest.get("collection_errors")):
                continue
            for item in pytest.get("items", []):
                if item.get("file") == item.get("nodeid", "").split("::", 1)[0]:
                    observed.setdefault(item["nodeid"], set()).add(_node_status(item))
    return current, observed


def requirement_evidence(goal, ledger, *, spec=None, check_workspace=True):
    """Current evidence is derived from the ledger, never from model assertions."""
    spec = spec if spec is not None else getattr(goal, "spec", None)
    plan = getattr(spec, "plan", None)
    if plan is None:
        return []
    checks = getattr(spec, "requirement_checks", ())
    root = Path(spec.workspace_root).resolve()
    current, observed = current_pytest_observations(goal, ledger, spec=spec, check_workspace=check_workspace) if checks else (False, {})
    rows = []
    for step_id, task in enumerate(plan.tasks):
        for requirement_id, requirement in enumerate(task.requirements):
            related = [c for c in checks if (c.step_id, c.requirement_id) == (step_id, requirement_id)]
            results = []
            for check in related:
                try:
                    unchanged = _test_digest(root, check.nodeid) == check.test_sha256
                except (ValueError, OSError, RuntimeError):
                    unchanged = False
                outcomes = observed.get(check.nodeid, set())
                status = ("test_changed" if not unchanged else "missing" if not current or not outcomes
                          else "passed" if outcomes == {"passed"} else "failed" if "failed" in outcomes
                          else "not_passed")
                results.append({"nodeid": check.nodeid, "status": status,
                                "source": "registered_preexisting_test",
                                "revision": ledger.revision if current and outcomes and unchanged else None})
            status = ("unbound" if not results else "passed" if all(r["status"] == "passed" for r in results)
                      else "failed" if any(r["status"] == "failed" for r in results) else "unverified")
            rows.append({"step_id": step_id, "requirement_id": requirement_id,
                         "target_file": task.target_file, **requirement.to_dict(),
                         "status": status, "checks": results})
    return rows


def requirement_rejection(goal, ledger):
    missing = [r for r in requirement_evidence(goal, ledger, check_workspace=False)
               if r["checks"] and r["status"] != "passed"]
    if missing:
        details = "; ".join(f"step {r['step_id']} requirement {r['requirement_id']}: "
                            + ", ".join(f"{c['nodeid']} ({c['status']})" for c in r["checks"])
                            for r in missing)
        return "Required behavior checks are not passing at the current revision: " + details
    return None
