import json
from pathlib import Path

import pytest

from repo_research.planning import compile_plan, outcomes, validate
from repo_research.synthesis import build_matrix, comparison_templates, evidence_sides


ROOT = Path("evals/holdout")


def plan_for(path):
    case = json.loads(path.read_bytes())["research"]
    rows = [dict(r, snapshot_id=r["repo_identity"]) for r in case["repositories"]]
    return dict(case, snapshots=rows, hard_constraints=[])


@pytest.mark.parametrize("path", sorted(ROOT.glob("cases/compare-*.json")), ids=lambda p: p.stem)
def test_asymmetric_pairs_require_all_sources(path):
    plan = plan_for(path)
    rows = plan["snapshots"]
    # Simulate the approved mapping using only ordered questions and repository identities.
    plan["objectives"] = [dict(repository=row["repo_identity"], task_id=label, rubric=label,
                               dimension="comparison", required=True, depends_on=[])
                          for row, label in zip(rows, plan["rubric"], strict=True)]
    plan.update(compile_plan(plan))
    snapshots = {s["snapshot_id"]: s for s in rows}
    claims, evidence = {}, {}
    for check in json.loads((ROOT / "gold" / path.name).read_bytes())["checkpoints"]:
        key = check["id"]
        evidence[key] = dict(run_id="run", snapshot_id=check["references"][0]["repository"])
        claims[key] = dict(evidence[key], claim_id=key, rubric=key, evidence_ids=[key],
                           statement=check["assertions"][0], status="SUPPORTED")
    matrix, _ = build_matrix(plan, rows, list(claims.values()))
    proposal, = comparison_templates(matrix, None)
    assert evidence_sides("run", proposal, snapshots, claims, evidence)[1]
    for key in evidence:
        assert not evidence_sides("run", proposal, snapshots, claims, {key: evidence[key]})[1]


def test_applicability_and_empty_answer():
    plan = plan_for(ROOT / "cases/pressure-build-entry.json")
    plan.update(compile_plan(plan))
    assert len(plan["tasks"]) == 17
    assert {t["dimension"] for t in plan["tasks"]} == {"build_backend"}
    assert all(t["status"] == "UNANSWERED" for t in outcomes(plan, []))


@pytest.mark.parametrize("other", ["a", "missing"])
def test_bad_dependencies(other):
    with pytest.raises(ValueError):
        validate([dict(task_id="a", depends_on=["b"]), dict(task_id="b", depends_on=[other])])
