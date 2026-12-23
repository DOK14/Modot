# 前端接口交接 07、47、48

07、47 和 48 均通过现有 Electron 桥接调用。48 沿用 v1 样包契约，同时提供已安装页面的启停、挂载和草稿交接。

## 07 从缺项定位原证据

`GET /api/v2/conversations/threads/{conversationId}/evidence/targets/resolve?runId={runId}&kind={kind}&id={id}`

从选择的会话和轮次传入原 ID。表中的 ID 分属各自的记录，页面文字和工具名只用于展示。

| `kind` | `id` 的来源 | 可定位的记录 |
| --- | --- | --- |
| `check` | 检查操作 ID 或原检查动作 ID | 同会话同轮的原检查。进程和日志可核对时返回 `check-log`，仅保留原回执时返回 `action`。 |
| `requirement` | 需求账本 ID | 账本登记且在所选轮次能核对的唯一自动覆盖证据，包括实际失败。 |
| `coverage` | 自动覆盖记录 ID | 精确指定的自动覆盖及原动作。 |
| `review` | 原生收尾复核的 `reviewId` | 该复核在所选轮次仅引用一条可核对的检查时，返回该检查。 |
| `finding` / `defect` | 结构化发现 ID | 能绑定同轮 `record_delivery_evidence` 的原登记动作与当时的目标。 |

数字或 32 位字符串的形状不建立关联。检查资源 ID、排障 ID、单纯的人工说明、旧档位没有精确绑定的缺项、跨轮或多证据歧义，继续用本轮证据入口。点开检查覆盖时，`reviewRecordId` 指向账本中的覆盖或复核记录。只从原记录读取适用版本，`version.revision` 是代码工作树版本，`version.versionId` 与 `version.hash` 标识成果版本。`evidenceRevision` 是动作回执修订，两者分别使用。

示例省略长 ID 的中间字符。检查缺项传入 `kind=check&id=operation-a…&runId=run-a…`，返回如下。

```json
{
  "conversationId": "conversation-a",
  "runId": "run-a",
  "kind": "check",
  "id": "operation-a",
  "archived": false,
  "target": {
    "kind": "check-log",
    "conversationId": "conversation-a",
    "runId": "run-a",
    "actionId": "action-a",
    "operationId": "operation-a",
    "workspaceId": "workspace-a",
    "version": {"kind": "code", "id": "resource-a", "revision": "source-revision-a"},
    "evidenceRevision": "receipt-revision-a"
  },
  "reason": null
}
```

- `action` 走 `GET …/evidence/{actionId}` 和 `GET …/evidence/{actionId}/output?after=0`。消费前核对响应的会话、轮次和 `evidenceRevision`。
- `check-log` 走 `GET …/code-operations/{operationId}/output?after=0&evidenceRevision={evidenceRevision}`。后续页传入 `next`。后端按原动作、进程、源码版本和实时授权校验。回执变化返回 `409 evidence_changed`，撤权返回 `403 resource_denied`。
- 归档后，仍在读取范围内的原证据可以打开，响应带 `archived: true`。展示当时的版本。
- 定位失败返回 HTTP 200 与 `target: null`。常见原因是 `evidence_unbound`、`evidence_ambiguous`、`evidence_missing`、`evidence_indexing`、`evidence_unverifiable`、`evidence_changed`、`wrong_source` 和 `resource_denied`。保留本轮证据入口和可读原因。请求字段无效时返回 `400 invalid_evidence_target`。

契约类型为 `EvidenceTargetResult` 和 `EvidenceTarget`。[工作间协议](../loop/workbench_protocol.py) · [证据定位实现](../loop/evidence_targets.py)

## 47 读取已安装包的图标

在包根 `plugin.json` 的 `extensions["modot.catalog-preview"]` 加可选字段 `icons`。例子使用 `{"default":"./icons/default.png","dark":"./icons/dark.png"}`。目录的 `iconThemes` 列出已声明的变体。每个文件限单帧 PNG、128 KiB、宽高各 256 像素。宿主核对已保留文件的指纹，完整解码像素并返回去掉作者元数据的 PNG。包外路径、链接、远程地址和其他格式会被拒绝。

`GET /api/v2/plugins/contributions/{id}/icon?fingerprint={fingerprint}&revision={revision}&theme=dark`

`id`、`fingerprint` 和 `revision` 来自同一贡献目录记录，`theme` 接受 `default`、`light`、`dark`。未声明所求主题时尝试通用图。已声明变体的读取或校验失败交给界面的默认图标兜底。下面的响应省略长字符串。

```json
{
  "id": "installation-a",
  "fingerprint": "package-fingerprint-a",
  "revision": 1,
  "theme": "dark",
  "resolvedTheme": "default",
  "mime": "image/png",
  "width": 32,
  "height": 32,
  "data": "<base64 PNG>"
}
```

| 响应 | 界面行为 |
| --- | --- |
| `404 plugin_icon_missing` | 当前变体和可用的通用图缺失，使用默认图标。 |
| `422 plugin_icon_invalid` | 声明路径、格式、解码或尺寸不符合范围，使用默认图标。 |
| `409 plugin_changed` | 重新读贡献目录。安装修订变化或保留字节变化都要求丢弃旧响应。 |
| `410 plugin_missing` | 当前安装已卸载或被替换，关闭旧入口。 |
| `503 plugin_icon_decoder_unavailable` | 使用默认图标，图像依赖不可用。 |

缓存和在途请求按 `id + fingerprint + revision + theme` 核对。停用 MCP 后新修订仍可读取图标。显式换版和卸载会撤回旧安装。同内容重装可以沿用安装 ID，也会得到更高修订。同名邻包始终使用自己的安装身份。[图标实现](../loop/plugin_contributions.py) · [四个验收包](../examples/plugin-catalog/README.md)

## 48 纯数据页面 v1

页面文件位于 `data-pages/{pageId}.json`。`packageKey` 和 `pageId` 须匹配该安装在贡献目录里的声明。样例包含标题、说明、一条示例以及宿主动作 `append-to-draft`。说明和示例渲染为纯文本，页面预览使用宿主的默认图标。[页面描述 Schema](contracts/plugin-data-page-v1.schema.json) · [概览页样例](../examples/plugin-catalog/studio-v1/data-pages/overview.json)

### 安装、启停与读取

插件管理在「管理」页按包列出页面。已有有效路径的页面从停用开始，首次启用校验描述文件。旧包只有页面 ID 时保持仅声明状态。描述使用 UTF-8，读取复用插件清单 512 KiB 的上限。页面内容和示例由桌面模板按纯文本显示。

目录里的页面贡献带 `pageRevision`，初始为 0。单独启停递增这个修订，贡献目录的分页快照随之更新。包修订继续服务 MCP 等组件，页面启停沿用独立状态。升级、卸载和同内容重装使旧安装版本失效，新安装的页面从停用开始。

以下三个调用使用同一安装 ID、包指纹、包修订和包内页面 ID。`pageRevision` 从当次目录读取。

```http
POST /api/v2/plugins/contributions/{installationId}/pages/overview
{"fingerprint":"{fingerprint}","revision":1,"pageRevision":0,"enabled":true}

GET /api/v2/plugins/contributions/{installationId}/pages/overview?fingerprint={fingerprint}&revision=1&pageRevision=1

POST /api/v2/plugins/contributions/{installationId}/pages/overview/draft
{"fingerprint":"{fingerprint}","revision":1,"pageRevision":1,"conversationId":"{activeConversationId}","exampleIndex":0}
```

启停回执返回安装身份、页面 ID、新的页面修订和 `enabled`。读取返回同一身份和 `page` 内的 v1 描述。只读页面可以省略动作，或提供空动作数组。

### 草稿交接

`/draft` 从已保存的页面描述取所选示例，返回 `id`、`fingerprint`、`revision`、`pageId`、`pageRevision`、`conversationId`、`exampleIndex`、`title`、`text`。当前会话由桌面宿主绑定，须为可编辑的已建档会话。桌面只在用户点击后发起操作，收到授权后再次读取同一页面，在现有草稿写入方同步核对页面实例和会话归属。写入成功后回到会话，示例追加在原草稿末尾，由用户决定是否发送。

| 情况 | 响应与界面行为 |
| --- | --- |
| 页面缺少 v1 描述 | 保留目录声明，启用请求返回 `404 plugin_page_missing` |
| 描述版本、身份或动作不合法 | 返回 `422 plugin_page_invalid`，保持停用 |
| 旧页面修订或包修订 | 返回 `409 plugin_page_changed` 或 `409 plugin_changed`，回管理页核对 |
| 已停用或卸载 | 返回 `403 plugin_page_disabled` 或 `410 plugin_missing`，撤回原入口 |
| 只读页请求草稿动作 | 返回 `403 plugin_page_action_denied` |
| 会话归档或只读 | 返回 `403 plugin_page_draft_unavailable` |

页面切换、退出和会话切换都会使该窗口的旧操作失效。已保存的草稿由现有本机存储保留。页面启用不会启动插件工具，草稿写入也不发起模型请求。其它页面模板、第三方代码运行和跨进程草稿协同需要后续约定。

## 复验入口

在已配置工作间 Python 依赖和现有 Electron 的环境运行下面的命令。后台测试使用独立数据目录和本地固定模型响应，通过实际 Electron 桥接执行检查并读取证据。

```powershell
python -m unittest tools.test_delivery_review tools.test_installed_contributions tools.test_plugin_data_pages
node tools/accept_frontend_handoff.cjs
node tools/accept_plugin_data_pages.cjs
```
