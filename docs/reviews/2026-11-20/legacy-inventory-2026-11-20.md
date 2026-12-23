# 旧版兼容账务清点（2026-11-20）

> 只统计与分类，不删任何代码。目的是让作者知道哪些账可以还、哪些必须留。
>
> 口径：`master` 的 `fa321cc`。行数用 `wc -l`，标记密度用 `grep -c`（含注释，
> 所以密度高不等于全是可删代码）。

## 一、总量

| 类别 | 规模 | 说明 |
|---|---|---|
| 后端旧版专用模块 | **1,416 行** | `legacy_entry.py` 739 + `legacy_migration.py` 677 |
| 前端旧版专用文件 | **490 行** | `LegacyPage` 185、`LegacyRunStatus` 150、`LegacyManagementPane` 40、`legacyStyles.ts` 21、`legacy-management.cjs` 94 |
| 退役/废弃标记 | **49 处** | `retired` / `deprecated` / `已退役` / `不再使用` / `仅供查看`，散布在 `loop/` 与 `bin/` |
| 前端旧样式作用域 | 最大的一笔 | `restored-legacy` / `legacy-conversation` 引用次数：`surface-navigation.css` 300、`code-review.css` 134、`sidebar-interactions.css` 43、`conversation-composer.css` 35 |

`loop/` 中 legacy 标记密度最高的还有：`memory_service.py` 11 处、`bin/server.py` 10 处、
`evidence.py` 8 处、`workbench_protocol.py` 7 处、`run-task.py` 7 处。
这些是**散落在正常模块里的兼容分支**，比独立文件更难还——删错一处就是旧会话打不开。

## 二、三笔账，性质完全不同

### 账 1：旧执行模式（可以计划还）

- `loop/legacy_entry.py`（739 行）：文件自述「历史角色入口，仅在非 native L0 路由加载，
  保留旧的串行/并行策略，不是未来的插件宿主」。引用方是 `bin/run-task.py`。
- 11-19 已有 `refactor(execution): retire the legacy L3 mode` 和 `retire legacy modes and
  job entry points` 两个提交，说明作者正在往这个方向走。

**判断：可还，但要先确认 `bin/run-task.py` 这条旧入口是否还有真实使用。**
它是命令行入口，可能有人的脚本还在调。建议先加「调用即告警」的计数，
跑一周看有没有真实调用，再决定删。

### 账 2：旧数据兼容（**不能删**）

- `loop/legacy_migration.py`（677 行）：自述「非破坏性历史指针，带预览、精确备份与对账」。
  引用方是 `workbench.py` 和 `human_actions.py`。
- `execution_policy.py` 里的 `legacy_checkpoint()` / `retired_checkpoint()`：
  注释写明「旧的无托管运行只记录了这个模式标记，它能阻断重放，但永不授权」。

**判断：这笔不是坏账，是旧会话可读性的保障。** 删掉它，历史会话、旧检查点、
证据回放会一起失效。这类代码的正确归宿是**保留 + 收敛接口**（只在读取旧数据时进入），
而不是删除。建议在文档里把「哪些路径会因它失效」写清楚，避免后来人误删。

### 账 3：前端旧样式作用域（最大、也最该还）

`restored-legacy` 这一套是旧 DOM 结构的整套皮肤，光 `surface-navigation.css` 就有 300 处引用。
它和新版样式并存，代价不只是体积：

- **两套变量命名并存**（旧 `--panel/--ink/--line/--dim` 与新 `--app-panel/--app-ink/...`），
  跨作用域引用会静默失效。实测已造成一起界面 bug：历史轮次浮层（`history-rail-preview`）
  因为 `--panel` 在新作用域不存在而背景透明、被正文代码块盖住（修复见 `952cba2`、`7b67988`）。
- 每加一个新组件都要判断「该写进哪一套」，新作者很难判断。

**判断：最值得还的一笔，但要按「先统一变量，再退 DOM」的顺序。**
先把两套变量合并成一套带默认值的语义变量（这能直接消除上面那类透明 bug），
再逐页把旧 DOM 换掉，最后才删样式。直接删样式会让旧会话页面当场裸奔。

## 三、建议的还账顺序

1. **先统一变量命名**（账 3 的前半）。收益最快、风险最低，且能消除一整类界面 bug。
2. **给旧命令行入口加调用计数**（账 1），用数据决定删不删，不靠猜。
3. **把旧数据兼容代码的边界写成文档**（账 2），明确「只读旧数据时才进入」，
   防止误删，也防止它继续向新功能扩散。
4. **最后才退旧 DOM 与旧样式**（账 3 的后半），逐页做，每页可单独回退。

## 四、不建议的做法

- 不要一次性「清理 legacy」大提交。这三笔账的风险等级差太远，混在一起没法审。
- 不要把 `legacy_migration.py` 算作可删代码。它是数据资产的保护层。
- 不要用「标记数量」当删除依据——密度最高的 `memory_service.py` 里那 11 处，
  多半是旧记忆格式的读取分支，删了旧记忆就没了。
