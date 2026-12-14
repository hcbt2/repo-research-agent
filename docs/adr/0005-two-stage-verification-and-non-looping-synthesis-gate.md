# Two-Stage Verification and Non-Looping Synthesis Gate

核验职责按“单仓事实可补证、跨仓裁决不回跳”拆分为前后两关：`VERIFY` 阶段针对单仓 **Claim** 执行全量机械回读验真与高杠杆独立语义复核，未通过项允许向对应单仓 Worker 发起至多 1 次定向补证（`repair_count <= 1`）；`SYNTHESIZE` 阶段仅允许消费已验真池生成跨仓 **Verdict**，并在阶段内紧接执行对比双侧证据机械校验、联合硬约束回查与入围推荐语义终审，不达标的 **Verdict** 直接原地降级为待确认或移出推荐，绝不倒退回 `RESEARCH` 重启多仓循环。这在保留单点缺证修复能力的同时，严格锁死了全局预算与状态机有向收敛。
