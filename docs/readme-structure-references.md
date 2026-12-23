# Modot README 结构参考

2026-11-19 查阅四个开源项目的官方仓库 README。下文对 Modot 的编排是根据这些文档作出的建议，模块名称与职责沿用本仓库的术语和架构决策。[术语表](../GLOSSARY.md) · [工作间 ADR](adr/0001-project-workroom.md) · [默认 L0 与扩展 ADR](adr/0002-default-l0-and-extension-contracts.md)

## 同行怎样介绍模块

| 项目 | README 的实际组织 | 对 Modot 的启发 |
| --- | --- | --- |
| Cline | 开头按 CLI、桌面应用、VS Code、JetBrains 和 SDK 给出使用入口。随后用 Index 表列出产品职责、源码位置和变更记录，再展开编辑、运行命令和扩展等能力。 | 给第一次使用的人明确的入口。给想改代码的人一张能按职责找到实现的短表。[入口](https://github.com/cline/cline/blob/main/README.md#cli) · [Index](https://github.com/cline/cline/blob/main/README.md#index) |
| Agent Canvas（OpenHands 仓库） | 先介绍操作场景与 Quickstart，后用架构图及职责表交代前端、Agent Server 所在的 SDK、TypeScript 客户端和自动化服务。 | 先写用户如何使用界面，再讲桌面端、运行核心和扩展怎样衔接。职责表保留可以直接跳转的入口。[Quickstart](https://github.com/OpenHands/OpenHands/blob/main/README.md#quickstart) · [架构与仓库边界](https://github.com/OpenHands/OpenHands/blob/main/README.md#repository-boundaries) |
| VS Code | 分设 Code - OSS 仓库和 Visual Studio Code 发行版介绍。产品段给下载地址，贡献段给源码构建与开发流程，扩展段单独指向内置扩展目录。 | 源码启动、开发验证与发行入口各用对应文档，正文说清每个入口适合谁。[仓库与产品](https://github.com/microsoft/vscode/blob/main/README.md#the-repository) · [贡献指南入口](https://github.com/microsoft/vscode/blob/main/README.md#contributing) · [内置扩展](https://github.com/microsoft/vscode/blob/main/README.md#bundled-extensions) |
| Aider | 开篇定位为终端里的结对编程。功能按代码库地图、Git、测试等用户能理解的能力展开，每项附详细文档，随后给最短启动示例。 | 功能小节用一句动作和结果说明用途，读者需要细节时可以沿链接继续。[功能概览](https://github.com/Aider-AI/aider/blob/main/README.md#features) · [快速开始](https://github.com/Aider-AI/aider/blob/main/README.md#getting-started) |

## Modot README 的建议顺序

根 README 从一项日常编码工作开始，再按四种选择介绍记忆、应用、大核和源码定制。准备复刻的读者可以从相应段落进入第三方指南，查协议、样例和验证方法。[当前 README](../README.md) · [第三方开发与验证指南](third-party-development.md)

| 章节 | 建议写入的内容 |
| --- | --- |
| Modot | 说明轻量预设能直接完成哪些日常开发工作，以及可以按需增加哪些能力。用一项代码改动串起 Agent 执行、工作间接手与复跑测试。[桌面工作台](../desktop/WORKBENCH.md) · [工作间架构](workroom-architecture.md) |
| 快速开始 | 给出一条源码启动路径，列出依赖、工作目录和首次打开会话的步骤。平台与安装包信息链接到对应构建或发行记录。[源码启动](../desktop/WORKBENCH.md#源码启动) · [桌面启动脚本](../desktop/package.json) |
| 你可以怎样定制 | 用工作笔记解释记忆，用代码和视频样例说明应用中的协作，用任务单解释大核，再给出调整主循环的源码入口。[同级应用协议](application-foundation-proposal.md) · [大核样例](third-party-development.md#做一个自己的子-agent) |
| 架构与源码 | 展示会话工作、检出目录、记忆、插件和大核的关系，并给出按模块查找实现的入口。[架构一览](architecture-overview.md) · [大核 ADR](adr/0003-native-l0-workers-and-public-plugin-contract.md) |
| 开发与文档 | 提供构建验证、术语、扩展开发和样例入口。当前状态链接到注明范围的验证记录，历史演进链接到版本历史。[构建与验证](../desktop/WORKBENCH.md#构建与验证) · [大核插件契约](worker-plugin-contract.md) · [后端版本历史](backend-version-history.md) |

### 主要能力可以这样写

- **会话**。提出任务，补充要求，查看 Agent 的工具回执与运行结果。[L0 基线](l0-baseline.md#当前入口与边界) · [会话与权限](../desktop/WORKBENCH.md#会话与权限)
- **工作间**。在当前会话的实际检出目录里查看和编辑项目文件，运行测试或构建并查看输出。[工作间架构](workroom-architecture.md)
- **记忆树**。按来源和作用域组织可复用信息，在适用的后续会话中使用。[扩展架构](agent-extension-architecture.md) · [记忆提供方](memory-providers.md)
- **插件应用**。在独立应用页操作插件提供的服务，需要在会话中使用时再启用对应的工具或 Skill。[插件应用](plugin-applications.md)
- **可自定义的大核**。用插件定义任务方法和成果格式，按需委派给独立的 L0 实例。[大核插件契约](worker-plugin-contract.md) · [官方参考插件](official-worker-examples.md)

### 开发者怎样从源码表找到入口

同一个用户动作可能经过多个源码层。打开工作间时，用户看到会话绑定的检出目录。开发者可以从工作间页面查看发起的请求，再沿桌面桥接查到 Python 的项目绑定实现。[工作间页面](../desktop/renderer-v2/src/ProjectWorkroom.tsx) · [桌面桥接](../desktop/bridge-v2.cjs) · [项目工作间服务](../loop/project_workroom.py)

| 职责 | 源码入口 |
| --- | --- |
| Electron 外壳和前后端桥接 | [`desktop/main.js`](../desktop/main.js) · [`desktop/bridge-v2.cjs`](../desktop/bridge-v2.cjs) |
| 桌面界面 | [`desktop/renderer-v2/`](../desktop/renderer-v2/) |
| Python 服务入口和 Agent 运行核心 | [`bin/server.py`](../bin/server.py) · [`loop/executor_core.py`](../loop/executor_core.py) |
| 插件样例与验证 | [`examples/`](../examples/) · [构建与验证](../desktop/WORKBENCH.md#构建与验证) |
