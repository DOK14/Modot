# 用「简剪」演示人和 Agent 共用一条时间轴

用户打开「简剪」，把播放头移到第 5 秒，让 Agent 在那里分割选中的镜头。剪完后人和 Agent 可以接着编辑同一条时间轴，还可以单独装一个画参考线的插件。以下是协议推演，时间轴、适配器和回执均使用样例数据。现有 Modot 校验器能识别第一个清单里的页面声明，后面的剪辑动作和槽位是待实现的接口。[应用底座协议草案](../application-foundation-proposal.md)

## 这个应用提供什么

第三方作者可以用现有的包根 `plugin.json` 声明入口。当前校验结果应为 `page/timeline`、`declared-only`。[现有离线校验器](../../desktop/renderer-v2/tools/validate_plugin_manifest.py)

```json
{
  "name": "simple-cut",
  "version": "0.1.0",
  "description": "查看时间轴并分割一个片段。",
  "extensions": {
    "modot.catalog-preview": {
      "version": 1,
      "packageKey": "example.simple-cut",
      "pages": ["timeline"]
    }
  }
}
```

下表和后续 JSON 描述拟议的接口。下面这份应用描述用于评审，正式清单键和传输格式由页面与槽位宿主确定。`entryPage` 引用同一安装清单的页面，`adapterContract` 指向宿主已核对、能够打开真实文档的适配器。

```json
{
  "appId": "cut",
  "entryPage": "timeline",
  "adapterContract": "example.timeline/1",
  "documentKind": "timeline",
  "tools": [
    {"id": "timeline.read", "effect": "read"},
    {"id": "clip.split", "effect": "write"}
  ],
  "slots": [
    {"id": "guides", "accepts": "example.frame-guides/1"}
  ]
}
```

| 接口 | 输入 | 结果 |
| --- | --- | --- |
| `timeline.read` | 宿主提供本次有效的 `bindingId`，按调用方核对文档读权限。 | 返回文档 ID、修订、帧率、轨道、锁定状态和片段范围。样例仅共享剪辑元数据，原始媒体字节和磁盘路径留在应用。 |
| `clip.split` | 包内工具参数为 `clipId` 和整数 `atFrame`。宿主随调用绑定原文档、`expectedRevision`、`operationId` 及用户对这笔写入的批准。 | 在未锁定轨道上分割一个片段，返回真实的前后修订、左右片段 ID 和切点。用户在界面点「分割」也经过此处的原生剪辑操作，使用自己的权限。 |
| `guides` | 可选数据槽位，读取已绑定插件提供的 `frames` 整数数组。 | 在这些时间轴帧上绘制参考线。参考线只属于视图，安装或停用插件都不产生剪辑修订。 |

用户启用应用并打开时，宿主检查 `example.timeline/1` 有可用实现，应用才加载时间轴。样例中用户选择项目 `p1` 下的时间轴 `tl1`，在会话 `chat1` 明确共享这条时间轴，宿主为本次选择建立 `b1`。人工窗口和 Agent 都解析到剪辑引擎里的 `tl1`。应用提供画布和剪辑引擎，底座负责传递经过核对的绑定及调用身份。

## 成功走一遍

**1. 人选中镜头，并交给 Agent。** 画面采用固定帧率 25 fps，第 0 帧为起点，5 秒对应时间轴第 125 帧。以下范围均含起点、不含终点。为便于核算，素材也是 25 fps，片段按原速播放。一条轨道上只有一个 10 秒镜头。

```json
{
  "documentId": "tl1",
  "documentRevision": "r7",
  "fps": {"numerator": 25, "denominator": 1},
  "tracks": [
    {"id": "v1", "locked": false, "clips": [
      {"id": "c1", "sourceId": "s1", "range": [0, 250], "sourceRange": [1000, 1250]}
    ]}
  ]
}
```

用户在画布选中 `c1`，点击「把选区交给会话」，保存的是 `tl1 / r7 / c1 / 第 125 帧` 这个选区快照。Agent 用 `timeline.read` 读回 `tl1@r7`。即使用户随后拖动播放头，Agent 仍以这次交接的位置提议「在 00:05 分割 c1，保留前后两段，素材不变」。

**2. 用户批准这一次分割。** 界面显示时间轴、对象、帧和依据的修订。只有获准写入这个文档且用户确认了这次修改，宿主才把下面这笔操作交给引擎。示例中的绑定和操作 ID 均由宿主提供。

```json
{
  "tool": "clip.split",
  "bindingId": "b1",
  "operationId": "edit-01",
  "expectedRevision": "r7",
  "arguments": {"clipId": "c1", "atFrame": 125}
}
```

**3. 引擎完成剪切，两边读回同一结果。** 引擎在一个提交中核对修订、轨道锁和切点，保存新时间轴及操作记录。左片保留 `c1`，右片取得引擎分配的 `c2`。两片仍引用同一素材。

```json
{
  "operationId": "edit-01",
  "bindingId": "b1",
  "documentId": "tl1",
  "status": "applied",
  "beforeRevision": "r7",
  "afterRevision": "r8",
  "result": {"leftClipId": "c1", "rightClipId": "c2", "atFrame": 125}
}
```

| 实际读回 `tl1@r8` | 时间轴范围（帧） | 素材 `s1` 范围（帧） |
| --- | --- | --- |
| 左片 `c1` | [0, 125) | [1000, 1125) |
| 右片 `c2` | [125, 250) | [1125, 1250) |

人的画布刷新后出现两个片段，Agent 再读也得到上表。总时长仍是 250 帧。用户接着在第 200 帧手工分割右片，引擎提交 `r9`。Agent 下次读取同一绑定时能看到三段。再次查询 `edit-01` 仍显示那次写入到 `r8` 的事实。

## 如果人先动了剪刀

从原来的 `r7` 重新推演。Agent 读到 `c1` 后，用户先在第 100 帧手工分割。时间轴变为 `r8`，`c1` 只覆盖 [0, 100)，另一个片段 `cH` 覆盖 [100, 250)。即使用户已经批准 Agent 先前的提议，提交时的修订也已过期。引擎给这次尝试如下回执。

```json
{
  "operationId": "edit-01",
  "bindingId": "b1",
  "documentId": "tl1",
  "status": "rejected",
  "reason": "revision_conflict",
  "expectedRevision": "r7",
  "currentRevision": "r8"
}
```

画布保留人的两段。Agent 重读后才知道第 125 帧落在 `cH`，可以向用户显示新的目标。用户确认后，以新操作 `edit-02` 和 `r8` 分割 `cH`，得到 [0, 100)、[100, 125)、[125, 250)。只替换版本号或沿用旧批准都会丢掉用户对操作目标的控制。

## 挂一个应用自己的插件

「剪辑参考线」作为独立插件安装。下面是它给槽位的贡献描述，和上面的应用描述一样属于草案。作者表达想挂入哪个槽位，实际安装和绑定由管理页核对。

```json
{
  "packageKey": "example.cut-guides",
  "contributionId": "guide-at-125",
  "target": {"packageKey": "example.simple-cut", "appId": "cut", "slotId": "guides"},
  "contract": "example.frame-guides/1",
  "data": {"frames": [125]}
}
```

1. 用户为项目 `p1` 启用该贡献。管理页让用户选择实际的「简剪」安装，核对宿主公开的 `guides` 接受 `example.frame-guides/1`。若只有不兼容版本就显示原因，若有多个同名候选则须选择具体安装。
2. 管理页返回绑定回执。举例用 `H/FH`、`E/FE` 分别简记宿主和扩展的安装 ID 与内容指纹。回执 `s1-guides` 记录宿主 `H/FH/cut/guides`、贡献 `E/FE/guide-at-125`、项目 `p1`、契约 `example.frame-guides/1` 和状态 `bound`。
3. 简剪读取有效绑定，在第 125 帧画一条参考线。帧超出文档范围时略过该线。扩展只提交显示数据，Agent 仍只发现应用原有的两个工具。如果以后扩展提供分析工具，应用须显式公开该贡献，工具发现结果要能追到原扩展，调用另按范围授权。
4. 停用参考线插件后，参考线消失，片段、修订和两个剪辑工具都保留。停用简剪后，`b1` 和依附简剪的槽位失效。重新打开要创建新绑定并复核插件兼容性。工程、原素材和已经完成的剪切都保留。

## 需要用真实引擎复验的边界

| 场景 | 预期可观察结果 |
| --- | --- |
| 只有文档读取权，或用户拒绝分割 | `timeline.read` 仍可按原授权读取。写请求在提交前受拒，文档版本不变。 |
| 切在片段起点或终点，轨道已锁，有尚未提交的人工拖动 | 区间端点返回 `invalid_cut`，锁定返回 `track_locked`。若引擎暂不能安全合并正在拖动的编辑，则返回 `document_busy`，保留人的编辑。 |
| 切换到另一条同名时间轴再切回，或在另一个未授权会话使用 `b1` | 旧选择返回 `binding_expired`，跨会话访问受拒。两条时间轴均无这次写入。 |
| 两次发送相同操作，或拿相同 ID 改了帧号 | 原请求只提交一次，授权内可查回原结果。改参数返回 `operation_conflict`。 |
| 应用停用与剪切竞争 | 停用先生效，新写入受拒。引擎先提交，原回执仍属于该文档。停用再启用也不能让旧请求继续执行。 |
| 引擎在剪切后回包前断线 | 先记为 `unconfirmed`。用原 ID 核对到 `applied` 后刷新视图。暂时无法核对时保留待核对状态，避免多剪一次。 |

交互宿主验收时，应从真实安装打开时间轴，用人工画布和 Agent 分别读回片段 ID、帧范围、修订，再实测并发、断线和撤回。现有页面目录的离线校验覆盖清单识别，这些编辑行为需要选定剪辑引擎后单独验收。[应用底座接口与待验证项](../application-foundation-proposal.md) · [页面和槽位的现有分工](../../.scratch/plugin-app-shell/host-readiness.md)
