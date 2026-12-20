import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import ValidationError

from .contracts import Settings
from .contracts import Conflict, Decision, FollowUpInput, RunInput, SessionInput, SpecUpdate
from .discovery import GitHubDiscovery, github_client
from .followup import FollowUpLedger, ask_followup
from .harness import Harness
from .model_client import BudgetExhausted, ModelClient, ModelError
from .run_store import RunStore, encode
from .snapshot_store import RemoteSource, SnapshotError, SnapshotStore
from .storage_janitor import DEFAULT_MAX_STORAGE_BYTES, StorageJanitor, own_storage


@asynccontextmanager
async def open_harness(data_dir, remote_source=None, model_transport=None, github_transport=None,
                       *, max_storage_bytes=None, model_base_url=None, model_name=None, model_effort=None):
    if max_storage_bytes is None:
        max_storage_bytes = int(os.environ.get("MAX_STORAGE_BYTES", DEFAULT_MAX_STORAGE_BYTES))
    key = os.environ.get("API_KEY")
    with own_storage(data_dir):
        store = RunStore(data_dir)
        snapshots = SnapshotStore(data_dir, remote_source)
        janitor = StorageJanitor(store, snapshots, max_storage_bytes)
        async with httpx.AsyncClient(
            base_url=(model_base_url or os.environ.get("BASE_URL") or "https://api.deepseek.com/v1").rstrip("/") + "/",
            headers={"Authorization": f"Bearer {key}"} if key else {},
            timeout=httpx.Timeout(60), transport=model_transport, trust_env=model_base_url is None,
        ) as upstream, github_client(github_transport) as github:
            model = ModelClient(upstream, store, model_name or os.environ.get("MODEL", "deepseek-flash"), model_effort)
            harness = Harness(store, snapshots, model, GitHubDiscovery(github), janitor)
            jobs = store.recover()
            FollowUpLedger.recover(store)
            await harness.maintain_storage()
            stopping = asyncio.Event()
            recovery = asyncio.create_task(harness.resume_all(jobs, stopping))
            try:
                yield harness
            finally:
                stopping.set()
                await harness.close()
                await recovery


def create_app(
    data_dir: Path = Path(".data"), *, remote_source: RemoteSource | None = None,
    model_transport: httpx.AsyncBaseTransport | None = None,
    github_transport: httpx.AsyncBaseTransport | None = None,
    max_storage_bytes: int | None = None,
    heartbeat_seconds: float = 15,
    static_dir: Path | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        async with open_harness(data_dir, remote_source, model_transport, github_transport,
                                max_storage_bytes=max_storage_bytes) as harness:
            app.state.harness = harness
            yield

    app = FastAPI(lifespan=lifespan)
    app.state.closing = asyncio.Event()

    @app.exception_handler(KeyError)
    async def missing(request: Request, error: KeyError):
        return JSONResponse({"detail": "Session or Run not found"}, status_code=404)

    @app.exception_handler(Conflict)
    async def conflict(request: Request, error: Conflict):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.get("/settings")
    async def settings(request: Request):
        return request.app.state.harness.store.settings()

    @app.put("/settings")
    async def update_settings(request: Request, payload: Settings):
        return request.app.state.harness.store.settings(payload)

    @app.post("/sessions", status_code=201)
    async def create_session(request: Request, payload: SessionInput | None = None):
        return request.app.state.harness.store.create_session(payload.mode if payload else "SPECIFIED")

    @app.post("/sessions/{session_id}/runs", status_code=201)
    async def create_run(request: Request, session_id: str, payload: RunInput):
        try:
            return await request.app.state.harness.create_run(session_id, payload)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.patch("/runs/{run_id}/spec")
    async def revise_spec(request: Request, run_id: str, payload: SpecUpdate):
        return await revise(request, run_id, payload, "ResearchSpec")

    @app.patch("/runs/{run_id}/plan")
    async def revise_plan(request: Request, run_id: str, payload: SpecUpdate):
        return await revise(request, run_id, payload, "ResearchPlan")

    async def revise(request, run_id, payload, subject):
        try:
            return await request.app.state.harness.revise_draft(run_id, payload, subject)
        except (ValidationError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except BudgetExhausted as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ModelError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/runs/{run_id}")
    async def get_run(request: Request, run_id: str):
        return request.app.state.harness.store.get(run_id)

    @app.get("/runs/{run_id}/events")
    async def events(request: Request, run_id: str, after: int = Query(default=0, ge=0, le=2**63 - 1),
                     limit: int | None = Query(default=None, ge=1, le=1000)):
        return request.app.state.harness.store.event_batch(run_id, after, limit or -1)[0]

    @app.get("/runs/{run_id}/events/stream")
    async def stream_events(request: Request, run_id: str,
                            after: int = Query(default=0, ge=0, le=2**63 - 1),
                            last_event_id: int | None = Header(default=None, ge=0, le=2**63 - 1)):
        store = request.app.state.harness.store
        cursor = after if last_event_id is None else last_event_id
        batch_size = 128
        first_batch = store.event_batch(run_id, cursor, batch_size)

        async def stream():
            loop = asyncio.get_running_loop()
            next_heartbeat = loop.time() + heartbeat_seconds
            current = cursor
            batch, terminal = first_batch
            while not request.app.state.closing.is_set():
                for event in batch:
                    current = event["seq"]
                    yield f"id: {current}\nevent: {event['type']}\ndata: {encode(event)}\n\n"
                    next_heartbeat = loop.time() + heartbeat_seconds
                if len(batch) < batch_size:
                    if terminal:
                        return
                    if loop.time() >= next_heartbeat:
                        yield ": heartbeat\n\n"
                        next_heartbeat = loop.time() + heartbeat_seconds
                    await asyncio.sleep(min(0.1, heartbeat_seconds))
                batch, terminal = store.event_batch(run_id, current, batch_size)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/runs/{run_id}/telemetry")
    async def telemetry(request: Request, run_id: str):
        return request.app.state.harness.store.telemetry(run_id)

    @app.get("/runs/{run_id}/followups")
    async def followups(request: Request, run_id: str):
        return request.app.state.harness.store.followups(run_id)

    @app.post("/runs/{run_id}/followups", status_code=201)
    async def followup(request: Request, run_id: str, payload: FollowUpInput):
        harness = request.app.state.harness
        try:
            return await ask_followup(harness.store, harness.snapshots, harness.model, run_id, payload)
        except BudgetExhausted as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ModelError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/runs/{run_id}/evidence/{evidence_id}")
    def evidence_source(request: Request, run_id: str, evidence_id: str,
                        before: int = Query(default=20, ge=0, le=20),
                        after: int = Query(default=20, ge=0, le=20)):
        harness = request.app.state.harness
        evidence = harness.store.get_evidence(run_id, evidence_id)
        if evidence is None:
            raise HTTPException(status_code=404, detail="Evidence not found in this Run")
        try:
            return harness.snapshots.evidence_context(evidence, before, after)
        except SnapshotError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/runs/{run_id}/decisions")
    async def decide(request: Request, run_id: str, payload: Decision):
        return await request.app.state.harness.decide(run_id, payload)

    @app.post("/runs/{run_id}/stop")
    async def stop(request: Request, run_id: str):
        return await request.app.state.harness.control(run_id, "stop")

    @app.post("/runs/{run_id}/cancel")
    async def cancel(request: Request, run_id: str):
        return await request.app.state.harness.control(run_id, "cancel")

    if static_dir is not None:
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="workbench")
    return app
