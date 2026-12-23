# Modot CLI Hub (`v1.1.16`) macOS Apple Silicon 真机构建与验收指南

> 适用分支：`gemini/clihub-mac`（**仅限私有仓库** `DOK14/modot-cli-hub` / `DOK14/my-agent`，**严禁推送到公开仓库 `DOK14/Modot`**）  
> 目标机型：Apple Silicon Mac（arm64，macOS 14.0+ / macOS 27），Node.js ≥ 22.12，Xcode CLT（`swiftc` / `clang` / `git`）  
> 目标产物：`~/Applications/Modot CLI Hub.app`（`appId: org.modot.clihub.desktop`，默认端口 `8795`，独立配置目录 `~/Library/Application Support/Modot CLI Hub`），与现有 `~/Applications/Modot.app`（端口 `8788`）完全并存不冲突。

---

## 0. 仓库与环境前置守则

1. **严格仓库隔离**：所有拉取与测试仅在私有仓库的 `gemini/clihub-mac` 分支执行，不动 `master`/`main`，不碰公开仓库 `DOK14/Modot`，不修改用户已有的 `~/Applications/Modot.app` 和 `~/Library/Application Support/Modot`。
2. **WorkBuddy / 代理 Shell 环境变量提示**：若从 WorkBuddy 等 Electron 宿主终端执行启动命令，请务必清掉 `ELECTRON_RUN_AS_NODE` 与 `NODE_OPTIONS`：
   ```bash
   env -u ELECTRON_RUN_AS_NODE -u NODE_OPTIONS open -a "$HOME/Applications/Modot CLI Hub.app"
   ```
3. **本机固定自签证书检查**（避免每次重打包丢失辅助功能/屏幕录制权限）：
   ```bash
   security find-identity -v -p codesigning | grep "Modot Local Dev Signing"
   # 若未找到，执行一次创建并信任本机证书：
   # bash desktop/scripts/setup-macos-local-cert.sh
   ```

---

## Stage 1：拉取分支并执行源码级快速单测

```bash
# 如尚未克隆私有仓库，请使用对应私有仓库地址：
# git clone -b gemini/clihub-mac https://github.com/DOK14/modot-cli-hub.git modot-cli-hub
cd modot-cli-hub
git checkout gemini/clihub-mac
git pull --ff-only origin gemini/clihub-mac
git status --short   # 应为空

# 1. Python 单元测试（如系统 Python 缺少 PyYAML，可先 `python3 -m pip install PyYAML`，或直接使用已构建包内 Python）
python3 -m unittest -v \
  tools.test_clihub_macos_engines \
  tools.test_macos_m4_desktop \
  tools.test_macos_r1_adaptations \
  tools.test_macos_r3_adaptations \
  tools.test_macos_r4_adaptations \
  tests.test_cli_engines_and_mcp

# 2. Desktop JS 单元测试（CLI Hub 打包隔离 + 生命周期 + 外部编辑器 + 内置浏览器）
node tools/test_clihub_macos_packaging.cjs
node tools/test_desktop_lifecycle_and_binding.cjs
node tools/test_external_editor.cjs
node tools/test_browser_controls.cjs
```

**预期结果**：全部 PASS（0 fail、0 error）。

---

## Stage 2：构建独立的 `Modot CLI Hub.app` 并核验签名与共存隔离

```bash
# 仅构建并原子安装到 ~/Applications/Modot CLI Hub.app（如需同时产出 .dmg，追加 --dmg）：
bash ./Build-Modot-CLI-Hub.command --no-relaunch
```

构建完成后逐项核验：

```bash
APP="$HOME/Applications/Modot CLI Hub.app"

# 1. 打包完整性、arm64 Mach-O、Info.plist、ASAR 与后端模块（含 cli_engines / warm_pool / modot_mcp_server）校验
node tools/test_macos_build.cjs "$APP"

# 2. 原生三件套与 rpath 核验
BIN="$APP/Contents/Resources/app.asar.unpacked/backend/bin"
file "$BIN/libmodot_mac_desktop.dylib" "$BIN/mac-desktop-native.node" "$BIN/modot-mac-desktop"
otool -L "$BIN/mac-desktop-native.node" | grep "@loader_path/libmodot_mac_desktop.dylib"

# 3. 严格签名与固定证书核验（确认是 org.modot.clihub.desktop 且非 cdhash）
codesign --verify --deep --strict "$APP" && echo "CODESIGN_OK"
codesign -d -r - "$APP"

# 4. 确认现有 Modot.app 未受影响
ls -ld "$HOME/Applications/Modot.app" "$HOME/Applications/Modot CLI Hub.app"
```

启动应用并核验端口、Dock 与进程归属：

```bash
env -u ELECTRON_RUN_AS_NODE -u NODE_OPTIONS open -a "$HOME/Applications/Modot CLI Hub.app"
sleep 4

# 核验 Dock 前台应用类型（应为 Foreground）
lsappinfo list | grep -A 8 "Modot CLI Hub"

# 核验 8795 端口健康接口与数据根隔离
TOKEN=$(cat "$HOME/Library/Application Support/Modot CLI Hub/data/api-token")
curl -fsS -H "X-Harness-Token: $TOKEN" "http://127.0.0.1:8795/api/health?full=1"
```

**预期结果**：
- `codesign --verify --deep --strict` 输出 `CODESIGN_OK`；
- `designated => identifier "org.modot.clihub.desktop" and certificate leaf = H"..."`；
- `http://127.0.0.1:8795/api/health?full=1` 返回 HTTP 200，`paths.data` 指向 `~/Library/Application Support/Modot CLI Hub/data`；
- 原有 `~/Applications/Modot.app` 完好无损。

---

## Stage 3：外部 CLI 引擎实测（重点覆盖 `codex` 与 `workbuddy`）

### 3.1 自动发现、PATH 补全与认证状态探针

```bash
TOKEN=$(cat "$HOME/Library/Application Support/Modot CLI Hub/data/api-token")
curl -fsS -H "X-Harness-Token: $TOKEN" "http://127.0.0.1:8795/api/v2/cli-engines?refresh=1" | python3 -m json.tool
```

**核验点**：
- `codex` 与 `workbuddy` 均显示 `installed: true`；
- `executablePath` 保留词法路径（例如 `/opt/homebrew/bin/codex`、`~/.local/bin/codex`、`~/.workbuddy/.../codebuddy` 等，不误解引用到 `node_modules` 深层目录）；
- 即使 `Modot CLI Hub.app` 从 Finder 启动（极简 `/usr/bin:/bin` PATH），仍能识别本机 Homebrew / nvm / WorkBuddy CLI 并正确查询 `authStatus.authenticated` / `authStatus.detail` 与 `models` 列表；
- 若某引擎未在 `PATH` 中，在「设置 → 外部 CLI 引擎」点击写入用户 PATH，应仅在 `~/.zshrc` 写入 `# >>> Modot CLI Hub PATH >>>` 受管区块且可撤销。

### 3.2 `codex` 端到端实测（可在 Modot CLI Hub UI 内操作）

1. 新建一个临时测试目录并绑定项目，主引擎切换到 **Codex**：
   - **第 1 轮**：让 Codex 在目录中创建一个测试脚本并调用 `modot_list_engines`（验证 Modot Local MCP 联通与 `Modot CLI Hub.app` 带空格路径的 Python 启动正常）。
   - **第 2 轮**（同会话追问）：让 Codex 修改刚创建的脚本；查看暖进程池状态 `GET /api/v2/cli-engines/warm-pool`，确认 `codex` 命中 `codex app-server` 暖连接（`warmHit: true`）且报告非零 `ramMb`。
   - **Worktree Diff 与本机会话导入**：确认改动进入 Modot Diff 审查面板；在左侧/设置查看 Codex 本机会话列表（只读读取 `~/.codex/state_5.sqlite`）。
   - **官方终端登录入口**：在设置页点击一次 Codex 的「官方登录」（如已登录可点后直接关闭窗口），确认自动弹出 macOS `Terminal.app` 且命令行可正常执行、无 `ELECTRON_RUN_AS_NODE` 污染、关闭后临时 `.command` 脚本自动清理。
   - **中断清理**：发起一个长耗时命令（如 `sleep 30`），运行 2 秒后点击「停止」，用 `ps aux | grep -i sleep` 确认整棵子进程树已清理无残留。

### 3.3 `workbuddy`（`codebuddy`）端到端实测

1. 切换引擎为 **WorkBuddy**：
   - **第 1 轮**：执行简单读取 + 调用 `modot_list_engines`（验证 `--mcp-config` + `--strict-mcp-config` + `--allowedTools mcp__modot__*` 正常放行 Modot MCP）。
   - **第 2 轮**（同会话追问）：验证 `stream-json` 暖进程复用（`warmHit: true`）、流式思考（`thinking_delta`）与正文输出正常、暖池状态显示非零 `ramMb`。
   - **本机会话发现与预览**：验证能读取 `~/.codebuddy/projects` 或 `~/.workbuddy/projects` 中的会话列表与消息预览。
   - **中断清理**：发起耗时命令并点击「停止」，确认无残留 `codebuddy` / 子进程。

### 3.4 跨引擎协同（Codex ↔ WorkBuddy）

1. 在 Codex 会话中触发一次 `modot_create_subtask(engine="workbuddy", kind="report", ...)` 或 `modot_fork_conversation(engine="workbuddy", worktree=true)`：
   - 确认子任务/子会话正常由 WorkBuddy 执行并返回结果，不与主会话互踩目录。

---

## Stage 4：macOS Computer Use 2.5 + 原生非激活 `NSPanel` 监看小窗回归

1. 首次在「系统设置 → 隐私与安全性」为 **`Modot CLI Hub`** 勾选 **辅助功能** 与 **屏幕录制**（固定证书签名，后续重打包永久保留）。
2. 打开系统「计算器」并使其处于后台遮挡状态（`visible_background`），核验原生活桥：
   ```bash
   BRIDGE="$HOME/Library/Application Support/Modot CLI Hub/data/runs/workbench/browser-cdp-bridge.json"
   PORT=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["port"])' "$BRIDGE")
   BTOK=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["token"])' "$BRIDGE")

   curl -fsS -X POST -H "X-Modot-Browser-Token: $BTOK" -H "Content-Type: application/json" \
     -d '{}' "http://127.0.0.1:$PORT/mac-desktop/status"
   curl -fsS -X POST -H "X-Modot-Browser-Token: $BTOK" -H "Content-Type: application/json" \
     -d '{"method":"permissions","params":{}}' "http://127.0.0.1:$PORT/mac-desktop/call"
   ```
   **预期**：`hostMode: "in_process_dylib"`、`accessibility: true`、`screenRecording: true`、`signingMode: "certificate"`。
3. 在 Modot CLI Hub 内对后台「计算器」执行：
   - `desktop_observe(capture="window", ocr="always")` → 正常抓到非空白画面 + Apple Vision OCR；
   - `desktop_act(action="invoke")` 后台点击计算 → `deliveryMode: "ax_background"`、`focusStolenByApp: false`；
   - `desktop_act(action="click_text", text="7", region_bounds=[0,120,230,288])` → `locator: "vision_ocr_ax_hit"`、`focusStolenByApp: false`、`screenChanged: true`；
   - `desktop_act(action="click_at", relative_to_window=true, ...)` → `locator: "coordinate_ax_hit"`、`focusStolenByApp: false`；
   - 监看小窗出现时检查 `/desktop-monitor/status`：`panelMeta.isPanel === true`、`hasNonActivatingMask === true`、`becomesKeyOnlyIfNeeded === true`；切到 Finder 前台后点击/折叠/拖动/关闭监看小窗，前台应用始终保持 Finder、不唤醒 `Modot CLI Hub` 主窗。

---

## Stage 5：产出可安装的 `.dmg` 与 SHA-256（可选，验收通过后执行）

```bash
bash ./Build-Modot-CLI-Hub.command --dmg --no-relaunch
ls -lh "$HOME/Desktop/Modot-CLI-Hub-v1.1.16-macos-arm64.dmg"*
cat "$HOME/Desktop/Modot-CLI-Hub-v1.1.16-macos-arm64.dmg.sha256"
```

---

## 验收回执模板

请将以下信息贴回开发端：
1. `git log -1 --oneline` 与 Stage 1 单测通过数；
2. Stage 2 构建退出码、`codesign` 固定证书摘要、8795 健康检查与 `Modot.app` 并存情况；
3. Stage 3 `GET /api/v2/cli-engines?refresh=1` 中 `codex` 与 `workbuddy` 的 `installed` / `executablePath` / `authStatus.authenticated` / `authStatus.detail` / `models` 数量，以及两轮暖池（`GET /api/v2/cli-engines/warm-pool`）、MCP 调用、Terminal.app 登录拉起、停止清理和跨引擎派单结果；
4. Stage 4 Computer Use（`in_process_dylib`、`focusStolenByApp`、`panelMeta.isPanel`）复核结果；
5. 如有任何失败，请附原始报错 JSON / 日志片段。
