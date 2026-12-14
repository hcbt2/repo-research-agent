# Immutable Runs and Run-Scoped Epistemics

**Run** 抵达终态（`DONE / PARTIAL / FAILED`）后永久封板；底层物理 **Snapshot** 按规范化 `(repo_identity, commit_sha)` 跨 **Run** 全局共享，但 **Evidence**、**Claim** 与 **Verdict** 严格归属单次 **Run** 隔离存储。同版本追问建模为只读引用原 **Run** 产物的 **FollowUp**，切换目标版本则在同一 **Session** 下通过 `baseline_run_id` 派生新 **Run**。这避免了多轮追问或重跑污染原预算账本与审计链，同时从根源杜绝内部消融实验串味与不同 **Rubric** 间的结论互染。

## Considered Options

- **复用可变 Run 状态机**：追问或换版本时将原 **Run** 倒退回 `RESEARCH`，实现简单但会破坏已发布报告的出处不可变性、搅乱单次运行预算核算与 SSE 单调事件流。
- **按 Snapshot 全局共享 Evidence 与 Claim**：虽能跨无关任务省去重复读码，但会导致消融实验后跑组直接复用前跑组产物而失真，且旧任务的错误或异构维度判断会污染新任务。
