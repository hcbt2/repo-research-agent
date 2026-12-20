import io
import json
import os
import subprocess

import httpx
import pytest
from fastapi.testclient import TestClient

from repo_research.app import create_app
from repo_research.cli import main
from test_app import review_response, completed, create_run, decide, skim_message, structured_message
from test_search_proof import call, finish, tool_results


def followup_fixture(request):
    body = json.loads(request.content)
    name = body["text"]["format"]["name"]
    packet = json.loads(body["input"][-1]["content"])
    if name == "claim_review":
        return review_response()
    if name == "skim":
        output = skim_message(packet["files"][0]["evidence_id"])
    else:
        assert name == "followup"
        evidence, *_ = packet["repository_data"]["evidence"]
        claim, *_ = packet["repository_data"]["claims"]
        output = structured_message({
            "answer": "The repository documents this behavior.",
            "cited_evidence_ids": [evidence["evidence_id"]],
            "cited_claim_ids": [claim["claim_id"]],
            "cited_verdict_ids": [],
        }, message_id="answer")
    return httpx.Response(200, text=completed([output]))


def test_followup_persists_its_own_bill_and_preserves_the_sealed_run(data_dir, remote):
    bare, commit = remote
    looked_up = []

    def respond(request):
        body = json.loads(request.content)
        if body["text"]["format"]["name"] != "followup":
            return followup_fixture(request)
        packet = json.loads(body["input"][-1]["content"])["repository_data"]
        if "lookup_results" not in packet:
            snapshot, = packet["snapshots"]
            return httpx.Response(200, text=completed([structured_message({
                "answer": "Checking the sealed snapshot.",
                "cited_evidence_ids": [], "cited_claim_ids": [], "cited_verdict_ids": [],
                "requests": [
                    {"tool": "list", "snapshot_id": snapshot["snapshot_id"], "arguments": {}},
                    {"tool": "list", "snapshot_id": "foreign", "arguments": {}},
                ],
            }, message_id="lookup")]))
        looked_up.extend(packet["lookup_results"])
        return followup_fixture(request)

    app = create_app(data_dir, remote_source=lambda _: str(bare),
                     model_transport=httpx.MockTransport(respond))
    with TestClient(app) as client:
        initial = create_run(client, repositories=[
            {"repo_identity": "example/project", "ref": commit, "depth": "SKIM"},
        ])
        endpoint = f"/runs/{initial['run_id']}"
        assert client.post(f"{endpoint}/followups", json={"question": "Why?"}).status_code == 409
        assert decide(client, initial, "spec").status_code == 200
        assert decide(client, client.get(endpoint).json(), "plan").status_code == 200
        sealed = client.get(endpoint).json()
        original_events = client.get(f"{endpoint}/events").json()
        response = client.post(f"{endpoint}/followups", json={"question": "What backs the architecture claim?"})
        assert response.status_code == 201, response.text
        answer = response.json()
        assert answer["spent_micro"] == 6 and answer["spent_tokens"] == 26
        assert looked_up[0]["files"] == ["README.md", "module.py", "pyproject.toml"]
        assert "error" in looked_up[1]
        evidence, = answer["cited_evidence_ids"]
        assert evidence in sealed["report"]["evidence"]
        assert client.get(f"{endpoint}/evidence/{evidence}").status_code == 200
        after = client.get(endpoint).json()
        assert after.pop("followups") == [answer]
        sealed.pop("followups")
        assert after == sealed
        assert client.get(f"{endpoint}/events").json() == original_events
    with TestClient(app) as client:
        assert client.get(f"{endpoint}/followups").json() == [answer]


def advance_commit(data_dir, bare, changed_path):
    source = data_dir / "source"
    env = os.environ | {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}

    def git(*args):
        return subprocess.check_output([
            "git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args,
        ], cwd=source, env=env, stderr=subprocess.PIPE).decode().strip()

    (source / changed_path).write_text("replaced in v2\n", encoding="utf-8")
    git("add", changed_path)
    git("commit", "-m", "v2")
    git("push", str(bare), "HEAD:refs/heads/main")
    return git("rev-parse", "HEAD")


@pytest.mark.parametrize(("changed_path", "reuse"), [
    (None, "UNCHANGED_CLONED"),
    ("notes.txt", "INCREMENTAL_CARRYOVER"),
    ("pyproject.toml", "DIRTY_REVERIFY"),
])
def test_derived_plan_applies_conservative_reuse(data_dir, remote, changed_path, reuse):
    bare, commit = remote
    target = advance_commit(data_dir, bare, changed_path) if changed_path else commit
    sent = []

    def respond(request):
        body = json.loads(request.content)
        if body.get("tools"):
            packet = json.loads(body["input"][1]["content"])
            assert packet["repository_data"]["dirty_leads"][0]["path"] == "README.md"
            sent.append("deep")
            return httpx.Response(200, text=completed([structured_message("done", message_id="done")]))
        sent.append(body["text"]["format"]["name"])
        return followup_fixture(request)

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        baseline = create_run(client, repositories=[
            {"repo_identity": "example/project", "ref": commit, "depth": "SKIM"},
        ])
        base = f"/runs/{baseline['run_id']}"
        assert decide(client, baseline, "spec").status_code == 200
        assert decide(client, client.get(base).json(), "plan").status_code == 200
        sealed = client.get(base).json()
        claim, = sealed["report"]["matrix"][0]["cells"]["architecture"]["claims"]

        response = client.post(f"/sessions/{baseline['session_id']}/runs", json={
            "baseline_run_id": baseline["run_id"],
            "repositories": [{"repo_identity": "example/project", "ref": target}],
            "budget_micro": 100_000, "token_limit": 100_000,
        })
        assert response.status_code == 201, response.text
        derived = response.json()
        assert derived["baseline_run_id"] == baseline["run_id"]
        assert derived["state"] == "WAIT_PLAN"
        assert [item["subject"] for item in derived["approvals"]] == ["ResearchPlan"]
        candidate, = derived["approval"]["body"]["snapshots"]
        assert candidate["reuse_mode"] == reuse and candidate["commit_sha"] == target
        assert sent == ["skim", "claim_review"]

        assert decide(client, derived, "plan").status_code == 200
        result = client.get(f"/runs/{derived['run_id']}").json()
        assert client.get(base).json() == sealed
        claims = result["report"]["matrix"][0]["cells"]["architecture"]["claims"]
        if reuse == "DIRTY_REVERIFY":
            assert not claims
            assert candidate["dirty_leads"][0]["baseline_claim_id"] == claim["claim_id"]
            assert sent == ["skim", "claim_review", "deep", "deep"]
        else:
            cloned, = claims
            assert cloned["inherited_from_claim_id"] == claim["claim_id"]
            assert cloned["claim_id"] != claim["claim_id"]
            evidence_id, = cloned["evidence_ids"]
            evidence = result["report"]["evidence"][evidence_id]
            assert evidence["commit_sha"] == target
            assert evidence["inherited_from_evidence_id"] == claim["evidence_ids"][0]
            assert client.get(f"{base}/evidence/{evidence_id}").status_code == 404
            assert sent == ["skim", "claim_review"]


def test_config_change_replaces_stale_claim_in_new_comparison(data_dir, remote):
    bare, old = remote
    new = advance_commit(data_dir, bare, "pyproject.toml")
    sent = []

    def respond(request):
        body = json.loads(request.content)
        packet = json.loads(body["input"][-1]["content"]) if not body.get("tools") else {}
        stage = body.get("text", {}).get("format", {}).get("name", "deep")
        sent.append(stage)
        if stage == "skim":
            return followup_fixture(request)
        if stage == "deep":
            if not (results := tool_results(body)):
                initial = json.loads(body["input"][1]["content"])["repository_data"]
                assert initial["snapshot"]["repo_identity"] == "example/update"
                assert initial["dirty_leads"][0]["statement"] == "Python project"
                output = [call("new-read", "read", path="pyproject.toml", start_line=1, end_line=1)]
            elif "new-claim" not in results:
                output = [call("new-claim", "record_claim", rubric="architecture", scope="LOCAL",
                               statement="Updated manifest breaks the old integration",
                               evidence_ids=[results["new-read"]["evidence_id"]])]
            else:
                output = finish()
        elif stage == "synthesis":
            rows = packet["repository_data"]["snapshots"]
            findings = [row["cells"]["architecture"]["claims"][0] for row in rows]
            conclusion = ("Old manifests agree" if findings[0]["statement"] == "Python project"
                          else "Updated integration diverges from the baseline")
            output = [structured_message({"verdicts": [{
                "kind": "COMPARISON", "rubric": "architecture", "conclusion": conclusion,
                "sides": [{"snapshot_id": row["snapshot_id"], "claim_ids": [claim["claim_id"]],
                           "evidence_ids": claim["evidence_ids"]} for row, claim in zip(rows, findings)],
            }]}, message_id=stage)]
        else:
            assert stage in {"claim_review", "verdict_review"}
            output = [structured_message({"status": "SUPPORTED", "review_notes": "Both sides checked"},
                                         message_id=stage)]
        return httpx.Response(200, text=completed(output))

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        baseline = create_run(client, repositories=[
            {"repo_identity": f"example/{name}", "ref": old, "depth": "SKIM"}
            for name in ("update", "stable")
        ])
        base = f"/runs/{baseline['run_id']}"
        assert decide(client, baseline, "spec").status_code == 200
        assert decide(client, client.get(base).json(), "plan").status_code == 200
        before = client.get(base).json()
        response = client.post(f"/sessions/{baseline['session_id']}/runs", json={
            "baseline_run_id": baseline["run_id"], "budget_micro": 100_000, "token_limit": 100_000,
            "repositories": [{"repo_identity": "example/update", "ref": new}],
        })
        assert response.status_code == 201, response.text
        derived = response.json()
        assert derived["state"] == "WAIT_PLAN"
        assert decide(client, derived, "plan").status_code == 200
        after = client.get(f"/runs/{derived['run_id']}").json()
        assert client.get(base).json() == before
    assert before["report"]["verdicts"][0]["conclusion"] == "Old manifests agree"
    assert after["report"]["verdicts"][0]["conclusion"] == "Updated integration diverges from the baseline"
    assert sent.count("skim") == sent.count("synthesis") == 2


def test_cli_followup_and_unchanged_derivation_share_the_original_session(data_dir, remote):
    bare, commit = remote
    stages = []

    def respond(request):
        stages.append(json.loads(request.content)["text"]["format"]["name"])
        return followup_fixture(request)

    def run(args, payload=None):
        out, err = io.StringIO(), io.StringIO()
        code = main(args, data_dir=data_dir, remote_source=lambda _: str(bare),
                    model_transport=httpx.MockTransport(respond), stdout=out, stderr=err,
                    stdin=io.StringIO(json.dumps(payload)))
        assert code == 0, err.getvalue()
        return json.loads(out.getvalue())

    limits = {"budget_micro": 100_000, "token_limit": 100_000}
    baseline = run(["run", "-"], {
        **limits, "rubric": ["architecture"],
        "repositories": [{"repo_identity": "example/project", "ref": commit, "depth": "SKIM"}],
    })
    answer = run(["followup", baseline["run_id"], "What is supported?"])
    assert answer["session_id"] == baseline["session_id"]
    derived = run(["run", "-"], {**limits, "baseline_run_id": baseline["run_id"]})
    assert derived["session_id"] == baseline["session_id"]
    assert derived["budget"]["spent_micro"] == 0
    assert stages == ["skim", "claim_review", "followup"]
