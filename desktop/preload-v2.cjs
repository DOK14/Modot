// 在渲染器隔离环境中公开有限的工作间桥接方法，各动作通过 IPC 交给主进程。
// 主要引用或加载入口包括 `main.js`。

const { contextBridge, ipcRenderer, webUtils } = require("electron");

// client.ts 把页面的 API 请求包装为 data。聊天附件导入通过 uploadAttachmentFile
// 登记本机引用时，额外传入一个 DOM File，也可能是由粘贴的 Markdown 生成的 File。
function request(data, attachmentFile) {
  const body = data?.body;
  const invalidSelection = () => Promise.resolve({
    status: 400,
    body: {ok: false, code: "attachment_selection", error: "请从本机重新选择附件。"},
  });
  if (body && Object.hasOwn(body, "referencePath")) return invalidSelection();
  if (attachmentFile === undefined) return ipcRenderer.invoke("workbench:request", data);
  if (
    data?.method !== "POST" ||
    typeof data.path !== "string" ||
    !/^\/api\/v2\/conversations\/threads\/[A-Za-z0-9._-]{1,100}\/attachments$/.test(data.path) ||
    data.path.includes("..") ||
    body?.staged !== true ||
    typeof body.importId !== "string"
  ) return invalidSelection();
  // 路径由 Electron 从 File 的磁盘来源取得。合成的 File 没有本机路径，
  // 遇到 attachment_pathless，uploadAttachmentFile 会改为分块保存会话副本。
  let referencePath;
  try {
    referencePath = webUtils.getPathForFile(attachmentFile);
  } catch {
    return invalidSelection();
  }
  if (!referencePath)
    return Promise.resolve({
      status: 400,
      body: {
        ok: false,
        code: "attachment_pathless",
        error: "该附件没有可引用的本机文件路径。",
      },
    });
  return ipcRenderer.invoke("workbench:request", {
    ...data,
    body: {importId: body.importId, staged: true, referencePath},
  });
}

// 主进程 `bridge-v2.cjs` 注册固定的 IPC 操作并负责授权；这里只把渲染器参数封装到对应通道。
contextBridge.exposeInMainWorld(
  "workbench",
  Object.freeze({
    installDokan: () => ipcRenderer.invoke("workbench:install-dokan"),
    chromeTheme:theme=>ipcRenderer.invoke('workbench:chrome-theme',theme),
    interfaceZoom:percent=>ipcRenderer.invoke('workbench:interface-zoom',percent),
    closeBehavior:value=>ipcRenderer.invoke('workbench:close-behavior',value),
    displayLanguage:value=>ipcRenderer.invoke('workbench:display-language',value),
    appUpdate: command => ipcRenderer.invoke("workbench:app-update", command),
    onAppUpdateState: callback => {
      const listener = (_event, state) => callback(state);
      ipcRenderer.on("workbench:app-update-state", listener);
      return () => ipcRenderer.removeListener("workbench:app-update-state", listener);
    },
    edit:command=>ipcRenderer.invoke('workbench:edit',command),
    onSelectAll: callback => {
      const listener = (_event, source) => callback(source);
      ipcRenderer.on("workbench:select-all", listener);
      return () => ipcRenderer.removeListener("workbench:select-all", listener);
    },
    reconnect: () => ipcRenderer.invoke("workbench:reconnect"),
    request,
    language: command => ipcRenderer.invoke("workbench:language", command),
    onLanguageChanged: callback => {
      const listener = (_event, state) => callback(state);
      ipcRenderer.on("workbench:language-changed", listener);
      return () => ipcRenderer.removeListener("workbench:language-changed", listener);
    },
    bundledGitHub: () => ipcRenderer.invoke('workbench:bundled-github'),
    chooseProject: (purpose) => ipcRenderer.invoke("workbench:choose-project",purpose),
    chooseEditor: () => ipcRenderer.invoke('workbench:choose-editor'),
    openOAuth: url => ipcRenderer.invoke('workbench:open-oauth',url),
    openPreview: (selection) =>
      ipcRenderer.invoke("workbench:open-preview", selection),
    browser: (command) => ipcRenderer.invoke("workbench:browser",command),
    desktopMonitor: (command) => ipcRenderer.invoke("workbench:desktop-monitor", command),
    macAppUpdate: (command) => ipcRenderer.invoke("workbench:mac-app-update", command),
    onBrowserAgentOpened: callback => {
      const listener = (_event, info) => callback(info);
      ipcRenderer.on("workbench:browser-agent-opened", listener);
      return () => ipcRenderer.removeListener("workbench:browser-agent-opened", listener);
    },
    linkedFileAction: selection => ipcRenderer.invoke("workbench:linked-file-action",selection),
    openProjectOutput: selection => ipcRenderer.invoke("workbench:open-project-output",selection),
    revealLocation: selection => ipcRenderer.invoke("workbench:reveal-location",selection),
    openIDE: (workspaceId, path, line) =>
      ipcRenderer.invoke("workbench:open-ide", { workspaceId, path, line }),
    exportOutput: (selection) =>
      ipcRenderer.invoke("workbench:export-output", selection),
    artifactVideo: (selection) =>
      ipcRenderer.invoke("workbench:artifact-video", selection),
    requestMicrophoneAccess: () =>
      ipcRenderer.invoke("workbench:request-microphone-access"),
  }),
);
