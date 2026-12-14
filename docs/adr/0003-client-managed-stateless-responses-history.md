# Client-Managed Stateless Responses History

`ModelClient` 调用上游 `/v1/responses` 接口时显式禁用 `previous_response_id` 服务端会话续接，每次请求均由本地持久层组装并发送当前 `context_epoch` 的完整 `input_items`，依靠固定的系统提示、工具声明顺序与历史渲染格式命中上游自动前缀缓存。虽然每次请求需上传完整活跃上下文，但这使进历史前 Offload、安全点结构化 Reset 与跨进程崩溃恢复完全掌控在本地事务中，不受上游服务端黑盒状态过期或不可裁剪的限制。
