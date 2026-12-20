# Repo Research Agent

[English](README.md) | 简体中文

Repo Research Agent 是一个本地多仓代码调研工作台。你可以指定 Git 提交，审批调研范围和计划，从对比矩阵追溯到源码行、请求和核验记录。Python 服务直接读取裸仓快照，无需检出工作树或执行仓内代码。

## v3 如何工作

- **按问题验收**。每项任务绑定一个快照和一个问题，不同仓库的问题可以共享比较维度。深研首次准备结束时，同仓未答项可合并补查一次。缺少必答项或必要比较时交付部分报告。
- **逐条核验**。服务端回读引用字节。构建后端、Python 版本要求和直接依赖可按字面声明静态比对，其他结论交给独立模型复核。跨版本沿用局部结论需匹配验证凭据。
- **查看轨迹**。从矩阵或证据抽屉打开执行轨迹，查看修订、来源和按阶段与快照汇总的费用。历史分页与 SSE 实时事件合并展示。追问独立计费。
- **控制资源**。单次运行默认上限为 0.25 美元和 400,000 Token。全局设置中的可选费用上限只影响后续运行。服务端为收尾调用预留空间，兼容显式指定阶段保底的旧评测。每次运行默认最多并发 4 项工作，每秒最多 10 次模型请求。
- **数据边界**。轨迹保存在本地 SQLite。配置的模型服务会收到提示词和选取的代码片段，请先确认相关仓库允许向该服务发送源码。

### 真实模型评测

20 道回归题首轮运行中，有证据支持的必答事实覆盖从原版的 **26/62** 增至 v3 的 **37/62**。新增的 11 个命中中有 10 个来自两道 17 仓压力题。计量费用从 0.402340 美元降至 0.260734 美元。两个版本都只完整交付了 **1/20** 题，另 5 道新题均为部分交付。

本轮含重复实验共 142 次运行，质量分采用匿名模型复核，仍待人工复核。详见[真实实验结果与局限](evals/holdout/V3-LIVE.md)、[逐次运行数据](evals/holdout/v3-runs.csv)和[离线反例与复现步骤](evals/holdout/V3.md)。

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
.\.venv\Scripts\python.exe -m repo_research run examples/dispatch.json

# 对已封板 Run 发起只读追问
$runId = "your-run-id"
.\.venv\Scripts\python.exe -m repo_research followup $runId "该仓库使用了哪种构建后端？"

# 启动本地透明计量代理并检查前缀缓存行为
.\.venv\Scripts\python.exe -m repo_research meter-serve --port 8001
.\.venv\Scripts\python.exe -m repo_research cache-check --proxy-url http://127.0.0.1:8001
```

[双仓示例](examples/dispatch.json) 将 Click 与 Pluggy 的两个问题绑定到共同的调用分发维度。CLI 自动通过两次审批，运行可能产生上游费用。退出码 0、3、1 分别代表 DONE、PARTIAL、FAILED。API 可用 POST /sessions/{session_id}/runs 提交同一份 JSON，通过 GET /runs/{run_id}/events?after=0&limit=250 分页查看轨迹。

## v2 历史实验

以下数字仅对应历史版本。严格行区间命中率不能直接代表事实正确率。新版评分器将已用于诊断的 20 题作为回归集。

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

在四个固定案例上，增量复核的计量费用较全量重研降低 **57.3%**。旧评分器可能漏掉改写后的过期断言，历史 0/4 不能证明质量相同。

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
