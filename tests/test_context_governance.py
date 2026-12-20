import json
import os
import subprocess

import httpx
import pytest
from fastapi.testclient import TestClient

from repo_research.app import create_app
from test_app import completed, skim_message, structured_message
from test_search_proof import call, finish, run_plan, tool_results


@pytest.fixture
def large_remote(data_dir, remote):
    bare, _ = remote
    source = data_dir / "source"
    env = os.environ | {
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "TMP": str(data_dir), "TEMP": str(data_dir), "TMPDIR": str(data_dir),
    }

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
             "-c", "core.autocrlf=false", *args], cwd=source, env=env, stderr=subprocess.PIPE,
        ).decode().strip()

    (source / "large.py").write_bytes(("needle " + "界" * 100 + "\n").encode() * 230)
    (source / "many.py").write_bytes(b"x\n" * 121)
    for index in range(45):
        (source / f"match-{index:02}.py").write_text("needle\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "large outputs")
    git("push", str(bare), "HEAD:refs/heads/main")
    return bare, git("rev-parse", "HEAD")


def test_offload_and_retrieve_are_bound_to_run_and_snapshot(data_dir, large_remote):
    bare, commit = large_remote
    requests = []
    handles = {}
    first_run = None

    def respond(request):
        nonlocal first_run
        body = json.loads(request.content)
        assert request.url.path == "/v1/responses"
        assert "previous_response_id" not in body
        if not body.get("tools"):
            stage = body["text"]["format"]["name"]
            packet = json.loads(body["input"][-1]["content"])
            if stage == "skim":
                return httpx.Response(200, text=completed([skim_message(packet["files"][0]["evidence_id"])]))
            value = {"verdicts": []} if stage == "synthesis" else {"status": "SUPPORTED", "review_notes": "Supported"}
            return httpx.Response(200, text=completed([structured_message(value, message_id=stage)]))
        requests.append(body)
        results = tool_results(body)
        if len(requests) == 1:
            output = [
                call("read", "read", path="large.py", start_line=1, end_line=230),
                call("read-bytes", "read", path="large.py", start_line=1, end_line=20),
                call("read-lines", "read", path="many.py", start_line=1, end_line=121),
                call("list", "list"),
                call("search", "search", query="needle", limit=50),
            ]
        elif len(requests) == 2:
            for name in ("read", "read-bytes", "read-lines", "list", "search"):
                preview = results[name]
                assert preview["offloaded"] is True
                handles[name] = preview["handle_id"]
            read = results["read"]
            first_run = read["run_id"]
            assert read["total_lines"] == 230
            assert read["byte_end"] == 70_840
            assert len(read["text"].encode("utf-8")) <= 6144
            assert len(read["text"].splitlines()) <= 120
            assert read["start_line"] == 1 and read["end_line"] == 230
            assert read["sha256"] == "877da3024ae9b3f5a90d79f137a58922a015c47c973ff25b8322b685a4b22e0d"
            assert results["read-bytes"]["total_lines"] == 20
            assert results["read-bytes"]["byte_end"] == 6160
            assert results["read-lines"]["text"] == "x\n" * 120
            assert results["read-lines"]["total_lines"] == 121
            assert results["read-lines"]["byte_end"] == 242
            assert len(results["list"]["files"]) == len(results["search"]["hits"]) == 40
            for name, count in (("list", 50), ("search", 46)):
                assert results[name]["total_entries"] == count
            output = [
                call("read-page", "retrieve", handle_id=handles["read"], offset=read["next_offset"]),
                call("list-page", "retrieve", handle_id=handles["list"], offset=40),
                call("search-page", "retrieve", handle_id=handles["search"], offset=40),
                call("evidence-page", "retrieve", evidence_id=read["evidence_id"], offset=read["next_offset"]),
            ]
        elif len(requests) == 3:
            read = results["read"]
            expected = ("needle " + "界" * 100 + "\n").encode() * 230
            artifact = json.loads((data_dir / "artifacts" / first_run / f"{handles['read']}.json").read_text("utf-8"))
            assert artifact["payload"]["text"].encode() == expected
            page = results["read-page"]
            start, end = read["next_offset"], page["next_offset"]
            assert page["text"].encode() == expected[start:end]
            assert page["text"] == results["evidence-page"]["text"]
            assert page["evidence_id"] == read["evidence_id"]
            assert len(results["list-page"]["files"]) == 10
            assert len(results["search-page"]["hits"]) == 6
            output = finish()
        elif not results:
            output = [call("foreign", "retrieve", handle_id=handles["read"])]
        else:
            assert results["foreign"]["code"] == "ARTIFACT_SCOPE"
            output = finish()
        return httpx.Response(200, text=completed(output))

    first = {"repo_identity": "example/first", "ref": commit}
    second = {"repo_identity": "example/second", "ref": commit}
    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        assert run_plan(client, repositories=[first, second], max_concurrency=1)["state"] == "DONE"
        assert run_plan(client, repositories=[first])["state"] == "DONE"
        events = client.get(f"/runs/{first_run}/events").json()
    offloads = {event["handle_id"]: event for event in events if event["type"] == "ARTIFACT_OFFLOADED"}
    assert offloads.keys() == set(handles.values())
    assert offloads[handles["read"]]["original_bytes"] == 70_840
    assert offloads[handles["read-lines"]]["original_bytes"] == 242
    assert offloads[handles["search"]]["total_entries"] == 46
    for body in requests:
        assert [tool["name"] for tool in body["tools"]] == ["list", "search", "read", "retrieve", "record_claim"]
        assert body["input"][0] == requests[0]["input"][0]
        calls = {item["call_id"] for item in body["input"] if item.get("type") == "function_call"}
        assert calls == tool_results(body).keys()
    assert requests[2]["input"][:len(requests[1]["input"])] == requests[1]["input"]


@pytest.mark.parametrize("mode", ["structured", "invalid", "timeout", "budget", "hard", "uneconomical", "offload_only"])
def test_checkpoint_reset_at_paired_safe_point(data_dir, large_remote, mode):
    bare, commit = large_remote
    bodies = []
    claim_id = evidence_id = None
    first_batch = []
    hard = mode == "hard"
    resets = mode not in {"uneconomical", "offload_only"}

    def respond(request):
        nonlocal claim_id, evidence_id, first_batch
        body = json.loads(request.content)
        assert "previous_response_id" not in body
        stage = body.get("text", {}).get("format", {}).get("name")
        if stage == "skim":
            packet = json.loads(body["input"][-1]["content"])
            return httpx.Response(200, text=completed([skim_message(packet["files"][0]["evidence_id"])]))
        if stage in {"claim_review", "synthesis", "verdict_review"}:
            value = {"verdicts": []} if stage == "synthesis" else {"status": "SUPPORTED", "review_notes": "Supported"}
            return httpx.Response(200, text=completed([structured_message(value, message_id=stage)]))
        bodies.append(body)
        history = body["input"]
        results = tool_results(body)
        calls = [item["call_id"] for item in history if item.get("type") == "function_call"]
        assert calls == list(results)
        if not body.get("tools"):
            assert mode in {"structured", "invalid", "timeout"}
            assert body["tool_choice"] == "none"
            assert body["text"]["format"]["name"] == "checkpoint"
            assert "claim" in results
            if mode == "timeout":
                raise httpx.ReadTimeout("scripted timeout", request=request)
            message = finish()[0]
            message["content"][0]["text"] = (
                "{}" if mode == "invalid" else '{"summary":"Found the needle.","open_questions":["Where next?"]}'
            )
            return httpx.Response(200, text=completed([message]))
        packet = json.loads(history[1]["content"])
        if "checkpoint" in packet:
            assert resets
            checkpoint = packet["checkpoint"]
            assert checkpoint["context_epoch"] == 1
            assert evidence_id in {item["evidence_id"] for item in checkpoint["evidence"]}
            assert any(item["query"] == "missing" for item in checkpoint["search_results"])
            if mode == "structured":
                assert checkpoint["summary"] == "Found the needle."
                assert checkpoint["open_questions"] == ["Where next?"]
            assert [item.get("call_id") for item in history[2:]] == [
                "claim", "close-read", "claim", "close-read",
            ]
            claim_id = results["claim"]["claim_id"]
            output = finish()
        elif not results:
            output = [
                call(f"read-{index}", "read", path="large.py", start_line=1, end_line=230)
                for index in range(2)
            ] + [call("search", "search", query="missing")]
        elif "claim" not in results:
            assert results["read-0"]["offloaded"]
            evidence_id = results["read-0"]["evidence_id"]
            first_batch = history
            output = [
                call("claim", "record_claim", rubric="architecture",
                     statement="The source contains the needle.", evidence_ids=[evidence_id]),
                call("close-read", "read", path="large.py", start_line=1, end_line=18),
            ]
        else:
            assert history[:len(first_batch)] == first_batch
            assert not resets
            claim_id = results["claim"]["claim_id"]
            output = finish()
        assert [tool["name"] for tool in body["tools"]] == ["list", "search", "read", "retrieve", "record_claim"]
        return httpx.Response(200, text=completed(output))

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        done = run_plan(client, repositories=[{"repo_identity": "example/project", "ref": commit}],
                        max_deep_turns=3 if mode == "uneconomical" else 30,
                        soft_token_limit=12_000 if hard else 4000,
                        hard_token_limit=12_000 if hard else 128_000,
                        context_strategy="offload_only" if mode == "offload_only" else "offload + reset",
                        budget_micro={"budget": 58_000, "timeout": 300_000}.get(mode, 150_000),
                        token_limit=300_000,
                        price_book={"version": "fixture", "p_hit": 4_000_000, "p_miss": 5_000_000,
                                    "p_out": 1000})
        events = client.get(f"/runs/{done['run_id']}/events").json()
    # The 230-line source exceeds the independent review window. Keep the
    # successful checkpoint, but never publish the unsupported broad claim.
    assert done["state"] == "PARTIAL", (done["report"]["matrix"], events)
    assert evidence_id in done["report"]["evidence"]
    deep, = [c for c in done["report"]["claim_verification"] if c["claim_id"] == claim_id]
    assert deep["status"] == "INSUFFICIENT"
    assert "truncated" in deep["review_notes"]
    assert claim_id in done["report"]["matrix"][0]["cells"]["architecture"]["unverified_claim_ids"]
    reset_events = [event for event in events if event["type"] == "CONTEXT_RESET"]
    assert len(reset_events) == int(resets)
    if resets:
        reset, = reset_events
        assert reset["fallback"] is (mode != "structured")
        assert reset["context_epoch"] == 1
        assert reset["last_committed_event_seq"] == reset["seq"] - 1
        assert reset["retained_protocol_items"] == 4
        if mode == "budget":
            assert reset["reason"] == "summary_budget"
    attempts = [event for event in events if event["type"] in {"ATTEMPT_SETTLED", "ATTEMPT_USAGE_UNKNOWN"}]
    assert len(attempts) == len(bodies) + 3
    if mode == "structured":
        assert done["budget"]["spent_micro"] == 343


def test_raw_caps_tool_json_and_uses_single_claim_only_turn(data_dir, large_remote):
    bare, commit = large_remote
    deep = []
    evidence_id = None

    def respond(request):
        nonlocal evidence_id
        body = json.loads(request.content)
        stage = body.get("text", {}).get("format", {}).get("name")
        if stage == "skim":
            packet = json.loads(body["input"][-1]["content"])
            return httpx.Response(200, text=completed([skim_message(packet["files"][0]["evidence_id"])]))
        if stage in {"claim_review", "synthesis", "verdict_review"}:
            value = {"verdicts": []} if stage == "synthesis" else {"status": "SUPPORTED", "review_notes": "Supported"}
            return httpx.Response(200, text=completed([structured_message(value, message_id=stage)]))
        deep.append(body)
        names = [tool["name"] for tool in body["tools"]]
        if len(deep) == 1:
            assert names == ["list", "search", "read", "retrieve", "record_claim"]
            output = [call("small", "read", path="large.py", start_line=1, end_line=10)]
        elif len(deep) == 2:
            small = tool_results(body)["small"]
            assert small["text"] == ("needle " + "界" * 100 + "\n") * 10
            assert "offloaded" not in small
            evidence_id = small["evidence_id"]
            output = [call("large", "read", path="large.py", start_line=1, end_line=230)]
        else:
            assert len(deep) == 3
            assert names == ["record_claim"]
            large_json = next(item["output"] for item in body["input"] if item.get("call_id") == "large"
                              and item.get("type") == "function_call_output")
            large = json.loads(large_json)
            assert 65_530 <= len(large_json.encode("utf-8")) <= 65_536
            assert large["transport_truncated"] is True
            assert "handle_id" not in large
            output = [
                call("denied", "read", path="large.py", start_line=1, end_line=1),
                call("final", "record_claim", rubric="architecture", statement="Final finding",
                     evidence_ids=[evidence_id]),
            ]
        return httpx.Response(200, text=completed(output))

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        done = run_plan(client, repositories=[{"repo_identity": "example/project", "ref": commit}],
                        context_strategy="raw_capped", hard_token_limit=38_000)
        events = client.get(f"/runs/{done['run_id']}/events").json()
    assert done["state"] == "DONE"
    assert [item["statement"] for item in done["report"]["matrix"][0]["cells"]["architecture"]["claims"]
            if item["source"] == "DEEP"] == ["Final finding"]
    assert not (data_dir / "artifacts").exists()
    assert not any(event["type"] in {"ARTIFACT_OFFLOADED", "CONTEXT_RESET"} for event in events)
