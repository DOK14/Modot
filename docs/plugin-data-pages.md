# 插件纯数据页面 v1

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
