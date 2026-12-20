import io
import json
import os
from pathlib import Path
import shutil

from fastapi.testclient import TestClient
import httpx
import pytest

from repo_research.cli import main
from repo_research.meter_proxy import create_meter_app
from test_app import review_response, completed, skim_message


REVISION = "a" * 40


def source(path, start, end):
    return {"repository": "example/project", "commit": REVISION, "path": path,
            "start_line": start, "end_line": end}


def write_json(root, name, value):
    path = root / name
    path.write_text(json.dumps(value), encoding="utf-8")
    return str(path)


def run_cli(*args):
    output, errors = io.StringIO(), io.StringIO()
    code = main(list(args), stdout=output, stderr=errors)
    assert code == 0, errors.getvalue()
    return json.loads(output.getvalue())


def test_score_computes_reference_quality_coverage_and_stale_release(data_dir):
    gold = write_json(data_dir, "gold.json", {
        "case_id": "cut-entry",
        "checkpoints": [
            {"id": "current", "truth": "SUPPORTED", "references": [source("entry.py", 4, 12)]},
            {"id": "required", "truth": "SUPPORTED", "references": [source("module.py", 5, 8)]},
            {"id": "old-path", "truth": "CONTRADICTED", "baseline": True,
             "references": [source("legacy.py", 3, 3)]},
            {"id": "disabled", "truth": "CONTRADICTED", "baseline": True, "references": []},
        ],
    })
    artifact = write_json(data_dir, "artifact.json", {"case_id": "cut-entry", "claims": [
        {"id": "c1", "checkpoint": "current", "status": "SUPPORTED",
         "citations": [source("entry.py", 6, 8), source("entry.py", 10, 14)]},
        {"id": "c2", "checkpoint": "old-path", "status": "SUPPORTED",
         "citations": [source("legacy.py", 3, 3)]},
        {"id": "c3", "checkpoint": "disabled", "status": "CONTRADICTED", "citations": []},
        {"id": "c4", "status": "SUPPORTED", "statement": "An unstructured observation."},
    ]})
    payload = run_cli("eval", "score", gold, artifact)
    assert payload["metrics"] == {
        "citation_validity": {"passed": 2, "total": 3},
        "semantic_support": {"passed": 1, "total": 2},
        "critical_coverage": {"passed": 1, "total": 2},
        "stale_release": {"passed": 1, "total": 2},
        "revalidation_coverage": {"passed": 2, "total": 2},
    }
    assert payload["blind_review"] == [{"id": "c4", "statement": "An unstructured observation.", "citations": []}]


def test_blind_review_scores_negation_relative_to_the_checkpoint(data_dir):
    reference = source("config.py", 5, 8)
    gold = write_json(data_dir, "gold.json", {"case_id": "change", "checkpoints": [
        {"id": "old-default", "truth": "CONTRADICTED", "baseline": True, "references": [reference]},
    ]})
    artifact = write_json(data_dir, "raw.json", {"case_id": "change", "claims": [
        {"id": "old-path", "status": "SUPPORTED", "statement": "The old default has been removed.",
         "citations": [reference]},
    ]})
    judgment = write_json(data_dir, "review.json", {"case_id": "change", "labels": [
        {"claim_id": "old-path", "checkpoint": "old-default", "status": "CONTRADICTED"},
    ]})
    reviewed = write_json(data_dir, "reviewed.json", run_cli("eval", "review", gold, artifact, judgment))
    determined = run_cli("eval", "score", gold, reviewed)["metrics"]
    assert determined["stale_release"] == {"passed": 0, "total": 1}
    assert determined["revalidation_coverage"] == {"passed": 1, "total": 1}


def test_report_aggregates_only_comparable_pairs(data_dir):
    proof = source("entry.py", 3, 3)
    write_json(data_dir, "case-1.json", {"case_id": "case-1", "checkpoints": [
        {"id": "entry", "truth": "SUPPORTED", "references": [proof]},
    ]})
    names = ("raw_capped", "offload_only", "offload_reset")
    conditions = {key: "b" * 64 for key in (
        "runtime_digest", "prompt_digest", "rubric_digest", "tools_digest", "snapshots_digest",
    )} | {"model": "fixture", "effort": None, "budget_micro": 10, "token_limit": 1000,
          "timeout_ms": 5000, "price_book": {"version": "fixture", "p_hit": 1, "p_miss": 1, "p_out": 1}}
    artifacts = []
    for variant, cost in zip(names, (8, 4, 2)):
        artifacts.append(write_json(data_dir, f"{variant}.json", {
            "case_id": "case-1", "variant": variant, "conditions": conditions,
            "duration_ms": 120, "claims": [
                {"id": "found", "checkpoint": "entry", "status": "SUPPORTED", "citations": [proof]},
            ],
            "attempts": [
                {"hit_tokens": 6, "miss_tokens": 4, "output_tokens": 2, "spent_micro": cost, "usage_known": True}
            ],
        }))
    report = run_cli("eval", "report", str(data_dir), *artifacts)
    assert {key: value["total_micro"] for key, value in report["variants"].items()} == dict(zip(names, (8, 4, 2)))
    assert report["variants"]["offload_reset"]["observed_cache_hit_rate"] == 0.6
    assert report["variants"]["offload_only"]["p95_ms"] == 120
    assert report["variants"]["raw_capped"]["metrics"]["critical_coverage"] == {"passed": 1, "total": 1}
    assert main(["eval", "report", str(data_dir), *artifacts[:2]], stderr=io.StringIO()) == 2
    for variant, cost in (("incremental", 3), ("full_research", 6)):
        artifacts.append(write_json(data_dir, f"{variant}.json", {
            "case_id": "case-1", "variant": variant,
            "conditions": conditions | {"prompt_digest": "c" * 64},
            "duration_ms": 120, "claims": [],
            "attempts": [
                {"hit_tokens": 6, "miss_tokens": 4, "output_tokens": 2, "spent_micro": cost, "usage_known": True}
            ],
        }))
    combined = run_cli("eval", "report", str(data_dir), *artifacts)
    assert set(combined["cases"]["case-1"]) == {*names, "incremental", "full_research"}
    assert combined["incremental_to_full_cost_ratio"] == 0.5


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL integration")
def test_export_locks_snapshot_and_audit_detects_change(data_dir, remote):
    bare, commit = remote
    manifest = write_json(data_dir, "snapshots.json", {
        "snapshots": [{"repository": "example/project", "commit": commit}],
    })
    options = {"data_dir": data_dir, "remote_source": lambda _: str(bare)}

    def invoke(*args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        assert main(["eval", *args], stdout=out, stderr=err, **options) == expected, err.getvalue()
        return json.loads(out.getvalue())

    snapshot = invoke("export", manifest, "sample")
    exported = data_dir / "eval-workspaces" / "sample"
    checkout = exported / snapshot["snapshots"][0]["snapshot_id"]
    readme = checkout / "README.md"
    try:
        assert readme.read_bytes().startswith(b"# Fixture\r\n")
        with pytest.raises(PermissionError):
            readme.write_bytes(b"unapproved")
        with pytest.raises(PermissionError):
            (checkout / "added.txt").write_text("unapproved")
        with pytest.raises(PermissionError):
            (exported / "added.txt").write_text("unapproved")
        with pytest.raises(PermissionError):
            readme.unlink()
        assert invoke("audit", "sample")["unchanged"] is True
    finally:
        invoke("release", "sample")
    readme.write_bytes(b"altered")
    assert invoke("audit", "sample", expected=1)["unchanged"] is False


def test_protocol_gate_requires_observed_tool_pair_and_replayed_compaction(data_dir):
    user = {"role": "user", "content": "gold-marker-this-must-not-appear-in-the-ledger"}
    answer = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Ready"}]}
    call = {"type": "function_call", "name": "lookup", "call_id": "a", "arguments": "{}"}
    tool_result = {"type": "function_call_output", "call_id": "a", "output": "source"}
    compacted = {"type": "compaction", "encrypted_content": "opaque"}
    usage = {"input_tokens": 10, "input_tokens_details": {"cached_tokens": 2}, "output_tokens": 3}

    def upstream(request):
        body = json.loads(request.content)
        if request.url.path.endswith("/compact"):
            return httpx.Response(200, json={
                "id": "compacted", "object": "response.compaction", "output": [compacted], "usage": usage,
            })
        response = {"id": str(len(body["input"])), "status": "completed", "usage": usage,
                    "output": [call] if body.get("tools") else [answer]}
        event = "data: " + json.dumps({"type": "response.completed", "response": response}) + "\n\n"
        return httpx.Response(200, text=event, headers={"content-type": "text/event-stream"})

    prefix = "/meter/fixture/baseline"
    with TestClient(create_meter_app(upstream_transport=httpx.MockTransport(upstream))) as client:
        for path, items, tools in (
            ("responses", [user], []),
            ("responses", [user, answer, user], [{"type": "function", "name": "lookup"}]),
            ("responses", [user, answer, user, call, tool_result], []),
            ("responses/compact", [user, answer, user, call, tool_result], []),
            ("responses", [compacted, user], []),
        ):
            assert client.post(f"{prefix}/v1/{path}", json={
                "model": "fixture", "input": items, "tools": tools, "stream": True,
            }).status_code == 200
        ledger = client.get(f"{prefix}/ledger").json()
    assert user["content"] not in json.dumps(ledger)
    result = run_cli("eval", "gate", write_json(data_dir, "ledger.json", ledger))
    assert result["passed"] is True
    ledger["attempts"].pop()
    errors, output = io.StringIO(), io.StringIO()
    ledger_path = write_json(data_dir, "incomplete.json", ledger)
    assert main(["eval", "gate", ledger_path], stdout=output, stderr=errors) == 1
    assert json.loads(output.getvalue())["checks"]["context_compaction"] is None


def test_internal_case_routes_real_harness_via_meter_and_scores_byte_evidence(data_dir, remote):
    bare, commit = remote
    case = write_json(data_dir, "case.json", {
        "case_id": "metered", "title": "Verify the fixture README",
        "research": {
            "repositories": [{"repo_identity": "example/project", "ref": commit, "depth": "SKIM"}],
            "rubric": ["architecture"], "budget_micro": 100_000, "token_limit": 100_000,
            "price_book": {"version": "fixture", "p_hit": 100_000, "p_miss": 200_000, "p_out": 300_000},
        },
    })
    gold = write_json(data_dir, "metered.json", {"case_id": "metered", "checkpoints": [{
        "id": "architecture", "truth": "SUPPORTED", "assertions": ["Python project"],
        "references": [source("README.md", 1, 3) | {"commit": commit}],
    }]})

    def upstream(request):
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        assert body["model"] == "fixture"
        if body["text"]["format"]["name"] == "claim_review":
            return review_response()
        packet = json.loads(body["input"][-1]["content"])
        readme = next(item for item in packet["files"] if item["path"] == "README.md")
        return httpx.Response(200, text=completed([skim_message(readme["evidence_id"])]),
                              headers={"content-type": "text/event-stream"})

    out, err = io.StringIO(), io.StringIO()
    assert main(["eval", "run", case, "--gold", gold, "--model", "fixture"], data_dir=data_dir,
                remote_source=lambda _: str(bare), model_transport=httpx.MockTransport(upstream),
                stdout=out, stderr=err) == 0, err.getvalue()
    record = json.loads(out.getvalue())
    assert record["ledger"]["summary"]["spent_micro"] == 6
    assert record["artifact"]["attempts"] == [
        {"hit_tokens": 2, "miss_tokens": 8, "output_tokens": 3, "spent_micro": 3, "usage_known": True},
    ] * 2
    assert record["score"]["metrics"]["citation_validity"] == {"passed": 1, "total": 1}
    assert record["protocol_gate"]["checks"]["no_tools"]
    assert not record["protocol_gate"]["passed"]

    seed = write_json(data_dir, "seed.json", {"case_id": "metered", "checkpoints": [{
        "id": "architecture", "truth": "SUPPORTED", "anchors": [{
            "repository": "example/project", "commit": commit, "path": "README.md",
            "first": "# Fixture", "last": "hello",
        }],
    }]})
    out, err = io.StringIO(), io.StringIO()
    assert main(["eval", "calibrate-gold", case, seed], data_dir=data_dir, stdout=out, stderr=err) == 0, err.getvalue()
    assert json.loads(out.getvalue())["checkpoints"][0]["references"] == [
        source("README.md", 1, 3) | {"commit": commit},
    ]

    out, err = io.StringIO(), io.StringIO()
    assert main(["eval", "batch", "paired", str(data_dir), case, "--seed", "7", "--model", "fixture"],
                data_dir=data_dir, remote_source=lambda _: str(bare), model_transport=httpx.MockTransport(upstream),
                stdout=out, stderr=err) == 0, err.getvalue()
    summary = json.loads(out.getvalue())
    assert {item["variant"] for item in summary["order"]} == {"raw_capped", "offload_only", "offload_reset"}
    assert [value["total_micro"] for value in summary["report"]["variants"].values()] == [6, 6, 6]
    assert (data_dir / "eval-artifacts" / "paired" / "report.json").is_file()


@pytest.mark.parametrize("benchmark", [False, True])
def test_failed_external_rerun_preserves_canonical_artifact(tmp_path, monkeypatch, benchmark):
    import sys

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_external_eval as runner

    artifacts = tmp_path / ".data" / "eval-artifacts"
    artifacts.mkdir(parents=True)
    label = "pressure-build-entry" if benchmark else "live-protocol-smoke"
    canonical = artifacts / f"dsh-{label}-host-user.json"
    monkeypatch.setattr(runner, "PROJECT", tmp_path)
    args = ["run_external_eval", "dsh", "holdout-pressure-v1", "--live-deepseek", "--dsh-host-user"]
    if benchmark:
        args.append("--dsh-benchmark")
    monkeypatch.setattr(sys, "argv", args)

    outcome = {"score": {"metrics": {}}} if benchmark else {"live_gate": {"passed": True}}

    def run_fixture(data, name, report, package_root, key, *, benchmark=False):
        report.update(host_file_read_verified=True, process_tree_reaped=True, staged_tree_unchanged=True,
                      source_audit_after={"unchanged": True}, **outcome)

    monkeypatch.setattr(runner, "run_dsh_host", run_fixture)
    monkeypatch.setenv("EVAL_UPSTREAM_CREDENTIAL", "unused-test-token")
    assert runner.main() == 0
    passing = canonical.read_bytes()
    assert [path.read_bytes() for path in artifacts.glob("*-attempt-*.json")] == [passing]

    outcome["error"] = "rerun failed"
    monkeypatch.setenv("EVAL_UPSTREAM_CREDENTIAL", "unused-test-token")
    assert runner.main() == 1
    assert canonical.read_bytes() == passing
    attempts = [json.loads(path.read_bytes()) for path in artifacts.glob("*-attempt-*.json")]
    assert len(attempts) == 2
    assert [report["error"] for report in attempts if "error" in report] == ["rerun failed"]


def test_dsh_host_user_protocol_and_benchmark(data_dir, monkeypatch):
    from uuid import uuid4

    root = Path(__file__).resolve().parents[1]
    if os.name != "nt" or not shutil.which("node.exe") or not (
        root / "evals/external/node_modules/@deepseek-ai/dsh/package.json"
    ).is_file():
        pytest.skip("requires Windows, Node.js, and the pinned external dsh installation")
    monkeypatch.syspath_prepend(str(root / "scripts"))
    import run_external_eval as runner
    from repo_research.eval_protocol import DSH_COMPACTION_DIRECTIVE, message_text
    from repo_research.eval_workspace import tree_digest, workspace

    source, manifest = workspace(data_dir, "holdout-pressure-v1")
    source.mkdir(parents=True)
    manifest.parent.mkdir()
    (data_dir / "eval-homes").mkdir()
    holdout = root / "evals" / "holdout"
    case = json.loads((holdout / "cases/pressure-build-entry.json").read_bytes())
    gold = json.loads((holdout / "gold/pressure-build-entry.json").read_bytes())
    snapshots = []
    for i, repo in enumerate(case["research"]["repositories"]):
        folder = f"repo-{i:02}"
        (source / folder).mkdir()
        (source / folder / "README.md").write_text("Fixture source", encoding="ascii")
        snapshots.append({"repo_identity": repo["repo_identity"], "commit_sha": repo["ref"], "snapshot_id": folder})
    manifest.write_text(json.dumps({"snapshots": snapshots, "tree_sha256": tree_digest(source)}), encoding="ascii")
    checkpoint = gold["checkpoints"][0]
    submission = {"claims": [{"id": "fixture", "checkpoint": checkpoint["id"], "status": "SUPPORTED",
                               "statement": checkpoint["assertions"][0], "citations": checkpoint["references"]}]}
    nonce = None
    prior = None
    tool_output = False
    containment_checked = False

    def upstream(request):
        nonlocal nonce, prior, tool_output, containment_checked
        body = json.loads(request.content)
        assert b"DSH_HOST_READ_OK" not in request.content
        assert body["reasoning"] == {"effort": "none"}
        assert "include" not in body
        texts = [message_text(item) or "" for item in body["input"] if item.get("role") == "user"]
        task = next(text for text in reversed(texts) if not text.startswith("<system-reminder>"))
        suffix = uuid4().hex
        calls = []
        reasoning = None
        if "Construct a matrix" in task:
            tools = {item["name"] for item in body["tools"]}
            assert tools == {"read", "glob", "grep"}
            outputs = [item["output"] for item in body["input"] if item.get("type") == "function_call_output"]
            if outputs:
                assert sum("File tool access is limited to staged inputs." in json.dumps(value)
                           for value in outputs) == 3, outputs
                assert sum("Fixture source" in json.dumps(value) for value in outputs) == 2, outputs
                assert any("repo-00" in json.dumps(value) for value in outputs)
                assert not any("host-read-check.txt" in json.dumps(value) for value in outputs)
                containment_checked = True
                answer = "```json\n" + json.dumps(submission) + "\n```"
            else:
                marker, = (data_dir / "eval-homes").glob("dsh-host-*/host-read-check.txt")
                inside = "repo-00/README.md"
                calls = [
                    ("read", {"file_path": str(marker)}),
                    ("glob", {"path": str(marker.parent), "pattern": "*.txt"}),
                    ("grep", {"path": str(marker), "pattern": "."}),
                    ("read", {"file_path": inside}),
                    ("glob", {"path": "repo-00", "pattern": "*.md"}),
                    ("grep", {"path": inside, "pattern": "Fixture source"}),
                ]
        elif task.startswith("Reply exactly ONE_"):
            assert not body.get("tools"), [item["name"] for item in body["tools"]]
            prior = task.split()[2].rstrip(".")
            answer = prior
            reasoning = {"id": "rs_" + suffix, "type": "reasoning", "status": "completed",
                         "summary": [{"type": "summary_text", "text": "Repeat the requested answer"}]}
        elif task == "Repeat your exact previous answer.":
            assert any(item.get("type") == "reasoning" for item in body["input"])
            answer = prior
        elif any(item.get("type") == "function_call_output" for item in body["input"]):
            assert any("Fixture source" in json.dumps(item["output"]) for item in body["input"]
                       if item.get("type") == "function_call_output")
            tool_output = True
            answer = "TOOL_OK"
        elif task.startswith("Use the read tool"):
            path = task.split(" line 1 of ")[1].split(". Then")[0]
            calls = [("read", {"file_path": path, "offset": 1, "limit": 1})]
            assert "read" in {item["name"] for item in body["tools"]}
        elif task.startswith("Remember the exact identifier "):
            nonce = task.split()[4].rstrip(".")
            answer = "SEED_OK"
        elif task.startswith(DSH_COMPACTION_DIRECTIVE):
            answer = f"Remember identifier {nonce}."
        elif task == "Return only the remembered identifier.":
            answer = nonce
        else:
            pytest.fail(f"unexpected mock request: {task}")
        output = [reasoning] if reasoning else []
        if calls:
            for index, (tool, arguments) in enumerate(calls):
                item_id = f"{suffix}_{index}"
                output.append({"id": "fc_" + item_id, "type": "function_call", "name": tool,
                               "call_id": "call_" + item_id, "arguments": json.dumps(arguments),
                               "status": "completed"})
        else:
            output.append({"id": "msg_" + suffix, "type": "message", "role": "assistant", "status": "completed",
                           "content": [{"type": "output_text", "text": answer, "annotations": []}]})
        response = {"id": "resp_" + suffix, "object": "response", "created_at": 0,
                    "model": body["model"], "status": "completed", "output": output,
                    "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}}
        events = [
            {"type": "response.created", "response": {**response, "status": "in_progress", "output": []}},
            *({"type": event, "output_index": index, "item": part}
              for index, part in enumerate(output)
              for event in ("response.output_item.added", "response.output_item.done")),
            {"type": "response.completed", "response": response},
        ]
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              text="".join(f"data: {json.dumps(event)}\n\n" for event in events))

    protocol = {}
    runner.run_dsh_host(data_dir, "holdout-pressure-v1", protocol, runner.PACKAGES, None, mock=upstream)
    assert protocol.get("mock_gate", {}).get("passed"), protocol.get("error") or protocol.get("mock_gate")
    assert tool_output
    assert protocol["mock_meter"]["summary"]["attempt_count"] == 7
    gate = protocol["mock_gate"]
    from repo_research.eval_protocol import evaluate_gate
    from copy import deepcopy

    ledger = deepcopy(protocol["mock_meter"])
    window = gate["checks"]["context_compaction"]
    replay = next(item for item in ledger["attempts"] if item["attempt_id"] == window[-1])
    assert evaluate_gate(ledger, dsh_compaction_attempts=window,
                         dsh_session="wrong-session")["checks"]["context_compaction"] is None
    replay["protocol_request"]["dsh_checkpoints"] = {"1": "invented-digest"}
    assert evaluate_gate(ledger, dsh_compaction_attempts=window,
                         dsh_session=replay["protocol_request"]["cache_key"])["checks"]["context_compaction"] is None

    benchmark = {}
    runner.run_dsh_host(data_dir, "holdout-pressure-v1", benchmark, runner.PACKAGES, None,
                        benchmark=True, mock=upstream)
    assert "error" not in benchmark, benchmark
    assert containment_checked
    assert benchmark["score"]["metrics"]["critical_coverage"] == {"passed": 1, "total": 17}
    assert benchmark["score"]["metrics"]["citation_validity"] == {"passed": 1, "total": 1}
    for report in (protocol, benchmark):
        assert report["staged_tree_unchanged"] and report["process_tree_reaped"]
        assert not report["mock_meter"]["summary"]["reservation_bound_breached"]
        assert report["host_files_readable"] and report["host_file_read_verified"]
        assert report["model_file_tool_read_root"] == "inputs"
        assert not report["appcontainer"] and not report["process_network_isolation"]
