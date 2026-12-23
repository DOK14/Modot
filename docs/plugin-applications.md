# 插件应用与扩展

插件包是安装和更新的单位。经桌面宿主适配的插件应用可以在导航栏提供独立页面，用来查看服务状态、进行配置，或把预设任务带入当前会话草稿。页面和导航入口绑定到已经核对的插件安装版本。 [应用页面注册](../desktop/renderer-v2/src/pluginApplications.ts)

同一个包也可以提供 MCP 工具、Skill、上下文或委派方法。在插件管理中按能力类别启用所需组件，会话根据当前授权取得可用工具。 [扩展架构](agent-extension-architecture.md) · [委派插件契约](worker-plugin-contract.md)

插件包可以在贡献目录声明包标识和页面标识。要显示可交互的页面，还需桌面宿主为该包注册适配器。当前随附的应用示例如下。 [页面贡献声明](../loop/plugin_contributions.py) · [桌面注册入口](../desktop/renderer-v2/src/useDesktopApplications.ts)

## 随附示例 GitHub 插件

导航里还没有 GitHub 时，可从插件管理安装随附的 GitHub 包。

1. 打开 GitHub 应用页，点「连接 GitHub 账号」，在系统浏览器输入短码并批准。连接成功时可以还没有选仓库。设备授权凭据在 Windows 上由宿主加密保管。
2. 需要访问仓库时，在同一页点「添加仓库」或「管理仓库」，到 GitHub 选定 App 可以访问的仓库。回到 Modot 后，可点「刷新已授权仓库」核对范围。
3. 需要在会话中使用 GitHub 工具时，在插件管理启用 MCP。可在应用页把常用任务加入草稿，然后补上仓库链接、`owner/repo` 或仓库简称。Agent 会按需在已授权范围内查询。

仓库访问由 GitHub 账号权限和 App 安装范围共同决定。调整仓库授权后，后续查询和读取使用 GitHub 当前返回的范围。 [应用页](../desktop/renderer-v2/src/PluginApplicationHome.tsx) · [账号与仓库授权实现](../loop/plugin_connections.py)
