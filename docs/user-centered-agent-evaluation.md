# 用模拟用户评估 Modot 的多轮协作

2026-11-18，核对本地 `master` 的 `bba5052a`。现有证据支持两条具体判断。L0 的编辑工具能挡住基于旧文件版本的写入。一次运行中，已经有一条待处理插话时，紧接着的第二条会被拒绝。首次使用者能否看懂这种结果，以及模型能否在收到纠正后完成真实任务，仍需分别取证。

## Modot 实际接住了什么

| 用户情境 | 本次实测 | 证据所及 |
| --- | --- | --- |
| 用户离开 Modot，改了 Agent 正在处理的文件 | 用户从外部追加一行，L0 可以重读、尝试局部修改或修改另一文件。在临时 Git 工程执行这四个动作的全部 24 种顺序。每步从磁盘读取两个文件并逐字节对账。16 次首次编辑成功，8 次旧版本编辑返回 `revision_conflict`，8 次重读后重试全部成功，24 份用户修改都保留。 | 使用真实原生 `inspect/edit` 服务，测试驱动负责选择重读和重试。动作在调用边界交错。模型能否自行做出同样选择，需看端到端运行。[逐排列结果](../.scratch/user-centered-evaluation/interleaved-edits-bba5052a.json) · [复现脚本](../.scratch/user-centered-evaluation/interleaved_edits.py) |
| 用户想到两件事，分两条补发 | 启动独立后端和真实 L0，把本机固定模型端点的首个响应暂时挂起。从正常会话发送接口连续发两条不同补充。第一条返回 200 并入队，第二条返回 409 `queue_full`。放行后，提供方的第二次实际请求含原话和第一条补充，未收到第二条补充。 | 验证到了模型请求边界。前端代码在发送成功后才清空原草稿，第二条是否容易被用户发现和补发值得做真人观察。这两项本地试验外部模型调用均为零。[HTTP 与请求对账](../.scratch/user-centered-evaluation/two-corrections-bba5052a.json) · [复现脚本](../.scratch/user-centered-evaluation/two_corrections.py) · [输入框发送逻辑](../desktop/renderer-v2/src/AgentHome.tsx) |

此前有一轮 Electron 验收 32/32，覆盖重复提交只建一次会话、迟到回包和切换项目后的草稿归属。另一次外部任务在旧提交 `5d40a68c` 使用 GLM，Windows 适配的 WAL 题通过，匿名化题正常结束但只过 5/8。两题各只有一条用户输入。前者提供操作保护的证据，后者说明运行结束与交付正确可以分离。两份都是历史记录，本轮没有据此计算新版通过率。[Electron 验收](../.scratch/l0-frontend-adaptation/round5-report.md) · [原任务评分](../.scratch/l0-master-retest-20261118/report.md)

## 哪些材料能观察用户视角

**真实表达。** SWE-chat 把开发者与编程 Agent 的真实对话、工具事件和 Git 历史关联起来，适合从真人的原话提取“纠正、打断、拒绝、追加需求”等表达。数据来自公开开源仓库中的自选样本，代表的用户群有限。历史里下一句依赖当时 Agent 的上一句，换用 Modot 后需按实际进展给出反馈。完整数据下载需要先接受数据集条件。[项目](https://www.swe-chat.com/) · [数据卡](https://huggingface.co/datasets/SALT-NLP/SWE-chat)

**实际操作界面。** UXAgent 提供用户角色、目标和浏览器操作器，适合在可访问的网页界面预演“只给目标，使用者会怎么走”。Modot 的桌面外壳、文件选择和系统对话框需要另行验证。作者将它定位为正式真人研究前的试验工具。Windows Agent Arena 的公开任务和终态检查适合参考如何核对桌面结果，其原题使用 Windows 应用，不能直接算成 Modot 的可用性成绩。[UXAgent 论文](https://arxiv.org/abs/2504.09407) · [开源实现](https://github.com/neuhai/UXAgent) · [Microsoft Windows Agent Arena](https://microsoft.github.io/WindowsAgentArena/)

## 第一轮如何避免自己出题、自己判分

1. **给冻结版做外部多轮盲测。** 从 SWE-Together 官方 109 个任务 ID 单独抽取。固定上游版本 `e9ce8cfcbe2804a959799726f416e63686ea1824`，按 UTF-8 的 `modot-user-first-20261118`、一个 LF 和任务 ID 计算 SHA-256，将小写十六进制摘要升序排列，取前三。抽到 `reigh-taskspane-lightbox-bug`、`amytis-task-e3714e`、`comfyui-lumina-axes-lens`。已核对三者都有题面、环境、模拟用户材料和 tests 目录。抽样只用 ID，三题本轮均未运行。当作流程试点，报告每题结果与失败，不能由三题估计总体胜率。[固定抽样目录](https://github.com/Togetherbench/SWE-Together/blob/e9ce8cfcbe2804a959799726f416e63686ea1824/canonical_full109.json)
2. **把出题、来信和验收分开。** Modot 只接收本轮已释放的用户信息。隐藏要求、参考补丁和评分用例只交给模拟用户与独立评测侧各自需要的部分。锁定运行版本、模型、权限、上下文和时限。报告外部完成情况、用户纠偏次数、无效等待、token 和端到端用时，合理澄清及新需求另记。无法启动的环境单记原因。用于调提示或修程序的任务移入回归集，再按会话或项目留出新样本。[官方交互与评分](https://github.com/Togetherbench/SWE-Together/blob/e9ce8cfcbe2804a959799726f416e63686ea1824/README.md)
3. **给真人同一个目标，自行找路。** 可先找约 5 位目标用户，兼顾首次使用者和熟悉编程 Agent 的人。示例目标为“在已有项目里改一份说明，中途再补两条要求，保留你从编辑器写的备注，最后指出哪些内容已经交付”。记录能否无提示完成、卡在哪里、耗时、需要几次人工提醒，以及本人如何判断第二条要求是否送达。小样本用来找障碍。总体比例待覆盖更多用户再估算。可单列中文口语、短句连续发送和混合文件名，便于发现本地使用差异。[NIST 可用性指标](https://www.nist.gov/programs-projects/usability-testing) · [GOV.UK 任务设计与观察方法](https://www.gov.uk/service-manual/user-research/using-moderated-usability-testing)

排查失败时沿着用户原话和手动改动，依次核对界面回执、模型实际收到的消息、工具动作，以及最终磁盘或外部评分。比如第二条要求在 HTTP 就被拒绝，可定位为运行时接收边界。消息已进模型但产物忽略了它，再对照回复与工具决定。产物已经正确、用户仍以为没完成，则回到状态提示及用户实际走过的路径。这个诊断顺序沿用现有日志和产物。

## SWE-Together 测用户如何纠正 Agent

作者从 11,260 段真实用户与编程 Agent 的会话中重建了 109 道题。Agent 先收到原会话的开场要求。每个 Agent 回合结束后，模拟用户结合最新回复、改动和原用户意图，决定是否追问、纠正方向、追加要求或保持安静。例如，在 `pi-mono-auto-e86a388c` 中，用户发现实现仍会丢失工具调用信息，要求撤销上一次修改、记录实际发给模型的请求，后来又要求先写测试。换一个 Agent 重做这道题时，后续消息按触发条件发送。[作者论文](https://arxiv.org/html/2606.29957v1) · [该题的用户触发条件](https://github.com/Togetherbench/SWE-Together/blob/main/tasks/pi-mono-auto-e86a388c/user_simulation_prompt.md)

当前发行版分别报告最终正确性和用户纠偏负担。前者由模型裁判按每题固定的加权目标评分，后者按「纠正次数 + 0.2 × 轻提醒次数」计算。任务、模拟提示、参考补丁和容器镜像均已公开。复跑需要配置被测 Agent、模拟用户与评审所用的模型服务。按作者的本地 Docker 配置，裁判阶段还依赖 E2B。[公开任务数据](https://huggingface.co/datasets/yifannnwu/SWE-Together) · [运行与计分说明](https://github.com/Togetherbench/SWE-Together#how-it-works) · [沙箱配置](https://github.com/Togetherbench/SWE-Together/blob/main/docs/sandboxes.md)

## SWE-Interact 测 Agent 怎样问清要求并保留前几轮成果

作者从 SWE-bench Pro、SWE Atlas Refactoring、DeepSWE 各取 25 题，把完整要求交给模拟用户。Agent 只看到开场简述，通过 `ask_user` 沟通。模拟用户可以查看计划、代码和差异，再给出批评或补充条件。要求在运行前已经确定，首版模拟用户只能读取检出目录。最后由原题验证器用测试或评分量表验收。公开仓库含 75 道题、分步任务和运行脚本，作者示例使用 Harbor、Modal 沙箱以及模拟用户和被测 Agent 的模型服务，部分重构题还使用模型裁判。[作者论文](https://arxiv.org/html/2606.30573v1) · [任务与运行配置](https://github.com/scaleapi/SWE-Interact)

## SWE-Touch 测用户直接修改检出目录后的恢复能力

在 Agent 读到或改到关键区域时，运行器把预先验证的冲突补丁实际写入同一检出目录，再按当前进展生成用户消息。作者保持任务、模型、工具、验证器和步数预算相同，比较有无干预的解决率。v0.1.2 公开了 250 条记录，其中 242 条有经过验证的代码改动，8 条仅发消息。作者的实现使用 Mini-SWE-Agent、Python 3.12+、uv、Git 和 Docker，须另取原题环境与测试。评估 Modot 时，需要把文件触发和来信接入它自己的执行循环。这里的补丁专门制造冲突，保留用户正确修改的能力还需另设样例。[作者论文](https://arxiv.org/abs/2608.02499) · [版本化数据](https://huggingface.co/datasets/Trae1ounG/SWE-Touch/tree/v0.1.2) · [运行与配对比较说明](https://github.com/Trae1ounG/SWE-Touch#-run-paired-evaluation)

两份公开清单有 50 个相同的底题 ID，涵盖 SWE-Touch 的全部 25 道 DeepSWE 题和 25 道 SWE-Bench Pro 题。例如，同一道 kcp-go 多路复用任务，在 SWE-Interact 中，模拟用户检查 API，要求修正打开子流的方法签名。在 SWE-Touch 中，第一条用户补丁让读取统计快照顺带清零累计值，测试能查出计数丢失。选用同一个底题，可以分别观察 Agent 对口头反馈和代码改动的反应。[SWE-Interact 任务清单](https://github.com/scaleapi/SWE-Interact/tree/main/data/multiturn) · [作者论文附录 A.2 的对话](https://arxiv.org/html/2606.30573v1#A1.SS2) · [SWE-Touch 的发布清单](https://huggingface.co/datasets/Trae1ounG/SWE-Touch/tree/v0.1.2) · [kcp-go 用户补丁](https://github.com/Trae1ounG/SWE-Touch/blob/main/data/v0.1.2/deepswe.jsonl#L14)
