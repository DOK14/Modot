# 代码工作间的轻量编辑和应用内扩展

打开源文件就能像用记事本一样改几行字。需要反复写一段代码时，可以给工作间装一本“常用写法手册”。输入缩写，编辑器把写法展开，留下可以按 Tab 填写的位置。普通编辑继续使用已有的 CodeMirror、文件标签和草稿。选包时才加载 VSIX 和 JSONC 解析器。

## 从插件卡片安装一个原版扩展

1. 从 Open VSX 取得发布者的 **JavaScript (ES6) code snippets 1.8.0** 原版 `.vsix`。扩展自带 VS Code 的 `package.json` 和片段文件，可以直接使用。[Open VSX 扩展页](https://open-vsx.org/extension/xabikos/JavaScriptSnippets) · [发布者源码](https://github.com/xabikos/vscode-javascript)
2. 在 Modot 打开 **插件管理 → 代码工作间 → 添加**，选择文件。预览列出包名、发布者标识、版本、可用片段数和跳过数。确认安装后，卡片下排出现这个子插件。已打开源文件时，也可以从 **编辑 → 管理编辑器扩展** 进入同一面板。
3. 在 `.js` 文件输入 `imp`，从补全列表选择这个扩展的项目。如果系统输入法占用了补全快捷键，可用 **编辑 → 插入代码片段**。展开后先填写引号内的模块名，再按 Tab 填写导入名称。这次插入支持撤销，点击工作间原有的 **保存** 才写入所选检出目录。
4. 点击卡片下排的子插件可以停用、启用或卸载。停用后编辑器撤下它的补全，启用后恢复。装了多个子插件时，可以点 **卸载这组子插件…**，看清名称和版本再一起移除。已经插入草稿或保存到文件的代码会保留。

![实测的代码工作间卡片，上方是应用，下方是它已安装的代码片段扩展和添加入口](images/workroom-app-card.png)

## 应用与子插件怎么归属

一张卡片代表一个应用。左上角的图标和名称打开父应用，下排的小项打开对应子插件。代码工作间是内置预设，片段包以 `publisher.name` 为身份，装在当前桌面配置中，按当前文件的语言生效。它们不会写入项目依赖。其他已注册应用可以打开自己的页面、管理所属包，只有实际绑定的子插件才应显示在该应用下。

| 用户操作 | 实际效果 |
| --- | --- |
| 选择原版 VSIX | 在内存中读取包清单和它点名的片段文件，展示将安装的内容 |
| 安装同一个包 | SHA-256 相同则复用已有记录。相同身份、不同内容需要确认替换，替换时保留原启停状态 |
| 切换会话或文件 | 安装记录属于桌面配置。片段匹配当前文件语言，草稿仍由工作间按工作区和文件归属管理 |
| 停用或卸载一个子插件 | 更新该子插件的本地记录，其他子插件、父应用、项目源码和草稿继续保留 |
| 确认卸载一组子插件 | 只移除确认时列出的包。另一窗口若替换或移除了名单中的包，本次操作整组撤销，可以按最新名单重试。后来新增的包会保留 |
| 管理第三方父应用 | 进入该包原有的管理页并沿用原来的授权和卸载流程。通用宿主的级联卸载仍需逐个核对所属子项 |

## 编辑能力与兼容范围

“编辑”菜单提供查找、替换、转到行、撤销、重做、自动换行和代码片段。Windows 上可用 Ctrl+F 查找、Ctrl+H 替换、Ctrl+G 转到行。自动换行只改变显示，原文件换行符、保存版本校验和冲突处理继续由工作间维护。分页只读文件仍使用原来的阅读器。

轻量宿主接受只声明 `contributes.snippets` 的 VSIX。它读取 JSON 或含注释和尾逗号的片段文件，识别语言、前缀、正文、数字占位、简单默认值、重复占位，以及文件名、选区和行号等常用变量。包声明和片段自身的语言范围取交集。预览会统计未支持的写法，例如选择列表、正则变换或嵌套占位。上面的原版扩展共有 44 个片段，这次实测载入了 43 个，`edf` 使用嵌套默认值，预览会计入跳过数。`engines.vscode` 按原包展示，轻量宿主按能解释的静态贡献判断兼容性。

只提供片段的 VSIX 上限为 16 MiB，最多检查 4096 项，按文件和总量限制解压内容，片段资料逐项校验并在一次本地事务里保存。带 Node 入口并声明 Testing 类别的独立扩展会进入另一项安装预览，由可选宿主在执行获批后运行。其他需要宿主能力的包会显示兼容性提示。[VS Code 片段语法](https://code.visualstudio.com/docs/editing/userdefinedsnippets) · [测试子插件和安装限制](application-testing.md)

## Agent 能看到什么

| 子插件提供的能力 | 人能做什么 | Agent 能取得什么 |
| --- | --- | --- |
| 工作间里的 VSIX 代码片段 | 在编辑器插入、修改、撤销和保存 | 片段没有注册模型工具。用户可选中草稿文字，经“交给会话”加入草稿再发送。保存后，Agent 也可按已有项目范围读取文件 |
| 通过 Modot 注册并授权的 MCP 工具 | 在插件管理中控制安装和授权 | 会话有权使用时，Agent 可调用 `inspect_plugin_tools` 读名称与参数声明，再用 `call_plugin_tool` 取回结果。回执保留插件身份、安装指纹、修订、服务名、工具名和远端返回的数据，包括失败结果。可能写入的调用还需相应授权和人工批准 |
| 工作间里的 VS Code 测试扩展 | 在应用卡片安装、启用，逐次批准运行 | Agent 可以要求扩展运行一个已保存的测试文件，按原运行 ID 读取失败断言、位置及同一次运行中的通过项。已用原版 Jest Runner 和 Vitest 官方扩展实测。[版本与复测步骤](application-testing.md) |
| 完整 IDE 里的语言和构建扩展 | 由扩展宿主运行 | 独立 Theia 实验取回过定义位置和编译退出码。正式工作间中的语言查询、构建和调试工具尚待接入 |

人把一段代码发给 Agent 与 Agent 主动调用插件是两个动作。只有后者能产生带插件身份的工具回执。父应用有图标、子插件已安装或某个面板显示了结果，都不会单独给会话增加权限。[实际工具调用与回执](../loop/plugin_runtime.py) · [模型侧保留结果的逻辑](../loop/tool_results.py) · [独立 Theia 实验记录](../.scratch/theia-openvsx-smoke/report.md)

例如，未来剪辑应用的字幕插件可以把识别结果显示在时间轴上。要让 Agent 取得用户刚才生成的字幕，应用还需公开“读取这条时间轴的字幕”这样的工具，把请求绑定到相应文档，并返回带起止时间的文字。当前通用的第三方应用与子插件绑定仍在设计中。[应用底座与时间轴样例](application-foundation-proposal.md)

## 需要补全、格式化、测试或调试服务时

测试已接入按需启动的 Theia 1.77.0 宿主。默认打开工作间只启动轻量编辑器。早期独立实验也验证过原版 TypeScript 和 npm 扩展的语言、任务能力。将更多 IDE 能力接到正式产品时按以下步骤核对。[已实现的测试接入](application-testing.md)

1. **打开。** 用户第一次选“完整 IDE 扩展”时选择安装或启动宿主，核对当前项目、实际检出目录与支持的 VS Code 接口版本。接入同一物理目录。已有未保存草稿时，给出保存或继续在原编辑器编辑的选择。
2. **安装与使用。** 在父卡片下交给宿主从 Open VSX 或发布者授权分发的原始 VSIX 安装。宿主返回包身份、版本和已激活的语言、任务或视图。验证时用真实文件做一次格式化、跳转或测试，然后记录可工作的版本组合。Microsoft 将自己的 Visual Studio Marketplace 限定给其指定产品，Modot 的分发设计采用 Open VSX 和发布者提供的包。[Theia 的 VSIX 安装说明](https://theia-ide.org/docs/user_install_vscode_extensions/) · [微软关于扩展分发的说明](https://code.visualstudio.com/docs/supporting/faq)
3. **让 Agent 使用。** 优先复用扩展已声明的工具及参数。对语言查询、编译任务和测试结果，由宿主提供按能力分类的通用桥。每次返回父应用、子插件及版本、工作区、调用身份和真实结果。执行权限、工作区信任和扩展自身的系统权限分别核对。没有结构化声明的命令先保留给人使用。[VS Code Extension Host](https://code.visualstudio.com/api/advanced-topics/extension-host) · [扩展声明模型工具](https://code.visualstudio.com/api/extension-guides/ai/tools)
4. **退出。** 停用某个子插件时撤下它的工具，核对正在执行的任务和已有结果。卸载父宿主前列出确实属于它的子插件、缓存和进行中任务，保留用户源码与已产生的可追溯结果。回到轻量模式后无需让完整 IDE 进程常驻。

## 复测

构建 `desktop/renderer-v2` 后，用仓库已有的 Electron 运行 `tools/test_workroom_editor_vsix.cjs`，第一个参数传入 `xabikos.JavaScriptSnippets-1.8.0.vsix` 的本地路径。驱动先校验原包 SHA-256，再用隐藏窗口、独立桌面配置和临时项目，从实际插件管理页安装、编辑、保存、重启页面、停用与卸载。可执行包和指向包外的片段声明也有拒绝用例。测试结束后保留临时目录中的卡片截图。[桌面验收驱动](../tools/test_workroom_editor_vsix.cjs) · [Open VSX 原包](https://open-vsx.org/api/xabikos/JavaScriptSnippets/1.8.0/file/xabikos.JavaScriptSnippets-1.8.0.vsix)

Agent 结果可独立用仓库的 Python 环境复测。`python -m unittest tools.test_plugin_entry_slimming.ModelProjection tools.test_plugin_packages.PluginTests.test_real_http_call_requires_current_grant_exact_schema_and_readonly_claim tools.test_plugin_connections.Connections.test_write_needs_separate_grant_and_human_approval_even_in_full_mode` 覆盖真实本地 MCP 请求、工具声明变动、写入批准和传给模型的错误结果。
