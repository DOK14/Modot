# 公开预览版审查

## Windows x64 预览 .23

- 会话资料可保存独立副本。大附件的「另存原件」分块导出，校验完整文件的 SHA256；撤权后拒绝继续导出。[附件用例](../tools/test_local_attachment_references.py)
- 代码工作间可使用本机 Atlas 索引，查看项目结构、边界和证据。[Atlas 用例](../tools/test_native_atlas_index.py)
- 更新模型能力探测与会话参数。支持 Gemini 视频输入，以及通过配置的 Grok Imagine 生成图片与视频。[Gemini 用例](../tools/test_gemini_video.py) · [Grok 用例](../tools/test_grok_imagine.py)
- 收敛旧聊天管理入口，持续委托使用原生单执行者流程，保留旧会话与旧任务的读取。

## Windows x64 预览 .22

- 后台检查固定启动时的暂存版本。检查期间可继续编辑。迟到回执保留原版本，取消会清理本次检查的隔离目录和暂存。
- Dokan 回调按完整的卷内路径读写，兼容前导反斜杠省略的写法。[路径回调用例](../tools/test_project_mount_paths.py)

## Windows x64 预览 .21

- Windows 项目支持长路径。会话创建、文件读取与回写、检查环境回收和停止运行使用一致的路径处理。[长路径用例](../tools/test_project_long_paths.py) · [停止用例](../tools/test_longpath_stop.py)
- 隔离检查可使用随包 MinGit。退出时等待检查回执写完，失败时保留可恢复的记录。[Git 用例](../tools/test_check_git_runtime.py) · [退出回执用例](../tools/test_check_shutdown_receipts.py)
- 区分启动预览和管理已有预览，目录未继续选用时仍可停止已启动的预览。[预览可见性用例](../tools/test_preview_tool_visibility.py)

## Windows x64 预览 .20

- 下载与后台进程分别显示。需要结果的任务可以暂停等待，结果返回后自动续接。模型请求遇到可恢复的网络故障时，宿主可在网络恢复后继续。[后台任务用例](../tools/test_async_checks.py) · [断网续接用例](../tools/test_provider_recovery.py)
- 会话显示联网动作回执及子 Agent 的独立状态，精简工具活动标题。[会话投影用例](../tools/test_conversation_projection.cjs)
- Windows 沙箱为任务准备独立临时目录。恢复 Windows 标准输入输出（stdio）MCP，并保留宿主检查回执。[沙箱权限用例](../tools/test_permission_safety.py) · [插件用例](../tools/test_plugin_packages.py)
- 修复快速打开对话框被编辑器遮住，以及切回文件后代码视口短暂空白的问题。

## Windows x64 预览 .19

- 正常完成时写回经过授权且可回滚的改动。检查失败、缺少报告或版本不同会在回执中说明。本地保护分支的项目文件按实际权限写回。[写回用例](../tools/test_project_delivery.py)
- 停止、等待回答或异常退出后保留草稿。同一个任务可续用草稿。会话中的「草稿与产物」可写回、丢弃草稿、打开临时产物目录和回滚已写回的改动。[草稿与回滚用例](../tools/test_project_work.py)
- 项目命令默认不限时长，支持显式超时和主动停止。临时产物使用独立目录，按实际磁盘空间写入。

## Windows x64 预览 .18

- 发布候选回归：105 项后端测试通过，TypeScript/Vite 构建通过；原 DeepSeek Flash 与 Electron 45 后台跑完 10 个场景、29 次模型请求，均显示实际结果。覆盖普通本机目录与文本、大文本尾部、历史续接、余额批准与拒绝，以及旧项目三档终端读取。没有用这些小任务替代原生隔离的未完成验收。

- 完全访问下可在普通会话按绝对路径列出本机目录、分块读取文本或原始字节。大文件不再因整文件大小被拒绝，项目路径优先读取当前暂存版本。[读取与账户专项](../tools/test_conversation_host_access.py)
- 已选项目主目录和工作树不再被旧目录读写、运行开关覆盖；旧项目无需重新勾选这些开关。[项目权限专项](../tools/test_checkout_permissions.py)
- 询问已配置的 DeepSeek 账户余额时，宿主使用当前会话的账户，仅返回总余额和币种。完全访问直接查询，请求批准在原会话确认，帮我批准由模型审查；凭据不进入工具回执。
- 本版只收已提交的读取、项目权限和账户查询修复。原生子进程的绝对路径映射、离线目录枚举及更完整的按文件写入隔离仍在独立开发中，本版不宣称已解决。

## Windows x64 预览 .17

- 在聊天中下载公开文件时，Modot 按当前权限档批准或询问，再使用宿主的网络连接写入本轮暂存区。中途撤权会保留项目原件。[下载用例](../tools/test_project_download.py)
- 大文件按可用磁盘空间分块写回。收尾答复会区分已下载、已通过测试和已写回，并在写回失败时给出具体原因。[分块写回用例](../tools/test_large_project_files.py) · [写回回执用例](../tools/test_project_delivery.py)
- 流式回复和旧会话正文会隐藏 DeepSeek 以文字返回的工具标记，保留相邻正文。只有结构化工具调用能触发动作。[正文与下载回执用例](../tools/test_download_answers.py) · [Windows 预发布](https://github.com/DOK14/Modot/releases/tag/v0.2.0-preview.17)

## Windows x64 预览 .16

- Windows x64 安装包内置 MinGit 2.56.1 和 Dokan 2.3.1 的官方签名 MSI。断网、没有 Git 下载缓存的安装用例通过，随包 Git 能初始化仓库、暂存文件和查询状态。[组件来源及复建方法](../desktop/installer/WINDOWS-COMPONENTS.md)
- 已安装兼容驱动时，安装器直接继续。缺驱动时可在交互安装时确认，也可稍后在会话的命令日志里补装。三档权限都验证了缺驱动时返回的提示，以及驱动就绪后项目命令的执行。首次在干净 Windows 上安装驱动仍待实机覆盖。[回归用例](../tools/test_windows_components.py) · [Windows 预发布和校验文件](https://github.com/DOK14/Modot/releases/tag/v0.2.0-preview.16)

## Windows x64 预览 .15

- 聊天框的权限档决定已选项目主目录和当前工作树的读写、运行授权。已有项目沿用这套规则。额外关联的目录继续使用各自的授权，撤权在操作和回写时重新检查。[权限用例](../tools/test_checkout_permissions.py)
- 项目工具从原目录按需读取。编辑器、终端及子进程共享本任务写入的文件，通过测试并成功收尾时才回写。测试失败、暂存期间撤权和强退恢复均核对原文件和其他任务的暂存。[暂存与恢复用例](../tools/test_project_transaction.py) · [工具与终端用例](../tools/test_project_overlay_actions.py)
- Windows 项目命令使用单独安装的 Dokan 2 驱动。安装包、校验文件、许可与对应源码随本版发布。[安装要求](install.md) · [Windows 预发布](https://github.com/DOK14/Modot/releases/tag/v0.2.0-preview.15)

## Windows x64 预览 .14

- 同一会话先后发送 A、B 时，已接收的追问按顺序各启动一次。已归档会话中的排队追问在原消息下显示未启动原因。后台 Electron 45 和 DeepSeek Flash 覆盖了两条路径。
- 当前问题和本次选择的附件一起计入输入预算。首问与追问覆盖双图、撤权和超限提示。两张图片各自保留来源动作，便于核对实际请求。[用例](../tools/test_send_attachments_context.py)
- 大项目文本支持分块搜索和按行只读。续查使用位置和文件版本，并重新检查权限。[用例](../tools/test_project_text.py)

[Windows 发行说明与校验文件](https://github.com/DOK14/Modot/releases/tag/v0.2.0-preview.14)

## Windows x64 预览 .13

`.13` 发布源码快照为 `6e6fb8437c7cf9827c001ec66473aee55fee5d0d`，与验收安装包采用同一源码树。安装包通过 Windows 覆盖升级和 213 项相关回归。安装包、SHA256、许可证和对应源码随 .13 维护。[Windows 预发布](https://github.com/DOK14/Modot/releases/tag/v0.2.0-preview.13)

## 早期工作间候选审查

候选沿用 Preview .5 的安装身份和视频运行时锁定。收录开发主线 `bd246167` 已提交的核心与工作间改动，包括视觉任务核心、按选定委派成果写入原样转写、GitHub 多仓绑定、网页登录隔离和当前 PR 导航。插件页按技能、工具、委派、记忆和应用筛选，完整贡献类型仍可在详情中查看。

TypeScript 检查、渲染器构建和协议生成检查通过。候选复跑了 51 项相关后端测试。后台 Electron 使用实际安装的样例插件复查目录入口，并验证工作间的双窗口隔离、绑定、重启与撤权。网页登录隔离用测试 Cookie 核对，真实私库登录和换号仍待专用测试账号验证。[插件筛选用例](../tools/test_preview_plugin_filters_electron.cjs) · [工作间验收用例](../tools/test_github_workroom_electron.cjs) · [委派回归](../tools/test_worker_plugins.py)

候选的中英文许可和历史 MIT 通知都列入应用归档的准备流程。视频 wheel 及其对应源码和通知的摘要已与锁定清单核对。[项目许可](../LICENSE) · [第三方通知](../desktop/THIRD_PARTY.md) · [视频组件锁定](../desktop/installer/video-runtime.json)

## 初版审查记录

初版预览从开发主线 `4faa7886` 中选入产品源码，在独立历史中准备发布。下表记录该次对提供方请求、附件读取、工作记录和格式化，以及源码安装、打包、凭据隔离与 Windows 安装的审查。完整仓库和所有第三方代码还没有经过独立安全审计。

| 发现 | 对用户的影响 | 修正与验证入口 |
| --- | --- | --- |
| 同一画面由两次操作读取，压缩后只保留了其中一次 | 两次读取可能同时出现「图像已送入模型」回执 | 在最终请求里按图像和来源动作逐项确认。本机来源标记留在请求组装器。覆盖完全相同像素和只保留第二次的情形。[请求回执](../loop/image_evidence.py) · [回归用例](../tools/test_public_preview.py) |
| 表格读取期间撤销了附件访问权 | 在目录信息已经解析的窗口内，旧请求可能仍返回工作表名称 | 返回前再次核对授权范围和源文件摘要。中途撤权的请求收到 403。[读取实现](../loop/projects.py) · [回归用例](../tools/test_public_preview.py) |
| 记录了一条新接口观察，仍沿用上一条的来源与需求版本 | 模型可能把新结论记在错误的证据或轮次下 | 显式提交观察时保存本次依据，普通进度更新沿用原观察。模型自述与独立验收分别处理。[工作记录](../loop/working_context.py) · [跨轮用例](../tools/test_l0_contract_notes.py) |
| 源码环境缺少部分依赖，Windows 虚拟环境也缺独立沙箱目录 | 应用可启动，文档、视频或项目检查到实际执行时才失败 | 统一安装依赖；由正常 CPython 和已锁定的包准备独立运行时。源码安装和打包都能校验依赖。[开发指南](install.md) · [运行时准备](../desktop/scripts/prepare-python.cjs) |
| 打包后的安装进程无法加载 PowerShell 的文件哈希命令 | 上游文件下载成功，正常安装仍被中止 | 改由系统加密库流式计算 SHA-256。实际试装覆盖在线下载、有效缓存和错误缓存。错误文件被拒绝时已安装的应用保持原校验值。[安装脚本](../desktop/installer/prepare-components.ps1) |
| 格式化等待和失败提示有硬编码文案 | 切换英文时仍显示另一种语言或错误的操作提示 | 接回统一的界面语言与就绪状态，保留重试操作；前端通过 TypeScript 检查和生产构建。[格式化界面](../desktop/renderer-v2/src/DocumentFormatting.tsx) |

权限回归另核对了测试本身。一项检查原先在会话建立后修改「新会话默认权限」，随后假设旧会话已获得完全访问。公开版测试通过该会话自己的权限入口启用所需模式，并在检查改变源码时断言「已过期」。只读探路动作实际在规划角色中运行，笔记用例核对宿主支持的角色，同时保留独立 `scout` 身份被拒绝的用例。[工程检查](../tools/test_agent_code.py) · [角色调用](../loop/scoped_roles.py)

**发布边界。** 源码选集单独建库，开发仓库的历史、工作目录、原始对话、凭据和模型配置保留在开发环境。发布核对包括已知本机凭据的匹配检查、Git 历史和工作树的通用检测、安装文件与暂存清单逐项对账。通用扫描器对前端的 `SIDEBAR_WIDTH_KEY` 命中一次，人工核对为侧栏宽度的 localStorage 名称。测试成绩提供脱敏统计，逐题原始私人会话不随包分发。[资源与测试结果](benchmarks/preview-validation.json) · [历史成绩](benchmarks/modot-engineering-scorecard.md)

本地体验包为未签名候选。正式签名构建要求选定证书、时间戳，并验证安装器及内层应用的签名。尚待实际发布者完成一次可信签名并在干净 Windows 上核对发布者。安装指南给出了命令和当前测试范围。[签名与验证](install.md)
