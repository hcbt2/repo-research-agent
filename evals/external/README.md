# 外部基线评测说明（dsh）

本项目外部横向对照仅对比固定版本的 `@deepseek-ai/dsh` `0.2.2-rc.5`（与自研系统统一使用 `deepseek-flash`、`reasoning.effort = "none"` 与同一锁定 PriceBook `deepseek-flash-usd-peak-2026-12-07`）。安装需要 Node.js 24.9.0 或以上。以下命令从项目根目录执行，缓存留在项目内，安装脚本保持关闭。

```powershell
$npmCache = Join-Path $PWD '.data/eval-npm-cache'
npm.cmd --prefix evals/external --cache $npmCache `
    --registry https://registry.npmjs.org/ ci --ignore-scripts --no-audit --no-fund
```

## 计量代理与预算准入

计量代理的外部模式使用独立的客户端令牌与账本令牌，持有真实上游密钥，锁定案例、基线标识、模型、PriceBook、请求次数与 **70,000 微元预算准入上限（`max_budget_micro`）**。

- 转发前按 `1024 + 2 * bytes` 保守估计输入词元，其中 `bytes` 取转发请求体与规范 JSON 序列化的字节数较大者。输入按较高的命中或未命中单价计费，输出按 `max_output_tokens` 与输出单价计费。在途和用量未知的请求继续占用预留额度，预算不足时返回 HTTP `429`。
- 预算模式仅接受自包含的文本 Responses 请求。代理拒绝托管工具、未批准的 API 路径、查询参数与不透明或加密的 `reasoning` 项。省略 `max_output_tokens` 时，代理写入 `4096` 并重新序列化请求，其他允许的请求体和响应流按原字节转发。
- 代理按上游报告的用量据实结算。一旦结算超预算，或实际用量超出输入、输出或费用预留，后续请求立即返回 HTTP `429`。已派发请求的输入用量由上游决定，实际费用可能超过准入预算。

## Windows 受控隔离口径（普通用户模式）

实测表明，`dsh 0.2.2-rc.5`（及候选版 `0.2.3-alpha.4`）在 Windows AppContainer 沙箱内会因会话持久化强行执行 `stat C:\` 而报 `EPERM` 退出。因此正式外部评测采用**普通 Windows 用户受控隔离模式**并在报告中如实披露边界差异：

- **强制保留的公平与安全约束**：
  1. 独立项目内临时目录（`DSH_HOME`、`DSH_AGENTS_HOME`、`USERPROFILE`、`HOME` 均指向 `.data/eval-homes/`，严禁触碰宿主机全局配置）；
  2. 启用 `--permission-mode read-only --approval-policy never`，关闭外网检索、MCP、仓内自动指令（`agent-instructions`）与后台标题生成插件（`session-title-llm`）。模型可调用的 `read`、`glob`、`grep` 由评测插件在执行前校验路径，仅可读取暂存 `inputs`，产物记录 `model_file_tool_read_root: "inputs"`。
  3. 模型出口唯一指向本地透明计量代理（Responses 流式协议、`reasoningEffort: 'off'` 映射为 `reasoning.effort = "none"`），执行 70,000 微元预算准入与结算熔断。
  4. 17 仓源码快照运行前后校验全目录树 SHA-256 零篡改，Job Object 保证退出时完整回收进程树。
- 宿主进程以普通 Windows 用户运行，产物披露 `appcontainer: false`、`process_network_isolation: false` 和 `host_files_readable: true`。独立于模型工具的宿主权限探针实际读取暂存目录外的标记文件，成功时记录 `host_file_read_verified: true`。

## 复现命令（四项协议准入与 17 仓横向对照）

确保 `.data/eval-secrets/API_KEY.dpapi` 已通过 `.\scripts\Invoke-Eval.ps1 -Configure` 配置。首次运行前，从项目根目录导出 `pressure-build-entry` 的 17 个固定提交到 `holdout-pressure-v1`，并核验快照：

```powershell
$env:PYTHONPATH = 'src'
$manifest = Get-Content evals/holdout/manifest.json -Raw -Encoding UTF8 | ConvertFrom-Json
$case = $manifest.cases | Where-Object { $_.id -eq 'pressure-build-entry' }
$snapshots = @($case.snapshots | Select-Object repository, commit)
New-Item -ItemType Directory -Path .data -Force | Out-Null
@{ snapshots = $snapshots } | ConvertTo-Json -Depth 4 |
    Set-Content -Path .data/holdout-pressure-v1-snapshots.json -Encoding Ascii
.\.venv\Scripts\python.exe -m repo_research eval export .data/holdout-pressure-v1-snapshots.json holdout-pressure-v1
.\.venv\Scripts\python.exe -m repo_research eval audit holdout-pressure-v1
```

快照核验通过后，依次运行：

```powershell
# 1. 执行 dsh 四项真实协议准入（无工具、流式工具配对、多轮续接、上下文压缩回放）
.\scripts\Invoke-Eval.ps1 -ExternalDsh

# 2. 在协议准入通过后，执行 17 仓 pressure-build-entry 横向对照并确定性判分
.\scripts\Invoke-Eval.ps1 -ExternalDsh -Benchmark
```

每次执行保存独立的 `*-attempt-<id>.json`。协议门通过或基准评测成功判分且完成隔离核验后，原子更新 `.data/eval-artifacts/dsh-live-protocol-smoke-host-user.json` 或 `.data/eval-artifacts/dsh-pressure-build-entry-host-user.json`。汇总结果见 [留出评测实测报告](../holdout/RESULTS.md)。
