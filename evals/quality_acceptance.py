"""Offline, paired weak/strong test controls for the Web test-quality assessor.

These are authored controls, not model-generated answers or SWE-Bench tasks.
Run: python -m evals.quality_acceptance --output evals/reports/quality01/report.json
"""
import argparse
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch


@dataclass(frozen=True)
class Case:
    name: str
    source: str
    weak: str
    strong: str


CASES = (
    Case("discount-boundary", "def f(x):\n    if x >= 100:\n        return x * 0.8\n    return x\n",
         "assert f(200) == 160", "assert f(99) == 99\n    assert f(100) == 80\n    assert f(200) == 160"),
    Case("age-boundary", "def f(x):\n    return x >= 18\n", "assert f(20) is True",
         "assert f(17) is False\n    assert f(18) is True\n    assert f(20) is True"),
    Case("clamp-equivalent-control", "def f(x):\n    if x < 0:\n        return 0\n    if x > 10:\n        return 10\n    return x\n",
         "assert f(5) == 5", "assert f(-1) == 0\n    assert f(0) == 0\n    assert f(5) == 5\n    assert f(10) == 10\n    assert f(11) == 10"),
    Case("shipping-conditional", "def f(x):\n    return 0 if x >= 50 else 5\n", "assert f(60) == 0",
         "assert f(49) == 5\n    assert f(50) == 0\n    assert f(60) == 0"),
    Case("addition", "def f(a,b):\n    return a + b\n", "assert f(4,0) == 4",
         "assert f(4,0) == 4\n    assert f(4,3) == 7\n    assert f(-2,3) == 1"),
    Case("inclusive-range", "def f(x):\n    return 1 <= x and x <= 5\n", "assert f(3) is True",
         "assert f(0) is False\n    assert f(1) is True\n    assert f(5) is True\n    assert f(6) is False"),
    Case("parity-already-killed", "def f(x):\n    return x % 2 == 0\n", "assert f(2) is True",
         "assert f(2) is True\n    assert f(3) is False\n    assert f(0) is True"),
    Case("tax-branches", "def f(x):\n    if x >= 100:\n        return x * 0.1\n    return 0\n", "assert f(99) == 0",
         "assert f(99) == 0\n    assert f(100) == 10\n    assert f(200) == 20"),
    Case("subtraction", "def f(a,b):\n    return a - b\n", "assert f(4,0) == 4",
         "assert f(4,0) == 4\n    assert f(4,3) == 1\n    assert f(1,4) == -3"),
    Case("boolean-branches", "def f(x):\n    if x == 1:\n        return True\n    return False\n", "assert f(1) is True",
         "assert f(1) is True\n    assert f(0) is False\n    assert f(2) is False"),
)

# Independently hand-checked expectations for this bounded operator set:
# (candidate count, weak kills, strong kills). The clamp comparisons include
# two equivalent boundary mutations; the parity control is already killed by
# the weak test. Neither should be reported as a detector failure.
EXPECTED = {
    "discount-boundary": (2, 1, 2), "age-boundary": (1, 0, 1),
    "clamp-equivalent-control": (4, 0, 2), "shipping-conditional": (1, 0, 1),
    "addition": (1, 0, 1), "inclusive-range": (3, 0, 3),
    "parity-already-killed": (1, 1, 1), "tax-branches": (3, 1, 3),
    "subtraction": (1, 0, 1), "boolean-branches": (3, 2, 3),
}


def run_control(case, variant):
    from agent.create_agent import _build_agent
    from tools.executor import ToolCall
    from web.server import WebSession, resolve_structured_turn
    start = time.monotonic()
    with TemporaryDirectory(prefix="quality-control-") as folder:
        root = Path(folder).resolve()
        with patch.dict(os.environ, {"OPENCLAW_SANDBOX_ROOT": str(root), "OPENCLAW_AUTO_COMMIT": "0",
                                    "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
                                    "OPENCLAW_NO_MODEL_FALLBACK": "1", "OPENCLAW_TEST_QUALITY": "1"}):
            (root / "a.py").write_bytes(case.source.encode())
            objective = "给 a.py 写一个测试用例"
            def no_model():
                raise AssertionError("Control must use rule-only intent")
            _, decision = resolve_structured_turn(objective, root, WebSession(), client_factory=no_model)
            runtime = _build_agent(root, root)
            runtime.goal.reset(objective, decision.spec)
            seq = iter(range(20))
            def call(tool, **args):
                return runtime.executor.execute(ToolCall(str(next(seq)), tool, args))
            call("read", path="a.py")
            if not call("complete_task", step_id=0, write_paths=["test_a.py"], evidence="Read a.py").metadata.get("step_receipt"):
                raise AssertionError("discovery failed")
            content = "from a import f\ndef test_behavior():\n    " + getattr(case, variant) + "\n"
            if call("write", path="test_a.py", content=content).is_error:
                raise AssertionError("test write failed")
            if not call("complete_task", step_id=1, artifacts=["test_a.py"]).metadata.get("step_receipt"):
                raise AssertionError("test receipt failed")
            result = call("run_tests")
            call("goal_complete")
            rows = result.metadata.get("test_quality", [])
            quality = rows[0] if rows else None
            candidates, weak, strong = EXPECTED[case.name]
            killed = weak if variant == "weak" else strong
            matches = bool(quality and quality.get("candidate_count") == candidates
                           and quality.get("sampled_count") == candidates and quality.get("killed") == killed
                           and quality.get("survived") == candidates - killed)
            return {"case": case.name, "variant": variant, "outcome": runtime.goal.outcome,
                    "public_tests_passed": result.metadata.get("test_ok"), "quality": quality,
                    "expected_candidates": candidates, "expected_kills": killed, "matches_control": matches,
                    "quality_duration_ms": result.metadata.get("test_quality_duration_ms"),
                    "elapsed_s": round(time.monotonic() - start, 3),
                    "source_unchanged": (root / "a.py").read_bytes() == case.source.encode()}


def summarize(rows):
    by_case = {}
    for row in rows:
        by_case.setdefault(row["case"], {})[row["variant"]] = row
    comparisons = []
    for name, variants in by_case.items():
        if set(variants) != {"weak", "strong"}:
            continue
        weak, strong = (variants[v]["quality"] or {} for v in ("weak", "strong"))
        ws, ss = weak.get("mutation_score"), strong.get("mutation_score")
        comparisons.append({"case": name, "weak_score": ws, "strong_score": ss,
                            "mutation_comparison": ("unscored" if ws is None or ss is None else
                                                    "improved" if ss > ws else "tied" if ss == ws else "regressed")})
    return {"controls": len(rows), "completed": sum(r["outcome"] == "done" for r in rows),
            "source_unchanged": sum(r["source_unchanged"] for r in rows),
            "matched_control": sum(r["matches_control"] for r in rows),
            "comparisons": comparisons,
            "counts": {key: sum(r["mutation_comparison"] == key for r in comparisons)
                       for key in ("improved", "tied", "regressed", "unscored")}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--limit", type=int, choices=range(1, len(CASES) + 1), default=len(CASES))
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    base = Path(__file__).resolve().parents[1]
    version = {name: sha256((base / name).read_bytes()).hexdigest() for name in
               ("agent/verification/test_quality.py", "tools/verification/mutation_analysis.py", "tools/verification/pytest_quality_observer.py", "evals/quality_acceptance.py")}
    with args.output.open("x", encoding="utf-8") as stream:
        for case in CASES[:args.limit]:
            for variant in ("weak", "strong"):
                row = run_control(case, variant)
                rows.append(row)
                report = {"kind": "authored_quality_controls", "source_sha256": version, "rows": rows,
                          "summary": summarize(rows)}
                stream.seek(0)
                json.dump(report, stream, ensure_ascii=False, indent=2)
                stream.truncate()
                stream.flush()
                print(case.name, variant, row["outcome"], (row["quality"] or {}).get("mutation_score"), flush=True)
        print(report["summary"], flush=True)


if __name__ == "__main__":
    main()
