"""Deterministic local FastAPI backend server for Playwright browser E2E acceptance tests.

Runs the real `repo_research.app.create_app` (real SQLite WAL + real system Git bare repos)
with a deterministic local MockTransport so browser tests exercise every real backend seam
without external network flakiness or paid API calls.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import mkdtemp

import httpx
import uvicorn


WORKTREE_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(WORKTREE_ROOT / "src"))


def _build_git_repo(
    base_dir: Path,
    name: str,
    files_v1: dict[str, bytes],
    files_v2: dict[str, bytes] | None = None,
) -> tuple[Path, str, str]:
    source = base_dir / f"src_{name}"
    source.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_DATE="2026-01-01T00:00:00Z",
        GIT_COMMITTER_DATE="2026-01-01T00:00:00Z",
        TMP=str(base_dir),
        TEMP=str(base_dir),
        TMPDIR=str(base_dir),
    )

    def git(*args: str) -> str:
        return (
            subprocess.check_output(
                [
                    "git",
                    "-c",
                    "user.name=E2EFixture",
                    "-c",
                    "user.email=e2e@example.test",
                    "-c",
                    "core.autocrlf=false",
                    *args,
                ],
                cwd=source,
                env=env,
                stderr=subprocess.PIPE,
            )
            .decode("utf-8")
            .strip()
        )

    git("init", "--initial-branch=main", "--template=", "--object-format=sha1")
    for rel_path, raw in files_v1.items():
        target = source / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    git("add", ".")
    git("commit", "-m", "v1 snapshot")
    sha_v1 = git("rev-parse", "HEAD")
    git("branch", "v1", sha_v1)

    sha_main = sha_v1
    if files_v2:
        env["GIT_AUTHOR_DATE"] = "2026-02-01T00:00:00Z"
        env["GIT_COMMITTER_DATE"] = "2026-02-01T00:00:00Z"
        for rel_path, raw in files_v2.items():
            target = source / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        git("add", ".")
        git("commit", "-m", "v2 upgrade")
        sha_main = git("rev-parse", "HEAD")

    bare = base_dir / f"{name}.git"
    git("clone", "--bare", "--template=", ".", str(bare))
    return bare, sha_v1, sha_main


def _sse_completed(output: list[dict], *, include_usage: bool = True) -> str:
    response: dict = {"status": "completed", "output": output}
    if include_usage:
        response["usage"] = {
            "input_tokens": 1000,
            "input_tokens_details": {"cached_tokens": 600},
            "output_tokens": 200,
        }
    return (
        "event: response.completed\ndata: "
        + json.dumps({"type": "response.completed", "response": response})
        + "\n\n"
    )


def _msg(payload: dict, msg_id: str) -> dict:
    return {
        "type": "message",
        "role": "assistant",
        "id": msg_id,
        "content": [{"type": "output_text", "text": json.dumps(payload)}],
    }


def _extract_goal_text(body: dict) -> str:
    parts: list[str] = []
    for item in body.get("input", []):
        content = item.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and isinstance(c.get("text"), str):
                    parts.append(c["text"])
    return "\n".join(parts)


def make_transports(commits: dict[str, str]):
    unknown_emitted = False

    async def handle_model(request: httpx.Request) -> httpx.Response:
        nonlocal unknown_emitted
        body = json.loads(request.content.decode("utf-8"))
        full_text = _extract_goal_text(body)

        if "[UNKNOWN_USAGE]" in full_text and not unknown_emitted:
            unknown_emitted = True
            return httpx.Response(
                200,
                text=_sse_completed(
                    [
                        _msg(
                            {
                                "positioning": "Partial stream without usage",
                                "technology_stack": ["Python"],
                                "hard_constraint_assessment": [],
                                "information_gaps": [],
                                "claims": [],
                            },
                            "msg_unknown",
                        )
                    ],
                    include_usage=False,
                ),
            )

        # Structured output calls (no tools)
        if not body.get("tools"):
            fmt = body.get("text", {}).get("format", {})
            schema = fmt.get("schema", {})
            props = schema.get("properties", {})
            last_content = body["input"][-1].get("content", "{}")
            try:
                packet = json.loads(last_content) if isinstance(last_content, str) else {}
            except json.JSONDecodeError:
                packet = {}

            # 1. AnchorProfile
            if "positioning" in props and "queries" in props:
                ev_id = packet["files"][0]["evidence_id"]
                return httpx.Response(
                    200,
                    text=_sse_completed(
                        [
                            _msg(
                                {
                                    "positioning": "Async Python baseline client",
                                    "technology_stack": ["Python", "asyncio"],
                                    "hard_constraint_assessment": ["MIT license"],
                                    "information_gaps": ["queue backpressure"],
                                    "claims": [
                                        {
                                            "rubric": packet["rubric"][0]
                                            if isinstance(packet.get("rubric"), list)
                                            and isinstance(packet["rubric"][0], str)
                                            else "architecture",
                                            "statement": "Baseline async dispatcher reference",
                                            "evidence_ids": [ev_id],
                                        }
                                    ],
                                    "architecture_features": ["connection pool"],
                                    "benchmark_focus": ["task scheduling"],
                                    "queries": ["async task scheduler python"],
                                },
                                "msg_anchor",
                            )
                        ]
                    ),
                )

            # 2. SkimOutput
            if "positioning" in props:
                ev_id = packet["files"][0]["evidence_id"]
                first_rubric = "architecture"
                raw_rubric = packet.get("rubric")
                if isinstance(raw_rubric, list) and raw_rubric:
                    first_rubric = (
                        raw_rubric[0]
                        if isinstance(raw_rubric[0], str)
                        else raw_rubric[0].get("id", "architecture")
                    )
                return httpx.Response(
                    200,
                    text=_sse_completed(
                        [
                            _msg(
                                {
                                    "positioning": "CLI & task execution toolkit",
                                    "technology_stack": ["Python"],
                                    "hard_constraint_assessment": ["MIT verified"],
                                    "information_gaps": ["engine dispatch queue implementation"],
                                    "claims": [
                                        {
                                            "rubric": first_rubric,
                                            "statement": "README速览发现基础入口 <script>window.__xss='skim'</script>",
                                            "evidence_ids": [ev_id],
                                        }
                                    ],
                                },
                                "msg_skim",
                            )
                        ]
                    ),
                )

            # 3. SynthesisBatch
            if "selected_claim_ids" in props:
                snaps = packet.get("repository_data", {}).get("snapshots", [])
                ids = [
                    c["claim_id"]
                    for s in snaps
                    for cell in s.get("cells", {}).values()
                    for c in cell.get("claims", [])
                ]
                return httpx.Response(
                    200,
                    text=_sse_completed(
                        [_msg({"selected_claim_ids": ids[:60]}, "msg_syn_batch")]
                    ),
                )

            # 4. SynthesisOutput
            if "verdicts" in props:
                snaps = packet.get("repository_data", {}).get("snapshots", [])
                first_rubric = "architecture"
                raw_rubric = packet.get("rubric")
                if isinstance(raw_rubric, list) and raw_rubric:
                    first_rubric = (
                        raw_rubric[0]
                        if isinstance(raw_rubric[0], str)
                        else raw_rubric[0].get("id", "architecture")
                    )
                verdicts = []
                if len(snaps) >= 2:
                    s0, s1 = snaps[0], snaps[1]
                    c0 = s0.get("cells", {}).get(first_rubric, {}).get("claims", [])
                    c1 = s1.get("cells", {}).get(first_rubric, {}).get("claims", [])
                    if c0 and c1:
                        sides = [
                            {
                                "snapshot_id": s0["snapshot_id"],
                                "claim_ids": [c0[0]["claim_id"]],
                                "evidence_ids": c0[0]["evidence_ids"][:1],
                            },
                            {
                                "snapshot_id": s1["snapshot_id"],
                                "claim_ids": [c1[0]["claim_id"]],
                                "evidence_ids": c1[0]["evidence_ids"][:1],
                            },
                        ]
                        verdicts.append(
                            {
                                "kind": "COMPARISON",
                                "rubric": first_rubric,
                                "sides": sides,
                                "candidate_snapshot_id": None,
                                "conclusion": "双侧源码对比结论 <script>window.__xss='verdict'</script>：Click 具备显式队列边界。",
                            }
                        )
                        target_cand = s1["snapshot_id"] if s0.get("is_anchor") else s0["snapshot_id"]
                        verdicts.append(
                            {
                                "kind": "RECOMMENDATION",
                                "rubric": first_rubric,
                                "sides": sides,
                                "candidate_snapshot_id": target_cand,
                                "conclusion": "候选方案在当前硬约束待核状态下建议降级复核后采用。",
                            }
                        )
                return httpx.Response(
                    200,
                    text=_sse_completed([_msg({"verdicts": verdicts}, "msg_synthesis")]),
                )

            # 5. ClaimReview / VerdictReview
            if "review_notes" in props:
                review_payload: dict = {
                    "status": "SUPPORTED",
                    "review_notes": "Source slice matches claim statement",
                }
                if "constraint_status" in props:
                    review_payload["constraint_status"] = "MET"
                return httpx.Response(
                    200,
                    text=_sse_completed([_msg(review_payload, "msg_review")]),
                )

            # 6. FollowUp Q&A (Ticket 10 / Ticket 12)
            if "answer" in props:
                ev_ids: list[str] = []
                claim_ids: list[str] = []
                repo_data = packet.get("repository_data", packet)
                if isinstance(repo_data, dict):
                    ev_list = repo_data.get("evidence")
                    if isinstance(ev_list, list) and ev_list:
                        first_ev = ev_list[0]
                        if isinstance(first_ev, dict) and "evidence_id" in first_ev:
                            ev_ids.append(first_ev["evidence_id"])
                    elif isinstance(ev_list, dict) and ev_list:
                        ev_ids.append(next(iter(ev_list.keys())))
                    cl_list = repo_data.get("claims")
                    if isinstance(cl_list, list) and cl_list:
                        first_cl = cl_list[0]
                        if isinstance(first_cl, dict) and "claim_id" in first_cl:
                            claim_ids.append(first_cl["claim_id"])
                ans_payload: dict = {}
                for k in props:
                    if k == "answer":
                        ans_payload[k] = "根据已固化快照核实，dispatch_task 在第 25 行完成了有界队列分发。"
                    elif "evidence" in k:
                        ans_payload[k] = ev_ids
                    elif "claim" in k:
                        ans_payload[k] = claim_ids
                    elif "verdict" in k:
                        ans_payload[k] = []
                    elif props[k].get("type") == "array":
                        ans_payload[k] = []
                    elif props[k].get("type") == "string":
                        ans_payload[k] = "ok"
                return httpx.Response(
                    200,
                    text=_sse_completed([_msg(ans_payload, "msg_followup")]),
                )

            # 7. Conversational ResearchSpec / ResearchPlan revisions
            if "snapshots" in props or "depths" in props:
                # Plan revision
                plan_out: dict = {}
                draft = packet["draft"]
                snaps = draft["snapshots"]
                if "goal" in props:
                    plan_out["goal"] = draft["goal"] + "（对话更新）"
                if "snapshots" in props and isinstance(snaps, list):
                    updated_snaps = []
                    for idx, s in enumerate(snaps):
                        copy_s = {key: s[key] for key in ("snapshot_id", "depth")}
                        if idx == len(snaps) - 1 and not copy_s.get("is_anchor"):
                            copy_s["depth"] = "SKIM"
                        updated_snaps.append(copy_s)
                    plan_out["snapshots"] = updated_snaps
                for k, v in props.items():
                    if k not in plan_out:
                        if k in packet:
                            plan_out[k] = packet[k]
                        elif v.get("type") == "array":
                            plan_out[k] = []
                        elif v.get("type") == "string":
                            plan_out[k] = "updated"
                return httpx.Response(
                    200,
                    text=_sse_completed([_msg(plan_out, "msg_plan_rev")]),
                )

            # ResearchSpec revision (SPECIFIED or DISCOVERY/BENCHMARK)
            if "repositories" in props:
                spec_out: dict = {
                    **packet["draft"],
                    "goal": packet["draft"]["goal"] + "（对话更新）",
                }
                filtered = {k: v for k, v in spec_out.items() if k in props}
                return httpx.Response(
                    200,
                    text=_sse_completed([_msg(filtered, "msg_spec_specified_rev")]),
                )

            return httpx.Response(
                200,
                text=_sse_completed(
                    [
                        _msg(
                            {
                                "goal": "对话收敛后的异步调度器发现规格",
                                "hard_constraints": {
                                    "license_allowlist": ["MIT"],
                                    "languages": ["Python"],
                                    "allow_archived": False,
                                    "max_size_kb": None,
                                },
                                "rubric": [
                                    {
                                        "id": "architecture",
                                        "kind": "COMPARISON",
                                        "description": "核心调度架构",
                                    },
                                    {
                                        "id": "extensibility",
                                        "kind": "COMPARISON",
                                        "description": "对话新增插件扩展性维度",
                                    },
                                    {
                                        "id": "license",
                                        "kind": "HARD_CONSTRAINT",
                                        "description": "MIT 许可证合规",
                                    },
                                ],
                                "queries": ["async task scheduler python"],
                            },
                            "msg_spec_rev",
                        )
                    ]
                ),
            )

        # Tool-calling DEEP exploration loop
        if "[SLOW_RESEARCH]" in full_text:
            await asyncio.sleep(3.5)

        inputs = body.get("input", [])
        tool_outputs = [item for item in inputs if item.get("type") == "function_call_output"]

        if not tool_outputs:
            calls = [
                {
                    "type": "function_call",
                    "id": "fc_list_1",
                    "call_id": "call_list_1",
                    "name": "list",
                    "arguments": "{}",
                }
            ]
            return httpx.Response(200, text=_sse_completed(calls))

        last_out_raw = tool_outputs[-1].get("output", "{}")
        try:
            last_out = json.loads(last_out_raw)
        except json.JSONDecodeError:
            last_out = {}

        if "files" in last_out:
            files = last_out["files"]
            if "[TELEMETRY]" in full_text and "src/trace.py" in files:
                target_path, start_l, end_l = "src/trace.py", 1, 100
            elif "src/engine.py" in files:
                target_path, start_l, end_l = "src/engine.py", 25, 26
            else:
                target_path, start_l, end_l = files[0], 1, 2
            calls = [
                {
                    "type": "function_call",
                    "id": "fc_read_1",
                    "call_id": "call_read_1",
                    "name": "read",
                    "arguments": json.dumps(
                        {"path": target_path, "start_line": start_l, "end_line": end_l}
                    ),
                }
            ]
            return httpx.Response(200, text=_sse_completed(calls))

        if "evidence_id" in last_out:
            ev_id = last_out["evidence_id"]
            calls = [
                {
                    "type": "function_call",
                    "id": "fc_claim_1",
                    "call_id": "call_claim_1",
                    "name": "record_claim",
                    "arguments": json.dumps(
                        {
                            "rubric": "architecture",
                            "statement": "核心队列分发实现 <img src=x onerror=\"window.__xss='claim'\"> 已在 L25-L26 取证核实",
                            "scope": "LOCAL",
                            "evidence_ids": [ev_id],
                        }
                    ),
                }
            ]
            return httpx.Response(200, text=_sse_completed(calls))

        done_msg = [
            {
                "type": "message",
                "role": "assistant",
                "id": "msg_deep_done",
                "content": [{"type": "output_text", "text": "Deep exploration finished."}],
            }
        ]
        return httpx.Response(200, text=_sse_completed(done_msg))

    async def handle_github(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/search/repositories":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"full_name": "pallets/click"},
                        {"full_name": "tiangolo/typer"},
                        {"full_name": "broken/missing"},
                    ]
                },
            )
        if path.startswith("/repos/") and "/branches/" in path:
            identity = path.removeprefix("/repos/").split("/branches/")[0]
            sha_map = {
                "pallets/click": commits["click_v1"],
                "tiangolo/typer": commits["typer_main"],
                "encode/httpx": commits["httpx_main"],
                "broken/missing": "deadbeef" * 5,
            }
            return httpx.Response(200, json={"commit": {"sha": sha_map.get(identity, commits["click_v1"])}})
        if path.startswith("/repos/"):
            identity = path.removeprefix("/repos/")
            return httpx.Response(
                200,
                json={
                    "full_name": identity,
                    "default_branch": "main",
                    "private": False,
                    "visibility": "public",
                    "disabled": False,
                    "archived": False,
                    "language": "Python",
                    "license": {"spdx_id": "MIT"},
                    "size": 128,
                    "stargazers_count": 2500 if "click" in identity else 1200,
                    "pushed_at": "2026-02-01T00:00:00Z",
                    "topics": ["python", "async"],
                },
            )
        return httpx.Response(404, json={"message": "Not found"})

    return httpx.MockTransport(handle_model), httpx.MockTransport(handle_github)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()

    data_root = WORKTREE_ROOT / ".data"
    data_root.mkdir(exist_ok=True)
    temp_dir = Path(mkdtemp(prefix="e2e_workbench_", dir=data_root))

    try:
        before_lines = b"".join(
            f"# context before line {i:02d}\r\n".encode("utf-8") for i in range(1, 25)
        )
        line_25 = b'def dispatch_task(queue):  # <script>window.__xss = "code";</script>\r\n'
        line_26 = b'LONG_PAYLOAD = "' + (b"X" * 4150) + b'"\r\n'
        after_lines = b"".join(
            f"# context after line {i:02d}\r\n".encode("utf-8") for i in range(27, 51)
        )
        engine_v1 = before_lines + line_25 + line_26 + after_lines
        engine_v2 = (
            before_lines
            + b"def dispatch_task(queue, *, priority=True):  # upgraded v2 commit\r\n"
            + line_26
            + after_lines
        )

        click_bare, click_v1, click_main = _build_git_repo(
            temp_dir,
            "click",
            files_v1={
                "README.md": (
                    b"# Click Scheduler\r\n\r\n"
                    b'Malicious markdown <script>window.__xss="readme";</script>'
                    b'<img src=x onerror="window.__xss=\'img\'">\r\n'
                ),
                "pyproject.toml": b'[project]\nname = "click"\nlicense = "MIT"\n',
                "src/engine.py": engine_v1,
                "src/trace.py": (b"# context example " + b"x" * 130 + b"\n") * 100,
            },
            files_v2={"src/engine.py": engine_v2},
        )

        typer_bare, _, typer_main = _build_git_repo(
            temp_dir,
            "typer",
            files_v1={
                "README.md": b"# Typer Runner\r\n\r\nLightweight CLI runner.\r\n",
                "pyproject.toml": b'[project]\nname = "typer"\nlicense = "MIT"\n',
                "src/runner.py": b"def run():\r\n    return True\r\n",
            },
        )

        httpx_bare, _, httpx_main = _build_git_repo(
            temp_dir,
            "httpx",
            files_v1={
                "README.md": b"# HTTPX Anchor\r\n\r\nBaseline async client.\r\n",
                "pyproject.toml": b'[project]\nname = "httpx"\nlicense = "MIT"\n',
                "src/client.py": b"async def fetch():\r\n    return 200\r\n",
            },
        )

        repo_map = {
            "pallets/click": str(click_bare),
            "tiangolo/typer": str(typer_bare),
            "encode/httpx": str(httpx_bare),
            "broken/missing": str(temp_dir / "nonexistent_missing_repo.git"),
        }

        commits = {
            "click_v1": click_v1,
            "click_main": click_main,
            "typer_main": typer_main,
            "httpx_main": httpx_main,
        }

        from repo_research.app import create_app

        model_transport, github_transport = make_transports(commits)
        app = create_app(
            temp_dir / "store",
            remote_source=lambda identity: repo_map.get(
                identity.lower(), str(temp_dir / "missing.git")
            ),
            model_transport=model_transport,
            github_transport=github_transport,
        )

        print(
            "E2E_READY " + json.dumps({"port": args.port, "commits": commits}),
            flush=True,
        )
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
