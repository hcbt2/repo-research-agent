import io
import json

import httpx
import pytest

from test_app import review_response, completed, skim_message


def test_cli_rejects_remote_source_flag():
    from repo_research.cli import main

    with pytest.raises(SystemExit) as exc:
        main(["run", "-", "--remote-source", "file:///fixture.git"])
    assert exc.value.code == 2


def test_cli_approves_both_subjects_and_prints_json(data_dir, remote):
    from repo_research.cli import main

    bare, commit = remote
    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        if body["text"]["format"]["name"] == "claim_review":
            return review_response()
        packet = json.loads(body["input"][-1]["content"])
        return httpx.Response(200, text=completed([skim_message(packet["files"][0]["evidence_id"])]))

    payload = {
        "repositories": [{"repo_identity": "example/project", "ref": commit, "depth": "SKIM"}],
        "rubric": ["architecture"],
        "price_book": {"version": "fixture", "p_hit": 100_000, "p_miss": 200_000, "p_out": 300_000},
    }
    stdout = io.StringIO()
    stderr = io.StringIO()
    options = {
        "data_dir": data_dir, "remote_source": lambda _: str(bare),
        "model_transport": httpx.MockTransport(respond), "stdout": stdout, "stderr": stderr,
    }
    assert main(["run", "-"], stdin=io.StringIO(json.dumps(payload)), **options) == 0
    report = json.loads(stdout.getvalue())
    assert report["state"] == "DONE"
    assert report["matrix"][0]["cells"]["architecture"]["claims"][0]["source"] == "SKIM"
    assert report["budget"]["spent_micro"] == 6
    assert len(requests) == 2
    assert main(["run", "-"], stdin=io.StringIO("{}"), **options) == 2
    assert stderr.getvalue()
