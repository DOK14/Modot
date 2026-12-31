/**
 * Batch 25 M6-7 Node CJS React 19 DOM & contract regression suite (<= 1,450L, pure LF).
 *
 * Verifies:
 * 1. client.ts isolated desktop helpers: status, start, control, frame(?format=json),
 *    403 sensitive_frame_shielded APIError propagation, and stop session transport split
 *    (IpcTransport POST /stop vs HttpTransport DELETE).
 * 2. Real React 19 DOM render of IsolatedDesktopPipCard:
 *    - Active PiP viewport: status badge ("隔离桌面 · 不占主键鼠"), provider badges
 *      ("Windows 隐藏桌面" / "WSL2 虚拟屏" / "本地 VM / 子会话" / "虚拟画布"), resolution ("1280×800"),
 *      live <img> frame, window title & lastActionLabel, expand/compact height toggle, manual refresh.
 *    - Pause / Resume toggle: calls controlIsolatedDesktopSession("pause"/"resume") and pauses/resumes polling.
 *    - Sensitive-window privacy shield: both 403 sensitive_frame_shielded rejection AND sensitive:true
 *      response immediately clear stale preview <img> and render privacy shield overlay
 *      ("当前位于敏感窗口，画中画预览已自动遮蔽"); leaving sensitive window restores live <img>.
 *    - Polling lifecycle: stops polling when collapsed or document.visibilityState === "hidden",
 *      and clears 100% of timers on unmount (zero timer leaks).
 *    - Quick-launch & provider discovery: idle collapsed header ("隔离桌面监看（未启动）"),
 *      expanded provider list with setupHint for unavailable providers, vm_rpc loopback URL+token
 *      inputs, 1-click "启动隔离桌面", error handling, and Stop button teardown.
 * 3. Real React 19 DOM render of BackgroundTasksDock: recognizes `iso:` prefix alongside
 *    `win:`/`mac:` and renders "隔离桌面" badge for active desktop tasks & live focus.
 * 4. Real React 19 DOM render of DesktopActivityCards (DesktopReceiptCard & DesktopTargetPickerCard):
 *    shows "隔离桌面 · 不占主键鼠" pill when `isolatedInput` or `iso:` target, while keeping
 *    `tab:` ("独立键鼠 · 0干扰") and host input ("真实键鼠 · 动鼠/Esc收回") intact.
 * 5. Structural wiring, line caps, pure LF on new files, and 0 hardcoded hex/rgb/hsl color tokens.
 */
"use strict";

const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const { createRequire } = require("node:module");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const RENDERER_DIR = path.join(ROOT, "desktop", "renderer-v2");
const RENDERER_SRC = path.join(RENDERER_DIR, "src");
const rendererRequire = createRequire(path.join(RENDERER_DIR, "package.json"));
const ts = rendererRequire("typescript");

function countLines(filePath) {
  const text = fs.readFileSync(filePath, "utf8");
  return text ? text.replace(/\r?\n$/, "").split(/\r?\n/).length : 0;
}

function createMiniDom(locale = "zh-CN") {
  class MiniEvent {
    constructor(type, init = {}) {
      this.type = String(type);
      this.bubbles = Boolean(init.bubbles);
      this.cancelable = Boolean(init.cancelable);
      this.defaultPrevented = false;
      this.cancelBubble = false;
      this.target = null;
      this.currentTarget = null;
      for (const [k, v] of Object.entries(init)) {
        if (!(k in this)) this[k] = v;
      }
    }
    preventDefault() { if (this.cancelable) this.defaultPrevented = true; }
    stopPropagation() { this.cancelBubble = true; }
  }

  class MiniMouseEvent extends MiniEvent {
    constructor(type, init = {}) {
      super(type, { bubbles: true, cancelable: true, button: 0, ...init });
    }
  }

  class MiniEventTarget {
    constructor() { this._l = new Map(); }
    addEventListener(type, listener, opts) {
      if (!listener) return;
      const cap = typeof opts === "boolean" ? opts : Boolean(opts?.capture);
      const arr = this._l.get(type) || [];
      if (!arr.some(e => e.listener === listener && e.cap === cap)) {
        arr.push({ listener, cap });
        this._l.set(type, arr);
      }
    }
    removeEventListener(type, listener, opts) {
      const cap = typeof opts === "boolean" ? opts : Boolean(opts?.capture);
      const arr = this._l.get(type);
      if (!arr) return;
      const idx = arr.findIndex(e => e.listener === listener && e.cap === cap);
      if (idx >= 0) arr.splice(idx, 1);
    }
    _fire(ev, cap) {
      for (const e of [...(this._l.get(ev.type) || [])]) {
        if (e.cap === cap) {
          ev.currentTarget = this;
          e.listener.call(this, ev);
        }
      }
    }
    dispatchEvent(ev) {
      ev.target = this;
      const chain = [];
      for (let cur = this; cur; cur = cur.parentNode || (cur.nodeType === 9 ? cur.defaultView : null)) {
        chain.push(cur);
      }
      for (let i = chain.length - 1; i >= 1; i--) {
        chain[i]._fire(ev, true);
        if (ev.cancelBubble) return !ev.defaultPrevented;
      }
      this._fire(ev, true);
      this._fire(ev, false);
      if (!ev.cancelBubble && ev.bubbles) {
        for (let i = 1; i < chain.length; i++) {
          chain[i]._fire(ev, false);
          if (ev.cancelBubble) break;
        }
      }
      return !ev.defaultPrevented;
    }
  }

  class MiniNode extends MiniEventTarget {
    constructor(nodeType, nodeName, doc) {
      super();
      this.nodeType = nodeType;
      this.nodeName = nodeName;
      this.ownerDocument = doc;
      this.parentNode = null;
      this.childNodes = [];
    }
    get firstChild() { return this.childNodes[0] ?? null; }
    get lastChild() { return this.childNodes[this.childNodes.length - 1] ?? null; }
    get nextSibling() {
      const arr = this.parentNode?.childNodes;
      const idx = arr ? arr.indexOf(this) : -1;
      return idx >= 0 && idx + 1 < arr.length ? arr[idx + 1] : null;
    }
    get parentElement() { return this.parentNode?.nodeType === 1 ? this.parentNode : null; }
    get isConnected() {
      let cur = this;
      while (cur) { if (cur.nodeType === 9) return true; cur = cur.parentNode; }
      return false;
    }
    get textContent() {
      return this.nodeType === 3 || this.nodeType === 8
        ? (this._data ?? "")
        : this.childNodes.map(c => c.textContent).join("");
    }
    set textContent(v) {
      const s = v == null ? "" : String(v);
      if (this.nodeType === 3 || this.nodeType === 8) { this._data = s; return; }
      while (this.childNodes.length) this.removeChild(this.childNodes[this.childNodes.length - 1]);
      if (s) this.appendChild(this.ownerDocument.createTextNode(s));
    }
    appendChild(child) { return this.insertBefore(child, null); }
    insertBefore(child, ref) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      const idx = ref ? this.childNodes.indexOf(ref) : -1;
      if (idx >= 0) this.childNodes.splice(idx, 0, child);
      else this.childNodes.push(child);
      return child;
    }
    removeChild(child) {
      const idx = this.childNodes.indexOf(child);
      if (idx >= 0) { this.childNodes.splice(idx, 1); child.parentNode = null; }
      return child;
    }
  }

  class MiniText extends MiniNode {
    constructor(data, doc) { super(3, "#text", doc); this._data = String(data ?? ""); }
    get nodeValue() { return this._data; }
    set nodeValue(v) { this._data = String(v ?? ""); }
  }

  class MiniComment extends MiniNode {
    constructor(data, doc) { super(8, "#comment", doc); this._data = String(data ?? ""); }
  }

  function matches(el, sel) {
    if (!el || el.nodeType !== 1) return false;
    return sel.split(",").some(raw => {
      const p = raw.trim();
      const toks = p.match(/(?:^[a-zA-Z0-9_-]+|#[a-zA-Z0-9_-]+|\.[a-zA-Z0-9_-]+|\[[^\]]+\])/g);
      return Boolean(toks && toks.join("") === p && toks.every(tok => {
        if (tok.startsWith("#")) return el.id === tok.slice(1);
        if (tok.startsWith(".")) return (el.className || "").split(/\s+/).includes(tok.slice(1));
        if (tok.startsWith("[")) {
          const inner = tok.slice(1, -1);
          const eq = inner.indexOf("=");
          if (eq < 0) return el.hasAttribute(inner);
          return el.getAttribute(inner.slice(0, eq).trim()) === inner.slice(eq + 1).trim().replace(/^["']|["']$/g, "");
        }
        return el.tagName === tok.toUpperCase();
      }));
    });
  }

  class MiniElement extends MiniNode {
    constructor(tag, doc, ns = "http://www.w3.org/1999/xhtml") {
      super(1, tag.toUpperCase(), doc);
      this.tagName = this.nodeName;
      this.namespaceURI = ns;
      this._attrs = new Map();
      this.style = {};
      this.disabled = false;
      this.checked = false;
      this.selected = false;
      this.type = this.tagName === "INPUT" ? "text" : "";
      this._value = "";
      this.oninput = null;
      this.onchange = null;
    }
    get value() { return this._value; }
    set value(v) { this._value = v == null ? "" : String(v); }
    get options() { return this.querySelectorAll("option"); }
    get id() { return this._attrs.get("id") ?? ""; }
    set id(v) { this.setAttribute("id", v); }
    get className() { return this._attrs.get("class") ?? ""; }
    set className(v) { this.setAttribute("class", v); }
    setAttribute(name, val) {
      const k = String(name).toLowerCase();
      const s = String(val);
      this._attrs.set(k, s);
      if (k === "disabled") this.disabled = true;
      if (k === "type") this.type = s;
      if (k === "value") this._value = s;
    }
    getAttribute(name) {
      const k = String(name).toLowerCase();
      return this._attrs.has(k) ? this._attrs.get(k) : null;
    }
    hasAttribute(name) { return this._attrs.has(String(name).toLowerCase()); }
    removeAttribute(name) {
      const k = String(name).toLowerCase();
      this._attrs.delete(k);
      if (k === "disabled") this.disabled = false;
    }
    click() { if (!this.disabled) this.dispatchEvent(new MiniMouseEvent("click")); }
    focus() { this.ownerDocument.activeElement = this; }
    blur() { if (this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = this.ownerDocument.body; }
    querySelectorAll(sel) {
      const out = [];
      const walk = n => {
        for (const c of n.childNodes) {
          if (c.nodeType === 1) {
            if (matches(c, sel)) out.push(c);
            walk(c);
          }
        }
      };
      walk(this);
      return out;
    }
    querySelector(sel) { return this.querySelectorAll(sel)[0] ?? null; }
  }

  class MiniDocument extends MiniNode {
    constructor(win) {
      super(9, "#document", null);
      this.defaultView = win;
      this.visibilityState = "visible";
      this.oninput = null;
      this.onchange = null;
      this.documentElement = new MiniElement("html", this);
      this.body = new MiniElement("body", this);
      this.documentElement.appendChild(this.body);
      this.appendChild(this.documentElement);
      this.activeElement = this.body;
    }
    createElement(tag) { return new MiniElement(tag, this); }
    createElementNS(ns, tag) { return new MiniElement(tag, this, ns); }
    createTextNode(text) { return new MiniText(text, this); }
    createComment(text) { return new MiniComment(text, this); }
    querySelector(sel) { return this.body.querySelector(sel); }
    querySelectorAll(sel) { return this.body.querySelectorAll(sel); }
  }

  const activeIntervals = new Set();
  const win = new MiniEventTarget();
  const doc = new MiniDocument(win);
  Object.assign(win, {
    document: doc,
    window: win,
    Event: MiniEvent,
    MouseEvent: MiniMouseEvent,
    Node: MiniNode,
    HTMLElement: MiniElement,
    HTMLInputElement: MiniElement,
    HTMLSelectElement: MiniElement,
    HTMLButtonElement: MiniElement,
    HTMLTextAreaElement: MiniElement,
    SVGElement: MiniElement,
    HTMLIFrameElement: class extends MiniElement {},
    setTimeout,
    clearTimeout,
    setInterval(fn, ms) {
      const handle = setInterval(fn, ms);
      activeIntervals.add(handle);
      return handle;
    },
    clearInterval(handle) {
      activeIntervals.delete(handle);
      clearInterval(handle);
    },
    navigator: { userAgent: "node-test", languages: [locale] },
    workbench: {
      displayLanguage: async () => ({ preference: locale, locale }),
      request: async () => ({ status: 200, body: { ok: true } }),
    },
  });
  return { win, doc, MiniEvent, MiniMouseEvent, activeIntervals };
}

function createTsLoader(globals) {
  const cache = new Map();
  function load(filePath) {
    const resolved = path.resolve(filePath);
    if (cache.has(resolved)) return cache.get(resolved).exports;
    if (resolved.endsWith(".css")) return {};
    const out = ts.transpileModule(fs.readFileSync(resolved, "utf8"), {
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX,
      },
      fileName: resolved,
    }).outputText;
    const mod = { exports: {} };
    cache.set(resolved, mod);
    const localRequire = spec => {
      if (spec.endsWith(".css")) return {};
      if (spec.startsWith(".")) {
        const base = path.resolve(path.dirname(resolved), spec);
        for (const c of [base + ".tsx", base + ".ts", base + ".js", path.join(base, "index.ts"), base]) {
          if (fs.existsSync(c) && fs.statSync(c).isFile()) return load(c);
        }
      }
      return rendererRequire(spec);
    };
    vm.runInNewContext(out, {
      exports: mod.exports,
      module: mod,
      require: localRequire,
      console,
      Date,
      Blob,
      URL,
      URLSearchParams,
      TextEncoder,
      TextDecoder,
      ReadableStream: globalThis.ReadableStream,
      crypto: { randomUUID: () => crypto.randomUUID(), subtle: crypto.webcrypto.subtle },
      setTimeout,
      clearTimeout,
      setInterval: globals.window.setInterval,
      clearInterval: globals.window.clearInterval,
      ...globals,
    }, { filename: resolved });
    return mod.exports;
  }
  return { load };
}

const flush = async (n = 8) => {
  for (let i = 0; i < n; i++) await new Promise(r => setTimeout(r, 12));
};

function setControlValue(el, nextValue, dom) {
  const prev = el.value;
  const protoSet = Object.getOwnPropertyDescriptor(dom.win.HTMLInputElement.prototype, "value")?.set;
  if (protoSet) protoSet.call(el, nextValue);
  else el.value = nextValue;
  if (el._valueTracker && typeof el._valueTracker.setValue === "function") {
    el._valueTracker.setValue(prev);
  }
  el.dispatchEvent(new dom.MiniEvent("input", { bubbles: true }));
  el.dispatchEvent(new dom.MiniEvent("change", { bubbles: true }));
}

function makeProviders() {
  return [
    {
      id: "win_hidden_desktop",
      label: "Windows 隐藏桌面",
      platform: "win32",
      available: true,
      reason: "CreateDesktopW available",
      setupHint: "",
    },
    {
      id: "wsl_xvfb",
      label: "WSL2 虚拟屏",
      platform: "win32",
      available: false,
      reason: "未检测到 Xvfb",
      setupHint: "在 WSL2 中运行 sudo apt install xvfb xdotool",
    },
    {
      id: "vm_rpc",
      label: "本地 VM / 子会话",
      platform: "any",
      available: true,
      reason: "支持回环桥接 URL + Token",
      setupHint: "在子会话中启动 isolated_agent.py",
    },
    {
      id: "virtual_canvas",
      label: "虚拟画布",
      platform: "any",
      available: true,
      reason: "内置零 GUI 虚拟画布",
      setupHint: "",
    },
  ];
}

function makeSession(overrides = {}) {
  return {
    sessionId: "iso_s1",
    id: "iso_s1",
    provider: "win_hidden_desktop",
    providerLabel: "Windows 隐藏桌面",
    status: "running",
    paused: false,
    resolution: "1280x800",
    width: 1280,
    height: 800,
    conversationId: "conv_1",
    pid: 4242,
    bridgeUrl: "http://127.0.0.1:19001",
    startedAt: 1700000000,
    updatedAt: 1700000010,
    activeTargetId: "iso:iso_s1:main",
    activeTitle: "Design Draft — Notepad",
    lastActionLabel: "click button Submit",
    sensitive: false,
    executionBackend: "isolated_desktop",
    isolatedInput: true,
    inputOccupied: false,
    focusStolen: false,
    targetCount: 1,
    ...overrides,
  };
}

async function runTests() {
  const dom = createMiniDom("zh-CN");
  const fetchLog = [];
  const mockFetch = async (url, init = {}) => {
    fetchLog.push({ url, method: init.method || "GET", body: init.body });
    return {
      status: 200,
      ok: true,
      json: async () => ({ ok: true, sessionId: "iso_s1", stopped: true, alreadyStopped: false }),
    };
  };

  Object.assign(globalThis, {
    window: dom.win,
    document: dom.doc,
    HTMLElement: dom.win.HTMLElement,
    HTMLInputElement: dom.win.HTMLInputElement,
    HTMLSelectElement: dom.win.HTMLSelectElement,
    HTMLButtonElement: dom.win.HTMLButtonElement,
    HTMLIFrameElement: dom.win.HTMLIFrameElement,
    Node: dom.win.Node,
    Event: dom.MiniEvent,
    MouseEvent: dom.MiniMouseEvent,
    localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    fetch: mockFetch,
  });
  Object.defineProperty(globalThis, "navigator", { value: dom.win.navigator, configurable: true, writable: true });

  const loader = createTsLoader({
    window: dom.win,
    document: dom.doc,
    navigator: dom.win.navigator,
    localStorage: globalThis.localStorage,
    HTMLElement: dom.win.HTMLElement,
    HTMLInputElement: dom.win.HTMLInputElement,
    HTMLSelectElement: dom.win.HTMLSelectElement,
    Node: dom.win.Node,
    queueMicrotask,
    fetch: mockFetch,
  });

  const React = rendererRequire("react");
  const ReactDOMClient = rendererRequire("react-dom/client");
  const { QueryClient, QueryClientProvider } = rendererRequire("@tanstack/react-query");
  const clientMod = loader.load(path.join(RENDERER_SRC, "client.ts"));
  const pipMod = loader.load(path.join(RENDERER_SRC, "IsolatedDesktopPipCard.tsx"));
  const dockMod = loader.load(path.join(RENDERER_SRC, "BackgroundTasksDock.tsx"));
  const cardsMod = loader.load(path.join(RENDERER_SRC, "DesktopActivityCards.tsx"));
  const uiLangMod = loader.load(path.join(RENDERER_SRC, "UiLanguage.tsx"));
  const uiMod = loader.load(path.join(RENDERER_SRC, "ui", "index.ts"));

  // ── 1. Pure helpers + client.ts transport split (IpcTransport POST /stop vs HttpTransport DELETE) ─
  {
    assert.equal(pipMod.formatIsolatedProviderLabel("win_hidden_desktop", undefined, "zh-CN"), "Windows 隐藏桌面");
    assert.equal(pipMod.formatIsolatedProviderLabel("wsl_xvfb", undefined, "zh-CN"), "WSL2 虚拟屏");
    assert.equal(pipMod.formatIsolatedProviderLabel("vm_rpc", undefined, "zh-CN"), "本地 VM / 子会话");
    assert.equal(pipMod.formatIsolatedProviderLabel("virtual_canvas", undefined, "zh-CN"), "虚拟画布");
    assert.equal(pipMod.formatIsolatedResolution("1280x800"), "1280×800");
    assert.equal(pipMod.formatIsolatedResolution(undefined, 1440, 900), "1440×900");
    assert.equal(
      pipMod.resolveIsolatedFrameDataUrl({ ok: true, sensitive: false, mime: "image/png", imageBase64: "QUJD" }),
      "data:image/png;base64,QUJD",
    );
    assert.equal(
      pipMod.resolveIsolatedFrameDataUrl({ ok: true, sensitive: true, mime: "image/png", imageBase64: "QUJD" }),
      null,
      "resolveIsolatedFrameDataUrl MUST return null when sensitive=true",
    );
    assert.equal(
      pipMod.isSensitiveFrameError(new clientMod.APIError(403, "sensitive_frame_shielded", "shielded", { sensitive: true })),
      true,
    );

    const ipcCalls = [];
    let frameShieldMode = false;
    dom.win.workbench.request = async req => {
      ipcCalls.push(req);
      if (req.path.includes("/frame?format=json") && frameShieldMode) {
        return {
          status: 403,
          body: {
            ok: false,
            code: "sensitive_frame_shielded",
            sensitive: true,
            error: "隔离桌面当前位于敏感窗口，画中画预览已自动遮蔽",
          },
        };
      }
      return {
        status: 200,
        body: {
          ok: true,
          providers: makeProviders(),
          sessions: [makeSession()],
          sessionId: "iso_s1",
          session: makeSession(),
          stopped: true,
          action: "pause",
          status: "paused",
          paused: true,
          mime: "image/jpeg",
          imageBase64: "RkFLRV9GUkFNRQ==",
          sensitive: false,
        },
      };
    };

    clientMod.setWorkbenchTransport(new clientMod.IpcTransport());
    await clientMod.getIsolatedDesktopStatus();
    await clientMod.startIsolatedDesktopSession({ provider: "virtual_canvas", resolution: "1280x800", conversationId: "c1" });
    await clientMod.controlIsolatedDesktopSession("iso_s1", "pause");
    await clientMod.getIsolatedDesktopFrame("iso_s1");
    await clientMod.stopIsolatedDesktopSession("iso_s1");

    assert.equal(ipcCalls[0].path, "/api/v2/desktop/isolated/status");
    assert.equal(ipcCalls[0].method, "GET");
    assert.equal(ipcCalls[1].path, "/api/v2/desktop/isolated/sessions");
    assert.equal(ipcCalls[1].method, "POST");
    assert.equal(ipcCalls[1].body.provider, "virtual_canvas");
    assert.equal(ipcCalls[2].path, "/api/v2/desktop/isolated/sessions/iso_s1/control");
    assert.equal(ipcCalls[2].method, "POST");
    assert.equal(ipcCalls[2].body.action, "pause");
    assert.equal(ipcCalls[3].path, "/api/v2/desktop/isolated/sessions/iso_s1/frame?format=json");
    assert.equal(ipcCalls[3].method, "GET");
    assert.equal(ipcCalls[4].path, "/api/v2/desktop/isolated/sessions/iso_s1/stop", "IpcTransport MUST use POST /stop");
    assert.equal(ipcCalls[4].method, "POST");

    // 403 sensitive_frame_shielded propagates cleanly via APIError
    frameShieldMode = true;
    let shieldErr = null;
    try {
      await clientMod.getIsolatedDesktopFrame("iso_s1");
    } catch (err) {
      shieldErr = err;
    }
    assert.ok(shieldErr instanceof clientMod.APIError, "403 frame must throw APIError");
    assert.equal(shieldErr.status, 403);
    assert.equal(shieldErr.code, "sensitive_frame_shielded");
    assert.equal(shieldErr.body.sensitive, true);

    // HttpTransport uses standard DELETE /api/v2/desktop/isolated/sessions/<id>
    fetchLog.length = 0;
    clientMod.setWorkbenchTransport(new clientMod.HttpTransport("http://127.0.0.1:8795", "test-loopback-token"));
    const httpStop = await clientMod.stopIsolatedDesktopSession("iso_s1");
    assert.equal(httpStop.stopped, true);
    assert.equal(fetchLog.length, 1);
    assert.equal(fetchLog[0].method, "DELETE", "HttpTransport MUST use DELETE");
    assert.equal(fetchLog[0].url, "http://127.0.0.1:8795/api/v2/desktop/isolated/sessions/iso_s1");
    clientMod.setWorkbenchTransport(new clientMod.IpcTransport());
    console.log("  PASS  client.ts isolated endpoints + IpcTransport POST /stop vs HttpTransport DELETE + 403 shield");
  }

  // ── 2. Active PiP live render, pause/resume, height toggle, manual refresh, privacy shield, visibility & unmount ─
  {
    let sessionState = makeSession({ provider: "win_hidden_desktop", lastActionLabel: "click Save" });
    let frameCallCount = 0;
    let frameMode = "normal"; // "normal" | "shield_403" | "shield_flag" | "normal_2"
    const controlCalls = [];
    const stopCalls = [];

    const host = dom.doc.createElement("div");
    dom.doc.body.appendChild(host);
    const root = ReactDOMClient.createRoot(host);
    root.render(
      React.createElement(
        uiLangMod.UiLanguageProvider,
        null,
        React.createElement(pipMod.IsolatedDesktopPipCard, {
          conversationId: "conv_1",
          visible: true,
          pollIntervalMs: 80,
          statusPollIntervalMs: 0,
          fetchStatus: async () => ({
            ok: true,
            providers: makeProviders(),
            sessions: sessionState ? [sessionState] : [],
            activeSessionId: sessionState ? sessionState.sessionId : null,
          }),
          controlSession: async (sid, action) => {
            controlCalls.push({ sid, action });
            const paused = action === "pause";
            sessionState = { ...sessionState, paused, status: paused ? "paused" : "running" };
            return { ok: true, sessionId: sid, action, status: sessionState.status, paused, session: sessionState };
          },
          stopSession: async sid => {
            stopCalls.push(sid);
            sessionState = null;
            return { ok: true, sessionId: sid, stopped: true };
          },
          fetchFrame: async sid => {
            frameCallCount += 1;
            if (frameMode === "shield_403") {
              throw new clientMod.APIError(
                403,
                "sensitive_frame_shielded",
                "隔离桌面当前位于敏感窗口，画中画预览已自动遮蔽",
                { ok: false, code: "sensitive_frame_shielded", sensitive: true },
              );
            }
            if (frameMode === "shield_flag") {
              return {
                ok: false,
                sessionId: sid,
                sensitive: true,
                code: "sensitive_frame_shielded",
                error: "当前位于敏感窗口，画中画预览已自动遮蔽",
              };
            }
            return {
              ok: true,
              sessionId: sid,
              mime: "image/jpeg",
              imageBase64: frameMode === "normal_2" ? "RlJBTUVfMg==" : "RlJBTUVfMQ==",
              width: 1280,
              height: 800,
              resolution: "1280x800",
              title: frameMode === "normal_2" ? "Spreadsheet — Updated" : "Design Draft — Notepad",
              targetId: "iso:iso_s1:main",
              lastActionLabel: frameMode === "normal_2" ? "type_text Q4 Budget" : "click Save",
              sensitive: false,
              paused: false,
              inputOccupied: false,
              updatedAt: Date.now() / 1000,
            };
          },
        }),
      ),
    );
    await flush();

    // Active badges & live frame
    assert.ok(host.querySelector(".isolated-pip-input-badge").textContent.includes("隔离桌面 · 不占主键鼠"));
    assert.ok(host.querySelector(".isolated-pip-provider-badge").textContent.includes("Windows 隐藏桌面"));
    assert.ok(host.querySelector(".isolated-pip-resolution-badge").textContent.includes("1280×800"));
    const img1 = host.querySelector("[data-pip-frame-img='true']");
    assert.ok(img1, "Live PiP <img> must render");
    assert.equal(img1.getAttribute("src"), "data:image/jpeg;base64,RlJBTUVfMQ==");
    assert.equal(host.querySelector("[data-pip-window-title='true']").textContent, "Design Draft — Notepad");
    assert.equal(host.querySelector("[data-pip-last-action='true']").textContent, "click Save");

    // Expand / Compact PiP height toggle
    const stage = host.querySelector("[data-pip-stage='true']");
    assert.equal(stage.getAttribute("data-pip-height"), "compact");
    host.querySelector("[data-pip-size-toggle='true']").click();
    await flush(3);
    assert.equal(host.querySelector("[data-pip-stage='true']").getAttribute("data-pip-height"), "expanded");
    host.querySelector("[data-pip-size-toggle='true']").click();
    await flush(3);
    assert.equal(host.querySelector("[data-pip-stage='true']").getAttribute("data-pip-height"), "compact");

    // Pause -> calls controlSession('pause') and STOPS auto-polling
    host.querySelector("[data-pip-pause-resume='true']").click();
    await flush(3);
    assert.deepEqual(controlCalls[0], { sid: "iso_s1", action: "pause" });
    assert.ok(host.querySelector(".isolated-pip-paused-badge"), "Paused badge must show");
    const countWhilePausedStart = frameCallCount;
    await new Promise(r => setTimeout(r, 220));
    assert.equal(frameCallCount, countWhilePausedStart, "Polling MUST stop while paused");

    // Resume -> calls controlSession('resume') and resumes polling
    frameMode = "normal_2";
    host.querySelector("[data-pip-pause-resume='true']").click();
    await flush(5);
    assert.deepEqual(controlCalls[1], { sid: "iso_s1", action: "resume" });
    assert.equal(host.querySelector(".isolated-pip-paused-badge"), null);
    assert.ok(frameCallCount > countWhilePausedStart, "Polling MUST resume after clicking Resume");
    assert.equal(host.querySelector("[data-pip-frame-img='true']").getAttribute("src"), "data:image/jpeg;base64,RlJBTUVfMg==");
    assert.equal(host.querySelector("[data-pip-last-action='true']").textContent, "type_text Q4 Budget");

    // Sensitive-window privacy shield (HTTP 403 sensitive_frame_shielded): MUST clear previous <img> immediately!
    frameMode = "shield_403";
    host.querySelector("[data-pip-refresh='true']").click();
    await flush(4);
    assert.equal(host.querySelector("[data-pip-frame-img='true']"), null, "403 shield MUST immediately clear stale <img>");
    const shield403 = host.querySelector("[data-pip-shield='true']");
    assert.ok(shield403, "Privacy shield overlay must render on 403");
    assert.ok(shield403.textContent.includes("当前位于敏感窗口，画中画预览已自动遮蔽"));

    // Leaving sensitive window restores live preview; then sensitive:true response ALSO clears <img> immediately!
    frameMode = "normal";
    host.querySelector("[data-pip-refresh='true']").click();
    await flush(4);
    assert.ok(host.querySelector("[data-pip-frame-img='true']"), "Leaving sensitive window restores live <img>");
    frameMode = "shield_flag";
    host.querySelector("[data-pip-refresh='true']").click();
    await flush(4);
    assert.equal(host.querySelector("[data-pip-frame-img='true']"), null, "sensitive:true MUST immediately clear stale <img>");
    assert.ok(host.querySelector("[data-pip-shield='true']").textContent.includes("当前位于敏感窗口，画中画预览已自动遮蔽"));

    // Document hidden pauses polling
    frameMode = "normal";
    dom.doc.visibilityState = "hidden";
    dom.doc.dispatchEvent(new dom.MiniEvent("visibilitychange"));
    await flush(3);
    const countWhileHidden = frameCallCount;
    await new Promise(r => setTimeout(r, 200));
    assert.equal(frameCallCount, countWhileHidden, "Polling MUST pause when document is hidden");
    dom.doc.visibilityState = "visible";
    dom.doc.dispatchEvent(new dom.MiniEvent("visibilitychange"));
    await flush(4);
    assert.ok(frameCallCount > countWhileHidden, "Polling MUST resume when document becomes visible");

    // Stop button calls stopSession and transitions to idle header
    host.querySelector("[data-pip-stop='true']").click();
    await flush(4);
    assert.deepEqual(stopCalls, ["iso_s1"]);
    assert.equal(host.querySelector("[data-pip-frame-img='true']"), null);
    assert.ok(host.querySelector("[data-pip-idle-title='true']").textContent.includes("隔离桌面监看（未启动）"));

    root.unmount();
    dom.doc.body.removeChild(host);
    assert.equal(dom.activeIntervals.size, 0, "All polling intervals MUST be cleaned up on unmount");
    console.log("  PASS  Active PiP render, pause/resume, height toggle, privacy shield, visibility & zero timer leaks");
  }

  // ── 3. Quick-launch & provider discovery (idle -> provider hints -> vm_rpc inputs -> 1-click start) ─
  {
    const startedPayloads = [];
    let activeSession = null;
    const host = dom.doc.createElement("div");
    dom.doc.body.appendChild(host);
    const root = ReactDOMClient.createRoot(host);
    root.render(
      React.createElement(
        uiLangMod.UiLanguageProvider,
        null,
        React.createElement(pipMod.IsolatedDesktopPipCard, {
          conversationId: "conv_launch",
          visible: true,
          pollIntervalMs: 0,
          statusPollIntervalMs: 0,
          fetchStatus: async () => ({
            ok: true,
            defaultProvider: "virtual_canvas",
            providers: makeProviders(),
            sessions: activeSession ? [activeSession] : [],
            activeSessionId: activeSession ? activeSession.sessionId : null,
          }),
          startSession: async req => {
            startedPayloads.push(req);
            if (req.bridgeUrl && req.bridgeUrl.includes("example.com")) {
              throw new clientMod.APIError(
                400,
                "non_loopback_bridge_rejected",
                "仅允许本机回环桥接地址（127.0.0.1 / localhost）",
              );
            }
            activeSession = makeSession({
              sessionId: "iso_vm_9",
              provider: req.provider || "virtual_canvas",
              providerLabel: req.provider === "vm_rpc" ? "本地 VM / 子会话" : "虚拟画布",
              resolution: req.resolution || "1280x800",
            });
            return { ok: true, sessionId: activeSession.sessionId, session: activeSession };
          },
          fetchFrame: async sid => ({
            ok: true,
            sessionId: sid,
            mime: "image/png",
            imageBase64: "Vk1fRlJBTUU=",
            width: 1280,
            height: 800,
            title: "VM Guest Session",
            lastActionLabel: "observe",
            sensitive: false,
          }),
        }),
      ),
    );
    await flush();

    // Collapsed idle header by default
    const headerToggle = host.querySelector("[data-pip-header-toggle='true']");
    assert.equal(headerToggle.getAttribute("aria-expanded"), "false");
    assert.ok(host.querySelector("[data-pip-idle-title='true']").textContent.includes("隔离桌面监看（未启动）"));
    assert.equal(host.querySelector("[data-pip-launch-body='true']"), null);

    // Expand to discover providers + setupHint on unavailable wsl_xvfb
    headerToggle.click();
    await flush(4);
    assert.ok(host.querySelector("[data-pip-launch-body='true']"), "Quick-launch body must expand");
    const wslRow = host.querySelector("[data-provider-id='wsl_xvfb']");
    assert.equal(wslRow.disabled, true, "Unavailable provider must be disabled");
    assert.ok(wslRow.textContent.includes("sudo apt install xvfb"), "Unavailable provider must show setupHint");

    // Select vm_rpc -> loopback bridgeUrl & bridgeToken inputs appear
    host.querySelector("[data-provider-id='vm_rpc']").click();
    await flush(3);
    const urlInput = host.querySelector("[data-pip-bridge-url='true']");
    const tokInput = host.querySelector("[data-pip-bridge-token='true']");
    assert.ok(urlInput && tokInput, "vm_rpc selection must reveal loopback bridge URL & token inputs");
    assert.equal(tokInput.type, "password", "Bridge token input must be password type");
    // Non-loopback rejection surfaces inline error cleanly before valid loopback launch
    setControlValue(urlInput, "http://evil.example.com:9000", dom);
    await flush(2);
    host.querySelector("[data-pip-start='true']").click();
    await flush(4);
    assert.ok(host.querySelector("[data-pip-error='true']").textContent.includes("回环"));

    setControlValue(urlInput, "http://127.0.0.1:19888", dom);
    setControlValue(tokInput, "loopback-secret-tok", dom);
    await flush(2);

    // Click "启动隔离桌面" -> starts session & renders live PiP
    const startBtn = host.querySelector("[data-pip-start='true']");
    assert.ok(startBtn.textContent.includes("启动隔离桌面"));
    startBtn.click();
    await flush(6);
    assert.equal(startedPayloads.length, 2);
    assert.equal(startedPayloads[1].provider, "vm_rpc");
    assert.equal(startedPayloads[1].bridgeUrl, "http://127.0.0.1:19888");
    assert.equal(startedPayloads[1].bridgeToken, "loopback-secret-tok");
    assert.equal(startedPayloads[1].conversationId, "conv_launch");
    assert.equal(host.querySelector("[data-pip-error='true']"), null);
    assert.ok(host.querySelector(".isolated-pip-provider-badge").textContent.includes("本地 VM / 子会话"));
    assert.equal(host.querySelector("[data-pip-frame-img='true']").getAttribute("src"), "data:image/png;base64,Vk1fRlJBTUU=");

    root.unmount();
    dom.doc.body.removeChild(host);
    assert.equal(dom.activeIntervals.size, 0);
    console.log("  PASS  Quick-launch provider discovery, setup hints, vm_rpc loopback inputs & 1-click launch");
  }

  // ── 4. BackgroundTasksDock recognizes `iso:` prefix alongside `win:`/`mac:` and shows `隔离桌面` badge ─
  {
    assert.equal(dockMod.isIsolatedDesktopTarget("iso:s1:main"), true);
    assert.equal(dockMod.isIsolatedDesktopTarget("win:1234"), false);
    assert.equal(dockMod.isIsolatedDesktopTarget("mac:5678"), false);
    assert.equal(dockMod.isIsolatedDesktopTarget("win:1234", { executionBackend: "isolated_desktop" }), true);

    dom.win.workbench.request = async req => {
      if (req.path.startsWith("/api/v2/desktop/waits")) {
        return {
          status: 200,
          body: {
            ok: true,
            waits: [],
            focus: {
              active: true,
              targetId: "iso:s1:main",
              title: "Isolated Sandbox Window",
              stage: "observing",
              overlayVisibility: "visible",
              hasPreview: false,
            },
          },
        };
      }
      return { status: 200, body: { ok: true } };
    };

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const host = dom.doc.createElement("div");
    dom.doc.body.appendChild(host);
    const root = ReactDOMClient.createRoot(host);
    root.render(
      React.createElement(
        QueryClientProvider,
        { client: qc },
        React.createElement(
          uiLangMod.UiLanguageProvider,
          null,
          React.createElement(
            uiMod.ToastProvider,
            null,
            React.createElement(dockMod.BackgroundTasksDock, {
              conversationId: "conv_iso_dock",
              runId: "run_1",
              active: true,
              events: [
                {
                  seq: 1,
                  run_id: "run_1",
                  act: "action",
                  role: "executor",
                  tool: "desktop_act",
                  action_id: "act_iso_1",
                  state: "running",
                  at: Date.now() / 1000,
                  args: { target_id: "iso:s1:main" },
                  desktopMeta: {
                    targetId: "iso:s1:main",
                    title: "Isolated Sandbox Window",
                    executionBackend: "isolated_desktop",
                    isolatedInput: true,
                    inputOccupied: false,
                  },
                },
              ],
            }),
          ),
        ),
      ),
    );
    await flush(8);

    // Header recognizes iso: focus alongside win:/mac: (monitor button + 隔离桌面 badge)
    assert.ok(host.querySelector(".bg-tasks-monitor-btn"), "iso: focus must be recognized alongside win:/mac:");
    assert.ok(host.querySelector(".bg-tasks-isolated-badge").textContent.includes("隔离桌面"));

    // Expand dock -> both focus card and task row show `隔离桌面` badge
    host.querySelector(".bg-tasks-dock-header").click();
    await flush(4);
    const isoBadges = host.querySelectorAll(".bg-tasks-isolated-badge");
    assert.ok(isoBadges.length >= 2, `Expected >= 2 隔离桌面 badges when expanded (got ${isoBadges.length})`);
    assert.ok(isoBadges.every(b => b.textContent.includes("隔离桌面")));

    root.unmount();
    qc.clear();
    dom.doc.body.removeChild(host);
    console.log("  PASS  BackgroundTasksDock recognizes iso: prefix and shows 隔离桌面 badge");
  }

  // ── 5. DesktopActivityCards shows `隔离桌面 · 不占主键鼠` pill for `iso:` or `isolatedInput` ─
  {
    const qc = new QueryClient();
    const renderCard = (events, pickerTargets) => {
      const host = dom.doc.createElement("div");
      dom.doc.body.appendChild(host);
      const root = ReactDOMClient.createRoot(host);
      const items = events.map((ev, idx) => ({
        id: `it_${idx}`,
        kind: "activity",
        text: ev.text || "click",
        event: ev,
      }));
      root.render(
        React.createElement(
          QueryClientProvider,
          { client: qc },
          React.createElement(
            uiLangMod.UiLanguageProvider,
            null,
            React.createElement(
              uiMod.ToastProvider,
              null,
              pickerTargets
                ? React.createElement(cardsMod.DesktopTargetPickerCard, { targets: pickerTargets })
                : React.createElement(cardsMod.DesktopReceiptCard, {
                    items,
                    active: false,
                    renderThought: () => null,
                    onEvidence: () => {},
                  }),
            ),
          ),
        ),
      );
      return {
        host,
        cleanup: () => {
          root.unmount();
          dom.doc.body.removeChild(host);
        },
      };
    };

    // 5a. iso: target -> 隔离桌面 · 不占主键鼠
    let view = renderCard([
      {
        tool: "desktop_act",
        state: "completed",
        action_id: "a1",
        desktopMeta: { targetId: "iso:s1:main", title: "Hidden Canvas", executionBackend: "isolated_desktop", isolatedInput: true, inputOccupied: false },
      },
    ]);
    await flush(3);
    assert.ok(view.host.querySelector(".desktop-isolated-pill").textContent.includes("隔离桌面 · 不占主键鼠"));
    view.cleanup();

    // 5b. isolatedInput: true without tab: -> 隔离桌面 · 不占主键鼠
    view = renderCard([
      {
        tool: "desktop_observe",
        state: "completed",
        action_id: "a2",
        desktopMeta: { title: "Virtual Session", isolatedInput: true, inputOccupied: false },
      },
    ]);
    await flush(3);
    assert.ok(view.host.querySelector(".desktop-isolated-pill").textContent.includes("隔离桌面 · 不占主键鼠"));
    view.cleanup();

    // 5c. tab: built-in browser keeps "独立键鼠 · 0干扰" (no regression)
    view = renderCard([
      {
        tool: "desktop_act",
        state: "completed",
        action_id: "a3",
        desktopMeta: { targetId: "tab:99", title: "Docs Tab", isolatedInput: true, inputOccupied: false },
      },
    ]);
    await flush(3);
    assert.equal(view.host.querySelector(".desktop-isolated-pill"), null);
    assert.ok(view.host.textContent.includes("独立键鼠 · 0干扰"));
    view.cleanup();

    // 5d. DesktopTargetPickerCard shows 隔离桌面 · 不占主键鼠 for iso: candidate
    view = renderCard([], [
      { targetId: "iso:s1:main", title: "Iso Editor", backend: "isolated_desktop", isolatedInput: true },
      { targetId: "win:42", title: "Host Editor", isolatedInput: false },
    ]);
    await flush(3);
    assert.ok(view.host.querySelector(".desktop-isolated-pill").textContent.includes("隔离桌面 · 不占主键鼠"));
    view.cleanup();
    qc.clear();
    console.log("  PASS  DesktopActivityCards shows 隔离桌面 · 不占主键鼠 pill for iso:/isolatedInput targets");
  }

  // ── 6. Wiring, line caps, pure LF on new files & ZERO hardcoded hex/rgb/hsl colors ─
  {
    const HEX_RE = /#[0-9a-fA-F]{3,8}\b/;
    const RGB_HSL_RE = /\b(?:rgba?|hsla?)\s*\(/i;

    const pipTsxPath = path.join(RENDERER_SRC, "IsolatedDesktopPipCard.tsx");
    const pipCssPath = path.join(RENDERER_SRC, "isolated-desktop-pip.css");
    const sidePanelPath = path.join(RENDERER_SRC, "home", "AgentHomeSidePanel.tsx");
    const dockPath = path.join(RENDERER_SRC, "BackgroundTasksDock.tsx");
    const cardsPath = path.join(RENDERER_SRC, "DesktopActivityCards.tsx");
    const clientPath = path.join(RENDERER_SRC, "client.ts");
    const selfPath = __filename;

    const pipTsx = fs.readFileSync(pipTsxPath, "utf8");
    const pipCss = fs.readFileSync(pipCssPath, "utf8");
    const sidePanelSrc = fs.readFileSync(sidePanelPath, "utf8");

    assert.ok(countLines(pipTsxPath) <= 600, `IsolatedDesktopPipCard.tsx must be <= 600L (got ${countLines(pipTsxPath)})`);
    assert.ok(countLines(pipCssPath) <= 250, `isolated-desktop-pip.css must be <= 250L (got ${countLines(pipCssPath)})`);
    assert.ok(countLines(sidePanelPath) <= 1000, `AgentHomeSidePanel.tsx must be <= 1000L (got ${countLines(sidePanelPath)})`);
    assert.ok(countLines(dockPath) <= 1450, `BackgroundTasksDock.tsx must be <= 1450L (got ${countLines(dockPath)})`);
    assert.ok(countLines(cardsPath) <= 1450, `DesktopActivityCards.tsx must be <= 1450L (got ${countLines(cardsPath)})`);
    assert.ok(countLines(clientPath) <= 1450, `client.ts must be <= 1450L (got ${countLines(clientPath)})`);
    assert.ok(countLines(selfPath) <= 1450, `test_m6_7_isolated_pip_ui.cjs must be <= 1450L (got ${countLines(selfPath)})`);

    // Pure LF check on all new files
    for (const f of [pipTsxPath, pipCssPath, selfPath]) {
      assert.equal(fs.readFileSync(f, "utf8").includes("\r"), false, `${path.basename(f)} must be pure LF`);
    }

    // Zero hardcoded hex/rgb/hsl colors in new TSX & CSS
    assert.equal(HEX_RE.test(pipTsx), false, "IsolatedDesktopPipCard.tsx must have 0 hardcoded hex colors");
    assert.equal(RGB_HSL_RE.test(pipTsx), false, "IsolatedDesktopPipCard.tsx must have 0 hardcoded rgb/hsl colors");
    assert.equal(HEX_RE.test(pipCss), false, "isolated-desktop-pip.css must have 0 hardcoded hex colors");
    assert.equal(RGB_HSL_RE.test(pipCss), false, "isolated-desktop-pip.css must have 0 hardcoded rgb/hsl colors");

    // AgentHomeSidePanel mounts IsolatedDesktopPipCard
    assert.ok(sidePanelSrc.includes("IsolatedDesktopPipCard"), "AgentHomeSidePanel.tsx must mount IsolatedDesktopPipCard");
    console.log(
      `  PASS  Hygiene & line caps: PipCard=${countLines(pipTsxPath)}L, CSS=${countLines(pipCssPath)}L, ` +
      `SidePanel=${countLines(sidePanelPath)}L, Dock=${countLines(dockPath)}L, Cards=${countLines(cardsPath)}L, ` +
      `client=${countLines(clientPath)}L (0 hardcoded colors, pure LF)`,
    );
  }

  console.log("test_m6_7_isolated_pip_ui.cjs: ALL PASSED");
}

runTests().catch(err => {
  console.error(err);
  process.exit(1);
});
