"""Serialize a task contract and derive its identity for recovery and evaluation."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

CONTRACT_VERSION = 9  # Multi-stage discovery grants require stage-scope evidence on recovery.


def contract_dict(spec: Any) -> dict:
    return {"version": CONTRACT_VERSION, "objective": spec.objective,
            **({"required_behaviors": list(spec.required_behaviors)} if getattr(spec, "required_behaviors", ()) else {}),
            "workspace_root": str(Path(spec.workspace_root).resolve()),
            **({"protected_files": list(spec.protected_files)} if getattr(spec, "protected_files", ()) else {}),
            **({"commit_policy": "manual"} if getattr(spec, "commit_policy", "default") == "manual" else {}),
            **({"runtime_profile": spec.runtime_profile.to_dict()} if getattr(spec, "runtime_profile", None) else {}),
            **({"requirement_checks": [c.to_dict() for c in spec.requirement_checks]}
               if getattr(spec, "requirement_checks", ()) else {}),
            "action": spec.action, "operation": spec.operation,
            "acceptance": spec.acceptance, "read_scope": list(spec.read_scope),
            "write_scope": list(spec.write_scope),
            "file_policy": spec.file_policy.to_dict() if spec.file_policy is not None else None,
            "plan": spec.plan.to_dict() if spec.plan else None}


def contract_id(spec: Any) -> str:
    return hashlib.sha256(json.dumps(contract_dict(spec), sort_keys=True,
                                     ensure_ascii=False).encode()).hexdigest()
