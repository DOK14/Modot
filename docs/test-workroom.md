# 轻量测试工作间

工作间复用已有隔离检查入口和任务环境。场景是版本化文本材料，辅助库在本地随检查投递；没有新增调度器或常驻进程。

## Agent 使用

1. 按需启用 `use_tool_group(group="verification")`。
2. `test_workroom(resource_id=..., operation="list")` 返回内置/当前任务的场景摘要，不发送场景源码。
3. 用 `operation="read", scenario_id=...` 读取模板和辅助函数说明。修改后 `operation="save", definition=...` 另存到当前任务。
4. `run_project_check(resource_id=..., scenario={"id":...,"version":...}, parameters={...})` 运行。与 argv/script/material 互斥；原三种入口保持可用。
5. 要保留准备文件，首跑传 `environment_id="new"`，后续沿用返回的环境 ID。用 `review_test_environment` 查看/释放；是否重建由模型根据实际差异决定。

更新场景时传原 `scenario_id` 与 `expected_version`。版本冲突先重读，保留其他人的修改。旧版本可继续读取，运行必须指定完整版本。参数、输入、辅助库或源码变化都不能借用不匹配的旧通过回执。

## 场景贡献格式

内置与任务来源使用同一份描述，由 `loop.test_workroom.validate()` 校验。未来原生插件贡献此描述，再经已有权限/版本机制接入；当前不提供外部插件安装器、工具链安装器或 VSIX 宿主。

| 字段 | 约定 |
| --- | --- |
| name / description | 简短名称/用途 |
| runner | python 或 command |
| script / argv | 二选一；Python 正文或已有命令参数数组 |
| files | 相对路径到 UTF-8 文本的映射，最多40个文件 |
| defaults | Python 场景可通过 `params` 读取的默认参数 |
| requires | 工具/依赖需求说明，既不执行探测也不自动安装 |

正文和输入合计最多192KiB；当前任务最多保留256份场景/头记录。容量满时明确拒绝，不删除旧案例。源码与模板默认不写入用户仓库；显式导出项目测试时仍使用已有项目写入权限。

示例场景正文（测试输入和预期由实际需求决定）：

```python
from modot_testkit import case
from project_module import public_function

directory, created = case.prepared("fixture")
if created:
    (directory / "input.txt").write_text(params["input"], encoding="utf8")

actual = public_function(params["input"])
assert actual == params["expected"]
```

`prepared()` 只返回目录和是否新建，不替作者判断已有数据是否适合本次用例。配置改变时，作者应显式重置自己的材料或选择新环境。每次默认新进程，复用的是磁盘材料与运行时，不共享解释器全局状态。

## 辅助库

- `case.files(mapping)`、`case.read(name)`、`case.path(name)`：本次场景输入/输出，位于隔离保留目录。
- `case.prepared(name)`：明确保留在 `MODOT_TEST_ENV` 下的准备材料。
- 普通 Python `assert`，或 `case.check(condition,label)`、`case.equal(actual,expected,label)`：记录实际执行的断言。
- `case.command(argv,cwd=None,timeout=60,expected_exit=0)`：在当前隔离进程族下启动子进程，默认工作目录是当前源码；保留 stdout/stderr，不符预期的退出码记失败。负例可显式设置预期退出码并补断言。
- `case.sphinx(files,config=...,builder="html")`：普通最小文档构建；用 `case.links(html_path)` 读取链接后自行断言。
- `case.blocked(reason)`：明确环境阻塞及未验证范围。

内置 Django 配方调用目标仓库的真实测试 runner，要求先选择已有测试范围，沿用项目 fixture；不默认扩大到全库，不用 mock 冒充真实数据库后端。Sphinx 配方提供构建和观察方式，不内置特定业务链接映射。

## 结果与历史

回执中的 `workroom` 记录场景版本、辅助库版本、状态、断言和错误；原日志继续用 `read_check_output` 读取，进程与源码版本沿用原检查记录。

准备/依赖错误、业务断言失败、子进程失败分别留档。仅打印或退出0的场景为未提供断言；命令型场景可引用其实际测试报告，不能由一段裸打印冒充通过。结果本身不自动创建用户必验项，也不改变 L0 的正常结束规则。

模型接收的是断言计数与少量失败项，完整结果留在原证据中，不重复携带两份结果或整段辅助库代码。

## 人工与扩展接入

当前会话任务材料的人工接口为 `/api/v2/conversations/threads/{thread}/test-workroom`：GET 列目录，POST 执行 list/read/save，复用现有认证、请求幂等和任务身份。与 Agent 使用同一存储和版本；未建设专用工作间编辑器。实际检查仍使用现有检查执行链路。

未来语言适配可贡献已有编译/构建/测试命令和结果解析。发现贡献时只读取描述，扩展代码不在宿主加载执行；执行仍受现有隔离/授权约束。编译器安装、编辑器功能、LSP/DAP、市场与第三方宿主兼容属于后续范围。
