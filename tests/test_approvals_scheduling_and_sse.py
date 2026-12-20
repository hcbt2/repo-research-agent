import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from repo_research.app import create_app

from test_app import review_response, completed, create_run, decide, skim_message, structured_message


def model_response(request):
    body = json.loads(request.content)
    stage = body["text"]["format"]["name"]
    packet = json.loads(body["input"][-1]["content"])
    if stage == "claim_review":
        return review_response()
    output = {
        "synthesis": lambda: structured_message({"verdicts": []}, message_id="synthesis"),
        "skim": lambda: skim_message(packet["files"][0]["evidence_id"]),
    }[stage]()
    return httpx.Response(200, text=completed([output]))


def test_terminal_stream_replays_exactly_the_events_after_last_event_id(data_dir, remote):
    bare, _ = remote
    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(model_response))) as client:
        run = create_run(client, repositories=[
            {"repo_identity": "example/project", "ref": "main", "depth": "SKIM"},
        ])
        base = f"/runs/{run['run_id']}"
        assert decide(client, run, "spec").status_code == 200
        assert decide(client, client.get(base).json(), "plan").status_code == 200

        events = client.get(f"{base}/events").json()
        response = client.get(f"{base}/events/stream", headers={"Last-Event-ID": "2"})
        assert response.headers["content-type"].startswith("text/event-stream")
        frames = [frame.splitlines() for frame in response.text.strip().split("\n\n")]
        assert [(head, kind, json.loads(data.removeprefix("data: "))) for head, kind, data in frames] == [
            (f"id: {event['seq']}", f"event: {event['type']}", event) for event in events[2:]
        ]
        telemetry = client.get(f"{base}/telemetry").json()
        # SKIM and VERIFY each cost ceil(0.2 + 1.6 + 0.9) = 3 micro.
        assert telemetry["total_cost_micro"] == 6
        assert telemetry["tokens"] == {
            "hit_tokens": 4, "miss_tokens": 16, "output_tokens": 6, "total_input_tokens": 20,
        }
        assert telemetry["cache_hit_rate"] == 0.2
        assert len(telemetry["attempts"]) == 2
        assert sum(x["measured_micro"] for x in telemetry["breakdown"]) == 6
        assert not any(x["reserved_micro"] for x in telemetry["breakdown"])
        claim, = [e for e in events if e["type"] == "CLAIM_RECORDED"]
        review, = [e for e in events if e["type"] == "CLAIM_REVIEWED"]
        assert claim["claim_id"] == review["claim_id"]
        assert claim["attempt_id"] != review["attempt_id"]
        assert claim["evidence_ids"] == review["evidence_ids"]
        assert client.get(f"{base}/events?after=1&limit=2").json() == events[1:3]


def test_specified_spec_revisions_supersede_pending_approvals(client):
    run = create_run(client)
    base = f"/runs/{run['run_id']}"
    response = client.patch(f"{base}/spec", json={"subject_version": 1, "draft": {"goal": "Compare APIs"}})
    assert response.status_code == 200, response.text
    new = response.json()
    assert new["approval"]["body"]["goal"] == "Compare APIs"
    assert new["approval"]["subject_version"] == 2
    assert [item["status"] for item in new["approvals"]] == ["SUPERSEDED", "PENDING"]
    assert decide(client, run, "stale").status_code == 409


@pytest.mark.parametrize(("action", "terminal"), [("stop", "PARTIAL"), ("cancel", "FAILED")])
def test_control_interrupts_an_inflight_worker_and_streams_terminal_event(data_dir, remote, action, terminal):
    bare, _ = remote
    requested = Event()

    async def respond(request):
        if json.loads(request.content).get("tools"):
            requested.set()
            await asyncio.Event().wait()
        return model_response(request)

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare), heartbeat_seconds=0.01,
                               model_transport=httpx.MockTransport(respond))) as client:
        run = create_run(client, repositories=[
            {"repo_identity": "example/project", "ref": "main", "depth": "DEEP"},
        ])
        base = f"/runs/{run['run_id']}"
        assert decide(client, run, "spec").status_code == 200
        waiting = client.get(base).json()
        # Both replies describe the one atomically accepted decision.
        with ThreadPoolExecutor(max_workers=3) as pool:
            pending = [pool.submit(decide, client, waiting, "plan", background=True) for _ in range(2)]
            replies = [reply.result(timeout=5).json() for reply in pending]
            assert replies[0] == replies[1]
            assert replies[0]["revision"] == 2
            assert requested.wait(5)
            cursor = client.get(f"{base}/events").json()[-1]["seq"]
            stream = pool.submit(client.get, f"{base}/events/stream", headers={"Last-Event-ID": str(cursor)})
            time.sleep(0.08)
            assert client.post(f"{base}/{action}").status_code == 200
            body = stream.result(timeout=5).text
        assert ": heartbeat\n\n" in body
        assert f"event: {terminal}\n" in body
        event_ids = [int(line[4:]) for line in body.splitlines() if line.startswith("id: ")]
        assert event_ids == [event["seq"] for event in client.get(f"{base}/events", params={"after": cursor}).json()]
        final = client.get(base).json()
        assert final["state"] == terminal
        assert final["budget"]["reserved_micro"] == 0
        assert len(client.get(f"{base}/telemetry").json()["unknown_usage_alerts"]) == 1
        if action == "stop":
            assert final["report"]["coverage"][0]["coverage_status"] == "BUDGET_EXHAUSTED"
        assert client.post(f"{base}/{action}").status_code == 200


def test_plan_can_be_edited_in_both_channels(data_dir, remote):
    bare, _ = remote

    def respond(request):
        body = json.loads(request.content)
        stage = body["text"]["format"]["name"]
        if stage != "research_plan":
            return model_response(request)
        assert body["tool_choice"] == "none"
        packet = json.loads(body["input"][-1]["content"])
        item, = packet["draft"]["snapshots"]
        return httpx.Response(200, text=completed([structured_message({
            "goal": "Chat edit", "snapshots": [{"snapshot_id": item["snapshot_id"], "depth": "SKIM"}],
        }, message_id="plan")]))

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        run = create_run(client)
        base = f"/runs/{run['run_id']}"
        assert decide(client, run, "spec").status_code == 200
        original = client.get(base).json()
        denied = client.patch(f"{base}/plan", json={"subject_version": 1, "draft": {"budget_micro": 120_000}})
        assert denied.status_code in {400, 422}
        revised = client.patch(f"{base}/plan", json={"subject_version": 1, "draft": {
            "goal": "Form edit", "rubric": ["architecture", "build"],
        }})
        assert revised.status_code == 200, revised.text
        chat = client.patch(f"{base}/plan", json={"subject_version": 2, "message": "Use Skim only"})
        assert chat.status_code == 200, chat.text
        latest = chat.json()
        assert latest["approval"]["body"]["goal"] == "Chat edit"
        assert latest["approval"]["body"]["snapshots"][0]["depth"] == "SKIM"
        assert latest["approval"]["body"]["rubric"] == ["architecture", "build"]
        assert latest["approval"]["body"]["budget"]["budget_micro"] == 100_000
        assert [item["status"] for item in latest["approvals"]] == [
            "ACCEPTED", "SUPERSEDED", "SUPERSEDED", "PENDING",
        ]
        assert latest["budget"]["spent_micro"] == 6
        assert latest["budget"]["budget_micro"] == 100_000
        assert decide(client, original, "obsolete").status_code == 409
        assert decide(client, latest, "approved").status_code == 200
        assert client.get(base).json()["budget"]["budget_micro"] == 100_000


def search_call():
    return {"type": "function_call", "id": "search", "call_id": "repo-search", "name": "search",
            "arguments": '{"query":"hello"}'}


def test_sixteen_candidates_preserve_coverage_under_concurrency_and_rate_limits(data_dir, remote):
    bare, commit = remote
    starts = []
    active = peak = 0

    async def respond(request):
        nonlocal active, peak
        body = json.loads(request.content)
        if not body.get("tools"):
            return model_response(request)
        identity = json.loads(body["input"][1]["content"])["repository_data"]["snapshot"]["repo_identity"]
        starts.append(time.monotonic())
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.16)
            output = ([structured_message("complete", message_id="complete")]
                      if identity == "example/repo-1" else [search_call()])
            return httpx.Response(200, text=completed(output))
        finally:
            active -= 1

    def source(identity):
        return str(data_dir / "missing.git" if identity.endswith("repo-15") else bare)

    with TestClient(create_app(data_dir, remote_source=source,
                               model_transport=httpx.MockTransport(respond))) as client:
        run = create_run(client, repositories=[
            {"repo_identity": f"example/repo-{index}", "ref": commit, "depth": "SKIM" if index == 0 else "DEEP"}
            for index in range(16)
        ], max_concurrency=2, max_requests_per_second=20, max_repo_turns=1, token_limit=500_000)
        base = f"/runs/{run['run_id']}"
        assert decide(client, run, "spec").status_code == 200
        assert decide(client, client.get(base).json(), "plan").status_code == 200
        sealed = client.get(base).json()
    assert sealed["state"] == "PARTIAL"
    assert len(starts) == 14 and peak == 2
    assert min(later - earlier for earlier, later in zip(starts, starts[1:])) >= 0.04
    assert [item["coverage_label"] for item in sealed["report"]["coverage"]] == [
        "仅速览", "已取证", *(["预算不足"] * 13), "获取失败",
    ]


@pytest.mark.parametrize(("limits", "expected_calls"), [
    ({"max_repo_bytes": 1}, 1),
    ({"max_repo_micro": 1}, 0),
    ({"max_repo_seconds": 1}, 1),
])
def test_other_repository_caps_degrade_without_spending_the_global_floors(
        data_dir, remote, limits, expected_calls):
    bare, _ = remote
    requests = []

    async def respond(request):
        if not json.loads(request.content).get("tools"):
            return model_response(request)
        requests.append(request)
        if "max_repo_seconds" in limits:
            await asyncio.Event().wait()
        return httpx.Response(200, text=completed([search_call()]))

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        run = create_run(client, repositories=[
            {"repo_identity": "example/project", "ref": "main", "depth": "DEEP"},
        ], **limits)
        base = f"/runs/{run['run_id']}"
        assert decide(client, run, "spec").status_code == 200
        assert decide(client, client.get(base).json(), "plan").status_code == 200
        final = client.get(base).json()
    assert len(requests) == expected_calls
    assert final["budget"]["reserved_micro"] == 0
    assert final["state"] == "PARTIAL"
    assert final["report"]["coverage"][0]["coverage_status"] == "BUDGET_EXHAUSTED"
