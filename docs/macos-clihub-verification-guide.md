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

## Stage 6：CI 正式签名 / 公证 / 双平台清单自动对齐流水线（`M7-4`）

### 6.1 GitHub Actions 工作流（`.github/workflows/release-macos.yml`）

- **触发方式**：仅支持手动 `workflow_dispatch`（无 `push` / `pull_request` / `schedule` 自动触发，保护 Actions 配额）。
- **默认执行池**：`runner_mode: self-hosted`（`["self-hosted", "macos", "ARM64"]`）；如需云端 runner 须手动选择 `github-hosted`。单次任务超时 `45` 分钟。
- **默认干跑安全门**：`publish_release` 默认 `false`（仅构建、签名、公证、校验并上传清单 artifact，确认无误后再开启 `true` 通过 `gh release upload --clobber` 上传资产）。
- **临时钥匙串隔离**：CI 阶段将 `MACOS_CERT_P12_BASE64` 解码至临时目录并导入临时 keychain，执行 `security set-key-partition-list`，且无论成功或失败均在 `if: always()` 步骤销毁临时 keychain 与 `.p12` / `.p8` 临时凭据。

### 6.2 所需 Secrets 与公证鉴权模式

| Secret / 环境变量 | 说明 |
| --- | --- |
| `MACOS_CERT_P12_BASE64` / `MACOS_CERT_PASSWORD` | `Developer ID Application` 导出证书（Base64）与导入密码 |
| `APPLE_API_KEY_P8_BASE64` + `APPLE_API_KEY_ID` + `APPLE_API_ISSUER` | **推荐（CI 首选）**：App Store Connect API Key 模式（自动写入 `APPLE_API_KEY_PATH`） |
| `APPLE_NOTARY_PROFILE`（可选 `APPLE_NOTARY_KEYCHAIN`） | 本机已通过 `xcrun notarytool store-credentials` 存好的钥匙串配置 |
| `APPLE_ID` + `APPLE_APP_SPECIFIC_PASSWORD` + `APPLE_TEAM_ID` | Apple ID + App 专用密码 + Team ID 模式 |

### 6.3 无头 CI 构建与硬运行时权限

`desktop/scripts/macos-entitlements.plist` 声明 Electron、内置 Python 与语音转写所需的 5 项 Hardened Runtime 权限（`allow-jit`、`allow-unsigned-executable-memory`、`disable-library-validation`、`device.audio-input`、`automation.apple-events`）；`build-macos.cjs` 同步在 `Info.plist` 写入 `NSMicrophoneUsageDescription` 与 `NSSpeechRecognitionUsageDescription`。

```bash
# 无头构建 + Developer ID 硬运行时签名 + 公证装订 + 构建回执（不触碰 ~/Applications）
node desktop/scripts/build-macos.cjs \
  --ci \
  --product-config desktop/clihub/product.json \
  --dmg --dmg-out release-out \
  --notarize \
  --entitlements desktop/scripts/macos-entitlements.plist \
  --receipt-out release-out/macos-build-receipt.json
```

### 6.4 双平台发布清单自动对齐（`desktop/scripts/release-manifest-sync.cjs`）

单平台发版时**严格原样保留另一平台已有条目**（Mac CI 发布不会覆盖 Windows，Windows 发布不会覆盖 Mac），并在 `--check` 只读校验中核对 `clihub-update.json`、`updates/clihub.json`、`SHA256SUMS.txt` 与可选 `.dmg.sha256` 的文件名、HTTPS 地址、64 位十六进制 SHA-256、正整数体积及零隐私泄漏：

```bash
# 仅更新 macOS 产物并原样保留已有 win32-x64 条目
node desktop/scripts/release-manifest-sync.cjs \
  --version 1.1.16 \
  --tag clihub-v1.1.16 \
  --repo DOK14/Modot \
  --release-date 2026-12-31 \
  --mac-artifact release-out/Modot-CLI-Hub-v1.1.16-macos-arm64.dmg \
  --update-json release-out/clihub-update.json \
  --pages-json release-out/updates/clihub.json \
  --sums-file release-out/SHA256SUMS.txt \
  --mac-sha-file release-out/Modot-CLI-Hub-v1.1.16-macos-arm64.dmg.sha256

# 只读一致性核验（win32-x64 + darwin-arm64 双平台全量对齐）
node desktop/scripts/release-manifest-sync.cjs \
  --check \
  --update-json release-out/clihub-update.json \
  --pages-json release-out/updates/clihub.json \
  --sums-file release-out/SHA256SUMS.txt \
  --mac-sha-file release-out/Modot-CLI-Hub-v1.1.16-macos-arm64.dmg.sha256
```

---

## 验收回执模板

请将以下信息贴回开发端：
1. `git log -1 --oneline` 与 Stage 1 单测通过数；
2. Stage 2 构建退出码、`codesign` 固定证书摘要、8795 健康检查与 `Modot.app` 并存情况；
3. Stage 3 `GET /api/v2/cli-engines?refresh=1` 中 `codex` 与 `workbuddy` 的 `installed` / `executablePath` / `authStatus.authenticated` / `authStatus.detail` / `models` 数量，以及两轮暖池（`GET /api/v2/cli-engines/warm-pool`）、MCP 调用、Terminal.app 登录拉起、停止清理和跨引擎派单结果；
4. Stage 4 Computer Use（`in_process_dylib`、`focusStolenByApp`、`panelMeta.isPanel`）复核结果；
5. 如有任何失败，请附原始报错 JSON / 日志片段。
