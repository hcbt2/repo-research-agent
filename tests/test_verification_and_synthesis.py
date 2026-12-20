import json

import httpx
import pytest
from fastapi.testclient import TestClient

from repo_research.app import create_app
from test_app import completed, create_run, decide, skim_message
from test_search_proof import call, finish, run_plan, tool_results


def reply(value):
    return httpx.Response(200, text=completed([{
        "type": "message", "content": [{"type": "output_text", "text": json.dumps(value)}],
    }]))


def test_high_risk_claims_use_independent_source_review(data_dir, remote):
    bare, commit = remote
    reviewed = []

    def respond(request):
        body = json.loads(request.content)
        if body.get("tools"):
            results = tool_results(body)
            if not results:
                output = [call("source", "read", path="module.py", start_line=2, end_line=2),
                          call("entry", "read", path="pyproject.toml", start_line=1, end_line=1),
                          call("zero", "search", query="unavailable_hook")]
            elif "record-cross" in results:
                assert all("claim_id" in item for key, item in results.items() if key.startswith("record-"))
                output = finish()
            else:
                source = results["source"]["evidence_id"]
                entry = results["entry"]["evidence_id"]
                output = [
                    call("record-cross", "record_claim", rubric="architecture", scope="CROSS_FILE",
                         statement="The project connects the module to its manifest", evidence_ids=[source, entry]),
                    call("record-negative", "record_claim", rubric="absence", scope="NEGATIVE",
                         statement="There is no unavailable_hook marker", evidence_ids=[entry],
                         search_ids=[results["zero"]["search_id"]]),
                    call("record-hard", "record_claim", rubric="license", statement="Required license is present",
                         evidence_ids=[entry]),
                    call("record-local", "record_claim", rubric="architecture",
                         statement="The project never connects the module", evidence_ids=[source]),
                ]
            return httpx.Response(200, text=completed(output))
        stage = body["text"]["format"]["name"]
        packet = json.loads(body["input"][-1]["content"])
        if stage == "skim":
            return reply({"positioning": "", "technology_stack": [], "hard_constraint_assessment": [],
                          "information_gaps": [], "claims": []})
        assert stage == "claim_review"
        assert len(body["input"]) == 2 and body["tool_choice"] == "none"
        data = packet["repository_data"]
        reviewed.append(data["claim"]["statement"])
        if data["claim"]["scope"] == "NEGATIVE":
            assert data["searches"][0]["total_hits"] == 0
        for evidence in data["evidence"]:
            if evidence["path"] == "module.py":
                assert evidence["text"] == "second\r\n"
                assert evidence["sha256"] == "37b3eb22cd7722d9a009f7def5765a4f4caddbc7373ed999842bf84a55bcddd5"
        return reply({"status": "SUPPORTED", "review_notes": "The supplied slice supports the fixture claim.",
                      "constraint_status": "MET"})

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        done = run_plan(client, repositories=[{"repo_identity": "example/project", "ref": commit}],
                        rubric=["architecture", "absence", "license"], hard_constraints=["license"])
    assert sorted(reviewed) == sorted([
        "The project connects the module to its manifest", "There is no unavailable_hook marker",
        "Required license is present", "The project never connects the module",
    ])
    assert done["budget"]["spent_micro"] == 24
    assert done["report"]["matrix"][0]["cells"]["license"]["claims"][0]["review_notes"]

@pytest.mark.parametrize("second_status", ["SUPPORTED", "CONTRADICTED", "UNAVAILABLE"])
def test_only_one_targeted_repair_is_reviewed_and_accounted(data_dir, remote, second_status):
    bare, commit = remote
    skim_id = None
    calls = []

    def respond(request):
        nonlocal skim_id
        body = json.loads(request.content)
        if body.get("tools"):
            results = tool_results(body)
            assert {tool["name"] for tool in body["tools"]} == {
                "list", "search", "read", "retrieve", "record_claim",
            }
            packet = json.loads(body["input"][1]["content"])
            assert packet["repository_data"]["repair"]["review_notes"] == "Need production entry evidence"
            if not results:
                calls.append("repair")
                output = [call("source", "read", path="module.py", start_line=2, end_line=2)]
            elif "revised" not in results:
                evidence_id = results["source"]["evidence_id"]
                assert evidence_id != skim_id
                output = [
                    call("revised", "record_claim", rubric="architecture", scope="CROSS_FILE",
                         statement="Revised mechanism", evidence_ids=[skim_id, evidence_id]),
                    call("extra", "record_claim", rubric="architecture", scope="CROSS_FILE",
                         statement="Extra revision", evidence_ids=[evidence_id]),
                ]
            else:
                assert "claim_id" in results["revised"] and "error" in results["extra"]
                output = finish()
            return httpx.Response(200, text=completed(output))
        stage = body["text"]["format"]["name"]
        packet = json.loads(body["input"][1]["content"])
        calls.append(stage)
        if stage == "skim":
            skim_id = packet["files"][0]["evidence_id"]
            message = skim_message(skim_id)
            profile = json.loads(message["content"][0]["text"])
            profile["claims"][0].update(scope="CROSS_FILE")
            return reply(profile)
        assert stage == "claim_review"
        if packet["repository_data"]["claim"]["statement"] == "Python project":
            return reply({"status": "INSUFFICIENT", "review_notes": "Need production entry evidence"})
        assert second_status != "UNAVAILABLE"
        assert packet["repository_data"]["claim"]["statement"] == "Revised mechanism"
        assert len(packet["repository_data"]["evidence"]) == 2
        return reply({"status": second_status, "review_notes": "Revised review"})

    exhausted = second_status == "UNAVAILABLE"
    budget = {
        "budget_micro": 1036, "verify_floor_micro": 0, "synthesize_floor_micro": 0,
        "price_book": {"version": "floor", "p_hit": 0, "p_miss": 0, "p_out": 1_000_000},
    } if exhausted else {}
    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        done = run_plan(client, repositories=[{"repo_identity": "example/project", "ref": commit, "depth": "SKIM"}],
                        **budget)
        events = client.get(f"/runs/{done['run_id']}/events").json()
    assert calls == (["skim", "claim_review", "repair"] if exhausted
                     else ["skim", "claim_review", "repair", "claim_review"])
    assert done["budget"]["spent_micro"] == (15 if exhausted else 18)
    assert done["budget"]["reserved_micro"] == 0
    states = [event["type"] for event in events if event["type"] in {"RESEARCH", "VERIFY", "SYNTHESIZE"}]
    assert states == ["RESEARCH", "VERIFY", "SYNTHESIZE"]
    cell = done["report"]["matrix"][0]["cells"]["architecture"]
    claim, = done["report"]["claim_verification"]
    assert claim["repair_count"] == 1
    assert claim["status"] == ("INSUFFICIENT" if exhausted else second_status)
    assert cell["status"] == ("SUPPORTED" if second_status == "SUPPORTED" else "INSUFFICIENT")

def test_large_matrix_filters_then_batches_and_applies_verdict_gates(data_dir, remote):
    bare, commit = remote
    names = ("alpha", "beta", "broken", "pending", "delta", "epsilon")
    ids = {}
    citations = {}
    license_citations = {}
    batches = []
    stages = []

    def side(name):
        claim = citations[name]
        return {"snapshot_id": ids[name], "claim_ids": [claim["claim_id"]], "evidence_ids": claim["evidence_ids"]}

    def respond(request):
        body = json.loads(request.content)
        stage = body["text"]["format"]["name"]
        stages.append(stage)
        packet = json.loads(body["input"][-1]["content"])
        if stage == "skim":
            snapshot = packet["snapshot"]
            name = snapshot["repo_identity"].split("/")[1]
            ids[name] = snapshot["snapshot_id"]
            evidence = packet["files"][0]["evidence_id"]
            return reply({
                "positioning": "", "technology_stack": [], "hard_constraint_assessment": [], "information_gaps": [],
                "claims": [{"rubric": rubric, "statement": f"{name} {rubric}", "evidence_ids": [evidence]}
                           for rubric in ("architecture", "license", "build")
                           if (name, rubric) != ("pending", "build")],
            })
        if stage == "claim_review":
            data = packet["repository_data"]
            statement = data["claim"]["statement"]
            if data["claim"]["rubric"] == "license":
                name = statement.split()[0]
                license_citations[name] = {"snapshot_id": ids[name], "claim_ids": [data["claim"]["claim_id"]],
                                           "evidence_ids": [item["evidence_id"] for item in data["evidence"]]}
            return reply({"status": "SUPPORTED", "review_notes": "Source checked",
                          "constraint_status": "UNMET" if statement == "broken license" else "MET"})
        if stage == "synthesis_batch":
            rows = packet["repository_data"]["snapshots"]
            batches.append([row["snapshot_id"] for row in rows])
            for row in rows:
                name = row["repo_identity"].split("/")[1]
                citations[name] = row["cells"]["architecture"]["claims"][0]
                assert all(claim["status"] == "SUPPORTED"
                           for cell in row["cells"].values() for claim in cell["claims"])
            return reply({"selected_claim_ids": [claim["claim_id"] for row in rows
                                                  for cell in row["cells"].values() for claim in cell["claims"]]})
        if stage == "synthesis":
            assert [row["snapshot_id"] for row in packet["repository_data"]["snapshots"]] == [
                ids[name] for name in names if name != "broken"
            ]
            no_source = side("delta") | {"evidence_ids": []}
            return reply({"verdicts": [
                {"kind": "COMPARISON", "rubric": "architecture", "sides": [side("alpha"), no_source],
                 "conclusion": "Missing source on one side"},
                {"kind": "RECOMMENDATION", "rubric": "architecture", "sides": [side("alpha"), side("pending")],
                 "candidate_snapshot_id": ids["pending"], "conclusion": "Choose a candidate with unverified build"},
                {"kind": "RECOMMENDATION", "rubric": "license",
                 "sides": [license_citations["alpha"], license_citations["broken"]],
                 "candidate_snapshot_id": ids["broken"], "conclusion": "Put the filtered candidate back"},
                {"kind": "RECOMMENDATION", "rubric": "architecture", "sides": [side("alpha"), side("beta")],
                 "candidate_snapshot_id": ids["beta"], "conclusion": "Only skimmed, therefore lacks scheduling"},
                {"kind": "RECOMMENDATION", "rubric": "architecture", "sides": [side("alpha"), side("epsilon")],
                 "candidate_snapshot_id": ids["epsilon"], "conclusion": "Prefer epsilon based on verified source"},
            ]})
        assert stage == "verdict_review"
        verdict = packet["repository_data"]["verdict"]
        assert "Missing source" not in verdict["conclusion"]
        assert verdict.get("candidate_snapshot_id") not in {ids["pending"], ids["broken"]}
        assert len(packet["repository_data"]["constraint_claim_ids"]) == 2
        if "therefore" in verdict["conclusion"]:
            return reply({"status": "CONTRADICTED", "review_notes": "Skim coverage does not imply absence"})
        return reply({"status": "SUPPORTED", "review_notes": "Both sides support the conclusion"})

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        done = run_plan(client, repositories=[{"repo_identity": f"example/{name}", "ref": commit, "depth": "SKIM"}
                                             for name in names],
                        rubric=["architecture", "license", "build"], hard_constraints=["license", "build"],
                        synthesis_safe_token_limit=2900)
        events = client.get(f"/runs/{done['run_id']}/events").json()
    assert batches == [[ids[name] for name in ("alpha", "beta", "pending", "delta")], [ids["epsilon"]]]
    report = done["report"]
    assert list(report).index("matrix") < list(report).index("coverage") < list(report).index("verdicts")
    assert report["candidate_screening"][ids["broken"]]["status"] == "REJECTED"
    rejected, = [item for item in report["verdicts"] if item.get("candidate_snapshot_id") == ids["broken"]]
    assert rejected["status"] == "REJECTED"
    assert rejected["constraint_check"]["failed_constraints"] == ["license"]
    shortlist = {item["candidate_snapshot_id"]: item["status"] for item in report["recommendations"]}
    assert shortlist == {ids["pending"]: "DOWNGRADED", ids["beta"]: "DOWNGRADED", ids["epsilon"]: "SUPPORTED"}
    assert any(item["status"] == "DOWNGRADED" and item["sides"][1]["snapshot_id"] == ids["delta"]
               for item in report["verdicts"])
    assert [event["type"] for event in events if event["type"] in {"RESEARCH", "VERIFY", "SYNTHESIZE"}] == [
        "RESEARCH", "VERIFY", "SYNTHESIZE",
    ]
    assert stages.count("claim_review") == 17
    assert done["budget"]["spent_micro"] == 84
    assert done["budget"]["reserved_micro"] == 0

def test_phase_floors_fund_review_and_synthesis_after_research_allowance_is_exhausted(data_dir, remote):
    bare, commit = remote
    requests = []

    async def respond(request):
        body = json.loads(request.content)
        stage = body["text"]["format"]["name"]
        packet = json.loads(body["input"][-1]["content"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as access:
            running = (await access.get(target)).json()
        requests.append((stage, running["state"], running["budget"]["spent_micro"]))
        assert running["budget"]["reserved_micro"] == 1024
        if stage == "skim":
            output = skim_message(packet["files"][0]["evidence_id"])
            return httpx.Response(200, text=completed([output]))
        if stage == "claim_review":
            return reply({"status": "SUPPORTED", "constraint_status": "MET", "review_notes": "Confirmed"})
        if stage == "synthesis":
            rows = packet["repository_data"]["snapshots"]
            assert [row["coverage"] for row in rows] == ["SKIMMED", "SKIMMED", "BUDGET_EXHAUSTED"]
            sides = []
            for row in rows:
                claims = row["cells"]["architecture"]["claims"]
                sides.append({"snapshot_id": row["snapshot_id"],
                              "claim_ids": [claim["claim_id"] for claim in claims],
                              "evidence_ids": [key for claim in claims for key in claim["evidence_ids"]]})
            return reply({"verdicts": [
                {"kind": "COMPARISON", "rubric": "architecture", "sides": sides[:2],
                 "conclusion": "The supported claims are comparable"},
                {"kind": "COMPARISON", "rubric": "architecture", "sides": sides[1:],
                 "conclusion": "Budget-exhausted candidate lacks architecture"},
            ]})
        assert stage == "verdict_review"
        assert "comparable" in packet["repository_data"]["verdict"]["conclusion"]
        return reply({"status": "SUPPORTED", "review_notes": "Supported"})

    app = create_app(data_dir, remote_source=lambda _: str(bare), model_transport=httpx.MockTransport(respond))
    with TestClient(app) as client:
        run = create_run(client, repositories=[{"repo_identity": f"example/{name}", "ref": commit, "depth": "SKIM"}
                                               for name in ("alpha", "beta", "pending")],
                         hard_constraints=["architecture"], budget_micro=2057,
                         verify_floor_micro=6, synthesize_floor_micro=1024,
                         price_book={"version": "floor", "p_hit": 0, "p_miss": 0, "p_out": 1_000_000})
        target = f"/runs/{run['run_id']}"
        assert decide(client, run, "spec").status_code == 200
        waiting = client.get(target).json()
        assert not waiting["approval"]["body"]["import_failures"], waiting["approval"]["body"]["import_failures"]
        assert decide(client, waiting, "plan").status_code == 200
        done = client.get(target).json()
        settled = [event for event in client.get(target + "/events").json() if event["type"] == "ATTEMPT_SETTLED"]

    assert requests == [
        ("skim", "SKIM", 0), ("skim", "SKIM", 3),
        ("claim_review", "VERIFY", 6), ("claim_review", "VERIFY", 9),
        ("synthesis", "SYNTHESIZE", 12), ("verdict_review", "SYNTHESIZE", 15),
    ]
    assert [event["spent_micro"] for event in settled] == [3, 3, 3, 3, 3, 3]
    assert done["budget"]["spent_micro"] == 18
    assert done["budget"]["reserved_micro"] == 0
    assert done["state"] == "PARTIAL"
    comparison, gap = done["report"]["verdicts"]
    assert comparison["status"] == "SUPPORTED"
    assert gap["status"] == "DOWNGRADED" and "lacks" not in gap["conclusion"]


def test_budget_denied_repair_preserves_the_first_review(data_dir, remote):
    bare, commit = remote
    stages = []

    def respond(request):
        body = json.loads(request.content)
        assert "tools" not in body
        stage = body["text"]["format"]["name"]
        stages.append(stage)
        if stage == "skim":
            packet = json.loads(body["input"][-1]["content"])
            return httpx.Response(200, text=completed([skim_message(packet["files"][0]["evidence_id"])]))
        assert stage == "claim_review"
        return reply({"status": "CONTRADICTED", "review_notes": "The claimed constraint is contradicted"})

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        done = run_plan(client, repositories=[{"repo_identity": "example/a", "ref": commit, "depth": "SKIM"}],
                        hard_constraints=["architecture"], budget_micro=1027,
                        verify_floor_micro=0, synthesize_floor_micro=0,
                        price_book={"version": "floor", "p_hit": 0, "p_miss": 0, "p_out": 1_000_000})
    assert stages == ["skim", "claim_review"]
    claim, = done["report"]["claim_verification"]
    assert claim["status"] == "CONTRADICTED" and claim["repair_count"] == 0
    assert done["budget"]["spent_micro"] == 6
    assert done["budget"]["reserved_micro"] == 0

def test_exhausted_synthesis_budget_seals_a_partial_report(data_dir, remote):
    bare, commit = remote

    def respond(request):
        body = json.loads(request.content)
        assert body["text"]["format"]["name"] == "skim"
        packet = json.loads(body["input"][-1]["content"])
        return httpx.Response(200, text=completed([skim_message(packet["files"][0]["evidence_id"])]))

    with TestClient(create_app(data_dir, remote_source=lambda _: str(bare),
                               model_transport=httpx.MockTransport(respond))) as client:
        done = run_plan(client, repositories=[{"repo_identity": f"example/{name}", "ref": commit, "depth": "SKIM"}
                                             for name in ("alpha", "beta")],
                        budget_micro=1027, verify_floor_micro=0, synthesize_floor_micro=0,
                        price_book={"version": "floor", "p_hit": 0, "p_miss": 0, "p_out": 1_000_000})
    assert done["state"] == "PARTIAL"
    assert done["budget"]["spent_micro"] == 6
    verdict, = done["report"]["verdicts"]
    assert verdict["status"] == "DOWNGRADED"
