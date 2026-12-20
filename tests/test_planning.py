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


def test_partial_criteria_block_dependents_and_cover_all_comparison_sides():
    from repo_research.planning import required_comparisons
    tasks = [dict(task_id=k, snapshot_id=k, required=True, depends_on=[],
                  completion_criteria=["entry", "connection"]) for k in "abc"]
    tasks[1]["depends_on"] = ["a"]
    plan = dict(tasks=tasks, comparisons=[dict(required=True, requires=list("abc"), dimension="call")])
    claims = [dict(claim_id=k, task_id=k, status="SUPPORTED", met_criteria=[1]) for k in "ab"]
    first, second, _ = outcomes(plan, claims)
    assert first["missing_criteria"] == ["connection"]
    assert second["blocked_by"] == ["a"] and claims[1]["status"] == "INSUFFICIENT"
    claims.append(dict(claim_id="more", task_id="a", status="SUPPORTED", met_criteria=[2]))
    assert outcomes(plan, claims)[0]["status"] == "SATISFIED"
    sides = [dict(snapshot_id=k, claim_ids=[k], evidence_ids=[k]) for k in "ab"]
    verdict = dict(status="SUPPORTED", rubric="call", kind="COMPARISON", sides=sides)
    assert required_comparisons(plan, [verdict])[0]["missing_task_ids"] == ["c"]


def test_batch_reserves_unique_blobs_before_read(data_dir, remote, monkeypatch):
    from repo_research.snapshot_store import SnapshotStore
    bare, commit = remote
    store = SnapshotStore(data_dir, lambda _: str(bare))
    snapshot = store.import_snapshot("a/b", commit)
    entries, _ = store.entries(snapshot)
    first, second = entries["README.md"], entries["module.py"]
    expected = [store.lines(snapshot, e) for e in (first, second)]
    reservations = []
    original = store._blobs

    def observed(directory, sizes, consume):
        assert reservations == [sum(sizes.values())]
        assert list(sizes) == [first.oid, second.oid]
        return original(directory, sizes, consume)

    monkeypatch.setattr(store, "_blobs", observed)
    result = store.read_batch(snapshot, [first, second, first], reservations.append)
    assert list(result.values()) == expected
