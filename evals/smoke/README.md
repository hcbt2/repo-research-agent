# 固定提交冒烟与评测命令

三个案例分别检查 Click 回调分派、Packaging 版本校验和 Requests 配置合并。案例绑定发行标签解引用后的完整提交。每个 `*.seed.json` 保存已对照上游源码挑选的代码锚点；校准命令在裸仓中要求锚点匹配唯一，才生成实际的 1-based 闭区间。这些公开案例用于冒烟，不计入 20 题留出集。 [Click 源码](https://github.com/pallets/click/blob/874ca2bc1c30d93a4ac6e36a15ed685eafe89097/src/click/core.py) · [Packaging 源码](https://github.com/pypa/packaging/blob/d8e3b31b734926ebbcaff654279f6855a73e052f/src/packaging/version.py) · [Requests 源码](https://github.com/psf/requests/blob/0e322af87745eff34caffe4df68456ebc20d9068/src/requests/sessions.py)

## 校准与在线运行

以下命令从项目根目录运行。将 `click-context` 替换为 `packaging-version` 或 `requests-settings` 可运行另两个固定提交。

```powershell
$env:PYTHONPATH = 'src'
$case = 'evals/smoke/click-context.case.json'
$seed = 'evals/smoke/click-context.seed.json'
$gold = '.data/click-context.gold.json'
.\.venv\Scripts\python.exe -m repo_research eval calibrate-gold $case $seed | Set-Content -Encoding Ascii $gold
.\.venv\Scripts\python.exe -m repo_research eval validate-gold $case $gold
.\scripts\Invoke-Eval.ps1 -Case $case -Gold $gold
```

首次由本机 Windows 用户运行 `.\scripts\Invoke-Eval.ps1 -Configure` 录入密钥。密钥使用 Windows DPAPI 加密保存于已忽略的 `.data/eval-secrets`，评测子进程只接收进程级 `API_KEY`。更换密钥时追加 `-Replace`。设置 `BASE_URL` 或 `MODEL` 前先核对签发方、模型与锁定的 PriceBook。

`.\scripts\Invoke-Eval.ps1 -Probe` 最多发出三次小请求，单独检查无工具请求、流式工具调用配对和无状态续接。完整评测的 `protocol_gate` 还检查真实的 Checkpoint 回放或上游压缩产物回放。协议结论和计量记录独立于研究得分。

## 在线核验记录

`live-verification.json` 保存三仓实测引用的原始字节 SHA-256、终态以及逐次请求用量。三个定向冒烟均以 `DONE` 封板，分别通过一条金标引用。真实 Checkpoint 专项确认了四项协议路径，报告终态为 `PARTIAL`。专项用于验证重置和回放。

## 离线判分与配对报告

- `eval score <gold.json> <artifact.json>` 给出引用有效率、支持率、关键结论覆盖率、陈旧主张误放行率和复核覆盖率的整数计数。
- 无结构标签的陈述进入 `blind_review`。复核人按 `{"case_id":"case-name","labels":[{"claim_id":"...","checkpoint":"..."}]}` 提交标签，`eval review <gold.json> <artifact.json> <judgments.json>` 生成可重判的产物。如果陈述否定了金标检查点的原命题，可在标签中填入相对于该命题的 `status`，例如 `CONTRADICTED`。
- `eval order --seed 42 <case1.json> <case2.json>` 输出组内可复现顺序。各次运行的 `-Variant` 可设为 `raw_capped`、`offload_only` 或 `offload_reset`。
- `.\scripts\Invoke-Eval.ps1 -Job <新任务名> -Cases <case1.json>,<case2.json> -GoldDir <金标目录> -Seed 42` 先核验全部固定快照和金标，再按随机顺序逐组执行，并在 `.data/eval-artifacts/<任务名>` 保存产物与汇总报告。
- 跨版本专项两组使用同一已封板基准 Run。分别运行 `-Variant incremental -BaselineRunId <id>` 和 `-Variant full_research -BaselineRunId <id>`。
- `eval report <gold-directory> <artifact1.json> <artifact2.json> ...` 读入配齐的同条件产物，也接受 `eval run` 的完整输出。每个金标应命名为 `<case_id>.json`。计量不完整时保留已记录微元，完整总额留空。

## Windows 评测目录

`eval export <snapshot-manifest.json> <workspace>` 接收 `{"snapshots":[{"repository":"owner/project","commit":"40 位哈希"}]}`，在项目数据目录导出可读的普通 Git blob，附带排除统计、只读 ACL 与树哈希。运行后使用 `eval audit <workspace>` 检查目录树，用 `eval release <workspace>` 解锁清理。现有 ACL 约束普通源码读写，外部进程身份、全局配置读取权限与出站访问仍须由独立隔离执行环境验证。
