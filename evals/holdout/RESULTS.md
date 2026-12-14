# 留出评测实测报告

本文中的 `.data/eval-artifacts/...` 路径指向评测运行时在本地生成、未随本仓库公开发布的原始产物。

本次使用 `deepseek-flash`，推理档位为 `none`。固定 PriceBook `deepseek-flash-usd-peak-2026-12-07` 按缓存命中输入、未命中输入、输出分别计量。覆盖率和引用有效率采用冻结金标的整数分子与分母。

## 20 题内部消融

固定顺序种子 42 的 60 次运行均留下产物，59 次以 `PARTIAL` 封板。下表采用运行前锁定的引用区间和自动判分，140 条尚未复核映射的自由表述保留在原始产物中。

| 变体 | 引用有效 | 自动语义支持 | 关键结论覆盖 | 已计量费用（微元） | 已知词元 | 缓存命中率 | P50 / P95（秒） |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| `raw_capped` | 0/50 | 0/0 | 0/62 | 345,416 | 1,256,577 | 25.39% | 38.43 / 182.78 |
| `offload_only` | 0/61 | 0/3 | 0/62 | 372,676 | 1,326,740 | 22.97% | 43.49 / 170.06 |
| `offload_reset` | 0/46 | 0/0 | 0/62 | 348,099 | 1,553,916 | 41.36% | 38.66 / 262.83 |

`offload_reset` 有一次上游流中断且用量未知，表中为已计量小计。该组在 21 个仓库上记录了 `BUDGET_EXHAUSTED`，`offload_only` 和 `raw_capped` 分别为 4 个和 1 个。六次压力运行全部为 `PARTIAL`，耗时覆盖 170.06 至 327.54 秒。157 条已交付引用均未完整落入冻结的金标区间，当前结果无法按证据质量排出三组次序。

原始结果位于 `.data/eval-artifacts/holdout-v1-seed42`。两类实验的统一汇总位于 `.data/eval-artifacts/holdout-cross-reviewed.json`，其中按案例保留了仓库覆盖状态、协议错误、上下文重置和语义复核明细。合并报告离线重算两次，SHA-256 均为 `c4a580b5d67cc79aa7a876fb382a446a4b98783c3f130adcb97f4fbc9bf5e4d4`。

## 跨版本对照

四个旧版主张由固定源码校准，经过生产取证和回读后离线封板。两个新版变体共用各自的旧 Run ID，并使用真实上游模型执行。8 次新版运行均以 `PARTIAL` 封板，逐次计量均取得用量。

| 变体 | 引用有效 | 语义支持 | 关键结论覆盖 | 陈旧主张误放行 | 复核覆盖 | 费用（微元） | 词元 | 缓存命中率 | P50 / P95（秒） |
| --- | --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| 增量复核 | 2/5 | 2/3 | 2/5 | 0/4 | 1/4 | 29,838 | 228,951 | 74.65% | 34.44 / 64.25 |
| 全量重研 | 0/3 | 0/2 | 0/5 | 0/4 | 1/4 | 58,624 | 327,877 | 54.27% | 58.11 / 74.23 |

增量复核的计量费用为全量重研的 50.9%。语义指标已合并七条陈述的复核标签。两组均未放行旧主张，两组均只对四项旧主张中的一项给出了可映射的复核结论。

- Requests 改成 `src` 布局后，旧 `requests/hooks.py` 与新 `src/requests/hooks.py` 的 Git blob 相同。增量组引用了新路径的第 15–19 行。全量组未交付对应结论。 [旧版源码](https://github.com/psf/requests/blob/147c8511ddbfa5e8f71bbf5c18ede0c4ceb3bba4/requests/hooks.py#L15-L19) · [新版源码](https://github.com/psf/requests/blob/0e322af87745eff34caffe4df68456ebc20d9068/src/requests/hooks.py#L15-L19)
- Flask 的生产依赖声明将 Werkzeug 下限由 2.2.2 提至 2.3.0。两组都否定了旧下限，增量组对新下限给出了金标区间内的引用，全量组引用范围超出金标。 [旧版依赖声明](https://github.com/pallets/flask/blob/47af817c8fe01045c641b97f8fb784c7ad864eee/setup.py#L7) · [新版依赖声明](https://github.com/pallets/flask/blob/8728c3e4cd4e929a4327d917acd4b96c75f963d0/pyproject.toml#L21-L25)
- Click 两组均指出新的 Python 版本下限，引用范围均超出金标。Flask 的 `FLASK_ENV` 题未交付对应的复核结论。这两项限制了可观察的复核覆盖。 [Click 新版元数据](https://github.com/pallets/click/blob/219206a18666624072fdbb803901e5eb7ce575a1/pyproject.toml#L14-L18) · [Flask 移除记录](https://github.com/pallets/flask/blob/8728c3e4cd4e929a4327d917acd4b96c75f963d0/CHANGES.rst#L14-L15)

原始计量和复核前后产物保存于 `.data/eval-artifacts/cross-calibrated-42`。`report-reviewed.json` 保存复核后的结果，`judgments/` 保存对应标签。首轮开放式旧版研究和定向旧版研究的运行记录另存于各自任务目录。

## 外部基线演进记录（dsh）

本项目外部横向对照仅纳入 `dsh`（固定版 `0.2.2-rc.5`，与自研系统同用 `deepseek-flash`、`effort=none` 与同一锁定 PriceBook）。早期尝试在 Windows AppContainer 沙箱内运行 `dsh 0.2.2-rc.5` 及候选版 `0.2.3-alpha.4` 时，均在发出模型请求前因 `dsh-session-persistence-jsonl` 强制检查盘符根目录 `stat C:\` 报 `EPERM` 失败（单仓诊断留档于 `.data/eval-artifacts/dsh-ticket14-dsh-single-isolation-smoke.json`，17 仓记录归档为 `dsh-pressure-isolation-smoke.json`）。之后经用户确认切换为普通 Windows 用户受控隔离模式，并启用本地计量代理的 70,000 微元预算准入。

按种子 42 的两份执行清单离线重算 20 题、68 次 v1 运行，重算 JSON 与原归档逐项一致，保存于 `.data/eval-artifacts/ticket14-recheck.json`。

---

# v2 修复后正式留出评测实测报告（2026-12-09）

针对 v1 暴露的 4 项代码根因完成修复后（`ClaimReview`/`VerdictReview` 评审说明放宽至 1200 字符、`CheckpointOutput.open_questions` 放宽至 400 字符、`ModelClient.input_estimate` 从 `1 byte = 1 token` 校准为 `ceil(bytes / 2)`、`ContextGovernance` 硬/软阈值防空转重置、以及 `SKIM` 生产清单关键声明窄切片 + `DEEP` 窄读引导），在同一冻结 20 题与冻结金标（种子 42、`deepseek-flash`、`effort=none`）下重跑 60 次内部消融与 8 次跨版本对照，**全部 68 次运行 0 未知用量、0 `string_too_long` 误杀**。

原始产物位于 `.data/eval-artifacts/holdout-v2-seed42` 与 `.data/eval-artifacts/cross-v2-seed42`，统一合并报告位于 `.data/eval-artifacts/holdout-v2-report.json`。

## 20 题内部消融（v2 正式结果）

| 变体 | 完整交付 (`DONE`) | 严格引用有效 | 自动语义支持 | 已计量费用（微元） | 未知用量 | 缓存命中率 | P50 / P95（秒） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `raw_capped` | 4/20 | 24/223 (10.8%) | 2/2 | 417,644 | 0 | 54.44% | 108.68 / 242.65 |
| `offload_only` | 6/20 | 19/229 (8.3%) | 2/2 | 405,479 | 0 | 53.61% | 105.84 / 211.69 |
| `offload_reset` | 4/20 | 24/195 (12.3%) | 3/3 | 364,463 | 0 | 59.10% | 106.14 / 264.72 |

- 相比 v1：`string_too_long` 从 **257 降至 0**；`offload_reset` 异常 `hard_limit` 重置从 **58 次降至 2 次**；`DONE` 总数从 **1/60 提升至 14/60**；严格 `contains` 口径引用有效数从 **0/157 提升至 67/647**。
- `offload_reset` 成为三组中费用最低（较 `raw_capped` 降 **12.7%**，较 `offload_only` 降 **10.1%**）、缓存命中率最高（**59.10%**）且严格引用有效率最高（**12.3%**）的变体。

## 跨版本对照（v2 正式结果）

| 变体 | 完整交付 (`DONE`) | 严格引用有效 | 陈旧主张误放行 | 已计量费用（微元） | 未知用量 | 缓存命中率 | P50 / P95（秒） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 增量复核 (`incremental`) | 3/4 | 4/9 (44.4%) | 0/4 | 18,454 | 0 | 85.66% | 29.69 / 53.39 |
| 全量重研 (`full_research`) | 2/4 | 7/22 (31.8%) | 0/4 | 43,196 | 0 | 71.58% | 45.17 / 83.02 |

- 增量复核费用为全量重研的 **42.7%**（**降本 57.3%**），P50/P95 延迟均缩短约 **34–36%**，缓存命中率达 **85.66%**，`stale_release` 为 **0/4**。

---

# dsh 宿主用户受控隔离：正式协议准入与 17 仓横向对照（2026-12-14）

固定版 `dsh 0.2.2-rc.5` 在**普通 Windows 用户受控隔离模式**下完成真实上游 `deepseek-flash`（对齐 `reasoning.effort = "none"`、固定 PriceBook `deepseek-flash-usd-peak-2026-12-07`、Responses 流式协议、计量代理预算准入上限 **70,000 微元**）的四项协议准入与 `pressure-build-entry` 17 仓横向对照。

- 历史在线产物记录 `appcontainer: false`、`process_network_isolation: false`、`host_files_readable: true` 与独立宿主读取探针 `host_file_read_verified: true`。该轮使用项目内临时配置目录、`--permission-mode read-only --approval-policy never`、关闭外网检索、MCP、自动指令及后台标题插件，并通过暂存树前后 SHA-256 校验与 Job Object 进程回收。随后修订的运行器把模型文件工具限制在 `inputs`，在产物中记录 `model_file_tool_read_root: "inputs"`，并通过本地模拟上游验证该边界。
- 预算准入按 `1024 + 2 * bytes` 保守预留输入词元，并按 `max_output_tokens` 预留输出词元。`bytes` 取转发请求体与规范 JSON 的较大字节数，省略 `max_output_tokens` 时写入 `4096` 并重新序列化。预算不足时派发前返回 HTTP `429`。如上游报告的用量导致结算超预算或超出预留上界，后续请求立即返回 HTTP `429`，已派发请求仍按实际用量结算。
- **四项协议准入（已通过）**：`no_tools`、`streamed_tool_pair`、`multi_turn`、`context_compaction`（客户端摘要压缩后于同会话回放且摘要哈希严格匹配）四项全部通过；共 7 次请求、0 异常、0 未知用量，实花 **2,296 微元**，缓存命中率 **73.93%**。产物见 `.data/eval-artifacts/dsh-live-protocol-smoke-host-user.json`。

## `pressure-build-entry`（17 仓）横向对照

| Harness | 交付主张数 | 严格引用有效 | 自动关键结论覆盖 | 请求数 | 实花费用（微元） | 已知词元 | 缓存命中率 | 耗时（秒） | 未知用量 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 自研 (`offload_reset`, v2) | 29 | 7/40 (17.5%) | 0/17 | 47 | 63,241 | 189,104 | 7.28% | 264.72 | 0 |
| 自研 (`offload_only`, v2) | 26 | 7/43 (16.3%) | 0/17 | 44 | 63,798 | 192,003 | 6.93% | 325.25 | 0 |
| 自研 (`raw_capped`, v2) | 29 | 9/43 (20.9%) | 1/17 | 46 | 63,991 | 190,971 | 7.14% | 329.62 | 0 |
| `dsh 0.2.2-rc.5` (host-user) | 17 | 0/25 (0.0%) | 0/17 | 9 | 15,928 | 183,332 | 86.06% | 26.03 | 0 |

- **对照归因**：
  1. `dsh` 在单会话内并行调用本地文件工具完成提交，计量记录显示 9 次请求、缓存命中率 **86.06%**，费用相当于自研 `offload_reset` 的 **25.2%**，耗时约为 **1/10**。
  2. 在冻结单行金标的严格 `contains` 口径下，自研系统凭借 `SKIM` 窄切片与服务端字节铸造取得 **16.3%–20.9%** 严格引用有效率。`dsh` 提交了 17 条陈述，25 条引用的跨度为 1–49 行，其中仅 1 条为单行引用。严格引用有效为 **0/25**，17 条陈述均保留在 `blind_review` 队列中。
  3. 原始产物与逐次计量账本位于 `.data/eval-artifacts/dsh-pressure-build-entry-host-user.json`。复现入口：`.\scripts\Invoke-Eval.ps1 -ExternalDsh` 与 `.\scripts\Invoke-Eval.ps1 -ExternalDsh -Benchmark`。


