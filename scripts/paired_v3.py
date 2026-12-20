"""Frozen schedule, optional live runs and offline blind review."""
import argparse
from collections import defaultdict
import json
import os
import subprocess
import sys
from pathlib import Path
from random import Random

from repo_research.eval_facts import digest, evaluate, submissions
from repo_research.eval_protocol import fingerprint


ROOT = Path(__file__).resolve().parents[1] / "evals/holdout"


def load(path):
    return json.loads(path.read_bytes())


def inputs():
    cases = [load(path) for path in sorted((ROOT / "cases").glob("*.json"))]
    return {case["case_id"]: {"title": case["case_id"], "timeout_ms": 180000, **case}
            for case in cases + load(ROOT / "blind-v3.json")}


def schedule():
    config = load(ROOT / "v3-experiment.json")
    if digest(inputs()) != config["cases_digest"] or digest(load(ROOT / "facts-v3/facts.json")) != config["facts_digest"]:
        raise ValueError("frozen inputs or reference facts changed")
    order = []
    for case in inputs().values():
        case_id = case["case_id"]
        blind = case_id.startswith("blind-")
        versions = ["baseline", "full"] if blind else ["baseline", "verification", "planning", "full"]
        for repeat in range(3 if len(case["research"]["repositories"]) > 1 else 1):
            for version in versions:
                order.append(dict(case_id=case_id, version=version, repeat=repeat,
                                  input_digest=digest(case["research"]),
                                  file=f"{case_id}--{version}--{repeat}.json"))
    Random(config["seed"]).shuffle(order)
    return {**config, "order": order}


def run_experiment(directory, *, live=False):
    """Use separate, already checked out source trees and never overwrite a run."""
    experiment = schedule()
    cases = inputs()
    directory = directory.resolve()
    if live and not os.getenv("API_KEY"):
        raise ValueError("live runs require API_KEY")
    for version in sorted({e["version"] for e in experiment["order"]}):
        source = directory / version / "src"
        runtime = {p.name: p.read_text(encoding="utf-8") for p in (source / "repo_research").glob("*.py")}
        if fingerprint(runtime) != experiment["runtime_digests"][version]:
            raise ValueError(f"expected {experiment['versions'][version]} under {directory / version}")
        env = {**os.environ, "PYTHONPATH": str(source), "PYTHONUTF8": "1"}
        check = ("import json,sys; from repo_research.eval_run import MeteredCase,conditions; "
                 "cases=json.load(sys.stdin); "
                 "print(json.dumps({k:conditions(MeteredCase.model_validate(v),sys.argv[1]).model_dump() "
                 "for k,v in cases.items()}))")
        conditions = json.loads(subprocess.check_output(
            [sys.executable, "-c", check, experiment["model"]], env=env, cwd=source,
            input=json.dumps(cases).encode()))
        if any(item["runtime_digest"] != experiment["runtime_digests"][version]
               for item in conditions.values()):
            raise ValueError("unexpected installed runtime")
    if not live:
        return
    for entry in experiment["order"]:
        destination = directory / entry["file"]
        if destination.exists():
            continue
        case_id = entry["case_id"]
        workspace = directory / entry["version"]
        source = workspace / "src"
        case_file = workspace / (case_id + ".json")
        case_file.write_text(json.dumps(cases[case_id]), encoding="utf-8")
        child = subprocess.run(
            [sys.executable, "-m", "repo_research", "eval", "run", str(case_file),
             "--model", experiment["model"], "--variant", experiment["variant"]],
            env={**os.environ, "PYTHONPATH": str(source), "PYTHONUTF8": "1"},
            cwd=workspace, stdout=subprocess.PIPE)
        if child.returncode not in (0, 1) or not child.stdout:
            raise RuntimeError(f"no artifact for {entry['file']}")
        record = json.loads(child.stdout)
        with destination.open("x", encoding="utf-8") as stream:
            json.dump(record, stream)


def summarize(directory, labels=None):
    experiment = schedule()
    cases = inputs()
    facts = load(ROOT / "facts-v3/facts.json")
    by_case = defaultdict(list)
    for fact in facts:
        by_case[fact["case_id"]].append(fact)
    missing, rows, pending = [], [], {}
    groups = {(e["version"], e["repeat"]): [] for e in experiment["order"] if e["case_id"] in by_case}
    conditions = {}
    runtimes = {}
    seen = set()
    for entry in experiment["order"]:
        case, version = entry["case_id"], entry["version"]
        path = directory / entry["file"]
        if not path.exists():
            missing.append(entry["file"])
            continue
        record = load(path)
        artifact = record["artifact"]
        locked = artifact["conditions"]
        if (artifact["case_id"] != case or artifact["variant"] != experiment["variant"]
                or any(locked[key] != experiment[key] for key in ("model", "effort"))):
            raise ValueError("wrong case, model or variant")
        spec = cases[case]["research"]
        if (locked["runtime_digest"] != experiment["runtime_digests"][version]
                or locked["rubric_digest"] != fingerprint(spec["rubric"])
                or locked["snapshots_digest"] != fingerprint([(r["repo_identity"], r["ref"])
                                                              for r in spec["repositories"]])
                or locked["timeout_ms"] != cases[case]["timeout_ms"]
                or any(locked[k] != spec[k] for k in ("budget_micro", "token_limit"))):
            raise ValueError("artifact differs from frozen version or case")
        if runtimes.setdefault(version, locked["runtime_digest"]) != locked["runtime_digest"]:
            raise ValueError("runtime changed within a version")
        keys = ("snapshots_digest", "rubric_digest", "price_book", "budget_micro", "token_limit", "timeout_ms")
        settings = {key: locked[key] for key in keys}
        if conditions.setdefault(case, settings) != settings:
            raise ValueError("paired settings differ")
        run_id = record.get("run_id")
        if run_id and run_id in seen:
            raise ValueError("duplicate run")
        seen.add(run_id)
        result = evaluate(by_case.get(case, []), submissions(record), labels)
        pending.update(result.pop("pending"))
        attempts = artifact["attempts"] or []
        row = dict(**entry, **result, run_id=run_id, artifact_digest=digest(record),
                   failure=artifact["failure"], duration_ms=artifact["duration_ms"], requests=len(attempts),
                   measured_micro=sum(a["spent_micro"] for a in attempts if a["usage_known"]),
                   unknown=sum(not a["usage_known"] for a in attempts))
        rows.append(row)
        if case in by_case:
            groups[version, entry["repeat"]].append(row)
        else:
            row["coverage"] = None
    totals = []
    for (version, repeat), group in sorted(groups.items()):
        numerator = sum(r["coverage"][0] for r in group)
        cost = sum(r["measured_micro"] for r in group)
        unknown = sum(r["unknown"] for r in group)
        denominator = sum(1 for f in facts if f["polarity"] == "SUPPORTED" and (
            repeat == 0 or len(cases[f["case_id"]]["research"]["repositories"]) > 1))
        expected = sum(e["repeat"] == repeat and e["version"] == version and e["case_id"] in by_case
                       for e in experiment["order"])
        stale = [value for r in group for value in r["stale"].values()]
        reviewed = sum(s in {"retained", "corrected"} for s in stale)
        totals.append(dict(
            version=version, repeat=repeat, runs=[len(group), expected],
            coverage=[numerator, denominator],
            macro_lower_bound=sum(n / d for n, d in (r["coverage"] for r in group) if d) / expected,
            measured_micro=cost, unknown=unknown,
            micro_per_fact=cost / numerator if numerator and not unknown and len(group) == expected else None,
            stale_reviewed=[reviewed, 4 if repeat == 0 else 0], retained=[stale.count("retained"), reviewed],
            adversarial_accepted=sum(len(r["adversarial"]) for r in group),
            **{key: [sum(r[key][i] for r in group) for i in (0, 1)] for key in ("support", "correctness")}))
    return dict(missing=missing, results=rows, totals=totals, pending=pending, runtimes=runtimes,
                conditions=conditions, status="provisional", facts_digest=digest(facts))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?")
    parser.add_argument("--labels", type=Path)
    parser.add_argument("--blind", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="validate frozen source trees and inputs offline")
    mode.add_argument("--live", action="store_true", help="send billable model requests for missing artifacts")
    args = parser.parse_args()
    if args.check or args.live:
        if not args.directory:
            parser.error("specify the experiment directory")
        run_experiment(args.directory, live=args.live)
    elif args.directory:
        report = summarize(args.directory, load(args.labels) if args.labels else None)
        print(json.dumps(report["pending"] if args.blind else report, indent=2))
    else:
        print(json.dumps(schedule(), indent=2))
