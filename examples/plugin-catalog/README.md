# 插件贡献目录样包

这四个目录都是可单独交给 Modot 现有安装器的插件包。从仓库根目录运行校验器，可以在安装前查看包指纹、它提供的组件和需要修正的字段。[本地清单校验器](../../desktop/renderer-v2/tools/validate_plugin_manifest.py)

| 包目录 | 贡献 | 可复验的差异 |
| --- | --- | --- |
| [legacy-skill](legacy-skill/.codex-plugin/plugin.json) | 旧 Codex 清单和 `outline` 技能 | 省略版本和目录扩展时仍可识别，版本显示为 `unversioned`。 |
| [studio-v1](studio-v1/plugin.json) | 页面标识 `overview`、MCP 服务 `notes`、三种图标 | 安装后可在管理页启用纯数据样页。显式启用服务后，使用现有 Windows 隔离运行环境可以列出并调用只读工具 `read_note`。 |
| [namesake](namesake/plugin.json) | 页面标识 `overview`、通用图标 | 与工作室第一版同名、同版本、同页名，作者声明的包标识和内容指纹不同。 |
| [studio-v2](studio-v2/plugin.json) | 保留 `overview`，增加 `history`，撤去 `notes` | 普通安装可与第一版并存。显式替换核对第一版安装 ID、预期修订与第二版预览指纹。 |

## 运行校验器

使用项目的 Python 3.10+ 环境。读取带技能的包时需要已有工作台依赖 PyYAML。在 PowerShell 中可传一个目录或多个目录。默认输出供人阅读，加 `--json` 可供脚本消费。[工作台依赖](../../requirements-workbench.txt)

```powershell
$catalogChecker = 'desktop/renderer-v2/tools/validate_plugin_manifest.py'
$sampleDirs = (Get-ChildItem examples/plugin-catalog -Directory).FullName
python -B $catalogChecker @sampleDirs
python -B $catalogChecker --json @sampleDirs
```

本机默认的 `python` 如果是 Windows 应用商店别名，可在仓库根目录使用现有 Modot 预览环境。下面这段采用当前工作树已验证的解释器和依赖位置。

```powershell
$modotPython = Join-Path $env:USERPROFILE '.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe'
$env:PYTHONPATH = Join-Path $env:LOCALAPPDATA 'harness-public-benchmark/deps'
$env:PYTHONUTF8 = '1'
$sampleDirs = (Get-ChildItem examples/plugin-catalog -Directory).FullName
& $modotPython -B desktop/renderer-v2/tools/validate_plugin_manifest.py --json @sampleDirs
```

每个路径独立出结果。同名包均会列出。退出码 0 表示本轮校验通过，警告仍保留。1 表示至少有一个包出错，2 表示命令用法有误。`diagnostics` 记录级别、代码、位置和原因。例如 `duplicate_page` 指向出错的数组位置，`duplicate_key` 指向含同名 JSON 键的清单文件。

复验安装、启停、升级样包并存及卸载时，在同一环境运行 `python -B desktop/renderer-v2/tools/test_validate_plugin_manifest.py`。这些用例使用临时安装目录。在 Windows 上还会通过 Modot 的隔离运行环境实际调用一次只读样例工具。

## 贡献方填写什么

已有包沿用原有 Skill、MCP、Hook 等声明。工作室第一版在包根 `plugin.json` 的 `extensions["modot.catalog-preview"]` 中填写页面声明。离线校验器与已安装贡献目录共用这套解析规则。安装后的来源、修订、状态与分页均由宿主提供。[后端接口与实测示例](../../.scratch/plugin-app-shell/master-46-backend.md) · [纯数据页宿主接口](../../docs/frontend-handoff-07-47-48.md#48-纯数据页面-v1)

- `version` 为整数 `1`，表示本地目录草案版本。包本身的版本仍用顶层 `version`。
- `packageKey` 是作者用于跨版本指认同一包的标识，最多 128 个字符。至少两段，以点分隔，各段以小写字母开头，可含小写字母、数字和连字符。它只提供升级线索，实际安装身份由宿主核对。
- `pages` 可省略。提供页面时写最多 128 项包内唯一的标识，每项 1 至 64 个字符，以小写字母开头，可含数字、下划线和连字符。
- `icons` 可提供 `default`、`light`、`dark` 中的任意变体，值为包内相对 PNG 路径。查看安装修订和失败回退的完整约定。[接口交接](../../docs/frontend-handoff-07-47-48.md#47-读取已安装包的图标)
- 第一版的 [概览页描述](studio-v1/data-pages/overview.json) 可用于纯数据页联调，当前安装目录仍标记为 `declared-only`。
- MCP 从原有服务配置提取，无需再抄一次。示例的服务声明位于 [mcp.json](studio-v1/mcp.json)，工具名称由该服务的 `tools/list` 返回。[样例实现](studio-v1/notes.py)

输出里的 `recognized` 是现有解析器识别的组件，`declared-only` 是仅供核对归属的页面，`unsupported` 表示宿主已有明确的兼容性限制。输出保留现有包的完整内容指纹。安装 ID、设置修订、启用、认证和授权状态要从宿主取得。校验器只在本地读取文件，不安装、启用或连接服务。

目录草案版本不受支持、包标识无效或页名重复时，本包校验失败，独立识别出的原有 MCP 或技能仍可在结果中检查。附加的未知字段会得到警告。实际安装、分页和变更回归使用隔离目录，只有专门的 MCP 测试会启动样例服务。[回归入口](../../desktop/renderer-v2/tools/test_validate_plugin_manifest.py) · [master 对接清单](../../.scratch/plugin-app-shell/master-46-handoff.md)
