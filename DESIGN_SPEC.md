# 开源代码库深度调研智能体 Harness — 设计与演进规范（v1–v4）

> **定位**：面向工程技术选型与架构对标的**大规模开源代码库深度调研智能体 Harness**（纯 Python 轻量领域内核）。给定工程想法、用户现有项目快照或候选仓库列表，在明确预算内基于固定 commit 源码交付**可追溯、能处理反证、支持跨版本复核**的结构化对比报告，重点解决大规模多仓场景下的**超长上下文治理与交付成本控制**。

---

## 一、 产品目标与 v1 范围边界

> **领域词表与关键架构决策**：核心概念定义见根目录 [GLOSSARY.md](./GLOSSARY.md)，非显然架构取舍记录见 `docs/adr/0001–0005`。

### 1. 支持的三合一入口
1. **想法发现模式**：用户输入工程需求或初步想法，经多轮澄清收敛为 `ResearchSpec` 后通过 GitHub 官方 REST API 自动发现候选仓库并初筛。
2. **自身项目对标模式**：用户提供自身项目作为基准快照 `AnchorSnapshot`（公开 GitHub 仓、本地 Git 指定 `commit_sha`，或含未提交改动/未初始化 Git 的本地工作区受控打包为内部裸仓只读合成 Commit），在搜索外部候选前先对 `AnchorSnapshot` 执行受限画像抽取，寻找同类开源项目开展方案对标与 Gap 分析（`AnchorSnapshot` 在矩阵中固定作为基准参照列，不参与候选淘汰排序）。
3. **指定仓库横评模式**：用户直接提交一组候选仓库清单（含固定 commit 或分支）与对比维度，跳过外部发现阶段，仅拉取指定仓执行快速 `SKIM` 后直接停靠 `WAIT_PLAN`（Headless CLI 评测统一入口支持由输入载荷自动签批两处确认，零人工阻塞直跑终态）。

### 2. 交互体验与交付形态
* **双入口同内核**：Web 对话工作台（FastAPI + SSE + 极简 React/Vite，本机 `127.0.0.1` 绑定）与 Headless CLI 共用同一核心引擎；重度多仓取证 `Run` 实行同进程单活跃执行（内部通过异步信号量并发调度多个单仓 Worker），避免 SQLite 写锁争用与速率配额互踩。
* **两处轻量人工确认（HITL，支持“卡片表单直改 + 对话迭代生成新版”双通）**：
  1. **规格确认（`WAIT_SPEC`）**：收敛不可变 `ResearchSpec`（目标、硬约束、关注维度）。
  2. **计划确认（`WAIT_PLAN`）**：确认动态候选仓集合、各仓 `SKIM / DEEP` 深度分配、`Rubric` 与总预算；确认后进入全自动并发取证。取证执行期提供**「停止剩余探索并立即出报告」**（安全收束进入 `VERIFY → SYNTHESIZE`，终态记 `PARTIAL`）与**「取消运行」**（立即终止，终态记 `FAILED`）两档控制。
* **会话、终态运行与报告后追问**：顶层 `Session` 承载连续对话流；每次 `Run` 抵达终态（`DONE / PARTIAL / FAILED`）后永久封板。同版本报告后追问建模为只读引用该 `Run` 固化快照与证据链的 `FollowUp`（独立计费，不回退原 `Run` 状态机）；当用户切换目标版本时，在同一 `Session` 下通过 `baseline_run_id` 派生新 `Run`（继承 `ResearchSpec` 跳过 `WAIT_SPEC`，仅保留一次增量 `WAIT_PLAN` 确认）。
* **极简单页工作台布局（支持深浅色自适应与窄屏折叠）**：
  * 左栏：`Session` 对话流 + 两处双通幂等 HITL 确认卡片 + 进度与状态投影。
  * 右栏双 Tab：① **结构化对比矩阵与报告**（先呈现候选矩阵与证据覆盖，再呈现源码支撑的跨仓选型裁决 `Verdict`；点击任意 `[E-xxxx]` 引用弹出只读原文抽屉，按 `blob_oid + line_range` 高亮并支持展开上下各 20 行上下文及复制 `repo@sha`）；② **运行遥测 Trace 面板**（展示预算消耗进度、观测缓存命中率 `ΣH/Σ(H+M)`、总费用、阶段耗时及每次 `attempt / Offload / Reset / usage_known=false` 明细）。

### 3. v1 明确边界与工程基线（保持内核克制）
* **包含**：纯 Python 轻量领域内核（单仓 `src/repo_research/ + tests/ + web/` 布局，显式绑定本机 Python 3.13 `.venv` 与 `pnpm`）、SQLite WAL 单库事务持久化与 `.data/` 本地存储配额 LRU 回收、无 checkout 裸仓只读引擎、进历史前 Offload + 结构化 Reset、跨 commit 保守版本复核、机械验真 + 关键主张语义复核、FastAPI SSE + React 工作台、透明计量代理与消融/横向评测体系。
* **暂不包含（归入第六章 v2–v4 逐代演进）**：按需符号索引、多模型双轴路由、异步解耦队列、受控自进化（RSI）、事件驱动持续追踪、容器级硬沙箱动态验证、MCP Server 与团队多租户共享；v1 交付前严禁提前引入，防止范围膨胀。

---

## 二、 系统架构与四个核心边界

外层确定性工作流管理发现、确认、预算、综合与恢复；仅单仓取证阶段进入受限 LLM 工具循环。系统拆分为四个模块边界，**共用一份 SQLite 数据库，跨对象状态变迁在同一事务内原子提交**，配合带配额管理的本地产物与快照目录。

```mermaid
flowchart TD
    UI["React/Vite 单页工作台 / Headless CLI"] <-->|"REST + 单调 seq SSE"| API["FastAPI 网关 + 幂等审批"]
    API <--> RS["1. RunStore<br/>Session · 终态 Run · 审批 · 微元预算 · 事件流"]

    RS --> Flow["外层工作流<br/>WAIT_SPEC → DISCOVER → WAIT_PLAN → RESEARCH → VERIFY → SYNTHESIZE"]
    Flow --> SS["2. SnapshotStore<br/>全局共享裸仓 · 本地合成快照 · 只读切片/搜索"]
    Flow --> Workers["单仓隔离 Worker 池<br/>独立上下文 · Offload · 安全点 Reset"]

    Workers <--> MC["3. ModelClient<br/>无状态 Responses · attempt 计量 · 配对校验"]
    Workers <--> SS
    Workers --> ES["4. EvidenceStore<br/>运行级隔离 Evidence · Claim · Verdict · Checkpoint"]

    ES --> Ver["VERIFY 阶段<br/>单仓 Claim 机械验真 + 语义复核 + 单次补证"]
    Ver --> Syn["SYNTHESIZE 阶段<br/>受限池综合 + 跨仓 Verdict 硬约束终审门禁"]
    Syn --> UI
```

### 1. `RunStore`：会话、阶段、审批、原子预算与事件日志
```text
Session
  id, mode, created_at

Run
  id, session_id, baseline_run_id
  revision, phase
  spec_version, plan_version, pricing_version
  budget { limit_micro, spent_micro, reserved_micro, token_limit }
  last_event_seq

FollowUp
  id, session_id, run_id
  question, answer, cited_ids, cost_micro

Approval
  id, run_id, kind
  subject_version, subject_hash
  status { PENDING, ACCEPTED, SUPERSEDED }
  decision_id

Worker
  id, run_id, snapshot_id
  status, generation, checkpoint_id

Event
  run_id, seq, type, payload
```
* **主状态机**：`WAIT_SPEC → DISCOVER → WAIT_PLAN → RESEARCH → VERIFY → SYNTHESIZE → DONE / PARTIAL / FAILED`（模式 3 跳过外部检索仅做 `SKIM` 后停靠 `WAIT_PLAN`；跨版本派生 `Run` 继承 `ResearchSpec` 直接从增量发现/`WAIT_PLAN` 起步；抵达终态后永久封板）。
* **整数微元账本与锁定 `PriceBook`**：金额统一以 64 位整数微元（`10^-6` 货币单位）配合绝对 Token 上限存储；`Run` 创建时绑定不可变 `pricing_version` 单价快照，杜绝浮点误差与外部时段调价干扰。
* **幂等审批与防竞态**：提交确认必须携带 `approval_id + subject_version + subject_hash + decision_id`。单事务检查状态为 `PENDING` 且版本匹配后推进阶段、递增 `revision` 并写事件。相同 `decision_id` 重试返回原结果；旧版本或冲突决策直接返回冲突；修改规格或计划必须生成新版本并置旧审批为 `SUPERSEDED`。
* **SSE 断线无隙补发**：SSE `id` 使用每个 run 单调递增的 `seq`（事件与状态同事务提交）。重连携带 `Last-Event-ID`，服务端按 `seq > cursor` 回放并尾部轮询数据库，避免“查历史后再订阅”产生事件空隙；客户端按 `seq` 去重，心跳不占序号。
* **防旧 Worker 覆写与崩溃幂等续跑**：每次领取或恢复任务递增 `generation`，结果提交必须匹配当前 `generation`。进程重启自动扫描非终态 `Run`：先将悬空 `IN_FLIGHT` 模型 `attempt` 即时保守结转预算，完整保留已 `COMPLETED` 的单仓 Worker，对中断 Worker 递增 `generation` 从最近安全点（最新 `Checkpoint` + 其后完整配对协议项）续跑，并写入 `RUN_RESUMED` 事件。

### 2. `SnapshotStore`：不可变源码快照与离线读取
```text
Snapshot
  id, repo_identity, commit_sha, tree_oid
  source_kind { GITHUB, LOCAL_COMMIT, LOCAL_SYNTHETIC }
  status { IMPORTING, READY, FAILED }
  manifest_digest, coverage_policy_version

FileEntry
  path_identity, display_path, mode, blob_oid, byte_size

SearchResult
  id, run_id, snapshot_id, query, path_prefix
  hits, next_cursor, complete, excluded_summary
```
* **物理快照全局去重复用**：`Snapshot` 按规范化 `(repo_identity, commit_sha)` 跨 `Run` 共享底层裸仓与文件清单；本地含未提交改动或非 Git 目录导入时，按 `.gitignore` 与体积配额过滤后在内部裸仓生成只读合成 Commit（`LOCAL_SYNTHETIC`），与远程仓 100% 共用同一读取引擎。
* **无 checkout、无 filter 浅裸仓导入**：使用清理后的环境变量、隔离 Git 配置与参数数组执行，禁用 hooks、submodules 与 checkout，防止任何工作树副作用或搜索期回源：
  ```text
  git init --bare --template= <repo.git>
  git --git-dir=<repo.git> fetch --depth=1 --no-tags --no-recurse-submodules --no-auto-maintenance \
      <trusted-https-url> <full-sha>:refs/snapshots/<full-sha>
  ```
* **本地完整性验收与安全默认配额**：所有读取命令统一加 `--no-lazy-fetch --no-replace-objects`，缺对象直接报错；导入阶段监控耗时（默认 `120s`）、裸仓磁盘（默认 `512 MB`）、对象数量及累计展开字节（默认 `1 GB`），超额立即终止进程树，未验收的暂存仓对 Worker 不可见。
* **零 checkout 安全读与离线搜索**：通过 `ls-tree -r -z --full-tree <sha>` 严格仅纳管普通文件（`100644 / 100755`；符号链接 `120000` 与子模块 `160000` 拒绝读取并记入 `excluded_summary`），NUL 分隔保留原始路径身份规避 Windows 保留名与大小写碰撞；经持久 `cat-file --batch-check` 过滤超大文件（默认 `> 2 MB`）后由 `cat-file --batch` 读取合格 blob（禁 `--filters`/`--textconv`/`--follow-symlinks`）。搜索默认基于本地 blob 扫描（相同 blob 只扫一次；`git grep <sha> -F -I --no-textconv` 可作为实测对比加速路径），v1 支持字面串、路径前缀范围、结果分页、查询缓存与持久化 `SearchResult`。
* **字节级证据规范与显式覆盖声明**：行号按 `\n` 切分 1-based 闭区间 `[line_start, line_end]`，`byte_range` 与 `snippet_hash = sha256(raw_bytes)` **严格基于 Git blob 原始字节计算（严禁 CRLF 转 LF 归一化）**；含 `\x00` 字节判为 `binary`，非法 UTF-8 判为 `unsupported_encoding`，一律返回排除摘要与覆盖范围，严禁静默跳过后输出“全仓无匹配”；超长行按默认 `4 KB` 字节截断展示并保留原始行号与 `truncated=true`。

### 3. `ModelClient`：客户端无状态协议、attempt 计量与配对校验
```text
ModelRequest
  logical_call_id, attempt_id
  run_id, worker_id, generation, context_epoch
  model, effective_settings
  input_items, tools, max_output_tokens

ModelResult
  status, output_items, tool_calls
  usage { input, cached_input, output, reasoning, known }
  provider_response_id, error
```
* **模型与客户端无状态协议**：默认使用 `deepseek-flash`（原生 `/v1/responses` SSE 接口，通过 `BASE_URL / API_KEY / MODEL` 配置），显式**禁用 `previous_response_id` 服务端状态续接**，每次请求由本地持久层组装并发送完整 `input_items`；记录服务名、当日公布版本、实际返回模型、测试日期与 `effort`，Provider 层保留兼容扩展能力。
* **精确计量与异常流即时保守结算**：每次实际 HTTP 请求记为独立 `attempt`，重试、收束压缩、语义复核及后台调用全部纳入计量。从 Responses 终态事件读取 `input_tokens_details.cached_tokens`（若外部基线走 Chat 则读对应 hit/miss 字段）。流中断缺失终态 usage 时设 `known=false`，在同一错误处理事务内按 `本地字节保守估算输入 token × p_miss（全额按未命中计） + max(已接收输出估算 token, 预留输出保守比例) × p_out` 即时将 `reserved_micro` 结转为 `spent_micro`（遥测显式告警），既不漏记费用也不锁死预算池。原始协议项原样保留，仅在工具调用与结果完整配对后提交会话历史。

### 4. `EvidenceStore`：运行级隔离、主张/裁决分层与安全点检查点
```text
Evidence
  id, run_id, snapshot_id, path_identity, blob_oid
  line_start, line_end, byte_range, snippet_hash

Claim
  id, run_id, snapshot_id, rubric_id, statement
  scope { LOCAL, CROSS_FILE, GLOBAL, NEGATIVE }
  origin_depth { SKIM, DEEP }
  evidence_ids, search_ids
  review { PENDING, SUPPORTED, CONTRADICTED, INSUFFICIENT }
  repair_count

Verdict
  id, run_id, rubric_id, statement
  claim_ids, evidence_ids
  status { SUPPORTED, DOWNGRADED, REJECTED }

Checkpoint
  id, run_id, worker_id, generation, context_epoch
  spec_version, plan_version, snapshot_id
  evidence_ids, claim_ids, open_questions
  summary, retained_protocol_items
  last_committed_event_seq
```
* **运行级严格隔离与工具受控铸造**：`Evidence`、`Claim` 与 `Verdict` 必带 `run_id`，独立 `Run` 之间严格隔离（杜绝消融实验串味与跨任务污染）。`Evidence` 仅由服务端 `read` 工具与 `SKIM` 确定性打包器按原始字节区间铸造；Worker 通过无外部副作用的 `record_claim` 增量落库单仓 `Claim`（其中 `scope = NEGATIVE` 必须同时绑定入口/依赖 `evidence_ids` 与至少 1 条零命中穷尽检索 `search_ids`）；跨仓优劣与入围推荐统一建模为 `Verdict`。
* **状态权威与版本冻结**：`Claim` 与 `Verdict` 的核验状态仅由核验门禁更新；封板 `Run` 的记录永久冻结。

---

## 三、 核心工程机制

### 1. 动态多仓调度与分层深度（不写死仓库数量）
* **GitHub 官方 REST API 候选池发现**：`DISCOVER` 唯一数据源固定为 GitHub 官方 REST API（`search/repositories` + 仓库详情与默认分支精确 `commit_sha` 解析，支持可选 `GITHUB_TOKEN` 提额），先按许可证、语言、归档状态、体积等 `ResearchSpec` 硬约束过滤，并对身份或 `parent/source` fork 谱系明确一致的仓自动去重，其余作为相似组提示，避免误杀有架构差异的小众项目。
* **分层深度分配（`SKIM` 零工具循环 vs `DEEP` 隔离工具循环）**：所有入选仓在 `WAIT_PLAN` 前先执行低成本 **`SKIM`**——由宿主代码确定性打包目录树骨架、`README*` 首段与构建依赖清单并自动铸造 `Evidence`，仅执行 1 次无工具结构化抽取产出定位、技术栈、硬约束初判与信息缺口；随后根据 `Rubric` 缺口与全局预算动态分配 **`DEEP`**（独立只读 Worker 源码深潜），并在 HITL #2 展示排序理由、不确定性与预算测算。保留为 `仅速览（SKIM）` 的仓在 `RESEARCH` 阶段零额外模型调用，其主张显式带 `SKIM` 标签入表。
* **预算保护与优雅降级**：运行前为核验与综合预留额度；执行中原子预占全局整数微元预算，并发与速率分开限流，单仓设置调用次数、字节、费用与时间上限。触达资源上限或用户触发提前收束时仍交付可用矩阵（终态 `PARTIAL`），每仓明确标注状态：`已取证 / 仅速览 / 预算不足 / 获取失败`。目标压力场景支持 15–20 仓可解释覆盖，深挖数量由预算动态决定。

### 2. 三层上下文与缓存治理
* **核心策略：进历史前 Offload + 预算/容量触发结构化 Reset**（不中途擦除或改写已提交的旧工具输出，避免高命中价差下频繁破坏前缀缓存得不偿失）：
  1. **外部落盘层**：当单次源码工具输出超过默认内联阈值（源码 `120 行 / 6 KB`，目录与搜索列表 `40 条`）时，完整结果落盘至 `.data/artifacts/{run_id}/{handle_id}.json`，历史消息仅追加受限预览、总条数、排除统计与绑定 `run_id + snapshot_id` 的可翻页 `handle_id`。
  2. **稳定前缀层**：固定系统提示、工具声明顺序与历史渲染格式，将动态预算、时间戳等易变字段留在应用态，最大化上游自动前缀缓存命中机会。
  3. **结构化安全点 Reset**：当上下文超过软阈值（如 `48k token`）且按剩余轮次测算“续读膨胀前缀累计缓存费 > 一次摘要生成与新前缀重热费”时，在无悬空工具调用的安全点发起单次无工具结构化收束调用生成 `{ summary, open_questions }`，同事务落盘 `Checkpoint`、递增 `context_epoch`，新上下文仅保留固定系统提示 + `Checkpoint` 视图 + 最近 1 组完整工具交互协议项；若触达窗口硬阈值或收束调用异常，直接走**零 LLM 数据库确定性状态投影**兜底，绝不因压缩爆窗死锁。预算与调用计数始终以 `RunStore` 为权威。
* **成本与指标核算**：单次调用成本按锁定 `PriceBook` 计算 `C = (H×p_hit + M×p_miss + O×p_out) / 10^6`。监控同时报告观测命中率 `ΣH / Σ(H+M)`、绝对 token、总费用、P50/P95 延迟与关键证据召回（Offload 减少重复命中 token 时，命中率可能下降而总费用更低，需联合判读）。

### 3. 两阶段双层核验与受限综合门禁
* **`VERIFY` 阶段（单仓 `Claim` 核验 + 至多 1 次定向补证）**：
  1. **零 LLM 机械验真（全量必过）**：按 `Evidence ID` 从 `SnapshotStore` 回读 `repo@sha`、路径、`blob_oid`、行区间与原始字节 SHA-256 校验出处真实性；对 `NEGATIVE` 主张额外机械核验是否同时附带权威入口 `Evidence` 与零命中穷尽检索 `search_ids`。
  2. **高杠杆单仓语义复核**：针对硬约束项、否定性判断、跨文件机制或证据自相矛盾的关键 `Claim`，由独立复核器读取原始代码判定 `SUPPORTED / CONTRADICTED / INSUFFICIENT`；未通过项最多回派对应单仓 Worker 定向补证 1 次（`repair_count <= 1`），仍不足则锁定为 `INSUFFICIENT / CONTRADICTED`。
* **`SYNTHESIZE` 阶段（受限证据池综合 + 终稿 `Verdict` 不回跳门禁）**：
  1. **防“联合约束撕裂”综合**：综合器仅准许消费已验真 `SUPPORTED` 主张（及显式缺口标注）构建紧凑 `Snapshot × Rubric` 矩阵；仅当矩阵超过窗口安全线（如 `48k token`）时，先按硬约束项机械过滤出局仓再对入围仓执行精细对比综合。单仓失败不得解释为“该仓无此特性”。
  2. **终稿 `Verdict` 门禁**：综合落盘前立即在阶段内对所有跨仓 `Verdict` 执行对比双侧证据机械校验、全量联合硬约束回查与入围推荐独立语义终审；不达标的 `Verdict` 直接原地降级为待确认或移出推荐，绝不倒退回 `RESEARCH` 形成死循环。

### 4. 跨 Commit 版本存档与保守复核
* **多仓增量继承与三层对象分离**：
  * 旧 `Run` 的 `Evidence`、`Claim` 与 `Verdict` 随终态永久冻结（同版本 `FollowUp` 直接只读复用）。
  * 派生跨版本复核新 `Run`（绑定 `baseline_run_id`）时：若 `ResearchSpec` 与 `Rubric` 未变，`commit_sha` 未变的其余候选仓**零模型调用直接克隆继承已核验 `Evidence` 与 `Claim`**；仅对版本变更的仓库将新旧 SHA 分别 fetch 至不可变 ref（缺父对象或不可读 diff 直接降级全量取证），按 Git blob 复用机械解析并重新绑定新快照路径。
  * **保守复核机械分流**：仅当 `Claim.scope == LOCAL`、所引全部文件在新 SHA 同路径下 `blob_oid` 完全一致、且入口/配置/锁文件未发生变动时，允许零 LLM 自动沿用；其余所有 `CROSS_FILE / GLOBAL / NEGATIVE` 主张一律置为待复核线索，按 `git diff` 影响半径、显式依赖与 `read_set` 排优先级复核，最后重跑 `SYNTHESIZE` 更新全局 `Verdict`。

### 5. 代码强制安全边界（零 Docker 最小实现）
* v1 单用户、本机 `127.0.0.1` 绑定，运行时数据统一收口于仓内 `.data/`（含空闲非活跃产物 LRU 配额清理）；外部导入仅接受规范化的公开 GitHub 仓标识并固定可信 HTTPS 上游；本地项目仅支持用户显式指定快照导入（不触碰原工作区）。
* 调研 `DEEP` Worker 仅注册四个服务端绑根的只读源码访问工具（`list`、`search`、`read`、`retrieve`，其中 `read` 自动铸造 `Evidence`、`retrieve` 负责 Offload 句柄翻页与证据回看）加一个零文件/网络副作用的库内认知登记工具 `record_claim`，无 Shell 与写权限；凭据仅留在下载器与 `ModelClient`。
* 仓库内容经结构化数据封装进入模型，权限判断与报告发布完全由宿主代码裁决，报告输出按安全文本渲染或转义。

---

## 四、 评测与实验设计

评测聚焦两个核心差异指标：**同等证据质量下的交付成本降幅**，以及**跨版本变更时的陈旧主张误放行率**。

### 1. 双层测试仓库集与 20 道留出评测集
* **离线合成微型仓（单测与安全回归）**：测试启动时在临时目录确定性生成本地 Git 裸仓，覆盖符号链接、子模块、二进制、超长行、非法 UTF-8 编码、跨运行句柄及 README 越权诱导等边界，100% 离线秒级运行。
* **20 道真实留出评测集（`6 + 5 + 5 + 4` 结构配比）**：
  1. **多仓横向架构对比（6 题）**：含 2 道 15–20 仓压力用例；
  2. **长链路跨文件机制取证（5 题）**：深调用链与跨模块状态追踪；
  3. **原文真实但易语义误判对抗题（5 题）**：测试配置冒充生产默认值、未挂载死代码冒充已启用、README 夸大宣传与越权指令注入；
  4. **跨 commit 版本演化复核（4 题）**：覆盖配置变化、间接依赖升级、文件重命名及“被引用行未变但上游入口切断导致结论失效”的反例。
* **客观判分口径**：引用有效率与陈旧主张误放行率 **100% 由确定性代码对照人工结构化金标（有效文件路径/行号区间集合 + 真值枚举）自动核算**；关键结论覆盖率与语义支持率优先走结构化检查点匹配，仅对自由文本表述辅以固定盲评复核脚本。

### 2. 内部主消融实验（同工具同提示，用于严格归因）
* 在相同数据、权限、工具与提示下，仅切换上下文治理策略，对比三组：
  1. `raw_capped`（关闭进历史前 Offload 与中途 Reset，原始工具输出仅带单次 `64 KB` 传输保护直进 `input_items`，累计上下文逼近窗口硬上限无法容纳下一轮工具交互时立即停止探索并转入单次终稿主张提交）
  2. `offload_only`（开启进历史前 Offload，关闭中途 Reset）
  3. `offload + reset`（进历史前 Offload + 安全点结构化 Reset）
* 先用相同请求骨架做追加、改写、Reset 的受控缓存实验验证实际命中与重热行为，再跑端到端留出集，汇报配对质量（引用有效率、语义支持率、关键结论覆盖率）、总费用、绝对 token、观测命中率、P50/P95 延迟与典型失败轨迹。
* 跨 commit 专项实验汇报：**陈旧主张误放行率、复核覆盖率、相对全量重研的成本比**。

### 3. 跨 Harness 横向对照（`Ours` vs `dsh`）
* **模型与对照口径**。自研系统与 `dsh` 统一使用 `deepseek-flash`，对齐有效推理档位（`effort=none`）并使用同一锁定 `PriceBook`。报告注明两组的模型、有效档位、价格版本与隔离边界，确保同模型、同价表下的公平归因。
* **透明计量代理**。本地代理为每个评测案例和 Harness 分配专用路由（`/meter/{eval_case_id}/{harness_id}/v1`），绑定上游、模型与 `PriceBook`，记录每次上游 `attempt`。外部预算模式仅接受自包含文本 Responses 请求，派发前按 `1024 + 2 * bytes` 预留输入词元（取转发请求体与规范 JSON 的较大字节数），按 `max_output_tokens` 预留输出词元，省略该字段时写入 `4096` 并重新序列化。其余请求体和响应流原样转发。按锁定费率计入在途及用量未知的预留，预算不足返回 HTTP `429`。据实结算后，若超出总预算或预留的输入、输出或费用上界，立即熔断后续请求并返回 HTTP `429`。已派发请求的实际输入用量由上游决定。非预算模式支持 Chat 原协议透传并标明传输协议差异。运行前核验账本覆盖各路由实际用到的计费项。
* **协议门前置准入（与主线开发解耦）**。外部基线 `dsh` 须使用指定的真实上游和模型验证无工具请求、流式工具调用配对、多轮续接与实际压缩路径，通过后纳入正式对比。协议兼容故障单独公开记录，主线步骤 1–4 可独立推进。
* **Windows 普通用户受控隔离**。双方使用导出至 `.data/eval-workspaces/` 的同一组 15–20 仓只读快照、相同 `Rubric`、交付 JSON Schema 与统一微元预算准入和时间上限。`dsh` 的配置、状态和暂存快照位于仓内临时 `.data/eval-homes/`，运行前后校验暂存树 SHA-256。模型文件工具仅可访问暂存 `inputs`。启用 `--permission-mode read-only --approval-policy never`，关闭外网搜索、MCP、仓内自动指令及后台非评测调用，模型入口仅指向本地计量代理，Job Object 回收进程树。产物披露模型工具读取边界、独立宿主进程读取探针结果及 `appcontainer: false`、`process_network_isolation: false`、`host_files_readable: true`。

---

## 五、 分步骤实施路线

### 步骤 1：跑通最小取证闭环与上游协议门
* 初始化项目代码结构与 SQLite Schema，搭建 `ModelClient` 并实测 `deepseek-flash` 的原生 `/responses` 流式工具调用、缓存用量字段与长会话路径。
* 搭建轻量本地透明计量代理，对固定版本的 `dsh` 完成协议门验收（无工具、工具配对、续接、压缩路径）。
* 完成 3 仓样例从提问到带原文行号证据的最短端到端链路，并标注第一批人工金标与受控缓存验证脚本。
* **验收标准**：能对 3 个固定 SHA 仓库稳定输出可机械回读校验的源码引用；计量代理精确记录每次 attempt 的 `input / cached_input / output` 与费用。

### 步骤 2：夯实快照引擎、安全边界与单仓上下文治理
* 实现 `SnapshotStore` 隔离导入器（无 filter 浅裸仓、配额终止与本地完整性验收）及 `list / search / read / retrieve` 四个只读静态工具，补齐覆盖范围与跳过原因契约。
* 实现单仓隔离 Worker 循环、进历史前 Offload、安全点事务型结构化 Reset、预算权威核算与进程中断恢复。
* 完成安全边界回归测试（跨运行句柄拦截、非普通 blob 拒绝、超大输入配额保护、README 诱导不改 Rubric）与合法仓库完成率验证。
* **验收标准**：离线读取与搜索 100% 脱离网络；单仓长链路触达阈值可无损 Reset 并正确续跑；安全回归用例全部通过。

### 步骤 3：多仓动态调度、双层核验与跨版本复核
* 完善 `RunStore` 状态机、原子预占全局预算、并发与速率分离限流、`SKIM/DEEP` 动态分配及预算耗尽部分交付。
* 实现 `repo × rubric` 证据矩阵综合（含超预算分片与联合硬约束回查）、全量机械验真、关键主张独立语义复核及单次定向补证。
* 实现双 SHA 分别 fetch 的跨版本复核链路（旧 SHA 冻结、blob 内容复用、跨文件/否定主张保守标脏与按 diff 排优先级）。
* **验收标准**：跑通 15–20 仓压力用例，清晰呈现何处已取证、何处仅速览、何处失效及何处因预算优雅停止；跨 commit 样例能正确拦截“引用未变但语义失效”的陈旧主张。

### 步骤 4：前后端交互闭环与可观测工作台
* 实现 FastAPI 网关：两处带 `subject_version + subject_hash + decision_id` 的幂等 HITL 接口、基于单调 `seq` 与 `Last-Event-ID` 的 SSE 无隙补发、进程重启后从最近已提交阶段恢复，以及固定快照追问接口。
* 实现极简 React/Vite（TypeScript + Tailwind）单页工作台：对话与 HITL 确认流、点击引用查看原文切片弹窗、用量/缓存/证据/耗时 Trace 面板。
* 提供一条可复现的本地一键启动路径与端到端冒烟验证。
* **验收标准**：重复点击确认幂等、修改计划使旧审批失效、刷新/断网重连事件不丢不重、服务重启可无缝续跑，v1 达到完整可演示状态。

### 步骤 5：留出评测、内部消融与跨 Harness 横向基准
* 完成约 20 道留出任务（多仓对比、长链路、语义误判难例、跨 commit 演化）及人工校准金标。
* 跑完三组内部上下文消融（`raw_capped` vs `offload_only` vs `offload + reset`）与跨 commit 专项实验，输出配对质量、费用、延迟与失败轨迹归因分析。
* 将通过协议门的 `dsh` 纳入同一 15–20 仓只读快照横向对照，整理可复跑评测脚本、对照结果表与典型版本复核案例。
* **验收标准**：所有实验指标均可由命令行一键复现，证据质量、成本降幅、陈旧主张误放行率及失败归因形成闭环报告。

---

## 六、 后续版本演进路线（v2 → v3 → v4）

> **演进铁律**：每一代升级必须由上一代实测轨迹暴露出的真实瓶颈驱动；**必须先完成 v1 步骤 1–5 全部验收并拿到基线评测数据，再按需启动后续版本**。

### v2：检索提效与运行时韧性升级
* **触发前提**：v1 失败轨迹与遥测数据显示定位代码耗时、单模型成本或单进程并发成为主要瓶颈。
* **核心改造**：
  1. **按需单语言符号索引**：仅针对 v1 失败轨迹中消耗大量预算定位定义的高频语言，补充轻量符号/AST 索引（不盲目铺开多语言），并与 v1 纯文本搜索做同题消融，验证首次有效证据耗时、读取 token 与证据召回的真实增益。
  2. **双轴模型路由与降级**：在 `ModelClient` 层支持快慢模型路由（高性价比模型承担 `SKIM` 与常规源码抽取，强推理模型承担跨文件机制语义复核与冲突裁决），补齐多供应商 fallback 与更细粒度的速率/成本熔断。
  3. **异步运行解耦与故障接管**：将仓库导入与并发取证从单进程协程升级为带租约（Lease）的异步任务队列，支持多任务并发隔离与跨进程崩溃接管。
* **验收标准**：符号索引带来可验证的定位成本或耗时下降；双轴路由在保持语义支持率不退化的前提下进一步拉低单任务总费用；并发多任务与 Worker 异常终止可自动接管续跑。

### v3：受控自进化（RSI）与事件驱动持续追踪
* **触发前提**：已沉淀一定规模的真实运行轨迹、失败归因样本与需要长期跟踪演进的重点开源仓库。
* **核心改造**：
  1. **受控自进化（RSI）闭环**：将留出集与真实运行中的 bad case（漏证、语义误判、低效探索轨迹）结构化聚类，自动生成经验卡与策略候选（Prompt、工具描述、预算分配参数）；**候选生成与发布权限严格分离**，必须通过固定留出集“指标提升 + 非退化门禁”及人工审批后才可上线，并支持版本回滚。
  2. **事件驱动持续追踪（Always-on 零空烧监控）**：支持订阅关注仓库，引入独立持久化调度器/Webhook 触发机制（无事件时零 Token 休眠）；当上游发布新 release 或关键 commit 时自动触发 `SnapshotStore` 差异预判与保守复核，仅在核心架构主张被推翻或发生实质变更时通过静默发件箱（Outbox）汇总通知用户。
* **验收标准**：RSI 策略迭代在留出集上取得可复现提升且回归集零退化；持续追踪在无变更期保持零模型调用，上游架构发生实质变动时准确触发告警并更新版本档案。

### v4：容器级硬沙箱动态验证与生态互操作
* **触发前提**：从个人单机工作台演进为可嵌入日常开发流、支持团队共享的生产级基础设施。
* **核心改造**：
  1. **硬隔离执行边界与动态验证**：在只读静态分析之上，引入 OS 级或 Docker 无网只读容器沙箱（`--network=none --read-only` + CPU/内存/磁盘 cgroup 配额）与专用凭据代理边界，在安全隔离前提下支持运行候选仓库的轻量测试或基准脚本，补齐静态读码无法验证的运行时行为与性能指标。
  2. **开放协议与多端暴露**：基于同一核心动作模型向外暴露标准 **MCP Server**（可直接挂载进 Claude Code、Codex、Cursor 边开发边调研同类开源实现）及跨 Agent 任务委派接口。
  3. **多用户与团队共享证据库**：从单机 SQLite 升级为多租户持久化存储与权限审计，支持团队共享按 `repo@commit_sha` 归档的架构证据资产与历史决策链路。
* **验收标准**：恶意测试脚本无法越权访问网络、宿主机文件或环境变量；外部 IDE/Agent 客户端可通过 MCP 端到端调用调研能力；多租户权限与审计日志隔离完整通过回归测试。

