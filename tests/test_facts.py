import json
from pathlib import Path

from repo_research.eval_facts import evaluate


def test_frozen_facts():
    facts = json.loads(Path("evals/holdout/facts-v3/facts.json").read_bytes())
    assert len(facts) == 72
    assert sum(f["polarity"] == "SUPPORTED" for f in facts) == 62
    rows = [f for f in facts if f["case_id"] == "review-flask-dependency"]
    new, old = rows
    claim = dict(rubric=old["checkpoint_id"], statement=old["assertions"][0].rstrip("."),
                 status="SUPPORTED", citations=old["groups"][0])
    assert evaluate(rows, [claim])["stale"][claim["rubric"]] == "retained"
    claim.update(statement="Flask requires Werkzeug >= 2.3.0", rubric=new["checkpoint_id"])
    assert evaluate(rows, [claim, claim])["coverage"] == [1, 1]
    claim["citations"] = [dict(claim["citations"][0], commit="0" * 40)]
    assert evaluate(rows, [claim])["support"] == [0, 1]
    claim["statement"] += "; unrelated inference"
    assert evaluate(rows, [claim])["correctness"] == [1, 2]


def test_server_cap(client):
    sid = client.post("/sessions").json()["session_id"]
    data = dict(repositories=[dict(repo_identity="a/b", ref="main")], rubric=["x"])
    for cap in (None, 30000, 0):
        assert client.put("/settings", json={"budget_micro": cap}).is_success
        run = client.post(f"/sessions/{sid}/runs", json=data).json()
        assert run["budget"]["budget_micro"] == (250000 if cap is None else cap)
        assert run["budget"]["token_limit"] == 400000


def test_reworded_and_contradictory_versions():
    facts = json.loads(Path("evals/holdout/facts-v3/facts.json").read_bytes())
    rows = [f for f in facts if f["case_id"] == "review-click-config"]
    current, old = rows
    claim = dict(rubric=current["checkpoint_id"], statement="Python >= 3.10",
                 status="SUPPORTED", citations=current["groups"][0])
    assert evaluate(rows, [dict(claim, statement="Python > 3.10")])["coverage"] == [0, 1]
    stale = dict(claim, statement="Requires Python >=3.7")
    for pair in ([claim, stale], [stale, claim]):
        assert evaluate(rows, pair)["stale"][old["checkpoint_id"]] == "retained"
    assert evaluate(rows, [])["stale"][old["checkpoint_id"]] == "unanswered"


def test_joint_evidence_and_anonymous_review():
    reference = dict(repository="a/b", commit="a" * 40, path="x", start_line=48, end_line=48)
    second = dict(reference, path="y")
    fact = dict(checkpoint_id="x", polarity="SUPPORTED", stale=False, assertions=["x calls y"],
                subject="a/b", dimension="chain", attribute="call", groups=[[reference], [second]])
    claim = dict(rubric="x", statement="x calls y", status="SUPPORTED",
                 citations=[dict(reference, start_line=47)])
    assert evaluate([fact], [claim])["coverage"] == [0, 1]
    claim["citations"].append(second)
    assert evaluate([fact], [claim])["coverage"] == [1, 1]
    claim.update(statement="y is called from x", id="opaque")
    pending = evaluate([fact], [claim])["pending"]
    key, = pending
    assert "opaque" not in json.dumps(pending)
    labels = {key: dict(checkpoint="x", correct=True, supported=True)}
    assert evaluate([fact], [claim], labels)["coverage"] == [1, 1]
    assert evaluate([fact], [dict(claim, id="new")], labels)["pending"]


def test_marker_and_blind_review_identity():
    from repo_research.eval_facts import atoms

    assert len(atoms('pkg>=1; python_version < "3.11"')) == 1
    assert len(atoms("Python >=3.11。另一条断言")) == 2
    claim = dict(statement="Finding", citations=[], status="SUPPORTED")
    key, = evaluate([], [claim], artifact_digest="first")["pending"]
    labels = {key: dict(correct=True, supported=True)}
    assert evaluate([], [claim], labels, artifact_digest="second")["pending"]
    reviewed = evaluate([], [claim], labels, artifact_digest="first")
    assert reviewed["support"] == [0, 1] and reviewed["correctness"] == [1, 1]
