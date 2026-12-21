# Modot macOS M4（外置窗口后台控制 + 小窗实时监看）真机验收指南

> 面向运行在 **Apple Silicon Mac（macOS 14+ / macOS 27）** 上的终端 Agent 或人工验收者。
> 验收目标：验证 **M4.1 + M4.2** 原生 Swift 桌面助手（`bin/modot-mac-desktop.swift`）、`MacHostDesktopBackend`（`mac:<pid>:<windowNumber>`）、TCC 隐私权限引导、纯后台多窗口控制、遮挡态单窗截图 + Vision OCR、以及不抢焦点的实时监看小窗。

---

## 0. 安全与范围说明

- 全程仅在当前 `Modot` 仓库（`macos-dev` 分支）与临时目录 / 临时 `HARNESS_DATA` 下运行；**不要**修改仓库源码、**不要**提交、**不要**推送、**不要**触碰用户真实数据目录 `~/Library/Application Support/Modot`。
- 测试目标仅使用系统自带的 **计算器（Calculator）** 与 **备忘录 / 文本编辑（TextEdit）**（新建临时空白窗口，测完关闭且不保存），**不要**操作用户的浏览器、微信、邮件、密码管理器或任何真实工作文档。
- 如果本机尚未向 `Modot.app`（或当前终端）授予 **辅助功能（Accessibility）** 或 **屏幕录制（Screen Recording）** 权限，先完成 **Stage 1（无权限态验证）**，再请用户在「系统设置 → 隐私与安全性」勾选授权后执行 **Stage 2–4**。
  - ⚠️ **「一次授权」推荐做法（避免每次重打包掉权限）**：
    - 默认未配置本机证书时，`Build-Modot.command` 使用临时 ad-hoc 签名并输出到 `~/Applications/Modot-local-XXXXXX/Modot.app`，每次重建都会更换 `cdhash`，导致系统设置里虽显示 Modot 已勾选但实际绑定的是旧包（需选中旧条目点 `−` 删除，再点 `+` 添加当前包并重启 Modot）。
    - **一次性解决**：在终端执行一次：
      ```bash
      bash desktop/scripts/setup-macos-local-cert.sh
      ```
      该脚本会在当前用户登录钥匙串创建一张 10 年期本机代码签名证书 `"Modot Local Dev Signing"` 并设为代码签名受信任（弹出一次密码 / Touch ID）。之后每次执行 `bash ./Build-Modot.command` 会自动复用该证书签名并原子覆盖安装到固定路径 `~/Applications/Modot.app`，**重打包后「辅助功能」与「屏幕录制」授权永久保留，无需反复重勾**。
    - 应用内 **设置 → 权限** 也已内置「macOS 外置应用控制权限」两步向导卡片：支持点击「弹窗申请」直接触发原生系统弹窗（`AXIsProcessTrustedWithOptions` / `CGRequestScreenCaptureAccess`）、分级展示当前已解锁能力，以及勾选后切回 Modot 窗口自动刷新状态。

---

## Stage 0：拉取最新代码、构建并验证 Swift 原生助手打包签名

```bash
cd ./Modot
git status -sb
git fetch origin macos-dev
git checkout macos-dev
git pull --ff-only origin macos-dev
git log -4 --oneline
```

### 0.1 源码态单测（含新增 M4 协议与并发测试）

```bash
python3 -m unittest -v tools.test_macos_m4_desktop
node tools/test_browser_controls.cjs
node tools/test_external_editor.cjs
node tools/test_desktop_lifecycle_and_binding.cjs
```

预期：`test_macos_m4_desktop` 8/8 OK（包含跨应用并行 / 同应用串行锁 / `should_stop` 取消 / 权限状态机 / `/api/v2/desktop/monitor-frame` 路由 / Swift 静态不变量检查）。

### 0.2 构建并验证签名（确认 `swiftc` 编出 arm64 原生助手 `modot-mac-desktop`）

```bash
bash ./Build-Modot.command
```

记下输出的最新产物路径（形如 `~/Applications/Modot-local-XXXXXX/Modot.app`，下文记为 `$APP`），执行签名与产物完整性校验：

```bash
APP=$(ls -dt ~/Applications/Modot-local-*/Modot.app | head -n 1)
echo "APP=$APP"
HELPER="$APP/Contents/Resources/app.asar.unpacked/backend/bin/modot-mac-desktop"
file "$HELPER"
codesign --verify --deep --strict --verbose=2 "$APP"
codesign -dv --verbose=2 "$HELPER" 2>&1 | head -n 12
node tools/test_macos_build.cjs "$APP"
```

**通过标准**：
1. `Build-Modot.command` 退出码 0，无 Swift 编译报错。
2. `file "$HELPER"` 显示 `Mach-O 64-bit executable arm64`。
3. `codesign --verify --deep --strict` 全部 OK；`test_macos_build.cjs` 全绿（包括所有 Electron 与包内后端测试），且运行后 `find "$APP/Contents/Resources/app.asar.unpacked" -name '__pycache__'` 仍为 0。

---

## Stage 1：直接 CLI 探针与无权限安全降级验证

```bash
HELPER="$APP/Contents/Resources/app.asar.unpacked/backend/bin/modot-mac-desktop"
"$HELPER" --permissions
"$HELPER" --list-targets
```

**检查点**：
1. `--permissions` 返回合法 JSON，包含 `accessibility`（bool）、`screenRecording`（bool）、`accessibilitySettingsUrl`、`screenRecordingSettingsUrl`。
2. `--list-targets` 返回合法 JSON，`targets` 仅包含正常图形应用窗口（`mac:<pid>:<windowNumber>`），不含 `Window Server` / `Dock` / `Control Center` 等系统壳，且窗口 `bounds` 宽高均 `>= 40`。
3. 若当前进程未获辅助功能/屏幕录制权限，通过包内 Python 验证 `MacHostDesktopBackend.list_targets_with_status()` 返回明确的 `permissions_missing` / `accessibility_missing` / `screen_recording_missing` 状态和引导文案（而不是静默空列表或崩溃）：

```bash
PY="$APP/Contents/Resources/app.asar.unpacked/python/bin/python3"
BACKEND="$APP/Contents/Resources/app.asar.unpacked/backend"
HARNESS_APP="$BACKEND" "$PY" -I -B -c "
import sys; sys.path.insert(0, '$BACKEND')
from loop import desktop_backend as DB
b = DB.mac_host_backend()
print('available=', b.available())
print('perms=', b.permissions())
items, st = b.list_targets_with_status()
print('target_count=', len(items), 'status=', st)
b.close()
"
```

---

## Stage 2：授予 TCC 权限后验证单窗观测、遮挡态抓帧与 Vision OCR

> 若 Stage 1 中 `accessibility` 或 `screenRecording` 为 `false`，请先在 **系统设置 → 隐私与安全性** 中为正在运行测试的宿主进程（终端 / `Modot.app`）勾选：
> - **辅助功能（Accessibility）**
> - **屏幕录制（Screen Recording）**
> 勾选后重新运行 `"$HELPER" --permissions` 确认两者均为 `true`。

### 2.1 打开测试窗口（计算器 + TextEdit）

```bash
open -a Calculator
open -a TextEdit
sleep 1.5
```

确保计算器已打开并在桌面处于 **后台被遮挡状态**（把终端或其他窗口放在计算器前面，保持计算器未最小化但不是前台应用！）。

### 2.2 端到端 Python 探针：AX 控件树 + 遮挡态 ScreenCaptureKit 抓图 + Vision OCR + 实时监看帧

```bash
PY="$APP/Contents/Resources/app.asar.unpacked/python/bin/python3"
BACKEND="$APP/Contents/Resources/app.asar.unpacked/backend"
HARNESS_APP="$BACKEND" "$PY" -I -B -c "
import sys, time
sys.path.insert(0, '$BACKEND')
from loop import desktop_backend as DB

b = DB.mac_host_backend()
try:
    items, st = b.list_targets_with_status(query='Calculator')
    assert st['status'] == 'ready' and items, f'Calculator not found: {st}'
    calc = items[0]
    tid = calc['targetId']
    print('TARGET:', tid, calc['title'], calc['state'], calc['bounds'])

    # 1. AX 控件树 + ScreenCaptureKit 单窗截屏 + Vision OCR
    obs = b.observe(tid, capture='window', ocr='always')
    assert obs.get('ok'), obs
    print('OBS:', 'snap=', obs['snapshotVersion'], 'controls=', obs['controlCount'],
          'ocrEngine=', obs.get('ocrEngine'), 'ocrLines=', obs.get('ocrLineCount'),
          'imgBytes=', (obs.get('image') or {}).get('bytes'))
    assert obs['controlCount'] > 0, 'Expected Calculator AX controls'
    assert (obs.get('image') or {}).get('bytes', 0) > 1000, 'Expected valid PNG capture'
    assert obs.get('ocrLineCount', 0) > 0, 'Expected Vision OCR lines'

    # 2. 220ms 实时监看 JPEG 抓帧
    frame = b.capture_monitor_frame(tid, max_width=784)
    assert frame.get('ok') and frame.get('dataUrl', '').startswith('data:image/jpeg;base64,'), frame
    print('MONITOR_FRAME:', frame['width'], 'x', frame['height'], frame['windowState'])
finally:
    b.close()
"
```

**通过标准**：
- 即使计算器处于后台被遮挡状态（`visible_background`），依然能：
  1. 读出 `controls > 0`（数字键与运算符按钮）；
  2. 抓到非空单窗 PNG 图像（`imgBytes > 1000`）；
  3. Apple Vision OCR 识别出画面文字（`ocrEngine == 'apple_vision'`，`ocrLines > 0`）；
  4. `capture_monitor_frame` 返回有效 JPEG `dataUrl`。

---

## Stage 3：纯后台控制（不抢焦点）+ 多窗口并发验证

### 3.1 计算器纯后台 AX 计算（验证 `2 + 3 = 5` 且前台焦点未切换！）

在终端保持前台焦点，执行：

```bash
PY="$APP/Contents/Resources/app.asar.unpacked/python/bin/python3"
BACKEND="$APP/Contents/Resources/app.asar.unpacked/backend"
HARNESS_APP="$BACKEND" "$PY" -I -B -c "
import sys, time, subprocess
sys.path.insert(0, '$BACKEND')
from loop import desktop_backend as DB

def front_app():
    r = subprocess.run(['osascript', '-e', 'tell application \"System Events\" to get name of first application process whose frontmost is true'], capture_output=True, text=True)
    return r.stdout.strip()

b = DB.mac_host_backend()
try:
    before_front = front_app()
    items, _ = b.list_targets_with_status(query='Calculator')
    tid = items[0]['targetId']
    obs = b.observe(tid, capture='none', ocr='none')
    controls = obs.get('controls') or []
    print('Sample buttons:', [(c['elementId'], c['name'], c['role']) for c in controls[:20]])

    # 用 name 或 elementId 依次在后台按清除/2/+/3/=（适应中英文系统按钮名）
    def press_any(names):
        for nm in names:
            for c in controls:
                if c.get('name', '').strip().lower() == nm.lower():
                    r = b.act(tid, action='invoke', snapshot_version=obs['snapshotVersion'], element_id=c['elementId'])
                    print('PRESS', nm, '->', r.get('ok'), 'delivery=', r.get('deliveryMode'), 'focusStolen=', r.get('focusStolenByApp'))
                    assert r.get('ok'), r
                    assert r.get('focusStolenByApp') is False, f'Focus stolen on AX press: {r}'
                    time.sleep(0.12)
                    return True
        return False

    press_any(['Clear', 'All Clear', '清除', '全部清除', 'C', 'AC'])
    assert press_any(['2']), 'button 2 not found'
    assert press_any(['Add', '加', '+']), 'button + not found'
    assert press_any(['3']), 'button 3 not found'
    assert press_any(['Equals', '等于', '=']), 'button = not found'

    after_obs = b.observe(tid, capture='window', ocr='always')
    after_front = front_app()
    print('BEFORE_FRONT=', before_front, 'AFTER_FRONT=', after_front)
    print('CONTENT_TEXT=', repr((after_obs.get('contentText') or '')[:120]))
    print('OCR_TEXT=', repr((after_obs.get('ocrText') or '')[:120]))
    assert '5' in (after_obs.get('contentText') or '') or '5' in (after_obs.get('ocrText') or ''), 'Expected result 5'
    assert before_front == after_front, f'Foreground app changed: {before_front} -> {after_front}'
    print('PASS Stage 3.1 pure-background AX calculation without stealing focus!')
finally:
    b.close()
"
```

### 3.2 多窗口并发观测（Calculator + TextEdit 并行请求）

```bash
PY="$APP/Contents/Resources/app.asar.unpacked/python/bin/python3"
BACKEND="$APP/Contents/Resources/app.asar.unpacked/backend"
HARNESS_APP="$BACKEND" "$PY" -I -B -c "
import sys, time
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, '$BACKEND')
from loop import desktop_backend as DB

b = DB.mac_host_backend()
try:
    calc = b.list_targets(query='Calculator')
    te = b.list_targets(query='TextEdit')
    assert calc and te, f'Need both Calculator and TextEdit open: calc={len(calc)} te={len(te)}'
    tids = [calc[0]['targetId'], te[0]['targetId']]
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=2) as ex:
        res = list(ex.map(lambda tid: b.observe(tid, capture='window', ocr='always'), tids))
    dt = time.monotonic() - t0
    for r in res:
        assert r.get('ok'), r
        print('CONCURRENT_OBS:', r['targetId'], r['appName'], 'controls=', r['controlCount'], 'ocrLines=', r.get('ocrLineCount'))
    print(f'PASS Stage 3.2 concurrent multi-window observe in {dt:.2f}s')
finally:
    b.close()
"
```

### 3.3 `click_text`（Vision OCR 定位点击 + 后台/前台回执真实性）

如果 TextEdit 已打开一个空白文档窗口，可测试 `act(..., action='click_text', ...)` 或对计算器按 OCR 文字点 `7`：
- 确认 `deliveryMode` 与 `focusStolenByApp` 如实回报（Tier 2 成功则为 `background_pid` + `focusStolenByApp: false`；若目标应用忽略后台鼠标事件触发 Tier 3 协作回退，则为 `cooperative_foreground` + `focusStolenByApp: true` + `focusRestored: true` + `cursorRestored: true`）。

---

## Stage 4：在真实 `Modot.app` 内做模型视角端到端体验 + 小窗实时监看

> 请在双击打开的新 `Modot.app`（已授予辅助功能 + 屏幕录制权限）中向模型发送以下提示词：

1. **打开计算器（不要最小化，放在 Modot 窗口后面遮挡住）**。
2. 在 Modot 聊天框发给模型：
   > 请先调用 `desktop_list_targets` 检查本机外置应用窗口列表；找到「计算器（Calculator）」后，在**不切换我前台焦点**的情况下，用后台控件方式计算 `12 + 34 =`，并核实结果显示为 `46`。如果过程中遇到权限提示或后台操作回退到前台，请如实回报。
3. **人工观察点**：
   - 模型能否看到 `mac:<pid>:<windowNumber>` 列表（不再只剩内置浏览器标签）？
   - 执行过程中，底部任务栏是否出现「小窗监看」按钮，且浮出的小窗（392×268 无边框深色）**不抢你当前输入焦点**，实时刷新后台计算器画面并叠加绿色控件框/落点红点？
   - 你的真实鼠标指针和当前前台窗口是否**全程未被抢走**？
   - `⌘Q` 退出 `Modot.app` 后，执行 `ps aux | grep -iE 'Modot|modot-mac-desktop|owned-process'` 确认**零残留进程**！

---

## Stage 5：清理与回执模板

测试结束后关闭临时打开的计算器与 TextEdit（不保存），确认 `git status` 干净，按下面格式回传验收报告：

1. **环境信息**：macOS 版本 / Build、`git rev-parse --short HEAD`、`$APP` 路径、TCC 权限状态。
2. **Stage 0–4 逐项结果**（PASS / FAIL / BLOCKED + 关键日志片段）：
   - `swiftc` 编译与 `codesign --verify --deep --strict`
   - `test_macos_m4_desktop` + `test_macos_build.cjs`
   - 无权限降级探针
   - 遮挡态 AX 控件树 + ScreenCaptureKit 截图 + Vision OCR + 220ms 监看帧
   - 计算器纯后台 `2 + 3 = 5`（前后前台应用名、`focusStolenByApp`）
   - 多窗口并发观测耗时
   - `Modot.app` 内模型端到端 + 小窗实时监看 + 退出零残留进程
3. **新发现问题分级（P0/P1/P2）与复现步骤**。
