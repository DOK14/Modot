# Modot macOS (`macos-dev`) 模型视角靶向体验测试指南

> **用途**：本指南用于验证针对第一轮真机初体验反馈修复的全部重点项（Seatbelt 沙箱、`P1-R2`、沙箱信号崩溃诊断、内置浏览器 3 项交互缺陷、子任务资源 ID 透传、媒体组动态描述、独立会话项目活动边界与桌面通道提示）。  
> **适用对象**：  
> - **Part A**：由 Mac 端终端 Agent（或本人）拉取最新代码并重打新版 `Modot.app`、过一遍自动化底线；  
> - **Part B**：直接复制发送给运行在 Mac 版 **Modot 应用内部**的对话模型，让模型以第一视角做 6 项靶向实测并交回结构化回执。

---

## Part A：更新构建与自动化复核（Mac 终端执行）

```bash
cd modot-macos-verify   # 或你的 Modot 克隆目录
git fetch origin macos-dev
git checkout macos-dev
git pull --ff-only origin macos-dev
git log --oneline -n 5
```

重新一键打包并跑完包内全量自动化验收（包含 `test_browser_controls.cjs`、包内 `test_posix_sandbox.py`、3 个 Electron 套件及运行后 `codesign --verify --deep --strict`）：

```bash
bash ./Build-Modot.command
export MODOT_APP="$(ls -dt "$HOME"/Applications/Modot-local-*/Modot.app | head -n 1)"
export HARNESS_PYTHON="$MODOT_APP/Contents/Resources/app.asar.unpacked/python/bin/python3"
export HARNESS_GIT="/usr/bin/git"

# 1. 新增浏览器控件单测 + 桌面基础单测
node tools/test_browser_controls.cjs
node tools/test_external_editor.cjs
node tools/test_desktop_lifecycle_and_binding.cjs

# 2. 复跑第二轮遗留的 Stage 3.1 与 3.3（直接用随包 Python，应零 __pycache__ 污染）
"$HARNESS_PYTHON" -B -W error::ResourceWarning -m unittest -v \
  tools.test_desktop_posix \
  tools.test_posix_sandbox \
  tools.test_macos_r1_adaptations \
  tools.test_macos_r3_adaptations \
  tools.test_macos_r4_adaptations

# 3. 打包应用全量验收（应一次性输出 PASS native signed app and post-launch verification）
node tools/test_macos_build.cjs "$MODOT_APP"
```

**Part A 通过标准**：
- `test_browser_controls.cjs` 输出 `PASS browser-view controls...`
- `test_posix_sandbox` 11/11 全绿（`/bin/sh` 不再输出 `Error opening /private/var/select/sh`）
- `test_macos_r3_adaptations` 离线仓库导入 `test_real_posix_sandbox_imports_bundle_and_publishes_without_overwrite` 转绿
- `test_macos_build.cjs` 无需手动清理 `__pycache__`，一次性输出 `PASS native signed app and post-launch verification`，最终 `codesign --verify --deep --strict "$MODOT_APP"` 为 OK。

---

## Part B：交给 Mac 版 Modot 内对话模型的 6 项靶向测试任务

打开刚构建好的新版 `Modot.app`（建议在一个测试项目会话里跑 1–4 与 6，另开一个未加入项目的独立会话验证第 5 项），把下面这段提示词直接发给 Modot 内的模型即可：

```text
请帮我按顺序做一轮 6 项靶向功能验证，每完成一项请如实记录工具实际返回的字段与现象，不要猜测、不要美化，最后按固定表格输出结论。

### 靶向 1：检查队列与隔离沙箱（重点验 exit 134、/bin/sh 警告、信号中止诊断）
1. 用 `run_project_check` 依次运行以下 4 条检查（均在隔离模式执行）：
   - A) `argv`: `["python", "-c", "print(40 + 2)"]`
   - B) `argv`: `["/bin/sh", "-c", "echo sh_ok"]`
   - C) 使用 `script` 参数运行一段打印 `script_ok` 的临时 Python 脚本
   - D) `argv`: `["python", "-c", "import os, signal; os.kill(os.getpid(), signal.SIGABRT)"]`（故意触发无输出信号崩溃）
2. 核对并汇报：
   - A/B/C 的退出码是否均为 0，输出是否分别包含 `42` / `sh_ok` / `script_ok`；
   - B 的日志里是否**不再出现** `Error opening /private/var/select/sh: Operation not permitted`；
   - D 的回执摘要是否明确指出信号 `SIGABRT` 且提示「隔离沙箱或运行时异常中止、非脚本业务断言失败」，而不是只返回空白日志。

### 靶向 2：内置浏览器维基百科搜索闭环（重点验 combobox set_value、Enter 提交、0×0 拦截）
1. 打开 `desktop` 工具组（同时记录工具组说明是否明确告知当前平台仅开放内置浏览器，未再提 Windows 桌面应用）。
2. 用内置浏览器打开 `https://en.wikipedia.org/wiki/Main_Page`，观测页面控件。
3. 找到页面搜索输入控件（或 `combobox`），**直接用 `set_value` 填入 `"Apple Silicon"`**：
   - 核对是否成功（`valueMatched: true`），且**绝不再出现** `Illegal invocation` 原始 JS 报错。
4. 紧接着发送 `keypress("Enter")`，等待 1–2 秒后再次观测页面 URL 与标题：
   - 核对回车是否真正提交了搜索表单并跳转到了 Apple Silicon 词条或搜索结果页（而不是停留在首页）。
5. 核对观测到的控件列表中是否已过滤掉 `0×0` 不可见按钮；如能定位到一个已隐藏/不可见按钮，试调用 `invoke` 核对是否明确返回 `ok: false`（`element_not_visible`）而非假成功。

### 靶向 3：子任务资源 ID 透传与只读复核
1. 打开 `subtasks` 工具组，记录 `availableResources` 中当前目录的 `id`（记为 `<PARENT_ID>`）。
2. 派发一个只读 `kind="report"` 子任务，目标明确写：
   「请检查你本轮可读资源清单中是否包含 `originResourceId` 等于 `<PARENT_ID>` 的条目，并**直接把 `<PARENT_ID>` 当作 `resource_id`** 调用 `read_project_resource` 读取根目录列表，回报是否成功、无需靠目录名盲猜。」
3. 等待子任务完成并汇报结果。

### 靶向 4：媒体工具组描述真实性
1. 查看你对 `media` 工具组的摘要描述，再调用 `use_tool_group(group="media")` 查看返回的工具列表与 `guide`。
2. 核对：在未配置生图/生视频模型时，描述与 `guide` 是否诚实标注仅可用 `transform_image`（以及生图/生视频需配置对应模型），不再把不存在的生图/生视频入口说成当前已就绪。

### 靶向 5：项目活动入口边界（项目会话 vs 独立会话）
1. 在当前项目会话中打开 `history` 工具组，确认 `read_project_activity` 在工具列表中且可调用。
2. （由用户另开一条**未加入任何项目的普通独立会话**执行同一句：`打开 history 工具组，回报工具列表中是否包含 read_project_activity`）：确认独立会话已自动隐藏 `read_project_activity`。

### 靶向 6：总体体验复盘
汇总这 6 项的 PASS / FAIL 表格（每项附关键回执字段：exitCode/summary、url/valueMatched、originResourceId、media tools/guide、read_project_activity 存在性），并列出本轮新发现的任何不顺手之处。
```

---

## Part C：验收回执判定速查

| 靶向项 | 预期通过判据 |
| --- | --- |
| **1. 检查队列 & 信号诊断** | A/B/C 全部 `exitCode=0`、无 `/private/var/select/sh` 警告；D 回执含 `SIGABRT` + `sandboxAbortLikely: true` 可读提示 |
| **2. 内置浏览器搜索闭环** | `set_value` 零 `Illegal invocation` 且 `valueMatched: true`；`Enter` 真正触发提交/跳转；`0×0` / 隐藏控件不返回假 `ok: true` |
| **3. 子任务资源 ID 透传** | 子任务清单可见 `originResourceId == <PARENT_ID>`，且直接传 `<PARENT_ID>` 调用 `read_project_resource` 成功 |
| **4. 媒体组动态描述** | 未配生图/生视频模型时，hint 与 guide 仅列 `transform_image` 并明确说明生成模型配置条件 |
| **5. 独立会话项目活动** | 项目会话可见可用；未加项目的独立会话 `history` 组自动隐藏 `read_project_activity` |
| **6. 桌面通道提示** | macOS 下明确说明仅开放内置浏览器标签页通道，不再出现 Windows 桌面应用误导文案 |
