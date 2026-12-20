import json

from repo_research import tracing
from repo_research.contracts import RunInput
from repo_research.run_store import RunStore


def test_private_tool_projection():
    output = [{"type": "function_call", "call_id": "private", "arguments": "private", "name": "read"}]
    results = [{"output": json.dumps({"text": "private", "evidence_id": "e"})}]
    event, = tracing.tools(output, results)
    assert "private" not in json.dumps(event)
    assert event["evidence_id"] == "e"


def test_history_cursor_survives_restart(data_dir):
    store = RunStore(data_dir)
    session = store.create_session()
    run = store.create_run(session["session_id"], RunInput(
        repositories=[{"repo_identity": "a/b", "ref": "main"}], rubric=["x"],
        budget_micro=10000, token_limit=10000))["run_id"]
    with store.transaction() as db:
        for i in range(321):
            store._event(db, run, "TASK_READY", task_ids=[str(i)])
    first, _ = store.event_batch(run, 0, 300)
    second = RunStore(data_dir).events(run, first[-1]["seq"])
    assert first + second == store.events(run)
    assert len(second) == 22
    assert all(e["trace_id"] == run and e["created_ms"] for e in second)
