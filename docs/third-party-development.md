# 第三方开发与验证指南

如果只想把 Modot 用在自己的工作上，可以从插件管理选一个现成的包。如果想做自己的版本，先选下面最接近的例子。每一节都写明从哪里开始改、Modot 和你的实现各管什么，以及做完以后应该观察到什么。

| 想做的事 | 从哪里起步 | 当前接入方式 |
| --- | --- | --- |
| 换一种记工作重点的方式 | [会话便签](#选择记忆的落点) | 已有记忆实现可选。全新的存储实现要改宿主源码。 |
| 做代码编辑器或另一款专业应用 | [代码工作间与同级应用](#代码工作间与同级应用) | 代码工作间可运行。第三方页面可登记，通用交互页面和应用内插件槽位有协议草案。 |
| 给助手一种方法或一个能执行的工具 | [工具与技能](#给助手加工具或技能) | 包内 Skill 和已适配的 MCP 服务可安装、按需启用。 |
| 把一项独立工作交给专门的子 Agent | [自制兼容性复查子 Agent](#做一个自己的子-agent) | 第三方包可使用已实现的 `modot.worker/1-draft` 契约。 |
| 重新设计整个 Agent 的工作方式 | [默认助手与主循环](#修改默认助手和主循环) | 可从源码改造。通用的第三方主循环加载接口尚待定义。 |

下面的命令从仓库根目录运行，Python 使用安装了项目依赖的解释器。第一次准备环境可按[源码启动说明](../desktop/WORKBENCH.md#源码启动)操作。只验证清单和运行下面的固定输入测试，无需配置付费模型。

## 所有扩展都沿用的约定

**包负责说明自己提供什么，Modot 负责决定这一次可以用什么。** 安装先预览内容，再按指纹核对。实际调用要能定位到具体安装、版本和包内贡献。两个同名包可以并存。用户独立启用需要的能力，新启用的能力从下一轮进入会话，停用会撤回仍在使用的旧权限。[包管理和授权](../loop/plugins.py) · [各类贡献的字段](plugin-application-proposal.md)

做自己的应用时至少要答得出三个问题。人和 Agent 操作的是哪份文档？调用方获得了哪些读写权限？哪一份记录能证明修改确实发生？把同一套设计接到别的软件时，也应先把这三件事接到那个软件的真实文档、权限和结果上。[共同设计约定](adr/0002-default-l0-and-extension-contracts.md) · [各底座接口现状](extension-contract-status.md)

## 选择记忆的落点

**从会话便签开始。** 复制[便签样包](../examples/memory-notes/)，改包名和描述，保留 `plugin.json` 里的 `"memoryProvider": {"adapter": "session-notes"}`。在插件管理安装它，再到“记忆实现”选用。便签负责存放当前对话的笔记，默认记忆树还支持把适用的约定采纳到项目或用户习惯。选择哪些内容进入模型请求、核对其来源和访问范围，由宿主负责。[便签实现](../loop/memory_notes.py) · [默认记忆的作用范围](memory-default-baseline.md)

**如果要设计自己的存储格式，** 参照 `NotesAdapter` 在宿主源码中实现能力声明、读取视图、写入和请求材料，再通过 `register_adapter` 注册，并适配包声明的校验。当前包只识别 `session-notes`。一次写入应能区分已保存（`saved`）、确定未保存（`not_saved`）和待核对（`unknown`），以免断线后重复写笔记。[实现选择与撤回](../loop/memory_providers.py) · [记忆契约](memory-providers.md)

**试自己的版本。** 在会话 A 存一条独有的便签「导出要保留旧格式」，在 A 重开应能读回，在会话 B 不应出现。切回默认树再切回来，A 的原便签仍在。停用后再尝试用原来的写入权限保存，新内容应被拒绝，已有记录保留。若改变了记忆怎么被使用，还要查看下一次模型请求实际带入了哪些条目。[对应的回归用例](../tools/test_memory_providers.py)

```powershell
python -B -m unittest -q tools.test_memory_providers
```

## 代码工作间与同级应用

**复刻代码工作间。** 先做“打开正确的文件”。用 `GET /api/v2/workroom?conversationId=…` 取得允许访问的代码根和 `scopeRevision`。再向 `POST /api/v2/workroom/open` 提交同一 `conversationId`、所选 `resourceId` 和原修订。返回的 `workspaceId` 才交给文件编辑器。只按项目打开时可改传 `projectId`。人工打开目录和 Agent 获得写权限各自核对。[工作间接口与对象](workroom-architecture.md) · [工作台数据定义](../harness/workbench-v2.schema.json)

在临时项目和独立工作树里各放一份同名、内容不同的文件。切换会话后，人工界面和 Agent 应读到同一份内容。取得根目录后撤掉权限，再用旧修订请求打开，应返回 `workroom_changed`，不能打开另一个目录。这个试验比只检查能不能显示文件树更能发现串项目的问题。[项目绑定测试](../tools/test_project_workroom.py)

```powershell
python -B -m unittest -q tools.test_project_workroom
```

**复刻其他专业应用。** 先挑一个人会亲手做的动作，再让 Agent 经工具完成同一个动作。剪辑的最小例子只需要一个画布、读取时间轴和分割镜头两个工具。用原生时间轴 ID 定位文档，写入时核对原修订和这次授权，持久保存操作结果供两边回读。参考线插件只往画布上画线，停用应只移除那条线。第三方工具可以先接入已有 MCP 通道，编辑页面与槽位要有对应的宿主适配。[同级应用协议](application-foundation-proposal.md) · [完整时间轴样例](examples/video-timeline.md)

| 验证到哪一步 | 具体怎么试 | 怎样算通过 |
| --- | --- | --- |
| 今天能跑的页面声明 | 把样例首段 JSON 保存为独立目录中的 `plugin.json`，运行下节的清单校验器，参数换成该目录。 | 看到 `page/timeline` 和 `declared-only`。这个结果只证明宿主认出了声明。 |
| 自己已有编辑器或引擎 | 在 25 fps 的 250 帧镜头中，让 Agent 在第 125 帧分割。再用人工画布和 Agent 分别读回。 | 两边的片段 ID 和修订一致，范围分别为 [0, 125) 和 [125, 250)，素材未改写。 |
| 并发、停用和恢复 | 人先在第 100 帧分割，再提交 Agent 的旧请求。另一次在提交后、回包前断线。 | 旧修订被拒绝，人的修改保留。断线后按原操作 ID 查结果。停用应用后旧绑定失效，已剪好的片段仍在。 |

仅需介绍文字和“加入会话草稿”的应用，可从更小的[纯数据页样例](plugin-application-proposal.md)开始。交互式编辑器需要真实引擎才可执行表中的后两项。

## 给助手加工具或技能

如果只是告诉助手按哪些步骤检查，可以复制[清单技能样包](../examples/plugin-catalog/legacy-skill/)并改写 `SKILL.md`。如果要让它读取或执行真实动作，可从[便笺工具包](../examples/plugin-catalog/studio-v1/)复制 `mcp.json` 和包内入口。样例的 `read_note` 接收空参数并返回固定文字。工具由宿主发现，真实调用还核对服务、工具描述和当前授权。可能写入的工具要单独开写权限，并按次批准。包也可提供观察型 Hook 或数据型上下文，字段和已支持的事件见[扩展契约清单](extension-contract-status.md)。

```powershell
python -B desktop/renderer-v2/tools/validate_plugin_manifest.py --json examples/plugin-catalog/studio-v1
python -B -m unittest -q tools.test_plugin_entry_slimming
python -B desktop/renderer-v2/tools/test_validate_plugin_manifest.py CatalogChecks.test_all_samples_and_immutable_identity CatalogChecks.test_real_install_revisions_removal_and_restore
```

**试自己的工具。** 在自己的副本里把工具返回的文字换成一句可辨认的话，再以该目录运行校验器并从插件管理安装。在包详情启用 MCP，打开新一轮会话，让助手读取便笺。宿主先经 `inspect_plugin_tools` 发现 `read_note`，再用返回的工具描述指纹调用 `call_plugin_tool`。检查原始结果是否包含你换的那句话。停用后再试，旧授权应被拒绝。同包页面仍能被列出。Windows 上还可以运行这个参考用例，它会启动本地隔离服务，真正读回样包里的文字。[样包与校验器说明](../examples/plugin-catalog/README.md)

```powershell
python -B desktop/renderer-v2/tools/test_validate_plugin_manifest.py CatalogChecks.test_read_only_mcp_in_actual_host
```

## 做一个自己的子 Agent

下面把现有探路者改成“旧接口复查助手”。它只读指定调用方，交回证据和未验证项。PowerShell 会新建一个临时目录保存你的版本，仓库里的参考包可以继续用来对照。

```powershell
$sample = Join-Path ([IO.Path]::GetTempPath()) ("modot-compat-" + [guid]::NewGuid().ToString("N"))
Copy-Item -LiteralPath "examples/worker-scout" -Destination $sample -Recurse
$manifestPath = Join-Path $sample "plugin.json"
$manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
$manifest.name = "compat-review"
$manifest.description = "核对旧接口兼容性的只读助手。"
$manifest.workers[0].name = "check-callers"
$manifest.workers[0].description = "查哪些调用方还在使用旧接口。"
$manifest.workers[0].method = "只读指定调用方。每项结论附文件位置和所见版本，把缺少证据的问题放进 unknowns。"
[IO.File]::WriteAllText($manifestPath, ($manifest | ConvertTo-Json -Depth 32), [Text.UTF8Encoding]::new($false))
python -B desktop/renderer-v2/tools/validate_plugin_manifest.py --json $sample
```

**检查自己的声明和样例。** 校验器应返回包 `compat-review` 和已识别的 `worker/check-callers`。同目录的 `example.json` 有一组输入和预期输出。继续用下段命令对照自己这份包的输入输出格式。以后修改格式时也修改样例。

```powershell
@'
import json
import sys
from pathlib import Path
from loop.worker_contract import declarations, validate

folder = Path(sys.argv[1])
manifest = json.loads((folder / "plugin.json").read_text(encoding="utf-8"))
worker, = declarations(manifest["workers"])
sample = json.loads((folder / "example.json").read_text(encoding="utf-8"))
validate(sample["input"], worker["inputSchema"])
validate(sample["output"], worker["outputSchema"])
print("OK", worker["name"])
'@ | python -B - $sample
```

**委派一次真实任务。** 从插件管理选择 `$sample` 指向的目录，安装、启用“子 Agent 贡献”。准备两个可分别授权的测试代码目录，每个放一个调用方，一处显式使用旧格式，另一处使用默认值。在新一轮会话请主助手把这两个目录交给复查助手。父方从 `inspect_worker_plugins` 取得实际 worker 身份，再经 `delegate_plugin_worker` 委派。插件声明的方法只进入被委派的子助手，它有自己的历史和授权。

**检查成果。** 子助手用 `submit_worker_result` 提交，父方经 `manage_plugin_worker` 读回。核对 `findings` 中的文件、位置和版本是否与测试项目吻合。只授权其中一个目录再发起新委派，另一个目录的情况应列为未知。相同委派请求键重试应指向原委派。某次子运行结束却没有提交成果时，查询会显示 `not_submitted`。[委派契约与字段](worker-plugin-contract.md) · [生命周期与回执样例](official-worker-examples.md)

这个子 Agent 沿用父核心的主模型配置。为视觉专项扩展编写任务核心时，可在贡献中声明 `modelRole: "vision"`。宿主使用用户选择的视觉核心模型执行，父核心继续使用它的主模型配置。[任务核心预设](../examples/worker-vision/README.md) · [清单校验](../loop/worker_contract.py)

```powershell
python -B -m unittest -q tools.test_worker_examples tools.test_worker_plugins
```

## 修改默认助手和主循环

默认 L0 是随附的单助手工作方式。只需换模型时，在设置里选模型档案即可。若要换掉整套预设，可在自己的源码版本里沿这条路径动手。

| 想改变什么 | 从哪里改 | 用什么判断改对了 |
| --- | --- | --- |
| 默认给助手哪些工具 | 原生入口装配执行者，执行者注册默认工具和按需打开的工具组。[原生入口](../loop/native_entry.py) · [工具注册](../loop/executor_core.py) | 用空白会话查看实际暴露的工具。停用扩展后仍可完成原来的普通任务。 |
| 每轮读到哪些资料 | 分别提供任务、记忆和插件材料，保留每段来源和范围。[请求材料组装](../loop/prompt_fragments.py) | 检查模型请求记录。当前授权的材料出现，另一会话的私有内容没有进入请求。 |
| 何时调用工具、何时停下或续接 | 从 `NativeEntry.run` 进入主循环，观察模型回复、工具结果和保存的会话状态。[主循环](../loop/loop.py) · [默认 L0 基线](l0-baseline.md) | 用固定模型回复走完一轮，再试中断后续接。对照真实工具动作、最终回复和已保存的状态。 |

改动默认界面时，可从[桌面应用入口](../desktop/renderer-v2/src/App.tsx)找到预设应用和页面的装配位置。若同时改了桌面与后端交换的数据，在源码根目录核对共用的数据定义。下面两条命令分别覆盖入口行为和生成的接口文件。

```powershell
python -B -m unittest -q tools.test_native_entry.NativeEntryTests
python tools/generate_workbench_protocol.py --check
```

## 比较设计效果

现有回归测试验证 Modot 附带的参考实现。评价你自己的版本时，用同一份输入各跑一次原版和改版，保留两份实际结果。涉及模型表现时，固定模型、任务、权限和初始数据，重复若干次并保留失败样本。如果比较的正是两个模型，就固定其余条件。下表给出可以直接用来评判的任务。

| 想验证的改进 | 固定的任务 | 最值得记录的结果 |
| --- | --- | --- |
| 记忆是否减少重复交代 | 在项目 A 采纳一条兼容约定，开新会话修改相关功能，再到无关项目 B 做另一项任务。 | A 的实际请求是否带入约定，交付是否遵守它，B 是否隔离，用户重述了几次。 |
| 应用工具是否提高效率 | 同一条时间轴分别由人手动和人加 Agent 在指定帧分割，各复验一次冲突。 | 先比片段、帧范围和素材是否正确，再比人工操作次数、需返工次数和总用时。 |
| 子 Agent 是否分担了有价值的工作 | 用同一组已知调用方分别让主助手独立处理、再委派给自制子 Agent。 | 已知调用方找对几个，漏报或误报几个，引用能否回查，主助手采纳了什么。 |
| 主循环优化是否值得保留 | 让两个版本在同一份干净工程上完成相同修改，用同一套外部测试检查交付。 | 先记交付通过与失败项，再记总用时、模型 token 用量和人工接手次数。 |

保留代码版本、样例输入、预期结果、实际回执及评分依据，另一位开发者就能复查你看到的差别。模型调用成功或运行正常结束，只记录执行情况。最终是否做对，要回到文件、时间轴或已知答案上核对。[项目评测说明](../bench/README.md)
