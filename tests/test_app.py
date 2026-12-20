import pytest


def create_run(client, **overrides):
    session = client.post("/sessions").json()
    payload = {
        "repositories": [{"repo_identity": "example/project", "ref": "main"}],
        "rubric": ["architecture"],
        "budget_micro": 100_000,
        "verify_floor_micro": 100,
        "synthesize_floor_micro": 100,
        "token_limit": 100_000,
        "price_book": {"version": "fixture", "p_hit": 100_000, "p_miss": 200_000, "p_out": 300_000},
    }
    payload.update(overrides)
    if payload["price_book"] is None:
        del payload["price_book"]
    response = client.post(f"/sessions/{session['session_id']}/runs", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def test_run_locks_budget_and_waits_for_spec_approval(client):
    run = create_run(client)
    assert run["state"] == "WAIT_SPEC"
    assert run["price_book"] == {
        "version": "fixture", "p_hit": 100_000, "p_miss": 200_000, "p_out": 300_000
    }
    assert run["budget"] == {
        "budget_micro": 100_000, "verify_floor_micro": 100, "synthesize_floor_micro": 100,
        "reserved_micro": 0, "spent_micro": 0, "token_limit": 100_000,
        "reserved_tokens": 0, "spent_tokens": 0,
    }
    assert run["approval"]["subject"] == "ResearchSpec"
    assert client.get(f"/runs/{run['run_id']}").json() == run
    assert [event["seq"] for event in client.get(f"/runs/{run['run_id']}/events").json()] == [1]


@pytest.mark.parametrize("repo", [
    {"repo_identity": "https://example.test/project", "ref": "main"},
    {"repo_identity": "example/project", "ref": "main", "remote_source": "file:///fixture.git"},
])
def test_run_payload_rejects_remote_address_overrides(client, repo):
    session = client.post("/sessions").json()
    response = client.post(f"/sessions/{session['session_id']}/runs", json={
        "repositories": [repo], "rubric": ["architecture"],
        "budget_micro": 100, "token_limit": 100,
    })
    assert response.status_code == 422

def decide(client, run, decision_id, **changes):
    approval = run["approval"]
    payload = {key: approval[key] for key in ("approval_id", "subject_version", "subject_hash")}
    return client.post(
        f"/runs/{run['run_id']}/decisions", json=payload | {"decision_id": decision_id} | changes
    )


def completed(output, *, usage=True):
    import json

    response = {"status": "completed", "output": output}
    if usage:
        response["usage"] = {
            "input_tokens": 10, "input_tokens_details": {"cached_tokens": 2}, "output_tokens": 3,
        }
    return "event: response.completed\ndata: " + json.dumps({
        "type": "response.completed", "response": response,
    }) + "\n\n"


def structured_message(value, *, message_id):
    import json

    return {"type": "message", "role": "assistant", "id": message_id, "content": [{
        "type": "output_text", "text": json.dumps(value),
    }]}


def skim_message(evidence_id):
    return structured_message({
        "positioning": "fixture", "technology_stack": ["Python"],
        "hard_constraint_assessment": [], "information_gaps": ["entry point"],
        "claims": [{"rubric": "architecture", "statement": "Python project",
                    "evidence_ids": [evidence_id]}],
    }, message_id="msg_skim")


def test_skim_locks_plan_and_bills_only_one_request_per_snapshot(data_dir, remote):
    import json
    import httpx
    from fastapi.testclient import TestClient
    from repo_research.app import create_app

    bare, commit = remote
    requests = []

    def skim(request):
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        requests.append(body)
        assert body["stream"] is True and body["store"] is False
        assert "previous_response_id" not in body
        assert not body.get("tools")
        packet = json.loads(body["input"][-1]["content"])
        assert packet["tree"] == ["README.md", "module.py", "pyproject.toml"]
        readme = next(item for item in packet["files"] if item["path"] == "README.md")
        assert readme["text"] == "hello\r\n"
        return httpx.Response(200, text=completed([skim_message(readme["evidence_id"])]))

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(skim))) as client:
        run = create_run(client, repositories=[{"repo_identity": "Example/Project", "ref": "main"}])
        assert decide(client, run, "spec", subject_hash="stale").status_code == 409
        response = decide(client, run, "spec")
        assert response.status_code == 200, response.text
        assert decide(client, run, "spec").json() == response.json()
        after = client.get(f"/runs/{run['run_id']}").json()
        assert after["state"] == "WAIT_PLAN"
        assert after["budget"]["spent_micro"] == 3
        assert after["budget"]["reserved_micro"] == 0
        assert after["approval"]["subject"] == "ResearchPlan"
        snapshot, = after["approval"]["body"]["snapshots"]
        assert snapshot["repo_identity"] == "example/project"
        assert snapshot["commit_sha"] == commit
        assert snapshot["skim"]["technology_stack"] == ["Python"]
        assert len(requests) == 1

@pytest.mark.parametrize(("line", "byte_range", "digest"), [
    (2, (7, 15), "37b3eb22cd7722d9a009f7def5765a4f4caddbc7373ed999842bf84a55bcddd5"),
    (26, (132, 4332), "466d8bc9b98ee98d3f825600be0f5e73c80e3a75dd76c4c0107c508c0e9c403d"),
])
def test_deep_replays_paired_history_and_final_report_preserves_crlf(data_dir, remote, line, byte_range, digest):
    import json
    import httpx
    from fastapi.testclient import TestClient
    from repo_research.app import create_app

    bare, commit = remote
    deep_requests = []
    reasoning = {"type": "reasoning", "id": "rs_private", "encrypted_content": "opaque",
                 "summary": []}
    calls = [
        {"type": "function_call", "id": "fc_list", "call_id": "list-1",
         "name": "list", "arguments": "{}"},
        {"type": "function_call", "id": "fc_read", "call_id": "read-1", "name": "read",
         "arguments": json.dumps({"path": "module.py", "start_line": line, "end_line": line})},
    ]

    def respond(request):
        body = json.loads(request.content)
        if not body.get("tools"):
            stage = body["text"]["format"]["name"]
            packet = json.loads(body["input"][-1]["content"])
            if stage == "skim":
                return httpx.Response(200, text=completed([skim_message(packet["files"][0]["evidence_id"])]))
            if stage == "synthesis":
                value = {"verdicts": []}
            else:
                assert stage in {"claim_review", "verdict_review"}
                if stage == "claim_review" and line == 26:
                    source = packet["repository_data"]["evidence"][0]
                    if source["path"] == "module.py":
                        assert source["original_text"] == "X" * 4095 + "界" + "z" * 100 + "\r\n"
                value = {"status": "SUPPORTED", "review_notes": "Fixture agrees with the source"}
            return httpx.Response(200, text=completed([structured_message(value, message_id=stage)]))
        assert [tool["name"] for tool in body["tools"]] == ["list", "search", "read", "retrieve", "record_claim"]
        deep_requests.append(body["input"])
        match len(deep_requests):
            case 1:
                output = [reasoning, *calls]
            case 2:
                items = body["input"]
                assert items[:len(deep_requests[0])] == deep_requests[0]
                assert items[-5:-2] == [reasoning, *calls]
                listing, read = items[-2:]
                assert listing["call_id"] == "list-1" and read["call_id"] == "read-1"
                assert "module.py" in json.loads(listing["output"])["files"]
                evidence = json.loads(read["output"])
                assert evidence["text"] == ("second\r\n" if line == 2 else "X" * 4095)
                output = [{"type": "function_call", "id": "fc_claim", "call_id": "claim-1",
                           "name": "record_claim", "arguments": json.dumps({
                               "rubric": "architecture", "statement": "Second line is present",
                               "evidence_ids": [evidence["evidence_id"]],
                           })}]
            case 3:
                assert body["input"][:len(deep_requests[1])] == deep_requests[1]
                assert body["input"][-1]["call_id"] == "claim-1"
                assert "claim_id" in json.loads(body["input"][-1]["output"])
                output = [{"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "Done"}
                ]}]
            case _:
                raise AssertionError("unexpected Deep request")
        return httpx.Response(200, text=completed(output))

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        run = create_run(client, repositories=[
            {"repo_identity": "example/deep", "ref": commit},
            {"repo_identity": "example/skim", "ref": commit, "depth": "SKIM"},
        ])
        target = f"/runs/{run['run_id']}"
        assert decide(client, run, "spec").status_code == 200
        waiting = client.get(target).json()
        response = decide(client, waiting, "plan")
        assert response.status_code == 200, response.text
        done = client.get(target).json()
        assert done["state"] == "DONE"
        assert done["budget"]["spent_micro"] == 30
        assert decide(client, waiting, "plan").json() == response.json()
        assert decide(client, waiting, "other-plan").status_code == 409
        assert client.get(target).json() == done
        report = done["report"]
        assert len(report["matrix"]) == 2
        deep, skim = report["matrix"]
        claims = deep["cells"]["architecture"]["claims"]
        claim = next(item for item in claims if item["source"] == "DEEP")
        assert claim["status"] == "SUPPORTED"
        assert [item["source"] for item in skim["cells"]["architecture"]["claims"]] == ["SKIM"]
        evidence = report["evidence"][claim["evidence_ids"][0]]
        assert (evidence["byte_start"], evidence["byte_end"]) == byte_range
        assert evidence["sha256"] == digest
        assert evidence["commit_sha"] == commit
        source = client.get(f"{target}/evidence/{evidence['evidence_id']}")
        assert source.status_code == 200, source.text
        body = source.json()
        assert body["repo_at_sha"] == f"example/deep@{commit}"
        assert body["path"] == "module.py"
        assert body["blob_oid"] == evidence["blob_oid"]
        assert body["highlight"] == [line, line]
        assert body["target"] == [{"line": line, "text": evidence["text"], "truncated": line == 26}]
        assert [item["line"] for item in body["before"]] == list(range(max(1, line - 20), line))
        assert [item["line"] for item in body["after"]] == list(range(line + 1, line + 21))
        assert client.get(str(source.url) + "?before=21").status_code == 422
        other_run = create_run(client)
        assert client.get(f"/runs/{other_run['run_id']}/evidence/{evidence['evidence_id']}").status_code == 404
        assert client.get(target).json() == done
        verdict, = report["verdicts"]
        assert verdict["shared_findings"] == ["Python project"]
        assert len(verdict["sides"]) == 2
        assert verdict["sides"][0]["distinct_findings"] == ["Second line is present"]
        seq = [event["seq"] for event in client.get(target + "/events").json()]
        assert seq == list(range(1, len(seq) + 1))
        assert len(deep_requests) == 3

def test_interrupted_stream_settles_conservatively_and_preserves_a_partial_report(data_dir, remote):
    import httpx
    from fastapi.testclient import TestClient
    from repo_research.app import create_app

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise httpx.ReadError("fixture disconnect")
            yield b""

    def interrupted(request):
        return httpx.Response(200, stream=BrokenStream())

    bare, commit = remote
    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(interrupted))) as client:
        run = create_run(client, price_book={
            "version": "disconnect", "p_hit": 0, "p_miss": 1, "p_out": 1_000_000,
        }, repositories=[{"repo_identity": "example/project", "ref": commit, "depth": "SKIM"}])
        endpoint = f"/runs/{run['run_id']}"
        assert decide(client, run, "spec").status_code == 200
        waiting = client.get(endpoint).json()
        assert waiting["budget"]["spent_micro"] == 513
        assert waiting["budget"]["reserved_micro"] == 0
        assert waiting["budget"]["reserved_tokens"] == 0
        events = client.get(endpoint + "/events").json()
        warning, = [event for event in events if event["type"] == "ATTEMPT_USAGE_UNKNOWN"]
        assert warning["usage"]["known"] is False
        assert warning["usage"]["output_tokens"] == 512
        assert warning["spent_micro"] == 513
        assert decide(client, waiting, "plan").status_code == 200
        assert client.get(endpoint).json()["report"]["state"] == "PARTIAL"

def test_disconnect_counts_received_item_content_above_output_floor(data_dir, remote):
    import json
    import httpx
    from fastapi.testclient import TestClient
    from repo_research.app import create_app

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            event = {
                "type": "response.output_item.added", "output_index": 0,
                "item": {"type": "message", "content": [
                    {"type": "output_text", "text": "x" * 600},
                ]},
            }
            yield ("data: " + json.dumps(event) + "\n\n").encode()
            raise httpx.ReadError("fixture disconnect")

    bare, commit = remote
    with TestClient(create_app(
        data_dir, remote_source=lambda _: str(bare),
        model_transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=BrokenStream())),
    )) as client:
        run = create_run(client, price_book={
            "version": "disconnect", "p_hit": 0, "p_miss": 1, "p_out": 1_000_000,
        }, repositories=[{"repo_identity": "example/project", "ref": commit, "depth": "SKIM"}])
        assert decide(client, run, "spec").status_code == 200
        waiting = client.get(f"/runs/{run['run_id']}").json()
        assert waiting["budget"]["spent_micro"] == 601
        assert waiting["budget"]["reserved_micro"] == 0

def test_fixed_snapshot_is_reused_but_evidence_ids_are_run_scoped(data_dir, remote):
    import json
    import httpx
    from fastapi.testclient import TestClient
    from repo_research.app import create_app

    bare, commit = remote
    source = bare
    evidence_ids = []

    def respond(request):
        packet = json.loads(json.loads(request.content)["input"][-1]["content"])
        evidence_ids.append(packet["files"][0]["evidence_id"])
        return httpx.Response(200, text=completed([skim_message(evidence_ids[0])]))

    with TestClient(create_app(data_dir, remote_source=lambda _: str(source),
                               model_transport=httpx.MockTransport(respond))) as client:
        first = create_run(client, repositories=[
            {"repo_identity": "Example/Project.git", "ref": "main", "depth": "SKIM"},
        ])
        assert decide(client, first, "first-spec").status_code == 200
        first = client.get(f"/runs/{first['run_id']}").json()
        source = data_dir / "unavailable.git"
        second = create_run(client, repositories=[
            {"repo_identity": "example/project", "ref": commit, "depth": "SKIM"},
        ])
        assert decide(client, second, "second-spec").status_code == 200
        endpoint = f"/runs/{second['run_id']}"
        second = client.get(endpoint).json()
        reused, = second["approval"]["body"]["snapshots"]
        original, = first["approval"]["body"]["snapshots"]
        assert reused["snapshot_id"] == original["snapshot_id"]
        assert len(evidence_ids) == 2 and evidence_ids[0] != evidence_ids[1]
        assert decide(client, second, "second-plan").status_code == 200
        report = client.get(endpoint).json()["report"]
        assert report["matrix"][0]["cells"]["architecture"]["status"] == "INSUFFICIENT"
        assert evidence_ids[0] not in report["evidence"]

def test_default_peak_price_book_is_locked_in_integer_micro_units(client):
    run = create_run(client, price_book=None)
    assert run["price_book"] == {
        "version": "deepseek-flash-usd-peak-2026-12-07",
        "p_hit": 6_000,
        "p_miss": 300_000,
        "p_out": 1_200_000,
    }

def test_reservation_visible_before_request_and_preserves_phase_floors(data_dir, remote):
    import json
    import httpx
    from fastapi.testclient import TestClient
    from repo_research.app import create_app

    bare, commit = remote
    calls = 0

    async def respond(request):
        nonlocal calls
        calls += 1
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://testserver") as access:
            state = (await access.get(endpoint)).json()
        assert state["budget"]["reserved_micro"] == 1024
        body = json.loads(request.content)
        packet = json.loads(body["input"][-1]["content"])
        stage = body["text"]["format"]["name"]
        if stage == "skim":
            assert state["budget"]["spent_micro"] == 0
            output = skim_message(packet["files"][0]["evidence_id"])
        else:
            if stage == "claim_review":
                return review_response()
            assert stage == "synthesis"
            assert state["budget"]["spent_micro"] == 6
            assert [item["coverage"] for item in packet["repository_data"]["snapshots"]] == [
                "SKIMMED", "BUDGET_EXHAUSTED",
            ]
            output = structured_message({"verdicts": []}, message_id=stage)
        return httpx.Response(200, text=completed([output]))

    app = create_app(data_dir, remote_source=lambda _: str(bare),
                     model_transport=httpx.MockTransport(respond))
    with TestClient(app) as client:
        run = create_run(client, repositories=[
            {"repo_identity": "example/first", "ref": commit, "depth": "SKIM"},
            {"repo_identity": "example/second", "ref": commit, "depth": "SKIM"},
        ], price_book={"version": "floor", "p_hit": 0, "p_miss": 0, "p_out": 1_000_000},
           budget_micro=1200, verify_floor_micro=76, synthesize_floor_micro=100)
        endpoint = f"/runs/{run['run_id']}"
        assert decide(client, run, "spec").status_code == 200
        waiting = client.get(endpoint).json()
        assert waiting["budget"]["spent_micro"] == 3
        assert waiting["budget"]["reserved_micro"] == 0
        assert [item["status"] for item in waiting["approval"]["body"]["snapshots"]] == [
            "SKIMMED", "BUDGET_EXHAUSTED",
        ]
        assert decide(client, waiting, "plan").status_code == 200
        report = client.get(endpoint).json()
        assert report["state"] == "PARTIAL"
        assert report["budget"]["spent_micro"] == 9
        assert report["budget"]["reserved_micro"] == 0
        assert calls == 3


def review_response():
    import httpx
    return httpx.Response(200, text=completed([structured_message(
        {"status": "SUPPORTED", "review_notes": "Independent fixture review"}, message_id="review"
    )]), headers={"content-type": "text/event-stream"})
