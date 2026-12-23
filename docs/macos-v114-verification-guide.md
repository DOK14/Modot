# Modot macOS (v1.1.4 基线 · M0–M3 + R1–R4) Apple Silicon 真机验收指南

> **用途**：本指南可直接交给运行在 **Apple Silicon Mac** 上的任意编码 Agent（Claude Code / Codex / Antigravity / Cursor / Gemini CLI 等）按步骤执行完整真机测试并输出验收报告。  
> **目标仓库**：`https://github.com/DOK14/my-agent.git`  
> **目标分支**：`gemini/modot-mac-v114`（基于 Windows v1.1.4 基线 `165b0940`，包含 M0–M3 移植及 R1–R4 全部适配，最新代码提交 `86632768`）

---

## 0. 背景与范围边界（给执行测试的 Agent 先读）

### 已在 Windows + WSL Ubuntu 预验证通过的内容
以下逻辑已在 Linux POSIX（Bubblewrap + FUSE 3）与 Windows 上实跑通过：
- M0 POSIX 桌面服务归属、控制管道断开与崩溃恢复
- M2/M3 POSIX PTY 终端、Bubblewrap 隔离副本、FUSE 草稿读写/写回/撤销、多挂载子进程隔离、隔离解析器
- R1 POSIX 原子 CAS 写入（`restorations` / `integrations` / `project_shell` / `local_file_access`）、macOS 安全基线路径规则、平台运行时事实、路径回退
- R2 `.app` 外部编辑器单测、托盘图标逻辑单测、协议生成校验、前端 `tsc + vite build` 零报错、WSL Electron 工作间冒烟
- R3 `MDV1` 加密信封防篡改单测、POSIX `duplex` + `minimal_runtime` 隔离插件（stdio MCP / plugin hooks）、离线 `git clone` 仓库导入
- R4 Node/Homebrew 沙箱前缀与 `MODOT_TEST_ENV` 租约、POSIX `Family` 会话进程树回收、POSIX `hooks` 超时杀树、双 FUSE 并发挂载同进程隔离

### 本次 Mac 真机必须重点验证的原生能力（此前从未在真机运行）
1. **macOS Seatbelt (`/usr/bin/sandbox-exec`)**：真实默认拒绝策略、只读/可写副本、断网、Node/Homebrew 白名单前缀、duplex stdio MCP、隔离解析器、离线仓库导入
2. **`Security.framework` 钥匙串 + `CommonCrypto` (`libSystem.B.dylib`)**：`loop/plugin_connections.py` 的真实加密、解密、重读与清理
3. **`CoreServices` `FSEvents` (`loop/darwin_fsevents.py`)**：真实目录监听、`FSEventStreamFlushSync`、`.git` 过滤、增量事件与 `close()` 退出稳定性
4. **macOS `lsof` + `ps` 端口归属 (`loop/port_owner.py`)**：真实 `start_application` 本地预览回环监听归属判定
5. **macFUSE + `mfusepy` 子进程隔离挂载 (`loop/posix_mount.py`)**：单挂载与并发双挂载、APFS 语义、卸载与异常退出无残留挂载点；以及无 macFUSE 时的安全拒绝与前端引导卡片
6. **Apple Silicon 源码打包与本机 ad-hoc 签名 (`Build-Modot.command` / `test_macos_build.cjs`)**：独立 CPython 3.13 arm64、原生 wheel 加载、`codesign --verify --deep --strict`、打包后真实 `.app` 启动与复验
7. **macOS 桌面原生交互**：菜单栏 `18×18` 模板图托盘、`.app` 外部编辑器拉起、`Cmd+A` 作用域全选、`Cmd+Enter` 发送、`Cmd+P` / `⇧Cmd+P` / `Cmd+S`、`Ctrl+\`` 终端与 `Ctrl+C`

### 明确不在本次验收范围内（请勿判为失败）
- **R5.1 macOS Computer Use（M4）**：`AXUIElement` / `ScreenCaptureKit` 尚未适配，单独立项
- **R5.2 Apple Developer ID 公证 / DMG / 自动更新**：本阶段仅验证本机 ad-hoc 自签
- **R5.3 v1.1.5 特性**：多 Harness CLI / Local MCP / AGY 预热池不在 v1.1.4 分支内
- **已知 v1.1.4 历史测试漂移（非 macOS 改动引入）**：`tools/test_plugin_connections.py` 中的 `test_agent_finds_live_authorized_repositories_across_pages` 与 `test_repository_lookup_discards_in_flight_result_after_local_revocation` 仍 mock 旧版 `permissions._review`，会因等待人工审批阻塞；请按 Stage 3 指定的 5 个有效用例执行即可

---

## 1. 安全红线（Agent 必须遵守）

1. **隔离目录**：所有测试均在临时目录（`mktemp -d`）和临时 `HARNESS_DATA` 下运行，**禁止**修改或删除用户的真实项目目录与正式配置目录 `~/Library/Application Support/Modot`。
2. **隔离钥匙串项**：Stage 2.1 的钥匙串探针必须使用临时 `HARNESS_DATA`（从而生成独立账号 `vault-<temp_hash>`），并在结束后用 `security delete-generic-password` 删净测试项，**禁止**删除用户已有的钥匙串条目。
3. **图形会话运行**：请在已登录的 macOS 图形桌面终端中运行测试（Electron 窗口、登录钥匙串和 macFUSE 依赖当前 GUI 会话；若通过 SSH 登录，钥匙串会报 `-25308 errSecInteractionNotAllowed`，且 Electron 无法创建窗口）。
4. **只测不推**：除非用户额外授权，测试过程中不要 `git push`，不要修改 `main`/`master` 分支；若排查问题做了本地临时调试改动，请在报告中明确说明并保持现场干净。

---

## 2. Stage 0：环境体检与检出代码

### 2.1 检出分支
```bash
git clone https://github.com/DOK14/my-agent.git modot-mac-v114-verify
cd modot-mac-v114-verify
git checkout gemini/modot-mac-v114
git log --oneline -n 10
```
确认 `HEAD` 包含 `macOS R4: Node/Homebrew & env leases, POSIX debugging/hooks, language tools, FSEvents & isolated FUSE mounts`（`86632768` 或其后的文档提交）。

### 2.2 记录宿主环境信息（写入验收报告）
```bash
sw_vers
uname -m
node -p 'process.version + " " + process.platform + " " + process.arch'
/usr/bin/git --version
xcode-select -p
ls -la /usr/bin/sandbox-exec /usr/sbin/lsof /usr/bin/codesign
ls -la /Library/Filesystems/macfuse.fs /usr/local/lib/libfuse* 2>&1 || true
command -v brew node npm clangd rust-analyzer pyright 2>&1 || true
```

**前置条件核对**：
- 机型架构：`arm64`（Apple Silicon），macOS **14.0+**（PyAV 19.0.2 arm64 wheel 要求）
- Node.js：**arm64 版 22.12+**（`node -p 'process.platform + " " + process.arch'` 必须为 `darwin arm64`）
- Apple Command Line Tools：`/usr/bin/git --version` 可正常返回
- **macFUSE（可选但强烈建议）**：安装 [macFUSE](https://macfuse.github.io/) 并在系统设置「隐私与安全性」批准内核/系统扩展后重启。若本机未装 macFUSE，仍可完成其余全部阶段，并在 Stage 2.5 / Stage 5 记录「无 macFUSE 降级行为」。

### 2.3 准备 Python 与桌面测试运行时（二选一，推荐方式 A）

#### 方式 A（推荐）：先一键构建 `Modot.app`，直接复用随包全量 Python
该方式一次跑通 M1 打包 + 自签，同时免费获得含全部锁定二进制依赖（`debugpy`, `dulwich`, `urllib3`, `mfusepy`, `PyYAML`, `Pillow`, `pypdf`, `openpyxl`, `defusedxml`, `av`）的 arm64 Python 3.13：
```bash
bash ./Build-Modot.command
# 记录终端末尾输出的 APP 路径，例如：
export MODOT_APP="$(ls -dt "$HOME"/Applications/Modot-local-*/Modot.app | head -n 1)"
export HARNESS_PYTHON="$MODOT_APP/Contents/Resources/app.asar.unpacked/python/bin/python3"
export HARNESS_GIT="/usr/bin/git"
"$HARNESS_PYTHON" -B -c 'import sys, platform, debugpy, dulwich, urllib3, yaml, mfusepy, av; print(sys.version, platform.machine())'
```

#### 方式 B（轻量源码直跑，暂不打包 `.app`）：
```bash
python3 -m venv "$HOME/.venvs/modot-v114-verify"
export HARNESS_PYTHON="$HOME/.venvs/modot-v114-verify/bin/python3"
export HARNESS_GIT="/usr/bin/git"
"$HARNESS_PYTHON" -m pip install --upgrade pip
"$HARNESS_PYTHON" -m pip install -r desktop/requirements-macos.txt
npm --prefix desktop ci
npm --prefix desktop run setup:v2
npm --prefix desktop exec -- install-electron
npm --prefix desktop run build:v2
```

---

## 3. Stage 1：静态检查与快速桌面单元测试（约 15 秒）

```bash
"$HARNESS_PYTHON" -B tools/generate_workbench_protocol.py --check
node --check desktop/main.js desktop/lifecycle-v2.cjs desktop/external-editor.cjs
node tools/test_external_editor.cjs
node tools/test_desktop_lifecycle_and_binding.cjs
```
**通过标准**：全部命令退出码为 `0`，无未同步协议 diff，`test_external_editor.cjs` 与 `test_desktop_lifecycle_and_binding.cjs` 全部 `PASS`。

---

## 4. Stage 2：macOS 原生底层实弹探针（核心！按顺序逐项执行）

> 以下探针验证 6 个在 Linux/Windows 上无法真实执行的 macOS 原生系统桥接，全部使用独立临时目录并自动清理。

### 探针 2.1：`Security.framework` 钥匙串 + `CommonCrypto` 加解密 (`loop/plugin_connections.py`)
```bash
"$HARNESS_PYTHON" -B - <<'PY'
import os, subprocess, tempfile
from pathlib import Path

with tempfile.TemporaryDirectory(prefix="modot-vault-probe-") as tmp:
    os.environ["HARNESS_DATA"] = tmp
    from loop import plugin_connections as pc
    account = pc._darwin_account().decode("ascii")
    secret = b"modot-macos-keychain-roundtrip-secret-2026"
    try:
        blob = pc.crypt(secret, True)
        assert blob[:4] == b"MDV1", f"unexpected header: {blob[:4]!r}"
        plain = pc.crypt(blob, False)
        assert plain == secret, "round-trip mismatch"
        # 篡改密文末字节必须被 HMAC 拒绝
        tampered = bytearray(blob)
        tampered[-1] ^= 0xFF
        try:
            pc.crypt(bytes(tampered), False)
            raise AssertionError("tampered blob should have failed")
        except ValueError:
            pass
        # 第二次在全新子进程仅执行 decrypt，验证密钥确实已持久化到系统钥匙串
        out = subprocess.check_output(
            [os.environ["HARNESS_PYTHON"], "-B", "-c",
             "import sys; from loop import plugin_connections as pc; "
             "print(pc.crypt(bytes.fromhex(sys.argv[1]), False).decode())",
             blob.hex()],
            env={**os.environ, "HARNESS_DATA": tmp},
            text=True,
        ).strip()
        assert out == secret.decode(), f"cross-process decrypt mismatch: {out!r}"
        print(f"PASS Probe 2.1 Keychain + CommonCrypto (isolated account={account})")
    finally:
        subprocess.run(
            ["/usr/bin/security", "delete-generic-password", "-s", "Modot.PluginVault", "-a", account],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
PY
```
- **通过标准**：输出 `PASS Probe 2.1 Keychain + CommonCrypto ...`；若弹出系统钥匙串授权对话框，点击「允许/始终允许」并记录是否出现及重读子进程是否免弹窗。

### 探针 2.2：`CoreServices` `FSEvents` 真实目录监听 (`loop/darwin_fsevents.py`)
```bash
"$HARNESS_PYTHON" -B - <<'PY'
import tempfile, time
from pathlib import Path
from loop import darwin_fsevents as df, directory_generation as dg, directory_changes as dc

with tempfile.TemporaryDirectory(prefix="modot-fsevents-probe-") as tmp:
    root = Path(tmp).resolve()
    (root / ".git").mkdir()
    g0 = dg.generation(root)
    assert g0 is not None, "FSEvents generation returned None on darwin"
    c0, _ = dc.changes(root)
    sg0 = dc.source_generation(root)
    assert c0 is not None and sg0 is not None

    # 1) 修改 .git 内部：generation 变化，但 source_generation 应忽略 .git
    (root / ".git" / "index").write_text("git-meta", encoding="utf-8")
    time.sleep(0.08)
    sg1 = dc.source_generation(root)
    assert sg1 == sg0, f".git write unexpectedly bumped source_generation: {sg0} -> {sg1}"

    # 2) 创建、修改、重命名普通源码文件
    f1 = root / "hello.py"
    f1.write_text("x = 1\n", encoding="utf-8")
    time.sleep(0.08)
    g1 = dg.generation(root)
    c1, changed = dc.changes(root, c0)
    sg2 = dc.source_generation(root)
    assert g1 != g0, f"generation did not advance: {g0} -> {g1}"
    assert sg2 != sg0, f"source_generation did not advance: {sg0} -> {sg2}"
    assert changed is not None and "hello.py" in changed, f"missing hello.py in changes: {changed!r}"

    f2 = root / "renamed.py"
    f1.rename(f2)
    time.sleep(0.08)
    c2, ev = dc.change_events(root, c1)
    assert ev is not None and any(name in ("hello.py", "renamed.py") for name, _ in ev), f"missing rename event: {ev!r}"

    df.close()
    print(f"PASS Probe 2.2 FSEvents live watch (g: {g0}->{g1}, changes={sorted(changed)}, rename_events={ev})")
PY
```
- **通过标准**：无崩溃/段错误，`.git` 变更不误触发 `source_generation`，新建与重命名文件被精准捕获，`df.close()` 干净退出。

### 探针 2.3：`lsof` + `ps` 回环端口进程归属 (`loop/port_owner.py`)
```bash
"$HARNESS_PYTHON" -B - <<'PY'
import os, socket, subprocess, sys, time
from loop import port_owner as po, runtime as rt

with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]

child = subprocess.Popen(
    [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
other = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(15)"],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
try:
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)
    ident = rt.identity(child.pid)
    assert ident not in (None, "unknown"), f"unexpected identity: {ident}"
    owned = po.owned_listener(port, child.pid, ident)
    parent_owned = po.owned_listener(port, os.getpid(), rt.identity(os.getpid()))
    unrelated = po.owned_listener(port, other.pid, rt.identity(other.pid))
    assert owned is True, f"expected owned_listener=True for child pid={child.pid} port={port}"
    assert parent_owned is True, "expected owned_listener=True for ancestor pid"
    assert unrelated is False, "expected owned_listener=False for unrelated sibling pid"
    print(f"PASS Probe 2.3 Darwin lsof port ownership (pid={child.pid}, port={port}, identity={ident})")
finally:
    for proc in (child, other):
        proc.terminate()
        proc.wait(timeout=5)
PY
```
- **通过标准**：`owned_listener` 对真实监听子进程返回 `True`，对非监听父进程返回 `False`。

### 探针 2.4：Seatbelt (`/usr/bin/sandbox-exec`) + Node/Homebrew 前缀探测
```bash
"$HARNESS_PYTHON" -B - <<'PY'
import shutil
from loop import posix_sandbox as ps, native_language_tools as nlt

kind, exe = ps._launcher()
print("sandbox launcher:", kind, exe)
assert kind == "seatbelt" and exe == "/usr/bin/sandbox-exec", f"unexpected launcher: {(kind, exe)}"
print("homebrew roots:", [str(p) for p in ps._darwin_homebrew_roots()])
print("clangd candidates:", [str(p) for p in list(nlt.candidates("clangd"))[:6]])
print("rust target:", nlt.rust_target())
print("node on PATH:", shutil.which("node"))
print("PASS Probe 2.4 Seatbelt launcher & macOS toolchain discovery")
PY
```

### 探针 2.5：macFUSE 与 `mfusepy` 加载核对
```bash
"$HARNESS_PYTHON" -B - <<'PY'
try:
    import mfusepy
    print("PASS Probe 2.5 mfusepy loaded macFUSE library:", getattr(mfusepy, "_libfuse", "ok"))
except (ImportError, OSError, RuntimeError) as exc:
    print("INFO Probe 2.5 macFUSE unavailable (expected if macFUSE not installed):", type(exc).__name__, exc)
PY
```
- 若本机已安装 macFUSE 并获系统批准，应输出 `PASS Probe 2.5 mfusepy loaded macFUSE library ...`；若未安装，应干净捕获异常且后续 `test_posix_mount` 中 `driver_unavailable_never_launches` 必须确认命令拒绝在宿主偷跑。

### 探针 2.6：APFS 原子 CAS 写入（`renameatx_np`）与符号链接拒绝 (`loop/exclusive_file.py`)
```bash
"$HARNESS_PYTHON" -B - <<'PY'
import hashlib, tempfile
from pathlib import Path
from loop import exclusive_file as ef

with tempfile.TemporaryDirectory(prefix="modot-apfs-cas-") as tmp:
    root = Path(tmp).resolve()
    target = root / "note.txt"
    target.write_bytes(b"v1")
    h1 = hashlib.sha256(b"v1").hexdigest()
    # 正常原子交换更新
    ef.write(target, root, b"v2", expected=h1, limit=1024 * 1024)
    assert target.read_bytes() == b"v2"
    # 旧哈希冲突必须被拒绝
    try:
        ef.write(target, root, b"v3", expected=h1, limit=1024 * 1024)
        raise AssertionError("stale hash should raise Conflict")
    except ef.Conflict:
        pass
    # 符号链接写入必须被拒绝
    link = root / "escape.txt"
    outside = root.parent / (root.name + "-outside.txt")
    outside.write_bytes(b"keep")
    link.symlink_to(outside)
    try:
        try:
            ef.write(link, root, b"pwn", expected=None, limit=1024 * 1024)
            raise AssertionError("symlink should raise Conflict")
        except ef.Conflict:
            pass
        assert outside.read_bytes() == b"keep"
    finally:
        outside.unlink(missing_ok=True)
    print("PASS Probe 2.6 APFS exclusive_file atomic CAS & symlink guard")
PY
```

---

## 5. Stage 3：全量 Python 自动化测试矩阵

> 所有测试在源码根目录执行，确保 `HARNESS_PYTHON` 和 `HARNESS_GIT` 已设置。

### 3.1 macOS / POSIX 专项套件（M0 + M2 + M3 + R1 + R3 + R4）
```bash
"$HARNESS_PYTHON" -B -W error::ResourceWarning -m unittest -v \
  tools.test_desktop_posix \
  tools.test_posix_terminal \
  tools.test_posix_sandbox \
  tools.test_macos_r1_adaptations \
  tools.test_macos_r3_adaptations \
  tools.test_macos_r4_adaptations
```
**重点观察**：
- `test_posix_sandbox`：所有回执在 macOS 上应为 `seatbelt-task-copy`，含只读副本、可写副本、断网、停止、退出清理、命名测试环境 `MODOT_TEST_ENV` 持久化与释放
- `test_macos_r4_adaptations`：
  - 若本机已安装 Node.js，`test_populate_workspace_and_optional_node_in_posix_sandbox` 会真实在 Seatbelt 中运行 `node -e "console.log(40+2)"`
  - 若本机已安装 macFUSE，`test_concurrent_fuse_mounts_in_same_process_isolate_cleanly` 会真实同进程并发挂载 2 个独立 FUSE 卷并互不干扰地卸载

### 3.2 macFUSE 沙箱草稿专项（已安装 macFUSE 时必跑；未装时核对仅 `driver_unavailable_never_launches` 通过或按预期跳过）
```bash
"$HARNESS_PYTHON" -B -m unittest -v tools.test_posix_mount
# 运行后核对无残留挂载点：
mount | grep -i fuse || echo "OK: no leftover FUSE mounts"
```

### 3.3 R1 / R3 / R4 解锁的跨平台核心能力套件
```bash
"$HARNESS_PYTHON" -B -m unittest -v \
  tools.test_restorations \
  tools.test_integrations \
  tools.test_application_preview \
  tools.test_plugin_packages \
  tools.test_agent_debugging \
  tools.test_repository_import \
  tools.test_private_repository_import
```
**重点观察**：
- `test_application_preview`：全链路真跑 macOS `lsof` 端口归属校验
- `test_plugin_packages`：全链路真跑 macOS Seatbelt `duplex` stdio MCP 与隔离插件 hooks
- `test_agent_debugging`：全链路真跑 `debugpy` 真实断点 + POSIX `Family` 进程树销毁
- `test_repository_import` & `test_private_repository_import`：全链路真跑 `dulwich` 拉 bundle + Seatbelt 离线 `git clone` 检出与清理

### 3.4 插件凭据保险库专项（避开 2 个 v1.1.4 已知 mock 漂移用例）
```bash
"$HARNESS_PYTHON" -B -m unittest -v \
  tools.test_plugin_connections.Connections.test_oauth_resource_pkce_callback_and_dpapi_vault \
  tools.test_plugin_connections.Connections.test_github_device_login_uses_only_the_public_client_id \
  tools.test_plugin_connections.Connections.test_oauth_selected_scope_and_uninstall_remove_credential \
  tools.test_plugin_connections.Connections.test_failed_uninstall_keeps_active_credential \
  tools.test_plugin_connections.Connections.test_write_needs_separate_grant_and_human_approval_even_in_full_mode
```
- 注意：上述测试若触发真实 macOS Keychain，需在 GUI 登录会话中运行；请确认测试结束后临时 profile 未污染用户目录。

---

## 6. Stage 4：Apple Silicon 打包、自签与 Electron 真实入口验签

### 4.1 构建与全量包内自动化验收（核心一键脚本）
若 Stage 0 采用方式 A，`$MODOT_APP` 已构建完成；否则先运行 `bash ./Build-Modot.command`。随后执行：
```bash
# 未装 macFUSE：
node tools/test_macos_build.cjs "$MODOT_APP"

# 已装 macFUSE（加 --draft 一并验包内挂载、写回、撤销）：
node tools/test_macos_build.cjs "$MODOT_APP" --draft
```
该脚本自动串行验证：
1. `Info.plist` / `CFBundleIdentifier` / `icns` / `LSMinimumSystemVersion=14.0` / ASAR 完整性哈希 / 后端清单完整性 / 全部原生 Mach-O 含 `arm64` / 从内到外签名顺序
2. `codesign --verify --deep --strict` + ad-hoc 签名标记
3. 包内独立 Python 加载全部依赖（含 `debugpy`, `dulwich`, `urllib3`, `av`, `PIL`, `pypdf`, `openpyxl`, `defusedxml`, `yaml`）与进程身份读取
4. 包内后端运行 `test_posix_sandbox.py`（及 `--draft` 时的 `test_posix_mount.py`）
5. 打包后 `.app` 真实拉起 Electron 跑完：`test_desktop_source_electron.cjs`（首问/续问/中断崩溃恢复）、`test_posix_workroom_electron.cjs`（中文/空格/`#` 路径工作树、快捷键、编辑保存、Git 差异、PTY 终端、Atlas 跳函数）、`test_workroom_file_preview.cjs`（20 项文件预览）
6. 运行后再执行 `codesign --verify --deep --strict`，最终输出 `PASS native signed app and post-launch verification`。

### 4.2（仅方式 B 源码开发态补充）直接运行源码态 Electron 测试
```bash
node tools/test_desktop_source_electron.cjs
node tools/test_posix_workroom_electron.cjs
node tools/test_workroom_file_preview.cjs
```

---

## 7. Stage 5：人工 / 交互式桌面检查清单（自动化无法完全替代）

请在 Mac 图形界面中双击打开构建出的 `Modot.app`（**建议使用全新临时配置目录，或确认不影响自己已有正式数据**），逐项勾验并记录结果：

- [ ] **5.1 Finder 双击启动与孤儿进程回收**：双击 `Modot.app` 正常打开主界面；关闭后用 `⌘Q` 退出，终端检查 `ps aux | grep -iE 'Modot|owned-process|posix_mount|typescript-language-worker'` 确认无残留后台进程。
- [ ] **5.2 菜单栏托盘原生外观与交互**：顶部菜单栏出现 `18×18` 单色模板图标，切换系统「浅色 / 深色外观」时自动反色清晰可见；点击图标稳定弹出菜单（不与窗口显隐抢焦点），点击「打开 Modot」可正常呼出窗口。
- [ ] **5.3 macOS 快捷键与作用域全选**：
  - `⌘A` 在对话输入框仅全选输入框、在代码编辑器仅全选当前文件、在普通正文区域不误选整页外壳；
  - `⌘P` 快速打开文件、`⇧⌘P` 命令面板、`⌘S` 保存、`⌘Enter` 发送消息、`⌃\``（Control+反引号）切换终端；
  - 真实终端内运行 `sleep 60` 按 `Ctrl+C` 可正常中断；运行 `sleep 60 & echo $!` 后关闭终端，核对该后台进程已被回收。
- [ ] **5.4 外部编辑器 `.app` 选择与打开**：在设置里选择 `/Applications/Visual Studio Code.app`（或 `Cursor.app` / `/System/Applications/TextEdit.app`），在工作间右键/按钮用外部编辑器打开文件，确认成功拉起且 VS Code/Cursor 能跳转到指定行。
- [ ] **5.5 文案去 Windows 化核对**：检查设置页、权限审批卡片、空工作间提示，确认不再出现 `Dokan`、`以当前 Windows 用户身份运行`、`按 Ctrl+P` 等 Windows 硬编码文案（应显示 `macFUSE`、`macOS`、`⌘P`）。
- [ ] **5.6 沙箱草稿（有/无 macFUSE 两种状态）**：
  - *无 macFUSE 时*：触发沙箱草稿检查时，命令应安全拒绝且不在宿主偷跑，时间线渲染 **macFUSE 安装检查引导卡片**（不含 Windows Dokan 安装按钮）；
  - *有 macFUSE 时*：开启沙箱草稿运行修改命令，确认任务中源文件未变、完成后可写回或撤销，任务结束后 `mount | grep -i fuse` 无残留卷。
- [ ] **5.7 中文输入法、特殊路径与 APFS 大小写**：在含中文/空格/`#` 的项目路径下输入中文（确认回车选词不误发送），测试 APFS 大小写仅变化重命名与文件树刷新。
- [ ] **5.8（可选）真实模型 / GitHub OAuth / 在线仓库导入**：配置测试模型完成首问→`⌘Q`→重启续问；连接 GitHub 插件确认钥匙串持久化跨重启免重复登录；导入一个公开测试仓库验证无报错。

---

## 8. Stage 6：验收报告输出模板（测试完成后按此格式汇总）

请测试 Agent 在全部阶段结束后，按以下模板输出中文验收报告：

```markdown
# Modot macOS v1.1.4 真机验收报告

## 1. 测试环境
- 机型与系统：`sw_vers` + `uname -m`
- Git 提交：`git rev-parse --short HEAD`（分支 `gemini/modot-mac-v114`）
- Node / Git / Xcode CLT：...
- macFUSE 状态：已安装（版本 X.X.X）/ 未安装
- Homebrew / 外部工具：`node` / `clangd` / `rust-analyzer` / `pyright` 可用情况

## 2. 分阶段结果总览
| 阶段 | 项目 | 结果（PASS / FAIL / SKIP） | 通过/跳过/失败数 | 备注 |
| --- | --- | --- | --- | --- |
| Stage 1 | 静态校验 & 桌面单测 | | | |
| Stage 2.1 | Keychain + CommonCrypto | | | |
| Stage 2.2 | CoreServices FSEvents | | | |
| Stage 2.3 | lsof + ps 端口归属 | | | |
| Stage 2.4 | Seatbelt + Node/Homebrew | | | |
| Stage 2.5 | macFUSE 探测 | | | |
| Stage 2.6 | APFS CAS & Symlink 拦截 | | | |
| Stage 3.1 | macOS/POSIX 专项测试 | | | |
| Stage 3.2 | macFUSE 草稿挂载测试 | | | |
| Stage 3.3 | 解锁跨平台核心测试 | | | |
| Stage 3.4 | 插件凭据库专项（5项） | | | |
| Stage 4 | Build-Modot.command + test_macos_build.cjs | | | |
| Stage 5 | 交互式桌面检查（5.1–5.8） | | | |

## 3. 失败项与问题分级（如有）
- **P0（阻塞/崩溃/安全越界）**：复现命令、完整 stderr/traceback、影响范围
- **P1（核心功能异常但可绕过）**：...
- **P2（体验细节/文案/非关键边界）**：...

## 4. 残留清理核对
- 临时钥匙串测试项已删除：是 / 否
- `mount | grep -i fuse` 无残留挂载点：是 / 否
- 无残留 Modot / Python / FUSE 进程：是 / 否

## 5. 最终结论
- 是否可进入下一阶段（日常试用 / 准备 R5 专项）：[结论与建议修复顺序]
```
