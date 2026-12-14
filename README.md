# Repo Research Agent

English | [简体中文](README.zh-CN.md)

An evidence-grounded, budget-governed **multi-repository code research agent and local workbench**.

Repo Research Agent reads pinned Git commits from **checkout-free bare snapshots**, governs long research contexts across three layers, enforces server-minted line-range citations with two-stage verification, supports **incremental cross-commit revalidation**, and streams real-time approvals, matrix reports, evidence drawers, and metered cost telemetry to a local React workbench.

---

## Key Capabilities

- **Safe, Checkout-Free Bare Git Engine**: Ingests remote or local repositories as bare Git snapshots pinned to exact commit SHAs, reading source ranges directly by commit/path/line without executing repository hooks or checking out working trees.
- **Three-Layer Context Governance**: Combines bounded tool outputs, artifact offloading (`offload_only`), and checkpoint-based context resets (`offload_reset`) to keep token growth and cost under control.
- **Tool-Minted Evidence & Two-Stage Verification**: Citations are minted on the server with exact commit SHA, file path, line range, and content hash; an independent verification pass re-reads source slices before sealing a run.
- **Conservative Cross-Commit Revalidation**: Re-verifies prior claims against newer commits by re-checking changed evidence paths instead of re-researching entire repositories from scratch.
- **Transparent Metering Proxy**: Local HTTP proxy (`meter-serve`) records per-request prompt/cached/output tokens, locked PriceBook micro-cost, and enforces pre-dispatch budget admission and overrun circuit-breaking.
- **Local Web Workbench**: FastAPI + SSE backend paired with a React 19 / Vite / Tailwind CSS 4 UI for launching runs, approving plans, inspecting comparison matrices and source evidence, asking sealed follow-up questions, and tracking live cost/cache telemetry.

---

## Architecture & Design Docs

- [DESIGN_SPEC.md](DESIGN_SPEC.md) — Full system architecture, core boundary contracts, evaluation methodology, and roadmap (Chinese).
- [GLOSSARY.md](GLOSSARY.md) — Domain terminology and state definitions.
- [docs/adr/](docs/adr/) — Architecture Decision Records covering immutable runs, synthetic bare commits, stateless Responses history, tool-minted evidence, and two-stage verification.

---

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
.\.venv\Scripts\python.exe -m repo_research run payload.json

# Ask a read-only follow-up question against a sealed run
$runId = "your-run-id"
.\.venv\Scripts\python.exe -m repo_research followup $runId "Which build backend is used?"

# Start the transparent metering proxy and verify prefix-cache behavior
.\.venv\Scripts\python.exe -m repo_research meter-serve --port 8001
.\.venv\Scripts\python.exe -m repo_research cache-check --proxy-url http://127.0.0.1:8001
```

---

## Evaluation Highlights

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

Incremental revalidation cut metered cost by **57.3%**, reduced P50/P95 latency by **34–36%**, and prevented any stale claim release (`0/4`).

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
