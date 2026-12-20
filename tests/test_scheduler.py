import asyncio
import json

import pytest

from repo_research.scheduler import Scheduler
from repo_research.contracts import RunInput
from repo_research.run_store import RunStore
from test_crash_recovery_and_lru import accept


def start(store, **limits):
    session = store.create_session()
    view = store.create_run(session["session_id"], RunInput(
        repositories=[{"repo_identity": "a/b", "ref": "main"}], rubric=["code"], **limits))
    accept(store, view)
    return view["run_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["SKIM", "VERIFY"])
async def test_bounded_overlap_and_ownership(data_dir, phase):
    store = RunStore(data_dir)
    run_id = start(store)
    scheduler = Scheduler(store, run_id, phase, store.scheduling(run_id).max_concurrency)
    active = peak = 0
    barrier = asyncio.Event()

    async def job(i):
        nonlocal active, peak
        async with scheduler.work(str(i), [f"task-{i}"]):
            active += 1
            peak = max(peak, active)
            if active == 4:
                barrier.set()
            await asyncio.wait_for(barrier.wait(), timeout=5)
            store.trace(run_id, "PROBE", snapshot_id=str(i), text="PRIVATE", arguments="PRIVATE")
            active -= 1

    await asyncio.gather(*(job(i) for i in range(17)))
    assert peak == 4
    events = store.events(run_id)
    assert "PRIVATE" not in json.dumps(events)
    probes = [e for e in events if e["type"] == "PROBE"]
    assert len(probes) == 17
    for event in probes:
        assert event["task_ids"] == ["task-" + event["snapshot_id"]]


@pytest.mark.parametrize("limits,reason", [({"token_limit": 4000}, "TOKENS"), ({"budget_micro": 0}, "COST")])
def test_closeout_has_no_bill_on_refusal(data_dir, limits, reason):
    store = RunStore(data_dir)
    run = start(store, **limits)
    generation = store.start_worker(run, {"snapshot_id": "worker"}, [])
    assert store.reserve(run, "worker", 200, 1024, generation=generation) is None
    assert store.events(run)[-1]["reason_code"] == reason
    assert not store.telemetry(run)["attempts"]
    assert store.get(run)["budget"]["reserved_tokens"] == 0


@pytest.mark.asyncio
async def test_rate_interval_starts_after_reservation(monkeypatch):
    from repo_research import scheduler

    clock = [0.0]
    rate = scheduler.RequestRate(10)

    async def advance(seconds):
        clock[0] += seconds

    def reserve():
        clock[0] += 0.2
        return "attempt"

    monkeypatch.setattr(scheduler, "monotonic", lambda: clock[0])
    monkeypatch.setattr(scheduler.asyncio, "sleep", advance)
    assert await rate.admit(reserve) == "attempt"
    assert await rate.admit(lambda: "next") == "next"
    assert clock[0] == pytest.approx(0.3)
