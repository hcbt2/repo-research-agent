# 固定提交留出评测

20 题分为 6 道多仓对照、5 道跨文件取证、5 道语义与权限对抗、4 道跨版本复核。两道压力题各绑定 17 个仓库。`manifest.json` 记录发行标签和完整提交，`gold/` 保存结构化真值与行区间，`evidence-audit.json` 保存按 Git 原始字节计算的摘要。在线评测的模型请求只接收案例输入。离线判分使用对应的金标。

四道跨版本题分别覆盖 Click 的 Python 版本下限、Flask 的 Werkzeug 依赖下限、Requests 模块路径变更，以及 Flask 移除旧环境变量入口后 `__main__.py` 保持相同 Git blob 的情形。旧版本输入保存在 `baselines/`。

## 在线执行

先按冒烟文档配置凭据并核验上游协议和缓存。以下命令从项目根目录运行。批次先校验固定快照和金标，在新建的 `.data/eval-artifacts/<任务名>` 中保存固定种子顺序、逐次计量与汇总。

```powershell
.\scripts\Invoke-Eval.ps1 -CacheCheck
$cases = @(Get-ChildItem evals/holdout/cases -Filter *.json | Sort-Object Name | ForEach-Object FullName)
.\scripts\Invoke-Eval.ps1 -Job holdout-v1-seed42 -Cases $cases -GoldDir evals/holdout/gold -Seed 42
.\scripts\Invoke-Eval.ps1 -CrossVersionJob cross-calibrated-42 -Corpus evals/holdout `
    -Plan evals/holdout/cross-version-guide.json -CalibratedPrior -Seed 42
```

跨版本实验在任务目录内保存独立的运行数据库。旧提交先生成可引用的封板报告。后续两次共用其 Run ID，并按相同的预算、时间上限、模型、推理档位和 PriceBook 执行。如果旧报告没有带引用的已支持主张，该题记录为排除项。旧版本计量单独列出。

`cache-verification.json` 保存付费消融前的受控缓存实测。原样追加命中 97.0%，改写前缀后命中 0%，重置后的首轮重热命中 91.8%。跨版本方案给两组相同的源码定位提示。`-CalibratedPrior` 将旧版固定断言交给生产取证流程回读并封板，随后使用真实模型执行两个新版变体。省略此开关时，旧版断言也由真实模型生成，只有旧报告输出通过相应源码引用检查才进入下一轮。

## 从已有产物重算

```powershell
$env:PYTHONPATH = 'src'
.\.venv\Scripts\python.exe scripts/report_holdout.py evals/holdout/gold `
    --ablation .data/eval-artifacts/holdout-v1-seed42 `
    --cross-version .data/eval-artifacts/cross-calibrated-42
```

`eval report` 要求每个已提交的案例组配齐该组变体且锁定条件一致。`score.blind_review` 保留需要盲评映射的表述，可以用 `eval review` 合并复核标签后重算。将复核输出按原产物文件名保存，并在重算命令中添加 `--reviewed <目录>`。报告中的指标保留整数分子和分母。零分母表示当前产物没有该指标的观察值。

## 外部基线准入与横向对照

本项目外部基线仅对比固定版本的 `dsh 0.2.2-rc.5`（同模型 `deepseek-flash`、`effort=none`、同 PriceBook、70,000 微元请求预算准入上限）。采用项目内普通 Windows 用户受控隔离模式（独立 `DSH_HOME`、只读权限模式、运行前后 17 仓快照全目录树 SHA-256 零变更校验、Job Object 进程树回收，并如实披露未启用 AppContainer 与 WFP 进程级网络隔离）。

四项协议准入与 17 仓 `pressure-build-entry` 横向对照均已完成，复现命令与配置说明见 [外部基线说明](../external/README.md)，实测汇总见 [留出评测实测报告](./RESULTS.md)。
