# Windows 本机验收（2026-11-03）

测试基线为 master `9e96c38`，加上本报告随附的两项修正。运行环境：Windows、Python 3.13、Electron 45.0.0。官方 Electron ZIP 的 SHA256 与同一 release 的 SHASUMS256.txt 一致：`ae53887a23bb640369c93dbd38c408a2af5c0deb86f2fa76c6c244cb444b7f47`。

## 结果

| 验收 | 结果与范围 |
| --- | --- |
| AppContainer 原生探针 | 13 项通过。系统进程能启动；测试目录文件容器外可读、容器内不可读；系统文件内外均可读。 |
| Job Object 与工具边界 | 27 项通过。窗口枚举从 23 个降为 0；64 MiB 内存限制和进程数限制生效；凭据环境过滤、MCP 过闸和代理离线开关符合探针断言。 |
| Electron 隐藏集成测试 | 6 组通过。真实主进程和 Python 服务启动；独立数据根的 token 鉴权；创建两个真实会话；451 条事件分页；旧审批失效；切换会话清除旧数据；模拟网络失败保留草稿、恢复后消除提示。 |
| 前端离线回归 | 9 项通过。 |

Electron 集成测试通过 BrowserWindow/webContents 执行测试，不使用桌面鼠标或键盘，不显示窗口，也不调用窗口聚焦接口。使用新建测试数据和 Electron profile，不加载用户已有会话、凭据或模型配置。网络故障由仅针对测试 URL 的 fetch 故障注入产生，并在 finally 恢复；不把它称为真实断网或服务重启验收。

## 发现并修正

1. 开发模式指定 `HARNESS_DATA` 时，主进程仍去仓库根读取 api-token，和后端数据根不一致。现在 token 路径遵循相同数据根；真实 Electron 启动与 POST 创建会话已验证。
2. `_t_isolate.py` 假设系统默认提供 PWD，Windows 环境不成立，首次运行因此 26/27。探针现显式提供 PWD 正向对照，重跑 27/27；产品过滤规则未改。

## 重跑隐藏测试

在项目目录中，设置下列环境变量后用 Electron 可执行文件运行 `tools/test_electron_native.cjs`：

- `HARNESS_TEST_ROOT`：工作区内独立输出目录；测试每次创建新的 run 子目录。
- `HARNESS_PYTHON`：真实 Python 可执行文件绝对路径。
- `HARNESS_TEST_PORT`：可选，默认 18889；必须是空闲端口。

测试写入 result.json 和 renderer.png，窗口保持隐藏，并在结束时关闭自己的应用实例。运行需要本机进程启动和 loopback 访问权限；结果判定以 result.json 的 error 为 null 为准，不以 Windows GUI 进程启动命令的退出码代替最终测试结果。

## 尚未满足的能力

当前位于用户目录的 Python 进入 AppContainer 后无法启动，属于已证实的执行器限制。Job Object 不提供完整文件和网络隔离；代理离线开关也不是操作系统出口控制。因此本次不能验收为“整个 agent 执行器完整容器化”。没有对用户目录或解释器目录扩大 ACL。

未运行真实模型调用、安装包验收、任意网络出口阻断或容器逃逸测试。测试报告和隔离探针通过不覆盖这些能力。
