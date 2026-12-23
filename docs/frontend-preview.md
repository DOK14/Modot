# 本地前端预览

在仓库根目录双击 **Modot-Preview.bat**。它使用现有 Electron 构建并打开当前前端源码，不制作 EXE 安装包，也不自动安装依赖。

默认预览资料保存在 `%LOCALAPPDATA%/Modot/frontend-preview`，其中 `data` 是预览业务数据，`profile` 是界面配置，`preview.log` 是启动日志。模型档案、凭据、习惯/索引、用户事实、Skill、Hook 和授权记录也分别指向这个目录。再次打开会保留预览草稿；已运行时再次启动会唤回预览窗口。预览使用端口 18798，不接管日常实例，也不导入私人模型 Key。

界面是真实前端和本地后端。可以浏览对话、工作间、记忆和插件管理；需要调用模型时，由用户在预览设置中配置。真实插件页面与宿主槽位仍按产品中的状态显示，不因为预览而虚构为已接入。

新建工作文件默认存放在同一份 Modot 数据目录的 `workspaces` 中。对本启动器而言，默认是 `%LOCALAPPDATA%/Modot/frontend-preview/data/workspaces`，不使用系统“文档”目录。新项目在 `projects/<项目名称>` 下创建，独立会话在 `conversations/<会话目录>` 下创建；项目内会话共用该项目实际目录，工作间直接打开相同位置。新建项目只需填写名称，也可以打开已有文件夹。设置 → 常规 → 工作总目录可以选择后续新建位置，既有项目、会话与文件不会搬迁。同名目录自动另取名称，不覆盖已有内容。

本机应已有 `desktop/node_modules` 和 `desktop/renderer-v2/node_modules`。缺少时分别在对应目录运行 `npm ci`。Python 沿用已有开发设置；也会探测本机已安装的开发运行时。若仍找不到 Python 3.10+，在不进 Git 的 `desktop/python-path.txt` 中写入真实解释器路径。

可选环境变量：`MODOT_PREVIEW_HOME` 指定独立资料根目录，`MODOT_PREVIEW_PORT` 更换预览端口。请保持它们与日常实例分开。`Modot-Preview.bat --smoke` 会隐藏启动、验证真实 IPC/资料隔离/记忆管理入口，然后退出，不调用模型；默认使用单独的临时目录保存结果与截图。

构建保留旧的哈希资源，避免影响已打开的开发窗口；不会清理历史验收案例。关闭窗口沿用原有“后台保留／结束并退出”选项。
