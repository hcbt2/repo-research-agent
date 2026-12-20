# Repo Research Agent

English | [简体中文](README.zh-CN.md)

Repo Research Agent compares pinned Git commits in a local React workbench. Approve the scope and plan, inspect the verified findings, and follow a citation back to the source lines and the request that produced it. The Python service reads bare snapshots without checking out or executing repository code.

## How v3 works

- **Plan and finish.** A task ties one question to one snapshot. Different questions can share a comparison dimension. A DEEP worker can make one focused pass for missing answers. Required gaps yield a partial report.
- **Check the claim.** The server re-reads the cited bytes. Static checks cover literal build backends, Python requirements and direct dependencies. Other claims go through a separate model review. An unchanged local claim needs a matching verification receipt for reuse.
- **Inspect a run.** Select a claim or evidence link to see local events, revisions, and cost by phase and snapshot. The timeline reads paginated history alongside SSE. Follow-ups use a separate ledger.
- **Control resources.** Server defaults are $0.25 and 400,000 tokens per run. The optional global cost cap applies to future runs. Automatic admission leaves room for closing calls. Explicit legacy floors remain available for replay. The default limits are four concurrent workers and ten model requests per second per run.
- **Keep data local where possible.** Traces stay in SQLite. A configured model service receives prompts and selected repository excerpts. Only use repositories you are authorized to send to that provider.

### Live evaluation

Across the first pass of 20 regression questions, the baseline covered **26/62** required facts with evidence and v3 covered **37/62**. Two 17-repository questions accounted for 10 of the 11 additional hits. Measured cost went from $0.402340 to $0.260734. Both versions fully completed only **1/20** questions and returned partial reports for all five new questions.

These scores use anonymous model review and remain provisional pending human review. The study recorded 142 runs including repeats. See the [live results and limitations](evals/holdout/V3-LIVE.md), [per-run CSV](evals/holdout/v3-runs.csv) and [offline probes and protocol](evals/holdout/V3.md).

## Quick Start

### Prerequisites

- **Python** `3.13` (`>=3.13,<3.14`)
- **Git** (`2.x` with bare clone / `git show` / `git grep` support)
- **Node.js** `24.x` and **pnpm** `10.x` (for building the React workbench)

> **Platform Note**: The core research harness, CLI, FastAPI server, and React workbench are standard Python/Node applications. The sealed external evaluation scripts under `scripts/` (`Invoke-Eval.ps1`, Windows ACL snapshot locking, and DPAPI secret storage) are Windows-specific.

### 1. Install Dependencies

Run from the repository root:

```powershell
# Backend (Windows PowerShell)
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install ".[test]"

# Frontend workbench
pnpm --dir web install --frozen-lockfile
```

On macOS / Linux, replace the Python venv activation/binary path with `.venv/bin/python`.

### 2. Configure Upstream Model

Copy [.env.example](.env.example) as a reference and export the required environment variables in your shell before starting the app (the process reads environment variables directly):

```powershell
$env:API_KEY  = "your-api-key"
$env:BASE_URL = "https://api.deepseek.com/v1"   # optional, defaults to DeepSeek Responses API
$env:MODEL    = "deepseek-flash"                # optional
# $env:GITHUB_TOKEN = "ghp_..."                 # optional, for idea-mode GitHub discovery
```

### 3. Launch the Local Workbench

```powershell
.\.venv\Scripts\python.exe -m repo_research workbench
```

Open `http://127.0.0.1:8000` in your browser. On first launch, if `web/dist` is missing, the command automatically builds the frontend via `pnpm run build`. Press `Ctrl+C` to stop.

### 4. Headless CLI & Metering Commands

```powershell
# Run a JSON research payload headlessly
.\.venv\Scripts\python.exe -m repo_research run examples/dispatch.json

# Ask a read-only follow-up question against a sealed run
$runId = "your-run-id"
.\.venv\Scripts\python.exe -m repo_research followup $runId "Which build backend is used?"

# Start the transparent metering proxy and verify prefix-cache behavior
.\.venv\Scripts\python.exe -m repo_research meter-serve --port 8001
.\.venv\Scripts\python.exe -m repo_research cache-check --proxy-url http://127.0.0.1:8001
```

The [dispatch example](examples/dispatch.json) gives Click and Pluggy separate questions under one dimension. The CLI automatically approves both steps and can incur provider charges. Exit codes are 0 for DONE, 3 for PARTIAL and 1 for FAILED. The API accepts the same JSON via POST /sessions/{session_id}/runs. Use GET /runs/{run_id}/events?after=0&limit=250 to page through the trace.

## Historical v2 results

These figures describe earlier experiments. Strict line-range matches do not measure factual accuracy. The newer scorer treats the 20 previously examined cases as regression tests.

All benchmarks were executed on `deepseek-flash` (`reasoning.effort = "none"`) with a locked PriceBook (`deepseek-flash-usd-peak-2026-12-07`) and frozen gold ranges. Full tables, methodology, and caveats are documented in [evals/holdout/RESULTS.md](evals/holdout/RESULTS.md).

### 20-Case Internal Ablation (60 Runs, 0 Unknown Usage)

| Variant | Sealed `DONE` | Strict Citation Validity | Metered Cost (micro) | Cache Hit Rate | P50 / P95 Latency |
| --- | ---: | ---: | ---: | ---: | ---: |
| `raw_capped` | 4/20 | 24/223 (10.8%) | 417,644 | 54.44% | 108.68s / 242.65s |
| `offload_only` | 6/20 | 19/229 (8.3%) | 405,479 | 53.61% | 105.84s / 211.69s |
| **`offload_reset`** | 4/20 | **24/195 (12.3%)** | **364,463** | **59.10%** | 106.14s / 264.72s |

`offload_reset` achieved the lowest cost (**-12.7%** vs `raw_capped`), highest cache hit rate (**59.10%**), and highest strict citation validity (**12.3%**).

### Cross-Commit Revalidation (8 Runs, 0 Unknown Usage)

| Mode | Sealed `DONE` | Strict Citation Validity | Stale Claims Released | Metered Cost (micro) | Cache Hit Rate | P50 / P95 Latency |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **`incremental`** | **3/4** | **4/9 (44.4%)** | **0/4** | **18,454** | **85.66%** | **29.69s / 53.39s** |
| `full_research` | 2/4 | 7/22 (31.8%) | 0/4 | 43,196 | 71.58% | 45.17s / 83.02s |

Across four fixed cases, incremental runs cost **57.3%** less. The old scorer could miss reworded stale claims, so the observed 0/4 does not establish equal quality.

### 17-Repo Pressure Benchmark vs External Baseline (`dsh 0.2.2-rc.5`)

On the 17-repo `pressure-build-entry` benchmark (see [evals/external/README.md](evals/external/README.md)):

- **`dsh 0.2.2-rc.5`** (single-session parallel file reads): **9 requests**, **15,928 micro** (25.2% of `offload_reset`), **86.06%** cache hit rate, **26.03s**, **0/25** strict single-line gold citation validity (wide 1–49 line spans).
- **Repo Research Agent (`offload_reset`)** (per-repo isolation + two-stage verification): **47 requests**, **63,241 micro**, **7.28%** cache hit rate, **264.72s**, **7/40 (17.5%)** strict single-line gold citation validity.

This highlights the core architectural trade-off: single-session parallel scanning maximizes KV-cache reuse and speed on shallow breadth scans, whereas per-repo isolation with server-minted narrow slices and independent verification pays a latency/cost overhead in exchange for auditable, line-accurate citations.

---

## Development & Testing

```powershell
# Backend full regression suite
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider -q

# Frontend production build
pnpm --dir web run build

# Browser end-to-end acceptance tests (requires local Chrome)
pnpm --dir web run test:e2e

# Development servers (separate terminals)
$env:PYTHONPATH = "src"; .\.venv\Scripts\python.exe -m repo_research serve
pnpm --dir web run dev
```

---

## License

Released under the [MIT License](LICENSE).
