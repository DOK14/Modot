# 让 Agent 用工作间里的测试插件

工作间可以直接安装发布者的 VSIX。用户决定哪个插件能跑测试，Agent 指定项目里的测试文件，扩展把用例状态、失败断言和源码位置交回来。细节以扩展实际报告的内容为准。普通编辑、浏览插件、安装原包和读取已完成的结果都无需启动 IDE。

同一张卡片也支持文档格式化。Prettier 示例演示如何与 Agent 共用未保存草稿、查看差异和确认保存。[工作间格式化](application-formatting.md)

## 从卡片跑一条会失败的测试

1. 取得原版 **Jest / Vitest Runner 0.4.151**。本次验证使用发布者 `firsttris` 在 Open VSX 分发的包，SHA-256 为 `e6bd5344f7f438daff72c472c25432d145798dfd5aaec1ead04261d51471d4f7`。[原版扩展](https://open-vsx.org/extension/firsttris/vscode-jest-runner) · [发布者项目](https://github.com/firsttris/vscode-jest-runner)
2. 打开 **插件管理 → 代码工作间 → 添加**，选择 VSIX。在预览里点 **安装测试子插件**。安装后默认停用。点子插件上的 **启用 Agent 测试工具**，下一轮会话即可发现它。
3. 给该会话选中实际的 Git 检出目录并开启代码执行权限。先保存测试文件。这个扩展默认关闭 Test Explorer，需要在项目设置里打开 `jestrunner.enableTestExplorer`。验收项目使用 Node 自带的测试框架，两条测试都在 `test/checkout.test.mjs`。
4. 向 Agent 说“用工作间的 Jest Runner 跑 `test/checkout.test.mjs`，告诉我哪条断言失败、期望值和实际值是多少”。执行批准会列出子插件、实际检出目录和文件。批准后才启动宿主。扩展及项目测试以当前操作系统用户身份运行，只应批准信任的原包和项目。
5. 点卡片里的 **停用测试工具**。当前会话再用旧的工具声明会被拒绝。下次开工时，这个子插件从会话工具清单撤下。如果还有别的工具包，通用的插件调用入口仍可服务于那些包。

Windows 桌面实测中，默认 L0 使用 DeepSeek Flash 调用了原版扩展。扩展在第 3 行的 `keeps the checkout total` 返回了 `Expected: 45`、`Received: 5` 和 `Operator: strictEqual`，同文件的 `empty basket stays zero` 通过。模型从工具回执取得了这些值。复测驱动每次生成新的期望值，任务文字里没有答案。[桌面与 Agent 复测驱动](../tools/test_app_testing_agent.cjs)

## 换成 Vitest 官方扩展

从同一张工作间卡片安装 **Vitest 1.52.2**。本次取自 VS Code Marketplace，发布者为 `vitest`，扩展 ID 为 `vitest.explorer`，原包 SHA-256 为 `fcae41a6f584b7b0b19b84e52235082f8af12acfe8589930687161733003d331`。项目使用 Vitest 4.1.0，检出目录里有已安装的项目依赖、`vitest.config.mjs` 和一个已保存的测试文件。测试框架属于项目依赖，VSIX 属于工作间。安装、启用、会话授权和逐次批准沿用上面的步骤。[官方扩展](https://marketplace.visualstudio.com/items?itemName=vitest.explorer) · [验收项目](../tools/fixtures/application-testing/vitest/project/package.json)

默认 L0 使用同一对工具调用了官方扩展，凭同一个 `runId` 读回两条用例。扩展报告 `keeps the checkout total` 在 `test/checkout.test.mjs` 第 3 行第 54 列失败，`toBe` 期望 48，实际为 5，`empty basket stays zero` 通过。卡片停用后，新一轮的插件清单为空；在受控复测中，同一轮重用原工具声明也被拒绝。两种测试框架都由各自发布者的运行配置执行。

这次复测找到了一处宿主兼容问题。Vitest 刷新测试树时会撤销旧运行配置并注册新配置。原桥接一发现控制器就强制刷新，曾拿到失效的配置，Agent 最终收到「扩展未创建测试运行」。在 Theia 1.77.0 上，只等待这次强制刷新结束也可能见到多个运行配置。现在桥接先等待扩展自行发现目标文件，仅在初次发现窗口内找不到它时补一次刷新，再从当前控制器选择唯一可用的运行配置。这个规则适用于该槽位的所有扩展。[Vitest 的刷新流程](https://github.com/vitest-dev/vscode/blob/v1.52.2/packages/extension/src/extension.ts#L108-L146) · [宿主的发现与运行逻辑](../desktop/app-hosts/theia-testing/bridge/frontend.js)

## 其他应用怎样复用

| 归谁处理 | 公开的接口与责任 |
| --- | --- |
| 应用与宿主 | 宿主在 `APPLICATION_SLOTS` 登记父应用和可接收的扩展种类。代码工作间登记的是 `code-workroom` 和 `vscode.testing/1`。第二个接收同类测试扩展的应用可复用同一个适配器。视频编辑等应用若公开新能力，可登记自己的槽位和适配器。 |
| 应用卡片 | `GET /api/v2/plugins/applications/{parent}/children` 返回实际安装的子插件、槽位和可用状态。同一路径的 POST 提交槽位、原包和 SHA-256。宿主复核原包并登记父应用、子插件 ID、版本与指纹。不同父应用的安装身份各自独立。启用、停用和卸载复用已有安装修订与确认流程。 |
| Agent | `list_plugins` 获取本轮可用安装，`inspect_plugin_tools` 读取服务 `app-tools` 的工具声明，`call_plugin_tool` 携带本轮的 `schema_hash` 调用。应用槽位对外提供的是同一套发现、授权和结果接口。测试槽位在本地调用宿主，无需另开一个可访问的 MCP 控制端口。 |
| 测试扩展 | 继续使用 VS Code Testing API 登记控制器、可测试项、运行配置和结果。Modot 选中目标文件，由扩展的运行配置执行它。接入代码按 Testing API 编写，扩展的命令名、断言库和输出文本均由发布者决定。 |

接入另一类应用时，适配器提供原包文件名与大小上限、原包检查、可用性查询和工具客户端。客户端向共同授权层提供工具声明、批准时显示的执行目标、实际调用和回执。原包上传使用 Base64，`sha256` 使用原包字节的十六进制摘要。一个测试还验证了相同原包同时装在两个父应用时，停用或卸载其中一份只影响该父应用。[跨应用隔离测试](../tools/test_app_testing_slot.py)

Agent 调用 `run_tests(resource_id, test_file)` 会先得到此次运行的 `runId`。`read_test_run(run_id)` 读取同一次运行，轮询不会重跑。回执包含父应用、槽位、原包身份与指纹、测试文件、控制器和它自己的运行 ID，以及每条用例的状态、消息和位置。行列从 1 起算。测试收集正常结束时，回执可以同时包含通过和失败的用例。若扩展没有发现测试、缺少运行配置或宿主超时，Agent 会得到具体错误。[应用归属接口](../loop/app_hosted_extensions.py) · [测试工具与授权](../loop/app_testing.py) · [测试控制器桥接](../desktop/app-hosts/theia-testing/bridge/frontend.js)

每次运行使用独立的临时配置、一个经复验的扩展和同一份用户已保存的检出目录。宿主完成后回收整棵进程树。运行编号只能由同一会话的同一轮、同一子插件安装修订读取。停用、撤回项目授权或结束该轮时，在途宿主也会在授权复查时终止。已经进入会话的结果可从原动作记录回看。服务重启后要用新的调用启动测试。

## 准备可选宿主与复测

轻量编辑器可以单独使用。开发环境首次启用原生测试扩展时，在 Node.js 24 环境的 `desktop/app-hosts/theia-testing` 下执行以下命令。在 Windows 上，从源码安装原生依赖需要 Python 3、Visual Studio C++ 构建工具以及对应的 Windows SDK。该目录有独立的依赖锁文件。[宿主依赖清单](../desktop/app-hosts/theia-testing/package.json) · [Theia 应用构建](https://theia-ide.org/docs/composing_applications/)

```sh
npm ci --install-links
npm run build
```

源码模式可直接识别就地构建。独立部署可以把宿主放在 Windows 的 `%LOCALAPPDATA%/Modot/hosts/theia-testing-v1`，或由宿主管理者设置 `MODOT_THEIA_TEST_HOST` 指向完整构建目录。`MODOT_TEST_NODE` 和 `MODOT_TEST_ELECTRON` 可指定本机运行程序。归档和工具参数不能设置这些位置。它们是可选宿主的部署配置。

构建主前端后，以仓库根目录为起点运行下列命令。默认验收用本地脚本产生模型请求，经过真实 L0、批准、原版扩展和 Testing API，还会在同一轮中重用停用前的工具声明。`--live` 使用 Modot 当前配置的真实模型发送两轮合成测试任务，并保存模型回复和扩展原始断言。`--interrupt` 会等慢测试写出自己的进程号，再从卡片停用插件，验证原结果工具拒绝访问、宿主和测试进程都已退出。驱动只批准临时项目中那一个文件的测试，独立桌面配置和结果目录会打印在终端中。[验收入口](../tools/test_app_testing_agent.cjs)

```powershell
desktop/node_modules/electron/dist/electron.exe tools/test_app_testing_agent.cjs <原版VSIX路径>
desktop/node_modules/electron/dist/electron.exe tools/test_app_testing_agent.cjs <原版VSIX路径> --live
desktop/node_modules/electron/dist/electron.exe tools/test_app_testing_agent.cjs <原版VSIX路径> --interrupt
```

复测 Vitest 官方扩展时，先安装样例项目自己的依赖。把 `--sample` 指向对应样例目录，驱动会核对原包指纹，把项目复制到独立目录，并随机生成失败断言的期望值。去掉 `--live` 可验证同轮重用旧工具声明，换成 `--interrupt` 可验证在途测试进程被收回。[样例定义](../tools/fixtures/application-testing/vitest/case.json)

```powershell
npm ci --prefix tools/fixtures/application-testing/vitest/project
desktop/node_modules/electron/dist/electron.exe tools/test_app_testing_agent.cjs <Vitest原版VSIX路径> --sample tools/fixtures/application-testing/vitest --live
```

当前接入支持声明 Testing 类别、带 Node 入口、无其他扩展依赖的原包，卡片传输上限为 2 MiB。一个文件须能由一个控制器和一个运行配置唯一认领。只在扩展实际登记了控制器并发现匹配用例时才执行。正式验证覆盖 Windows 和上面列明的扩展版本。其他编辑器能力与平台仍需分别验证。[VS Code Testing API](https://code.visualstudio.com/api/extension-guides/testing)
