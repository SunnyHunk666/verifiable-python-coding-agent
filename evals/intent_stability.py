"""Repeat the frozen intent suite and compare exact repeats with equivalent paraphrases."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
import os
from pathlib import Path
from statistics import median

from evals.intent_interpretation import compare


def agreement(candidates):
    """Compare user-visible delivery and readiness. Abstaining twice earns no agreement."""
    if any(c["reading"] is None for c in candidates):
        return "incomplete"
    signatures = {(tuple(sorted(d["value"] for d in c["reading"]["deliveries"])),
                   c["axes"]["actual_readiness"]) for c in candidates}
    if len(signatures) > 1:
        return "different"
    if all(c["axes"]["delivery_correct"] and c["axes"]["readiness_correct"] for c in candidates):
        return "same_correct"
    return "same_wrong"


def summarize(reports):
    if len(reports) < 2:
        raise ValueError("at least two rounds required")
    first = reports[0]
    by_id = {r["id"]: r for r in first["rows"]}
    pairs = defaultdict(list)
    for key, row in by_id.items():
        pairs[row["pair"]].append(key)
    for members in pairs.values():
        if len(members) != 2 or by_id[members[0]]["expected"] != by_id[members[1]]["expected"]:
            raise ValueError("each paraphrase pair needs two identically labelled requests")
    attempts = defaultdict(list)
    paraphrases = []
    seen = []
    for index, report in enumerate(reports, 1):
        for key in ("dataset_sha256", "model", "provider", "response_contract", "mode", "strict_response_format"):
            if report.get(key) != first.get(key):
                raise ValueError(f"rounds differ in {key}")
        rows = {r["id"]: r["candidate"] for r in report["rows"]}
        if rows.keys() != by_id.keys() or len(rows) != len(report["rows"]):
            raise ValueError("round has missing or duplicate case IDs")
        for key, candidate in rows.items():
            attempts[key].append(candidate)
            seen.append(candidate)
        for pair, members in pairs.items():
            paraphrases.append({"round": index, "pair": pair,
                                "outcome": agreement([rows[key] for key in members])})
    exact = {key: agreement(values) for key, values in attempts.items()}
    times = [c["ms"] for c in seen if c["source"] in {"model", "invalid_model", "model_error"}]
    errors = Counter(err for c in seen for err in c["errors"])
    usage = sum((Counter(report["tokens"]) for report in reports), Counter())
    return {
        "dataset_sha256": first["dataset_sha256"], "model": first.get("model"), "rounds": len(reports),
        "attempts": len(seen), "delivery_correct": sum(c["axes"]["delivery_correct"] for c in seen),
        "readiness_correct": sum(c["axes"]["readiness_correct"] for c in seen),
        "both_correct": sum(c["axes"]["delivery_correct"] and c["axes"]["readiness_correct"] for c in seen),
        "all_scored_fields_correct": sum(not c["errors"] for c in seen),
        "unrequested_workspace_goals": sum(r["summary"]["all"]["candidate"]["unrequested_workspace_goals"] for r in reports),
        "missed_workspace_goals": sum(r["summary"]["all"]["candidate"]["missed_workspace_goals_including_abstentions"] for r in reports),
        "source_counts": dict(Counter(c["source"] for c in seen)), "field_errors": dict(errors),
        "model_calls": sum(r["planner_calls"] for r in reports), "tokens": dict(usage),
        "median_model_ms": median(times) if times else None,
        "exact_repeat": dict(Counter(exact.values())),
        "paraphrase": dict(Counter(p["outcome"] for p in paraphrases)),
        "exact_by_request": exact, "paraphrase_by_round": paraphrases,
    }


def save(path, payload):
    with path.open("x", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--use-model", action="store_true")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    if args.rounds < 2:
        parser.error("--rounds must be at least 2")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    outputs = [args.output_dir / f"round_{n}.json" for n in range(1, args.rounds + 1)]
    final = args.output_dir / "stability.json"
    if any(path.exists() for path in [*outputs, final]):
        parser.error("select a new output directory to keep previous results")
    client = None
    if args.use_model:
        from dotenv import load_dotenv
        from core.llm_client import LLMClient
        load_dotenv()
        os.environ["OPENCLAW_NO_MODEL_FALLBACK"] = "1"
        client = LLMClient()
    reports = []
    for n, path in enumerate(outputs, 1):
        def progress(row):
            result = row["candidate"]
            print(f"{row['id']} {result['source']} {result['route']}", flush=True)

        print(f"Round {n}/{args.rounds}", flush=True)
        report = compare(client, on_row=progress, suite="stability")
        if client:
            report.update(provider=client.config.default_provider, model=client.config.default_model)
        save(path, report)
        reports.append(report)
    summary = summarize(reports)
    root = Path(__file__).resolve().parents[1]
    summary["source_sha256"] = {str(p.relative_to(root).as_posix()): sha256(p.read_bytes()).hexdigest()
                                for p in (root / "intent/interpretation.py", root / "intent/interpretation_schema.py",
                                          root / "evals/intent_interpretation.py", Path(__file__).resolve())}
    save(final, summary)
    print(json.dumps({k: v for k, v in summary.items() if k not in ("exact_by_request", "paraphrase_by_round")}, indent=2))
