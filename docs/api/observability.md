# 本地运行追踪与诊断日志

## 找到一次运行

若调用 `loop.run` 时提供了 `trace_path`，原有回执仍写在原路径，诊断流另存为 `<trace_path>.spans.jsonl`。未指定路径时，有会话目录的运行写到 `<会话目录>/observability/<traceId>.jsonl`。两者都没有时不创建文件。

每行是一个 UTF-8 JSON 对象。按 `traceId` 区分运行，按 `spanId` 匹配开始和结束两行，沿 `parentSpanId` 还原调用树。根节点的父 ID 为空。开始行的 `status` 为 `started`，结束时间与耗时为空。结束行含 `endMs` 和用单调时钟测量的 `durationMs`。有开始行却没有结束行，表示没有观察到收尾，不能据此认定操作成功或失败。

- `run` 下按 `turn` 查看每轮，`model_call` 和 `tool_call` 分别对应模型请求与工具执行。模型请求可包含恢复重试或上下文压缩，摘要请求单列，工具执行可包含审批。
- `retries` 记录重试，`cacheHit` 和 `cacheReadTokens` 来自模型返回的缓存用量。业务计费仍以会话用量事件为准。
- 文件按行追加并立即刷新。强杀时已刷新的完整行可直接读取，尾部不完整行不参与还原。刷新不保证断电持久性。无写权限、磁盘空间不足等情况可导致诊断缺失，业务流程继续执行。

## 读取日志

运行期使用 `loop.observability.get_logger(name)`。默认以可读文本写入标准错误。设置 `HARNESS_LOG_FORMAT=json` 后，每行包含 `timeMs`、`level`、`logger`、`message`，在活动跨度内另含 `traceId` 和 `spanId`。业务标准输出、交互提示和原有协议回执保留各自的格式。日志会遮盖高置信度凭据，调用方仍应只记录必要的诊断信息。

## 可选的 OTLP 导出

默认关闭。将 `HARNESS_OTLP_ENDPOINT` 设置为 `http://127.0.0.1:4318` 即可向本地接收端发送已结束的跨度。路径末尾自动补齐 `/v1/traces`，已含该后缀时不重复拼接。传输使用 OTLP/HTTP JSON，忽略系统代理，不跟随重定向。默认仅接受回环 IP 或 localhost。非回环端点需同时显式设置 `HARNESS_OTLP_ALLOW_REMOTE=1`。

导出线程独立于主循环，连接超时为 2 秒，队列容量为 256。队满、进程退出或接收端不可用时可能丢失导出数据，不影响本地 JSONL。接收端使用相同的追踪与跨度 ID，可和本地记录对应。
