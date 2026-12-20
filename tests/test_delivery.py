import json

import httpx
import pytest
from fastapi.testclient import TestClient

from repo_research.app import create_app
from test_app import completed, structured_message
from test_search_proof import finish, run_plan


@pytest.mark.parametrize("answer", [False, True])
def test_empty_deep_turn_has_exactly_one_recovery_opportunity(data_dir, remote, answer):
    bare, commit = remote
    calls = []

    def respond(request):
        body = json.loads(request.content)
        stage = body.get("text", {}).get("format", {}).get("name", "research")
        calls.append(stage)
        if stage == "skim":
            output = [structured_message(dict(positioning="", technology_stack=[], information_gaps=[],
                                              hard_constraint_assessment=[], claims=[]), message_id="skim")]
        elif stage == "claim_review":
            packet = json.loads(body["input"][-1]["content"])["repository_data"]
            output = [structured_message(dict(status="SUPPORTED", review_notes="Fixture source checked",
                                              evidence_ids=[packet["evidence"][0]["evidence_id"]]),
                                         message_id="review")]
        elif answer and calls.count("research") == 2:
            output = [dict(type="function_call", name="read", call_id="read",
                           arguments=json.dumps(dict(path="README.md", start_line=3, end_line=3)))]
        elif answer and calls.count("research") == 3:
            evidence = json.loads(body["input"][-1]["output"])["evidence_id"]
            output = [dict(type="function_call", name="record_claim", call_id="claim",
                           arguments=json.dumps(dict(rubric="architecture", statement="README says hello.",
                                                     evidence_ids=[evidence])))]
        else:
            output = finish()
        return httpx.Response(200, text=completed(output))

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        result = run_plan(client, repositories=[dict(repo_identity="a/b", ref=commit, depth="DEEP")])
        events = client.get("/runs/" + result["run_id"] + "/events").json()
    assert sum(e["type"] == "SUPPLEMENT_STARTED" for e in events) == 1
    assert result["state"] == ("DONE" if answer else "PARTIAL")
    assert result["report"]["coverage"][0]["coverage_status"] == ("EVIDENCED" if answer else "UNRESOLVED")
    assert result["report"]["tasks"][0]["status"] == ("SATISFIED" if answer else "UNANSWERED")
    assert calls.count("research") == (4 if answer else 2)
    assert result["budget"]["reserved_micro"] == 0
