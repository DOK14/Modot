# 插件应用接入方案

2026-11-19 · 协议评审稿。以本地 master 的 `accdf33f` 和独立页面前端工作树为基线核对。首期让第三方插件包通过纯数据声明提供一个独立应用页。用户从现有插件管理中启用，桌面宿主在打开时渲染自己的模板。最小样例只展示文字和一个「加入会话草稿」动作，使用现有默认图标。 [扩展底座约定](adr/0002-default-l0-and-extension-contracts.md) · [页面宿主已有分工](../.scratch/plugin-app-shell/host-readiness.md)

前端已有通用首页和独立入口的交互验收，`914d019d` 在前端工作树补了包内多页面身份和离线验收。实际安装的第三方页仍会登记为 `declared-only`，48 的宿主接入仍待接口。当前交接会把文字追加到已有草稿，交接消费和本机存储分别处理。本文提出纯数据页与草稿写入方之间的契约，供 48 评审。 [离线验收范围](../.scratch/plugin-app-shell/adapter-acceptance.md) · [待对齐的宿主契约](../.scratch/plugin-app-shell/issues/04-real-application-host-contract.md) · [当前草稿追加](../desktop/renderer-v2/src/AgentHome.tsx) · [当前本机存储](../desktop/renderer-v2/src/client.ts)

## 现在接受哪些插件包字段

下表按实际读取位置列出已识别的字段。字段可解析、贡献已启用、能力可使用分别由解析器、安装登记和运行时核对。兼容范围以 Modot 解析并能运行的部分为准。 [包解析器](../loop/plugin_packages.py) · [离线校验器](../desktop/renderer-v2/tools/validate_plugin_manifest.py)

| 位置 | 现有字段或约定 | 实际用途 |
| --- | --- | --- |
| 包清单顶层 | `name`、`version`、`description` | `name` 必填。省略 `version` 时显示 `unversioned`。`description` 用于展示。安装以实际内容核对，同名、同版本的不同内容可以并存。 |
| 包根 `plugin.json` | `$schema`、`extensions` | `$schema` 为可选声明，当前识别 Agent Plugins `1.0.0` 的标识。对包根清单，宿主从 `extensions["com.openai"]` 或兼容清单读取相应设置。页面目录声明放入独立的 `modot.catalog-preview` 扩展。 |
| `extensions["modot.catalog-preview"]` | `version: 1`、`packageKey`、可选的 `pages` | `packageKey` 为最多 128 字符的点分作者标识。每包可声明最多 128 个不重复的页面 ID，每项为 1 至 64 字符，以小写字母开头，可含数字、下划线、连字符。额外字段只提示未参与核对。 |
| Skill | `skills/<目录>/SKILL.md`。兼容清单可用 `skills` 指定包内路径或数组 | 识别正文及 `name`、`description`、`disable-model-invocation`、`user-invocable`。Skill 声明中的 `context`、`agent`、`hooks` 需要额外适配。 |
| MCP | 包根 `mcp.json` 中的 `mcpServers`。兼容清单可用 `mcpServers` 引用包内配置文件 | HTTP 识别 `url`、`type`、`disabled`，允许 HTTPS 和本机环回 HTTP。stdio 识别 `command`、`args`、`type`、`disabled`，当前用隔离的包内 Python 入口。连接凭据和调用授权由宿主管理。 |
| Hook | 适配设置中的 `hooks` 或默认的 `hooks/hooks.json` | 可声明事件、`matcher` 和处理器。已适配 `SessionStart`、`UserPromptSubmit`、`PostToolUse`、`PreCompact`、`Stop` 的包内 Python 观察命令。处理器使用 `type`、`command`、`timeout`，也接受 `statusMessage`，后者目前只做字段识别。 |
| 包清单顶层 | `runtimeFacts[]` 的 `name`、`value` | 最多 8 个具名 JSON 值。宿主按已启用能力和请求范围带入这些插件声明。 |
| 包清单顶层 | `contextStores[]` 的 `name`、`description`、`initial` | 最多 8 个数据型状态声明，按包和任务范围保存。 |
| 包清单顶层 | `memoryProvider.adapter` | 当前包能选择宿主已有的 `session-notes` 适配器。 |
| 包清单顶层 | `workers[]` 的 `name`、`protocol`、`description`、`method`、`requires`、可选的 `optional` 和 `modelRole`、`inputSchema`、`outputSchema` | 通过 `modot.worker/1-draft` 定义子 Agent 或任务核心，每包最多 8 项。 |

除包根 `plugin.json` 外，现有解析器还接受 `.codex-plugin/plugin.json`、`.claude-plugin/plugin.json`、`.cursor-plugin/plugin.json`，以及带 `dsh` 对象的 `package.json`。Claude 可沿用默认 `.mcp.json`，Cursor 沿用公共 Skill、MCP 等可移植部分，DSH 原生包当前可预览清单及可移植 Skill。设置中的 `apps`、清单中的 `agents`、`commands`、`lspServers`、`requires_local_executor` 和宿主专用 `bundledContentVariant` 会提示需要适配。 [兼容解析](../loop/plugin_packages.py) · [Hook 约定](../loop/plugin_hooks.py) · [委派契约](worker-plugin-contract.md)

安装 ID、`fingerprint`、`revision`、`sourcePath`、认证状态和启用开关由宿主提供。普通插件设置可改 `skillsEnabled`、`remoteEnabled`、`writeEnabled`、`hooksEnabled`、`contextEnabled`、`workersEnabled`，记忆实现另有选择入口。设置更新核对安装修订，启用组件还要用户确认。贡献目录里的第三方页面当前返回 `declared-only` 和 `page_host_unavailable`，页面启用和挂载属于本稿的拟议能力。随附页面使用桌面构建内的宿主适配器。 [安装与启停](../loop/plugins.py) · [记忆实现设置](../loop/memory_providers.py) · [贡献目录](../loop/plugin_contributions.py) · [桌面注册](../desktop/renderer-v2/src/useDesktopApplications.ts)

## 首期页面的接口

### 纯数据页声明

目录继续由 `extensions["modot.catalog-preview"]` 版本 1 声明。建议在同一个 `plugin.json` 加一个可选的 `extensions["modot.data-pages"]`，用页面 ID 索引描述。宿主从已安装版本核对同一份清单的内容指纹，按「安装 ID、指纹、贡献类型 `page`、包内页面 ID」定位页面。`packageKey` 只用于表达作者声明的归属。 [现有目录解析](../loop/plugin_contributions.py) · [目录样包](../examples/plugin-catalog/README.md)

| 字段 | v1 的取值和校验 |
| --- | --- |
| `version` | 必填整数 `1`，标识这一层声明的格式。 |
| `pages` | 必填对象，键为已在目录声明的包内页面 ID，值为描述。最多 128 项，JSON 重复键沿用现有解析规则。 |
| `pages.<页面 ID>.template` | 必填，首期接受 `text-home/1`。由宿主选择自己的文字首页和该模板允许的动作。 |
| `pages.<页面 ID>.title` | 必填，非空单行纯文本，最多 240 个 UTF-8 字节。 |
| `pages.<页面 ID>.description` | 必填，非空纯文本，最多 2 KiB。 |
| `pages.<页面 ID>.draftExample` | 可省略，填写时为非空纯文本，最多 4 KiB。存在时宿主显示「加入会话草稿」。由宿主提供按钮、目标显示和授权校验。 |

宿主按 UTF-8 字节数校验文字，纯空白的必填文字或已填写的示例按无效处理。描述只接受表中的字段，文字按字面呈现。示例作者提供文字，无需声明资源路径、请求地址、权限令牌、可执行代码或宿主回调。省略 `draftExample` 的页面只展示内容。

### 版本兼容

| 情况 | 管理页和挂载结果 |
| --- | --- |
| 旧宿主读取含 `modot.data-pages` 的包 | 沿用目录版本 1，页面仍为 `declared-only`，原因是 `page_host_unavailable`。同包的兼容贡献由原规则处理。 |
| 支持 v1 的宿主读取只声明了页面 ID 的旧包 | 保留目录项，提示缺少页面描述。 |
| 宿主未声明支持该描述版本或模板版本 | 仅按公布的支持组合匹配，对应页不可挂载，管理页说明缺少的版本。 |
| 描述字段有误，或描述键未在目录登记 | 给出具体页及字段的诊断，只有目录中存在且校验通过的页可以启用。清单整体无法解析时，沿用现有包级错误。 |

目录版本、描述 `version`、模板版本和包的发布 `version` 各自独立。支持矩阵随首个页面宿主实现发布，作者按声明和模板的组合选择最低可用宿主。v1 字段集合固定。新增字段采用新的描述版本，改变模板所允许的动作或授权语义采用新的模板版本。宿主首次增加新版支持时同时保留 v1，并用旧包复验读取、启停和旧实例失效。包替换沿用新安装的初始状态。 [目录版本和更新规则](../.scratch/plugin-app-shell/master-46-backend.md) · [宿主兼容约定](../.scratch/plugin-app-shell/host-readiness.md)

### 启用、挂载与停用

**启用和挂载。** 用户在插件管理为当前安装的页面明确启用。宿主先核对安装身份、修订、描述和所需动作，再把页面标为可打开。点击导航入口时才加载宿主模板和已校验的数据，并为当前窗口建立可撤回的页面实例。同一窗口重复打开同一有效页面可复用实例。切出或关闭时释放本窗口实例，保留启用设置，下次打开时重新核对。首期页面的工作由桌面宿主的模板完成，纯数据包只提供显示内容和一个已知动作。 [可复用的页面模板](../desktop/renderer-v2/src/PluginApplicationHome.tsx) · [目录与安装修订](../.scratch/plugin-app-shell/master-46-backend.md)

**停用与换版。** 停用先在宿主撤回该安装页面的启用状态及各窗口的实例，再收回可操作的入口。若页面正打开，界面返回对应包的管理入口。已经写入的草稿归用户，宿主保留它。再次启用后，用户打开时建立新实例，旧点击或迟到回调仍然无效。卸载和替换按原安装规则撤回旧版本，新版本的页面从停用状态开始。重启可以读回启用设置，实际打开仍由用户触发。 [现有替换与撤回记录](../.scratch/plugin-app-shell/master-46-backend.md)

### 独立启停与并发

页面开关和 MCP、Skill 等开关各自授权。现有 Agent 工具快照按整个安装修订核对，因此建议在同一插件宿主管理中记录页面自己的启停状态和状态版本。页面启停须核对当前安装与页面状态，避免一次停用同时使正在使用同包工具的运行失去授权。停用、换版和同内容重装都必须使旧页面实例失效。 [当前运行快照与版本比对](../loop/plugins.py)

目录仍是包和页面声明的来源，挂载以宿主当前状态为准。若把页面启用状态投影进分页目录，目录快照也需要覆盖该状态的变化。旧窗口的操作由宿主检查当前授权。 [目录快照的现有约定](../loop/plugin_contributions.py)

## 加入会话草稿的回执

1. **受理。** 页面启用只授权展示模板。宿主显示示例原文和当前目标，只有用户亲自点击才创建动作。目标须为当前已建档、可编辑草稿的会话。页面为按钮供给文字，安装身份、页面实例、动作 ID、会话身份和当次选择均由宿主记录。
2. **提交。** 草稿写入方在同一次提交中核对页面仍启用、原实例仍有效、原会话仍是同一次选择且草稿可写。切到其他会话再切回也会使待提交的旧选择失效。按提交时的草稿原文追加，非空草稿与示例沿用现有规则，以两个换行分隔。停用和追加要按宿主实际提交顺序判定。
3. **确认。** 草稿写入方确认本机草稿存储成功后才返回 `appended`。界面可以在收到这个结果后打开会话。按钮点击、交接已消费和存储结果分别记录。回执只对应草稿，用户在会话里审阅并发送。 [现有交接入口](../desktop/renderer-v2/src/App.tsx) · [草稿追加规则](../desktop/renderer-v2/src/AgentHome.tsx) · [本机存储行为](../desktop/renderer-v2/src/client.ts)

回执使用宿主签发的 `actionId`、`page`、`conversationId`、`status`，未追加或结果待核对时带 `reason`。其中 `page` 包含 `installationId`、`fingerprint`、`pageId`。页面实例及选择身份用于提交时核对，由宿主保管。回执只保留归属和结果。

| `status` | `reason` | 含义 |
| --- | --- | --- |
| `appended` | 省略 | 已向回执对应的会话草稿成功追加一次。 |
| `rejected` | `page_disabled` | 停用先于此次草稿提交。 |
| `rejected` | `page_instance_expired` | 原页面已关闭、替换或卸载，或停用后建立了新实例。 |
| `rejected` | `conversation_changed` / `draft_unavailable` | 原会话选择已失效，或目标草稿不可编辑。 |
| `rejected` | `draft_write_failed` / `action_conflict` | 已确认写入失败并保留原草稿，或同一动作 ID 的归属或内容有冲突。 |
| `unconfirmed` | `receipt_unavailable` | 暂时无法核对原动作是否写入。界面提示检查原会话草稿。 |

同一动作 ID 可以在结果仍可查询时读回原回执。重复提交同一动作只关联原操作。另一次明确点击才产生新 ID。宿主已经停用页面时，读取旧回执仍只读取历史结果。原结果丢失时返回 `unconfirmed`，由用户核对草稿，交接流程禁止自动重放。首期沿用本机草稿存储和宿主掌握的当前交接结果，跨重启只承诺保留已确认写入的草稿内容。

对于尚未提交的动作，宿主先核对原安装是否仍有效。安装有效且页面已停用时返回 `page_disabled`。已重新启用或换了实例时，旧实例仍按 `page_instance_expired` 拒绝。页面通过检查后再判断会话选择和草稿可写性。

## 最小第三方样例

「代码复查清单」只贡献 `overview` 一页。下面的 `plugin.json` 包含当前可校验的目录声明，以及拟议的纯数据页描述。使用现有离线校验器仍会得到 `declared-only`。

```json
{
  "name": "review-checklist",
  "version": "0.1.0",
  "description": "把一条代码复查提示带入会话草稿。",
  "extensions": {
    "modot.catalog-preview": {
      "version": 1,
      "packageKey": "example.review-checklist",
      "pages": ["overview"]
    },
    "modot.data-pages": {
      "version": 1,
      "pages": {
        "overview": {
          "template": "text-home/1",
          "title": "代码复查清单",
          "description": "准备一条提示，帮助回顾当前任务的变更和检查结果。",
          "draftExample": "请根据当前会话已授权的资料，列出本次需要复查的改动、已验证的结果和仍待验证的问题。"
        }
      }
    }
  }
}
```

### 正常流程

1. 预览和安装后，管理页能找到当前安装的 `overview`，新页停用。支持该组合的宿主核对描述后，用户启用页面，再点击导航入口挂载。
2. 会话 A 的草稿已有「先核对回归范围。」。用户打开「代码复查清单」，在显示目标 A 的页面点击「加入会话草稿」。宿主派发 `draft-action-01`，保留原文，用两个换行追加 `draftExample`。
3. 草稿存储确认后，宿主给出以下回执。随后打开会话 A，用户能看见完整的原草稿和新增一段。对同一个动作再次核对仍得到原回执，新增文字只有一份。

示例回执中的身份是为推演填入的样例值。

```json
{
  "actionId": "draft-action-01",
  "page": {
    "installationId": "11111111111111111111111111111111",
    "fingerprint": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "pageId": "overview"
  },
  "conversationId": "conversation-a",
  "status": "appended"
}
```

会话 A 的草稿结果。

```text
先核对回归范围。

请根据当前会话已授权的资料，列出本次需要复查的改动、已验证的结果和仍待验证的问题。
```

### 停用及在途边界

以下推演都用同一个样例页，并分别从写入前的初始草稿开始。

| 实际提交顺序 | 回执及草稿 |
| --- | --- |
| 点击已受理 → 管理页停用 → 尝试提交 | `rejected`，`reason=page_disabled`。A 的草稿仍为「先核对回归范围。」。已打开的入口收回。 |
| 点击 → 草稿提交成功 → 停用 → 成功回执到达 | 原动作仍为 `appended`。新增段落保留，迟到的回执只反映原结果。 |
| 停用 → 再次启用并打开 → 旧窗口动作到达 | `rejected`，`reason=page_instance_expired`。旧动作不能使用新实例。新点击另有动作 ID。 |
| 点击指向 A → 切换至 B 后再切回 A → 尝试提交 | `rejected`，`reason=conversation_changed`。A、B 的原草稿均保留。 |

停用先发生的回执示例。

```json
{
  "actionId": "draft-action-02",
  "page": {
    "installationId": "11111111111111111111111111111111",
    "fingerprint": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "pageId": "overview"
  },
  "conversationId": "conversation-a",
  "status": "rejected",
  "reason": "page_disabled"
}
```

## 验收与分工

| 核对项 | 可观察的结果 |
| --- | --- |
| 现有清单兼容 | 上面的包用现有离线入口识别为 `page/overview`，状态为 `declared-only`。旧版纯 Skill 或 MCP 包仍可从原入口使用。 |
| 按需挂载 | 安装后看得到声明，启用后能找到入口，打开时才创建实例。样例无需登录、联网、启动包进程或访问项目目录。 |
| 权限与草稿 | 未授权动作、改用其他包或页面身份、会话切换及只读目标均被拒绝。存储失败只在确认未写入时给出拒绝。结果无法核对时保留同一动作身份并显示待核对。 |
| 停用与换版 | 新调用和迟到交接都按实时状态判断。停用再启用、换版及同内容重装后，旧实例仍然无效。另一个同名包及同包已授权的 MCP、Skill 按各自开关继续使用。 |
| 出错回退 | 模板版本不支持或描述校验失败时，管理页给出不可用原因。同包已核准的其他贡献仍可使用。 |

本稿为 48 的纯数据页提供字段、版本和回执草案。贡献目录和替换以 46 的接口为准，包内图标和宿主槽位继续由 47、49 承接。草稿动作接入已有草稿写入方，会话正文同步、工作间文件入口和代码页宿主各有自己的接口。正式发布前由 48 的负责方核对声明命名、模板支持矩阵和停用与草稿提交的定序。 [既有分工与稳定条件](../.scratch/plugin-app-shell/host-readiness.md) · [待对齐的宿主契约](../.scratch/plugin-app-shell/issues/04-real-application-host-contract.md)
