# Repo Research Agent

面向工程技术选型与架构对标的开源代码库深度调研领域：在明确预算内基于不可变源码版本采集证据、核验事实并交付可追溯的跨仓对比结论。

## Language

### 会话与运行生命周期

**Session**:
围绕同一调研诉求展开的连续多轮交互上下文，按时间顺序承载一次或多次 **Run** 以及针对已封板结果的 **FollowUp**。
_Avoid_: Thread, Conversation, Workspace, 对话线程

**Run**:
**Session** 内针对一份锁定 **ResearchSpec**、**ResearchPlan** 与一组目标 **Snapshot** 的单次不可变执行生命周期，抵达终态后永久封板。
_Avoid_: Job, Task, Execution, Session, 调研任务

**FollowUp**:
挂载在已封板 **Run** 上的同版本追问轮次，仅基于该 **Run** 已固化的 **Snapshot**、**Evidence**、**Claim** 与 **Verdict** 解答问题而不开启新取证。
_Avoid_: ReRun, Continuation, 续跑

**PriceBook**:
单次 **Run** 启动时锁定的计费单价基准（区分缓存命中输入、未命中输入与输出），确保预算核算与横向评测不受外部时段调价干扰。
_Avoid_: LivePricing, BillingRate, 实时计价

### 规格、快照与评估基准

**ResearchSpec**:
经首轮澄清确认锁定的调研目标、硬约束条件与关注焦点，作为单次 **Run** 筛选候选仓与评判优劣的最高准则。
_Avoid_: Prompt, Query, RequirementDoc, 原始提问

**Rubric**:
由 **ResearchSpec** 拆解出的结构化评估维度集合（区分一票否决硬约束与横向对比项），用于对齐各候选 **Snapshot** 的取证范围与核验口径。
_Avoid_: Checklist, Criteria, Template, 打分表

**ResearchPlan**:
进入源码深研前经确认锁定的执行蓝图，明确本轮纳入的 **Snapshot** 清单、各仓分配的取证深度（**Skim** 或 **Deep**）、**Rubric** 与预算上限。
_Avoid_: Schedule, TaskList, ExecutionGraph, 任务排期

**Snapshot**:
某一代码仓库在特定不可变版本点（历史提交或本地目录受控凝固点）的只读源码全貌，独立于 **Run** 存在并可跨 **Run** 共享。
_Avoid_: RepoCopy, Checkout, WorkingTree, 代码工作区

**AnchorSnapshot**:
在自身项目对标模式下代表用户现有代码库的基准 **Snapshot**，用于前置提取架构画像并作为差距分析的固定参照系，不参与候选淘汰排名。
_Avoid_: TargetRepo, UserRepo, CandidateSnapshot, 待选仓

### 取证、主张与裁决

**Skim**:
对候选 **Snapshot** 仅基于目录骨架、说明文档与依赖清单开展的零工具循环速览画像，用于低成本初筛与信息缺口识别。
_Avoid_: QuickScan, Preview, 浅扫

**Deep**:
对入选 **Snapshot** 深入源码调用链开展的多轮隔离取证调查，用于采集深层 **Evidence** 并产出高置信度 **Claim**。
_Avoid_: FullCloneScan, ExhaustiveRead, 全量精读

**Evidence**:
单次 **Run** 在指定 **Snapshot** 中取证得到的、具备精确文件路径与行字节边界的原始源码出处。
_Avoid_: Quote, Snippet, Reference, 代码摘录

**Claim**:
单次 **Run** 基于一条或多条 **Evidence**，对单个 **Snapshot** 在 **Rubric** 某一维度上作出的源码事实判断。
_Avoid_: Fact, ComparativeClaim, Assertion, 跨仓结论

**Checkpoint**:
单仓 **Deep** 取证在安全点固化的阶段性认知档案，记录当前已获 **Evidence**、已登记 **Claim**、事实摘要与未解问题，供上下文重置或中断恢复后接续探索。
_Avoid_: SaveState, ThreadDump, HistorySummary, 聊天摘要

**Verdict**:
单次 **Run** 综合多个 **Snapshot** 已核验的 **Claim** 与 **Evidence** 后，针对横向优劣、差距分析与联合硬约束给出的跨仓选型裁决。
_Avoid_: ComparativeClaim, GlobalClaim, Summary, 综合主张
