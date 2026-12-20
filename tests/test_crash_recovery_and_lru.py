import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep

import httpx
import pytest
from fastapi.testclient import TestClient

from repo_research.app import create_app
from repo_research.contracts import Decision, RunInput
from repo_research.model_client import ModelClient
from repo_research.run_store import RunStore, StaleGeneration, encode
from repo_research.snapshot_store import SnapshotStore
from test_app import review_response, completed, create_run, decide, skim_message, structured_message
from test_search_proof import call, finish, tool_results


def store_run(store, mode="SPECIFIED"):
    session = store.create_session(mode)
    inputs = {
        "budget_micro": 1000, "token_limit": 10_000, "verify_floor_micro": 0, "synthesize_floor_micro": 0,
        "price_book": {"version": "test", "p_hit": 100_000, "p_miss": 200_000, "p_out": 300_000},
    }
    if mode == "SPECIFIED":
        inputs.update(repositories=[{"repo_identity": "example/project", "ref": "main"}],
                      rubric=["architecture"])
    return store.create_run(session["session_id"], RunInput.model_validate(inputs))


def accept(store, run):
    approval = run["approval"]
    store.accept(run["run_id"], Decision(
        **{key: approval[key] for key in ("approval_id", "subject_version", "subject_hash")},
        decision_id=approval["subject"],
    ))


@pytest.mark.asyncio
async def test_reclaimed_worker_rejects_late_writes(data_dir):
    store = RunStore(data_dir)
    run = store_run(store)
    run_id = run["run_id"]
    accept(store, run)
    worker = "worker"
    snapshot = {"snapshot_id": worker}
    skim = store.start_worker(run_id, snapshot, [])
    assert skim == 1
    store.finish_worker(run_id, worker, "SKIMMED", generation=skim)
    store.set_plan(run_id, {"rubric": ["architecture"]})
    accept(store, store.get(run_id))
    initial = [{"role": "system", "content": "Research"}, {"role": "user", "content": "{}"}]
    old = store.start_research(run_id, worker, initial)
    assert old == 2
    received = asyncio.Event()
    release = asyncio.Event()

    async def respond(request):
        received.set()
        await release.wait()
        return httpx.Response(200, text=completed(finish()))

    async with httpx.AsyncClient(base_url="http://fixture/v1/", transport=httpx.MockTransport(respond)) as upstream:
        model = ModelClient(upstream, store, "fixture")
        pending = asyncio.create_task(model.request(run_id, worker, generation=old, max_output=11))
        await asyncio.wait_for(received.wait(), timeout=2)
        job, = store.recover()
        assert job["generations"] == {worker: 3}
        before = store.get(run_id)["budget"]
        events = store.events(run_id)
        release.set()
        with pytest.raises(StaleGeneration):
            await pending
    attempt, = [event["attempt_id"] for event in events if event["type"] == "ATTEMPT_RESERVED"]

    for write in (
        lambda: store.reserve(run_id, worker, 15, 11, generation=old),
        lambda: store.settle(run_id, attempt, None, 0, generation=old),
        lambda: store.commit_turn(run_id, worker, "RESEARCH", finish(), generation=old),
        lambda: store.mint(run_id, worker, "RESEARCH", {}, generation=old),
        lambda: store.record_claim(run_id, worker, "RESEARCH", {}, generation=old),
        lambda: store.reset_context(run_id, worker, 0, 0, {}, {}, [], initial, "hard_limit", generation=old),
        lambda: store.finish_worker(run_id, worker, "DEEP_COMPLETE", generation=old),
    ):
        with pytest.raises(StaleGeneration):
            write()
    assert store.get(run_id)["budget"] == before
    assert store.events(run_id) == events
    assert store.history(run_id, worker) == initial
    assert store.worker_progress(run_id, worker)["state"] == "RESEARCH"


@pytest.mark.parametrize(("waiting", "output", "cost", "billed_output"), [
    ("WAIT_SPEC", 0, 5, 6),
    ("WAIT_PLAN", 13, 7, 13),
])
def test_recovery_keeps_pending_approval_and_releases_reservations(data_dir, waiting, output, cost, billed_output):
    store = RunStore(data_dir)
    run = store_run(store, "DISCOVERY" if waiting == "WAIT_SPEC" else "SPECIFIED")
    run_id = run["run_id"]
    if waiting == "WAIT_SPEC":
        worker, generation, _ = store.begin_clarification(run_id, 1, {"role": "system"}, "More details")
    else:
        accept(store, run)
        worker = "skim"
        generation = store.start_worker(run_id, {"snapshot_id": worker}, [])
    attempt = store.reserve(run_id, worker, 15, 11, generation=generation)
    store.observe_output(run_id, attempt, output, generation=generation)
    if waiting == "WAIT_PLAN":
        store.finish_worker(run_id, worker, "SKIMMED", generation=generation)
        store.set_plan(run_id, {"snapshots": []})
    approval = store.get(run_id)["approval"]

    with TestClient(create_app(data_dir)) as client:
        recovered = client.get(f"/runs/{run_id}").json()
        assert recovered["state"] == waiting and recovered["approval"] == approval
        assert recovered["budget"]["spent_micro"] == cost
        assert recovered["budget"]["reserved_micro"] == recovered["budget"]["reserved_tokens"] == 0
        events = client.get(f"/runs/{run_id}/events").json()
        settled, = [event for event in events if event["type"] == "ATTEMPT_USAGE_UNKNOWN"]
        assert settled["usage"] == {"known": False, "hit_tokens": 0, "miss_tokens": 15,
                                    "output_tokens": billed_output}
    with TestClient(create_app(data_dir)) as client:
        assert client.get(f"/runs/{run_id}").json() == recovered
        assert client.get(f"/runs/{run_id}/events").json() == events


def test_discovery_recovery_preserves_finished_anchor_without_github_metadata(data_dir, remote):
    bare, commit = remote
    store = RunStore(data_dir)
    session = store.create_session("BENCHMARK")
    run = store.create_run(session["session_id"], RunInput.model_validate({
        "goal": "Compare queues", "queries": ["queue"],
        "rubric": [{"id": "architecture", "kind": "COMPARISON"}],
        "anchor": {"source_kind": "GITHUB", "repo_identity": "example/anchor"},
        "budget_micro": 1000, "token_limit": 10_000, "verify_floor_micro": 0, "synthesize_floor_micro": 0,
    }))
    accept(store, run)
    run_id = run["run_id"]
    snapshot = SnapshotStore(data_dir, lambda _: str(bare)).import_snapshot("example/anchor", commit)
    source = store.get(run_id)["research_spec"]["anchor"]
    store.bind_snapshot(run_id, encode(source), snapshot)
    generation = store.start_worker(run_id, snapshot.public(), [], "DISCOVER")
    completed_profile = {"positioning": "Queue", "queries": ["queue patterns"]}
    store.finish_worker(run_id, snapshot.snapshot_id, "SKIMMED", generation=generation,
                        result={"status": "SKIMMED", "skim": completed_profile})

    def no_model(request):
        raise AssertionError("completed Anchor profile must be reused")

    with TestClient(create_app(
        data_dir, model_transport=httpx.MockTransport(no_model),
        github_transport=httpx.MockTransport(lambda _: httpx.Response(503)),
    )) as client:
        deadline = monotonic() + 10
        while monotonic() < deadline:
            resumed = client.get(f"/runs/{run_id}").json()
            if resumed["state"] == "WAIT_PLAN":
                break
            sleep(0.02)
        assert resumed["state"] == "WAIT_PLAN"
        anchor, = resumed["approval"]["body"]["snapshots"]
        assert anchor["snapshot_id"] == snapshot.snapshot_id and anchor["skim"] == completed_profile


class InterruptedStream(httpx.AsyncByteStream):
    def __init__(self, marker, history):
        self.marker = marker
        self.history = history

    async def __aiter__(self):
        yield b'data: {"type":"response.output_text.delta","delta":"' + b"x" * 700 + b'"}\n\n'
        pending = self.marker.with_suffix(".tmp")
        pending.write_text(json.dumps(self.history), encoding="utf-8")
        pending.replace(self.marker)
        await asyncio.Event().wait()


def crash_service(data, bare, commit, phase):
    requests = []

    async def respond(request):
        body = json.loads(request.content)
        history = body["input"]
        packet = json.loads(history[1]["content"])
        stage = body.get("text", {}).get("format", {}).get("name")
        if stage == "skim":
            assert phase == "crash"
            output = [skim_message(packet["files"][0]["evidence_id"])]
        elif stage in {"claim_review", "synthesis", "verdict_review"}:
            assert phase == "resume"
            value = {"verdicts": []} if stage == "synthesis" else {"status": "SUPPORTED", "review_notes": "Supported"}
            output = [structured_message(value, message_id=stage)]
        else:
            identity = packet["repository_data"]["snapshot"]["repo_identity"]
            requests.append(identity)
            results = tool_results(body)
            if phase != "crash":
                assert phase == "resume" and identity == "example/second"
                assert history == json.loads((data / "blocked.json").read_text("utf-8"))
                assert packet["checkpoint"]["summary"] == "Before the crash."
                assert "after-checkpoint" in results
                output = finish()
            elif identity == "example/first":
                output = finish()
            elif not body.get("tools"):
                assert body["text"]["format"]["name"] == "checkpoint"
                output = finish()
                output[0]["content"][0]["text"] = '{"summary":"Before the crash.","open_questions":[]}'
            elif "checkpoint" in packet:
                if "after-checkpoint" in results:
                    return httpx.Response(200, stream=InterruptedStream(data / "blocked.json", history))
                output = [call("after-checkpoint", "list")]
            elif not results:
                output = [call(f"large-{i}", "read", path="module.py", start_line=26, end_line=26)
                          for i in range(2)]
            else:
                output = [call("before-checkpoint", "read", path="module.py", start_line=2, end_line=2)]
        return httpx.Response(200, text=completed(output))

    with TestClient(create_app(data, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        if phase == "crash":
            run = create_run(client, repositories=[
                {"repo_identity": "example/first", "ref": commit},
                {"repo_identity": "example/second", "ref": commit},
            ], soft_token_limit=4000, max_deep_turns=30, budget_micro=500_000, token_limit=500_000,
                price_book={"version": "recovery", "p_hit": 4_000_000, "p_miss": 0, "p_out": 1000})
            assert decide(client, run, "spec").status_code == 200
            run_id = run["run_id"]
            (data / "run-id").write_text(run_id, encoding="utf-8")
            store = client.app.state.harness.store
            with store.transaction() as db:
                for _ in range(305):
                    store._event(db, run_id, "TASK_READY", phase="SKIM", arguments="private-fixture-marker")
            decide(client, client.get(f"/runs/{run_id}").json(), "plan")
            raise AssertionError("interrupted stream returned")
        run_id = (data / "run-id").read_text("utf-8")
        deadline = monotonic() + 10
        while monotonic() < deadline:
            run = client.get(f"/runs/{run_id}").json()
            if run["state"] in {"DONE", "PARTIAL", "FAILED"}:
                break
            sleep(0.02)
        events = client.get(f"/runs/{run_id}/events").json()
        first = client.get(f"/runs/{run_id}/events?limit=300").json()
        stream = client.get(f"/runs/{run_id}/events/stream", headers={"Last-Event-ID": str(first[-1]["seq"])})
        tail = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
        assert len(first) == 300 and first + tail == events
        telemetry = client.get(f"/runs/{run_id}/telemetry").json()
        assert "private-fixture-marker" not in json.dumps([events, telemetry])
        assert len({a["attempt_id"] for a in telemetry["attempts"]}) == len(telemetry["attempts"])
        assert sum(a["spent_micro"] for a in telemetry["attempts"]) == run["budget"]["spent_micro"]
        print(json.dumps({"run": run, "events": events, "requests": requests}))


def test_killed_service_resumes_checkpoint_and_settles_only_once(data_dir, remote):
    bare, commit = remote
    worktree = Path(__file__).resolve().parents[1]
    env = os.environ | {"PYTHONPATH": str(worktree / "src")}
    command = [sys.executable, __file__, str(data_dir), str(bare), commit]

    with subprocess.Popen([*command, "crash"], cwd=worktree, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        try:
            deadline = monotonic() + 90
            marker = data_dir / "blocked.json"
            while not marker.exists() and child.poll() is None and monotonic() < deadline:
                sleep(0.02)
            if child.poll() is not None:
                raise AssertionError(child.communicate()[1].decode(errors="replace"))
            assert marker.exists(), "child did not reach the streamed response"
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=10)

    def restart(phase):
        child = subprocess.run([*command, phase], cwd=worktree, env=env, capture_output=True, timeout=30)
        assert child.returncode == 0, child.stderr.decode(errors="replace")
        result = json.loads(child.stdout)
        assert result["run"]["state"] in {"DONE", "PARTIAL", "FAILED"}, child.stderr.decode(errors="replace")
        return result

    resumed = restart("resume")
    run, events = resumed["run"], resumed["events"]
    assert run["state"] == "DONE"
    assert resumed["requests"] == ["example/second"]
    # Twelve completed calls cost 9 each (including synthesis + verdict review), plus 1 for the interrupted stream.
    assert run["budget"]["spent_micro"] == 109
    assert run["budget"]["reserved_micro"] == run["budget"]["reserved_tokens"] == 0
    first, second = [row["snapshot"]["snapshot_id"] for row in run["report"]["matrix"]]
    first_claim, = run["report"]["matrix"][0]["cells"]["architecture"]["claims"]
    assert first_claim["statement"] == "Python project"
    first_evidence, = first_claim["evidence_ids"]
    assert run["report"]["evidence"][first_evidence]["text"] == "hello\r\n"
    finished = [event for event in events if event.get("state") == "DEEP_COMPLETE"]
    assert [(event["worker_id"], event["generation"]) for event in finished] == [(first, 2), (second, 3)]
    unknown, = [event for event in events if event["type"] == "ATTEMPT_USAGE_UNKNOWN"]
    assert unknown["worker_id"] == second and unknown["spent_micro"] == 1
    assert unknown["usage"]["known"] is False and unknown["usage"]["output_tokens"] == 700
    resumed_event, = [event for event in events if event["type"] == "RUN_RESUMED"]
    assert resumed_event["run_id"] == run["run_id"]
    assert any(e["type"] == "CONTEXT_RESET" and e["worker_id"] == second for e in events)
    assert any(e["type"] == "TASK_FINISHED" and e["status"] == "INTERRUPTED"
               and e["snapshot_id"] == second and e["span_id"] in resumed_event["links"] for e in events)
    source = next(e for e in events if e.get("evidence_id") == first_evidence and e["type"] == "EVIDENCE_RECORDED")
    review = next(e for e in events if e.get("claim_id") == first_claim["claim_id"] and e["type"] == "CLAIM_REVIEWED")
    assert source["snapshot_id"] == review["snapshot_id"] == first
    assert first_evidence in review["evidence_ids"]
    assert any(e["type"] == "ATTEMPT_SETTLED" and e["attempt_id"] == review["attempt_id"] for e in events)
    assert resumed_event["worker_ids"] == [second] and resumed_event["settled_attempts"] == 1
    assert restart("done") == {**resumed, "requests": []}


def test_storage_quota_evicts_idle_lru_and_keeps_evidence(data_dir, remote):
    bare, commit = remote
    data = data_dir / "service"

    def respond(request):
        body = json.loads(request.content)
        if body.get("tools"):
            output = finish()
        else:
            if body["text"]["format"]["name"] == "claim_review":
                return review_response()
            packet = json.loads(body["input"][-1]["content"])
            output = [skim_message(packet["files"][0]["evidence_id"])]
        return httpx.Response(200, text=completed(output))

    options = {"remote_source": lambda _: str(bare), "model_transport": httpx.MockTransport(respond)}

    def setup(client, name, *, seal):
        run = create_run(client, repositories=[{"repo_identity": f"example/{name}", "ref": commit}])
        target = f"/runs/{run['run_id']}"
        assert decide(client, run, "spec").status_code == 200
        run = client.get(target).json()
        if seal:
            assert decide(client, run, "plan").status_code == 200
            run = client.get(target).json()
        return run

    def pad(directory, size, timestamp):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "payload").write_bytes(b"x" * size)
        os.utime(directory, (timestamp, timestamp))
        return directory

    with TestClient(create_app(data, **options)) as client:
        old = setup(client, "old", seal=True)
        recent = setup(client, "recent", seal=True)
        active = setup(client, "active", seal=False)
        evidence_id, = old["report"]["evidence"]
        url = f"/runs/{old['run_id']}/evidence/{evidence_id}"
        expected = client.get(url).json()
        assert expected["text"].encode() == b"hello\r\n"

    snapshots = SnapshotStore(data, options["remote_source"])
    orphan = snapshots.import_snapshot("example/orphan", commit)
    orphan_path = pad(data / "snapshots" / orphan.snapshot_id, 200_000, 1_000_000_000)
    active_snapshot = active["approval"]["body"]["snapshots"][0]["snapshot_id"]
    active_paths = [data / "snapshots" / active_snapshot,
                    pad(data / "artifacts" / active["run_id"], 1000, 1_000_000_000)]
    old_files = pad(data / "artifacts" / old["run_id"], 150_000, 1_000_000_000)
    recent_files = pad(data / "artifacts" / recent["run_id"], 150_000, 1_100_000_000)
    staging = pad(data / "snapshots" / "tmp-crash", 100_000, 1_100_000_000)

    def bytes_used():
        return sum(item.stat().st_size for item in data.rglob("*") if item.is_file())

    quota = bytes_used() - 200_000
    with TestClient(create_app(data, max_storage_bytes=quota, **options)) as client:
        assert not staging.exists() and not old_files.exists()
        assert recent_files.exists() and orphan_path.exists()
        assert bytes_used() <= quota
        assert client.get(url).json() == expected

    quota = bytes_used() - 250_000
    with TestClient(create_app(data, max_storage_bytes=quota, **options)) as client:
        assert not recent_files.exists() and not orphan_path.exists()
        assert all(path.is_dir() for path in active_paths)
        assert bytes_used() <= quota
        assert client.get(url).json() == expected
        assert client.get(f"/runs/{active['run_id']}").json()["state"] == "WAIT_PLAN"


if __name__ == "__main__":
    directory, source, sha, mode = sys.argv[1:]
    crash_service(Path(directory), Path(source), sha, mode)
