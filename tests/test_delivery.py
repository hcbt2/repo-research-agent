import json

import httpx
import pytest
from fastapi.testclient import TestClient

from repo_research.app import create_app
from test_app import completed, structured_message
from test_search_proof import finish, run_plan


@pytest.mark.parametrize("answer", [False, True, "repeat_skim"])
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
                           arguments=json.dumps(dict(path="README.md" if answer == "repeat_skim" else "module.py",
                                                     start_line=3, end_line=3)))]
        elif answer and calls.count("research") == 3:
            evidence = json.loads(body["input"][-1]["output"])["evidence_id"]
            output = [dict(type="function_call", name="record_claim", call_id="claim",
                           arguments=json.dumps(dict(rubric="architecture", statement="The third line contains third.",
                                                     evidence_ids=[evidence])))]
        else:
            if answer == "repeat_skim" and calls.count("research") == 4:
                assert "new source" in body["input"][-1]["output"]
            output = finish()
        return httpx.Response(200, text=completed(output))

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        result = run_plan(client, repositories=[dict(repo_identity="a/b", ref=commit, depth="DEEP")])
        events = client.get("/runs/" + result["run_id"] + "/events").json()
    recovered = answer is True
    assert sum(e["type"] == "SUPPLEMENT_STARTED" for e in events) == 1
    assert result["state"] == ("DONE" if recovered else "PARTIAL")
    assert result["report"]["coverage"][0]["coverage_status"] == ("EVIDENCED" if recovered else "UNRESOLVED")
    assert result["report"]["tasks"][0]["status"] == ("SATISFIED" if recovered else "UNANSWERED")
    assert calls.count("research") == (4 if answer else 2)
    assert result["budget"]["reserved_micro"] == 0


def test_untrusted_skim_task_id_cannot_override_the_approved_plan(data_dir, remote):
    bare, commit = remote

    def respond(request):
        body = json.loads(request.content)
        stage = body["text"]["format"]["name"]
        packet = json.loads(body["input"][-1]["content"])
        if stage == "skim":
            value = dict(positioning="", technology_stack=[], information_gaps=[],
                         hard_constraint_assessment=[], claims=[dict(
                             task_id="not-approved", rubric="architecture", statement="Source checked",
                             evidence_ids=[packet["files"][0]["evidence_id"]])])
        else:
            assert stage == "claim_review"
            assert packet["objective"]["task_id"] != "not-approved"
            value = dict(status="SUPPORTED", review_notes="Direct source checked",
                         evidence_ids=[packet["repository_data"]["evidence"][0]["evidence_id"]])
        return httpx.Response(200, text=completed([structured_message(value, message_id=stage)]))

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        result = run_plan(client, repositories=[dict(repo_identity="a/b", ref=commit, depth="SKIM")])
    task, = result["report"]["tasks"]
    assert task["status"] == "SATISFIED"
    assert "not-approved" not in json.dumps(result["report"])


def test_non_string_skim_hints_cannot_reject_siblings_or_replace_proof():
    from pydantic import ValidationError
    from repo_research.contracts import SkimOutput

    claim = dict(rubric="python", statement="Requires Python >=3.10", evidence_ids=["source"])
    data = dict(positioning="", technology_stack=[], information_gaps=[], hard_constraint_assessment=[],
                claims=[dict(claim, fact={"line": 3, "paths": ["setup.cfg"]}), claim])
    result = SkimOutput.model_validate(data)
    assert len(result.claims) == 2
    assert result.claims[0].fact is None
    assert result.claims[0].statement == claim["statement"]
    for invalid in (dict(evidence_ids=[]), dict(statement=""), dict(unauthorized=True)):
        with pytest.raises(ValidationError):
            SkimOutput.model_validate({**data, "claims": [{**data["claims"][0], **invalid}]})
