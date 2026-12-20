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
