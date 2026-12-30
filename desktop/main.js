// Electron 桌面入口。负责接入本地 Python 服务、创建 React 窗口和退出时收尾。
// 页面通过 preload-v2.cjs 发 IPC；bridge-v2.cjs 在主进程内代理到 bin/server.py，
// lifecycle-v2.cjs 管理窗口和托盘。隐藏或重载窗口会继续使用同一个后端。

require('./stdio-guard.cjs')()
const { app, BrowserWindow, shell, Menu, session, systemPreferences } = require('electron')
const { spawn, execFileSync } = require('child_process')
const os = require('os')
const path = require('path')
const fs = require('fs')
const http = require('http')
function resolveAppUserModelId() {
  try {
    const pkg = JSON.parse(fs.readFileSync(path.join(__dirname, 'package.json'), 'utf8'))
    const explicit = pkg.appId || pkg.build?.appId
    if (typeof explicit === 'string' && explicit.trim()) return explicit.trim()
    const label = String(pkg.productName || pkg.name || '').toLowerCase()
    if (label.includes('preview')) return 'org.modot.preview.desktop'
    if (label.includes('pilot')) return 'com.modot.desktop.pilot'
  } catch {}
  const appName = String(typeof app.getName === 'function' ? app.getName() : '').toLowerCase()
  if (appName.includes('preview')) return 'org.modot.preview.desktop'
  if (appName.includes('pilot')) return 'com.modot.desktop.pilot'
  return 'com.harness.desktop'
}
if (process.platform === 'win32' && typeof app.setAppUserModelId === 'function') app.setAppUserModelId(resolveAppUserModelId())
if (process.env.HARNESS_USER_DATA) app.setPath('userData',path.resolve(process.env.HARNESS_USER_DATA))
// Mac 源码启动时把会话、模型和密钥放进用户配置目录，更新源码时继续使用。
if (process.platform === 'darwin' && !app.isPackaged) {
  process.env.HARNESS_DATA ||= dataDir()
  process.env.HARNESS_MODELS ||= path.join(process.env.HARNESS_DATA, 'models.json')
  process.env.HARNESS_CREDS ||= path.join(process.env.HARNESS_DATA, 'credentials.env')
}
if (app.isPackaged && !app.requestSingleInstanceLock()) {
  app.quit()
  return
}

const ROOT = path.resolve(__dirname, '..')       // 仓库根（开发时 = 程序根）

// ★ 程序根 / 数据根（2026-10-26）。打包后：
//   程序在 app.asar 里（只读，而且 python 读不到 asar）⇒ 真正的磁盘目录是 app.asar.unpacked；
//   数据必须落到用户目录。开发时**两者都退回仓库根**，行为一个字不变。
//   这两件事只在 `paths.py` 里判断，这里只负责把环境变量递过去。
function appDir() {
  if (compiledCore) return path.dirname(compiledCore)
  if (!app.isPackaged) return ROOT
  return path.join(process.resourcesPath, 'app.asar.unpacked', 'backend')
}

// 返回当前启动方式所用的用户数据根，后端和桥接共用该位置。
function dataDir() {
  return path.join(app.getPath('userData'), 'data')
}

// 为 `bin/server.py` 准备运行时环境，已安装版本以自身配置隔离开发环境的模型与凭据。
function childEnv() {
  const env = { ...process.env, HARNESS_APP: appDir() }
  if (app.isPackaged) {
    env.HARNESS_DATA = dataDir()
    for (const key of ["PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "HARNESS_PYTHON", "HARNESS_SANDBOX_PYTHON_ROOT", "HARNESS_COMPILED_CORE",
      "MODOT_ATLAS_NODE", "MODOT_ATLAS_COMPILER"]) delete env[key]
    // Installed profiles own their credentials, including when the developer
    // account on the same machine has configured the CLI or an unpackaged build.
    for (const key of Object.keys(env)) {
      if (/^HARNESS_ATLAS_/i.test(key)
        || /^HARNESS_(?:(?:PLAN|REVIEW|VISION)_)?(?:BASE_URL|API_KEY|MODEL|REASONING|CTX|MAXTOK|FALLBACK_MODELS)$/i.test(key)
        || /^HARNESS_(?:MODELS|CREDS)$/i.test(key)) delete env[key]
    }
    env.HARNESS_MODELS = path.join(env.HARNESS_DATA, 'models.json')
    env.HARNESS_CREDS = path.join(env.HARNESS_DATA, 'credentials.env')
    env.PYTHONNOUSERSITE = "1"
    env.PYTHONUTF8 = "1"
    env.PYTHONIOENCODING = "utf-8"
    if (process.platform === 'darwin' || process.platform === 'linux') {
      // Finder does not inherit the build shell's PATH. Use the system Git
      // checked at build time and keep worker bytecode out of the signed app.
      env.HARNESS_GIT = '/usr/bin/git'
      env.PYTHONDONTWRITEBYTECODE = '1'
    } else {
      env.HARNESS_GIT = path.join(process.resourcesPath, "app.asar.unpacked", "git", "cmd", "git.exe")
    }
  }
  env.HARNESS_ATLAS_NODE = process.execPath
  env.HARNESS_ATLAS_NODE_MODE = 'electron'
  return env
}
function resolveDefaultPort() {
  try {
    const pkg = JSON.parse(fs.readFileSync(path.join(__dirname, 'package.json'), 'utf8'))
    if (Number.isInteger(pkg.defaultPort) && pkg.defaultPort > 0) return pkg.defaultPort
  } catch {}
  return 8788
}
const PORT = Number(process.env.HARNESS_PORT || resolveDefaultPort())
const compiledCore = !app.isPackaged && process.env.HARNESS_COMPILED_CORE
  ? path.resolve(process.env.HARNESS_COMPILED_CORE) : null

// Python 服务在当前数据根生成 api-token（loop/paths.py）。服务探测和主进程 HTTP
// 桥都从这里读令牌，窗口 URL 只带端口和启动错误。
function tokenFile() {
  return path.join(app.isPackaged ? dataDir() : (process.env.HARNESS_DATA || ROOT), 'api-token')
}

function readToken() {
  try {
    return fs.readFileSync(tokenFile(), 'utf8').trim()
  } catch (e) {
    // 读不到不是致命错：页面会拿到 401 并自己说清楚。
    // 但主进程日志要留一行 —— 否则"界面什么都读不出来"只能靠人猜。
    log('读不到接口钥匙：', tokenFile(), String(e && e.message))
    return ''
  }
}
const { findPython } = require(path.join(__dirname, 'find-python.cjs'))

let pyProc = null        // 仅记录本窗口所在应用启动的进程控制器；复用外部服务时仍为空。
let pyExit = null        // 控制器的退出码或信号；有控制器时，null 表示尚未收到退出事件。
let pyStderrLines = []   // 记录最近 stderr 尾行，用于后端异常退出时的启动诊断。
let win = null
let quitting = false
let pyInfo = null
let bootError = ''      // 空 = 正常；否则是**给用户看的一句话**（会显示在页面上）
let lastRendererCrashAt = 0

function pushPyStderr(raw) {
  for (const line of String(raw || '').split(/\r?\n/)) {
    const trimmed = line.trim()
    if (!trimmed) continue
    pyStderrLines.push(trimmed)
    if (pyStderrLines.length > 24) pyStderrLines.shift()
  }
}

function pyStderrTail(maxLines = 4, maxChars = 360) {
  const joined = pyStderrLines.slice(-maxLines).join(' | ').trim()
  return joined.length > maxChars ? joined.slice(-maxChars) : joined
}

// pid 由 native-language-client.cjs 启动工作间语言服务后传入。Windows 经控制器纳入 Job 进程树，
// POSIX 在主进程映射中登记并在子进程退出/关闭时及时移除；退出清理时仅对仍存活且属于本进程的子进程回收，
// 避免误杀已被 OS 复用的 PID 或非进程组首进程。
const posixOwnedChildren = new Map()
function isPosixDirectChild(pid) {
  if (process.platform === 'win32' || !Number.isInteger(pid) || pid <= 0) return false
  try {
    const out = execFileSync('/bin/ps', ['-o', 'ppid=', '-p', String(pid)], {
      encoding: 'utf8',
      timeout: 800,
    })
    return Number(String(out || '').trim()) === process.pid
  } catch {
    return false
  }
}
function reapPosixOwnedChildren() {
  if (process.platform === 'win32') return
  for (const [pid, entry] of posixOwnedChildren) {
    const child = entry && entry.child
    if (child) {
      if (child.exitCode !== null || child.signalCode !== null) continue
      if (entry.isGroupLeader) {
        try { process.kill(-pid, 'SIGKILL') } catch {}
      }
      try { child.kill('SIGKILL') } catch {}
    } else if (isPosixDirectChild(pid)) {
      if (entry && entry.isGroupLeader) {
        try { process.kill(-pid, 'SIGKILL') } catch {}
      }
      try { process.kill(pid, 'SIGKILL') } catch {}
    }
  }
  posixOwnedChildren.clear()
}
function attachOwnedChild(pid, child = null) {
  if (!Number.isInteger(pid) || pid <= 0) return false
  if (process.platform !== 'win32') {
    if (child && (child.exitCode !== null || child.signalCode !== null)) return false
    const entry = {
      child: child || null,
      isGroupLeader: Boolean(child && child._modotDetachedGroup),
    }
    posixOwnedChildren.set(pid, entry)
    if (child && typeof child.once === 'function') {
      const remove = () => {
        if (posixOwnedChildren.get(pid) === entry) posixOwnedChildren.delete(pid)
      }
      child.once('exit', remove)
      child.once('close', remove)
    }
    return true
  }
  if (!pyProc || pyExit !== null || !pyProc.stdin || pyProc.stdin.destroyed || !pyProc.stdin.writable) return false
  try {
    pyProc.stdin.write(`attach ${pid}\n`)
    return true
  } catch {
    return false
  }
}
// Desktop reports window visibility. The backend decides whether its current work allows EcoQoS.
let efficiencyRevision = 0
function reportBackendBackground(background) {
  if (process.platform !== 'win32' || !pyProc || pyExit !== null) return
  const data = JSON.stringify({background, revision: ++efficiencyRevision})
  const req = http.request({
    host: '127.0.0.1', port: PORT, path: '/api/v2/desktop/efficiency',
    method: 'POST', timeout: 1000,
    headers: { 'X-Harness-Token': readToken(), 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) },
  }, res => res.resume())
  req.on('error', () => {})
  req.on('timeout', () => req.destroy())
  req.end(data)
}

let ecoEnterTimer = null
function clearEfficiencyTimer() {
  if (ecoEnterTimer) { clearTimeout(ecoEnterTimer); ecoEnterTimer = null }
}
function shouldManageEfficiency(targetWin) {
  if (!targetWin || targetWin.isDestroyed()) return false
  if (process.env.HARNESS_TEST_ROOT || process.env.HARNESS_START_HIDDEN === '1') return false
  if (targetWin.webContents?.isOffscreen?.()) return false
  return true
}
function wakeFromEfficiency() {
  clearEfficiencyTimer()
  if (!shouldManageEfficiency(win)) return
  try { win.webContents.setBackgroundThrottling(false) } catch {}
  reportBackendBackground(false)
}
function scheduleBackgroundEfficiency() {
  if (!shouldManageEfficiency(win) || quitting) return
  clearEfficiencyTimer()
  ecoEnterTimer = setTimeout(() => {
    ecoEnterTimer = null
    if (!shouldManageEfficiency(win) || quitting || (win.isVisible() && !win.isMinimized())) return
    try { win.webContents.setBackgroundThrottling(true) } catch {}
    reportBackendBackground(true)
  }, 2000)
}

const lifecycle = require('./lifecycle-v2.cjs')({
  getWindow: () => win,
  isQuitting: () => quitting,
  quit: () => app.quit(),
  onBackgroundChange: inBackground => {
    if (inBackground) scheduleBackgroundEfficiency()
    else wakeFromEfficiency()
  },
})
const { createUpdater } = require('./app-updater.cjs')
const appUpdater = createUpdater({
  desktopDir: __dirname,
  userDataDir: app.getPath('userData'),
  openPath: filePath => shell.openPath(filePath),
  showItemInFolder: filePath => shell.showItemInFolder(filePath),
  openExternal: url => shell.openExternal(url),
  onStateChange: state => {
    if (win && !win.isDestroyed()) {
      try { win.webContents.send('workbench:app-update-state', state) } catch {}
    }
  },
})
const bridge = require('./bridge-v2.cjs')({getWindow:()=>win,port:PORT,readToken,root:ROOT,
  packageRoot:app.isPackaged ? appDir() : ROOT, dataRoot:path.dirname(tokenFile()),reconnectBackend,isQuitting:()=>quitting,
  attachOwnedChild,
  closeBehavior:lifecycle.closeBehavior,displayLanguage:lifecycle.displayLanguage,interfaceZoom:lifecycle.interfaceZoom,chromeTheme:lifecycle.chromeTheme,
  appUpdate: command => appUpdater.handleCommand(command)})
if (app.isPackaged) app.on('second-instance', lifecycle.show)
if (process.platform === 'darwin') app.on('activate', lifecycle.show)

// ★ 这个应用只访问 127.0.0.1，不该走系统代理。
//   实测环境里有 http_proxy，连本地端口都被转发（curl 直连 8788 返回 502 Bad Gateway），
//   而 Electron 用的是同一套系统代理设置 —— 不关掉的话，页面里所有请求都会
//   `Failed to fetch`，看起来就是「输入发不出去」。
app.commandLine.appendSwitch('no-proxy-server')

function log(...a) { console.log('[harness]', ...a) }

function startPython() {
  // ★★ 不要每次都传 `--policy`（2026-10-29 用户：「权限每次点开都要重新设置 trust」）。
  //   原来这里写死 `process.env.HARNESS_POLICY || 'workspace'`，于是每次启动都带
  //   `--policy workspace` —— 而服务端是"给了参数就**不看保存的**"
  //   （`POLICY = a.policy or _load_policy()`）。
  //   结果：界面上改成 trusted、存进 policy.json，下次启动又被这个参数打回 workspace。
  //   ⇒ 保存机制是好的，是**启动器把它覆盖了**。
  //   现在：只在显式设了 HARNESS_POLICY 时才传（那是"这次就要这一档"的意思），
  //   否则让服务端读保存的档位。
  const entry = compiledCore ? ['owned-process'] : ['bin/owned-process.py']
  const pythonArgs = compiledCore ? [] : [...pyInfo.args]
  if (!compiledCore) {
    if (!pythonArgs.includes('-I')) pythonArgs.push('-I')
    if (!pythonArgs.includes('-B')) pythonArgs.push('-B')
  }
  const args = [...entry, '--server', '--port', String(PORT)]
  if (Number.isInteger(process.pid) && process.pid > 0) args.push('--owner-pid', String(process.pid))
  pyExit = null
  pyStderrLines = []
  if (process.env.HARNESS_POLICY) args.push('--policy', process.env.HARNESS_POLICY)
  // pyInfo.args 不能漏：Windows 的 `py` 要靠 `-3` 才知道用哪个版本
  pyProc = spawn(compiledCore || pyInfo.cmd, compiledCore ? args : [...pythonArgs, ...args],
                 { cwd: appDir(), windowsHide: true, env: childEnv() })
  pyProc.on('error', error => {
    pyExit = 1
    pushPyStderr(error.message)
    log('无法启动本地后端：', error.message)
  })
  pyProc.stdout.on('data', d => log(String(d).trim()))
  pyProc.stderr.on('data', d => {
    const text = String(d).trim()
    if (text) {
      pushPyStderr(text)
      log('[err]', text)
    }
  })
  pyProc.on('exit', (code, signal) => {
    // A signal-terminated process also has a null exit code; null alone is
    // reserved for a controller that has not exited yet.
    pyExit = code === null ? (signal || 'terminated') : code
    log('python 退出，code =', code, signal ? `signal = ${signal}` : '')
    // 通过安全 IPC 事件通知渲染进程，避免注入不存在的 window.__serverDown。
    if (!quitting && win && !win.isDestroyed()) {
      try {
        win.webContents.send('workbench:server-down', {
          code,
          signal: signal || null,
          exit: pyExit,
          port: PORT,
          stderrTail: pyStderrTail(),
        })
      } catch {}
    }
  })
}

let reconnecting = null
// 合并并发重连。只有由当前应用启动且已退出的后端才允许重启，外部服务仍由其原启动入口恢复。
function reconnectBackend() {
  if (reconnecting) return reconnecting
  reconnecting = new Promise((resolve, reject) => {
    probeExisting(ok => {
      if (ok) return resolve({connected:true,restarted:false})
      if (!pyProc) return reject(Error('外部服务不可用，请在其原启动入口恢复；本窗口不会接管或重放任务。'))
      if (pyExit === null) return reject(Error('自有服务控制器仍运行，请先核对其状态；未重复启动。'))
      startPython()
      waitReady(ready => {
        if (ready) return resolve({connected:true,restarted:true})
        if (pyExit === 2) return reject(Error(`端口 ${PORT} 已被占用，无法重启本地服务。`))
        const tail = pyStderrTail()
        reject(Error('服务恢复失败，历史与未知操作保留，未重放。' + (tail ? `（${tail}）` : '')))
      })
    })
  }).finally(() => { reconnecting = null })
  return reconnecting
}
// 窗口启动和重连共用同一个探测。tries 是首次检查后还可重试的次数，每次间隔 250 ms。
// 若自有后端控制器已提前退出，立刻中止等待，不再白等 20s。
function waitReady(done, tries = 80) {
  if (pyProc && pyExit !== null) return done(false)
  probeExisting(ok => {
    if (ok) return done(true)
    if (pyProc && pyExit !== null) return done(false)
    if (tries <= 0) return done(false)
    setTimeout(() => waitReady(done, tries - 1), 250)
  })
}

function sameLocalPath(left, right) {
  const a = path.resolve(left)
  const b = path.resolve(right)
  return process.platform === 'win32' ? a.toLowerCase() === b.toLowerCase() : a === b
}

// 先用真实数据根的令牌探测端口。HTTP 200 之外还要求 API 协议、客户端契约和数据根相符；
// 使用编译后端时再核对程序根。done 只回报一次，便于启动与重连共用。
function probeExisting(done) {
  let settled = false
  const finish = value => { if (!settled) { settled = true; done(value) } }
  const req = http.get({ host: '127.0.0.1', port: PORT, path: '/api/health?full=1',
    headers: { 'X-Harness-Token': readToken() }, timeout: 1200 }, res => {
    let raw = ''
    res.on('data', d => { raw += d; if (raw.length > 65536) { req.destroy(); finish(false) } })
    res.on('end', () => {
      try {
        const b = JSON.parse(raw)
        const expected = app.isPackaged ? dataDir() : (process.env.HARNESS_DATA || ROOT)
        finish(res.statusCode === 200 && b.protocol === 1 && b.agentFirstClient === 2 && !!b.instance &&
          sameLocalPath(b.paths.data, expected) &&
          (!compiledCore || sameLocalPath(b.paths.app, appDir())))
      } catch { finish(false) }
    })
  })
  req.on('error', () => finish(false))
  req.on('timeout', () => { req.destroy(); finish(false) })
}

function ensureMacRegularDock() {
  if (process.platform !== 'darwin') return
  if (process.env.HARNESS_START_HIDDEN === '1' || process.env.HARNESS_TEST_ROOT) return
  try {
    if (typeof app.setActivationPolicy === 'function') app.setActivationPolicy('regular')
  } catch {}
  try {
    if (app.dock && typeof app.dock.show === 'function') void Promise.resolve(app.dock.show()).catch(() => {})
  } catch {}
}

function resolveProductName() {
  try {
    const pkg = JSON.parse(fs.readFileSync(path.join(__dirname, 'package.json'), 'utf8'))
    if (typeof pkg.productName === 'string' && pkg.productName.trim()) return pkg.productName.trim()
  } catch {}
  return (typeof app.getName === 'function' && app.getName()) || 'Modot'
}

// 创建加载新版渲染器与隔离预加载脚本的主窗口，关闭设置交给 `lifecycle-v2.cjs`。
function createWindow() {
  const zoomFactor = lifecycle.interfaceZoom().percent / 100
  const initialTheme = lifecycle.chromeTheme()
  const themeChrome = {
    light: { bg: '#fcfbfd', overlay: '#f6f5f9', symbol: '#1c1a22' },
    dark: { bg: '#141312', overlay: '#191817', symbol: '#f0eeea' },
    contrast: { bg: '#000000', overlay: '#0c0b0a', symbol: '#ffffff' },
  }[initialTheme] || { bg: '#fcfbfd', overlay: '#f6f5f9', symbol: '#1c1a22' }
  win = new BrowserWindow({
    width: 1260, height: 830,
    minWidth: 700, minHeight: 620,
    backgroundColor: themeChrome.bg,
    title: resolveProductName(),
    icon: path.join(__dirname, 'icons', 'modot.png'),
    // ★ 边框内化（2026-10-28 用户：「Windows 自带的边框太丑了，能像 Codex 那样内化吗」）。
    //   系统标题栏和菜单栏整个去掉，最小化/最大化/关闭变成**页面右上角的小图标**，
    //   颜色跟我们的界面走 —— 那条紫色系统栏和 File/Edit 菜单都没有了。
    // ★ 为什么不用 frame:false + 自绘按钮：那要开一条 IPC 让页面调窗口动作，
    //   而我们刻意保持 sandbox:true、页面里没有 Node —— 不为三个按钮开那个口。
    titleBarStyle: process.platform === 'darwin' ? 'default' : 'hidden',
    titleBarOverlay: process.platform === 'darwin' ? false
      : { color: themeChrome.overlay, symbolColor: themeChrome.symbol, height: Math.floor(34 * zoomFactor) },
    autoHideMenuBar: true,
    show: false,
    webPreferences: {
      preload:path.join(__dirname,'preload-v2.cjs'),
      zoomFactor,
      // 界面不需要 Node —— 它只发 HTTP。关掉这两个，等于把"页面能碰系统"
      // 这条攻击面直接去掉。
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      // ★ 关掉**后台节流**（2026-10-29 用户：窗口切走后一片空白）。
      //   Electron 默认 `backgroundThrottling: true`：窗口不可见时，
      //   页面里的定时器会被**压慢甚至暂停**。
      //   我们的流式渲染靠 `setTimeout` 合并帧，一被节流，
      //   数据到了但那一帧没画上去 —— 界面上就是一排空块。
      //   这不是"让它在后台猛跑"，是让"你切回来看的时候，内容是全的"。
      backgroundThrottling: false,
    },
  })
  if (process.platform === 'win32' && Number(os.release().split('.')[2] || 0) >= 22000 &&
      initialTheme !== 'contrast' && typeof win.setBackgroundMaterial === 'function' && !win.webContents.isOffscreen()) {
    try { win.setBackgroundMaterial('mica') } catch {}
  }
  if (lifecycle) lifecycle.attach(win)
  win.on('minimize', scheduleBackgroundEfficiency)
  win.on('hide', scheduleBackgroundEfficiency)
  win.on('restore', wakeFromEfficiency)
  win.on('show', wakeFromEfficiency)
  win.on('focus', wakeFromEfficiency)
  if (process.platform === 'darwin') {
    // macOS 需要应用菜单承接 Cmd+C/V/X/Z/Q；将 Cmd+A 路由到 scopedSelectAll，避免整页误选。
    const english = lifecycle.displayLanguage().locale === 'en'
    Menu.setApplicationMenu(Menu.buildFromTemplate([
      {
        label: app.getName() || 'Modot',
        submenu: [
          { role: 'about' },
          { type: 'separator' },
          { role: 'services' },
          { type: 'separator' },
          { role: 'hide' },
          { role: 'hideOthers' },
          { role: 'unhide' },
          { type: 'separator' },
          { role: 'quit' },
        ],
      },
      {
        label: english ? 'Edit' : '编辑',
        submenu: [
          { role: 'undo' },
          { role: 'redo' },
          { type: 'separator' },
          { role: 'cut' },
          { role: 'copy' },
          { role: 'paste' },
          { role: 'pasteAndMatchStyle' },
          { role: 'delete' },
          {
            label: english ? 'Select All' : '全选',
            accelerator: 'CmdOrCtrl+A',
            click: () => {
              if (win && !win.isDestroyed()) win.webContents.send('workbench:select-all', 'application-menu')
            },
          },
        ],
      },
      {
        label: english ? 'Window' : '窗口',
        submenu: [
          { role: 'minimize' },
          { role: 'zoom' },
          { type: 'separator' },
          { role: 'close' },
        ],
      },
    ]))
  } else {
    // 菜单栏**彻底去掉**（不是 Alt 还能叫出来的那种隐藏）：
    //   它是系统外观的一部分，留着就等于边框只内化了一半。
    Menu.setApplicationMenu(null)
  }
  // 由 Electron 执行系统编辑命令，输入栏、正文和工作间沿用原生选区。
  win.webContents.on('context-menu', (_event, { isEditable, mediaType, editFlags, frame, menuSourceType }) => {
    if (!isEditable && (mediaType !== 'none' || !(editFlags.canCopy || editFlags.canSelectAll))) return
    const english = lifecycle.displayLanguage().locale === 'en'
    const item = (role, zh, en, enabled) => ({ role, label: english ? en : zh, enabled })
    const copy = item('copy', '复制', 'Copy', editFlags.canCopy)
    const selectAll = isEditable
      ? item('selectAll', '全选', 'Select All', editFlags.canSelectAll)
      : {
          label: english ? 'Select All' : '全选',
          enabled: editFlags.canSelectAll,
          click: () => {
            if (!win.isDestroyed()) win.webContents.send('workbench:select-all', 'context-menu')
          },
        }
    const actions = isEditable ? [
      item('undo', '撤销', 'Undo', editFlags.canUndo),
      item('redo', '重做', 'Redo', editFlags.canRedo),
      { type: 'separator' },
      item('cut', '剪切', 'Cut', editFlags.canCut),
      copy,
      item('paste', '粘贴', 'Paste', editFlags.canPaste),
      { type: 'separator' },
      selectAll,
    ] : [copy, selectAll]
    Menu.buildFromTemplate(actions).popup({ window: win, frame: frame ?? undefined, sourceType: menuSourceType })
  })
  win.once('ready-to-show', () => {
    if (process.env.HARNESS_START_HIDDEN !== '1') {
      ensureMacRegularDock()
      win.show()
    }
  })
  // ★ 启动期的问题要带进页面。只打在主进程日志里，用户看不到 ——
  //   而"输入发不出去"当时的真相就是：服务没起，页面上一个字都不说。
  const query = { port: String(PORT) }
  if (bootError) query.bootError = bootError
  // ★★ 启动时**清掉页面缓存**（2026-10-30 用户：「前端没有更新」「空白块依旧有」）。
  //   Electron 会把 renderer 的 JS/CSS 缓存下来 —— 于是改了代码、重启应用，
  //   界面跑的还是**上一次那份**。我连着修了几轮，用户那边一次都没生效。
  //   这类"改了没用"的排查成本极高（会误以为是自己改错了），必须从根上断掉。
  // ★ `clearCache()` 是**异步**的：不等它清完就 loadFile，
  //   页面还是会从**还没清掉的缓存**里读 —— 那这行就等于没写。
  Promise.resolve(win.webContents.session.clearCache())
    .catch(e => log('清缓存失败（继续加载）', e))
    .then(() => win.loadFile(path.join(__dirname, 'renderer-v2/dist', 'index.html'), { query }))

  // 渲染进程的报错也转到主进程日志里，否则前端出错只能靠人开 DevTools 才看得见
  win.webContents.on('console-message', (_e, level, message, line, source) => {
    if (level >= 2) log('[page]', message, `(${source}:${line})`)
  })
  win.webContents.on('render-process-gone', (_event, details) => {
    log('[page] render-process-gone:', details?.reason || 'unknown', 'exitCode =', details?.exitCode)
    if (quitting || !win || win.isDestroyed()) return
    if (details?.reason === 'clean-exit') return
    const now = Date.now()
    if (now - lastRendererCrashAt < 10_000) {
      log('[page] renderer crashed repeatedly within 10s; skipping auto-reload')
      return
    }
    lastRendererCrashAt = now
    const reloadQuery = { port: String(PORT) }
    if (bootError) reloadQuery.bootError = bootError
    win.loadFile(path.join(__dirname, 'renderer-v2/dist', 'index.html'), { query: reloadQuery })
      .catch(err => log('[page] reload after crash failed:', String(err && err.message || err)))
  })

  // 外链走系统浏览器，不在应用里开新窗口 —— 否则用户会看到一个没有地址栏的
  // 窗口，不知道自己被带到哪去了。
  win.webContents.setWindowOpenHandler(({ url }) => {
    try { if (['https:','http:','mailto:'].includes(new URL(url).protocol)) shell.openExternal(url) } catch {}
    return { action: 'deny' }
  })
  win.webContents.on('will-navigate',(event,url)=>{
    try {
      const u = new URL(url)
      const target = require("url").fileURLToPath(u)
      const allowed = [path.join(__dirname,"renderer-v2","dist","index.html")]
      if(u.protocol!=="file:" || u.host || !allowed.some(p => sameLocalPath(p, target))) event.preventDefault()
    } catch {event.preventDefault()}
  })
}

function isLocalModotRendererUrl(rawUrl) {
  if (typeof rawUrl !== 'string' || !rawUrl) return false
  try {
    const u = new URL(rawUrl)
    if (u.protocol !== 'file:' || u.host) return false
    const target = require('url').fileURLToPath(u)
    const expected = path.join(__dirname, 'renderer-v2', 'dist', 'index.html')
    return process.platform === 'win32'
      ? path.resolve(target).toLowerCase() === path.resolve(expected).toLowerCase()
      : path.resolve(target) === path.resolve(expected)
  } catch {
    return false
  }
}

function isAudioMediaPermission(permission, details) {
  if (permission === 'audioCapture') return true
  if (permission !== 'media') return false
  if (Array.isArray(details?.mediaTypes)) {
    return details.mediaTypes.length > 0 && details.mediaTypes.every(t => t === 'audio')
  }
  if (typeof details?.mediaType === 'string' && details.mediaType) {
    return details.mediaType === 'audio'
  }
  return false
}

function isAllowedLocalUiPermission(permission) {
  return permission === 'clipboard-sanitized-write'
    || permission === 'clipboard-read'
    || permission === 'fullscreen'
}

function installMediaPermissionHandlers() {
  const defaultSession = session?.defaultSession
  if (!defaultSession) return
  defaultSession.setPermissionCheckHandler((webContents, permission, _requestingOrigin, details) => {
    if (!win || win.isDestroyed() || webContents !== win.webContents) return false
    if (details?.isMainFrame === false) return false
    if (_requestingOrigin && _requestingOrigin !== 'file://' && !isLocalModotRendererUrl(_requestingOrigin)) return false
    const reqUrl = details?.requestingUrl || (typeof webContents?.getURL === 'function' ? webContents.getURL() : '')
    if (!isLocalModotRendererUrl(reqUrl)) return false
    if (isAllowedLocalUiPermission(permission)) return true
    if (!isAudioMediaPermission(permission, details)) return false
    if (process.platform === 'darwin' && typeof systemPreferences?.getMediaAccessStatus === 'function') {
      try {
        const status = systemPreferences.getMediaAccessStatus('microphone')
        if (status === 'denied' || status === 'restricted') return false
      } catch {
        return false
      }
    }
    return true
  })
  defaultSession.setPermissionRequestHandler((webContents, permission, callback, details) => {
    if (!win || win.isDestroyed() || webContents !== win.webContents) {
      callback(false)
      return
    }
    if (details?.isMainFrame === false) {
      callback(false)
      return
    }
    const reqUrl = details?.requestingUrl || (typeof webContents?.getURL === 'function' ? webContents.getURL() : '')
    if (!isLocalModotRendererUrl(reqUrl)) {
      callback(false)
      return
    }
    if (isAllowedLocalUiPermission(permission)) {
      callback(true)
      return
    }
    if (!isAudioMediaPermission(permission, details)) {
      callback(false)
      return
    }
    if (process.platform === 'darwin' && typeof systemPreferences?.askForMediaAccess === 'function') {
      Promise.resolve(systemPreferences.askForMediaAccess('microphone'))
        .then(granted => callback(Boolean(granted)))
        .catch(() => callback(false))
      return
    }
    callback(true)
  })
}

app.whenReady().then(() => {
  ensureMacRegularDock()
  installMediaPermissionHandlers()
  appUpdater.scheduleStartupCheck()
  if (compiledCore && (!process.env.HARNESS_DATA || !process.env.HARNESS_USER_DATA)) {
    bootError = '编译后端测试需要单独指定数据目录与 Electron 配置目录。'
    createWindow()
    return
  }
  probeExisting(already => {
    if (already) {
      // 开发时热重载、双击第二个图标都会撞到这里。健康服务应当复用，
      // 而不是再 spawn 一个让它以 code 2 退出，再把错误显示给使用者。
      log('复用已在运行的 harness 服务，端口', PORT)
      createWindow()
      return
    }
    if (compiledCore && !fs.existsSync(compiledCore)) {
      bootError = '找不到指定的编译后端。'
      createWindow()
      return
    }
    if (!compiledCore) pyInfo = findPython({packaged: app.isPackaged})
    if (!compiledCore && !pyInfo) {
      // ★ 这是最常见的启动失败：机器上没有 3.10+ 的 Python。
      //   （实测：系统 PATH 里 python 是应用商店的空壳、py -3 只有 3.7。）
      //   说清"缺什么、怎么办"，别让人对着空界面猜。
      bootError = app.isPackaged ? '内嵌 Python 缺失或不可运行，请核对发行包完整性。' : '找不到能用的 Python（需要 3.10 或更高）。'
        + (process.platform === 'win32' ? ' 这台机器上的 python 是应用商店的执行别名，py -3 只有 3.7。' : ' 请检查 python3 或 HARNESS_PYTHON。')
        + ' 办法：在 desktop/python-path.txt 里写一行真实解释器的绝对路径。'
      log('没有可用的 Python')
      createWindow()
      return
    }
    log(compiledCore ? '编译后端：' : 'Python：', compiledCore || pyInfo.exe)
    startPython()
    waitReady(ok => {
      if (pyExit === 2) {
        bootError = '端口 ' + PORT + ' 上已有 Modot 服务运行。'
          + '关掉那个窗口再开，或者设环境变量 HARNESS_PORT 换个端口。'
      } else if (pyExit !== null && pyExit !== 0) {
        const tail = pyStderrTail()
        bootError = '本地后端启动失败并已退出（退出码 ' + String(pyExit) + '）。'
          + (tail ? '最近错误：' + tail : '请查看主进程日志排查原因。')
      } else if (!ok) {
        const tail = pyStderrTail()
        bootError = '本地服务未能在限定时间内就绪。'
          + (tail ? '最近输出：' + tail : '看窗口里「执行流」下方的输出，或主进程日志。')
      }
      createWindow()
    })
  })
})

app.on('window-all-closed', () => {
  app.quit()
})

let cleanupDone = false
app.on('before-quit', event => {
  if (cleanupDone) return
  event.preventDefault()
  if (quitting) return
  // 第一次 quit 先结算语言服务和自有后端的回执。复用的外部服务由原启动入口管理。
  quitting = true
  clearEfficiencyTimer()
  Promise.allSettled([
    bridge.closeLanguages(),
    pyProc && pyExit === null ? bridge.request({path:'/api/v2/lifecycle',method:'POST',body:{confirm:true}}) : null,
  ]).then(results => {
    for (const result of results) if (result.status === 'rejected') log('清理后端会话：', String(result.reason))
    const backendStop = results[1]
    if (backendStop.status === 'fulfilled' && backendStop.value) {
      const { status, body } = backendStop.value
      if (status !== 200 || body?.ok !== true) {
        log('退出前回执待核对：', body?.notice || body?.error || status, {
          pendingChecks: body?.pendingCheckReceipts,
          pendingProcesses: body?.pendingProcessReceipts,
          checkReceiptReadError: body?.checkReceiptReadError,
        })
      }
    }
  })
    .finally(async () => {
      if (pyProc && pyExit === null) {
        const owned = pyProc
        // 生命周期接口处理任务收尾，控制管道里的 stop 才通知控制器退出。
        try { owned.stdin.end('stop\n') } catch {}
        await new Promise(resolve => {
          if (owned.exitCode !== null) return resolve()
          const timeout = setTimeout(() => { try { owned.kill() } catch {}; resolve() }, 8000)
          owned.once('exit', () => { clearTimeout(timeout); resolve() })
        })
      }
      reapPosixOwnedChildren()
      lifecycle?.dispose()
      appUpdater?.dispose()
      cleanupDone = true
      // 第二次 quit 放行 Electron 的原始退出流程。
      app.quit()
    })
})
