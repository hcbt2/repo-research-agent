import asyncio
import gzip
import io
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from repo_research.contracts import PriceBook


PRICE = PriceBook(version="fixture", p_hit=250_000, p_miss=500_000, p_out=750_000)
ROUTE = "/meter/case-a/ours"


def budget_access(limit):
    from repo_research.meter_proxy import ExternalMeterAccess

    return ExternalMeterAccess("case-a", "ours", "fixture", "c" * 32, "l" * 32, "upstream",
                               max_budget_micro=limit)


@pytest.mark.parametrize("limit", [0, -1, True, 1.0, "1"])
def test_external_meter_rejects_invalid_budget(limit):
    with pytest.raises(ValueError, match="max_budget_micro"):
        budget_access(limit)


@pytest.mark.parametrize("budget", [5, None])
def test_external_budget_exact_boundary_and_unlimited_compatibility(budget):
    from repo_research.meter_proxy import create_meter_app

    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(200, json={"usage": responses_usage(0, 0, 5, 0)})

    price = PriceBook(version="output-only", p_hit=0, p_miss=0, p_out=1_000_000)
    access = budget_access(budget)
    app = create_meter_app(price_book=price, external_access=access, upstream_transport=httpx.MockTransport(upstream))
    with TestClient(app) as proxy:
        headers = {"Authorization": f"Bearer {access.client_token}"}
        payload = {"model": "fixture", "input": "hello", "max_output_tokens": 5}
        if budget:
            denied = proxy.post(ROUTE + "/v1/responses", headers=headers, json={**payload, "max_output_tokens": 6})
            assert denied.status_code == 429
            assert not calls
        assert proxy.post(ROUTE + "/v1/responses", headers=headers, json=payload).status_code == 200
        response = proxy.post(ROUTE + "/v1/responses", headers=headers, json=payload)
        summary = proxy.get(ROUTE + "/ledger", headers={"Authorization": f"Bearer {access.ledger_token}"}).json()["summary"]
    if budget:
        assert response.status_code == 429
        assert response.json()["detail"] == "external meter budget limit reached"
        assert len(calls) == 1
        assert summary["budget_exhausted"] and summary["spent_micro"] == budget
    else:
        assert response.status_code == 200 and len(calls) == 2
        assert "max_budget_micro" not in summary


@pytest.mark.asyncio
async def test_external_budget_holds_pending_and_unknown_reservations():
    from repo_research.meter_proxy import create_meter_app

    entered, release = asyncio.Event(), asyncio.Event()

    async def upstream(_):
        entered.set()
        await release.wait()
        return httpx.Response(200, json={})

    access = budget_access(5)
    price = PriceBook(version="output-only", p_hit=0, p_miss=0, p_out=1_000_000)
    app = create_meter_app(price_book=price, external_access=access, upstream_transport=httpx.MockTransport(upstream))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy.test",
    ) as client:
        headers = {"Authorization": f"Bearer {access.client_token}"}
        payload = {"model": "fixture", "input": "hello", "max_output_tokens": 5}
        initial = asyncio.create_task(client.post(ROUTE + "/v1/responses", headers=headers, json=payload))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert (await client.post(ROUTE + "/v1/responses", headers=headers, json=payload)).status_code == 429
        finally:
            release.set()
            assert (await initial).status_code == 200
        assert (await client.post(ROUTE + "/v1/responses", headers=headers, json=payload)).status_code == 429
        ledger = await client.get(ROUTE + "/ledger", headers={"Authorization": f"Bearer {access.ledger_token}"})
        summary = ledger.json()["summary"]
        assert summary["unknown_usage_count"] == 1
        assert summary["reserved_micro"] == 5 and summary["spent_micro"] == 0


def test_external_budget_fails_closed_on_provider_bound_violation():
    from repo_research.meter_proxy import create_meter_app

    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(200, json={"usage": responses_usage(0, 0, 6, 0)})

    access = budget_access(None)
    price = PriceBook(version="output-only", p_hit=0, p_miss=0, p_out=1_000_000)
    app = create_meter_app(price_book=price, external_access=access, max_budget_micro=20,
                           upstream_transport=httpx.MockTransport(upstream))
    headers = {"Authorization": f"Bearer {access.client_token}"}
    payload = {"model": "fixture", "input": "hello", "max_output_tokens": 5}
    with TestClient(app) as proxy:
        assert proxy.post(ROUTE + "/v1/responses", headers=headers,
                          json={**payload, "previous_response_id": "unbounded-history"}).status_code == 400
        assert not calls
        assert proxy.post(ROUTE + "/v1/responses", headers=headers, json=payload).status_code == 200
        assert proxy.post(ROUTE + "/v1/responses", headers=headers, json=payload).status_code == 429
        ledger = proxy.get(ROUTE + "/ledger", headers={"Authorization": f"Bearer {access.ledger_token}"})
    assert len(calls) == 1
    summary = ledger.json()["summary"]
    assert summary["reservation_bound_breached"] and summary["budget_limit_reached"]
    assert summary["spent_micro"] == 6 and not summary["budget_overrun"]


@pytest.mark.parametrize("cached", [False, True])
def test_external_budget_breaks_on_input_bound_breach_after_dispatch(cached):
    from repo_research.meter_proxy import DEFAULT_BUDGET_OUTPUT_TOKENS, create_meter_app

    calls = []

    def upstream(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(200, json={"usage": responses_usage(0, 0, 60_000, 0)})
        return httpx.Response(200, json={"usage": responses_usage(48_000, 48_000 if cached else 0, 0, 0)})

    access = budget_access(70_000)
    price = PriceBook(version="fixture", p_hit=0, p_miss=250_000, p_out=1_000_000)
    app = create_meter_app(price_book=price, external_access=access, upstream_transport=httpx.MockTransport(upstream))
    headers = {"Authorization": f"Bearer {access.client_token}"}
    payload = {"model": "fixture", "input": "hello"}
    url = ROUTE + "/v1/responses"
    with TestClient(app) as proxy:
        assert proxy.post(url, headers=headers, json={**payload, "max_output_tokens": 60_000}).status_code == 200
        assert proxy.post(url, headers=headers, json=payload).status_code == 200
        assert proxy.post(url, headers=headers, json=payload).status_code == 429
        ledger = proxy.get(ROUTE + "/ledger", headers={"Authorization": f"Bearer {access.ledger_token}"}).json()

    assert len(calls) == 2
    assert calls[-1]["max_output_tokens"] == DEFAULT_BUDGET_OUTPUT_TOKENS
    assert ledger["attempts"][-1]["reserved_micro"] < 10_000
    summary = ledger["summary"]
    assert summary["reservation_bound_breached"] and summary["budget_limit_reached"]
    assert summary["spent_micro"] == (60_000 if cached else 72_000)
    assert summary["budget_overrun"] is not cached


def test_external_budget_reserves_plain_reasoning_replay_and_rejects_opaque_input():
    from repo_research.meter_proxy import create_meter_app

    calls = []

    def upstream(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"usage": responses_usage(10, 0, 1, 0)})

    access = budget_access(4_000)
    price = PriceBook(version="fixture", p_hit=0, p_miss=1_000_000, p_out=0)
    app = create_meter_app(price_book=price, external_access=access, upstream_transport=httpx.MockTransport(upstream))
    headers = {"Authorization": f"Bearer {access.client_token}"}
    item = {"type": "reasoning", "id": "rs_1", "status": "completed", "encrypted_content": None,
            "summary": [{"type": "summary_text", "text": "Short summary"}],
            "content": [{"type": "reasoning_text", "text": "Text on the wire"}]}
    with TestClient(app) as proxy:
        for invalid in (
            {**item, "encrypted_content": "opaque"},
            {**item, "summary": [{"type": "summary_text", "text": "x", "url": "https://fixture.test"}]},
            {**item, "content": [{"type": "reasoning_text", "text": {"reference": "rs_hidden"}}]},
            {"type": "reasoning", "id": "rs_hidden", "summary": []},
        ):
            assert proxy.post(ROUTE + "/v1/responses", headers=headers,
                              json={"model": "fixture", "input": [invalid]}).status_code == 400
        assert proxy.post(ROUTE + "/v1/responses", headers=headers, json={
            "model": "fixture", "input": [{**item, "content": [{"type": "reasoning_text", "text": "x" * 2_000}]}],
        }).status_code == 429
        assert not calls
        assert proxy.post(ROUTE + "/v1/responses", headers=headers,
                          json={"model": "fixture", "input": [item]}).status_code == 200
    assert calls[0]["input"] == [item]


class Stream(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            await asyncio.sleep(0)
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk


def responses_usage(total, hit, output, reasoning):
    return {
        "input_tokens": total, "input_tokens_details": {"cached_tokens": hit},
        "output_tokens": output, "output_tokens_details": {"reasoning_tokens": reasoning},
    }


def completion_event(usage):
    return b"data: " + json.dumps({
        "type": "response.completed", "response": {"usage": usage},
    }).encode() + b"\r\n\r\n"


@pytest.mark.parametrize("media_type", ["text/event-stream", None])
def test_responses_stream_preserves_bytes_and_prices_terminal_usage(media_type):
    from repo_research.meter_proxy import create_meter_app

    body = b'{  "stream" : true,\r\n  "model": "fixture", "input" : "\\u4f60" }'
    terminal = completion_event(responses_usage(13, 9, 3, 2))
    wire = b": heartbeat\r\n\r\n" + terminal

    def upstream(request):
        assert request.url == "https://fixture.test/v1/responses?trace=a%2Bb"
        assert request.content == body
        assert request.headers.get_list("x-cache-key") == ["first", "second"]
        assert request.headers["openai-beta"] == "responses=v1"
        assert request.headers["authorization"] == "Bearer fixture"
        assert "x-local" not in request.headers
        headers = {"content-type": media_type} if media_type else {}
        return httpx.Response(200, headers=headers,
                              stream=Stream(wire[:13], wire[13:41], wire[41:]))

    app = create_meter_app("https://fixture.test/v1", price_book=PRICE,
                           upstream_transport=httpx.MockTransport(upstream))
    with TestClient(app) as client:
        response = client.post(ROUTE + "/v1/responses?trace=a%2Bb", content=body, headers=[
            ("x-cache-key", "first"), ("x-cache-key", "second"),
            ("openai-beta", "responses=v1"), ("authorization", "Bearer fixture"),
            ("connection", "x-local"), ("x-local", "hop"),
            ("content-type", "application/json"),
        ])
        ledger = client.get(ROUTE + "/ledger").json()

    assert response.content == wire
    assert response.headers.get("content-type") == media_type
    assert len(ledger["attempts"]) == 1
    attempt = ledger["attempts"][0]
    assert attempt["transport_protocol"] == "responses"
    assert attempt["usage_known"] is True
    assert attempt["price_book"]["version"] == "fixture"
    assert [attempt[key] for key in
            ("hit_tokens", "miss_tokens", "output_tokens", "reasoning_tokens", "spent_micro")] == [
        9, 4, 3, 2, 7,
    ]
    assert ledger["summary"]["cache_hit_rate"] == pytest.approx(0.6923076923)


def test_external_meter_keeps_provider_key_private_and_locks_the_route():
    from repo_research.meter_proxy import ExternalMeterAccess, create_meter_app

    transport_key = "client-" + "c" * 32
    report_key = "ledger-" + "l" * 32
    access = ExternalMeterAccess("case-a", "ours", "fixture", transport_key, report_key,
                                 "upstream-only", max_attempts=1)
    admissions = {"Authorization": f"Bearer {transport_key}"}
    reporting = {"Authorization": f"Bearer {report_key}"}
    body = b'{"model":"fixture", "input":"check"}'
    seen = []

    def upstream(request):
        seen.append(request)
        assert request.url == "https://fixture.test/v1/responses"
        assert request.headers.get_list("authorization") == ["Bearer upstream-only"]
        assert "cookie" not in request.headers
        assert request.content == body
        return httpx.Response(200, json={"usage": responses_usage(3, 1, 1, 0)})

    app = create_meter_app("https://fixture.test/v1", price_book=PRICE, external_access=access,
                           upstream_transport=httpx.MockTransport(upstream))
    url = ROUTE + "/v1/responses"
    with TestClient(app) as client:
        assert client.post(url, content=body).status_code == 403
        assert client.post(url, headers=reporting, content=body).status_code == 403
        assert client.post("/meter/case-b/ours/v1/responses", headers=admissions, content=body).status_code == 404
        assert client.post(ROUTE + "/v1/files", headers=admissions, content=body).status_code == 404
        assert client.post(url + "?key=override", headers=admissions, content=body).status_code == 400
        assert client.post(url, headers=admissions, json={"model": "other"}).status_code == 400
        assert client.post(url, headers=admissions,
                           content=b'{"model":"other","model":"fixture"}').status_code == 400
        assert client.post(url, headers=admissions,
                           json={"model": "fixture", "tools": [{"type": "web_search"}]}).status_code == 400
        assert client.put(ROUTE + "/config", headers=admissions, json=PRICE.model_dump()).status_code == 403
        assert client.post(url, headers={**admissions, "Cookie": "local=private"}, content=body).status_code == 200
        assert client.post(url, headers=admissions, content=body).status_code == 429
        assert client.get(ROUTE + "/ledger", headers=admissions).status_code == 403
        ledger = client.get(ROUTE + "/ledger", headers=reporting)
        assert ledger.status_code == 200
        assert len(ledger.json()["attempts"]) == 1
        assert all(secret not in ledger.text for secret in ("upstream-only", transport_key, report_key))
    assert len(seen) == 1


def test_concurrent_ledgers_isolate_routes_and_label_both_chat_usage_formats():
    from repo_research.meter_proxy import create_meter_app

    async def exercise():
        all_sent = asyncio.Event()
        received = set()
        deepseek = b'data: {"choices":[],"usage":{"prompt_tokens":10,"prompt_cache_hit_tokens":6,' \
                   b'"prompt_cache_miss_tokens":4,"completion_tokens":5,' \
                   b'"completion_tokens_details":{"reasoning_tokens":3}}}\n\ndata: [DONE]\n\n'
        openai = b'{ "usage" : {"prompt_tokens":8,"prompt_tokens_details":{"cached_tokens":2},' \
                 b'"completion_tokens":1}, "choices":[] }\n'
        responses = b'{"usage":' + json.dumps(responses_usage(3, 1, 1, 1)).encode() + b'}'

        async def upstream(request):
            received.add(request.content)
            if len(received) == 3:
                all_sent.set()
            await asyncio.wait_for(all_sent.wait(), timeout=2)
            if request.content == b'{ "format": "deepseek" }':
                assert request.url.path == "/v1/chat/completions"
                return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                      stream=Stream(deepseek[:59], deepseek[59:]))
            if request.content == b'{ "format" : "openai" }':
                assert request.url.path == "/v1/chat/completions"
                return httpx.Response(200, headers={"content-type": "application/json"},
                                      stream=Stream(openai))
            return httpx.Response(200, content=responses)

        app = create_meter_app("https://fixture.test/v1", price_book=PRICE,
                               upstream_transport=httpx.MockTransport(upstream))
        routes = [ROUTE, "/meter/case-a/dsh", "/meter/case-b/ours"]
        override = {"version": "locked", "p_hit": 100_000, "p_miss": 200_000, "p_out": 300_000}
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://proxy.test",
        ) as client:
            assert (await client.put(routes[2] + "/config", json=override)).status_code == 200
            replies = await asyncio.gather(
                client.post(routes[0] + "/v1/responses", content=b"{ }"),
                client.post(routes[1] + "/v1/chat/completions", content=b'{ "format": "deepseek" }'),
                client.post(routes[2] + "/v1/chat/completions", content=b'{ "format" : "openai" }'),
            )
            assert [reply.content for reply in replies] == [responses, deepseek, openai]
            assert (await client.put(routes[2] + "/config", json=override)).status_code == 200
            assert (await client.put(routes[0] + "/config", json=override)).status_code == 409
            assert (await client.put(routes[2] + "/config", json={
                **override, "p_out": 0,
            })).status_code == 409
            for route, expected in zip(routes, [(1, 2, 1, 1, 2), (6, 4, 5, 3, 8), (2, 6, 1, 0, 2)]):
                ledger = (await client.get(route + "/ledger")).json()
                [attempt] = ledger["attempts"]
                for row in (attempt, ledger["summary"]):
                    assert tuple(row[field] for field in
                                 ("hit_tokens", "miss_tokens", "output_tokens", "reasoning_tokens",
                                  "spent_micro")) == expected
                if route != ROUTE:
                    assert attempt["transport_protocol"] == "chat_completions"
                    assert ledger["summary"]["transport_protocols"] == ["chat_completions"]
                    assert attempt["protocol_note"] == ledger["summary"]["protocol_note"] == (
                        "same_model_different_transport_protocol"
                    )
            projection = (await client.get("/meter/ledgers")).json()
            assert len(projection["ledgers"]) == 3
            assert projection["summary"] == {
                "attempt_count": 3, "unknown_usage_count": 0, "pending_count": 0,
                "anomaly_count": 0, "hit_tokens": 9, "miss_tokens": 12, "output_tokens": 7,
                "reasoning_tokens": 4, "spent_micro": 12, "cache_hit_rate": pytest.approx(0.4285714286),
                "transport_protocols": ["chat_completions", "responses"],
                "protocol_note": "same_model_different_transport_protocol",
            }

    asyncio.run(exercise())


@pytest.mark.parametrize(("tail", "reason"), [
    ((), "missing_terminal_usage"),
    ((httpx.ReadError("lost connection"),), "upstream_stream_interrupted"),
])
def test_unsettled_stream_attempts_remain_visible(tail, reason):
    from repo_research.meter_proxy import create_meter_app

    # This intermediate event has usage-shaped data, but cannot settle a Responses attempt.
    delta = b'data: {"type":"response.in_progress","response":{"usage":{"input_tokens":7,"output_tokens":1}}}\n\n'
    app = create_meter_app("https://fixture.test/v1", price_book=PRICE, upstream_transport=httpx.MockTransport(
        lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                 stream=Stream(delta, *tail)),
    ))
    with TestClient(app) as client:
        if tail:
            with pytest.raises(httpx.ReadError):
                client.post(ROUTE + "/v1/responses", content=b"{}")
        else:
            assert client.post(ROUTE + "/v1/responses", content=b"{}").content == delta
        ledger = client.get(ROUTE + "/ledger").json()

    [attempt] = ledger["attempts"]
    assert attempt["status_code"] == 200
    assert attempt["usage_known"] is False
    assert attempt["error"] == reason
    assert attempt["hit_tokens"] is attempt["miss_tokens"] is attempt["spent_micro"] is None
    assert ledger["summary"]["attempt_count"] == 1
    assert ledger["summary"]["unknown_usage_count"] == 1
    assert ledger["summary"]["pending_count"] == 0
    assert ledger["summary"]["anomaly_count"] == 1
    assert ledger["summary"]["spent_micro"] == 0
    assert ledger["summary"]["cache_hit_rate"] is None


@pytest.mark.asyncio
async def test_compressed_sse_is_observed_without_changing_wire_bytes():
    from repo_research.meter_proxy import create_meter_app

    terminal = completion_event(responses_usage(13, 9, 3, 2))
    wire = gzip.compress(terminal)

    def upstream(request):
        assert request.headers["accept-encoding"] == "gzip"
        return httpx.Response(200, headers={
            "content-type": "text/event-stream", "content-encoding": "gzip",
            "content-length": str(len(wire)),
        }, stream=Stream(wire[:7], wire[7:]))

    app = create_meter_app("https://fixture.test/v1", price_book=PRICE,
                           upstream_transport=httpx.MockTransport(upstream))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy.test",
    ) as client:
        async with client.stream("POST", ROUTE + "/v1/responses",
                                 content=b"{}", headers={"accept-encoding": "gzip"}) as response:
            assert response.headers["content-encoding"] == "gzip"
            assert b"".join([chunk async for chunk in response.aiter_raw()]) == wire
        attempt, = (await client.get(ROUTE + "/ledger")).json()["attempts"]
        assert attempt["usage_known"] is True
        assert attempt["spent_micro"] == 7


def test_cache_check_cli_runs_controlled_histories_and_reports_measured_cost(monkeypatch):
    from repo_research.cli import main
    from repo_research.meter_proxy import create_meter_app

    monkeypatch.setenv("API_KEY", "fixture")
    requests = []
    usages = iter([
        (1000, 100, 4, 1), (1020, 820, 3, 1),
        (1000, 90, 4, 1), (1020, 220, 2, 1),
        (1000, 80, 4, 1), (400, 40, 3, 1), (420, 350, 2, 1),
    ])

    def upstream(request):
        assert request.headers["authorization"] == "Bearer fixture"
        requests.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              stream=Stream(completion_event(responses_usage(*next(usages)))))

    stdout = io.StringIO()
    app = create_meter_app("https://fixture.test/v1", price_book=PRICE,
                           upstream_transport=httpx.MockTransport(upstream))
    with TestClient(app) as proxy:
        def through_proxy(request):
            response = proxy.request(request.method, request.url.raw_path.decode(), content=request.content,
                                     headers=request.headers.raw)
            return httpx.Response(response.status_code, stream=Stream(response.content), headers=response.headers.raw)

        assert main(["cache-check", "--proxy-url", "http://proxy.test", "--eval-case-id", "probe",
                     "--harness-id", "ours", "--model", "fixture"],
                    stdout=stdout, cache_transport=httpx.MockTransport(through_proxy)) == 0

    report = json.loads(stdout.getvalue())
    assert report["complete"] is True
    assert report["eval_case_id"] == "probe"
    assert report["price_book"]["version"] == "fixture"
    assert report["spent_micro"] == 2524
    assert list(report["scenarios"]) == ["append", "rewrite", "reset"]
    append, rewrite, reset = report["scenarios"].values()
    assert [round_["phase"] for round_ in reset["rounds"]] == ["baseline", "reheat", "follow_up"]
    expected = [
        (100, 900, 478), (820, 200, 308), (90, 910, 481), (220, 800, 457),
        (80, 920, 483), (40, 360, 193), (350, 70, 124),
    ]
    measured = [round_ for scenario in (append, rewrite, reset) for round_ in scenario["rounds"]]
    assert len({round_["attempt_id"] for round_ in measured}) == 7
    assert [(row["hit_tokens"], row["miss_tokens"], row["spent_micro"]) for row in measured] == expected
    assert append["rounds"][1]["hit_rate_delta"] == pytest.approx(0.7039215686)
    assert rewrite["rounds"][1]["hit_rate_delta"] == pytest.approx(0.1256862745)
    assert reset["first_reheat"] == reset["rounds"][1]
    assert reset["first_reheat"]["cache_hit_rate"] == pytest.approx(0.1)
    assert reset["rounds"][2]["hit_rate_delta"] == pytest.approx(0.7333333333)

    histories = [payload.pop("input") for payload in requests]
    assert all(payload == requests[0] for payload in requests)
    assert requests[0]["tools"] and requests[0]["model"] == "fixture"
    assert requests[0]["store"] is False and requests[0]["stream"] is True
    assert "previous_response_id" not in requests[0]
    assert all(history[0] == histories[0][0] for history in histories)
    assert histories[1][:-1] == histories[0]
    rewritten = histories[3][:-1]
    changes = [(before, after) for before, after in zip(histories[2], rewritten) if before != after]
    [(before, after)] = changes
    assert before["type"] == after["type"] == "function_call_output"
    assert before["call_id"] == after["call_id"]
    assert histories[6][:-1] == histories[5]
    assert histories[5][-3:-1] == histories[4][-3:-1]
    assert set(json.loads(histories[5][1]["content"])) == {"summary", "open_questions"}
    assert len(histories[5]) < len(histories[4])
    for history in histories:
        calls = [item["call_id"] for item in history if item["type"] == "function_call"]
        outputs = [item["call_id"] for item in history if item["type"] == "function_call_output"]
        assert calls == outputs
