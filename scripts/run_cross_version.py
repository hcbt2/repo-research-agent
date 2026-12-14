import argparse
import asyncio
import json
import os
from pathlib import Path
from random import Random
import re

import httpx

from repo_research.eval_run import MeteredCase, execute_metered, validate_gold
from repo_research.evaluation import GoldCase, REVIEWS, SourceRange, aggregate
from repo_research.meter_proxy import DEFAULT_UPSTREAM
from repo_research.snapshot_store import SnapshotStore


def write_result(path, result):
    pending = path.with_suffix(".tmp")
    with pending.open("x", encoding="utf-8") as stream:
        json.dump(result, stream)
    pending.rename(path)


def with_guide(case, goal):
    payload = case.research.model_dump(exclude_unset=True)
    payload.update(goal=f"{case.research.goal} {goal}", budget_micro=45000)
    return MeteredCase.model_validate({**case.model_dump(), "research": payload})


def has_baseline_claim(baseline, expected):
    rubrics = {claim["claim_id"]: claim["rubric"] for row in baseline["report"]["matrix"]
               for cell in row["cells"].values() for claim in cell["claims"]}
    return any(claim["status"] == "SUPPORTED" and (
        any(rubrics[claim["id"]] == checkpoint and reference.contains(SourceRange.model_validate(citation))
            for checkpoint, reference in expected for citation in claim["citations"])
        if expected else bool(claim["citations"])
    ) for claim in baseline["artifact"]["claims"])


def prior_transport(checkpoint, reference, statement):
    def call(name, arguments):
        return {"type": "function_call", "id": f"fc_{name}", "call_id": name,
                "name": name, "arguments": json.dumps(arguments)}

    def message(value):
        return {"type": "message", "id": "prior-answer", "role": "assistant",
                "content": [{"type": "output_text", "text": json.dumps(value)}]}

    def handle(request):
        body = json.loads(request.content)
        if body.get("tools"):
            for item in reversed(body["input"]):
                if item.get("type") != "function_call_output":
                    continue
                if item["call_id"] == "record_claim":
                    output = message("The calibrated prior claim is recorded.")
                    break
                if item["call_id"] == "read":
                    evidence_id = json.loads(item["output"])["evidence_id"]
                    output = call("record_claim", {"rubric": checkpoint, "statement": statement,
                                                  "evidence_ids": [evidence_id], "scope": "LOCAL"})
                    break
            else:
                output = call("read", {"path": reference.path, "start_line": reference.start_line,
                                       "end_line": reference.end_line})
        else:
            stage = body["text"]["format"]["name"]
            output = message({
                "skim": {"positioning": "Calibrated prior for a fixed commit", "technology_stack": ["Python"],
                         "hard_constraint_assessment": [], "information_gaps": [], "claims": []},
                "claim_review": {"status": "SUPPORTED", "review_notes": "Calibrated old-commit source range"},
                "synthesis": {"verdicts": []},
            }[stage])
        response = {"type": "response.completed", "response": {"status": "completed", "output": [output],
                    "usage": {"input_tokens": 0, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 0}}}
        return httpx.Response(200, text=f"event: response.completed\ndata: {json.dumps(response)}\n\n")

    return httpx.MockTransport(handle)


async def run(job, corpus, seed, plan_path, use_calibrated_prior):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}", job):
        raise ValueError("invalid evaluation job ID")
    if not os.environ.get("API_KEY"):
        raise ValueError("API_KEY is unset in this process")
    model = os.environ.get("MODEL") or "deepseek-flash"
    upstream = os.environ.get("BASE_URL") or DEFAULT_UPSTREAM
    root = Path(".data").resolve()
    directory = root / "eval-artifacts"
    if directory.resolve() != directory or (directory / job).exists():
        raise ValueError("evaluation output must be a new project-local directory")
    store = SnapshotStore(root)
    gold_dir = corpus / "gold"
    plan = {} if plan_path is None else json.loads(plan_path.read_bytes())
    if use_calibrated_prior and not plan:
        raise ValueError("calibrated prior creation requires a source guide")
    cases, snapshots = [], {}
    for path in sorted((corpus / "baselines").glob("*.json")):
        prior = MeteredCase.model_validate_json(path.read_bytes())
        target = MeteredCase.model_validate_json((corpus / "cases" / path.name).read_bytes())
        gold = GoldCase.model_validate_json((gold_dir / path.name).read_bytes())
        expected = []
        if plan_path is not None:
            guide = plan[target.case_id]
            prior, target = with_guide(prior, guide["instructions"]), with_guide(target, guide["instructions"])
            stale = {row.id for row in gold.checkpoints if row.baseline and row.truth == "CONTRADICTED"}
            for row in guide["prior"]:
                if row["checkpoint"] not in stale:
                    raise ValueError(f"invalid baseline checkpoint for {target.case_id}")
                expected.append((row["checkpoint"], SourceRange.model_validate(row["reference"])))
            if not expected:
                raise ValueError(f"no prior source references for {target.case_id}")
        old, new = (case.research.spec("SPECIFIED") for case in (prior, target))
        if any(old[field] != new[field] for field in ("mode", "goal", "rubric", "hard_constraints")):
            raise ValueError(f"baseline scope differs for {target.case_id}")
        for case in (prior, target):
            for repo in case.research.repositories:
                key = (repo.repo_identity, repo.ref)
                if key not in snapshots:
                    snapshots[key] = store.import_snapshot(*key)
        validate_gold(store, target, gold)
        for _, reference in expected:
            key = (reference.repository, reference.commit)
            if key not in {(repo.repo_identity, repo.ref) for repo in prior.research.repositories}:
                raise ValueError(f"prior source must use a baseline Snapshot for {target.case_id}")
            read = store.read(snapshots[key], reference.path, reference.start_line, reference.end_line)
            if "sha256" not in read:
                raise ValueError(f"unreadable prior source for {target.case_id}")
        cases.append((prior, target, gold, expected))
    if not cases:
        raise ValueError("no cross-version cases found")
    rng = Random(seed)
    rng.shuffle(cases)
    order = {case.case_id: rng.sample(REVIEWS, len(REVIEWS)) for _, case, _, _ in cases}
    destination = directory / job
    destination.mkdir(parents=True)
    data = destination / "runtime"
    # Give the cross-version Runs their own database, even while an ablation batch is active.
    for key, snapshot in snapshots.items():
        source = store.directory / snapshot.snapshot_id
        SnapshotStore(data, lambda _: str(source)).import_snapshot(*key)
    prior_source = "calibrated_source" if use_calibrated_prior else "live_model"
    write_result(destination / "schedule.json", {"seed": seed, "order": order, "guide": plan or None,
                                                 "prior_source": prior_source})
    artifacts, excluded, baseline_attempts = [], {}, []
    for prior, target, gold, expected in cases:
        transport = None
        if use_calibrated_prior:
            (checkpoint, reference), = expected
            transport = prior_transport(checkpoint, reference, plan[target.case_id]["prior_statement"])
        baseline = await execute_metered(prior, "offload_reset", model, data, upstream_url=upstream,
                                         upstream_transport=transport)
        baseline["prior_source"] = prior_source
        write_result(destination / f"{target.case_id}--prior.json", baseline)
        if not use_calibrated_prior:
            baseline_attempts.extend(baseline["ledger"]["attempts"])
        if not baseline["report"] or baseline["report"]["state"] not in {"DONE", "PARTIAL"}:
            excluded[target.case_id] = "baseline_did_not_seal"
            continue
        if not has_baseline_claim(baseline, expected):
            excluded[target.case_id] = "baseline_has_no_supported_cited_claim"
            continue
        for variant in order[target.case_id]:
            result = await execute_metered(target, variant, model, data, gold=gold, upstream_url=upstream,
                                           baseline_run_id=baseline["run_id"])
            path = destination / f"{target.case_id}--{variant}.json"
            write_result(path, result)
            artifacts.append(path)
    summary = {
        "planned_cases": len(cases), "excluded_cases": excluded,
        "prior_source": prior_source,
        "baseline_recorded_micro": sum(attempt["spent_micro"] or 0 for attempt in baseline_attempts),
        "baseline_unpriced_attempts": sum(attempt["spent_micro"] is None for attempt in baseline_attempts),
        "paired_report": aggregate(gold_dir, artifacts) if artifacts else None,
    }
    write_result(destination / "report.json", summary)
    print(json.dumps(summary))
    return bool(excluded)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("job")
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--calibrated-prior", action="store_true")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run(args.job, args.corpus, args.seed, args.plan, args.calibrated_prior)))
