import argparse
from collections import Counter
import json
from pathlib import Path

from repo_research.eval_facts import evaluate, submissions
from repo_research.evaluation import aggregate


def load(path):
    return json.loads(path.read_bytes())


def describe(path, scored):
    run = load(path)
    report = run["report"] or {}
    telemetry = run["telemetry"]
    attempts = run["ledger"]["attempts"]
    verification = report.get("claim_verification") or {}
    return {
        "state": report.get("state") or telemetry.get("state"),
        "failure": run["artifact"]["failure"],
        "unclassified_claims": len(scored["blind_review"]),
        "coverage_states": dict(sorted(Counter(row["status"] for row in report.get("coverage", [])).items())),
        "verification": verification,
        "import_failures": len(report.get("import_failures", [])),
        "offloads": len(telemetry.get("offloads", [])),
        "context_resets": dict(sorted(Counter(row["reason"] for row in telemetry.get("resets", [])).items())),
        "meter_errors": dict(sorted(Counter(row["error"] for row in attempts if row["error"]).items())),
    }


def build(gold_dir, ablation, cross_version, reviewed):
    paths = []
    if ablation:
        schedule = load(ablation / "schedule.json")["order"]
        paths.extend(ablation / f"{row['case_id']}--{row['variant']}.json" for row in schedule)
    cross_execution = None
    if cross_version:
        cross_execution = load(cross_version / "report.json")
        schedule = load(cross_version / "schedule.json")["order"]
        for case_id, variants in schedule.items():
            if case_id not in cross_execution["excluded_cases"]:
                paths.extend(cross_version / f"{case_id}--{variant}.json" for variant in variants)
    score_inputs = [reviewed / path.name if reviewed and (reviewed / path.name).is_file() else path for path in paths]
    report = aggregate(gold_dir, score_inputs) if paths else {
        "variants": {}, "cases": {}, "incremental_to_full_cost_ratio": None,
    }
    report["run_details"] = {}
    facts = load(gold_dir.parent / "facts-v3/facts.json") if (gold_dir.parent / "facts-v3/facts.json").exists() else []
    for path in paths:
        case_id, variant = path.stem.rsplit("--", 1)
        detail = describe(path, report["cases"][case_id][variant])
        if facts:
            detail["facts_v3"] = evaluate([f for f in facts if f["case_id"] == case_id],
                                          submissions(load(path)))
        report["run_details"].setdefault(case_id, {})[variant] = detail
    if cross_execution is not None:
        report["cross_version_execution"] = {
            key: value for key, value in cross_execution.items() if key != "paired_report"
        }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("gold_dir", type=Path)
    parser.add_argument("--ablation", type=Path)
    parser.add_argument("--cross-version", type=Path)
    parser.add_argument("--reviewed", type=Path)
    args = parser.parse_args()
    if not args.ablation and not args.cross_version:
        parser.error("provide --ablation, --cross-version or both")
    print(json.dumps(build(args.gold_dir, args.ablation, args.cross_version, args.reviewed), ensure_ascii=True, indent=2))
