# 嵌入本地 Modot

两套 SDK 均调用 [v2 本地 API](../docs/api/v2-compatibility-policy.md)。Python 版只用标准库。TypeScript 版运行在 Node 18+，浏览器可单独导入 `typescript/transport.ts`。宿主负责选择数据目录，示例每次使用独立临时目录，退出后清理。

## 离线示例

在源码根目录运行。Python 要能直接启动本仓的 `bin/server.py`。Node 示例复用渲染器已安装的 esbuild 转译 TypeScript。以下为 PowerShell 命令。

```powershell
$env:PYTHON = (Get-Command python).Source
& $env:PYTHON -B sdk/examples/python_host.py
$example = Join-Path $env:TEMP ("modot-example-" + [Guid]::NewGuid() + ".cjs")
try {
    & .\desktop\renderer-v2\node_modules\.bin\esbuild.cmd sdk/examples/node_host.ts --bundle --platform=node --target=node18 "--outfile=$example"
    if ($LASTEXITCODE -eq 0) { node $example }
} finally {
    if (Test-Path -LiteralPath $example) { Remove-Item -LiteralPath $example }
}
```

两个示例都会启动本地无头进程，注册并读取 `local_mcp.py` 的 `read_selection` 工具目录，创建空会话，写入宿主上下文并读到 `host_context.updated`。随后广播一条没有匹配计划的事件，打印运行数 0 和进程退出码 0。示例无需模型或外部服务。

## 嵌入方式

- 将 `sdk/python` 加到 Python 模块搜索路径。用 `with HeadlessServer(data_dir, server=server_path) as host` 管理生命周期，客户端为 `host.client`。若由宿主自行管理进程，使用 `ModotClient(base_url, token)`。
- Node 程序导入 `sdk/typescript/index.ts`，用 `await HeadlessServer.start({ dataDir, server, python })` 启动，并在 `finally` 中 `await host.shutdown()`。若已有服务，使用 `new ModotClient(new HttpTransport(baseUrl, token))`。开发时可配合 TypeScript 及 Node 类型声明，运行时只依赖 Node 内置 API。
- 桌面渲染器默认走 `IpcTransport`。自有 Web 宿主在第一次调用 `api()` 之前执行 `setWorkbenchTransport(new HttpTransport(baseUrl, token))`。HTTP 模式可用 `workbenchEvents({ sessionId, lastEventId, signal })` 订阅，Electron 专用原生功能仍需 preload。Web 宿主应通过受信通道向内存传入连接信息。
- 两个启动器都使用当前数据目录的 `api-token` 文件。它们启动时去除继承的 `HARNESS_TOKEN`，从本次 ready 记录的 `tokenPath` 取值。请为独立实例指定各自的数据目录。
- 两套流接口会在连接断开后用最近的完整事件 ID 重连。Python 可使用 `contextlib.closing(client.events(...))`，Node 可传 `AbortSignal` 或退出 `for await` 循环。传 `reconnect=False` 或 `reconnect: false` 可只建立一次连接。

## 审批与验证

收到 `approval.requested` 时，从 `payload` 取 `requestId`、`fingerprint` 和 `action`。向用户展示动作并取得决定后，Python 调用 `client.decide_approval(request_id, fingerprint, decision)`，TypeScript 调用 `client.decideApproval(requestId, { fingerprint, decision })`。可用值为 `allow`、`allow_session` 和 `deny`。只按用户明确选择授予相应权限。

集成测试用独立进程调用实际的 `permissions.authorize`，在等待授权和收取决定后直接退出，不执行动作。运行 `python -B -m unittest -v tests.test_m4_5_sdk_and_openapi` 与 `node tools/test_m4_5_ts_sdk.cjs` 可重放。
