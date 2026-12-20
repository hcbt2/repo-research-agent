# Repo Research Agent

**对比多个仓库如何实现同一项功能，从每条结论回到对应 Git 提交的源码行。**

[![Offline checks](https://github.com/hcbt2/repo-research-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/hcbt2/repo-research-agent/actions/workflows/ci.yml)
[![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB)](pyproject.toml)
[![MIT](https://img.shields.io/badge/License-MIT-26834A)](LICENSE)

[English](README.md) · 简体中文 · [快速开始](#快速开始) · [技术架构](#技术架构) · [效果评测](#效果评测) · [开发与测试](#开发与测试)

Repo Research Agent 是一个多仓库代码调研工具，提供本地工作台和命令行。你可以指定仓库做横评，从一个想法出发寻找候选项目，或以自己的项目为基准分析差距。在工作台里，你可以审核调研计划、并排查看结论、打开源码引用，也能看到哪些问题还没有答案。

## 用一个问题比较两个仓库

**回调函数收到的参数从哪里来？** Click 负责分发命令，Pluggy 负责分发钩子。[示例任务](examples/dispatch.json) 把两者放在同一个「调用分发」维度（`dispatch`）下，为每个仓库分别定义问题和验收条件。

| 固定版本 | 调研问题 | 需要找到的证据 |
| --- | --- | --- |
| [Click · 874ca2b](https://github.com/pallets/click/tree/874ca2bc1c30d93a4ac6e36a15ed685eafe89097) | 命令如何调用回调函数？ | 实际调用位置和参数来源 |
| [Pluggy · f8aa4a0](https://github.com/pytest-dev/pluggy/tree/f8aa4a009716a7994f2f6c1947d9fa69feccbdd5) | 钩子如何转发参数？ | 执行回调的位置及其接收的参数 |

点击工作台中的结论，可以查看引用的源码行和产生这条结论的请求。假如 Agent 找到了调用位置，却没能确认参数来源，报告仍可展示已经找到的证据。由于必答项尚未完成，本次运行会标为 `PARTIAL`。

## 快速开始

准备 **Python 3.13**、**Git 2.x**、**Node.js 24** 和 **pnpm 10**。仅使用命令行时只需 Python 和 Git。真实调研需要支持 Responses API 的模型服务。

```bash
git clone https://github.com/hcbt2/repo-research-agent.git
cd repo-research-agent
pnpm --dir web install --frozen-lockfile
```

选择下方一组命令。按提示输入密钥，密钥不会写入命令历史。仅使用命令行时，可跳过上面的 pnpm 命令和下面的工作台启动命令。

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

打开 [本地工作台](http://127.0.0.1:8000)。首次启动时，如果缺少 `web/dist`，程序会自动构建前端。选择「指定仓库横评」，填写上面的仓库和问题，依次确认调研范围与计划。按 `Ctrl+C` 停止服务。

> [!IMPORTANT]
> 后端直接读取 Git 快照，无需检出或执行目标仓库的代码。运行轨迹保存在本地 SQLite，提示词和选取的源码片段会发送给模型服务商。请确认你有权分享这些代码。真实模型调用可能产生费用。

### 用命令行运行完整示例

在已激活虚拟环境的终端中，从项目根目录执行以下命令。命令行会**自动批准调研范围和计划**。

```bash
python -m repo_research run examples/dispatch.json
```

接入自动化脚本时，请检查退出码。返回 `0` 表示完整交付（`DONE`），`3` 表示部分交付（`PARTIAL`），`1` 表示失败（`FAILED`）。调研结束后还可以只读追问，追问单独计量，原报告保持不变。

```bash
python -m repo_research followup RUN_ID "回调参数是在哪里组装的？"
```

将 `RUN_ID` 替换为已生成最终报告的运行 ID。

### 模型配置与资源限制

启动前在当前终端设置环境变量。可参考 [`.env.example`](.env.example)，仅复制该文件不会自动设置环境变量。

| 环境变量 | 用途 | 默认值 |
| --- | --- | --- |
| `API_KEY` | 模型服务密钥 | 调用真实模型时必填 |
| `BASE_URL` | Responses API 基础地址 | `https://api.deepseek.com/v1` |
| `MODEL` | 模型名称 | `deepseek-flash` |
| `GITHUB_TOKEN` | 提高「想法发现」模式下的 GitHub API 请求额度 | 可选 |

每次调研的默认上限为 **0.25 美元、40 万 Token**，最多 **4 个并发工作任务、每秒 10 次模型请求**。全局费用上限修改后仅对新任务生效。预算策略会为收尾调用预留额度，工作台可按阶段和仓库快照查看费用。

## 技术架构

```mermaid
flowchart LR
    A[确认调研范围] --> B[固定 Git 快照]
    B --> C[审核任务计划]
    C --> D[并行读取各仓库]
    D --> E[核验引用与结论]
    E --> F[对比结论与缺口]
    F --> G[只读追问]
```

| 设计 | 实现方式 |
| --- | --- |
| [固定源码版本](src/repo_research/snapshot_store.py) | 使用 Git 裸仓库保存快照。即使分支后来发生变化，引用也能定位到调研时的提交。 |
| [逐项判断完成度](src/repo_research/planning.py) | 每个任务对应一个问题和一个快照，并记录依赖关系与验收条件。深度调研可以针对缺失的答案补查一轮。 |
| [控制上下文与并发](src/repo_research/context_governance.py) | 大段工具输出可保存在提示词之外，按页取回。[调度器](src/repo_research/scheduler.py) 用信号量限制并发任务数，另行控制相邻请求的发送间隔。 |
| [核验引用与结论](src/repo_research/verification.py) | 服务端重新读取引用范围的原始字节。静态解析器核对明确写出的 Python 版本要求、构建后端和直接依赖，其他结论交给模型单独复核。 |
| [跨版本复查](src/repo_research/cross_commit.py) | 根据文件、依赖和配置的变化确定复查重点。即使局部结论对应的源码没有变化，也要匹配先前的核验记录才能复用。 |
| [回看运行轨迹](src/repo_research/tracing.py) | FastAPI 通过 SSE 推送实时事件，React 工作台分页读取历史记录，刷新页面后仍可回看之前的步骤。 |

<details>
<summary>HTTP 接口与缓存诊断</summary>

通过 `POST /sessions/{session_id}/runs` 提交相同的 JSON。通过 `GET /runs/{run_id}/events?after=0&limit=250` 分页读取事件。

如需测量前缀缓存，先在一个终端中启动计量代理，再在另一个已配置环境的终端中运行探测命令。探测会调用真实模型并可能产生费用。

```bash
python -m repo_research meter-serve --port 8001
```

```bash
python -m repo_research cache-check --proxy-url http://127.0.0.1:8001
```

</details>

## 效果评测

[配对实验](evals/holdout/V3-LIVE.md) 的首轮测试让各版本分别回答相同的 20 道回归题。事实覆盖率统计有证据支持的必答事实，完整交付率统计所有必答任务均已完成的题目。

| 实验版本 | 事实覆盖 | 完整交付 | 请求次数 | 总费用（美元） |
| --- | ---: | ---: | ---: | ---: |
| [基线](https://github.com/hcbt2/repo-research-agent/commit/a1a7a3e) | 26/62 (41.9%) | 1/20 | 448 | $0.402340 |
| [v3](https://github.com/hcbt2/repo-research-agent/commit/d12a395) | 37/62 (59.7%) | 1/20 | 340 | $0.260734 |

**事实覆盖率提高了，完整交付仍为 1/20。** 新增覆盖的 11 个事实中，10 个来自两道涉及 17 个仓库的压力题。其余 18 道题的覆盖从 5/28 升至 6/28。面对另外 5 道新题，两个版本都只交付了部分报告。费用下降的同时，报告给出的结论也更少。匿名模型评分仍待人工复核。

完整实验覆盖四个版本，含重复实验共运行 142 次。可查阅[实验方案](evals/holdout/V3.md)、[版本清单](evals/holdout/v3-experiment.json)和[逐次运行数据](evals/holdout/v3-runs.csv)。[v2 历史实验](evals/holdout/RESULTS.md)和[外部工具对照](evals/external/README.md)使用了不同的引用评分标准。

## 开发与测试

完成上方依赖安装后，在项目根目录执行以下命令，复现 [CI 的离线检查](.github/workflows/ci.yml)。浏览器测试需要本机安装 Chrome。测试无需模型密钥。

```bash
npm ci --prefix evals/external --ignore-scripts --no-audit --no-fund
python -m pytest -p no:cacheprovider -q
pnpm --dir web run build
pnpm --dir web run test:e2e
```

开发时，在两个终端分别运行 `python -m repo_research serve` 和 `pnpm --dir web run dev`，然后打开[开发页面](http://127.0.0.1:5173)。外部评测的封闭运行脚本依赖 Windows ACL 和 DPAPI。

## 开源协议

[MIT](LICENSE)
