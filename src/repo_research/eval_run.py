from repo_research.eval_facts import normalize
import asyncio
from contextlib import asynccontextmanager, nullcontext
import json
import os
from pathlib import Path
from random import Random
import re
import socket
from time import monotonic_ns
from typing import Annotated

import httpx
from pydantic import Field, model_validator
import uvicorn

from .app import open_harness
from .contracts import Decision, Label, Payload, RunInput, default_price_book
from .eval_protocol import evaluate_gate, fingerprint
from .evaluation import ABLATIONS, REVIEWS, Conditions, EvaluationArtifact, GoldCase, ScoredClaim, aggregate
from .evaluation import require_unique, score
from .meter_proxy import create_meter_app
from .model_client import ModelError, sse_events
from .research import TOOLS
from .run_store import new_id
from .snapshot_store import SnapshotError, SnapshotStore


class MeteredCase(Payload):
    case_id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")]
    title: Label
    timeout_ms: Annotated[int, Field(strict=True, ge=1000, le=3_600_000)] = 180_000
    research: RunInput

    @model_validator(mode="after")
    def fixed_repositories(self):
        if self.research.mode not in {None, "SPECIFIED"} or self.research.baseline_run_id is not None:
            raise ValueError("metered case requires specified-repository mode with no baseline")
        if not self.research.repositories or any(
            not re.fullmatch(r"[0-9a-f]{40}", item.ref) for item in self.research.repositories
        ):
            raise ValueError("all metered repositories must be fixed to full Git commit hashes")
        return self


class EmbeddedMeterServer(uvicorn.Server):
    def capture_signals(self):
        return nullcontext()


@asynccontextmanager
async def serve_meter(app):
    config = uvicorn.Config(app, host="127.0.0.1", lifespan="on", log_config=None,
                            access_log=False, timeout_graceful_shutdown=5)
    server = EmbeddedMeterServer(config)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("meter did not start")
                    await asyncio.sleep(0.01)
            yield origin
        finally:
            server.should_exit = True
            await task


def source_for_evidence(item):
    return {
        "repository": item["repo_identity"], "commit": item["commit_sha"], "path": item["path"],
        "start_line": item["start_line"], "end_line": item["end_line"],
    }


def normalize_report(report, gold):
    if not report:
        return []
    evidence = report["evidence"]
    claims = {}
    explicit = {item.id: {normalize(text) for text in item.assertions}
                for item in gold.checkpoints} if gold else {}
    for row in report["matrix"]:
        for cell in row["cells"].values():
            for claim in cell["claims"]:
                statement = claim["statement"]
                assertions = explicit.get(claim["rubric"], set())
                checkpoint = claim["rubric"] if normalize(statement) in assertions else None
                claims[claim["claim_id"]] = {
                    "id": claim["claim_id"], "checkpoint": checkpoint, "rubric": claim["rubric"],
                    "status": claim["status"], "statement": statement,
                    "citations": [source_for_evidence(evidence[key]) for key in claim["evidence_ids"]],
                }
    return list(claims.values())


def conditions(case, model, baseline_run_id=None):
    spec = case.research.spec("SPECIFIED")
    runtime_files = Path(__file__).parent
    # Bind the prompt-producing code and all run parameters except the ablation switch.
    runtime = fingerprint({
        path.name: path.read_text(encoding="utf-8") for path in sorted(runtime_files.glob("*.py"))
    })
    limits = {key: value for key, value in spec.items() if key != "context_strategy"}
    if baseline_run_id is not None:
        limits.update(baseline_run_id=baseline_run_id, context_strategy=spec["context_strategy"])
    return Conditions(
        model=model, effort="none", runtime_digest=runtime,
        prompt_digest=fingerprint(limits), rubric_digest=fingerprint(spec["rubric"]),
        tools_digest=fingerprint(TOOLS),
        snapshots_digest=fingerprint([(row.repo_identity, row.ref) for row in case.research.repositories]),
        price_book=case.research.price_book, budget_micro=case.research.budget_micro,
        token_limit=case.research.token_limit, timeout_ms=case.timeout_ms,
    )


async def execute_metered(case, variant, model, data_dir, *, gold=None, upstream_url,
                          remote_source=None, upstream_transport=None, baseline_run_id=None):
    if variant not in (*ABLATIONS, *REVIEWS) or (variant in REVIEWS) != bool(baseline_run_id):
        raise ValueError("cross-version variants require a shared baseline Run ID")
    if gold is not None and gold.case_id != case.case_id:
        raise ValueError("artifact and gold case IDs differ")
    if upstream_transport is None and not os.environ.get("API_KEY"):
        raise ValueError("API_KEY is unset in this process")
    upstream = httpx.URL(upstream_url)
    if upstream_transport is None and (upstream.scheme != "https" or upstream.username or upstream.password):
        raise ValueError("live metering requires an HTTPS upstream without embedded credentials")
    locked = conditions(case, model, baseline_run_id)
    probe = create_meter_app(upstream_url, price_book=locked.price_book, upstream_transport=upstream_transport)
    settings = {"background": False}
    if variant in ABLATIONS:
        settings["context_strategy"] = variant
    elif variant == "incremental":
        settings["baseline_run_id"] = baseline_run_id
    payload = case.research.model_copy(update=settings)
    started = monotonic_ns()
    run_id, report, telemetry, failure = None, None, {}, None
    async with serve_meter(probe) as origin:
        route = f"{origin}/meter/{case.case_id}/{variant}"
        async with open_harness(data_dir, remote_source=remote_source,
                                model_base_url=f"{route}/v1", model_name=model, model_effort=locked.effort) as harness:
            try:
                async with asyncio.timeout(case.timeout_ms / 1000):
                    if baseline_run_id:
                        baseline = harness.store.get(baseline_run_id)
                        if baseline["state"] not in {"DONE", "PARTIAL"}:
                            raise ValueError("cross-version comparison requires a sealed baseline report")
                        spec = baseline["research_spec"]
                        locked_spec = payload.spec("SPECIFIED")
                        if any(spec[key] != locked_spec[key] for key in ("mode", "goal", "rubric", "hard_constraints")):
                            raise ValueError("cross-version comparison must keep the baseline scope and rubric")
                        session_id = baseline["session_id"]
                    else:
                        session_id = harness.store.create_session()["session_id"]
                    run = await harness.create_run(session_id, payload)
                    run_id = run["run_id"]
                    while run["approval"] is not None:
                        approval = run["approval"]
                        await harness.decide(run_id, Decision(
                            approval_id=approval["approval_id"], subject_version=approval["subject_version"],
                            subject_hash=approval["subject_hash"], decision_id=new_id(),
                        ))
                        run = harness.store.get(run_id)
                    report = run["report"]
                    if run["state"] != "DONE":
                        failure = run["state"].lower()
                    if report:
                        for item in report["evidence"].values():
                            await asyncio.to_thread(harness.snapshots.reread_evidence, item)
            except TimeoutError:
                failure = "wall_timeout"
                await harness.close()
            except (SnapshotError, ModelError):
                failure = "proof_or_model_error"
            if run_id is not None:
                telemetry = harness.store.telemetry(run_id)
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.get(f"{route}/ledger")
            response.raise_for_status()
            ledger = response.json()
    duration_ms = (monotonic_ns() - started) // 1_000_000
    attempts = [
        {key: row[key] for key in ("hit_tokens", "miss_tokens", "output_tokens", "spent_micro")}
        | {"usage_known": row["usage_known"] is True}
        for row in ledger["attempts"]
    ]
    artifact = EvaluationArtifact.model_validate({
        "case_id": case.case_id, "variant": variant, "conditions": locked, "duration_ms": duration_ms,
        "claims": normalize_report(report, gold), "attempts": attempts, "failure": failure,
    })
    return {
        "artifact": artifact.model_dump(), "run_id": run_id, "report": report, "ledger": ledger,
        "telemetry": telemetry, "protocol_gate": evaluate_gate(ledger, reset_events=telemetry.get("resets", [])),
        "score": score(gold, artifact) if gold else None,
    }


async def probe_responses(upstream_url, model):
    """Three bounded live requests that use a fixed in-memory tool result."""
    key = os.environ.get("API_KEY")
    if not key:
        raise ValueError("API_KEY is unset in this process")
    upstream = httpx.URL(upstream_url)
    if upstream.scheme != "https" or upstream.username or upstream.password:
        raise ValueError("live metering requires an HTTPS upstream without embedded credentials")
    meter = create_meter_app(upstream_url, price_book=default_price_book())
    lookup = {
        "type": "function", "name": "fixture_lookup",
        "description": "Fetch a fixed test value",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    }
    failures = []
    async with serve_meter(meter) as origin:
        route = f"{origin}/meter/protocol-preflight/internal"
        async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
            async def attempt(history, *, tool=False):
                payload = {"model": model, "input": history, "max_output_tokens": 256,
                           "stream": True, "store": False}
                if tool:
                    payload.update(tools=[lookup], tool_choice={"type": "function", "name": "fixture_lookup"})
                else:
                    payload["tool_choice"] = "none"
                async with client.stream("POST", f"{route}/v1/responses", json=payload,
                                         headers={"Authorization": f"Bearer {key}"}) as response:
                    if response.is_error:
                        failures.append(f"upstream_http_{response.status_code}")
                        return None
                    async for event in sse_events(response):
                        if event.get("type") == "response.completed":
                            return event["response"].get("output")
                        if event.get("type") in {"response.failed", "response.incomplete", "error"}:
                            break
                    failures.append("incomplete_stream")
                    return None

            messages = [{"role": "user", "content": "Return one short acknowledgement."}]
            first = await attempt(messages)
            if first:
                history = [*messages, *first, {"role": "user", "content": "Call fixture_lookup once."}]
                second = await attempt(history, tool=True)
                calls = [item for item in second or [] if item.get("type") == "function_call"]
                if len(calls) == 1 and calls[0].get("name") == "fixture_lookup" and calls[0].get("call_id"):
                    await attempt([*history, *second, {"type": "function_call_output",
                                                       "call_id": calls[0]["call_id"], "output": "cobalt"}])
                else:
                    failures.append("fixture_lookup_not_emitted")
            ledger = (await client.get(f"{route}/ledger")).json()
    result = evaluate_gate(ledger)
    checks = result["checks"]
    return {
        "model": model, "checks": checks, "failures": failures, "ledger": ledger,
        "passed": all(checks[key] for key in ("no_tools", "streamed_tool_pair", "multi_turn")),
    }


def paired_order(cases, seed):
    ids = sorted(case.case_id for case in cases)
    require_unique(ids, "case ID")
    pairs = [{"case_id": case_id, "variant": variant} for case_id in ids for variant in ABLATIONS]
    Random(seed).shuffle(pairs)
    return {"seed": seed, "order": pairs}


def validate_gold(store, case, gold):
    if case.case_id != gold.case_id:
        raise ValueError("case and gold IDs differ")
    if {item.id for item in gold.checkpoints} - set(case.research.rubric):
        raise ValueError("gold uses checkpoints outside the locked rubric")
    fixed_revisions = {(item.repo_identity, item.ref) for item in case.research.repositories}
    refs, snapshots = [], {}
    for checkpoint in gold.checkpoints:
        for location in checkpoint.references:
            key = (location.repository, location.commit)
            if key not in fixed_revisions:
                raise ValueError("gold references a Snapshot outside the case")
            if key not in snapshots:
                snapshots[key] = store.import_snapshot(*key)
            exact = store.read(snapshots[key], location.path, location.start_line, location.end_line)
            if "sha256" not in exact:
                raise ValueError(f"gold reference is unreadable: {location.path}")
            refs.append({"checkpoint": checkpoint.id, **location.model_dump(), "sha256": exact["sha256"]})
    return {"case_id": case.case_id, "references": refs}


async def run_batch(cases, gold_dir, data_dir, job_id, seed, model, *, upstream_url,
                    remote_source=None, upstream_transport=None):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}", job_id):
        raise ValueError("invalid evaluation job ID")
    if upstream_transport is None and not os.environ.get("API_KEY"):
        raise ValueError("API_KEY is unset in this process")
    schedule = paired_order(cases, seed)
    by_case = {case.case_id: case for case in cases}
    gold = {key: GoldCase.model_validate_json((gold_dir / f"{key}.json").read_bytes()) for key in by_case}
    directory = data_dir.resolve() / "eval-artifacts"
    if directory.resolve() != directory or (directory / job_id).exists():
        raise ValueError("evaluation output must be a new project-local directory")

    store = SnapshotStore(data_dir, remote_source)
    for case in cases:
        for source in case.research.repositories:
            await asyncio.to_thread(store.import_snapshot, source.repo_identity, source.ref)
        await asyncio.to_thread(validate_gold, store, case, gold[case.case_id])

    destination = directory / job_id
    destination.mkdir(parents=True)
    with (destination / "schedule.json").open("x", encoding="utf-8") as stream:
        json.dump(schedule, stream)
    artifacts = []
    for pair in schedule["order"]:
        case_id, variant = pair["case_id"], pair["variant"]
        result = await execute_metered(
            by_case[case_id], variant, model, data_dir, gold=gold[case_id], upstream_url=upstream_url,
            remote_source=remote_source, upstream_transport=upstream_transport,
        )
        path = destination / f"{case_id}--{variant}.json"
        pending = path.with_suffix(".tmp")
        with pending.open("x", encoding="utf-8") as stream:
            json.dump(result, stream)
        pending.rename(path)
        artifacts.append(path)
    report = aggregate(gold_dir, artifacts)
    with (destination / "report.json").open("x", encoding="utf-8") as stream:
        json.dump(report, stream)
    return {"job_id": job_id, "artifacts_directory": str(destination), **schedule, "report": report}
