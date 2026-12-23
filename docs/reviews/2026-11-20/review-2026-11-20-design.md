# 界面设计与内核缺口审查（2026-11-20）

> 本次只做审查，不改产品代码。三条建议都交给作者判断。
>
> 证据来源：`desktop/renderer-v2/src/`（26,346 行）、`loop/`（180+ 模块，71,411 行）、
> 仓库内截图 `docs/images/workroom-app-card.png`，以及本机实测（`bin/accept.py`）。
> 行业对照：arXiv:2609.00006（11 个 harness 的七子系统研究）、
> harrisonsec《Three Agent Harnesses, One Loop》（Claude Code 1,729 行 / Codex 983 行 / Pi 794 行）。

## 一、内核七子系统体检

| 子系统 | 判断 | 依据 |
|---|---|---|
| 循环 | 厚 | `loop/loop.py` 1,942 行，有暂停出口、事件流、中断回滚 |
| 模型接入 | 厚 | `provider.py` 1,106 行 + `provider_recovery.py` 82 行，含退避重试、成本账、用量计量 |
| 工具 | 中偏厚 | 实测注册 **50 个**工具 |
| 记忆与上下文 | 最厚 | 20+ 模块，`memory_service` 719、`context_manager` 686、`memory_learning` 564 行 |
| 安全权限 | 厚但缺一环 | `safe_executor` 1,098、`sandbox_rules` 735、`contain` 812 行 |
| 编排 | 厚 | `role_coordination` 2,433、`subtasks` 1,284、`delegations` 1,201 行 |
| 扩展性 | 厚 | `mcp.py` 886、8 个插件模块、`skills.py` 343、`extension_host` 211 行 |

**唯一的空档是事前否决权（PreToolUse）。** 钩子现支持 `PostToolUse` / `SessionStart` /
`Stop` / `UserPromptSubmit` 四种时机，没有工具执行前那一环。代码已写明这是有意决定
（`loop/hooks.py:20-23`「为什么先不接 PreToolUse 的否决权」），因此这里只提示一个事实：

现在的形态是**「沙箱拦得住，但拦之前没法讲道理」**。沙箱会直接拒绝（本机实测返回
`sandbox_runtime` 503，且明确不降级到本机解释器），而 PreToolUse 的价值在于让一次否决
携带理由、可被人复核与改写，属于「拒绝体验」而非「拒绝能力」。
补与不补，取决于作者是否希望第三方插件参与事前判断——这是产品决定，不是技术债。

另一条同类提示：**50 个工具对强模型可能是负担。** 2026 年那个 176 种配置的对照实验结论是，
专用工具对不熟 shell 的模型有增益，对熟 bash 的模型反而拖后腿；Mini-SWE-Agent 只给一个
bash 就能在 SWE-Bench 上与大型系统持平。建议后续把「工具数量 × 模型能力」做成可配置项，
而不是继续累加工具。

## 二、能不能学苹果：能，但不要学表皮

结论：**现有视觉底子（三层灰底 + 细线分层 + 克制的强调色）其实离 macOS 不远，
差距全在「圆角碎了、动效太轻、衔接靠重排」这三处，而不是配色或图标。**

### 现状实测

| 维度 | 实测 | 问题 |
|---|---|---|
| 圆角 | 6px ×24、8px ×17、10px ×14、9px ×10、7px ×10、5px ×4，另有 `border-radius:0` ×12 | 5~10px 一档挤着六七种取值，视觉上「都是小圆角但彼此不一样」 |
| 圆角 token | 已有 `--app-control-radius: 8px`、`--app-popover-radius: 12px` | token 只覆盖 10 处，其余 60+ 处是写死的散值 |
| 过渡 | 全仓仅 8 处 `transition`，时长 83 / 100 / 120 / 135ms，全部 `ease-out` | 量级是「悬停反馈」级，没有「布局变化」级动效 |
| 动画 | `@keyframes` 集中在 `surface-navigation.css:760-768`，入场用 `translateY(3px)` / `translateX(-6px)` + 透明度 | 方向正确，但幅度小、时长短，且都是「凭空出现」，不是「从某处长出来」 |
| 衔接 | 无 `startViewTransition`、无 FLIP、无共享元素 | 点击卡片 → 页面是两次独立渲染，中间没有连续运动 |
| 材质 | 无 `backdrop-filter`；分层靠 `--app-line: #dedbe0` 细线 | 层级是「画出来的边框」，不是「叠出来的景深」 |
| 字体 | `Segoe UI` + `Microsoft YaHei`，13px | 密度和字形偏工程工具（VS Code 感），与 macOS 的字面气质不同 |

### 建议的改法（按投入排序）

**1. 圆角收敛成四档，不要继续加值。** 把现有 60+ 处散值归到 token：

```
--app-control-radius: 10px   /* 按钮、输入框 */
--app-card-radius:    16px   /* 应用卡、面板 */
--app-popover-radius: 20px   /* 弹层、抽屉 */
--app-pill-radius:    999px  /* 标签、胶囊 */
```

只改取值、不改结构，风险最低，视觉收益最直接。`border-radius:0` 那 12 处若在列表项里
可保留（连续列表本来就该直角），但需要逐个确认不是「忘了写」。

**2. 动效分级，而不是统一 135ms。** 苹果式流畅的关键不是更慢，而是**按时长分层 + 同一缓动族**：

```
--motion-hover: 120ms    /* 悬停、颜色变化 */
--motion-enter: 220ms    /* 面板、抽屉进入 */
--motion-layout: 320ms   /* 列表重排、尺寸变化 */
--ease-standard: cubic-bezier(.32,.72,0,1)
```

现有 `surface-navigation.css` 的入场动画可以保留幅度，只把「透明度 + 3px 位移」
换到这套时长与缓动上，观感会明显变软而不拖泥带水。

**3. 衔接用共享元素，不要用「先消失再出现」。** 具体两处最值得做：

- 应用卡片 → 工作间页面：用 View Transitions API（Chromium 内 Electron 可用），
  让卡片本身放大成页面，标题与图标保持同一对象。
- 会话列表重排 / 侧栏开合：用 FLIP（先测旧位置，再测新位置，transform 补间），
  避免整条列表跳变。

这两条才是「强衔接」的实质——用户看到的是同一个物体在运动，而不是两个界面在切换。

**4. 材质可以少量引入，但要算成本。** 侧栏或顶层弹层用一次 `backdrop-filter: blur(20px)`
就能把「边框分层」换成「景深层次」。代价是合成器开销，低端机上长列表滚动可能掉帧；
建议只用在不滚动的容器上，并保留 `--app-line` 作为高对比主题的降级（现有
`data-theme="contrast"` 已经是现成落点）。

**5. 不建议学的部分。** 不要大圆角按钮铺满、不要重投影、不要把 iOS 的稀疏间距搬进工作台。
这个项目是高信息密度的编码工具，行高与 13px 字号该保留；
要改的是「变化如何发生」，不是「一屏放多少东西」。

**6. 无障碍已有基础，别丢。** `style.css:1238` 有 `transition: none !important`，
配合高对比主题可作为 `prefers-reduced-motion` 的降级入口；新增动效都要走同一开关。

## 三、关于公开基准

目前无法给出对外可比的成绩，原因是三点：本机缺随包 Python 运行时（`desktop/python`，
沙箱直接 503）；`bench/` 只有 6 道自出题，无公开基准适配层；真实任务要消耗模型预算。

建议分三步，前两步不花钱：

1. 补随包运行时，把自带验收跑通，拿到「204 项中通过多少」的本机真实数字。
2. 挑 3~5 道 TerminalBench 风格的小任务做成 `bench/` 新题，题目与判据公开可复核。
3. 再决定是否投入预算接真正的公开基准。

第 3 步涉及费用，不在本次提交范围内。
