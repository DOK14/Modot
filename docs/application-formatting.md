# 在工作间预览当前草稿的格式化差异

人和 Agent 可以用同一个 VS Code 格式化扩展处理编辑器里打开的文件。扩展读到光标所在文件的当前草稿，包括尚未保存的输入。用户先看差异，再决定是否应用到草稿，最后用工作间的「保存」写回文件。

## 用 Prettier 试一次

1. 准备可选的 Theia 宿主。在 **插件管理 → 代码工作间 → 添加** 中选择原版 Prettier VSIX，点 **安装格式化子插件**，再点 **启用格式化工具**。本例使用官方的 `esbenp.prettier-vscode` 12.4.0。安装、启用和工具发现都可以在宿主进程关闭时完成。[宿主构建说明](application-testing.md#准备可选宿主与复测) · [官方版本](https://github.com/prettier/prettier-vscode/releases/tag/v12.4.0)
2. 在项目根目录放一份内容为 `{"singleQuote":true,"semi":false}` 的 `.prettierrc`。打开一个已有的 `.js` 文件，在编辑器里输入下面第一行，保留为未保存草稿。点 **格式化当前文件…**，差异中应有下面的替换。

   ```diff
   -const draft={name:"剪辑",items:[1,2]}
   +const draft = { name: '剪辑', items: [1, 2] }
   ```

3. 点 **放弃预览**，草稿原样保留。想让 Agent 做同一件事时，把工作间设为 **跟随当前会话**，让该会话选择这个 Git 目录并授权执行。点右上角的 **会话** 可以展开或收起当前主会话。它与对话页共用同一个输入框，写到一半可以点侧栏标题旁的「在对话页打开」接着写，也能在那里翻阅完整历史。启用插件后从右栏发送「用 Prettier 预览当前草稿的格式化差异，告诉我改了哪里」。需要批准时，展开右栏，核对扩展、目标文件，再点 **批准这一次**。本机原生扩展以当前系统用户身份运行。
4. 收起会话后，Agent 会继续执行，底部的 **运行与输出** 仍可用于调试。打开右栏能看到 Agent 的回复，编辑器里能看到同一份差异。点 **应用到草稿** 后仍可继续编辑或撤销。点 **保存** 时才写入磁盘。预览后继续输入、撤销或换文件都会让原预览失效。保存前如果磁盘被其他程序改过，工作间会展示磁盘版本与草稿供比较。
5. 在应用卡片中点 **停用格式化工具**。进行中的宿主会退出，尚未应用的预览失效，本轮重用旧工具也会被拒绝。后续轮次的工具目录会撤下该扩展。

## 可供其他应用复用的接口

应用在 `APPLICATION_SLOTS` 中登记 `vscode.formatting/1`。这个槽位接受声明 `Formatters` 类别、含 Node 入口、能独立运行的 VSIX，原包最大 8 MiB。超过桌面桥单次容量的包会分段传输，安装前核对完整原包的 SHA-256。只有实际请求格式化且编辑器确认草稿版本后，宿主才会启动。[应用槽位登记](../loop/app_hosted_extensions.py) · [通用宿主](../loop/extension_host.py)

| 入口 | 输入与结果 |
| --- | --- |
| `current_document` | 返回跟随本会话的文件路径、代码资源和草稿版本 `documentId`。多个窗口同时认领这份工作时，需要先明确保留一个入口。 |
| `preview_format` | 接收上一步的 `document_id`。每次运行需要批准，返回 `previewId`。 |
| `read_format_preview` | 接收 `preview_id`。运行中可再读，完成后返回提供者、语言和差异。模型一次最多收到 8,000 个字符，超过时带截断标记。编辑器可以查看完整差异。 |
| 工作间确认 | 发起预览的草稿版本、扩展安装修订和文件仍相符时，可以应用到草稿。用户最后从原编辑器保存，沿用其文件版本检查、编码和行尾处理。 |

接入另一个编辑器时，由它提供当前文件的 URI、语言和单调递增的草稿版本，收到申请后再交付这一版的文本。宿主用真实项目 URI 打开只读的内存文档，让扩展能解析项目配置，再调用所选发布者注册的 `DocumentFormattingEditProvider`。宿主把扩展返回的 UTF-16 范围换算成文本差异。一次调用只部署一个扩展，结束时回收进程。当前支持完整文档格式化，草稿及结果各不超过 256 KiB。扩展返回空编辑时，界面显示「扩展未给出修改」。[编辑器桥接](../desktop/app-hosts/theia-testing/bridge/formatting.js) · [版本与预览处理](../loop/app_formatting.py)

## 复测

构建主前端和可选宿主后，从仓库根目录运行以下命令。第二条使用当前配置的模型，向它发送临时项目的合成草稿差异。驱动每次生成新的字符串，核对模型读到的差异、编辑器预览和最终磁盘内容，并记录停用后的工具目录与宿主退出情况。[桌面验收驱动](../tools/test_app_formatting_agent.cjs)

```powershell
desktop/node_modules/electron/dist/electron.exe tools/test_app_formatting_agent.cjs <Prettier-12.4.0原版VSIX路径>
desktop/node_modules/electron/dist/electron.exe tools/test_app_formatting_agent.cjs <Prettier-12.4.0原版VSIX路径> --live
```

Windows 验收使用的原包 SHA-256 为 `46d22a567b35ebe5bdffd7280457742cd67e65d7e1b250bb775ab2be86479a42`。宿主构建完成会生成 `lib/formatting-v1.ready`。独立部署可使用 `%LOCALAPPDATA%/Modot/hosts/theia-editor-v1`，也可以用 `MODOT_THEIA_TEST_HOST` 指定本次构建目录。
