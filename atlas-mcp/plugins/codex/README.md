# 在本机 Codex 安装 Atlas

在 Modot 源码仓库根目录打开 PowerShell。独立 [Atlas 仓库](https://github.com/lq755467102-art/modot-atlas)也提供同样的安装流程。安装需要支持 MCP Apps 的 Codex 桌面端、Python 和 Git。下面使用能从 `PATH` 找到的程序。程序没有加入 `PATH` 时，把对应变量换成实际可执行文件的绝对路径。

```powershell
$AtlasSource = (Resolve-Path .).Path
$Python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
$Git = (Get-Command git.exe -CommandType Application | Select-Object -First 1).Source
$Codex = (Get-Command codex.exe -CommandType Application | Select-Object -First 1).Source
$Marketplace = Join-Path $env:LOCALAPPDATA ('atlas-codex-' + [guid]::NewGuid().ToString('N'))

& $Python atlas-mcp/plugins/codex/stage.py --source $AtlasSource --python $Python `
  --session-project --git $Git --codex $Codex --out $Marketplace `
  --max-files 50000 --max-file-bytes 4194304
& $Codex plugin marketplace add $Marketplace
& $Codex plugin add modot-atlas@modot-atlas-local
```

安装后重开 Codex。点左侧「Atlas 图谱」可选择聊天和检出目录，也可以在项目聊天右侧的新建标签菜单选择「Atlas 图谱」。`--codex` 用于让左侧 Atlas 读取本机聊天列表。

点「共享项目」可预览其他宿主已保存的图谱与白话，并复制实际检出目录。默认缓存与其他宿主一致。在同一台电脑上自定义缓存时，请让各插件的 `--cache` 指向同一个目录。

请保留克隆目录，Codex 从该处启动 Atlas 服务。升级时，先用新版源码将插件生成到新目录，再运行 `codex plugin marketplace remove modot-atlas-local`，重新添加生成的本机市场并安装插件，最后重开 Codex。

仅体验示例时，可把 `--session-project` 和 `--codex $Codex` 改为 `--project (Join-Path $AtlasSource 'atlas-mcp/example')`。需要 JavaScript 或 TypeScript 符号时，在生成命令中同时传入 `--node` 与 `--typescript`，分别指向 Node.js 可执行文件和已安装的 `typescript.js`。
