import json
from pathlib import Path

import pytest


def test_frozen_schedule_missing_and_mismatched_cases(data_dir, monkeypatch):
    monkeypatch.syspath_prepend(str(Path("scripts").resolve()))
    from paired_v3 import schedule, summarize

    experiment = schedule()
    assert experiment == schedule()
    report = summarize(data_dir)
    assert len(report["missing"]) == 142
    assert not report["results"]
    assert all(t["coverage"] == [0, 62] for t in report["totals"] if t["repeat"] == 0)
    assert all(t["micro_per_fact"] is None for t in report["totals"])
    entry = experiment["order"][0]
    (data_dir / entry["file"]).write_text(json.dumps({"artifact": {"case_id": "other", "conditions": {}}}))
    with pytest.raises(ValueError, match="wrong case"):
        summarize(data_dir)


def test_offline_summary_tracks_missing_usage_and_rejects_reused_runs(data_dir, monkeypatch):
    monkeypatch.syspath_prepend(str(Path("scripts").resolve()))
    from paired_v3 import inputs, schedule, summarize
    from repo_research.eval_run import MeteredCase, conditions

    experiment = schedule()
    cases = inputs()
    entries = [e for e in experiment["order"] if e["version"] == "full" and e["repeat"] == 0]
    for entry in entries:
        case = MeteredCase.model_validate(cases[entry["case_id"]])
        locked = conditions(case, experiment["model"]).model_dump()
        locked["runtime_digest"] = experiment["runtime_digests"]["full"]
        record = {
            "run_id": case.case_id,
            "artifact": {
                "case_id": case.case_id, "conditions": locked, "variant": experiment["variant"],
                "claims": [], "attempts": [{"usage_known": False}], "duration_ms": 25,
                "failure": "timeout",
            },
        }
        path = data_dir / entry["file"]
        path.write_text(json.dumps(record))
    report = summarize(data_dir)
    assert len(report["results"]) == 25
    assert len(report["missing"]) == 117
    full = next(t for t in report["totals"] if t["version"] == "full" and t["repeat"] == 0)
    assert full["unknown"] == 20
    assert full["micro_per_fact"] is None
    assert sum(r["coverage"] is None for r in report["results"]) == 5
    blind = next(e for e in entries if e["case_id"].startswith("blind-"))
    blind_path = data_dir / blind["file"]
    submission = json.loads(blind_path.read_bytes())
    submission["artifact"]["claims"] = [
        dict(statement="A new claim", status="SUPPORTED", citations=[], rubric="config")
    ]
    blind_path.write_text(json.dumps(submission))
    token, = summarize(data_dir)["pending"]
    reviewed = summarize(data_dir, {token: {"correct": True, "supported": False}})
    assert not reviewed["pending"]
    row = next(r for r in reviewed["results"] if r["case_id"] == blind["case_id"])
    assert row["correctness"] == [1, 1] and row["support"] == [0, 1]
    assert row["coverage"] is None

    record["run_id"] = entries[0]["case_id"]
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="duplicate run"):
        summarize(data_dir)
