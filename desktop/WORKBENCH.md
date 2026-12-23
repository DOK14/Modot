# Electron 工程工作台

## 新分支默认入口（01—23 已完成，24 待人工验收）

`agent/agent-first-electron` 默认显示对话。无需打开工程目录即可开始聊天。设置入口沿用已有模型配置；自由对话当前只读，资料必须显式关联/选择或从输入区导入。项目可以包含资料目录与代码目录。

“添加资料”支持 UTF-8 TXT/Markdown、PNG/JPEG、文本层 PDF 与 DOCX。PDF 使用 pypdf 6.21.4，解析在独立受限进程执行，支持页码/段落预览和取消重试。扫描页、密码文件与未覆盖内容会明确显示。单个导入文件默认上限 2 MiB，最多 20 个保留资料，总体积 20 MiB，单图 2000 万像素、总图像解码预算 4000 万像素；可用 HARNESS_ATTACHMENT_BYTES、HARNESS_ATTACHMENT_COUNT、HARNESS_ATTACHMENT_TOTAL_BYTES、HARNESS_ATTACHMENT_PIXELS、HARNESS_ATTACHMENT_TOTAL_PIXELS 下调。

图片需 Pillow 12.3.0 校验。先在资料面板确认当前模型支持图片，才能向模型发送真实图片；每个实际目标模型（包括回退）独立检查。能力未知、不支持或切换模型后无法处理含图历史时，会显示明确错误，可选支持图片的模型或新建纯文本对话。

导入先暂存、再启用。取消结果未知时保留待核对状态，重新打开后继续清理；暂存资料不加入模型可读范围。移除会回收应用副本、阻止再次读取原资料；已经进入对话的文字或图片仍可能保留在历史中。

“成果”保留不可变版本与来源动作，可预览、对照和另存；覆盖文件前确认并保留备份，目标或来源权限变化时拒绝导出。图片处理支持真实裁剪、缩放及 PNG/JPEG 转换，保留原图；历史版派生为新成果。生成式绘图未接入。

代码目录的读取、修改和运行分别授权。选择 Git 工作树根目录并授权后，可直接让 Agent 调查、创建 agent/ 分支、修改并执行检查；保护分支不可直接修改。扩大权限从下一轮生效，撤销立即生效。运行使用本机用户权限，可能写文件或访问网络，不是操作系统沙箱。

代码处理记录关联真实工具动作、目标版本、输出和退出码；检查日志与历史操作均可分页读取。长日志不会被默认为完整结果，运行结束、检查通过和用户接受分别表达。同一工作树的自动写入会互斥，未确认退出的检查仍占用它。

“应用预览”展示本应用拥有的进程、启动版本、端口和实际 HTTP 就绪状态。Agent 启动命令使用 {port} 占位并绑定 127.0.0.1；端口冲突会选择可用端口。用户可打开隔离预览，把观察连同启动版本交回对话。资源权限撤销后仍可停止本应用拥有的预览进程。后端重启后不使用恢复的裸 PID 接管或终止进程。损坏的就绪观察显示 unknown；停止按钮按后端是否仍持有本次原始进程句柄独立判断，不因就绪记录损坏而消失。
 
预览窗口无 Node、preload 或 harness 桥接，使用独立临时浏览器会话并拒绝权限；HTTP/WS 仅允许已核验来源。此边界不等同于全部网络协议或操作系统沙箱，项目服务仍使用已授权的本机用户权限。
 
Python 问题可直接委托 Agent 启动断点调试、收集栈/变量并解释结果。专业工具为可选接管入口。变量展开和表达式求值可能执行目标代码，需要有效执行授权。当前 Agent 调试要求 Windows Job 进程树所有权；其他平台明确未接入。取消、归档和删除会清理自有调试目标；后端重启后的旧记录保持 unknown，不接管裸 PID。证据脱敏、有大小限制，截断时可让 Agent 缩小采集范围。
 
“审查工具步骤”按需展开机器动作事实，支持失败、角色、轮次和工具筛选；点击对话中的引用或动作可定位输入、时段、位置、错误、资源影响、许可引用与分页输出。未知关联、索引追赶、原始证据变化分别显示，不通过重跑工具补造历史证据。

“工程工具”进入下述原工作台，“返回对话”回到主入口；两种入口保留各自草稿。源码启动步骤沿用下文。已有 frontend-v2-release 预览包属于旧工作台；本分支已生成 0.2.0-agent-first.1 隔离发行候选，真实模型与真人总验收仍待完成，见 [候选报告](../.scratch/agent-first-electron/release-acceptance.md)。

完整进度见 [24 项工单](../.scratch/agent-first-electron/README.md)。成果交付与图片处理已接入；Agent 代码处理已通过确定性流程验收，其余状态以工单为准。


工作台面向单项目持续开发：左侧定位文件与任务，中间编辑和审查代码，右侧协作，底部运行、终端、调试及证据。旁问和独立讨论固定只读；需要并行修改时创建独立 worktree。

架构与对象边界见 [前端升级方案](../harness/frontend-v2-architecture.md)，实现范围和验收记录见 [升级交付说明](../harness/frontend-v2-delivery.md)。

## 源码启动

需要 Node.js 22 或更高版本、Python 3.10 或更高版本。Git 功能需要本机 Git。Windows 交互终端和内置 Python 调试需要额外依赖。

```powershell
# 仓库根目录，使用实际被桌面端选中的 Python 解释器
python -m pip install -r requirements-workbench.txt
cd desktop
npm ci
npm run setup:v2
npm start
```

解释器不在 PATH 时，设置 `HARNESS_PYTHON`，或在忽略提交的 `desktop/python-path.txt` 中写入其绝对路径。额外依赖也应安装到这个解释器。Git 不在 PATH 时设置 `HARNESS_GIT`。创建草稿 PR 另需已登录的 GitHub CLI，可用 `HARNESS_GH` 指定路径。

如需使用专业工程工具，点击“打开项目”选择自己的代码目录；默认对话不要求建立工程。应用不把安装目录自动作为你的工程。后续启动恢复已登记工程、文件标签、草稿与布局。

## 常用流程

1. 打开工程，在功能分支创建实现任务。处于 master/main 等保护分支时，先创建功能分支或并行 worktree。
2. 用文件树、工程搜索或 Ctrl+P 定位文件。选区可附到任务；保存使用文件 revision，磁盘有变化时进入双栏比较。
3. 在“运行与测试”输入 argv JSON 数组，例如 `["python", "-m", "pytest"]`，保存为项目预设。命令直接按 argv 执行；管道、重定向及 shell 内建命令应在交互终端中输入。
4. 运行失败后，把终端最近输出附到当前任务；“问题位置”从真实输出提取可跳转位置。退出码和原始日志才是运行结果，提取出的代码位置不是测试通过证明。
5. Python 调试先打开 `.py` 文件，选择断点行再启动。可以继续、单步、查看调用栈与变量，以及显式求值表达式。表达式在调试目标中执行，可能改变程序状态。其他语言使用“外部 IDE”。
6. 在“变更”查看未暂存/已暂存差异，逐文件或逐块暂存，再提交、推送，或通过已配置的 GitHub CLI 创建草稿 PR。
7. 并行任务完成后，在前台工作区的“工程”面板预览其全部提交与差异，再引入。冲突留给用户处理，可以解决并暂存后继续，也可以中止本次引入。
8. “证据与过程”分别显示运行记录、代码版本、动作和人工验收。通过一次检查不会自动把任务标为已验收；后续代码变化会让旧检查和旧验收显示为历史证据。

“备份并撤回”仅恢复所选跟踪文件的未暂存内容，后端先保存备份与清单；它不是任意 shell 命令或整个工程的事务回滚。

## 会话与权限

实现、旁问、独立讨论和只读审查使用独立持久会话。输入草稿及下次运行的流程、上下文窗口和轮次设置按工作区与会话保存。运行中的实现任务可以接收“当前执行步后调整要求”或“当前任务结束后补充”。

本机会话的写入口使用工作台 v2。通过 `POST /api/v2/conversations/threads` 创建会话，再向 `/api/v2/conversations/threads/<id>/send` 发送正文。运行中的补充可在同一发送入口选择 `mode: "steer"` 或 `mode: "queued"`。置顶与改名使用会话的 `/organization`，归档后使用 `/delete`。旧 `/api/sessions` 的创建、发言、插话、置顶、改名和删除 POST，在通过鉴权和数据版本校验后，对新请求返回 `410 legacy_session_write_retired`。已接收请求的回执以及旧会话和旧任务的历史继续可读。

默认权限和执行/规划/复核模型在设置中配置，仅影响后续轮次。旁问不会继承 trusted 权限。审批只记录一次允许或拒绝；完成决定后，在所属会话明确发送继续。布局切换不改变权限。

新旧界面、排队恢复和 L4 启动共享自动写入所有权检查。同一工程已有自动写入任务时，使用只读旁问或独立工作树。用户终端和外部 IDE 属于人工工程操作；版本化保存与 Git 审查仍需核对它们产生的变化。

## 窗口与后台进程

关闭窗口时可以选择后台保留、结束并退出或取消。后台保留会保留 Electron 主进程及后端，通过系统托盘重新打开；终端和调试句柄仍由该后端持有。结束并退出会清理本应用启动的后端与子进程。复用其他实例的后端时，退出本窗口不终止那个服务。

Renderer 重载会重连同一终端和调试宿主。后端异常重启后，日志可恢复，但交互句柄不能可靠重新附着，显示 unknown/interrupted；不会用恢复的裸 PID 杀进程，也不会把日志恢复说成进程恢复。

## 快捷键与兼容入口

| 动作 | 默认快捷键 |
| --- | --- |
| 文件快速打开 | Ctrl+P |
| 命令面板 | Ctrl+Shift+P |
| 终端面板 | Ctrl+` |
| 保存文件 | Ctrl+S |
| 发送要求 | Ctrl+Enter |
| 前后会话 | Alt+左右方向键 |

可在设置中重新绑定。主题、字号、导航密度和分栏尺寸保存在本机配置中。

完整旧聊天入口已关闭：不再提供旧界面按钮、切换IPC、启动回退、start:legacy脚本或返回快捷键。应用统一使用当前对话界面；记忆原树与Skills管理以受限子视图保留，原布局/样式来源仍复用，不删除原始数据或会话。现行入口见 `.scratch/conversation-first-electron/interface-baseline.md`。

## 构建与验证

```powershell
# 仓库根目录
python tools/generate_workbench_protocol.py --check
python tools/test_workbench.py
python tools/test_architecture.py

cd desktop
npm run build:v2
npm run pack
```

`pack` 生成 Windows 独立运行目录，`dist` 生成 NSIS 安装包。scripts/build-release.cjs 每次新建 .release-stage/build-* 与兄弟 acceptance/release-build-*，保留旧构建。仅复制 release-files.json 明列的后端/桌面文件、当前 Vite dist、标准库、requirements-release.txt 锁定的四个依赖及其许可证、原始 MinGit。不会复制开发机整个 site-packages、.pth、个人 memory/.harness、凭据或 profile。release-manifest.json 记录逐文件 SHA。

发行暂锁 Windows x64 CPython3.13。HARNESS_PYTHON 指明构建来源，HARNESS_WORKBENCH_DEPENDENCIES 指向锁定依赖暂存目录（多个用系统路径分隔符），MODOT_WINDOWS_COMPONENTS 指向锁定的 MinGit、Dokan 及对应源码输入目录。构建前可运行 py -3.13 desktop/scripts/fetch-windows-components.py 获取该目录所需文件，详见 [Windows 组件](installer/WINDOWS-COMPONENTS.md)。HARNESS_ELECTRON_DIST 可指定完整 Electron45 目录，否则使用 node_modules/electron/dist。发行程序固定使用内嵌 Python，忽略开发机 python-path.txt/HARNESS_PYTHON/外部 PYTHONPATH/PYTHONHOME；内嵌依赖缺失明确失败。安装包签名与是否实际安装分别记录，不以目录打包代替系统安装。

公开发布准备从已验收的私有提交取源码。运行 `python tools/stage_public_release.py --help`，传入开发基点、已验收提交、上一次公开提交和逐项核过的 `--path`。工具在新目录生成公开源码候选，并在候选旁记录原提交、路径和文件哈希。公开仓已有的独立改动保留，重叠冲突需要人工核对。发包验收用 `node desktop/scripts/verify-release-backend.cjs <app.asar.unpacked>`，通过产物自带的 Python 核对随包后端与上下文模块可以加载。

源码隐藏验收使用 Electron 执行 `tools/test_workbench_electron.cjs`；发行包隐藏验收使用 Node 执行 `tools/test_packaged_workbench.cjs`。两者要求 `HARNESS_TEST_ROOT` 为专用测试目录，发行包测试另需 `HARNESS_PACKAGED_EXE`。测试创建隔离数据目录，不操作真实鼠标键盘。具体测试条件与证据见交付说明。

阶段卡只显示机器记录的角色状态、尝试次数和缺失检查。模型意见另行折叠，已结束不代表验收通过；记录缺失或运行所有者无法确认时显示未知。可从摘要进入对应轮次的工具证据。

选中具体工具动作后，可建立独立的只读证据追问。只携带有哈希的历史快照，不继承项目权限；模型不能写入或执行，规划/复核及外部钩子不会在追问中运行。来源改变时原始证据入口如实报错，历史快照继续明确标为历史。

可在工具详情或成果版本上提出纠正。队列记录受理、投递、替代和未能应用；旧版本变化会要求重新核对。在途批次结束后才交给Agent；暂停时可明确继续。已投递不等于修复完成。相同提交身份可核对丢失回执，存储满时拒绝新提交并保留原记录。

“需求与版本验收”按需展开，支持报告、图片成果版本与授权代码工作树。模型只能登记要求、证据和问题；用户人工确认、接受/退回及问题关闭/重开有独立入口。核对具体版本和审查记录后才能决定，轮询不自动改绑。未知回执保留原提交身份，可重载后核对。要求、决定和发现独立分页，未展开或未核实内容不会自动算通过。

受控恢复只处理有完整备份的 Git 已跟踪 UTF-8 文件：Agent 可先准备预览，用户核对文件/工作树版本、影响范围及有限差异后明确授权，再由 Agent 执行。原始字节与被替换版本均留存；外部编辑、链接、未跟踪文件和损坏备份会阻断。首批仅 Windows，使用独占文件句柄原位写入；崩溃可能留下部分文件，记录为 unknown 且不自动重放。不会撤销进程、网络、安装或推送等外部影响，补偿须另列操作。

文件能力保护整个正在运行的宿主、Python 导入根和应用控制状态。开发本应用时须使用安装/运行目录之外的独立工作树。显式允许本地命令执行仍等同于当前用户权限，并非操作系统沙箱。

执行方式、资料权限和预算各自独立。下一轮设置不追溯改变在途快照；本轮资料和调用额度按实际run_id核对，缺记录显示未知。预算跨规划/执行/复核合计逻辑请求，失败计额，耗尽不自动续跑；不是金额上限。规划和复核均受会话资料范围约束，检查仍须已有执行授权。总纲默认保留旧L0/L1关闭、L2旧配置注入的兼容规则，也可独立关闭。普通L2续跑沿用已保存方向并明确标记。L4必须先确认人锁约定，普通发送和CLI不能静默降级。

持续委托沿用人锁约定与可重校验mandate，最多8轮/120次总逻辑调用。Agent补全草案不能写代码或触发全局hooks；起草另用最多6次的本轮额度。锁定后明确开始，由真实规划/执行/复核多轮推进；不做、延期、阻塞不会删除总要求。更改约定需新版本确认，暂停后可在原范围和剩余额度内明确继续。未知轮次保留分配、不自动重放。系统核对代码命令/版本或成果片段，预设条件满足后仍由用户裁定。文字检查不代表语义质量；旧决定与版本保留，成果/证据变更后需重核。

“就此讨论”先预览并确认静态文字背景，每份草案确认独立。新会话默认不关联项目，也不复制目录权限、附件、原任务执行或委托；可明确关联项目名称，资料仍需另行选择。背景不可变哈希与分页读取可核对。切换不停止原任务，迟到回执只更新其来源；未读游标和成果版本选择按会话保存，侧栏仅读有界日志尾部，无法核对则明确标示。


## 当前整体验收（24）

用 CPython 3.13 x64 在可信依赖目录安装 `desktop/requirements-release.txt`，令 `HARNESS_TEST_DEPENDENCIES` 指向该目录，`HARNESS_GIT` 指向 Git。在仓库根运行 `python tools/accept_agent_first.py`。每个离线测试模块使用独立解释器，清除个人模型、凭据和 hooks，默认配置为不可用的 loopback 端点。主测试进程拒绝非 loopback 连接。这项网络限制属于验收程序，和操作系统沙箱是两层机制。

每个具体用例 ID 只进入一次验收。报告包含发现的唯一用例数、开始数、执行数、跳过数、去掉的重复项和单独运行的模块。只有已纳入计划的重复用例可以无需再次执行。空套件、加载错误和测试跳过都会导致验收失败。原始日志、退出码及已收集用例 ID 位于新建的兄弟目录 `acceptance/full-*`。

手动实模验收通过 `python tools/test_receipt_live.py` 单独启动，归属见离线验收报告的 `manualModules`。

前端：npm --prefix desktop/renderer-v2 run build；协议：python tools/generate_workbench_protocol.py --check。隐藏源码原生流程用 Electron 执行 tools/test_conversations_electron.cjs；HARNESS_TEST_ROOT 必须专用目录；CODE 配合 OUTPUT_LIMITS/STAGES，INTEGRATIONS 配合 SUBTASKS，其余场景见该驱动的 HARNESS_TEST_* 开关。真实IPC、后端和工具只接本地SSE回放，不能评估真实模型质量。推荐使用 Node22 执行 tools/accept_electron.cjs，设置 HARNESS_ELECTRON/HARNESS_PYTHON/HARNESS_GIT/HARNESS_TEST_ROOT 及解析/PTY依赖 PYTHONPATH；它按 fresh profile 顺序运行12分组，等待各组进程退出。可传 runtime、migration 等分组名称定点复核；并行整合和旁支讨论使用不同profile。

指定 HARNESS_PACKAGED_EXE/HARNESS_TEST_ROOT 后，Node22 执行 tools/test_packaged_workbench.cjs 验证实际发行EXE；另设 HARNESS_UPGRADE_FROM_EXE 指向旧构建可验证同profile的实际跨构建升级。tools/test_release_electron.cjs 记录10次新进程、5万事件、实际工具审查、硬件/耗时/堆/DOM/自有Python与Electron进程内存。保持隐藏Chromium，不操作桌面；不清空OS缓存，不测可见合成帧延迟。首次索引与已建索引重开分开统计。首次整合实测后写定 tools/release-performance-limits.json 门槛；换硬件/夹具另建基线，不因失败自动放宽。

容量：进程stdout32MiB后继续drain并显示缺失提示；run.log同为32MiB；单会话证据128MiB、单行2MiB，满时拒新保留旧记录。附件20项/20MiB；成果20项/50版本/25MiB。历史API页200行/2MiB；界面每会话200行/约2MiB、最多16会话/共8MiB序列化缓存，非活动query立即回收；长消息每16384字符分页。实际JS对象/Markdown/共享工作集不同于序列化预算，以实测补充。用户创建新会话会累计持久审计，没有自动清空历史；这不是整个用户目录的全局磁盘配额。

实际模型与人工体验使用 .scratch/agent-first-electron/real-walkthroughs.md，准备器不调用供应商。实际预算未批准或真人未走查时，24保持待人工验收，不因自动测试通过而resolved。
