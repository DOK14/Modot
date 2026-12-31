# 在 Apple Silicon 上构建 Modot.app

用 Mac 在本机从源码组装应用并完成 ad-hoc 签名。构建脚本在临时目录安装依赖，完成后会在 Finder 中选中新的 `Modot.app`。已有应用和会话原样保留。

## 一次性准备

- Apple Silicon 的 Mac，macOS 14 或更新版本。锁定的 [PyAV 19.0.2](https://pypi.org/project/av/19.0.2/#files) 使用 macOS 14 起的 arm64 二进制包。
- 安装 arm64 版 Node.js 22.12 或更新版本，带 npm。用 `node -p 'process.platform + " " + process.arch'` 核对输出为 `darwin arm64`。
- 执行 `/usr/bin/git --version`。如果尚未安装 Apple 命令行工具，先执行 `xcode-select --install` 并完成系统提示。
- 首次构建需要连接 npm、GitHub 和 PyPI。脚本下载并校验 [独立 CPython](https://github.com/astral-sh/python-build-standalone/releases/tag/20261215) 3.13.18，随应用放入 Python 和所需的二进制依赖。无需预装 Python 或购买开发者证书。

使用当前开发工作树时，确认根目录有 `Build-Modot.command`，直接进入下一节。已导出的 M2 源码包和补丁只包含 M0 到 M2，不含下文的 M3 开发改动。

只有从公开版 1.0.8 的干净源码（`0de48112`）开始时，才需要将配套补丁放进「下载」，在源码根目录执行下面两条命令。该补丁包含 M0 到 M2，不要叠加旧补丁。

```sh
git apply --check "$HOME/Downloads/modot-macos-m2.patch" &&
git apply "$HOME/Downloads/modot-macos-m2.patch"
```

## 一键构建

在 Finder 双击源码根目录的 **Build-Modot.command**。若解压后没有执行权限，或通过终端配置了 Node.js，也可以在源码根目录运行同一入口。

```sh
bash ./Build-Modot.command
```

界面编译后，脚本检查随包 Python、后端和 Atlas，组装桌面应用，按[从内到外的顺序](https://developer.apple.com/library/archive/technotes/tn2206/_index.html)对原生二进制、框架、助手及外层应用执行 `codesign --sign -`。复制到 `~/Applications/Modot-local-XXXXXX/Modot.app` 后再检查最终签名。每次构建使用单独目录。该签名只用于本机，流程不上传应用或申请公证。

## M2 工作间

- 选择本机 Git 项目，打开项目会话。在「工作位置」选择或创建工作树，再进入工作间。文件树、保存、Git 差异、终端和 Atlas 应指向同一个检出目录。公开版 1.0.8 重新打开后需从左侧选回原会话，已绑定的工作树会随会话恢复。
- ⌘P 打开文件，⇧⌘P 打开命令面板，⌘S 保存。终端快捷键保留 Control 加反引号。已有自定义快捷键优先。
- 在运行面板选「终端」，点击「新建真实终端」。交互式终端使用本机 `/bin/sh`，以当前用户身份执行，按 Control+C 可中断前台命令。它需要完全访问权限和创建确认。会话侧栏按当前会话授权，独立工作间按全局授权。
- 浏览文件、预览、Git 差异、查看图谱和历史检查回执无需打开真实终端。打开完全访问会让本机脚本直接作用于实际目录，请只在自己信任的项目中使用。

## M3 受限检查、草稿和附件（开发中）

- 在已提交的 Git 项目根目录，用询问或自动模式运行项目检查。普通 `run_project_check` 在只读副本中执行，可写区域是临时目录和 `.harness-check`。选择可写副本只会改变本次副本。沿用原来的复制排除项和检查产物规则，不复制 `.git`、`.env` 或虚拟环境，不自动写回。
- 工作树初始化脚本用 `/bin/sh` 在可写副本中试跑。成功后，核对界面仍会提示实际工作树尚未初始化。可手动准备后选择「跳过初始化并切换」。需要联网下载依赖的步骤在隔离模式下不能完成。
- macOS 调用 `/usr/bin/sandbox-exec`，使用默认拒绝的策略。找不到隔离器、策略加载失败或请求尚不支持的执行方式时，不会改在宿主运行。回执的 `seatbelt-task-copy` 标识所选执行方式，成功还需核对退出码及输出。进程数与内存按控制器会话采样，不能等同于 Windows Job 的硬限制。主动脱离会话的子进程回收尚未验证。
- 普通文件夹和只选择的 Git 子目录可以直接运行检查，无需初始化仓库。未开启草稿时，按本次可见文件做两次独立扫描，核对文件名、身份、时间戳和内容摘要。指定旧版本而源码已变时拒绝启动。没有持续监听，不能沿用上次扫描结果，大目录会增加准备时间。
- 开启「沙箱草稿」后，项目命令通过 [macFUSE](https://macfuse.github.io/) 按需读取原文件和会话草稿。运行时在挂载卷里修改，沿用任务结束时的写回、保留和撤销流程。只读检查不能修改草稿，临时检查材料和任务产物与项目文件分开。命令回执为 `seatbelt-project-overlay`。仅这项功能需要系统已安装且可用的 macFUSE。构建时安装 Python 绑定 [mfusepy](https://pypi.org/project/mfusepy/3.2.0/)，不会安装系统驱动或改变系统安全设置。缺少挂载支持时命令停止。
- 文档、表格、图片和视频解析使用固定脚本和单独的隔离进程。小文件沿用校验过的输入副本，本地原件及流式导入文件通过已核对的只读文件描述符传入，解析器无需访问原件所在目录。解析与普通项目检查均不依赖 macFUSE。
- 命名准备环境、持续目录监听和外部桌面控制仍待适配。没有持续监听时，系统不能为写回后的源码提供基于连续监听的检查复用证明。

在源码根目录运行专项测试，`HARNESS_PYTHON` 指向本机 Python 3.12 或 3.13。WSL 需要支持用户命名空间的 Linux 和系统路径中的 Bubblewrap，草稿测试还需要 FUSE 3、可用的 `/dev/fuse` 和 mfusepy。回执为 `bubblewrap-task-copy` 或 `bubblewrap-project-overlay`。WSL 验证共用流程，不能验证 macOS 策略。

```sh
"$HARNESS_PYTHON" -B -m unittest -v tools.test_posix_sandbox
# 仅测试草稿挂载时执行
"$HARNESS_PYTHON" -B -m unittest -v tools.test_posix_mount
```

## Apple Silicon 真机验收

在图形桌面上打开终端，从源码根目录执行。将下方示例路径换成上一步终端末尾的实际路径，也可以把 Finder 选中的应用拖到命令后面。

```sh
node tools/test_macos_build.cjs "$HOME/Applications/Modot-local-XXXXXX/Modot.app"
```

已配置 macFUSE 的测试机可在命令末尾加 `--draft`，一并测试包内草稿挂载、产物、写回和撤销。未加该参数时测试会明确提示未验证挂载。

1. 检查包标识、图标、界面资源、后端清单、原生二进制架构和自签结果，实际用包内解释器加载依赖并读取进程身份。当前工作树还会用包内后端运行 M3 专项测试，核对只读、断网、临时产物、停止和退出清理。
2. 在临时用户配置中启动应用，使用本机回环模型验证首问、重开续问、回答中途异常退出、进程回收和重开后不重复请求。不会向外部模型发送消息。
3. 在含中文、空格和井号的临时项目创建工作树，用工作间快捷键打开、编辑和保存文件，核对 Git 差异和原目录。在这个临时配置中先验证权限拦截，再明确授权，输入终端命令，检查当前目录和尺寸，结束终端并从工作间定位 Atlas 的新函数。
4. 另开临时配置，验证图片、二进制、大文本和代码等 20 项文件预览。再次执行 `codesign --verify --deep --strict`，确认运行后应用仍通过验签。最后应出现 `PASS native signed app and post-launch verification`。
5. 另用 Finder 双击打开应用，在设置里配置自己的模型并发送消息。用 ⌘Q 退出，重新打开，核对原会话、设置和续问。配置和会话保存在 Electron 用户目录的 `data` 下。
6. 在测试项目打开两个真实终端。在一个终端运行 `sleep 60`，按 Control+C 后应仍能输入 `pwd`。再运行 `sleep 60 & echo $!`，记下进程号，结束这个终端。用另一个终端核对该进程已退出，另一个终端可以继续使用。手动检查中文输入、键盘菜单冲突、Retina 缩放、图谱跳行及切回原工作树。
7. 在 Mac 的临时 Git 项目用受限会话运行指定 Python 单测，从 Atlas 打开对应回执。再用 `echo trial > setup-proof` 初始化新工作树，确认提示只在副本中验证，两处实际目录都没有 `setup-proof`。核对 APFS、中文路径、后台子进程退出、停止和应用意外退出的行为。
8. 在普通文件夹和只选中的 Git 子目录检查文件，修改相同长度的内容，核对旧版本被拒绝、重新检查读到新内容。打开草稿，让子进程编辑，核对任务中原件未变、完成后写回、撤销后恢复。检查 APFS 的大小写、文件权限、原子交换、卸载和异常退出恢复。无 macFUSE 时检查错误提示及未启动命令的事实。
9. 使用含中文路径的原件和上传副本，分别检查 CSV、PDF、DOCX、XLSX、图片预览及视频抽帧，核对解析期间撤销、原件移动及服务重开。确认包内原生库在 Seatbelt 下可加载，解析器不需要授权原件的相邻文件。

WSL 可以验证前端构建、Mac 应用结构和共用的工作间与对话逻辑。macOS 的原生模块加载、[进程身份](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/sys/proc_info.h)、控制终端、Seatbelt 策略、文件系统行为、本机签名和 Finder 实际启动需要 Mac 复核。

## 开发者可选的源码启动

下面是 M0 的开发入口，构建应用无需执行。准备 arm64 的 Python 3.12 或 3.13。源码目录可含中文和空格，避免使用 `#`，当前 Vite 会把后面的部分当成 URL 片段。

为本次源码启动准备独立环境。普通文本聊天的回环用例可以用空的 Python 虚拟环境。读取带 YAML 元数据的技能还需要 PyYAML。公开版 1.0.8 的 Windows 发行清单包含 pywinpty，Mac 上不要直接安装那份清单。

```sh
python3 -m venv "$HOME/.venvs/modot-m0"
export HARNESS_PYTHON="$HOME/.venvs/modot-m0/bin/python3"
export HARNESS_GIT="$(command -v git)"
node -p 'process.platform + " " + process.arch'
"$HARNESS_PYTHON" -c 'import platform, sys; print(sys.version, platform.machine())'
"$HARNESS_PYTHON" -m pip install PyYAML==6.0.3
npm --prefix desktop ci
npm --prefix desktop run setup:v2
npm --prefix desktop exec -- install-electron
npm --prefix desktop run build:v2
```

Node 应显示 `darwin arm64`，Python 应显示 `arm64`。在 Mac 上本机安装前端依赖，不能沿用 Windows 的 node_modules。若已有 `desktop/python-path.txt`，启动器会优先使用里面的解释器。

### 验证源码启动

在有图形登录会话的终端执行。使用临时配置和本机回环服务，不需要填模型密钥。

```sh
"$HARNESS_PYTHON" -W error::ResourceWarning -m unittest -v tools.test_desktop_posix
node tools/test_desktop_source_electron.cjs
```

1. Python 测试会启动真实服务，核对创建时间、令牌、错误的启动者、控制管道断开和控制器异常退出。
2. Electron 测试第一次从输入框发送消息，第二次打开同一会话并续问。应只收到两次请求，第二次要包含第一轮原文和回答。
3. 第三次在模型仍未返回时结束测试用的 Electron，检查服务和正在工作的进程都消失。第四次打开应保留已完成的回答，进度已停止，模型没有收到第四次请求。

完整测试的最后一行应包含 `PASS crash recovery`。如需排查，可在命令输出首行的临时目录里查看 `main.stdout.log`、`main.stderr.log` 和 `data/runs/desktop-owners/*/exit.json`。只在对应的测试目录里核对，不要上传令牌、密钥和会话内容。

### 打开开发版

在同一个终端运行以下命令。首次使用可在设置里配置自己的模型。

```sh
npm --prefix desktop start
```

从输入框发一句话，等回答结束，用 ⌘Q 退出。再启动后从左侧打开原会话并追问。若设置为关闭窗口时保留后台，可点 Dock 图标找回窗口。源码启动默认把会话和模型配置放在 Electron 用户配置目录的 `data` 下。临时测试会显式指定其他目录。
