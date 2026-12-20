import json

import httpx
import pytest
from fastapi.testclient import TestClient

from repo_research.app import create_app
from test_app import completed, decide


DRAFT = {
    "goal": "Find a task queue",
    "hard_constraints": {"license_allowlist": ["MIT"]},
    "rubric": [{"id": "architecture", "kind": "COMPARISON"}],
    "queries": ["task queue"],
}
BUDGET = {
    "budget_micro": 100_000, "token_limit": 100_000,
    "price_book": {"version": "fixture", "p_hit": 100_000, "p_miss": 200_000, "p_out": 300_000},
}


def message_output(value):
    return {"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": json.dumps(value)}]}


def test_wait_spec_clarification_supersedes_and_locks_draft(data_dir):
    prompts = []

    def model(request):
        body = json.loads(request.content)
        assert body["tool_choice"] == "none"
        packet = json.loads(body["input"][-1]["content"])
        prompts.append(packet)
        draft = DRAFT if len(prompts) == 1 else {**DRAFT, "goal": "Queue with scheduled jobs"}
        return httpx.Response(200, text=completed([message_output(draft)]))

    def github(request):
        assert request.url.path == "/search/repositories"
        assert request.url.params["q"] == "scheduled jobs fork:true"
        return httpx.Response(200, json={"items": []})

    app = create_app(data_dir, model_transport=httpx.MockTransport(model),
                     github_transport=httpx.MockTransport(github))
    with TestClient(app) as client:
        session = client.post("/sessions", json={"mode": "idea"}).json()
        response = client.post(f"/sessions/{session['session_id']}/runs",
                               json={**BUDGET, "message": "I need a queue"})
        assert response.status_code == 201, response.text
        run = response.json()
        assert run["mode"] == "DISCOVERY"
        assert run["approval"]["subject_version"] == 2
        path = f"/runs/{run['run_id']}"
        response = client.patch(f"{path}/spec", json={
            "subject_version": 2, "message": "It needs scheduled jobs",
        })
        assert response.status_code == 200, response.text
        revised = response.json()
        assert revised["approval"]["subject_version"] == 3
        assert prompts[1]["draft"]["goal"] == "Find a task queue"
        assert prompts[1]["messages"] == ["I need a queue", "It needs scheduled jobs"]
        assert decide(client, run, "stale").status_code == 409
        response = client.patch(f"{path}/spec", json={
            "subject_version": 3, "draft": {"queries": ["scheduled jobs"]},
        })
        assert response.status_code == 200, response.text
        current = response.json()
        assert current["approval"]["subject_version"] == 4
        assert current["budget"]["spent_micro"] == 6
        assert decide(client, current, "lock").status_code == 200
        locked = client.get(path).json()
        assert locked["state"] == "WAIT_PLAN"
        assert locked["research_spec"]["goal"] == "Queue with scheduled jobs"
        assert locked["research_spec"]["rubric"] == [
            {"id": "architecture", "kind": "COMPARISON", "description": ""},
        ]
        assert client.patch(f"{path}/spec", json={
            "subject_version": 4, "draft": {"goal": "Different goal"},
        }).status_code == 409
        events = client.get(f"{path}/events").json()
        assert [e["subject_version"] for e in events if e["type"] == "APPROVAL_SUPERSEDED"] == [1, 2, 3]



def github_repo(identity, **overrides):
    return {
        "full_name": identity, "default_branch": "main", "private": False, "fork": False,
        "archived": False, "language": "Python", "size": 50, "license": {"spdx_id": "MIT"},
        "stargazers_count": 20, "pushed_at": "2026-01-01T00:00:00Z", "topics": ["queue"],
        **overrides,
    }


def test_discovery_filters_then_deduplicates_and_keeps_similar_repositories(data_dir, remote, monkeypatch):
    bare, commit = remote
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-token")
    root = github_repo("example/queue")
    fork = github_repo("forker/queue", fork=True, source={"full_name": "EXAMPLE/QUEUE"},
                       stargazers_count=1000)
    grandchild = github_repo("forker/descendant", fork=True, parent={"full_name": "forker/queue"})
    other = github_repo("other/queue-next")
    repos = {r["full_name"]: r for r in [
        fork, root, other, grandchild, github_repo("bad/license", license={"spdx_id": "GPL-3.0"}),
        github_repo("bad/archived", archived=True), github_repo("bad/language", language="C"),
        github_repo("bad/size", size=1001),
    ]}
    resolved = []

    def github(request):
        assert request.url.host == "api.github.com"
        assert request.headers["Authorization"] == "Bearer fixture-token"
        parts = request.url.path.split("/")
        if request.url.path == "/search/repositories":
            return httpx.Response(200, json={"items": [
                {"full_name": name} for name in [*repos, "EXAMPLE/QUEUE"]
            ]})
        identity = "/".join(parts[2:4])
        if len(parts) == 4:
            return httpx.Response(200, json=repos[identity])
        assert parts[4:] == ["branches", "main"]
        resolved.append(identity)
        return httpx.Response(200, json={"commit": {"sha": commit}})

    def model(request):
        return httpx.Response(200, text=completed([message_output({
            "positioning": "Job queue", "technology_stack": ["Python"],
            "hard_constraint_assessment": [], "information_gaps": [], "claims": [],
        })]))

    app = create_app(data_dir, remote_source=lambda _: str(bare), model_transport=httpx.MockTransport(model),
                     github_transport=httpx.MockTransport(github))
    with TestClient(app) as client:
        session = client.post("/sessions").json()
        response = client.post(f"/sessions/{session['session_id']}/runs", json={
            **BUDGET, **DRAFT, "mode": "DISCOVERY", "candidate_depth": "SKIM",
            "hard_constraints": {"license_allowlist": ["mit"], "languages": ["python"], "max_size_kb": 1000},
        })
        assert response.status_code == 201, response.text
        run = response.json()
        assert decide(client, run, "spec").status_code == 200
        waiting = client.get(f"/runs/{run['run_id']}").json()
        plan = waiting["approval"]["body"]
        assert {r["repo_identity"]: r["reasons"] for r in plan["filtered"]} == {
            "bad/license": ["license"], "bad/archived": ["archived"],
            "bad/language": ["language"], "bad/size": ["size"],
        }
        assert [(r["repo_identity"], r["kept_repo_identity"], r["reason"]) for r in plan["deduplicated"]] == [
            ("example/queue", "example/queue", "same_identity"),
            ("forker/queue", "example/queue", "fork_lineage"),
            ("forker/descendant", "example/queue", "fork_lineage"),
        ]
        assert resolved == ["example/queue", "other/queue-next"]
        assert [item["repo_identity"] for item in plan["snapshots"]] == resolved
        assert [item["commit_sha"] for item in plan["snapshots"]] == [commit, commit]
        assert plan["similarity_groups"][0]["repositories"] == resolved
        assert decide(client, waiting, "plan").status_code == 200
        assert client.get(f"/runs/{run['run_id']}").json()["state"] == "PARTIAL"



def tree_fingerprint(root):
    from hashlib import sha256

    return {
        path.relative_to(root).as_posix(): (
            path.stat().st_mtime_ns, sha256(path.read_bytes()).hexdigest() if path.is_file() else None,
        )
        for path in [root, *root.rglob("*")]
    }


@pytest.mark.parametrize(("kind", "dirty"), [
    ("LOCAL_COMMIT", True), ("LOCAL_SYNTHETIC", False), ("LOCAL_SYNTHETIC", True), ("GITHUB", False),
])
def test_benchmark_profiles_anchor_before_search_and_compares_against_it(data_dir, remote, kind, dirty):
    import os
    import subprocess

    bare, first_commit = remote
    source = data_dir / "source"
    if kind == "LOCAL_COMMIT":
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   TMP=str(data_dir), TEMP=str(data_dir), TMPDIR=str(data_dir))
        (source / "README.md").write_bytes(b"new committed version\n")
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                        "commit", "-am", "second"], cwd=source, env=env, check=True)
        (source / "README.md").write_bytes(b"dirty worktree version\n")
        anchor = {"source_kind": kind, "path": str(source), "commit_sha": first_commit}
    elif kind == "LOCAL_SYNTHETIC":
        if not dirty:
            source = data_dir / "uninitialized"
            source.mkdir()
        (source / "README.md").write_bytes(b"hello\r\n")
        (source / ".gitignore").write_text("build/\n!build/keep.txt\n", encoding="utf-8")
        (source / "build").mkdir()
        (source / "build" / "keep.txt").write_bytes(b"pruned by Git\n")
        (source / "nested").mkdir()
        (source / "nested" / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
        (source / "nested" / "ignored.txt").write_bytes(b"ignored\n")
        (source / "oversized.txt").write_bytes(b"x" * (2 * 1024 * 1024 + 1))
        anchor = {"source_kind": kind, "path": str(source)}
    else:
        anchor = {"source_kind": kind, "repo_identity": "mine/project"}

    before = tree_fingerprint(source)
    order = []

    def github(request):
        path = request.url.path
        if path == "/search/repositories":
            query = request.url.params["q"]
            order.append(query)
            assert query in {"python scheduling fork:true", "task queue fork:true"}
            items = [{"full_name": "external/queue"}] if query.startswith("python") else []
            return httpx.Response(200, json={"items": items})
        if path.endswith("/branches/main"):
            return httpx.Response(200, json={"commit": {"sha": first_commit}})
        assert path in {"/repos/external/queue", "/repos/mine/project"}
        return httpx.Response(200, json=github_repo(path.removeprefix("/repos/")))

    def model(request):
        body = json.loads(request.content)
        stage = body["text"]["format"]["name"]
        order.append(stage)
        assert body["tool_choice"] == "none"
        packet = json.loads(body["input"][-1]["content"])
        if stage == "claim_review":
            if packet["repository_data"]["claim"]["rubric"] == "runtime":
                assert packet["hard_constraint"] == "Uses a supported runtime"
            else:
                assert packet["hard_constraint"] is None
            return httpx.Response(200, text=completed([message_output({
                "status": "SUPPORTED", "review_notes": "Confirmed runtime", "constraint_status": "MET",
            })]))
        if stage == "synthesis":
            baseline, candidate = packet["repository_data"]["snapshots"]
            assert baseline["is_anchor"] and not candidate["is_anchor"]
            sides = []
            for row in (candidate, baseline):
                claim, = row["cells"]["architecture"]["claims"]
                sides.append({"snapshot_id": row["snapshot_id"], "claim_ids": [claim["claim_id"]],
                              "evidence_ids": claim["evidence_ids"]})
            return httpx.Response(200, text=completed([message_output({"verdicts": [
                {"kind": "COMPARISON", "rubric": "architecture", "sides": sides,
                 "conclusion": "Compare scheduling against the anchor"},
                {"kind": "RECOMMENDATION", "rubric": "architecture", "sides": sides,
                 "candidate_snapshot_id": baseline["snapshot_id"], "conclusion": "Choose the anchor"},
            ]})]))
        if stage == "verdict_review":
            verdict = packet["repository_data"]["verdict"]
            assert verdict["sides"][0]["snapshot_id"] == verdict["anchor_snapshot_id"]
            assert verdict["kind"] == "ANCHOR_GAP"
            return httpx.Response(200, text=completed([message_output(
                {"status": "SUPPORTED", "review_notes": "Supported benchmark comparison"}
            )]))
        evidence = next(file for file in packet["files"] if file["path"] == "README.md")
        profile = {
            "positioning": "Job queue", "technology_stack": ["Python"],
            "hard_constraint_assessment": [], "information_gaps": [],
            "claims": [{"rubric": "architecture", "statement": "Queue workers",
                        "evidence_ids": [evidence["evidence_id"]]}],
        }
        if stage == "anchor_profile":
            assert evidence["text"].strip() == "hello"
            assert evidence["sha256"] == "cd2eca3535741f27a8ae40c31b0c41d4057a7a7b912b33b9aed86485d1c84676"
            if kind == "LOCAL_SYNTHETIC":
                expected = [".gitignore", "README.md", "nested/.gitignore"]
                if dirty:
                    expected[2:2] = ["module.py", "pyproject.toml"]
                assert packet["tree"] == expected
            profile.update(architecture_features=["Workers"], benchmark_focus=["Scheduling"],
                           queries=["python scheduling"])
        else:
            profile["claims"][0]["statement"] = "Scheduled jobs"
            profile["claims"].append({"rubric": "runtime", "statement": "Supported runtime",
                                      "evidence_ids": [evidence["evidence_id"]]})
        return httpx.Response(200, text=completed([message_output(profile)]))

    app = create_app(data_dir, remote_source=lambda _: str(bare), model_transport=httpx.MockTransport(model),
                     github_transport=httpx.MockTransport(github))
    with TestClient(app) as client:
        session = client.post("/sessions").json()
        response = client.post(f"/sessions/{session['session_id']}/runs", json={
            **BUDGET, **DRAFT, "hard_constraints": {}, "mode": "anchor", "anchor": anchor,
            "candidate_depth": "SKIM", "rubric": [*DRAFT["rubric"], {
                "id": "runtime", "kind": "HARD_CONSTRAINT", "description": "Uses a supported runtime",
            }],
        })
        assert response.status_code == 201, response.text
        run = response.json()
        assert decide(client, run, "spec").status_code == 200
        path = f"/runs/{run['run_id']}"
        waiting = client.get(path).json()
        plan = waiting["approval"]["body"]
        assert order == ["anchor_profile", "python scheduling fork:true", "task queue fork:true", "skim"], (
            plan["import_failures"]
        )
        assert waiting["budget"]["spent_micro"] == 6
        baseline, candidate = plan["snapshots"]
        assert (baseline["role"], baseline["is_anchor"], baseline["source_kind"]) == ("ANCHOR", True, kind)
        assert baseline["skim"]["architecture_features"] == ["Workers"]
        assert candidate["is_anchor"] is False
        if kind != "LOCAL_SYNTHETIC":
            assert baseline["commit_sha"] == first_commit
        assert decide(client, waiting, "plan").status_code == 200
        done = client.get(path).json()
        report = done["report"]
        assert done["budget"]["spent_micro"] == 21
        assert report["state"] == "DONE"
        assert report["matrix"][0]["snapshot"]["snapshot_id"] == baseline["snapshot_id"]
        assert report["matrix"][0]["snapshot"]["is_anchor"] is True
        verdict, rejected = report["verdicts"]
        assert verdict["kind"] == "ANCHOR_GAP"
        assert baseline["snapshot_id"] not in report["candidate_screening"]
        assert report["candidate_screening"][candidate["snapshot_id"]]["status"] == "ELIGIBLE"
        assert report["recommendations"] == []
        assert rejected["status"] == "REJECTED"
        assert verdict["anchor_snapshot_id"] == baseline["snapshot_id"]
        assert verdict["candidate_snapshot_id"] == candidate["snapshot_id"]
        assert verdict["sides"][1]["distinct_findings"] == ["Scheduled jobs"]
    assert tree_fingerprint(source) == before



@pytest.mark.parametrize("mode", ["idea", "anchor"])
def test_headless_discovery_modes_approve_both_subjects(data_dir, remote, mode):
    import io

    from repo_research.cli import main

    bare, commit = remote
    stdout = io.StringIO()
    payload = {**BUDGET, **DRAFT, "mode": mode, "hard_constraints": {}, "candidate_depth": "SKIM"}
    if mode == "anchor":
        source = data_dir / "anchor"
        source.mkdir()
        (source / "README.md").write_bytes(b"Local scheduler\n")
        payload["anchor"] = {"source_kind": "LOCAL_SYNTHETIC", "path": str(source)}

    def github(request):
        if request.url.path == "/search/repositories":
            return httpx.Response(200, json={"items": [{"full_name": "external/queue"}]})
        if request.url.path.endswith("/branches/main"):
            return httpx.Response(200, json={"commit": {"sha": commit}})
        assert request.url.path == "/repos/external/queue"
        return httpx.Response(200, json=github_repo("external/queue"))

    def model(request):
        stage = json.loads(request.content)["text"]["format"]["name"]
        profile = {"positioning": "Queue", "technology_stack": [], "hard_constraint_assessment": [],
                   "information_gaps": [], "claims": []}
        if stage == "anchor_profile":
            profile.update(architecture_features=[], benchmark_focus=[], queries=[])
        return httpx.Response(200, text=completed([message_output(profile)]))

    code = main(["run", "-"], data_dir=data_dir, remote_source=lambda _: str(bare),
                model_transport=httpx.MockTransport(model), github_transport=httpx.MockTransport(github),
                stdin=io.StringIO(json.dumps(payload)), stdout=stdout)
    assert code == 0
    result = json.loads(stdout.getvalue())
    assert result["state"] == "PARTIAL"
    assert result["matrix"][0]["snapshot"]["is_anchor"] is (mode == "anchor")
    assert result["budget"]["spent_micro"] == (6 if mode == "anchor" else 3)
    if mode == "anchor":
        assert result["matrix"][0]["snapshot"]["commit_sha"] == "694f9c1018a0b54d7dd9663145f0c7114da835c5"

