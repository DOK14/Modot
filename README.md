<div align="center">

<img src="docs/images/modot-mark.svg" alt="Modot" width="68" height="68" />

# Modot

<p align="center"><strong>简体中文</strong> · <a href="README.en.md">English</a></p>

**把对话、代码工作间、4D 架构图谱与 12 家官方/开源 CLI 装进同一个桌面工作台。**

*源码公开、本地优先、不绑定厂商的 AI 工程 Agent —— 看得清模型改了什么、花了哪些上下文，也随时能插手接管。*

<p>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Source--Available%201.1-ff7a1a?style=flat-square" alt="Modot Source-Available License 1.1" /></a>
  <img src="https://img.shields.io/badge/Platform-Windows%20x64%20%7C%20macOS-242433?style=flat-square" alt="Windows x64 and macOS" />
  <img src="https://img.shields.io/badge/CLI%20Hub-12%20Official%20%26%20OSS%20CLIs-ff7a1a?style=flat-square" alt="12 Official and Open-Source CLIs" />
  <img src="https://img.shields.io/badge/Providers-25%2B%20Official%20%26%20Local-242433?style=flat-square" alt="25+ Providers" />
  <img src="https://img.shields.io/badge/Protocol-MCP%20%7C%20Skills%20%7C%20Atlas%204D-242433?style=flat-square" alt="MCP Skills Atlas" />
</p>

<p>
  <a href="#版本选择与开源分支modot-cli-hub-现已开源">版本与分支</a> ·
  <a href="#核心特性">核心特性</a> ·
  <a href="#4-modot-cli-hub12-家官方开源-cli-统一总控">CLI Hub</a> ·
  <a href="#实测工程表现">实测成绩</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#架构与二次开发">架构与扩展</a>
</p>

**Modot CLI Hub（现已本仓开源 · 12 家官方/开源 CLI 集群总控）**：[源码分支 `clihub` (Win)](https://github.com/DOK14/Modot/tree/clihub) · [`clihub-macos` (Mac)](https://github.com/DOK14/Modot/tree/clihub-macos) · [下载 v1.1.16 · Windows x64](https://github.com/DOK14/Modot/releases/download/clihub-v1.1.16/Modot-CLI-Hub-1.1.16-x64-Setup.exe) · [SHA256](https://github.com/DOK14/Modot/releases/download/clihub-v1.1.16/SHA256SUMS.txt)

**Modot Harness（纯净独立工作台 · 本仓默认分支）**：[源码分支 `master` (Win)](https://github.com/DOK14/Modot/tree/master) · [`macos` (Mac)](https://github.com/DOK14/Modot/tree/macos) · [下载 v1.1.4 · Windows x64](https://github.com/DOK14/Modot/releases/download/v1.1.4/Modot-1.1.4-x64-Setup.exe) · [SHA256](https://github.com/DOK14/Modot/releases/download/v1.1.4/SHA256SUMS.txt)

<br />

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/readme-hero-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="docs/images/readme-hero-light.png" />
  <img src="docs/images/readme-hero-dark.png" alt="Modot CLI Hub 桌面工作台主界面与多 CLI 浮层面板" width="100%" />
</picture>

</div>

---

## 版本选择与开源分支（Modot CLI Hub 现已开源）

> **更新说明**：此前仅提供闭源安装包的 **Modot CLI Hub** 现已**直接在本仓库全面公开源码**（`clihub` 与 `clihub-macos` 分支），与 Modot Harness 统一采用 [Modot Source-Available License 1.1](LICENSE)。

本仓库按平台与版本维护 4 条主干分支，两者共享同一套代码工作间、4D 架构图谱、内置浏览器与本地优先架构：

| 对比维度 | **Modot CLI Hub（现已本仓开源）** | **Modot Harness（纯净标准版）** |
| :--- | :--- | :--- |
| **源码分支** | Windows：[`clihub`](https://github.com/DOK14/Modot/tree/clihub) · macOS：[`clihub-macos`](https://github.com/DOK14/Modot/tree/clihub-macos) | Windows：[`master`](https://github.com/DOK14/Modot/tree/master) · macOS：[`macos`](https://github.com/DOK14/Modot/tree/macos) |
| **源码与许可** | 本仓库完整源码公开（[Modot Source-Available License 1.1](LICENSE)），安装包与校验码同仓托管于 Releases | 本仓库完整源码公开（[Modot Source-Available License 1.1](LICENSE)），支持个人非商业、组织内部自用与上游 PR |
| **核心能力** | 包含 Harness 全套工作台能力 + **12 家官方/开源 CLI 集群编排**（Codex / AGY / WorkBuddy / Grok / Claude Code / Cursor / Gemini / Copilot / Kimi / Qwen / OpenCode / Qoder，纯原生子进程托管，零凭据接触） | 独立 Agent 工作台：25+ 官方 API（含 OpenAI `/responses`、Gemini `v1beta` 与 Anthropic `/messages`）与本地模型、代码工作间、4D 架构图谱、内置浏览器、双树记忆、Skill / MCP / 副核心 |
| **多引擎协同** | 会话内热切 CLI 与 API、按模型真实规则适配推理强度、侧栏多 CLI 浮层总控与筛选、双向协议审批卡、一句话多路 Worktree 并行、5 小时/周剩余额度看板、团队排班、暖池驾驶舱与 Modot Local MCP 反向赋能 | 主核心 + 视觉/图谱专项副核心 + 子 Agent 委派 |
| **最新安装包** | **[Modot CLI Hub v1.1.16（Windows x64）](https://github.com/DOK14/Modot/releases/tag/clihub-v1.1.16)**（已内置全部 12 家 CLI、逐模型推理强度、多 CLI 浮层交互与现代 API 协议） | **[Modot Harness v1.1.4（Windows x64）](https://github.com/DOK14/Modot/releases/tag/v1.1.4)** |

---

## 为什么做 Modot？

用 AI 写真实工程代码，最常卡住的往往不是模型不够聪明，而是工具本身把人关在黑盒里：

- **黑框 CLI 看不清全貌**：改了十几个文件，还得反复切回 IDE 看 Diff、找调用链、翻终端日志。
- **上下文与压缩像盲盒**：聊到一半突然“失忆”，不知道哪段对话被静默摘要掉了，也不知道真正发给模型的是什么。
- **单模型与单订阅总有短板**：代码推理强的模型未必擅长精准读图或低成本梳理全仓架构，各家订阅又被锁死在各自的终端里，切模型、传上下文繁琐得像换工位。

**Modot 想把控制权还给开发者** —— 以原生桌面体验把**对话、代码工作间、4D 架构图谱、白盒上下文、25+ 模型 API 与 12 家官方/开源 CLI 编排**拧成一条流畅的工作流。会话记录和模型配置保存在本机，推理由你选定的本地或云端模型完成。Modot 开箱可用，也能从几行 Markdown 一直定制到主循环源码。

---

## 核心特性

### 1. 对话 × 代码工作间：同一份目录，所见即所改

不用在聊天客户端和编辑器之间来回切屏。在会话里选定本地项目文件夹（支持普通目录或独立 Git Worktree），切进**代码工作间**看到的正是 Agent 正在处理的那份文件 —— 左边文件树与变更 Diff，中间直接编辑，右边停靠主会话与运行输出。

- **运行中随时插话**：支持「等本步完成再插话 / 立即打断重审 / 等本轮结束发送」三档模式，发现模型走偏一秒拉回，告别干等死循环。
- **会话权限与双向审批卡**：按需要切换「请求批准 / 帮我批准 / 完全访问权限」，控制项目外操作和联网何时需要确认；外部 CLI 在「请求批准」档下执行命令或修改文件前也会实时弹出 Modot 原生审批卡片。
- **项目外文件直访与右键定位**：对话气泡自动识别项目内源码与项目外文件/目录，支持右键在资源管理器中定位或用默认应用打开安全数据与压缩包（可执行文件始终禁止自动运行）。

<p align="center">
  <img src="docs/images/readme-workroom.png" alt="Modot 代码工作间与停靠会话" width="100%" />
</p>

---

### 2. 原生 4D 架构图谱（Atlas）：看得懂，才敢合代码

Vibe Coding 最怕“代码能跑，但架构已经看不懂了”。Modot 内置 **4D 活体架构图谱**，直接基于代码静态分析与真实会话改动建图：

- **四层逐级钻取**：从 **4D 功能层 → 3D 结构层 → 2D 代码层 → 1D 函数符号** 顺着调用链一路点进源码。
- **Vibe Coding 改动追踪**：按轮次记录架构影响面与行为前后变化，不再靠人眼翻几百行 Diff 猜副作用。
- **副核心异步白话解读**：可单独指定低成本模型作为「图谱副核心」，在后台生成初学者也能看懂的模块与调用说明，不抢占主核心算力。

<p align="center">
  <img src="docs/images/readme-atlas.png" alt="Modot 原生 4D 架构图谱" width="100%" />
</p>

---

### 3. 多模型自由编排：现代协议全覆盖 + 30 家厂商真图标

Modot 不绑定任何单一模型或云端套餐，采用 **「主核心 + 专项副核心」** 架构，把擅长的事交给擅长的模型：

- **25+ 官方直连与本地服务预设（现代协议原生支持）**：原生支持 **OpenAI / Azure / xAI Responses API（`/responses`，兼容 GPT-6 / GPT-5.4+）**、**Google Gemini `v1beta`** 与 **Anthropic 原生 Messages API（`/messages`，含 Adaptive Thinking 与 Prompt Caching）**，覆盖 DeepSeek、xAI Grok、Google Gemini、Anthropic Claude、OpenAI、智谱 GLM、Kimi、通义千问、豆包、MiniMax、Perplexity、OpenRouter、Mistral、Groq、Ollama、LM Studio 等；内置流式断流静默续写防重答机制、30 家厂商官方矢量图标与 `Ctrl+K` 全能命令面板，切模型像切标签页一样顺手。
- **主核心 + 副核心协同**：默认 **L0 主核心**独立负责日常对话、编码与执行；按需挂载独立选模的专项**副核心 / 任务核心** —— 如 **视觉核心**（精确读图、选图与复核）、**图谱副核心**（后台异步生成 4D 架构白话解读，不打扰主任务），或按契约扩展你自己的专项副核心。
- **API / 外部 CLI 统一热切与实时额度**：在输入框底部一键在「Modot API」与「外部 CLI」双栏间热切，实时读取模型上下文窗口、逐模型合法推理强度与 5 小时/周剩余额度。

<p align="center">
  <img src="docs/images/readme-models.png" alt="Modot API 与外部 CLI 统一模型切换器（含推理强度与实时额度看板）" width="100%" />
</p>

---

### 4. Modot CLI Hub：12 家官方/开源 CLI 统一总控

在 [`clihub`](https://github.com/DOK14/Modot/tree/clihub) / [`clihub-macos`](https://github.com/DOK14/Modot/tree/clihub-macos) 分支中，Modot 化身为多引擎 CLI 总控台 —— 让不同家的订阅在同一个工作间、Diff 审查与共享记忆里协作：

- **内置 12 家官方/开源 CLI + 自定义 CLI 扩展**：
  - **核心 4 家**：**Codex CLI**（OpenAI，按模型动态透传 `low ~ max / ultra / persistent`）、**AGY CLI**（Google Antigravity，模型族联动档位 + `--effort none..max`）、**WorkBuddy / CodeBuddy CLI**（腾讯，`minimal ~ max`）、**Grok Build CLI**（xAI，`low ~ xhigh` + 额度查询）
  - **第一梯队**：**Claude Code**（Anthropic，`low ~ max` + 常驻暖池）、**Cursor CLI**（`agent` / `cursor-agent`）、**Gemini CLI**（Google 开源版，`minimal ~ high`）、**GitHub Copilot CLI**（`low ~ max`）
  - **第二梯队**：**Kimi Code CLI**（月之暗面，`off / low ~ max`）、**Qwen Code CLI**（阿里通义，`low ~ max`）、**OpenCode CLI**（开源模型无关，`minimal ~ max` + 零污染环境变量注入）、**Qoder CLI**（阿里，原 iFlow 官方继任）
- **按各家模型真实规则适配推理强度**：全引擎支持「跟随 CLI 默认」不强行覆盖，切模型时自动按真实能力过滤合法档位，杜绝静默降档或参数冲突。
- **面向多 CLI 的高密度清爽交互**：侧栏底部收起态固定为单行彩色状态点簇 + 就绪计数，展开为 340px 独立浮层面板（不挤占侧栏与顶栏、完整展示名称与余量、未安装 CLI 自动折叠为紧凑网格）；设置页与切换器支持 `已安装 / 未安装 / 全部` 分段筛选与搜索，装满 12+ 家 CLI 依然顺手。
- **合规零凭据接触 & 本机会话只读挂接**：纯原生子进程托管，100% 复用官方 CLI 本机登录态，绝不读取、复制或代理任何订阅凭据；支持只读扫描并挂接本机官方历史会话，在 Modot 里无缝续聊。
- **Modot Local MCP 反向赋能 & 暖池驾驶舱**：运行时自动向外部 CLI 注入 Modot 独门能力（桌面操控 Computer Use、内置浏览器、4D 图谱、双树记忆、插件与多引擎子会话派单）；AGY / Codex / WorkBuddy / Claude Code 支持会话级常驻暖进程，二轮追问毫秒级响应。

<p align="center">
  <img src="docs/images/readme-clihub.png" alt="Modot CLI Hub 外部 CLI 设置页：12 家 CLI 筛选、推理强度配置与实时环形额度看板" width="100%" />
</p>

---

### 5. 白盒上下文、双树记忆与开放扩展

| 能力 | Modot 的做法 |
| --- | --- |
| **白盒上下文与证据回溯** | 实时展示系统提示词、双树记忆、工具定义、附件与历史索引的 token 占比；按真实压力触发可回取检查点整理，原文与工具回执随时可查，拒绝悄悄丢信息。 |
| **双树透明记忆** | 区分**会话私有记忆、项目约定、跨项目习惯**，所记即所见、随时可编辑删除；也可替换为你自己的记忆存储实现。 |
| **Markdown Skill & MCP 工具** | 用几行 Markdown 就能沉淀固定工作流（Skill），通过标准 MCP 协议接入外部工具，还能按页面协议给工作台扩展独立插件应用页。 |
| **子 Agent、副核心与定时任务** | 把耗时调研委派给沿用主模型的独立子 Agent，把读图、图谱解读等专项交给独立选模的副核心 / 任务核心，把周期性巡检交给内置定时任务。 |
| **本地优先桌面质感与应用内更新** | 深浅双主题、总控树形侧栏（按项目/按引擎分组）、Win11 Mica / macOS 原生质感、离线内置 Noto Sans SC Variable 与 Inter 字体、中英双语即时切换，以及零服务器应用内检查更新（SHA-256 强校验、CLI Hub 与 Harness 频道严格隔离）。 |

---

## 实测工程表现

我们更相信可复现的工程成绩单，而不是宣传口号。在 Windows 本机 20 分钟限时对照评测中（覆盖 **SWE-bench-Live Windows**、**Aider Polyglot**、**Terminal-Bench 2.1**、**SWE-bench Pro** 与 **Princeton HAL Mini** 共 10 个公开评分入口）：

| 对比维度 | Modot（默认 L0 + DeepSeek Flash） | Codex CLI（GPT-6.2 Sol `max`） |
| --- | :---: | :---: |
| **10 个评分入口独立通过 / 正常交付** | **9 / 10** | 9 / 10 |
| **双方正常交付的 9 组配对总用时** | **2,972.67 秒（7/9 更快，−21.3%）** | 3,778.37 秒 |
| **同 9 组配对公开 API 折算成本** | **\$0.46（低约 8.7×）** | \$3.96 |
| **Terminal-Bench 2.1 · G-code 转写** | **7 次专项诊断取得官方评分 2/2** | — |

> 完整测试条件、逐题耗时与 token 明细、原始脱敏 JSON 以及复跑脚本见 **[Modot 工程评测成绩单](docs/benchmarks/modot-engineering-scorecard.md)**。

### 同一任务的桌面内存占用

在同一台 Windows 11 上，三款桌面客户端在逐字节相同的 626 个文件工程副本里修复同一个生成文件。独立核验确认三者都只改了这一个文件，`verify.cmd` 退出码都从 **1 → 0**。

| 桌面客户端 | 刚启动 | 打开工程 | 执行任务 |
| --- | ---: | ---: | ---: |
| Modot Preview `.1` | 143.1 / 146.2 | 166.9 / 170.3 | **249.1 / 275.2** |
| Codex | 558.2 / 1,628.4 | 1,105.4 / 1,110.0 | 1,340.0 / 1,481.2 |
| WorkBuddy | 1,184.6 / 1,189.5 | 822.3 / 825.8 | 1,405.8 / 1,518.3 |

> 数值是整个应用进程树私有工作集的 **中位数 / 采样峰值**（MiB）。每个客户端各跑一次，所用模型、已加载的账号内容和审批设置各不相同。测量窗口和全部 320 个采样点见 **[桌面内存完整实验](docs/benchmarks/matched-desktop-memory.md)** · [原始采样](docs/benchmarks/matched-desktop-memory.json)。

---

## 快速开始

### 安装包下载与源码分支切换

- **Modot CLI Hub（12 家官方/开源 CLI 编排 + 实时额度看板）**：
  - **Windows 安装包**：下载并运行 **[Modot CLI Hub v1.1.16 安装包](https://github.com/DOK14/Modot/releases/download/clihub-v1.1.16/Modot-CLI-Hub-1.1.16-x64-Setup.exe)**（[SHA256](https://github.com/DOK14/Modot/releases/download/clihub-v1.1.16/SHA256SUMS.txt) · [发布说明](https://github.com/DOK14/Modot/releases/tag/clihub-v1.1.16)），已完整内置 12 家 CLI、逐模型推理强度、多 CLI 浮层面板与应用内检查更新（**设置 → 常规 → 版本与更新**）；
  - **macOS / 源码运行**：克隆仓库后切换 `git checkout clihub-macos`（macOS）或 `git checkout clihub`（Windows）。
- **Modot Harness（纯净独立工作台）**：下载并运行 [Modot Harness v1.1.4 安装包](https://github.com/DOK14/Modot/releases/download/v1.1.4/Modot-1.1.4-x64-Setup.exe)，或直接从 `master`（Windows）/ `macos`（macOS）源码运行。

覆盖升级前关闭正在运行的 Modot，安装后原有项目、会话和设置完整保留。核对文件或从源码运行时见 [安装说明](docs/install.md)。

### 3 步上手

1. **连接模型（或免填 Key 直连本机官方 CLI）**：
   - **Modot CLI Hub 用户**：若本机已登录任意官方/开源 CLI（Codex / AGY / WorkBuddy / Grok / Claude Code / Cursor / Gemini / Copilot / Kimi / Qwen / OpenCode / Qoder），启动后左下角单行状态条会自动探测并汇总就绪数量，点击浮层即可查看余量、切号或挂接本机会话，**免填 API Key 直接开跑**；
   - **自备 API / Modot Harness 用户**：打开左下角 **设置 → 供应商与 API Key**，选一家常用服务（DeepSeek / Gemini / OpenAI / Anthropic / 本地模型等）填好 Key，拉取模型并设为默认模型。
2. **绑定项目**：点 **新聊天**，选择一个本地代码目录（普通目录即可，Git 仓库自动解锁 Diff 与 Worktree）。
3. **发第一句任务**：试试输入：
   > `找到这个项目的启动入口，梳理它调用的核心模块并附上文件路径，先只读。`

   然后点左侧 **工作间** 直接核对源码，或点 **图谱** 查看整仓 4D 架构调用链。

<details>
<summary><strong>源码运行和独立预览数据</strong></summary>

- 从源码运行需要 CPython 3.13（兼容 3.10+）和 Node.js 22.12+（推荐 24）。源码预览默认使用单独的数据目录，具体命令见 [安装说明](docs/install.md#run-from-source)。

</details>

---

## 1 分钟写你的第一个 Skill

Skill 是一份普通的 Markdown 文件，用来把你的团队规范或个人习惯教给 Agent。以仓库自带的发布说明技能 `outline` 为例：

1. 复制样例包 [examples/plugin-catalog/legacy-skill/](examples/plugin-catalog/legacy-skill/)，打开其中的 [`skills/outline/SKILL.md`](examples/plugin-catalog/legacy-skill/skills/outline/SKILL.md)，保留头部名称与描述，把正文分组改成你喜欢的发布说明模板。
2. 在 Modot 左侧栏进入 **插件管理 → 安装插件**，选中刚才的副本目录，确认安装后打开 **启用技能**。
3. 在对话输入框点 **`+`**（或在技能详情页点 **加入当前草稿**），补上本轮改动即可按你的固定结构输出。

---

## 架构与二次开发

Electron 桌面壳通过本地 IPC 桥接 Python 后端服务；L0 主循环、外部 CLI 引擎薄适配层、代码工作间、4D 图谱、双树记忆与插件运行时共享统一的权限、授权与证据回执底座：

```mermaid
flowchart LR
    UI["Electron 桌面工作台<br/>对话 · 工作间 · 4D 图谱 · Ctrl+K"] <-->|IPC / Local HTTP| Core["Python L0 执行核心 & CLI Hub 总控"]
    Core -->|受权限门控| Repo["项目目录 / Git Worktree"]
    Core <-->|原生子进程 + Local MCP| CLIs["12 家官方/开源 CLI<br/>Codex · AGY · Claude · Cursor · Kimi 等"]
    UI -->|实时同步同一检出| Repo
    Atlas["4D 架构图谱 & 副核心"] -->|静态分析 + 轮次影响面| Repo
    Memory["双树透明记忆"] -->|按作用域注入| Core
    Plugins["Skill · MCP · 插件应用 · 子 Agent / 视觉核心"] <-->|按需加载与委派回执| Core
```

### 按目标找文档与源码

| 你想定制什么 | 设计与接口约定 | 从这里动手 |
| --- | --- | --- |
| **默认 Agent（L0）** · 调整主循环、工具集或上下文策略 | [模块与源码入口](docs/modules.md#各模块如何自定义) | [主循环](loop/loop.py) |
| **CLI Hub 外部引擎适配器** · 接入新 CLI 或调整推理强度规则 | [CLI Hub 分支 `clihub`](https://github.com/DOK14/Modot/tree/clihub/loop/engines) | `loop/engines/`（12 家薄适配器 + `GenericCliAdapter`） |
| **Skill 与 MCP 工具** · 写 Markdown 方法或接入可调用工具 | [接口与最小示例](docs/protocols.md) | [接入工具](docs/develop-a-tool.md) · [便笺插件](examples/plugin-catalog/studio-v1/) |
| **代码工作间和插件应用** · 扩展编辑器或新增独立工作台页面 | [工作间和会话](docs/modules.md#工作间和会话) · [插件页面协议](docs/contracts/plugin-data-page-v1.schema.json) | [页面样例](examples/plugin-catalog/studio-v1/data-pages/overview.json) |
| **记忆系统** · 定制记忆存储位置与作用范围 | [记忆怎么自定义](docs/modules.md#记忆怎么自定义) | [会话便签](examples/memory-notes/) |
| **子 Agent** · 沿用父核心模型委派独立耗时工作 | [委派插件契约](docs/worker-plugin-contract.md) | [官方参考插件](docs/official-worker-examples.md) |
| **副核心 / 任务核心** · 为视觉、图谱或专项能力指定独立模型 | [任务核心选模](docs/adr/0004-task-cores-use-user-selected-models.md) | [视觉核心预设](examples/worker-vision/README.md) |

---

## 许可证与致谢

- 本仓库公开的 **Modot Harness**（`master` / `macos`）与 **Modot CLI Hub**（`clihub` / `clihub-macos`）源码及对应官方安装包均统一适用 **[Modot Source-Available License 1.1](LICENSE)**：个人非商业使用、组织（含营利企业）内部员工自用以及向上游贡献非商业改进（PR）免费；**对外发布/分发任何衍生版本或安装包（无论收费还是免费）、销售转售、商业捆绑/托管服务，以及用作第三方 API 中转/号池包装或灰色用途，均须事先取得著作权人书面授权（著作权人保留批准或直接拒绝的权利）**。此前的历史版本许可仅对相应历史版本有效。[中文译文](LICENSE.zh-CN.md) · [历史 MIT 声明](docs/licenses/previous-modot-mit.txt)
- 离线内置字体（Noto Sans SC Variable、Inter Variable，SIL OFL 1.1）、厂商矢量图标（`@lobehub/icons-static-svg`）及其他开源组件授权声明见 **[第三方声明](desktop/THIRD_PARTY.md)**。
