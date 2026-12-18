# 在本机 Antigravity 安装 Atlas

在 Modot 源码仓库根目录打开 PowerShell。独立 [Atlas 仓库](https://github.com/lq755467102-art/modot-atlas)也提供同样的安装流程。安装需要支持 MCP Apps 的 Antigravity 桌面端，以及 Python、Git 和 Antigravity CLI（`agy.exe`）。下面使用能从 `PATH` 找到的程序。程序没有加入 `PATH` 时，把对应变量换成实际可执行文件的绝对路径。

```powershell
$AtlasSource = (Resolve-Path .).Path
$Python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
$Git = (Get-Command git.exe -CommandType Application | Select-Object -First 1).Source
$Agy = (Get-Command agy.exe -CommandType Application | Select-Object -First 1).Source
$Plugin = Join-Path $env:LOCALAPPDATA ('atlas-antigravity-' + [guid]::NewGuid().ToString('N'))

& $Python atlas-mcp/plugins/antigravity/stage.py --source $AtlasSource --python $Python `
  --git $Git --agy $Agy --out $Plugin --max-files 50000 --max-file-bytes 4194304
& $Agy plugin validate --strict $Plugin
& $Agy plugin install $Plugin
& $Agy plugin enable modot-atlas-graph
```

打开左侧插件中的「Atlas 图谱」即可选择未归档的聊天和工作树。也可以在项目聊天中请 Agent 打开当前检出的图谱，随包 Hook 会向 Atlas 提供检出目录。升级后到 Antigravity 的 Customizations → Installed 确认插件和随包 Hook 已启用，并重新打开 Atlas。

点「共享项目」可预览其他宿主已保存的图谱与白话，并复制实际检出目录。默认缓存与其他宿主一致。在同一台电脑上自定义缓存时，请让各插件的 `--cache` 指向同一个目录。

文件夹工作区无法自动关联 Git 检出时，可以在生成命令中添加 `--workspace-repository <工作区目录> <检出目录>`。需要 JavaScript 或 TypeScript 符号时，同时传入 `--node` 与 `--typescript`，分别指向 Node.js 可执行文件和已安装的 `typescript.js`。
