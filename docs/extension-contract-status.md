# Modot 五个底座的扩展契约现状

本文记录 2026-11-19 核对的本地工作树，提交基点为 `accdf33f`，含未提交改动。可用能力以正常入口、运行时校验和已有测试为依据。架构决策记录已选定的方向，`v2` 和 `version: 1` 标识当前接口的数据格式。底座的共同要求是默认 L0 开箱可用，扩展复用同一套身份、授权、注册、上下文、存储和事实回执。[工作间归属](adr/0001-project-workroom.md) · [默认 L0 与扩展](adr/0002-default-l0-and-extension-contracts.md) · [原生 L0 与大核](adr/0003-native-l0-workers-and-public-plugin-contract.md) · [工作台 v2 Schema](../harness/workbench-v2.schema.json)

| 底座 | 今天可以用什么 | 仍待确定的接口 |
| --- | --- | --- |
| 默认 Agent / L0 | 模型、会话执行方式、预算和权限配置，按需发现工具及读取 Skill | 外部执行驱动的可替换入口与生命周期 |
| 项目工作间 | 项目与检出目录绑定，文件、命令预设、隔离检查、测试场景和证据回读 | 编辑器宿主、运行环境及沙箱的替换契约 |
| 记忆树 | 默认树、宿主内便签实现与关闭选项，按来源和范围选择、维护记忆 | 第三方记忆实现的注册、能力和数据契约 |
| 插件应用与宿主内扩展 | 通用安装管理、Skill、MCP、观察型 Hook、数据贡献，以及 GitHub 宿主适配页 | 第三方页面与宿主内槽位的加载、授权和生命周期 |
| 可定制大核 | 公开的 `modot.worker/1-draft`，支持声明、委派、续接、取消与结构化成果 | 草案升级与兼容承诺，跨宿主适配 |

## 共同插件入口

- **发现和生命周期。** `/api/v2/plugins` 下已有预览、安装、安装目录、开关、替换和卸载入口。预览对包内文件计算指纹，安装复查指纹后保留副本，组件默认停用。设置核对 `expectedRevision`，替换还核对稳定的 `requestId` 与新包指纹。每轮捕获启用组件，调用时复查现行版本和开关。新启用从下一轮获得授权，撤销或修订变化使旧授权失效。贡献目录用快照游标分页，修订变化后需从首页重读。[管理路由](../loop/plugin_runtime.py) · [安装与授权](../loop/plugins.py) · [贡献目录](../loop/plugin_contributions.py)
- **清单格式按组件适配。** `plugin.json` 可声明 Modot 支持的通用组件，也可用 Agent Plugins `1.0.0` 清单版本。解析器识别 Codex、Claude、Cursor 清单及带 `dsh` 声明的包，兼容范围取决于各格式的组件和字段。DSH 原生运行时及各宿主专有能力还需要适配。通用包的开发说明分布在实际解析器、目录样例和各组件契约，完整的 Modot 包 Schema、各格式支持矩阵及升级兼容承诺仍待统一。[清单解析](../loop/plugin_packages.py) · [格式与兼容测试](../tools/test_plugin_packages.py) · [目录样例](../examples/plugin-catalog/README.md) · [大核声明 Schema](schemas/worker-plugin-v1.schema.json)
- **Skill。** 本机项目和用户目录可提供 `SKILL.md`，项目级同名优先。`load_skill` 按需读取本机正文并列出参考文件。包内 Skill 同样按索引发现，用 `read_plugin_skill` 或 `read_plugin_file` 读取已授权的文字材料。YAML 调用标记区分模型和人工入口，人工入口生成可编辑草稿，正文续页校对来源版本。带 `context`、`agent` 或 `hooks` 的 Skill 需要宿主适配。加载正文只带入方法和材料，脚本执行及资源访问仍走原工具授权。[本机 Skill](../loop/skills.py) · [插件 Skill](../loop/plugins.py) · [L0 中的加载入口](../loop/executor_core.py)
- **MCP。** 包清单可接入已适配的 HTTPS 或本机 HTTP 工具服务，以及隔离副本中的包内 Python stdio 服务。客户端以 `2025-06-18` 发起协议协商，支持 `tools/list` 和 `tools/call`。模型先通过 `inspect_plugin_tools` 获得目录，再用绑定包、服务、修订和工具声明的 `schema_hash` 调用。可能写入的工具需要独立开关和逐次人工批准。连接凭据由宿主按服务管理，GitHub 有账号连接和访问令牌入口。只读标记来自发布者，远端副作用由服务实现约束。资源和提示等其他 MCP 能力需另行适配。[HTTP 客户端](../loop/plugin_mcp.py) · [stdio 客户端](../loop/plugin_stdio.py) · [工具权限与版本核对](../loop/plugin_runtime.py) · [连接凭据](../loop/plugin_connections.py)
- **Hook 与上下文。** Hook 作为独立开关使用，已适配的事件包括 `SessionStart`、`UserPromptSubmit`、`PostToolUse`、`PreCompact` 和 `Stop`。包内 Python 脚本在隔离副本中运行，宿主留存观察输出。`runtimeFacts` 提供有归属的静态 JSON 声明。宿主在包的 Skill、MCP 或 Hook 启用后把声明作为插件资料带入请求。`contextStores` 提供带初值的任务级 JSON 状态，宿主按包、指纹、角色和任务注册读写工具，修改核对修订，撤权后旧句柄失效。`ContextHost.mount`、`ScopedRegistry` 和 `PromptFragments` 是宿主内部接入点，包可通过受限数据声明贡献上下文。可用样例包含任务便签。[Hook 实现](../loop/plugin_hooks.py) · [运行事实](../loop/runtime_facts.py) · [上下文插件](../loop/context_plugins.py) · [作用域注册](../loop/context_registry.py) · [请求片段](../loop/prompt_fragments.py) · [便签样例](../examples/context-notes/plugin.json)

## 默认 Agent / L0

- **用户可以配置运行。** 对话执行设置保存下一轮的方式、轮次和调用预算、上下文上限及大核续接方式。默认采用 `crew=l0`。模型档案支持选择端点、模型和容量配置，运行复用现有模型客户端。项目资源和 `ask`、`auto`、`full` 权限各自校验。运行沿用启动时权限上限和实时撤权，项目资源授权由宿主维护。[运行配置校验](../loop/execution_policy.py) · [模型设置](../loop/models.py) · [权限与审批](../loop/permissions.py) · [资源范围](../loop/projects.py)
- **当前执行接入点由宿主维护。** `bin/run-task.py` 为普通 L0 执行选择 `NativeEntry`，由它安装 `ExecutorCore` 并调用共同 loop。旧规划、测试等路径仍有内部实现。默认模型工具覆盖读码、编辑、普通检查和提问，工作间、插件和大核能力由 `use_tool_group` 按需显示，助手需要显式委派。声明可用能力的插件接入现有主循环。通用 loop、任意执行策略代码和权限策略的替换入口仍待定义。ADR 将更换执行驱动留到有第二种实现需求时，届时需核对启动、续接、停止、恢复和工具授权。[启动路径](../bin/run-task.py) · [原生入口](../loop/native_entry.py) · [工具分组](../loop/executor_core.py) · [默认 L0 决策](adr/0002-default-l0-and-extension-contracts.md)

## 项目工作间

代码工作间的卡片可以安装 VSIX 片段包和独立的 VS Code 测试扩展。片段直接进入编辑草稿。启用测试子插件后，Agent 可以申请运行项目里的测试文件，读取扩展报告的失败断言和位置。停用后旧工具授权失效，宿主按实际调用启停。其他 IDE 能力仍待分别接入。[编辑与片段](workroom-editor-extensions.md) · [应用工具接口与验证](application-testing.md)

- **项目与实际检出目录已接通。** `GET /api/v2/workroom` 解析一个会话或项目，返回代码根、`resourceId`、本地目录或工作树类型及 `scopeRevision`。`POST /api/v2/workroom/open` 复查选择后返回 `workspaceId` 给已有文件服务。工作间可以复用文件树、源码编辑、Git、进程及命令预设，实际写入校验文件或项目版本。`/api/v2/workspaces/{id}/presets` 保存名称和 `argv` 供人工重复运行。开目录只登记当前选定的路径，Agent 另用本轮资源和写入、执行授权。[项目工作间](../loop/project_workroom.py) · [桌面工作间](../desktop/renderer-v2/src/WorkroomPage.tsx) · [文件与运行路由](../loop/workbench.py) · [Agent 代码服务](../loop/code_service.py)
- **检查、环境和证据已有调用约定。** `run_project_check` 可接收命令或临时 Python。Windows 隔离检查使用 AppContainer，源码副本默认只读。可写副本需显式选择。直接在源目录运行并保存改动的路径还要核对权限档位、源版本和写入授权。选用 `workroom` 工具组后可保存版本化测试场景，通过 `scenario.id`、`scenario.version` 运行 Python 或命令配方。`environment_id` 选择已有准备目录或创建新目录，`review_test_environment` 可查看或释放它，普通检查无需配置。进程、操作、环境、源码版本和动作各自有身份。会话证据路由和 `read_action_evidence` 可按原动作回读已保留内容，`read_check_output` 可按原进程或操作分流或续页读取。回执保留退出码、输出和验证范围，任务验收另行判断。[检查授权](../loop/code_service.py) · [隔离执行](../loop/safe_executor.py) · [场景校验](../loop/test_workroom.py) · [准备环境](../loop/verification_workspace.py) · [后台检查](../loop/check_sessions.py) · [原始证据](../loop/evidence.py)
- **编辑器和运行环境仍由 Modot 装配。** 当前编辑器和执行器接在桌面前端和后端内。现有工作间 HTTP 接口及本轮 Agent 工具为宿主集成提供了文件、运行和证据边界。要让 Theia、VSIX 宿主或其他沙箱成为可安装、可替换的实现，还缺接入与能力协商、实际目录和权限映射、进程停止及证据回收、扩展卸载后归属清理。ADR 优先复用现有编辑器生态，并要求逐项验证扩展能在宿主实际运行。[编辑器调用方](../desktop/renderer-v2/src/WorkroomPage.tsx) · [宿主执行入口](../loop/workbench.py) · [工作间决策](adr/0001-project-workroom.md) · [扩展边界](adr/0002-default-l0-and-extension-contracts.md)

## 记忆树

- **可选择一个现有记忆实现。** 默认记忆树支持会话采集、项目和用户习惯候选升格、来源及版本回查。宿主根据会话、项目、资料授权和记忆读写范围选出实际带入的节点。`/api/v2/plugins/memory` 支持选择一个提供方、关闭记忆及卸载或恢复内置树。切换保留原数据，既有授权撤销即时生效，新的选择从下一轮进入模型。无提供方或旧提供方失效时，主任务继续，记忆操作返回不可用或写入状态，宿主保留原审查记录。[记忆管理](../loop/memory_service.py) · [请求选择](../loop/memory_runtime.py) · [提供方选择和租约](../loop/memory_providers.py) · [桌面选择入口](../desktop/renderer-v2/src/MemoryProviderControl.tsx)
- **第三方包目前可选内置适配器。** `memoryProvider` 只接受 `adapter: session-notes`，由宿主的 `NotesAdapter` 保存该安装内本会话的便签。便签复用有归属的存储和修订，能力限于会话内的读取、写入及维护。`register_adapter()` 供受信宿主代码注册工厂。外部实现的声明、执行位置、来源与授权、版本和冲突、撤权与迁移仍缺公开契约。默认树和便签切换的持续行为已有测试。[声明和注册](../loop/memory_providers.py) · [便签实现](../loop/memory_notes.py) · [样例清单](../examples/memory-notes/plugin.json) · [提供方测试](../tools/test_memory_providers.py)

## 插件应用与宿主内扩展

- **GitHub 是已登记的宿主适配应用。** 桌面构建显式注册 `githubPage`，用安装 ID 和指纹找到仍有效的安装。页面身份包含安装版本和包内页面 ID。主题图、连接状态和向草稿交接的模板由桌面适配器提供，MCP 开关控制会话工具。包的安装页、应用入口和连接可用性各有状态。[应用注册](../desktop/renderer-v2/src/useDesktopApplications.ts) · [安装绑定](../desktop/renderer-v2/src/pluginApplications.ts) · [GitHub 适配页](../desktop/renderer-v2/src/githubIntegration.ts)
- **第三方目录声明已有可验证格式。** `extensions.modot.catalog-preview` 版本 `1` 支持点分 `packageKey` 和包内 `pages` ID，安装目录公开来源、贡献及修订。声明的页面返回 `declared-only`、`page_host_unavailable`，可在管理页查看。`packageKey` 由发布者填写，实际安装身份由宿主指纹核对。样例验证同名包、页面 ID、安装替换和目录续页冲突。[目录声明与状态](../loop/plugin_contributions.py) · [桌面目录展示](../desktop/renderer-v2/src/PluginManagementShell.tsx) · [样例清单](../examples/plugin-catalog/studio-v1/plugin.json) · [目录测试](../desktop/renderer-v2/tools/test_validate_plugin_manifest.py)
- **第三方页面与槽位尚待公布运行契约。** 页面需要入口或描述格式、安全读取图标和页面资产、隔离与宿主能力授权、挂载和卸载、版本兼容及错误回执。宿主内扩展还需公开各应用有哪些槽位、槽位用途和支持的贡献、包版本与槽位绑定以及撤销后的行为。现有宿主注册类型只由桌面构建调用，目录预览字段目前只覆盖身份和声明。[桌面实际注册](../desktop/renderer-v2/src/useDesktopApplications.ts) · [目录解析边界](../loop/plugin_contributions.py) · [应用与槽位术语](../GLOSSARY.md)

## 可定制大核

- **包可以声明当前可运行的公开草案。** `plugin.json.workers[]` 接受 `name`、`description`、`method`、`protocol`、`requires`、`optional`、`inputSchema` 和 `outputSchema`。`modot.worker/1-draft` 校验能力和有界 JSON Schema 子集，输入根必须是对象，运行时拒绝未知 Schema 关键字并校验实际输入和成果。`method` 随具体委派进入子实例。规划者与探路者是按相同清单入口安装的官方参考插件，第三方可用同一草案定义方法、参数、能力需求和成果结构。[公开契约](worker-plugin-contract.md) · [声明 Schema](schemas/worker-plugin-v1.schema.json) · [运行校验](../loop/worker_contract.py) · [规划者](../examples/worker-planner/plugin.json) · [探路者](../examples/worker-scout/plugin.json)
- **工具入口和授权已接通。** 大核贡献经 `workersEnabled` 独立启用。父实例用 `inspect_worker_plugins` 查已授权贡献，以返回的包 ID 和贡献名调用 `delegate_plugin_worker`，再用 `manage_plugin_worker` 查询、补充、续接、取消、读取或记处置。宿主用稳定请求键去重，并核对逻辑任务、要求版本、资源和当轮权限。大核共用原生 L0，持有独立会话与历史。只读报告使用显式交付的资源，代码委派还需原资源的写权限、候选版本及隔离写入能力，执行检查还要具备相应声明和执行授权。子实例只接收选定输入与资源，递归委派和父方插件连接均不开放。[大核宿主](../loop/worker_plugins.py) · [子任务派发及能力校验](../loop/subtasks.py) · [宿主能力网关](../loop/agent_gateway.py)
- **成果可追溯，寿命可选择。** 子实例以 `submit_worker_result` 保存校验通过的版本化成果。宿主记录 `delegation_id`、本次 `operation_id`、子会话、运行和 `result_id`，分别保留成果已保存、通知进入请求、正文进入请求和父方处置的证据。无提交时返回 `not_submitted`。父运行默认采用 `parent-run`，可显式选择手动回收或受限的自动唤醒。唤醒校验父运行终态、逻辑任务和要求版本、权限与配置，并让已排队的用户输入优先。能力声明、回执、恢复及同一逻辑任务的跨运行行为已有测试。稳定版本的兼容和升级约定、在其他宿主上对应的授权及持久化语义仍待确认。[大核寿命和送达](../loop/worker_plugins.py) · [寿命测试](../tools/test_worker_lifetime.py) · [契约测试](../tools/test_worker_plugins.py) · [样例注册测试](../tools/test_worker_examples.py)

## 待定接口的先后

1. **先厘清第三方页面和宿主内扩展。** 当前目录已经能回答有哪些声明，接下来需明确页面或槽位何时可用、宿主怎样给能力、失效后如何收回，并用一个外部样例走通从安装到绑定的流程。[贡献目录](../loop/plugin_contributions.py) · [现有宿主注册](../desktop/renderer-v2/src/useDesktopApplications.ts)
2. **再明确已运行草案的兼容承诺。** 把通用贡献的身份、修订和撤权行为列入兼容约定，并确认大核协议升级后如何读取旧委派、成果和取消状态。默认继续按需发现工具并显式派发。[插件修订与授权](../loop/plugins.py) · [大核草案](worker-plugin-contract.md)
3. **按实际替换需求提炼宿主接口。** 工作间先用已有文件、命令、隔离和证据边界评估替换实现。外部记忆提供方先验证来源和撤权，外部执行驱动先验证同一会话的启动、续接和停止。扩展按选择加载，普通任务可以只用内置 L0 和基础工具。[工作间决策](adr/0001-project-workroom.md) · [L0 扩展决策](adr/0002-default-l0-and-extension-contracts.md) · [默认工具分组](../loop/executor_core.py)
