# Repo Research Agent

**Compare how repositories implement the same idea. Trace each finding to the exact lines of a Git commit.**

[![Offline checks](https://github.com/hcbt2/repo-research-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/hcbt2/repo-research-agent/actions/workflows/ci.yml)
[![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB)](pyproject.toml)
[![MIT](https://img.shields.io/badge/License-MIT-26834A)](LICENSE)

English · [简体中文](README.zh-CN.md) · [Quick start](#quick-start) · [Architecture](#architecture) · [Evaluation](#evaluation) · [Development](#development)

Repo Research Agent is a local workbench and CLI for multi-repository code research. Choose repositories, discover candidates from an idea, or compare alternatives against a reference project. Review the research plan, open citations in a side-by-side report, and see which questions remain unanswered.

## A comparison you can run

**Where do the arguments passed to a callback come from?** Click dispatches commands and Pluggy dispatches hooks. The [example request](examples/dispatch.json) gives them different questions under one comparison dimension, `dispatch`.

| Pinned repository | Question | Evidence required |
| --- | --- | --- |
| [Click · 874ca2b](https://github.com/pallets/click/tree/874ca2bc1c30d93a4ac6e36a15ed685eafe89097) | How does a command invoke its callback? | The call site and the source of its arguments |
| [Pluggy · f8aa4a0](https://github.com/pytest-dev/pluggy/tree/f8aa4a009716a7994f2f6c1947d9fa69feccbdd5) | How does a hook forward parameters? | The execution callback and the arguments it receives |

In the workbench, select a finding to inspect the source range and the request that produced it. If the agent finds a call site but cannot establish where its arguments came from, the report can still show the evidence it found. The missing requirement keeps the run `PARTIAL`.

## Quick start

Use **Python 3.13**, **Git 2.x**, **Node.js 24** and **pnpm 10**. The CLI requires Python and Git only. For a live run, use a model endpoint that supports the Responses API.

```bash
git clone https://github.com/hcbt2/repo-research-agent.git
cd repo-research-agent
pnpm --dir web install --frozen-lockfile
```

Choose one shell. The prompt reads your key without putting it in shell history. For a CLI-only install, skip the pnpm and workbench commands.

**Windows · PowerShell**

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install ".[test]"
$env:API_KEY = [System.Net.NetworkCredential]::new("", (Read-Host "API_KEY" -AsSecureString)).Password
python -m repo_research workbench
```

**macOS / Linux · Bash**

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install ".[test]"
read -rs -p "API_KEY " API_KEY
echo
export API_KEY
python -m repo_research workbench
```

Open [localhost:8000](http://127.0.0.1:8000). The first launch builds the frontend if `web/dist` is missing. Choose the specified-repositories mode (指定仓库横评), enter the repositories and question above, then review the scope and plan. Stop the server with `Ctrl+C`.

> [!IMPORTANT]
> The backend reads Git snapshots without checking out or running the target code. Traces stay in local SQLite, but prompts and selected source excerpts go to your model provider. Use only code you have permission to share. Live calls may incur charges.

### Run the exact example from the CLI

In the activated environment, run the following command from the project root. The CLI **automatically approves both the scope and plan**.

```bash
python -m repo_research run examples/dispatch.json
```

Check the exit code in automation. `0` means `DONE`, `3` means `PARTIAL`, and `1` means `FAILED`. A read-only follow-up uses a separate usage ledger and leaves the original report intact.

```bash
python -m repo_research followup RUN_ID "Where are the callback arguments assembled?"
```

Replace `RUN_ID` with the ID of a finalized run.

### Configuration and limits

Set environment variables before launching. [`.env.example`](.env.example) documents the names. Copying the file alone does not export them.

| Variable | Purpose | Default |
| --- | --- | --- |
| `API_KEY` | Model provider credential | Required for live calls |
| `BASE_URL` | Responses API base URL | `https://api.deepseek.com/v1` |
| `MODEL` | Model identifier | `deepseek-flash` |
| `GITHUB_TOKEN` | Higher GitHub API rate limits during discovery | Optional |

The server defaults to **$0.25 and 400,000 tokens per run**, with up to **4 concurrent workers** and **10 model requests per second** per run. Changing the global cost cap affects future runs. The budget policy reserves capacity for final calls. Inspect phase and snapshot costs in the workbench.

## Architecture

```mermaid
flowchart LR
    A[Approve scope] --> B[Pin Git snapshots]
    B --> C[Approve task plan]
    C --> D[Read snapshots in parallel]
    D --> E[Check citations and claims]
    E --> F[Compare findings and gaps]
    F --> G[Read-only follow-up]
```

| Design decision | How it works |
| --- | --- |
| [Pin the source](src/repo_research/snapshot_store.py) | Bare Git snapshots keep each citation tied to a commit even when a branch moves. |
| [Track completion per task](src/repo_research/planning.py) | Each task binds a question to one snapshot, with dependencies and completion criteria. A deep worker can take one focused pass at missing answers. |
| [Bound context and concurrency](src/repo_research/context_governance.py) | Large tool results can be stored outside the prompt and fetched by page. The [scheduler](src/repo_research/scheduler.py) uses a semaphore for active workers and a separate clock for request spacing. |
| [Verify the claim](src/repo_research/verification.py) | The server rereads the cited bytes. Static extractors check literal declarations such as Python requirements, build backends and direct dependencies. Other claims receive a separate model review. |
| [Recheck changes](src/repo_research/cross_commit.py) | Changed paths, dependencies and configuration guide reinspection. Reusing an unchanged local claim requires a matching verification receipt. |
| [Replay the run](src/repo_research/tracing.py) | FastAPI streams events over SSE. The React workbench combines live events with paginated history so a reload preserves access to earlier steps. |

<details>
<summary>HTTP endpoints and cache diagnostics</summary>

Submit the same JSON to `POST /sessions/{session_id}/runs`. Read events with `GET /runs/{run_id}/events?after=0&limit=250`.

To measure prefix caching, start the proxy in one terminal and run the probe in a second configured terminal. The probe makes billable model calls.

```bash
python -m repo_research meter-serve --port 8001
```

```bash
python -m repo_research cache-check --proxy-url http://127.0.0.1:8001
```

</details>

## Evaluation

The first pass of the [paired study](evals/holdout/V3-LIVE.md) used the same 20 regression questions for each revision. Coverage counts required facts backed by evidence. Completion counts questions for which the agent met all required tasks.

| Revision | Facts covered | Complete runs | Requests | Total cost (USD) |
| --- | ---: | ---: | ---: | ---: |
| [Baseline](https://github.com/hcbt2/repo-research-agent/commit/a1a7a3e) | 26/62 (41.9%) | 1/20 | 448 | $0.402340 |
| [v3](https://github.com/hcbt2/repo-research-agent/commit/d12a395) | 37/62 (59.7%) | 1/20 | 340 | $0.260734 |

**Coverage increased, but completion stayed at 1/20.** Two 17-repository questions accounted for 10 of the 11 additional facts. The other 18 questions went from 5/28 to 6/28. Both versions returned partial reports on all five new questions. The lower cost coincided with fewer delivered assertions. Anonymous model grading awaits human review.

The full study includes 142 runs across four revisions and repeats. See the [protocol](evals/holdout/V3.md), [revision manifest](evals/holdout/v3-experiment.json) and [per-run CSV](evals/holdout/v3-runs.csv). The [v2 experiments](evals/holdout/RESULTS.md) and [external comparison](evals/external/README.md) use a different citation metric.

## Development

Run the [offline CI checks](.github/workflows/ci.yml) from the repository root after installing dependencies above. Browser tests use local Chrome. These tests do not require a model key.

```bash
npm ci --prefix evals/external --ignore-scripts --no-audit --no-fund
python -m pytest -p no:cacheprovider -q
pnpm --dir web run build
pnpm --dir web run test:e2e
```

For live editing, run `python -m repo_research serve` and `pnpm --dir web run dev` in separate terminals. Open [localhost:5173](http://127.0.0.1:5173). The sealed external evaluation scripts use Windows ACLs and DPAPI.

## License

[MIT](LICENSE)
