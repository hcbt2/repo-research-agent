# Tool-Minted Evidence and Incremental Claim Recording

**Evidence** 严禁由模型自由拼写路径或行号生成，仅在 Worker 调用服务端绑根的 `read` 工具（及 `SKIM` 确定性打包器）读取源码切片时按原始字节区间自动铸造并返回 `evidence_id`；同时在四个只读源码访问工具（`list / search / read / retrieve`）之外，提供零文件与网络副作用的库内认知登记工具 `record_claim`，供 Worker 在探索中途随时绑定 `evidence_id`（否定性主张额外绑定零命中 `search_id`）增量落库 **Claim**。这虽增加一次轻量工具声明开销，但从根源消灭了幻觉行号出处，并确保任意时刻触发安全点 `Reset` 或进程中断都不会丢失阶段性主张。
