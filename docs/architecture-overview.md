# Modot 架构一览

## 核心模块怎样配合

默认 L0 提供一套可独立处理代码任务的执行预设。工作间沿用会话所选的检出目录，记忆和插件按会话范围提供信息或能力。父核心可把耗时工作委派给子 Agent，也可以让任务核心用用户选的另一模型分担专项工作。身份、授权和操作回执由共同底座管理。 [默认 L0 与扩展 ADR](adr/0002-default-l0-and-extension-contracts.md)

```mermaid
flowchart TD
    Chat["Agent 会话"] <-->|任务与回执| L0["默认 L0 执行者"]
    L0 -->|按授权操作| Checkout["会话的实际检出目录"]
    Room["项目工作间"] -->|打开同一目录| Checkout
    Memory["记忆树"] -->|按范围提供相关信息| L0
    Package["已安装插件包"] -->|按需启用工具和 Skill| L0
    Package -->|经桌面宿主适配| App["插件应用"]
    App -->|可将常用任务加入草稿| Chat
    Package -->|定义方法与成果格式| Worker["子 Agent 与任务核心"]
    L0 <-->|委派与成果| Worker
```

当工作间跟随当前会话时，两边从会话的资料范围找到同一份代码。打开工作间只登记现有目录，Agent 的读、写和执行授权仍由会话控制。运行检查后，可以回查实际源码版本、进程结果和原始输出，再决定是否接收交付。 [工作间架构](workroom-architecture.md) · [测试工作间](test-workroom.md)

记忆树携带来源和适用范围。Skill 提供任务方法及参考材料。应用页、工具和委派方法可以由同一插件包贡献，各项能力按需使用。 [记忆实现](memory-providers.md) · [插件应用](plugin-applications.md)

## 委派成果怎样接回主任务

用插件定义一类工作的任务方法、能力需求和输入输出格式。实际委派时，宿主为该任务启动独立的 L0 实例，保存各自的历史和当前授权。主执行者可继续处理自己的工作，并沿回执取回成果。 [委派插件契约](worker-plugin-contract.md)

```mermaid
sequenceDiagram
    participant P as 主执行者
    participant H as 委派服务
    participant W as 子 Agent 或任务核心

    P->>H: 提交目标和所需资料范围
    H-->>P: 返回委派回执
    H->>W: 按委派方法启动独立 L0 实例
    opt 有新增材料
        P->>H: 补充要求或资料
        H->>W: 投递给原委派
    end
    W->>H: 保存结构化成果
    H-->>P: 在后续请求中投递成果引用
    P->>H: 读取并记录如何处理成果
```

规划者和探路者的参考包展示了如何定义方法、限制资料范围并提交可核对的报告。 [参考包的安装与调用](official-worker-examples.md)

## 源码入口

Electron 界面经桌面桥接向本机 Python 服务发请求。Python 服务分发会话和工作间操作，运行核心保存事件、动作与检查回执。 [桌面桥接](../desktop/bridge-v2.cjs) · [本机服务](../bin/server.py) · [证据索引](../loop/evidence.py)

| 模块 | 从哪里读 |
| --- | --- |
| Agent 会话 | [会话页面](../desktop/renderer-v2/src/AgentHome.tsx) · [原生 L0 入口](../loop/native_entry.py) · [执行核心](../loop/executor_core.py) |
| 项目工作间 | [工作间页面](../desktop/renderer-v2/src/ProjectWorkroom.tsx) · [目录绑定](../loop/project_workroom.py) · [会话资料范围](../loop/projects.py) |
| 记忆系统 | [默认树服务](../loop/memory_service.py) · [记忆实现的选择和请求材料](../loop/memory_providers.py) |
| 插件应用与扩展 | [应用页面注册](../desktop/renderer-v2/src/pluginApplications.ts) · [插件登记](../loop/plugins.py) · [工具调用](../loop/plugin_runtime.py) |
| 子 Agent 与任务核心 | [委派发现和成果入口](../loop/worker_plugins.py) · [独立任务运行](../loop/subtasks.py) · [委派样例](official-worker-examples.md) |

各模块可直接配置的能力、已经能独立接入的贡献，以及待明确的接口见 [扩展契约现状](extension-contract-status.md)。
