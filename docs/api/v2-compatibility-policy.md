# Modot 嵌入式宿主 API v2 兼容策略

[OpenAPI 3.1 契约](openapi.v2.json) 列出公开的宿主接口和工作间视图。服务端仍有桌面专用入口。未在契约中声明的内部路由不属于本版对外承诺。宿主应使用 [SDK](../../sdk/README.md) 或依照下列约定直连。

## 变更与弃用

- v2 保留现有路由、方法、成功状态码、字段类型、可空性和已定义含义。新增请求字段须为可选，缺省时保持原行为。读取响应时忽略未知字段，显式封闭的对象继续遵守对应 Schema。
- 输入枚举允许增加选项。向旧服务写入时只发送该版本支持的值。开放式响应字段（例如 SSE 的 `type`）可增加新值，消费者应保留原值并跳过未识别事件。已声明的闭合响应枚举只在新主版本扩展。Windows 和 macOS 分别以自身生成的组件枚举为准。
- 本版提出的弃用周期为至少两个次版本，且自首次公告起不少于 90 天。先在 OpenAPI 标记 `deprecated: true`，公告替代入口、迁移方法和最早移除版本。删除、改名、改变含义或收紧已有输入只在下一主版本进行，v2 客户端不会自动切换版本。

## 启动与认证

使用 `--headless --port 0 --ready-file <file> --data-dir <dir>` 启动。按本次进程的 `pid`、`instanceId`、`protocol` 和 `port` 识别就绪记录。服务绑定 IPv4 回环地址 `127.0.0.1`。SDK 从 `tokenPath` 读钥匙，ready 文件不存明文 token。自行启动且指定 `HARNESS_TOKEN` 的宿主使用自己提供的值。

使用 `Authorization: Bearer <token>` 或 `X-Harness-Token`，客户端声明 `X-Harness-Client-Version: 2`。缺少或无效的钥匙返回 401。不要把钥匙放入 URL、聊天消息、日志或浏览器持久存储。回调只向已验证的回环 HTTP(S) 地址直接 POST，不经代理或跟随跳转。配置回调密钥后签名头为 `X-Modot-Signature`。

## 交互约定

1. 通过 `POST /api/v2/host/mcp-servers` 注册当前进程的 MCP 服务。与用户聊天内容分离的数据使用会话的 `host-context` 槽。PUT 可传 `{ "context": {...}, "entries": [...], "merge": true }`。缺省替换，合并时仅浅合并 context。该槽独立存储，写入本身不向模型发送消息。
2. 使用 fetch 流或标准 HTTP 客户端订阅 `/api/v2/events/stream`，可传 `sessionId` 和逗号分隔的 `types`。缺省只接收实时事件。传 `Last-Event-ID: 0` 从当前保留的最早事件开始。重连带上最后一条完整事件的数字 ID，优先于查询参数 `lastEventId`。注释心跳和未完整接收的帧不推进游标。
3. 游标只对同一 `instanceId` 有效。重启后重读就绪信息并从新实例订阅。内存窗口最多保留最近 2,000 条全局事件，超出窗口只能回放仍保留的部分。长时间离线应另查会话与待审批列表。过滤后的序号允许不连续。
4. 审批使用 `approval.requested` 携带的 `requestId` 和 `fingerprint`。展示动作并取得用户选择后提交决策。遇到 HTTP 409 重新查询实际状态。请求回执的 `X-Request-ID` 与审批请求 ID 用途不同。一般写操作的 202 表示结果待确认，避免用新编号重复发送。外部事件按 `eventId` 去重。
5. 退服提交 `POST /api/v2/lifecycle`，正文为 `{"action":"shutdown","confirm":true}`，检查回执及子进程退出状态。宿主保有数据目录，SDK 清理自身的临时就绪文件。

## 维护

`loop/workbench_protocol.py` 定义共享类型，`tools/openapi_v2.py` 声明公开路由。运行 `python tools/generate_workbench_protocol.py` 同步 JSON Schema、OpenAPI、渲染器及 SDK 类型。运行 `python tools/ci_check.py --protocol` 或生成器的 `--check` 检查漂移。
