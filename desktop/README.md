# Modot 桌面端

首次安装依赖和启动开发预览见[仓库快速开始](../README.md#快速开始)。预览使用独立的数据目录，具体位置见[前端预览说明](../docs/frontend-preview.md)。

已安装开发依赖时，在本目录运行 `npm start` 会构建前端并启动桌面端。

| 位置 | 职责 |
| --- | --- |
| `renderer-v2/src/` | React 会话界面、设置和工作间 |
| `main.js` 与 `preload-v2.cjs` | 窗口、后端进程和受限的桌面桥接 |
| `../bin/server.py` 与 `../loop/` | 会话、运行、工具和权限 |
| `release-files.json` | 随应用交付的桌面与后端源码清单 |

Electron 加载 `renderer-v2/dist/index.html`。界面通过 `window.workbench` 向主进程发送请求，再由主进程交给本机 Python 服务。

修改工作台接口后，在仓库根目录运行 `python tools/generate_workbench_protocol.py`，同步接口定义和前端类型。离屏验证入口见 `tools/test_react_chat_layout_electron.cjs` 和 `tools/test_skill_tools_electron.cjs`。

Windows 构建脚本在本目录运行。`npm run pack` 生成解包目录，`npm run dist` 生成安装包。
