# Issue tracker: Local Markdown

需求、规格和任务保存在本仓库 `.scratch/` 下。

## 文件约定
- 每个功能一个目录：`.scratch/<feature-slug>/`。
- 规格：`spec.md`。
- 实施任务：`issues/<NN>-<slug>.md`，从 01 编号，每项一个文件。
- 普通任务在顶部使用 `Status:` 记录分流状态，名称见 `triage-labels.md`。
- 类别使用 `Category: bug` 或 `Category: enhancement`。
- 执行进度另用 `Execution: open|claimed|resolved`，与分流状态分开。
- 评论和讨论追加在 `## Comments` 下，保留已有记录。
- 只有在记录结果及验证证据后，才将执行进度标为 resolved。

## 技能操作映射
- “发布到任务跟踪器”：创建或更新上述本地文件。
- “读取任务”：读取指定文件及其关联规格。
- 任务编号只在对应功能目录内唯一；跨功能引用使用完整相对路径。
- 查找待办时扫描 `.scratch/`；新建编号前检查同目录已有任务。
- 本配置不创建 GitHub Issues，也不自动发布代码。

## Wayfinder
- 地图：`.scratch/<effort>/map.md`，保存 Notes、Decisions-so-far、Fog。
- 子任务：`issues/NN-<slug>.md`，记录问题及
  `Type: research|prototype|grilling|task`。
- 为兼容 wayfinder，这类探索任务使用 `Status: open|claimed|resolved`
  表示执行状态；若需要分流，另用 `Triage:`，取值见 triage-labels.md。
- 依赖：`Blocked by: NN, NN`；所列任务全部 resolved 后才解除阻塞。
- 领取：从未领取、未阻塞的 open 任务中按编号选择，先写 claimed。
- 完成：在 `## Answer` 下记录结果，改为 resolved，
  再将结论摘要及链接追加到地图的 Decisions-so-far。
