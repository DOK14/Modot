// 主进程桥接本地页面与后端：检查 IPC 来源、限制代理路由，并承接需原生对话框的操作。
// 资源授权和版本判断仍由后端提供，代理请求时由主进程附加鉴权令牌。
// 主要引用方包括 `main.js`。

const { ipcMain, dialog, shell, app, systemPreferences } = require("electron");
const os = require("node:os");
const path = require("node:path");
const { fileURLToPath } = require("node:url");
const fs = require("node:fs");
const http = require("node:http");

function sameLocalPath(a, b) {
  const left = path.resolve(a);
  const right = path.resolve(b);
  return process.platform === "win32"
    ? left.toLowerCase() === right.toLowerCase()
    : left === right;
}

// route 来自渲染器的 API 调用或本模块的原生功能，可能含查询串。返回只用于分类的路径，
// 真正转发时继续用原 route，保留查询参数以及名称里的编码。
function apiPathname(route, method) {
  if (typeof route !== "string" || /[#\x00-\x20\x7f]/.test(route))
    throw Error("API route not exposed");

  const queryStart = route.indexOf("?");
  const pathname = queryStart === -1 ? route : route.slice(0, queryStart);
  const query = queryStart === -1 ? "" : route.slice(queryStart);

  // 解码仅用于检查路径段，转发时保留后端约定的原始编码。
  let segments;
  try {
    segments = pathname.split("/").map(segment => decodeURIComponent(segment));
  } catch {
    throw Error("API route not exposed");
  }
  // 技能和 MCP 探测的名称段用于按名称查询，可带编码后的分隔符。
  const nameLookup = method === "GET" &&
    /^\/api\/v2\/(?:skills\/[^/]+|external-tools\/[^/]+\/probe)\/*$/.test(pathname);
  if (/[;\\]/.test(pathname) || segments.some((segment, index) =>
    segment === "." || segment === ".." || /[\x00-\x1f\x7f]/.test(segment) ||
    ((index !== 4 || !nameLookup) && /[/\\]/.test(segment))
  )) throw Error("API route not exposed");

  const exposed =
    /^\/api\/(?:v2|sessions|jobs|operations)\//.test(pathname) ||
    /^\/api\/(?:jobs|models|grants)$/.test(pathname) ||
    (pathname === "/api/sessions" && query !== "") ||
    (/^\/api\/(?:policy|state)$/.test(pathname) && query === "") ||
    (pathname === "/api/health" && query === "?full=1");
  if (!exposed) throw Error("API route not exposed");
  return pathname;
}

// `main.js` 传入当前 Electron 窗口、后端地址和凭据读取器。
// 本模块集中校验 IPC 发起方，再把请求交给服务或对应原生能力。
module.exports = function install({
  getWindow,
  port,
  readToken,
  root,
  packageRoot = root,
  dataRoot = root,
  reconnectBackend,
  isQuitting = () => false,
  attachOwnedChild,
  closeBehavior,
  displayLanguage,
  interfaceZoom,
  chromeTheme: chromeThemeStore,
  appUpdate,
}) {
  // 只接受主窗口主 frame 的精确本地入口，防止预览、iframe 或其他窗口借用宿主能力。
  function origin(event) {
    const win = getWindow();
    if (
      !win ||
      event.sender !== win.webContents ||
      event.senderFrame !== event.sender.mainFrame
    )
      throw Error("Invalid sender");
    const url = new URL(event.senderFrame.url);
    if (url.protocol !== "file:" || url.host) throw Error("Invalid renderer origin");
    let rendererFile;
    try {
      rendererFile = fileURLToPath(url);
    } catch {
      throw Error("Invalid renderer origin");
    }
    if (!sameLocalPath(rendererFile, path.join(__dirname, "renderer-v2", "dist", "index.html")))
      throw Error("Invalid renderer origin");
  }
  let driverInstall;
  ipcMain.handle("workbench:install-dokan", async event => {
    origin(event);
    if (!app.isPackaged || process.platform !== "win32") return "unavailable";
    if (!driverInstall) {
      const runtime = path.join(process.resourcesPath, "app.asar.unpacked");
      const { execFile } = require("node:child_process");
      // The renderer cannot choose a command, a package, or an installation path.
      driverInstall = new Promise(resolve => {
        execFile(path.join(runtime, "python", "python.exe"),
          ["-I", "-B", path.join(runtime, "dokan", "dokan-component.py"), "install"],
          { windowsHide: true }, error => {
            const states = { 2: "cancelled", 3: "restart", 5: "busy", 6: "invalid", 7: "newer" };
            resolve(error ? (states[error.code] || "failed") : "ready");
          });
      }).finally(() => { driverInstall = undefined; });
    }
    return driverInstall;
  });
  ipcMain.handle('workbench:close-behavior',(event,value)=>{
    origin(event);
    return closeBehavior(value);
  });
  ipcMain.handle('workbench:display-language', (event, value) => {
    origin(event);
    return displayLanguage(value);
  });
  ipcMain.handle('workbench:app-update', (event, command) => {
    origin(event);
    if (typeof appUpdate !== 'function') throw Error('当前入口不支持检查更新');
    return appUpdate(command);
  });
  const chromeColors={light:['#f6f5f9','#1c1a22'],dark:['#191817','#f0eeea'],contrast:['#0c0b0a','#ffffff']};
  const windowBackgrounds={light:'#fcfbfd',dark:'#141312',contrast:'#000000'};
  const win11Mica=process.platform==='win32'&&Number(os.release().split('.')[2]||0)>=22000;
  let chromeTheme=chromeThemeStore?chromeThemeStore():'light';
  function updateChromeOverlay(factor) {
    const win=getWindow();
    if(!win||win.isDestroyed())return;
    // 窗口用界面传来的颜色，prefers-color-scheme 继续反映系统主题。
    try{win.setBackgroundColor(windowBackgrounds[chromeTheme]);}catch{}
    if(win11Mica&&typeof win.setBackgroundMaterial==='function'&&!win.webContents.isOffscreen()){
      try{win.setBackgroundMaterial(chromeTheme==='contrast'?'none':'mica');}catch{}
    }
    if(process.platform==='darwin')return;
    const [color,symbolColor]=chromeColors[chromeTheme];
    win.setTitleBarOverlay({color,symbolColor,height:Math.floor(34*factor)});
  }
  ipcMain.handle('workbench:chrome-theme',(event,theme)=>{
    origin(event);
    if(typeof theme!=='string'||!Object.hasOwn(chromeColors,theme))throw Error('Invalid chrome theme');
    chromeTheme=theme;
    if(chromeThemeStore){try{chromeThemeStore(theme);}catch{}}
    updateChromeOverlay(event.sender.getZoomFactor());
    return {theme};
  });
  ipcMain.handle('workbench:interface-zoom',(event,value)=>{
    origin(event);
    const settings=interfaceZoom(value);
    if(value!==undefined){
      const factor=settings.percent/100;
      event.sender.setZoomFactor(factor);
      updateChromeOverlay(factor);
    }
    return settings;
  });
  ipcMain.handle('workbench:edit',(event,command)=>{
    origin(event);
    if (!['undo','redo','cut','copy','paste','selectAll'].includes(command)) throw Error('Invalid edit command');
    event.sender[command]();
  });
  // 渲染器的 client.ts 提供 path、method 和 JSON body。path 在这里解构为 route。
  // 发起方的 requestId 通过 X-Request-ID 送到后端，重试可以核对同一次操作。
  // 返回 {status, body} 给调用方判读。
  // 主进程自身也调用这个函数来完成保存文件、预览和退出等原生动作。
  async function request({ path: route, method = "GET", body, requestId }) {
    const pathname = apiPathname(route, method);
    if (!["GET", "POST"].includes(method)) throw Error("Invalid method");
    const shutdownReply = () => ({status:503,body:{ok:false,code:'shutting_down',error:'应用正在退出'}});
    // 退出阶段仅生命周期入口继续请求，其余调用统一返回正在退出的状态。
    if(isQuitting()&&route!=='/api/v2/lifecycle')return shutdownReply();
    // 停止、断开和生命周期操作豁免下面的写入兼容性预检，版本不兼容时仍可尝试收尾。
    const safeStop =
      /^\/api\/v2\/conversations\/threads\/[A-Za-z0-9._-]{1,100}\/previews\/[0-9a-f]{32}\/stop$/.test(
        route,
      ) ||
      route === "/api/v2/lifecycle" ||
      /^\/api\/(?:sessions\/[A-Za-z0-9._-]{1,100}|jobs\/[A-Za-z0-9._-]{1,100}|v2\/processes\/[0-9a-f]{32}|v2\/conversations\/threads\/[A-Za-z0-9._-]{1,100}|v2\/workspaces\/[^/]+\/threads\/[A-Za-z0-9._-]{1,100})\/stop$/.test(
        route,
      ) ||
      (/^\/api\/v2\/debug\/[0-9a-f]{32}$/.test(route) &&
        body?.command === "disconnect");
    // 普通写操作在发送前核对前后端及数据兼容性，防止旧界面向新数据格式写入。
    if (method === "POST" && !safeStop) {
      const health = await request({ path: "/api/health?full=1" });
      if (
        health.status !== 200 ||
        health.body.agentFirstClient !== 2 ||
        health.body.dataFormat?.compatible !== true
      )
        return {
          status: 409,
          body: {
            ok: false,
            code: "client_version",
            error:
              "前后端或数据版本不兼容，尚未发送写操作；请保留草稿并在原服务入口升级",
          },
        };
    }
    const data = method === "POST" ? JSON.stringify(body || {}) : "";
    // Skill archives carry up to 30 MiB raw base64; voice transcription carries up to 16 MiB raw base64.
    const skillImport = method === "POST" && route === "/api/v2/skills/install";
    const voiceTranscribe = method === "POST" && pathname === "/api/v2/voice/transcribe";
    const skillProbe = method === "GET" && /^\/api\/v2\/external-tools\/[^/]+\/probe$/.test(route);
    const atlasRead = method === "GET" && /^\/api\/v2\/conversations\/threads\/[^/]+\/atlas-preview$/.test(pathname);
    const cliEngineRoute =
      pathname === "/api/v2/cli-engines" ||
      pathname.startsWith("/api/v2/cli-engines/") ||
      pathname === "/api/v2/onboarding/status";
    const maxBodyBytes = skillImport
      ? 40 * 1024 * 1024 + 4096
      : voiceTranscribe
        ? 22 * 1024 * 1024 + 65536
        : 3 * 1024 * 1024;
    if (Buffer.byteLength(data) > maxBodyBytes) {
      if (skillImport) return {status:413, body:{ok:false, error:"技能压缩包超过 30 MiB"}};
      if (voiceTranscribe) return {status:413, body:{ok:false, code:"audio_too_large", errorCode:"audio_too_large", error:"录音体积超过 16 MiB 上限"}};
      throw Error("Request too large");
    }
    return new Promise((resolve, reject) => {
      // 退出引起的连接错误归为关闭状态，其余网络/解析错误保留给调用方处理。
      const failed = error => isQuitting() ? resolve(shutdownReply()) : reject(error);
      const req = http.request(
        {
          host: "127.0.0.1",
          port,
          path: route,
          method,
          timeout: method==='POST' && /\/project-work\/(drafts|rollbacks|outputs)\/[0-9a-f]{32}$/.test(route) ? 0
            : method==='POST' && body?.action==='install' && /^\/api\/v2\/plugins\/applications\/code-workroom\/languages\/(cpp|rust|python)$/.test(route)
            ? 15*60*1000 : skillImport || voiceTranscribe || skillProbe || atlasRead ? 60000 : (cliEngineRoute || /\/api\/v2\/plugins\/[^/]+\/(tools|connections\/[^/]+\/(oauth|github-account))$/.test(pathname)) ? 45000 : 20000,
          headers: {
            "X-Harness-Token": readToken(),
            "X-Harness-Client-Version": "2",
            "Content-Type": "application/json",
            ...(method === "POST" ? { "Content-Length": Buffer.byteLength(data) } : {}),
            ...(requestId ? { "X-Request-ID": requestId } : {}),
          },
        },
        (res) => {
          let data = "";
          // Decode the stream across chunks so a split UTF-8 character survives IPC.
          res.setEncoding("utf8");
          res.on("data", (b) => {
            data += b;
            if (data.length > 6 * 1024 * 1024)
              req.destroy(Error("Response too large"));
          });
          res.on("end", () => {
            try {
              resolve({ status: res.statusCode, body: JSON.parse(data) });
            } catch (e) {
              failed(Error("Invalid backend response"));
            }
          });
        },
      );
      req.on("error", failed);
      req.on("timeout", () => {
        if (atlasRead && !isQuitting()) {
          resolve({ status: 504, body: { ok: false, code: "request_timeout", error: "图谱读取超时，请重试。" } });
        }
        req.destroy(Error("Backend timed out"));
      });
      req.end(method === "POST" ? data : undefined);
    });
  }
  ipcMain.handle("workbench:reconnect", (event) => {
    origin(event);
    if (!reconnectBackend) throw Error("当前入口不支持服务恢复");
    return reconnectBackend();
  });
  ipcMain.handle("workbench:request", (event, data) => {
    origin(event);
    return request(data);
  });
  const languages = require('./workroom-language.cjs')(request, dataRoot, { attachOwnedChild });
  const createUnavailableMacDesktopHost = () => ({
    available: () => false,
    status: () => ({
      ok: false,
      available: false,
      platform: process.platform,
      hostPid: process.pid,
      hostMode: 'unavailable',
      addonPath: null,
      error: 'non_darwin',
    }),
    call: async () => ({ ok: false, errorCode: 'unsupported_platform', error: '仅 macOS 支持原生桌面桥接。' }),
    captureFrame: async () => ({ ok: false, errorCode: 'unsupported_platform', error: '仅 macOS 支持原生桌面桥接。' }),
    stopStream: async () => ({ ok: true, skipped: true }),
    configureNonActivatingPanel: async () => ({ ok: false, skipped: true }),
    monitorPanelSync: async () => ({ ok: false, skipped: true }),
    monitorPanelSample: async () => ({ ok: false, skipped: true }),
    monitorPanelHide: async () => ({ ok: true, skipped: true }),
    monitorPanelStatus: async () => ({ ok: false, skipped: true }),
    parseMacTarget: () => null,
    shutdown() {},
  });
  const macDesktopHost = process.platform === 'darwin'
    ? require('./mac-desktop-host.cjs')({ packageRoot })
    : createUnavailableMacDesktopHost();
  const desktopMonitor = require('./desktop-monitor.cjs')({ getWindow, displayLanguage, request, macDesktopHost });
  ipcMain.handle('workbench:desktop-monitor', (event, body) => {
    origin(event);
    return desktopMonitor.command(body);
  });
  ipcMain.handle('workbench:language', (event, command) => {
    origin(event);
    return languages.run(event.sender, command);
  });
  const prepareGitHub = require('./bundled-github.cjs')({request, packageRoot, dataRoot});
  ipcMain.handle('workbench:bundled-github', event => {
    origin(event);
    return prepareGitHub();
  });
  const githubViews=path.join(dataRoot,'runs','workbench','github-views');
  const browser=require('./browser-view.cjs')({getWindow,displayLanguage,macDesktopHost,publishGitHub:(id,value)=>{
    const file=path.join(githubViews,id+'.json');
    if(value===null){try{fs.unlinkSync(file);}catch{}return;}
    const temporary=file+'.tmp';
    try {
      fs.mkdirSync(githubViews,{recursive:true});
      fs.writeFileSync(temporary,JSON.stringify(value),'utf8');
      fs.renameSync(temporary,file);
      return true;
    } catch {
      try{fs.unlinkSync(file);}catch{}
      return false;
    } finally {
      try{fs.unlinkSync(temporary);}catch{}
    }
  },record:value=>{
    const directory=process.env.HARNESS_DATA||(app.isPackaged?path.join(app.getPath('userData'),'data'):root);
    fs.mkdirSync(directory,{recursive:true});
    const file=path.join(directory,'browser-history.jsonl');
    if(fs.existsSync(file)&&fs.statSync(file).size>10*1024*1024)throw Error('浏览记录保留区已满');
    fs.appendFileSync(file,JSON.stringify({...value,at:value.at||new Date().toISOString(),actor:value?.actor||'human'})+'\n','utf8');
  },onAgentTabOpened:info=>{
    const win=getWindow();
    if(win&&!win.isDestroyed())win.webContents.send('workbench:browser-agent-opened',info);
  }});
  ipcMain.handle('workbench:browser',async(event,body)=>{
    origin(event);
    if(body?.operation==='github-action'){
      const {id,owner,requestId}=body;
      if(typeof id!=='string'||typeof owner!=='string'||typeof requestId!=='string')return;
      const args={tabId:id,conversationId:owner,id:requestId};
      const route='/api/v2/github-workroom/navigation';
      const claim=await request({path:route,method:'POST',body:{...args,state:'claimed'}});
      if(claim.status!==200)return;
      let outcome='missing';
      try {
        origin(event);
        ({outcome}=await browser.command({operation:'github-navigate',id,owner,requestId,
          version:claim.body.version,url:claim.body.url}));
      } catch {}
      return (await request({path:route,method:'POST',body:{...args,state:'completed',outcome}})).body;
    }
    if(body?.operation==='github-navigate')throw Error('GitHub 网页操作须来自当前运行。');
    let lookupPreview;
    if(body?.operation==='open'&&body.preview){
      const {conversationId,previewId}=body.preview;
      if(!/^[A-Za-z0-9_-]{1,100}$/.test(conversationId)||!/^[0-9a-f]{32}$/.test(previewId))throw Error('应用来源无效');
      // 预览身份只用于定位来源，实际来源和权限从后端 authority 记录查询。
      lookupPreview=async()=>{
        const result=await request({path:`/api/v2/conversations/threads/${conversationId}/previews/${previewId}/authority`});
        if(result.status!==200)throw Error(result.body.error||'预览授权不可用');return result.body;
      };
    }
    return browser.command(body,{lookupPreview});
  });
  // 为 Python 后端 BuiltinBrowserCdpBackend 提供本机随机 Token 鉴权回环接口（仅 127.0.0.1），
  // 退出时自动关闭并清理元数据文件。
  const cdpBridgeFile=path.join(dataRoot,'runs','workbench','browser-cdp-bridge.json');
  const cdpBridgeToken=require('node:crypto').randomBytes(32).toString('hex');
  const cdpServer=require('node:http').createServer(async(req,res)=>{
    if(req.method!=='POST'||req.headers['x-modot-browser-token']!==cdpBridgeToken){
      if(!res.headersSent&&!res.writableEnded){
        res.writeHead(403,{'Content-Type':'application/json'});res.end(JSON.stringify({ok:false,error:'forbidden'}));
      }
      return;
    }
    try{
      const chunks=[];let total=0;
      for await(const chunk of req){
        total+=chunk.length;
        if(total>4*1024*1024){
          if(!res.headersSent&&!res.writableEnded){res.writeHead(413);res.end();}
          return;
        }
        chunks.push(chunk);
      }
      const body=chunks.length?JSON.parse(Buffer.concat(chunks).toString('utf8')):{};
      let out;
      if(req.url==='/cdp/list')out=browser.cdpList(body.query||'');
      else if(req.url==='/cdp/open')out=await browser.cdpOpen(body);
      else if(req.url==='/cdp/observe')out=await browser.cdpObserve(body.id,body);
      else if(req.url==='/cdp/act')out=await browser.cdpAct(body.id,body);
      else if(req.url==='/cdp/focus'&&typeof browser.cdpFocus==='function')out=await browser.cdpFocus(body.id,body);
      else if(req.url==='/mac-desktop/status')out=macDesktopHost.status();
      else if(req.url==='/mac-desktop/call')out=await macDesktopHost.call(body.method||'',body.params||{});
      else if(req.url==='/desktop-monitor/status')out={ok:true,...(typeof desktopMonitor.statusAsync==='function'?await desktopMonitor.statusAsync():desktopMonitor.status())};
      else{
        if(!res.headersSent&&!res.writableEnded){
          res.writeHead(404,{'Content-Type':'application/json'});res.end(JSON.stringify({ok:false,error:'not_found'}));
        }
        return;
      }
      if(!res.headersSent&&!res.writableEnded){
        res.writeHead(200,{'Content-Type':'application/json; charset=utf-8'});
        res.end(JSON.stringify(out));
      }
    }catch(err){
      if(!res.headersSent&&!res.writableEnded){
        res.writeHead(500,{'Content-Type':'application/json; charset=utf-8'});
        res.end(JSON.stringify({ok:false,error:err?.message||String(err)}));
      }
    }
  });
  cdpServer.on('error',err=>{
    try{console.error('[harness] cdp bridge error:',err?.message||String(err));}catch{}
  });
  cdpServer.listen(0,'127.0.0.1',()=>{
    try{
      const addr=cdpServer.address();
      if(addr&&typeof addr==='object'&&addr.port){
        fs.mkdirSync(path.dirname(cdpBridgeFile),{recursive:true});
        const tmp=cdpBridgeFile+'.tmp';
        fs.writeFileSync(tmp,JSON.stringify({port:addr.port,token:cdpBridgeToken,pid:process.pid}),'utf8');
        fs.renameSync(tmp,cdpBridgeFile);
      }
    }catch{}
  });
  const closeCdpBridge=()=>{
    try{macDesktopHost.shutdown();}catch{}
    try{cdpServer.close();}catch{}
    try{if(fs.existsSync(cdpBridgeFile))fs.unlinkSync(cdpBridgeFile);}catch{}
  };
  app.once('will-quit',closeCdpBridge);
  ipcMain.handle("workbench:open-preview", async (event, selection) => {
    origin(event);
    if (
      !selection ||
      !/^[A-Za-z0-9_-]{1,100}$/.test(selection.conversationId) ||
      !/^[0-9a-f]{32}$/.test(selection.previewId)
    )
      throw Error("Invalid application identity");
    return require("./preview-window.cjs")({
      // 由宿主转交预览下载确认动作，并带原会话及预览身份。
      download: async (operation, body = {}, id = "") => {
        const route = `/api/v2/conversations/threads/${selection.conversationId}/previews/${selection.previewId}/downloads`;
        const result = await request({path: route + (id ? `/${id}/${operation}` : ""),
          method: "POST", body: {...body, ownerPid: process.pid}});
        if (result.status !== 200) throw Error(result.body.error || "下载结果未确认");
        return result.body;
      },
      // 从宿主核对预览编号的当前状态和端口，用于打开正确的原生视图。
      lookup: async (authority = false) => {
        const value = await request({
          path: `/api/v2/conversations/threads/${selection.conversationId}/previews/${selection.previewId}${authority ? "/authority" : ""}`,
        });
        if (value.status !== 200)
          throw Error(value.body.error || "应用预览不可用");
        return value.body;
      },
    });
  });
  ipcMain.handle("workbench:choose-project", async (event,purpose) => {
    origin(event);
    const workRoot = purpose === "work-root";
    const project = purpose === "project";
    const english = displayLanguage?.().locale === "en";
    let defaultPath;
    if (project) {
      const folders = await request({ path: "/api/v2/workroom/folders" });
      if (folders.status !== 200) throw Error(folders.body.error || "无法读取工作总目录");
      defaultPath = folders.body.path;
      if (!path.isAbsolute(defaultPath)) throw Error("工作总目录无效");
      if (defaultPath === folders.body.defaultPath) await fs.promises.mkdir(defaultPath, { recursive: true });
      if (!(await fs.promises.stat(defaultPath)).isDirectory()) throw Error("工作总目录不可用");
    }
    const r = await dialog.showOpenDialog(getWindow(), {
      title: workRoot ? (english ? "Choose work folder" : "选择工作总目录") : (english ? "Open project folder" : "打开项目文件夹"),
      buttonLabel: english ? "Select folder" : "选择文件夹",
      ...(defaultPath ? {defaultPath} : {}),
      properties: ["openDirectory"],
    });
    return r.canceled ? null : r.filePaths[0];
  });
  function outputRoute(selection) {
    for (const key of [
      "conversationId",
      ...(selection.attachmentId
        ? ["attachmentId"]
        : ["artifactId", "versionId"]),
    ])
      if (
        typeof selection[key] !== "string" ||
        !/^[A-Za-z0-9_-]{1,100}$/.test(selection[key])
      )
        throw Error("Invalid output identity");
    const base =
      "/api/v2/conversations/threads/" +
      encodeURIComponent(selection.conversationId);
    return selection.attachmentId
      ? {
          path: base + "/attachments",
          method: "POST",
          body: { download: selection.attachmentId },
        }
      : {
          path:
            base +
            "/artifacts/" +
            selection.artifactId +
            "/versions/" +
            selection.versionId,
        };
  }
  async function readVideoOutput(route, version) {
    const maxBytes = 25 * 1024 * 1024;
    const chunkBytes = 2 * 1024 * 1024;
    if (version?.mime !== "video/mp4" || !Number.isSafeInteger(version.bytes) ||
        version.bytes < 1 || version.bytes > maxBytes) {
      throw Error("Invalid video output");
    }
    const bytes = Buffer.alloc(version.bytes);
    for (let offset = 0; offset < bytes.length;) {
      const chunk = await request({path: route + "?mediaOffset=" + offset});
      if (chunk.status !== 200) throw Error(chunk.body.error || "Video output unavailable");
      const value = chunk.body;
      const end = Math.min(offset + chunkBytes, bytes.length);
      if (value.version?.id !== version.id || value.version?.hash !== version.hash ||
          value.byteOffset !== offset || value.nextByteOffset !== (end < bytes.length ? end : null) ||
          typeof value.data !== "string" || value.data.length !== Math.ceil((end - offset) / 3) * 4) {
        throw Error("Video output version changed");
      }
      const part = Buffer.from(value.data, "base64");
      if (part.length !== end - offset) throw Error("Invalid video output block");
      part.copy(bytes, offset);
      offset = end;
    }
    if (require("node:crypto").createHash("sha256").update(bytes).digest("hex") !== version.hash) {
      throw Error("Video output version changed");
    }
    return bytes;
  }
  ipcMain.handle("workbench:artifact-video", async (event, selection) => {
    origin(event);
    const {path: route} = outputRoute({
      conversationId: selection.conversationId,
      artifactId: selection.artifactId,
      versionId: selection.versionId,
    });
    const reply = await request({path: route});
    if (reply.status !== 200) throw Error(reply.body.error || "Video output unavailable");
    const bytes = await readVideoOutput(route, reply.body.version);
    return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
  });
  // 导出固定下载字节和源版本，保存对话框关闭后复核来源权限。
  ipcMain.handle("workbench:export-output", async (event, selection) => {
    origin(event);
    const route = outputRoute(selection);
    const downloadRequest = selection.attachmentId
      ? route
      : {path: route.path + "?download=1"};
    const reply = await request(downloadRequest);
    if (reply.status !== 200)
      throw Error(reply.body.error || "Output unavailable");
    const crypto = require("node:crypto");
    const expected = reply.body.version?.hash || reply.body.hash;
    const streamed = Boolean(selection.attachmentId && reply.body.streamed === true);
    const video = !selection.attachmentId && reply.body.version?.mime === "video/mp4";
    const total = reply.body.bytes;
    let bytes;
    if (streamed) {
      if (!Number.isSafeInteger(total) || total < 1 || !/^[a-f0-9]{64}$/.test(expected))
        throw Error("Invalid attachment download");
    } else {
      bytes = video
        ? await readVideoOutput(route.path, reply.body.version)
        : Buffer.from(reply.body.data, "base64");
      if (!video && bytes.length > 2 * 1024 * 1024) throw Error("Output too large");
      if (crypto.createHash("sha256").update(bytes).digest("hex") !== expected)
        throw Error("Output version changed");
    }
    const name = path
      .basename(reply.body.fileName)
      .replace(/[<>:"/\\|?*\x00-\x1f]/g, "_");
    const selected = await dialog.showSaveDialog(getWindow(), {
      title: "导出成果或资料",
      defaultPath: name,
    });
    if (selected.canceled) return { cancelled: true };
    const target = selected.filePath;
    if (!path.isAbsolute(target)) throw Error("Invalid export target");
    if (path.extname(target).toLowerCase() !== path.extname(name).toLowerCase())
      throw Error("导出扩展名需为 " + path.extname(name));
    const parent = fs.realpathSync(path.dirname(target));
    // 按真实父目录判断目标位置，禁止导出写回内部数据区，以免覆盖应用保存的原始资料。
    const relative = path.relative(
      path.resolve(reply.body.protectedRoot),
      path.join(parent, path.basename(target)),
    );
    if (
      !relative ||
      (!relative.startsWith(".." + path.sep) &&
        relative !== ".." &&
        !path.isAbsolute(relative))
    )
      throw Error("请选择应用内部数据目录以外的导出位置");
    // 覆盖依赖内容指纹；确认后及落盘前复核，发现等待期间的内容变化就拒绝覆盖。
    function fingerprint(file) {
      const descriptor = fs.openSync(file, "r");
      try {
        const state = fs.fstatSync(descriptor);
        if (!state.isFile() || state.size > 8 * 1024 * 1024)
          throw Error("目标文件不适合覆盖");
        const digest = crypto.createHash("sha256"),
          chunk = Buffer.alloc(65536);
        let count = 0,
          size;
        while (
          (size = fs.readSync(descriptor, chunk, 0, chunk.length, null)) > 0
        ) {
          count += size;
          if (count > 8 * 1024 * 1024)
            throw Error("目标文件在读取时扩大，未覆盖");
          digest.update(chunk.subarray(0, size));
        }
        return digest.digest("hex");
      } finally {
        fs.closeSync(descriptor);
      }
    }
    let before = null,
      backup = null;
    if (fs.existsSync(target)) {
      const stat = fs.lstatSync(target);
      if (
        !stat.isFile() ||
        stat.isSymbolicLink() ||
        stat.size > 8 * 1024 * 1024
      )
        throw Error("目标不适合覆盖，请选择其他文件名");
      before = fingerprint(target);
      const answer = await dialog.showMessageBox(getWindow(), {
        type: "warning",
        buttons: ["取消", "覆盖并保留备份"],
        defaultId: 0,
        cancelId: 0,
        message: "确认覆盖 " + target,
        detail:
          "原件 SHA256 " + before + "。将先保留备份；目标变化时拒绝覆盖。",
      });
      if (answer.response !== 1) return { cancelled: true };
      if (!fs.existsSync(target) || fingerprint(target) !== before)
        throw Error("目标文件已变化，未覆盖");
    }
    const confirmSource = async () => {
      const current = await request(downloadRequest);
      if (
        current.status !== 200 ||
        (current.body.version?.hash || current.body.hash) !== expected ||
        (streamed && (current.body.streamed !== true || current.body.bytes !== total))
      )
        throw Error("来源权限或版本已变化，未导出");
    };
    const confirmParent = () => {
      if (fs.realpathSync(path.dirname(target)) !== parent)
        throw Error("目标目录已变化");
    };

    // 大附件分块写到同目录的临时文件，完整校验后才发布到用户选定的文件名。
    await confirmSource();
    confirmParent();
    if (!streamed && before === null) {
      fs.writeFileSync(target, bytes, { flag: "wx" });
      return { path: target, backup };
    }
    const temporary = path.join(parent, ".harness-export-" + crypto.randomUUID());
    const output = await fs.promises.open(temporary, "wx");
    try {
      try {
        if (streamed) {
          const digest = crypto.createHash("sha256");
          const chunkPath = downloadRequest.path + "?download=" + encodeURIComponent(selection.attachmentId);
          let offset = 0;
          while (offset < total) {
            const part = await request({ path: chunkPath + "&offset=" + offset });
            if (part.status !== 200)
              throw Error(part.body.error || "附件分块不可用");
            const { data, hash, nextOffset } = part.body;
            if (hash !== expected || typeof data !== "string" ||
                !Number.isSafeInteger(nextOffset) || nextOffset <= offset || nextOffset > total)
              throw Error("附件导出版本或位置已变化");
            const chunk = Buffer.from(data, "base64");
            if (chunk.length !== nextOffset - offset)
              throw Error("附件导出分块不完整");
            digest.update(chunk);
            await output.writeFile(chunk);
            offset = nextOffset;
          }
          if (digest.digest("hex") !== expected)
            throw Error("附件 SHA256 校验失败，未导出");
        } else {
          await output.writeFile(bytes);
        }
        await output.sync();
      } finally {
        await output.close();
      }
      await confirmSource();
      confirmParent();
      if (before === null) {
        try {
          fs.linkSync(temporary, target);
        } catch (error) {
          // Some removable and network filesystems do not support hard links.
          if (!["EXDEV", "ENOTSUP", "ENOSYS", "EPERM"].includes(error.code)) throw error;
          fs.copyFileSync(temporary, target, fs.constants.COPYFILE_EXCL);
        }
      } else {
        if (!fs.existsSync(target) || fingerprint(target) !== before)
          throw Error("目标文件已变化，未覆盖");
        backup = target + ".harness-backup-" + crypto.randomUUID();
        fs.copyFileSync(target, backup, fs.constants.COPYFILE_EXCL);
        if (fingerprint(target) !== before)
          throw Error("目标文件已变化，未覆盖");
        fs.renameSync(temporary, target);
      }
      return { path: target, backup };
    } finally {
      if (fs.existsSync(temporary)) fs.unlinkSync(temporary);
    }
  });
  const externalEditor=require('./external-editor.cjs')({app,dialog,getWindow});
  const linkedFileAction=require('./linked-file-actions.cjs')({request,getWindow,dialog,shell,externalEditor,dataRoot});
  ipcMain.handle('workbench:linked-file-action',(event,selection)=>{
    origin(event);
    return linkedFileAction(selection);
  });
  ipcMain.handle('workbench:open-project-output',async(event,selection)=>{
    origin(event);
    const {conversationId,id}=selection||{};
    if(typeof conversationId!=='string'||! /^[A-Za-z0-9._-]{1,100}$/.test(conversationId)||
       typeof id!=='string'||! /^[0-9a-f]{32}$/.test(id))throw Error('临时产物来源无效');
    const result=await request({path:'/api/v2/conversations/threads/'+encodeURIComponent(conversationId)+'/project-work/outputs/'+id});
    if(result.status!==200)throw Error(result.body.error||'无法打开临时产物目录');
    const expected=path.join(fs.realpathSync(dataRoot),'runs','workbench','project-task-outputs',id);
    const directory=result.body.directory;
    if(typeof directory!=='string'||path.relative(expected,fs.realpathSync(directory))!=='')
      throw Error('临时产物目录已变化');
    const error=await shell.openPath(expected);
    if(error)throw Error(error);
  });
  const allowedLocationTargets=new Set([
    'work-root','projects-root','sessions-root','conversations-root','data-root',
    'project-source','project-sessions',
    'conversation-folder','conversation-work-folder','conversation-worktree',
    'conversation-assets','conversation-artifact','conversation-transcript','conversation-diagnostics',
  ]);
  ipcMain.handle('workbench:reveal-location',async(event,selection)=>{
    origin(event);
    const {target,projectId,conversationId,worktreeId,artifactId}=selection||{};
    if(typeof target!=='string'||!allowedLocationTargets.has(target))throw Error('目录定位类型无效');
    const idOk=v=>v===undefined||v===null||(typeof v==='string'&&/^[A-Za-z0-9._-]{1,100}$/.test(v));
    if(!idOk(projectId)||!idOk(conversationId)||!idOk(worktreeId)||!idOk(artifactId))throw Error('目录定位参数无效');
    const body={target,prepare:true};
    if(projectId)body.projectId=projectId;
    if(conversationId)body.conversationId=conversationId;
    if(worktreeId)body.worktreeId=worktreeId;
    if(artifactId)body.artifactId=artifactId;
    const result=await request({method:'POST',path:'/api/v2/workroom/locations/resolve',body});
    if(result.status!==200)throw Error(result.body?.error||'无法定位目标目录');
    const resolved=result.body?.path;
    const mode=result.body?.mode==='reveal'?'reveal':'open';
    if(typeof resolved!=='string'||!path.isAbsolute(resolved))throw Error('无法核对目标路径');
    const real=fs.realpathSync(resolved);
    if(mode==='reveal'){
      shell.showItemInFolder(real);
    }else{
      const error=await shell.openPath(real);
      if(error)throw Error(error);
    }
    return {ok:true,path:real,label:result.body?.label||''};
  });
  ipcMain.handle('workbench:choose-editor',async event=>{
    origin(event);
    const executable=await externalEditor.choose();
    return executable?{name:path.basename(executable)}:{cancelled:true};
  });
  ipcMain.handle("workbench:open-ide", async (event, args) => {
    origin(event);
    const r = await request({
      path: "/api/v2/workspaces/" + encodeURIComponent(args.workspaceId),
    });
    if (r.status !== 200) throw Error("Workspace missing");
    const base = fs.realpathSync(r.body.path);
    // 先解析真实路径再核对工程归属，防止链接把 IDE 打开目标带出工作区。
    const target=()=>{
      const file=fs.realpathSync(path.resolve(base,args.path||''));
      const relative=path.relative(base,file);
      if(relative==='..'||relative.startsWith('..'+path.sep)||path.isAbsolute(relative))throw Error('Path outside workspace');
      if(!fs.statSync(file).isFile())throw Error('请选择要打开的文件');
      return file;
    };
    target();
    const executable=await externalEditor.selected();
    if(!executable)return {cancelled:true};
    // A native picker can remain open while paths change; validate again before launch.
    return externalEditor.open(executable,target(),args.line,base);
  });
  // macOS 本地 .app 原子更新与旧版 Modot-local-* 目录清理
  let macUpdater = null;
  const getMacUpdater = () => {
    if (process.platform !== "darwin") return null;
    if (!macUpdater) macUpdater = require("./mac-updater.cjs");
    return macUpdater;
  };
  ipcMain.handle("workbench:mac-app-update", async (event, body) => {
    origin(event);
    const updater = getMacUpdater();
    if (!updater) {
      return { ok: false, errorCode: "unsupported_platform", error: "仅 macOS 支持本地 .app 更新操作。" };
    }
    const op = String(body?.operation || "status");
    const userDataDir = typeof app.getPath === "function" ? app.getPath("userData") : dataRoot;
    if (op === "status") {
      return updater.getStatus({ userDataDir });
    }
    if (op === "cleanup-legacy") {
      const cur = updater.findCurrentAppBundle();
      return updater.cleanupLegacyApps({ currentApp: cur });
    }
    if (op === "install-local") {
      let sourceApp = typeof body?.sourceApp === "string" && body.sourceApp.trim() ? body.sourceApp.trim() : "";
      if (!sourceApp) {
        const host = getWindow?.();
        const appLabel = (typeof app.getName === "function" && app.getName()) || "Modot";
        const picked = await dialog.showOpenDialog(host || undefined, {
          title: `选择新版 ${appLabel}.app 更新包`,
          defaultPath: path.join(os.homedir(), "Applications"),
          properties: ["openFile"],
          filters: [{ name: "macOS Application", extensions: ["app"] }],
        });
        if (picked.canceled || !picked.filePaths?.length) {
          return { ok: false, cancelled: true };
        }
        sourceApp = picked.filePaths[0];
      }
      const res = updater.scheduleLocalUpdate({
        sourceApp,
        userDataDir,
        allowSignatureChange: Boolean(body?.allowSignatureChange),
        cleanupLegacy: body?.cleanupLegacy !== false,
      });
      if (res && res.errorCode === "signature_mismatch" && !res.sourceApp) {
        res.sourceApp = sourceApp;
      }
      if (res.ok && res.restarting) {
        setTimeout(() => {
          try { app.quit(); } catch {}
        }, 150);
      }
      return res;
    }
    return { ok: false, errorCode: "unknown_operation", error: `未知更新操作：${op}` };
  });
  // 本地登录回调允许回环 HTTP；远端保持 HTTPS，且 URL 不接受内嵌凭据和片段。
  ipcMain.handle('workbench:open-oauth',(event,value)=>{
    origin(event);
    if(typeof value!=='string'||value.length>8192)throw Error('Invalid sign-in URL');
    const url=new URL(value);
    if(url.username||url.password||url.hash||!(url.protocol==='https:'||(url.protocol==='http:'&&['127.0.0.1','localhost','[::1]'].includes(url.hostname))))throw Error('Invalid sign-in URL');
    return shell.openExternal(url.href);
  });
  // 麦克风采集权限查询与 macOS 系统授权弹窗，仅放行本地 Modot 主渲染器。
  ipcMain.handle('workbench:request-microphone-access', async event => {
    origin(event);
    if (process.platform === 'darwin' && typeof systemPreferences?.getMediaAccessStatus === 'function') {
      try {
        const current = systemPreferences.getMediaAccessStatus('microphone');
        if (current === 'granted') {
          return { status: 'granted', granted: true, platform: process.platform };
        }
        if (current === 'denied' || current === 'restricted') {
          return { status: current, granted: false, platform: process.platform };
        }
        if (typeof systemPreferences.askForMediaAccess === 'function') {
          const granted = await systemPreferences.askForMediaAccess('microphone');
          return { status: granted ? 'granted' : 'denied', granted: Boolean(granted), platform: process.platform };
        }
      } catch {
        return { status: 'denied', granted: false, platform: process.platform };
      }
    }
    return { status: 'prompt', granted: true, platform: process.platform };
  });
  return {
    request,
    closeLanguages: () => {
      try { desktopMonitor.close(); } catch {}
      return languages.close();
    },
  };
};
