# Repo Research Agent

[English](README.md) | 简体中文

一个面向多代码仓的**强证据约束、预算可控代码调研 Agent 与本地工作台**。

Repo Research Agent 通过**无 checkout 裸仓只读引擎**读取锁定 commit 的源码，采用三层上下文治理控制长程调研开销，由服务端强制铸造精确行号引用并经两阶段独立核验防幻觉，支持代码仓升级后的**保守增量复核**，并提供实时流式审批、对比矩阵、源码证据抽屉与透明成本遥测的本地 React 工作台。

---

## 核心特性

- **无 Checkout 裸仓只读引擎**：将远端或本地代码仓以裸仓快照固化到精确 commit SHA，直接按 commit / 路径 / 行区间读取源码，不检出工作树、不执行仓内脚本与钩子。
- **三层上下文治理**：结合有界工具输出、产物卸载（`offload_only`）与检查点上下文重置（`offload_reset`），避免长程多仓调研撑爆上下文或失控烧费。
- **服务端证据铸造与两阶段核验**：所有引用由服务端绑定精确 commit SHA、文件路径、起止行与内容哈希；封板前由独立核验通道回读源码切片核对主张。
- **跨版本保守增量复核**：代码仓升级到新 commit 后，基于既有封板报告定向复核受影响证据链，避免全量重跑，同时严格拦截陈旧主张误放行。
- **透明计量代理与预算闸门**：本地代理（`meter-serve`）逐次记录命中/未命中输入、输出词元与锁定 PriceBook 微元费用，并在派发前执行保守预算准入与超额熔断。
- **本地 Web 工作台**：FastAPI + SSE 后端搭配 React 19 / Vite / Tailwind CSS 4 前端，支持发起调研、方案审批、横向对比矩阵、源码证据抽屉、封板追问与实时成本/缓存命中率监控。

---

## 架构与设计文档

- [DESIGN_SPEC.md](DESIGN_SPEC.md) — 完整架构设计、核心边界契约、评测口径与演进路线。
- [GLOSSARY.md](GLOSSARY.md) — 项目领域术语与状态定义。
- [docs/adr/](docs/adr/) — 架构决策记录（不可变 Run、本地快照合成裸提交、无状态 Responses 历史、工具铸造证据、两阶段核验）。

---

## 快速开始

### 环境要求

- **Python** `3.13`（`>=3.13,<3.14`）
- **Git** `2.x`
- **Node.js** `24.x` 与 **pnpm** `10.x`（用于构建前端工作台）

> **平台说明**：核心调研引擎、CLI、FastAPI 服务与 React 工作台均可跨平台运行；`scripts/` 下的外部基线隔离与评测脚本（`Invoke-Eval.ps1`、Windows ACL 快照锁定、DPAPI 凭据存储）仅面向 Windows。

### 1. 安装依赖

在项目根目录执行：

```powershell
# 后端安装（Windows PowerShell）
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install ".[test]"

# 前端安装
pnpm --dir web install --frozen-lockfile
```

在 macOS / Linux 下，将 `.venv\Scripts\python.exe` 替换为 `.venv/bin/python` 即可。

### 2. 配置上游模型

参考 [.env.example](.env.example)，在启动前于当前终端导出环境变量（程序直接读取进程环境变量）：

```powershell
$env:API_KEY  = "your-api-key"
$env:BASE_URL = "https://api.deepseek.com/v1"   # 可选，默认 DeepSeek Responses 接口
$env:MODEL    = "deepseek-flash"                # 可选
# $env:GITHUB_TOKEN = "ghp_..."                 # 可选，用于 Idea 模式检索 GitHub 仓库
```

### 3. 启动本地工作台

```powershell
.\.venv\Scripts\python.exe -m repo_research workbench
```

打开浏览器访问 `http://127.0.0.1:8000`。首次启动若检测到 `web/dist` 不存在会自动执行 `pnpm run build`；按 `Ctrl+C` 退出。

### 4. CLI 与透明计量命令

```powershell
# 无头模式执行 JSON 调研任务
.\.venv\Scripts\python.exe -m repo_research run payload.json

# 对已封板 Run 发起只读追问
$runId = "your-run-id"
.\.venv\Scripts\python.exe -m repo_research followup $runId "该仓库使用了哪种构建后端？"

# 启动本地透明计量代理并检查前缀缓存行为
.\.venv\Scripts\python.exe -m repo_research meter-serve --port 8001
.\.venv\Scripts\python.exe -m repo_research cache-check --proxy-url http://127.0.0.1:8001
```

---

## 评测与基准结果摘要

全部实测基于 `deepseek-flash`（`reasoning.effort = "none"`）、固定 PriceBook（`deepseek-flash-usd-peak-2026-12-07`）与冻结金标区间完成。完整数据表、复现方式与局限说明见 [evals/holdout/RESULTS.md](evals/holdout/RESULTS.md)。

### 20 题留出集内部消融（60 次运行，0 未知用量）

| 变体 | 完整交付 (`DONE`) | 严格引用有效 | 已计量费用（微元） | 缓存命中率 | P50 / P95 耗时 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `raw_capped` | 4/20 | 24/223 (10.8%) | 417,644 | 54.44% | 108.68s / 242.65s |
| `offload_only` | 6/20 | 19/229 (8.3%) | 405,479 | 53.61% | 105.84s / 211.69s |
| **`offload_reset`** | 4/20 | **24/195 (12.3%)** | **364,463** | **59.10%** | 106.14s / 264.72s |

`offload_reset` 在三组中费用最低（较 `raw_capped` 降 **12.7%**）、缓存命中率最高（**59.10%**）且严格引用有效率最高（**12.3%**）。

### 跨版本增量复核对照（8 次运行，0 未知用量）

| 模式 | 完整交付 (`DONE`) | 严格引用有效 | 陈旧主张误放行 | 已计量费用（微元） | 缓存命中率 | P50 / P95 耗时 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **增量复核 (`incremental`)** | **3/4** | **4/9 (44.4%)** | **0/4** | **18,454** | **85.66%** | **29.69s / 53.39s** |
| 全量重研 (`full_research`) | 2/4 | 7/22 (31.8%) | 0/4 | 43,196 | 71.58% | 45.17s / 83.02s |

增量复核相比全量重研**降本 57.3%**，P50/P95 延迟缩短 **34–36%**，且陈旧主张误放行为 **0/4**。

### 17 仓压力题横向对照（vs `dsh 0.2.2-rc.5`）

在 17 仓 `pressure-build-entry` 压力题上（复现说明见 [evals/external/README.md](evals/external/README.md)）：

- **`dsh 0.2.2-rc.5`**（单会话并行读文件）：**9 次请求**、**15,928 微元**（约为 `offload_reset` 的 25.2%）、缓存命中率 **86.06%**、耗时 **26.03s**，严格单行金标引用有效 **0/25**（引用多为 1–49 行宽区间）。
- **本系统 (`offload_reset`)**（按仓隔离 + 两阶段核验）：**47 次请求**、**63,241 微元**、缓存命中率 **7.28%**、耗时 **264.72s**，严格单行金标引用有效 **7/40 (17.5%)**。

这直观体现了两类架构的取舍：单会话并发扫描在浅层广度题上能最大化复用 KV Cache 与速度；按仓隔离 + 窄切片证据铸造 + 独立核验则以额外往返开销换取可审计的精确行级引用。

---

## 开发与测试

```powershell
# 后端全量回归测试
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider -q

# 前端生产构建
pnpm --dir web run build

# 浏览器端到端验收（需本机安装 Chrome）
pnpm --dir web run test:e2e

# 本地开发模式（分终端运行）
$env:PYTHONPATH = "src"; .\.venv\Scripts\python.exe -m repo_research serve
pnpm --dir web run dev
```

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
