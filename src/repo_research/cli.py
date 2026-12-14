import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import httpx
from pydantic import ValidationError
import uvicorn

from .app import create_app, open_harness
from .cache_check import check_cache
from .contracts import Conflict, Decision, FollowUpInput, PriceBook, RunInput
from .eval_gold import GoldSeed, calibrate_gold
from .eval_workspace import ExportManifest, audit_workspace, export_workspace, release_workspace
from .eval_protocol import evaluate_gate
from .eval_run import MeteredCase, execute_metered, paired_order, probe_responses, run_batch, validate_gold
from .evaluation import ABLATIONS, REVIEWS, BlindJudgments, GoldCase, aggregate, apply_review, load_artifact, score
from .followup import ask_followup
from .model_client import ModelError
from .meter_proxy import DEFAULT_UPSTREAM, create_meter_app
from .run_store import new_id
from .snapshot_store import SnapshotError, SnapshotStore


EXIT_CODES = {"DONE": 0, "PARTIAL": 3, "FAILED": 1}


class WorkbenchServer(uvicorn.Server):
    async def shutdown(self, sockets=None):
        # Close SSE before Uvicorn waits for active connections to drain.
        self.config.app.state.closing.set()
        await super().shutdown(sockets)


async def run_headless(payload, data_dir, remote_source, model_transport, github_transport=None, session_id=None):
    async with open_harness(data_dir, remote_source, model_transport, github_transport) as harness:
        if session_id is None:
            session_id = (harness.store.get(payload.baseline_run_id)["session_id"] if payload.baseline_run_id
                          else harness.store.create_session()["session_id"])
        run = await harness.create_run(session_id, payload.model_copy(update={"background": False}))
        while run["approval"] is not None:
            approval = run["approval"]
            decision = Decision(
                approval_id=approval["approval_id"],
                subject_version=approval["subject_version"],
                subject_hash=approval["subject_hash"],
                decision_id=new_id(),
            )
            await harness.decide(run["run_id"], decision)
            run = harness.store.get(run["run_id"])
        return {**run["report"], "session_id": run["session_id"], "budget": run["budget"]}


async def followup_headless(run_id, payload, data_dir, remote_source, model_transport, github_transport):
    async with open_harness(data_dir, remote_source, model_transport, github_transport) as harness:
        return await ask_followup(harness.store, harness.snapshots, harness.model, run_id, payload)


def workbench_assets(web_dir):
    dist = web_dir / "dist"
    if not (dist / "index.html").is_file():
        pnpm = shutil.which("pnpm.cmd" if os.name == "nt" else "pnpm")
        if not pnpm or not (web_dir / "package.json").is_file():
            raise ValueError("run from the project root with pnpm available, or supply --web-dir")
        subprocess.run([pnpm, "run", "build"], cwd=web_dir, stdin=subprocess.DEVNULL, check=True)
        if not (dist / "index.html").is_file():
            raise ValueError("workbench build did not produce dist/index.html")
    return dist


def main(argv=None, *, data_dir=Path(".data"), remote_source=None, model_transport=None,
         stdin=None, stdout=None, stderr=None, cache_transport=None,
         github_transport: httpx.AsyncBaseTransport | None = None):
    parser = argparse.ArgumentParser(prog="python -m repo_research")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="approve and execute a JSON research payload")
    run.add_argument("payload", help="UTF-8 JSON file or - for standard input")
    run.add_argument("--session-id", help="existing Session ID")
    followup = commands.add_parser("followup", help="ask a read-only question of a sealed Run")
    followup.add_argument("run_id")
    followup.add_argument("question")
    followup.add_argument("--budget-micro", type=int)
    followup.add_argument("--token-limit", type=int)
    serve = commands.add_parser("serve", help="start the local HTTP application")
    serve.add_argument("--port", type=int, default=8000)
    workbench = commands.add_parser("workbench", help="serve the API and built workbench on the loopback interface")
    workbench.add_argument("--port", type=int, default=8000)
    workbench.add_argument("--web-dir", type=Path, default=Path("web"))
    workbench.add_argument("--data-dir", type=Path, default=data_dir)
    meter = commands.add_parser("meter-serve", help="start the local transparent metering proxy")
    meter.add_argument("--port", type=int, default=8001)
    meter.add_argument("--upstream-url", default=os.environ.get("BASE_URL") or DEFAULT_UPSTREAM,
                       help="upstream API base including /v1")
    meter.add_argument("--price-book", type=Path, help="JSON file with the default locked PriceBook")
    cache = commands.add_parser("cache-check", help="measure controlled append, rewrite and reset histories")
    cache.add_argument("--proxy-url", default="http://127.0.0.1:8001")
    cache.add_argument("--eval-case-id", help="fresh evaluation case ID (generated by default)")
    cache.add_argument("--harness-id", default="cache-check")
    cache.add_argument("--model", default=os.environ.get("MODEL") or "deepseek-flash")
    evaluation = commands.add_parser("eval", help="score evaluation artifacts and aggregate paired results")
    evaluation_commands = evaluation.add_subparsers(dest="eval_command", required=True)
    scoring = evaluation_commands.add_parser("score", help="score one artifact against its structured gold case")
    scoring.add_argument("gold", type=Path)
    scoring.add_argument("artifact", type=Path)
    reviewing = evaluation_commands.add_parser("review", help="merge blind reviewer checkpoint labels")
    reviewing.add_argument("gold", type=Path)
    reviewing.add_argument("artifact", type=Path)
    reviewing.add_argument("judgments", type=Path)
    aggregation = evaluation_commands.add_parser("report", help="aggregate comparable paired artifacts")
    aggregation.add_argument("gold_dir", type=Path)
    aggregation.add_argument("artifacts", type=Path, nargs="+")
    exporting = evaluation_commands.add_parser("export", help="export and lock fixed Git snapshots on Windows")
    exporting.add_argument("manifest", type=Path)
    exporting.add_argument("workspace")
    auditing = evaluation_commands.add_parser("audit", help="verify the exported workspace tree digest")
    auditing.add_argument("workspace")
    releasing = evaluation_commands.add_parser("release", help="unlock a workspace for local cleanup")
    releasing.add_argument("workspace")
    gating = evaluation_commands.add_parser("gate", help="verify observed protocol paths from a meter ledger")
    gating.add_argument("ledger", type=Path)
    gating.add_argument("--telemetry", type=Path)
    metered = evaluation_commands.add_parser("run", help="run a fixed-revision internal case through the meter")
    metered.add_argument("case", type=Path)
    metered.add_argument("--gold", type=Path)
    metered.add_argument("--variant", choices=(*ABLATIONS, *REVIEWS), default="offload_reset")
    metered.add_argument("--baseline-run-id")
    metered.add_argument("--model", default=os.environ.get("MODEL") or "deepseek-flash")
    ordering = evaluation_commands.add_parser("order", help="produce a reproducible randomized paired schedule")
    ordering.add_argument("--seed", type=int, required=True)
    ordering.add_argument("cases", type=Path, nargs="+")
    batch = evaluation_commands.add_parser("batch", help="run a paired ablation batch and write its report")
    batch.add_argument("job_id")
    batch.add_argument("gold_dir", type=Path)
    batch.add_argument("cases", type=Path, nargs="+")
    batch.add_argument("--seed", type=int, required=True)
    batch.add_argument("--model", default=os.environ.get("MODEL") or "deepseek-flash")
    validating = evaluation_commands.add_parser("validate-gold", help="reread gold evidence on pinned Git Snapshots")
    validating.add_argument("case", type=Path)
    validating.add_argument("gold", type=Path)
    calibrating = evaluation_commands.add_parser("calibrate-gold", help="resolve reviewed source anchors to exact lines")
    calibrating.add_argument("case", type=Path)
    calibrating.add_argument("seed", type=Path)
    probing = evaluation_commands.add_parser("probe", help="verify bounded live Responses requests through the meter")
    probing.add_argument("--model", default=os.environ.get("MODEL") or "deepseek-flash")
    args = parser.parse_args(argv)
    if args.command == "serve":
        uvicorn.run(create_app(data_dir, remote_source=remote_source, model_transport=model_transport,
                               github_transport=github_transport),
                    host="127.0.0.1", port=args.port)
        return 0

    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    if args.command == "eval":
        status = 0
        try:
            if args.eval_command == "score":
                result = score(GoldCase.model_validate_json(args.gold.read_bytes()),
                               load_artifact(args.artifact))
            elif args.eval_command == "review":
                result = apply_review(GoldCase.model_validate_json(args.gold.read_bytes()),
                                      load_artifact(args.artifact),
                                      BlindJudgments.model_validate_json(args.judgments.read_bytes()))
            elif args.eval_command == "report":
                result = aggregate(args.gold_dir, args.artifacts)
            elif args.eval_command == "export":
                manifest = ExportManifest.model_validate_json(args.manifest.read_bytes())
                result = export_workspace(SnapshotStore(data_dir, remote_source), data_dir, args.workspace, manifest)
            elif args.eval_command == "audit":
                result = audit_workspace(data_dir, args.workspace)
                status = 0 if result["unchanged"] else 1
            elif args.eval_command == "release":
                result = release_workspace(data_dir, args.workspace)
            elif args.eval_command == "run":
                case = MeteredCase.model_validate_json(args.case.read_bytes())
                gold = GoldCase.model_validate_json(args.gold.read_bytes()) if args.gold else None
                result = asyncio.run(execute_metered(
                    case, args.variant, args.model, data_dir, gold=gold, remote_source=remote_source,
                    upstream_url=os.environ.get("BASE_URL") or DEFAULT_UPSTREAM,
                    upstream_transport=model_transport, baseline_run_id=args.baseline_run_id,
                ))
                status = 1 if result["artifact"]["failure"] else 0
            elif args.eval_command == "order":
                result = paired_order([MeteredCase.model_validate_json(path.read_bytes()) for path in args.cases],
                                      args.seed)
            elif args.eval_command == "batch":
                cases = [MeteredCase.model_validate_json(path.read_bytes()) for path in args.cases]
                result = asyncio.run(run_batch(
                    cases, args.gold_dir, data_dir, args.job_id, args.seed, args.model,
                    upstream_url=os.environ.get("BASE_URL") or DEFAULT_UPSTREAM,
                    remote_source=remote_source, upstream_transport=model_transport,
                ))
                status = 1 if any(group["failures"] for group in result["report"]["variants"].values()) else 0
            elif args.eval_command == "validate-gold":
                result = validate_gold(SnapshotStore(data_dir, remote_source),
                                       MeteredCase.model_validate_json(args.case.read_bytes()),
                                       GoldCase.model_validate_json(args.gold.read_bytes()))
            elif args.eval_command == "calibrate-gold":
                result = calibrate_gold(SnapshotStore(data_dir, remote_source),
                                        MeteredCase.model_validate_json(args.case.read_bytes()),
                                        GoldSeed.model_validate_json(args.seed.read_bytes())).model_dump()
            elif args.eval_command == "probe":
                result = asyncio.run(probe_responses(os.environ.get("BASE_URL") or DEFAULT_UPSTREAM, args.model))
                status = 0 if result["passed"] else 1
            else:
                telemetry = json.loads(args.telemetry.read_bytes()) if args.telemetry else {}
                result = evaluate_gate(json.loads(args.ledger.read_bytes()), reset_events=telemetry.get("resets", []))
                status = 0 if result["passed"] else 1
        except (KeyError, OSError, RuntimeError, SnapshotError, ValueError, httpx.HTTPError) as exc:
            print(str(exc), file=err)
            return 2
        print(json.dumps(result, ensure_ascii=True, separators=(",", ":")), file=out)
        return status
    if args.command == "workbench":
        try:
            dist = workbench_assets(args.web_dir)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            print(str(exc), file=err)
            return 2
        app = create_app(args.data_dir, remote_source=remote_source, model_transport=model_transport,
                         github_transport=github_transport, static_dir=dist)
        server = WorkbenchServer(uvicorn.Config(
            app, host="127.0.0.1", port=args.port, timeout_graceful_shutdown=5,
        ))
        try:
            server.run()
        except KeyboardInterrupt:
            pass
        return 0 if server.started else 1
    if args.command == "followup":
        try:
            payload = FollowUpInput.model_validate({
                key: getattr(args, key) for key in FollowUpInput.model_fields if getattr(args, key) is not None
            })
            answer = asyncio.run(followup_headless(
                args.run_id, payload, data_dir, remote_source, model_transport, github_transport,
            ))
        except (Conflict, KeyError, ModelError, ValueError) as exc:
            print(str(exc), file=err)
            return 2
        print(json.dumps(answer, ensure_ascii=True, separators=(",", ":")), file=out)
        return 0
    if args.command == "meter-serve":
        try:
            price = PriceBook.model_validate_json(args.price_book.read_bytes()) if args.price_book else None
            proxy = create_meter_app(args.upstream_url, price_book=price, upstream_transport=model_transport)
        except (OSError, ValueError, httpx.InvalidURL) as exc:
            print(str(exc), file=err)
            return 2
        uvicorn.run(proxy, host="127.0.0.1", port=args.port)
        return 0
    if args.command == "cache-check":
        try:
            report = asyncio.run(check_cache(
                args.proxy_url, args.eval_case_id or new_id(), args.harness_id, args.model,
                api_key=os.environ.get("API_KEY"), transport=cache_transport,
            ))
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            print(str(exc), file=err)
            return 2
        print(json.dumps(report, ensure_ascii=True, separators=(",", ":")), file=out)
        return 0 if report["complete"] else 1

    source = stdin if stdin is not None else sys.stdin.buffer
    try:
        raw = source.read() if args.payload == "-" else Path(args.payload).read_bytes()
        payload = RunInput.model_validate_json(raw)
    except (OSError, ValidationError) as exc:
        print(str(exc), file=err)
        return 2
    try:
        report = asyncio.run(run_headless(payload, data_dir, remote_source, model_transport, github_transport,
                                          session_id=args.session_id))
    except (Conflict, KeyError, ValueError) as exc:
        print(str(exc), file=err)
        return 2
    # ASCII transport keeps redirected output portable across Windows code pages.
    print(json.dumps(report, ensure_ascii=True, separators=(",", ":")), file=out)
    return EXIT_CODES[report["state"]]
