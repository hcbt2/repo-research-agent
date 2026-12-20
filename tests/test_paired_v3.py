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
    from io import StringIO
    from paired_v3 import publish_csv
    stream = StringIO()
    publish_csv(reviewed, stream)
    assert len(stream.getvalue().splitlines()) == 26
    assert "A new claim" not in stream.getvalue()
    assert "delta_duration_ms" in stream.getvalue()

    record["run_id"] = entries[0]["case_id"]
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="duplicate run"):
        summarize(data_dir)


def test_timing_metrics_ignore_missing_phases_and_count_overlapping_spans(monkeypatch):
    monkeypatch.syspath_prepend(str(Path("scripts").resolve()))
    from paired_v3 import distribution, paired_differences, trace_metrics

    assert distribution([None, 30, 10, 20]) == {"n": 3, "p50": 20, "p95": 30}
    assert distribution([])["p50"] is None
    events = [dict(type="TASK_STARTED", phase="SKIM", span_id=i, queue_ms=i) for i in range(2)]
    events.extend([dict(type="TASK_FINISHED", phase="SKIM", span_id=1), dict(type="SUPPLEMENT_STARTED")])
    assert trace_metrics(events) == dict(peak={"SKIM": 2}, queue_ms=dict(n=2, p50=0, p95=1), supplements=1)
    row = dict(case_id="x", version="baseline", repeat=0, coverage=[1, 2], duration_ms=200,
               requests=2, measured_micro=20)
    delta, = paired_differences([row, dict(row, version="full", duration_ms=150, coverage=[2, 2]),
                                 dict(row, version="full", repeat=1)])
    assert delta["covered"] == 1 and delta["duration_ms"] == -50
