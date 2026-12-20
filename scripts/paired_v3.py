"""Frozen schedule, optional live runs and offline blind review."""
import argparse
from math import ceil
from collections import Counter, defaultdict
import csv
import json
import os
import sqlite3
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


def distribution(samples):
    ordered = sorted(x for x in samples if x is not None)
    return {"n": len(ordered), **{f"p{q}": ordered[ceil(len(ordered) * q / 100) - 1] if ordered else None
                                 for q in (50, 95)}}


def trace_metrics(events):
    spans = set()
    peak = {}
    waits = []
    for event in events:
        phase = event.get("phase")
        if event["type"] == "TASK_STARTED":
            spans.add((phase, event["span_id"]))
            peak[phase] = max(peak.get(phase, 0), sum(p == phase for p, _ in spans))
            waits.append(event.get("queue_ms"))
        elif event["type"] == "TASK_FINISHED":
            spans.discard((phase, event["span_id"]))
    return {"peak": peak, "queue_ms": distribution(waits),
            "supplements": sum(e["type"] == "SUPPLEMENT_STARTED" for e in events)}


def paired_differences(rows):
    indexed = {(r["case_id"], r["version"], r["repeat"]): r for r in rows}
    deltas = []
    for (case, version, repeat), row in indexed.items():
        baseline = indexed.get((case, "baseline", repeat))
        if version == "baseline" or not baseline:
            continue
        delta = dict(case_id=case, version=version, repeat=repeat)
        for metric in ("duration_ms", "requests", "measured_micro"):
            delta[metric] = (row[metric] - baseline[metric]
                             if None not in (row[metric], baseline[metric]) else None)
        delta["covered"] = row["coverage"][0] - baseline["coverage"][0] if row["coverage"] else None
        deltas.append(delta)
    return deltas


def export_traces(directory, databases):
    """Export only phase timing data for the run ID in each sealed artifact."""
    directory = directory.resolve()
    out = directory / "traces"
    out.mkdir(exist_ok=True)
    paths = {}
    for path in databases:
        uri = path.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as db:
            for (run_id,) in db.execute("SELECT id FROM runs"):
                if run_id in paths:
                    raise ValueError("ambiguous run ID")
                paths[run_id] = uri
    for entry in schedule()["order"]:
        source, destination = directory / entry["file"], out / entry["file"]
        if destination.exists() or not source.exists() or entry["version"] == "baseline":
            continue
        record = load(source)
        run_id = record.get("run_id")
        if run_id not in paths:
            continue
        with sqlite3.connect(paths[run_id], uri=True) as db:
            events = []
            for kind, raw in db.execute("""
                SELECT type, body FROM events WHERE run_id=? AND type IN
                ('TASK_STARTED', 'TASK_FINISHED', 'SUPPLEMENT_STARTED') ORDER BY seq
            """, (run_id,)):
                body = json.loads(raw)
                events.append({"type": kind, **{k: body[k] for k in ("phase", "span_id", "queue_ms")
                                                if k in body}})
        if events:
            with destination.open("x", encoding="utf-8") as stream:
                json.dump(dict(artifact_digest=digest(record), run_id=run_id, events=events), stream)


def publish_csv(report, stream):
    """Keep all source, statement, run ID, raw error and judge text private."""
    pairs = {(d["case_id"], d["version"], d["repeat"]): d for d in report["paired"]}
    writer = None
    for r in report["results"]:
        change = pairs.get((r["case_id"], r["version"], r["repeat"]), {})
        trace = r.get("trace", {})
        failure = r["failure"]
        row = {k: r[k] for k in ("case_id", "version", "repeat", "artifact_digest")}
        row["outcome"] = "done" if not failure else failure if failure in {
            "partial", "failed", "wall_timeout", "proof_or_model_error"} else "other"
        for metric in ("coverage", "correctness", "support"):
            row[metric + "_n"], row[metric + "_d"] = r[metric] or (None, None)
        row.update(pending=r["pending_count"], requests=r["requests"], duration_ms=r["duration_ms"],
                   measured_micro=r["measured_micro"], unknown=r["unknown"], **r["tokens"],
                   cache_hit_rate=r["cache_hit_rate"], task_gaps=len(r["gaps"]) if r["tasks_known"] else None,
                   supplements=trace.get("supplements"), added_verified=r.get("added_verified_claims"),
                   added_facts=len(r["additional_facts"]) if "additional_facts" in r else None,
                   queue_p50_ms=trace.get("queue_ms", {}).get("p50"),
                   queue_p95_ms=trace.get("queue_ms", {}).get("p95"))
        for phase in ("SKIM", "RESEARCH", "VERIFY", "SYNTHESIZE"):
            row[phase.lower() + "_ms"] = r["phase_ms"].get(phase)
            row[phase.lower() + "_peak"] = trace.get("peak", {}).get(phase)
        for key in ("duration_ms", "requests", "measured_micro", "covered"):
            row["delta_" + key] = change.get(key)
        if writer is None:
            writer = csv.DictWriter(stream, fieldnames=list(row))
            writer.writeheader()
        writer.writerow(row)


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
        artifact_hash = digest(record)
        submitted = submissions(record)
        facts_for_case = by_case.get(case, [])
        result = evaluate(facts_for_case, submitted, labels, artifact_digest=artifact_hash)
        result["pending_count"] = len(result["pending"])
        pending.update(result.pop("pending"))
        original = [c for c in submitted if not c.get("supplemented") and not c.get("verdict")]
        final = [c for c in submitted if not c.get("verdict")]
        if version in {"full", "planning"}:
            result["added_verified_claims"] = len(final) - len(original) if version == "full" else None
            if version == "full" and facts_for_case:
                before = evaluate(facts_for_case, original, labels, artifact_digest=artifact_hash)
                result["additional_facts"] = sorted(set(result["covered_ids"]) - set(before["covered_ids"]))
        telemetry = record.get("telemetry") or {}
        result["phase_ms"] = telemetry.get("phase_durations_ms", {})
        result["tasks_known"] = "tasks" in (record.get("report") or {})
        result["gaps"] = [t["status"] for t in (record.get("report") or {}).get("tasks", [])
                          if t["required"] and t["status"] != "SATISFIED"]
        trace_path = directory / "traces" / entry["file"]
        if trace_path.exists():
            trace = load(trace_path)
            if trace["run_id"] != run_id or trace["artifact_digest"] != artifact_hash:
                raise ValueError("trace does not belong to artifact")
            result["trace"] = trace_metrics(trace["events"])
        attempts = artifact["attempts"] or []
        tokens = {key: sum(a.get(key) or 0 for a in attempts if a["usage_known"])
                  for key in ("hit_tokens", "miss_tokens", "output_tokens")}
        inputs_count = tokens["hit_tokens"] + tokens["miss_tokens"]
        row = dict(**entry, **result, run_id=run_id, artifact_digest=artifact_hash, tokens=tokens,
                   cache_hit_rate=tokens["hit_tokens"] / inputs_count if inputs_count else None,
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
            outcomes=dict(Counter(r["failure"] or "done" for r in group)),
            gaps=dict(Counter(g for r in group for g in r["gaps"])),
            pending_count=sum(r["pending_count"] for r in group),
            duration_ms=distribution(r["duration_ms"] for r in group),
            phase_ms={phase: distribution(r["phase_ms"].get(phase) for r in group)
                      for phase in ("SKIM", "RESEARCH", "VERIFY", "SYNTHESIZE")},
            macro_lower_bound=sum(n / d for n, d in (r["coverage"] for r in group) if d) / expected,
            measured_micro=cost, unknown=unknown,
            micro_per_fact=cost / numerator if numerator and not unknown and len(group) == expected else None,
            stale_reviewed=[reviewed, 4 if repeat == 0 else 0], retained=[stale.count("retained"), reviewed],
            adversarial_accepted=sum(len(r["adversarial"]) for r in group),
            **{key: [sum(r[key][i] for r in group) for i in (0, 1)] for key in ("support", "correctness")}))
    return dict(missing=missing, paired=paired_differences(rows), results=rows, totals=totals, pending=pending, runtimes=runtimes,
                conditions=conditions, status="provisional", facts_digest=digest(facts))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?")
    parser.add_argument("--labels", type=Path)
    parser.add_argument("--export-traces", nargs="+", type=Path, metavar="DB")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--blind", action="store_true")
    output.add_argument("--csv", action="store_true", help="print a redacted per-run CSV")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="validate frozen source trees and inputs offline")
    mode.add_argument("--live", action="store_true", help="send billable model requests for missing artifacts")
    args = parser.parse_args()
    if args.check or args.live:
        if not args.directory:
            parser.error("specify the experiment directory")
        run_experiment(args.directory, live=args.live)
    elif args.directory:
        if args.export_traces:
            export_traces(args.directory, args.export_traces)
        report = summarize(args.directory, load(args.labels) if args.labels else None)
        if args.csv:
            publish_csv(report, sys.stdout)
        else:
            print(json.dumps(report["pending"] if args.blind else report, indent=2))
    else:
        print(json.dumps(schedule(), indent=2))
