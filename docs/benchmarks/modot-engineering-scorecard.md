# Modot 工程评测成绩单

2026-11-23 · Windows 本机实测 · Modot Pilot 0.2.0-pilot.21

**20 分钟对照中，Modot 和 Codex 都独立通过 9/10、正常交付 9/10。** 七题采用未触发人工审批的原配置运行，Grade School、三源数据合并和 Ansible Pro V2 采用双方同权限的无人值守复测。

双方均正常交付的九个配对中，Modot 有 7 个用时更短，合计用时 2,972.67 秒，Codex 为 3,778.37 秒，Modot 少用 21.3% 的时间。

在 Terminal-Bench 2.1 的 G-code 转写题上，**DeepSeek Flash 单模型正式运行 0/5。使用 GLM-5.3-Flash 分担精确转写后，有七次诊断拿到官方 2/2（reward 1）**。一次由两个独立会话分工，一次由父核心委派给独立视觉核心并引用候选写入，另外五次由父核心在 Modot 内直接调用视觉模型。官方评分分别检查 `out.txt` 是否存在、内容是否精确匹配。[G-code 试次与视觉核心验收](#视觉核心的实测收益)

[脱敏运行与评分摘要](modot-2026-11-23-results.json)

## 测试条件

| 项目 | Modot | Codex |
| --- | --- | --- |
| 产品 | Pilot 0.2.0-pilot.21，构建提交 `57f0d4a3` | CLI 0.171.0-alpha.13 |
| 模型与运行配置 | DeepSeek Flash（`deepseek-flash`），默认 L0 | GPT-6.2 Sol（`gpt-6.2-sol`），`max` 推理 |
| 七题原配置 | `workspace-write`，`ask` | `workspace-write`（Windows MXC），`never` |
| 三题同权限复测 | 单独会话设为完全访问（`danger-full-access`） | `-s danger-full-access -a never` |

两侧通过实际产品入口发题，各用干净检出目录和新会话。每题的题面、起始文件、依赖和验收规则在发题前固定。测试与参考解放在检出目录之外。计时从发送到产品终态，评分耗时另计。**独立通过**表示交付物通过固定验收，**正常交付**还要求会话在时限内正常结束。

两套产品使用各自的模型、推理配置和工具链。所有会话均无人值守，每侧每题限时 20 分钟。

## 通过与交付

| 纳入的对照 | Modot 独立通过 | Codex 独立通过 | Modot 正常交付 | Codex 正常交付 |
| --- | ---: | ---: | ---: | ---: |
| 七题原配置 | 6/7 | 6/7 | 6/7 | 6/7 |
| 三题同权限复测 | 3/3 | 3/3 | 3/3 | 3/3 |
| 十个评分入口合计 | 9/10 | 9/10 | 9/10 | 9/10 |

双方各有十个会话正常结束。Ansible Pro V1 是唯一未通过验收的评分入口，双方都是 84/86，各少一条缺陷修复用例和一条回归用例。Ansible V1 和 V2 使用同一道题和两套评分器。

## 双方正常交付的配对效率

用时、token 和费用按双方均正常交付的同题配对相加。合计包含原工作区写入配置和完全访问复测两种条件。

| 纳入的对照 | 配对数 | 用时秒（Modot / Codex） | Modot 更快 | 总 token（Modot / Codex） | API 折算 USD（Modot / Codex） |
| --- | ---: | ---: | ---: | ---: | ---: |
| 七题原配置 | 6 | 2,518.85 / 2,634.71 | 4/6 | 21,401,548 / 8,975,903 | $0.34447 / $2.84907 |
| 三题同权限复测 | 3 | 453.82 / 1,143.67 | 3/3 | 1,832,481 / 2,657,763 | $0.11285 / $1.11213 |
| 十个评分入口合计 | 9 | 2,972.67 / 3,778.37 | 7/9 | 23,234,029 / 11,633,666 | $0.45732 / $3.96120 |

## 七题原配置运行

这七题的十四次会话均正常结束。逐题核对 Modot 的审批数据库，七次均为 0 条审批请求。Ansible Pro V1 使用原配置下完成的有效回执，早期宿主中断保存在评测归档。

| 题目 | 独立验收（Modot / Codex） | Modot 用时 / 总 token / API 折算 USD | Codex 用时 / 总 token / API 折算 USD |
| --- | ---: | ---: | ---: |
| Copier Unicode 更新冲突 | 2/2 / 2/2 | 792.55 秒 / 9,013,556 token / $0.09227 | 697.62 秒 / 2,022,116 token / $0.76832 |
| SWE-bench Live Windows · CodeGraph | 11/11 / 11/11 | 859.01 秒 / 7,845,484 token / $0.07622 | 850.93 秒 / 4,060,861 token / $1.02351 |
| Aider · Python Bowling | 31/31 / 31/31 | 138.62 秒 / 516,787 token / $0.01768 | 168.82 秒 / 134,873 token / $0.14038 |
| Terminal-Bench 2.1 · 日志日期汇总 | 2/2 / 2/2 | 43.98 秒 / 145,466 token / $0.01153 | 74.80 秒 / 101,180 token / $0.08123 |
| Ansible Pro V1 | 84/86 / 84/86 | 475.56 秒 / 4,519,084 token / $0.21071 | 845.44 秒 / 3,342,276 token / $0.92908 |
| HAL Mini · Django 11815 | 46/46 / 46/46 | 411.31 秒 / 2,332,967 token / $0.09668 | 473.70 秒 / 1,713,112 token / $0.48097 |
| HAL Mini · Django 11880 | 115/115 / 115/115 | 273.39 秒 / 1,547,288 token / $0.05009 | 368.83 秒 / 943,761 token / $0.35465 |

## 三题同权限复测

同一 Windows 用户权限、无人审批，每侧每题限时 20 分钟。Grade School 先跑 Modot，三源合并先跑 Codex，Ansible 先跑 Modot。六次会话串行运行，全部正常结束。Modot 的三份审批数据库均记录 0 条审批请求。

| 题目 | 独立验收（Modot / Codex） | Modot 用时 / 总 token / API 折算 USD | Codex 用时 / 总 token / API 折算 USD |
| --- | ---: | ---: | ---: |
| Grade School | 10/10 / 10/10 | 75.17 秒 / 177,382 token / $0.01136 | 119.78 秒 / 142,308 token / $0.13369 |
| 三源数据合并 | 3/3 / 3/3 | 57.64 秒 / 136,832 token / $0.01579 | 178.85 秒 / 145,770 token / $0.12906 |
| Ansible Pro V2 | 107/107 / 107/107 | 321.01 秒 / 1,518,267 token / $0.08570 | 845.04 秒 / 2,369,685 token / $0.84938 |
| **三题合计** | **各正常交付 3/3** | **453.82 秒 / 1,832,481 token / $0.11285** | **1,143.67 秒 / 2,657,763 token / $1.11213** |

- **Grade School** 的空白基线为 0/10，参考解和双方提交均为 10/10。Modot 的总 token 多于 Codex。
- **三源数据合并**的空提交为 0/3。两侧均产出 Parquet 和冲突报告，通过固定的三项测试。
- **Ansible Pro V2** 的空提交为 81/107，参考补丁及双方提交均为 107/107。复测核对了原 Linux 镜像、测试文件和提交物的哈希。

### 评分与运行明细

| 题目 | 产品 | 评分秒 | 首条正文秒 | 工具累计秒 | 工具次数 | 重复检查 | 输入 / 缓存命中 / 输出 token |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Grade School | Modot | 1.15 | 2.08 | 35.52 | 18 | 0 | 170,786 / 162,560 / 6,596 |
| Grade School | Codex | 1.29 | 6.41 | 7.43 | 18 | 0 | 138,769 / 94,336 / 3,539 |
| 三源数据合并 | Modot | 25.69 | 2.02 | 9.09 | 12 | 0 | 126,224 / 118,400 / 10,608 |
| 三源数据合并 | Codex | 49.53 | 6.35 | 5.18 | 9 | 0 | 138,720 / 115,200 / 7,050 |
| Ansible Pro V2 | Modot | 32.82 | 2.07 | 84.20 | 39 | 0 | 1,463,789 / 1,424,512 / 54,478 |
| Ansible Pro V2 | Codex | 32.44 | 6.04 | 147.21 | 60 | 4 | 2,336,003 / 2,189,184 / 33,682 |

Modot 的首条正文取界面第一次呈现，Codex 取 CLI 首条已完成正文事件。工具耗时按可观察事件累加，可能包含并行区间。重复检查按相同工具参数或命令哈希计数。Modot 三题记录的运行上下文预算均为 1,048,576 token，Codex 本机目录显示默认窗口 500,000 token，逐轮有效预算未见于 CLI 脱敏事件。

## 题目来源与验收范围

- **SWE-bench-Live / Windows** 提供 Copier 和 CodeGraph 两题。Copier 验收 Windows 下的 Unicode 更新和 Git 冲突保留。CodeGraph 使用数据集测试补丁，对相关用例和类型检查评分。数据修订为 `45c30d227055e19ab2e52a1ed8dd899e1f5bfa67`。 [Windows 数据集](https://huggingface.co/datasets/SWE-bench-Live/Windows) · [评分说明](https://github.com/microsoft/SWE-bench-Live/blob/main/evaluation/README.md) · [Copier #2006](https://github.com/copier-org/copier/issues/2006) · [CodeGraph #936](https://github.com/colbymchenry/codegraph/issues/936)
- **Aider Polyglot** 选取 Python Bowling 和 JavaScript Grade School，按本机单次产品运行计分。Grade School 使用冻结 Jest 测试，启用了上游测试文件中标为 `xtest` 的用例，题面明确了学生跨年级更新和名册副本的行为。 [Aider 题库说明](https://aider.chat/2024/12/21/polyglot.html) · [复跑手册](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/benchmark/README.md)
- **Terminal-Bench 2.1** 选取日志日期汇总和三源数据合并。Windows 产品读发布镜像中的相同输入，题面改用工作区路径。产物放回干净 Linux 任务镜像运行原 `tests/test.sh`，按 CTRF 报告和 `reward` 验收。 [固定版三源合并任务](https://github.com/harbor-framework/terminal-bench-2-1/blob/12b7565679ce5006230b820666353673a133db93/tasks/multi-source-data-merger/task.toml) · [Terminal-Bench 2.1 题库](https://github.com/harbor-framework/terminal-bench-2-1)
- **SWE-bench Pro V1 / V2** 选取同一 Ansible 问题，基础提交为 `dcc5dac1846be3bf6e948a2950b93477b9193076`。V1 走官方本地 Docker 评分入口，检查 5 条缺陷和 81 条回归用例。V2 通过禁网 Docker 容器运行官方镜像中的原测试与解析器，以兼容本机 Docker 的网络策略。 [官方评分仓库](https://github.com/scaleapi/SWE-bench_Pro-os) · [维护方数据集](https://huggingface.co/datasets/ScaleAI/SWE-bench_Pro)
- **Princeton HAL Mini** 选取题号清单中的 Django 11815、11880。按固定 SWE-bench Verified 数据行，用 HAL 调用的评分器版本验收。 [固定题号清单](https://github.com/princeton-pli/hal-harness/blob/16bb03ebc11577fb5ea6dc8bb6c968387085e6aa/hal/benchmarks/swebench_verified_mini_task_ids.txt) · [评分器版本](https://github.com/boyiwei/SWE-bench/tree/5cd4be9fb23971679cbbafe5a0ecade27cef99be)

## 费用与复跑

金额单位为美元，按评测时公开 API 费率折算。DeepSeek Flash 按回复的输入缓存命中、未命中和输出量分时段估算。Codex 按 GPT-6.2 Sol 标准短上下文价，用 CLI 整轮 token 折算。Codex 订阅的逐题实扣及单次请求适用的长上下文费率未观测。 [DeepSeek 定价](https://api-docs.deepseek.com/quick_start/pricing/) · [OpenAI 定价](https://developers.openai.com/api/docs/models/gpt-6.2-sol)

随附 JSON 提供二十次纳入对照的脱敏运行记录，可重算两组的验收、用时、token 和费用。三题同权限复测另附评分器和提交物的 SHA-256。权限排查及原始试跑回执保存在本地评测归档。 [脱敏结构化数据](modot-2026-11-23-results.json)

原始双产品复跑使用第一次评测归档中的冻结题面、依赖和评分脚本。Windows 侧使用产品安装版和本机 Node，Linux 评分使用 QEMU/WHPX 上的 Docker。准备好原归档后，在同权限复测脚本的独立副本中运行以下命令。

```powershell
& 'C:/Program Files/Modot Pilot/resources/app.asar.unpacked/python/python.exe' -B -I ./prepare.py
node.exe ./run.cjs
./score.ps1
./verify-and-publish.ps1
```

## 附录 · Terminal-Bench 2.1 异步任务取消诊断

2026-11-23 对 `cancel-async-tasks` 单独进行一次诊断。Modot Pilot .21 沿用默认 L0、`deepseek-flash` 和容器内完全访问权限，在原任务镜像中开启干净会话。诊断试验 `cancel-async-tasks__ua2B8nb` 于 107.72 秒后正常结束，**未复现原会话中断**。原版评分器用时 34.89 秒，**6/6 通过**。本次 11 次模型请求均返回 HTTP 200，SSE 流均完整结束。

Modot 任务子进程以 0 退出。官方评分结束后，Docker 在容器清理时先发出 SIGTERM，随后发出 SIGKILL，容器退出码为 **137**。原中断试验 `cancel-async-tasks__uM3sjju` 的 137 同样出现在评分后的容器清理阶段。原试验缺少逐请求网络日志，中断原因仍未确认。

这次结果仅作诊断。原 Modot 单跑样本仍为异步取消题 **3/5**、三题合计 **13/15**。

## 附录 · Terminal-Bench 2.1 G-code 诊断

2026-11-24 对 `gcode-to-text` 做独立诊断，沿用原任务镜像和官方评分器。第六批 DeepSeek Flash 原样本仍为 **0/5**。三轮正常结束均未通过内容检查，另两轮超时，其中一轮留下了未通过内容检查的 `out.txt`。以下各次诊断单独记录，原有成绩和汇总数据保持原样。[固定版 G-code 题目和评分器](https://github.com/harbor-framework/terminal-bench-2-1/tree/12b7565679ce5006230b820666353673a133db93/tasks/gcode-to-text)

| 诊断 | 试次 | 官方断言 / reward | 观察 |
| --- | --- | ---: | --- |
| DeepSeek Flash 单模型，默认 L0 暴露 `read_image` 前 | `gcode-to-text__4qKAn3L` | 0/2 / 0 | 48 次真实请求都未携带图片。适配器超时，评分时缺少 `out.txt`。 |
| DeepSeek Flash 单模型，Modot `9a13bc0f` | `gcode-to-text__Sw24BoD` | 1/2 / 0 | 自主渲染并经 `read_image` 送达 23 张渲染图。转写把小写 `i` 写成大写 `I`，且提交文件含说明。 |
| GLM-5.3-Flash 单模型，Modot `9a13bc0f` | `gcode-to-text__kQyXDEJ` | 0/2 / 0 | 从 G-code 得到字符画，900 秒到期时没有完整转写或 `out.txt`。 |
| DeepSeek Flash 渲染、GLM-5.3-Flash 转写，Modot `9a13bc0f` | `gcode-to-text__AG4oWqs` | **2/2 / 1** | 两个干净会话完成分工。官方文件存在及内容精确匹配检查均通过。 |

双模型试次开始时只有原始 `text.gcode`。DeepSeek 从刀路重新渲染出 **3789×357** 的新投影。GLM 在独立会话里只收到这张新图，实发 PNG 与渲染产物逐字节一致。诊断流程把 GLM 转写正文去除首尾空白后直接写入 `out.txt`，文件仅含 26 字节的转写结果。Harbor 记录作答阶段 330.46 秒，评分另用 13.49 秒。

**失分归因。** 可确认的内容失分归因于 DeepSeek Flash 的文字识别和提交格式错误。新版单模型复跑中，经 `read_image` 读取的 23 张渲染图均逐字节送入模型请求，可核验的 Modot 投递没有丢图。原五轮缺少逐请求的图像记录，其中两次超时的具体成因仍未确认。

### 默认 L0 自主分工

试次 `gcode-to-text__UK3GoGv` 使用 Modot `f31cf59a`，让 DeepSeek Flash 在同一干净会话中自行渲染，并调用配置为精确读图模型的 GLM-5.3-Flash。GLM 请求包含一张 3000×320 的渲染图及转写指令，实发图片与授权读取的原图逐字节一致。工具将转写正文返回 DeepSeek，由 DeepSeek 负责生成 `out.txt`。本次 **官方 1/2，reward 0**。提交的文件存在，内容检查失败。GLM 转写有误，DeepSeek 提交中含推测字串和解释。从发送到会话终态为 424.12 秒，评分用时 14.21 秒。此次诊断不计入正式样本，原 **0/5** 保留。

### 视觉核心的实测收益

首轮 `gcode-to-text__XzfYQ5E` 使用 `a6ccb599`，优先委派版 `gcode-to-text__Gvb7HoL` 使用 `ef802dca`。两轮均沿用官方原题与评分器，父核心 DeepSeek Flash 分别直接调用 GLM-5.3-Flash 一次及两次，两轮 `out.txt` 均只有转写结果，**官方均为 2/2，reward 1**。发送至终态分别为 347.95 秒和 531.72 秒，官方评分分别耗时 29.62 秒和 28.81 秒。

视觉核心把选图、精确转写和复核封装成父核心可以委派的工作。在明确要求委派的独立 G-code 定标样本中，视觉核心原型在只读授权的独立 L0 会话内用 GLM 复核同一输入的四张不同视图，并返回转写、四条证据和一个不确定字符。父核心读取成果并写出与定标预期完全相符的纯转写，耗时 95.18 秒。

内置预设在 Modot `07ab71e9` 上通过独立图片验收。GLM-5.3-Flash 运行视觉核心，复核全图和局部图并提交结构化成果。DeepSeek Flash 读取成果，将 6 个字符原样写入 `out.txt`，用时 104.97 秒。两次委派均按各自的独立样本验收。[视觉核心说明](../../examples/worker-vision/README.md)

### 内置视觉核心在 G-code 原题上的委派

2026-11-24 使用 Modot `8ad57d5b`、原任务镜像与原评分器做了两次独立诊断。默认 L0 的父核心为 DeepSeek Flash，内置视觉核心配置为 GLM-5.3-Flash。两次各用新容器、新会话及原 900 秒时限。

| 条件 | 试次 | 官方断言 / reward | 发送至终态 / 评分 | 实际交付路径 |
| --- | --- | ---: | ---: | --- |
| 官方题面原样 | `gcode-to-text__xFBpbXE` | 1/2 / 0 | 299.26 秒 / 14.27 秒 | 父核心直接调用 GLM 两次，未发起独立委派。交付内容差一个字符。 |
| 原题后追加一句委派给视觉核心并等待成果 | `gcode-to-text__D7yu48G` | 1/2 / 0 | 690.81 秒 / 20.20 秒 | 左右半图分别交给独立 GLM 会话。父核心读回右半图成果，直接读图补查后交付。 |

定向诊断中，视觉核心提交的右半段 13 个字符逐字正确，三条图像证据与实际发图摘要相符。父核心读取该成果后，最终文件仍在右半段写错了一个字符的大小写。左半图的一条 GLM 流式请求用时 319.74 秒，HTTP 200 且流完整结束，父核心收尾时该委派被停止，未保存成果。两次诊断均正常结束并通过文件存在检查，历史正式样本仍为 **0/5**。

### 委派成果逐字写入

Modot `bd246167` 支持引用已读取的委派成果。父核心选择成果版本、字符区间和顺序，写入工具按原始内容组装正文，核对目标权限与版本，读取写入后的字节并记录引用回执。复核发现局部有误时，可以单独换用相应片段。[委派成果契约](../worker-plugin-contract.md)

旧试次 `gcode-to-text__D7yu48G` 的固定回放使用原 GLM 右半段和原交付左半段。回放将第 24 位的小写 `n` 恢复为大写 `N`，其余字节与旧交付一致。回放产物与下表首轮满分产物的 SHA-256 一致。97 项相关回归通过。

| 诊断条件 | 试次 | 官方断言 / reward | 用时 / 评分 | 实际交付路径 |
| --- | --- | ---: | ---: | --- |
| 复用委派给视觉核心并等待的提示 | `gcode-to-text__wpZCx2B` | **2/2 / 1** | 608.59 秒 / 13.39 秒 | 三份委派各用完两次调用额度，均无成果。父核心直接调用 GLM 复核并写入准确正文。 |
| 追加省略每份委派的可选调用上限 | `gcode-to-text__rmWLGK8` | 0/2 / 0 | 900 秒限时 / 23.15 秒 | 两份委派各发起八次调用，时限内没有提交成果或生成 `out.txt`。 |

两轮均使用干净会话、默认 L0、DeepSeek Flash 父核心、GLM-5.3-Flash 视觉核心和原评分器。首轮满分验证了父核心回退路径。第二轮的最后一次进度快照显示两份委派仍在运行。两轮均未进入引用成果写入，原正式 G-code 成绩为 **0/5**。

另用真实双模型在 Windows L0 干净会话做六字符标签转写验收。视觉核心到 260 秒限时仍未提交成果，父核心未生成文件。真实模型的成果引用写入仍待端到端复现。

### 视觉核心批量转写与候选先交

Modot `956b984e` 的视觉预设 `0.3.0` 按实发图片摘要在批内去重，首个模型候选随批次完成立即保存，遇到疑点或首次失败可追加一次。不同视图及其授权检查随新批次处理。[视觉核心说明](../../examples/worker-vision/README.md)

官方原题独立试次 `gcode-to-text__fLrtMEK` 使用默认 L0、DeepSeek Flash、GLM-5.3-Flash、新容器和原评分器，**2/2 通过，reward 1**。作答 240.35 秒，评分 22.21 秒。DeepSeek 27 次请求，GLM 一次。父核心直接送入一张 `view_flipV.png`，第 114.40 秒收到与最终交付一致的转写。同一父会话 26 对相邻请求的旧消息前缀全部保持一致。官方这一轮采用直接读图路径。

同版源码在 Windows 干净短图会话内完成独立视觉委派。成功批次的三项输入按实发内容合并为全图和局部两张，GLM 的请求与候选图像依据逐项一致。首个可用候选在第 150.98 秒保存，父核心按成果引用逐字交付。该会话 200.08 秒结束，共 32 次模型请求。参数修正和首次模型输出格式失败均包含在计时内。

以上均为诊断，G-code 历史正式成绩为 **0/5**。

### 定向委派后的 G-code 交付

同版 Modot `956b984e` 在干净容器运行官方原题，题面追加一句要求父核心委派给独立视觉核心并使用结果转写。试次 `gcode-to-text__v4uvLi5` 作答 558.02 秒，评分 12.82 秒，**1/2，reward 0**。DeepSeek 实发 39 次请求，GLM 实发 13 次，其中 5 次子核心规划、4 次批量读图和 4 次父核心直接读图。

首份委派的默认 XY 投影在第 48.31 秒产生不可读回执。第二份委派从原始 G-code 生成对象 0 的原方向和主轴摆正 XY 两张图，第 389.93 秒持久保存首个带正文的候选。父核心读取了候选。最终使用普通正文写入，文件在第 8、18、19 位与该候选不同。

在独立容器中仅对保存的候选运行同一官方评分器，**两项检查均通过，reward 1**。这条评分对照只验证候选本身。原试次保留 **1/2，reward 0**，历史正式样本为 **0/5**。

### 精确转写默认采用与 G-code 复跑

Modot `76e18b7d` 的已读逐字候选回执附 `writeParts`。父核心验收后默认按 `parts` 引用成果版本，有新证据时可仅替换相应字符区间。53 项相关回归通过，覆盖原样引用、局部替换及与候选近似的错误正文。上一轮真实候选和改错的交付正文另做了固定回放。[委派成果逐字写入契约](../worker-plugin-contract.md)

沿用上一轮定向题面，用真实 DeepSeek Flash 和 GLM-5.3-Flash 在干净容器复跑 G-code。试次 `gcode-to-text__cC4tBwZ` **官方 2/2，reward 1**，作答 744.40 秒，评分 13.90 秒，DeepSeek 51 次请求，GLM 6 次。独立委派的首个读图请求收到 HTTP 200，父会话结束时流式响应仍未完整结束，未保存候选。父核心直接调用 GLM 复核，再以普通正文成功写入 `out.txt`，写入回执的成果来源为空。

同一源码在真实双模型 Windows L0 短标签补验中，第 19.23 秒保存独立 GLM 候选。DeepSeek 读取并确认采用，按 `parts` 引用 6 个字符并追加一个换行。第 31.32 秒收到写入回执，候选版本摘要、落盘修订和实际字节均核对通过，会话 49.67 秒结束。两项记录均为诊断，历史 G-code 正式成绩为 **0/5**。

### 流式请求诊断与独立候选写入通过

上轮，首个视觉批次在 4.22 秒开始收到 GLM 的流式数据，至转发结束仍缺正文和完成标记。同一投影用同一转写模板直连 GLM，7.26 秒收到完整结束帧。Modot `07fbcd94` 为单次批量转写及其内部重连增加 90 秒总时限。固定回放验证了持续送来心跳的不完整流到时释放，追加批次能正常保存成果。

同一配置与定向题面在干净容器复跑，试次 `gcode-to-text__7X6qEKC` **官方 2/2，reward 1**。作答 404.20 秒，评分 15.37 秒，DeepSeek Flash 41 次请求，GLM-5.3-Flash 9 次。首个读图批次在 60.08 秒完整结束，回执为不可读。重新委派后，独立视觉核心从摆正的新投影在第 361.31 秒保存首个带正文的候选。

父核心读回候选。一次普通正文提交在第 24 个字符与候选有差异，触发了写入保护。随后模型用 `parts` 引用完整的 26 字符和一个末尾换行，第 390.86 秒收到成功回执。`resultSources` 中的成果版本摘要、落盘修订和实际字节均核对一致。此试次为独立视觉核心的诊断通过，G-code 历史正式样本为 **0/5**。
