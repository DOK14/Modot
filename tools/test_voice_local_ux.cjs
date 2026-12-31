/**
 * Local-first Voice Dictation UX & Settings test suite (REQ-202612-011).
 *
 * Verifies:
 * 1. Electron Web Speech trap killed (never suggests/starts webkitSpeechRecognition in Electron).
 * 2. Browser SpeechRecognition hadErrorRef guard (onend never overwrites onerror).
 * 3. Complete backend & browser error classification + actionable Chinese/English notices.
 * 4. AnalyserNode live mic level meter + frontend silence gate (mic_silent).
 * 5. OS native basic fallback inserts text immediately + subtle non-blocking upgrade banner.
 * 6. Interaction fixes: starting lock + releasedWhileStartingRef (no stream leak / double-start),
 *    setPointerCapture + window pointerup (drag-off hold stops cleanly), onMouseDown preventDefault,
 *    click-to-toggle (<300ms) vs press-and-hold (>=300ms).
 * 7. Inline 1-click CN-mirror local model download + live progress polling + cancel in popover.
 * 8. VoiceSttSettings panel (status badges, download/progress/cancel/delete, mode selector,
 *    masked API key handling, custom STT & mirror URL save) + Settings.tsx wiring.
 * 9. client.ts voice endpoints (including Electron IPC POST delete alias vs HTTP DELETE)
 *    & voice-dictation.css zero hardcoded hex/rgb token audit.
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

function createMiniDom() {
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
      super(type, { bubbles: true, cancelable: true, ...init });
      this.button = init.button ?? 0;
      this.buttons = init.buttons ?? 0;
    }
  }

  class MiniPointerEvent extends MiniMouseEvent {
    constructor(type, init = {}) {
      super(type, init);
      this.pointerId = init.pointerId ?? 1;
      this.pointerType = init.pointerType ?? "mouse";
    }
  }

  class MiniEventTarget {
    constructor() { this._listeners = new Map(); }
    addEventListener(type, listener, options) {
      if (!listener) return;
      const capture = typeof options === "boolean" ? options : Boolean(options?.capture);
      const list = this._listeners.get(type) || [];
      if (!list.some(item => item.listener === listener && item.capture === capture)) {
        list.push({ listener, capture });
        this._listeners.set(type, list);
      }
    }
    removeEventListener(type, listener, options) {
      const capture = typeof options === "boolean" ? options : Boolean(options?.capture);
      const list = this._listeners.get(type);
      if (!list) return;
      const idx = list.findIndex(item => item.listener === listener && item.capture === capture);
      if (idx >= 0) list.splice(idx, 1);
    }
    _invoke(event, capture) {
      for (const entry of [...(this._listeners.get(event.type) || [])]) {
        if (entry.capture !== capture) continue;
        event.currentTarget = this;
        entry.listener.call(this, event);
      }
    }
    dispatchEvent(event) {
      event.target = this;
      const pathNodes = [];
      let cur = this;
      while (cur) {
        pathNodes.push(cur);
        cur = cur.parentNode || (cur.nodeType === 9 ? cur.defaultView : null);
      }
      for (let i = pathNodes.length - 1; i >= 1; i--) {
        pathNodes[i]._invoke(event, true);
        if (event.cancelBubble) return !event.defaultPrevented;
      }
      this._invoke(event, true);
      this._invoke(event, false);
      if (!event.cancelBubble && event.bubbles) {
        for (let i = 1; i < pathNodes.length; i++) {
          pathNodes[i]._invoke(event, false);
          if (event.cancelBubble) break;
        }
      }
      return !event.defaultPrevented;
    }
  }

  class MiniNode extends MiniEventTarget {
    constructor(nodeType, nodeName, ownerDocument) {
      super();
      this.nodeType = nodeType;
      this.nodeName = nodeName;
      this.ownerDocument = ownerDocument;
      this.parentNode = null;
      this.childNodes = [];
    }
    get firstChild() { return this.childNodes[0] ?? null; }
    get lastChild() { return this.childNodes[this.childNodes.length - 1] ?? null; }
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.childNodes.indexOf(this);
      return idx >= 0 && idx + 1 < this.parentNode.childNodes.length ? this.parentNode.childNodes[idx + 1] : null;
    }
    get parentElement() { return this.parentNode?.nodeType === 1 ? this.parentNode : null; }
    get isConnected() {
      let cur = this;
      while (cur) { if (cur.nodeType === 9) return true; cur = cur.parentNode; }
      return false;
    }
    get textContent() {
      if (this.nodeType === 3 || this.nodeType === 8) return this._data ?? "";
      return this.childNodes.map(c => c.textContent).join("");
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
      if (ref) {
        const idx = this.childNodes.indexOf(ref);
        if (idx >= 0) { this.childNodes.splice(idx, 0, child); return child; }
      }
      this.childNodes.push(child);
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
    get data() { return this._data; }
    set data(v) { this._data = String(v ?? ""); }
  }

  class MiniComment extends MiniNode {
    constructor(data, doc) { super(8, "#comment", doc); this._data = String(data ?? ""); }
  }

  function matchesSelector(el, sel) {
    if (!el || el.nodeType !== 1) return false;
    return sel.split(",").some(raw => {
      const part = raw.trim();
      const tokens = part.match(/(?:^[a-zA-Z0-9_-]+|#[a-zA-Z0-9_-]+|\.[a-zA-Z0-9_-]+|\[[^\]]+\])/g);
      if (!tokens || tokens.join("") !== part) return false;
      return tokens.every(tok => {
        if (tok.startsWith("#")) return el.id === tok.slice(1);
        if (tok.startsWith(".")) return (el.className || "").split(/\s+/).includes(tok.slice(1));
        if (tok.startsWith("[")) {
          const inner = tok.slice(1, -1);
          const eq = inner.indexOf("=");
          if (eq < 0) return el.hasAttribute(inner);
          const k = inner.slice(0, eq).trim();
          const v = inner.slice(eq + 1).trim().replace(/^["']|["']$/g, "");
          return el.getAttribute(k) === v;
        }
        return el.tagName === tok.toUpperCase();
      });
    });
  }

  class MiniElement extends MiniNode {
    constructor(tag, doc, ns = "http://www.w3.org/1999/xhtml") {
      super(1, tag.toUpperCase(), doc);
      this.tagName = this.nodeName;
      this.namespaceURI = ns;
      this._attrs = new Map();
      this.style = {};
      this.dataset = {};
      this.disabled = false;
      this.checked = false;
      this.selected = false;
      this.type = "";
      this.value = "";
      this._capturedPointers = new Set();
      this.capturedLog = [];
      this.releasedLog = [];
    }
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
      if (k === "value") this.value = s;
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
    setPointerCapture(pid) {
      this._capturedPointers.add(pid);
      this.capturedLog.push(pid);
    }
    hasPointerCapture(pid) { return this._capturedPointers.has(pid); }
    releasePointerCapture(pid) {
      this._capturedPointers.delete(pid);
      this.releasedLog.push(pid);
    }
    focus() { this.ownerDocument.activeElement = this; }
    blur() { if (this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = this.ownerDocument.body; }
    click() {
      if (this.disabled) return;
      this.dispatchEvent(new MiniMouseEvent("click", { bubbles: true, cancelable: true }));
    }
    querySelectorAll(sel) {
      const out = [];
      const walk = node => {
        for (const c of node.childNodes) {
          if (c.nodeType === 1) {
            if (matchesSelector(c, sel)) out.push(c);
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

  const win = new MiniEventTarget();
  const doc = new MiniDocument(win);
  win.document = doc;
  win.window = win;
  win.location = { protocol: "file:", href: "file:///index.html" };
  win.Event = MiniEvent;
  win.MouseEvent = MiniMouseEvent;
  win.PointerEvent = MiniPointerEvent;
  win.Node = MiniNode;
  class MiniIFrameElement extends MiniElement {}
  win.HTMLElement = MiniElement;
  win.HTMLInputElement = MiniElement;
  win.HTMLSelectElement = MiniElement;
  win.HTMLIFrameElement = MiniIFrameElement;
  win.HTMLTextAreaElement = MiniElement;
  win.HTMLButtonElement = MiniElement;
  win.SVGElement = MiniElement;
  win.getComputedStyle = () => ({ visibility: "visible", display: "block" });
  win.setTimeout = setTimeout;
  win.clearTimeout = clearTimeout;
  win.setInterval = setInterval;
  win.clearInterval = clearInterval;
  win.requestAnimationFrame = cb => setTimeout(() => cb(Date.now()), 0);
  win.cancelAnimationFrame = id => clearTimeout(id);
  win.navigator = { userAgent: "Mozilla/5.0 Electron/45.0.0 Chrome/134.0", languages: ["zh-CN"], mediaDevices: {} };
  win.workbench = {
    displayLanguage: async () => ({ preference: "zh-CN", locale: "zh-CN" }),
    request: async () => ({ status: 200, body: { ok: true } }),
    requestMicrophoneAccess: async () => ({ status: "granted", granted: true, platform: "win32" }),
  };

  return { win, doc, MiniEvent, MiniMouseEvent, MiniPointerEvent };
}

function createTsModuleLoader(globals) {
  const cache = new Map();
  function load(filePath) {
    const resolved = path.resolve(filePath);
    if (cache.has(resolved)) return cache.get(resolved).exports;
    if (resolved.endsWith(".css")) return {};
    const source = fs.readFileSync(resolved, "utf8");
    const transpiled = ts.transpileModule(source, {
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
        for (const cand of [base + ".tsx", base + ".ts", base + ".js", path.join(base, "index.ts"), path.join(base, "index.tsx"), base]) {
          if (fs.existsSync(cand) && fs.statSync(cand).isFile()) return load(cand);
        }
      }
      return rendererRequire(spec);
    };
    const sandbox = {
      exports: mod.exports,
      module: mod,
      require: localRequire,
      console,
      Date,
      Buffer,
      Blob,
      Uint8Array,
      Float32Array,
      TextEncoder,
      TextDecoder,
      URL,
      URLSearchParams,
      btoa: s => Buffer.from(s, "binary").toString("base64"),
      atob: s => Buffer.from(s, "base64").toString("binary"),
      crypto: { randomUUID: () => crypto.randomUUID(), subtle: crypto.webcrypto.subtle },
      setTimeout,
      clearTimeout,
      setInterval,
      clearInterval,
      ...globals,
    };
    Object.defineProperty(sandbox, "MediaRecorder", {
      get: () => globalThis.MediaRecorder,
      enumerable: true,
      configurable: true,
    });
    vm.runInNewContext(transpiled, sandbox, { filename: resolved });
    return mod.exports;
  }
  return { load };
}

async function flush(ticks = 6) {
  for (let i = 0; i < ticks; i++) {
    await new Promise(resolve => setTimeout(resolve, 12));
  }
}

function makeVoiceStatusFixture(overrides = {}) {
  const baseLocalModel = {
    id: "sense-voice-small-int8",
    name: "SenseVoiceSmall (int8)",
    estimatedMb: 220,
    installed: false,
    runtimeInstalled: false,
    modelInstalled: false,
    status: "not_installed",
    progress: 0,
    downloadedBytes: 0,
    totalBytes: 0,
    stage: "",
    activeMirror: "",
    error: "",
    installDir: "",
    diskBytes: 0,
    ...(overrides.localModel || {}),
  };
  return {
    ok: true,
    mode: "auto",
    activeTier: "os_native",
    activeEngine: "os_native_sapi",
    activeEngineLabel: "Windows SAPI (基础离线)",
    accuracyTier: "basic",
    ready: true,
    localModel: baseLocalModel,
    providers: [],
    osNative: {
      available: true,
      engine: "os_native_sapi",
      label: "Windows SAPI",
      accuracyTier: "basic",
      platform: "win32",
    },
    custom: {
      configured: false,
      source: "none",
      baseUrl: "",
      model: "",
      hasApiKey: false,
      apiKeyMasked: "",
      hasLocalCmd: false,
      mirrorUrl: "",
    },
    settings: {
      mode: "auto",
      baseUrl: "",
      model: "",
      hasApiKey: false,
      apiKeyMasked: "",
      mirrorUrl: "",
      language: "zh",
    },
    ...overrides,
    localModel: baseLocalModel,
  };
}

class FakeMediaRecorder {
  static isTypeSupported(mime) { return mime === "audio/webm;codecs=opus" || mime === "audio/webm"; }
  constructor(stream, opts = {}) {
    this.stream = stream;
    this.mimeType = opts.mimeType || "audio/webm";
    this.state = "inactive";
    this.ondataavailable = null;
    this.onstop = null;
    this.onerror = null;
  }
  start() { this.state = "recording"; }
  stop() {
    this.state = "inactive";
    if (this.ondataavailable) {
      this.ondataavailable({ data: new Blob([new Uint8Array([1, 2, 3, 4, 5, 6])], { type: this.mimeType }) });
    }
    if (this.onstop) this.onstop();
  }
}

function makeFakeAudioContext(sampleValue) {
  let closed = false;
  return {
    get closed() { return closed; },
    Ctor: class FakeAudioContext {
      createMediaStreamSource() {
        return { connect() {}, disconnect() {} };
      }
      createAnalyser() {
        return {
          fftSize: 1024,
          getFloatTimeDomainData(arr) {
            for (let i = 0; i < arr.length; i++) arr[i] = sampleValue;
          },
          disconnect() {},
        };
      }
      close() { closed = true; }
    },
  };
}

async function runTests() {
  const dom = createMiniDom();
  globalThis.window = dom.win;
  globalThis.document = dom.doc;
  Object.defineProperty(globalThis, "navigator", { value: dom.win.navigator, configurable: true, writable: true });
  globalThis.HTMLElement = dom.win.HTMLElement;
  globalThis.HTMLInputElement = dom.win.HTMLInputElement;
  globalThis.HTMLSelectElement = dom.win.HTMLSelectElement;
  globalThis.HTMLIFrameElement = dom.win.HTMLIFrameElement;
  globalThis.Node = dom.win.Node;
  globalThis.Event = dom.MiniEvent;
  globalThis.MouseEvent = dom.MiniMouseEvent;
  globalThis.PointerEvent = dom.MiniPointerEvent;
  globalThis.MediaRecorder = FakeMediaRecorder;

  const store = new Map();
  const localStorage = {
    getItem: k => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)); },
    removeItem: k => { store.delete(k); },
  };
  globalThis.localStorage = localStorage;

  const loader = createTsModuleLoader({
    window: dom.win,
    document: dom.doc,
    navigator: dom.win.navigator,
    localStorage,
    HTMLElement: dom.win.HTMLElement,
    Node: dom.win.Node,
    getComputedStyle: dom.win.getComputedStyle,
    queueMicrotask,
  });

  const React = rendererRequire("react");
  const ReactDOMClient = rendererRequire("react-dom/client");
  const clientMod = loader.load(path.join(RENDERER_SRC, "client.ts"));
  const dictMod = loader.load(path.join(RENDERER_SRC, "voiceDictation.ts"));
  const btnMod = loader.load(path.join(RENDERER_SRC, "VoiceDictationButton.tsx"));
  const settingsMod = loader.load(path.join(RENDERER_SRC, "VoiceSttSettings.tsx"));
  const uiLangMod = loader.load(path.join(RENDERER_SRC, "UiLanguage.tsx"));

  // ── 1. Electron detection & Web Speech prohibition ─────────────────────────
  {
    dom.win.webkitSpeechRecognition = class FakeWebkitSpeech {};
    assert.equal(dictMod.isElectronEnvironment(), true, "Electron UA + workbench must be detected");
    assert.equal(
      dictMod.getBrowserSpeechRecognitionCtor(),
      null,
      "Electron MUST NOT expose webkitSpeechRecognition ctor",
    );

    // Non-Electron browser still detects SpeechRecognition
    const savedUa = dom.win.navigator.userAgent;
    const savedWb = dom.win.workbench;
    dom.win.navigator.userAgent = "Mozilla/5.0 Chrome/134.0";
    dom.win.workbench = undefined;
    assert.equal(dictMod.isElectronEnvironment(), false);
    assert.ok(dictMod.getBrowserSpeechRecognitionCtor(), "Non-Electron browser retains Web Speech ctor");

    // Restore Electron env (even without Electron UA, preload workbench bridge still detects Electron)
    dom.win.workbench = savedWb;
    assert.equal(dictMod.isElectronEnvironment(), true, "preload workbench.requestMicrophoneAccess detects Electron");
    assert.equal(dictMod.getBrowserSpeechRecognitionCtor(), null);
    dom.win.navigator.userAgent = savedUa;
    delete dom.win.webkitSpeechRecognition;
  }

  // ── 2. Complete error classification & actionable notices ──────────────────
  {
    const cases = [
      [{ name: "NotAllowedError" }, "permission_denied"],
      [{ code: "permission_denied" }, "permission_denied"],
      [{ code: "not-allowed" }, "permission_denied"],
      [{ code: "service-not-allowed" }, "permission_denied"],
      [{ name: "NotFoundError" }, "no_device"],
      [{ code: "no_device" }, "no_device"],
      [{ code: "audio-capture" }, "no_device"],
      [new clientMod.APIError(400, "mic_silent", "silent"), "mic_silent"],
      [new clientMod.APIError(400, "recording_too_short", "short"), "recording_too_short"],
      [new clientMod.APIError(502, "stt_network_error", "net"), "stt_network_error"],
      [{ code: "network" }, "stt_network_error"],
      [new clientMod.APIError(504, "stt_timeout", "timeout"), "stt_timeout"],
      [new clientMod.APIError(502, "stt_auth_failed", "401"), "stt_auth_failed"],
      [new clientMod.APIError(429, "stt_rate_limited", "429"), "stt_rate_limited"],
      [new clientMod.APIError(502, "stt_upstream_error", "500"), "stt_upstream_error"],
      [new clientMod.APIError(409, "local_model_downloading", "busy"), "local_model_downloading"],
      [new clientMod.APIError(503, "stt_provider_not_configured", "none"), "stt_not_configured"],
      [new clientMod.APIError(400, "audio_decode_failed", "bad"), "audio_decode_failed"],
      [new clientMod.APIError(413, "audio_too_large", "big"), "audio_too_large"],
      [new clientMod.APIError(200, "empty_transcript", "empty"), "empty"],
    ];
    for (const [input, expected] of cases) {
      assert.equal(dictMod.classifyVoiceError(input), expected, `Expected ${expected} for ${JSON.stringify(input)}`);
    }

    const silentNotice = dictMod.buildVoiceNotice("mic_silent", { locale: "zh-CN" });
    assert.ok(silentNotice.message.includes("静音"), "mic_silent must explain muted mic");
    assert.ok(silentNotice.message.includes("独占"), "mic_silent must explain app exclusivity");

    const netNotice = dictMod.buildVoiceNotice("stt_network_error", { locale: "zh-CN" });
    assert.equal(netNotice.canDownloadLocalModel, true, "stt_network_error offers local offline model");
    assert.ok(netNotice.message.includes("网络"));

    const emptyNotice = dictMod.buildVoiceNotice("empty", { locale: "zh-CN" });
    assert.equal(emptyNotice.message, "已收到麦克风声音，但未识别出清晰文字，请靠近麦克风重试");

    const uncfgElectron = dictMod.buildVoiceNotice("stt_not_configured", { locale: "zh-CN" });
    assert.equal(uncfgElectron.canUseBrowserFallback, false, "Electron unconfigured never offers browser fallback");
    assert.equal(uncfgElectron.canDownloadLocalModel, true, "Electron unconfigured offers local download");

    // RMS pure math
    assert.equal(dictMod.computeRmsFromFloatSamples(new Float32Array([0, 0, 0, 0])), 0);
    assert.ok(Math.abs(dictMod.computeRmsFromFloatSamples(new Float32Array([0.5, -0.5, 0.5, -0.5])) - 0.5) < 1e-6);
    assert.equal(dictMod.computeRmsFromByteSamples(new Uint8Array([128, 128, 128, 128])), 0);
    assert.ok(dictMod.normalizeMicLevel(0.1) > 0.5);
  }

  // ── 3. Electron VoiceDictationButton: no Web Speech, inline download + progress + cancel ─
  {
    dom.win.webkitSpeechRecognition = class ShouldNeverBeUsed {
      start() { throw new Error("Electron MUST NEVER start webkitSpeechRecognition"); }
    };
    dom.win.navigator.mediaDevices = {
      getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }),
    };

    let pollCount = 0;
    let cancelCalled = 0;
    let downloadCalled = 0;
    const host = dom.doc.createElement("div");
    dom.doc.body.appendChild(host);
    const root = ReactDOMClient.createRoot(host);

    root.render(
      React.createElement(
        uiLangMod.UiLanguageProvider,
        null,
        React.createElement(btnMod.VoiceDictationButton, {
          language: "zh",
          onTranscript: () => {},
          downloadPollIntervalMs: 100,
          transcribe: async () => {
            throw new clientMod.APIError(503, "stt_provider_not_configured", "unconfigured", {
              canDownloadLocalModel: true,
            });
          },
          startLocalModelDownload: async () => {
            downloadCalled += 1;
            const lm = makeVoiceStatusFixture({
              localModel: {
                status: "downloading",
                progress: 42,
                stage: "model",
                downloadedBytes: 96 * 1024 * 1024,
                totalBytes: 220 * 1024 * 1024,
              },
            }).localModel;
            return { ok: true, started: true, alreadyInstalled: false, alreadyDownloading: false, localModel: lm, status: makeVoiceStatusFixture({ localModel: lm }) };
          },
          getStatus: async () => {
            pollCount += 1;
            return makeVoiceStatusFixture({
              localModel: {
                status: "downloading",
                progress: 42,
                stage: "model",
                downloadedBytes: 96 * 1024 * 1024,
                totalBytes: 220 * 1024 * 1024,
              },
            });
          },
          cancelLocalModelDownload: async () => {
            cancelCalled += 1;
            const st = makeVoiceStatusFixture({ localModel: { status: "not_installed", stage: "cancelled", progress: 0 } });
            return { ok: true, cancelled: true, localModel: st.localModel, status: st };
          },
        }),
      ),
    );
    await flush();

    const trigger = host.querySelector("[data-voice-trigger='true']");
    trigger.click();
    await flush();
    trigger.click();
    await flush();

    assert.ok(host.querySelector("[data-voice-notice='stt_not_configured']"), "Unconfigured notice must show");
    assert.equal(host.querySelector("[data-voice-browser-fallback='true']"), null, "Electron MUST NOT render browser speech fallback button");
    assert.ok(!host.textContent.includes("使用浏览器语音识别"), "Electron notice must NOT suggest browser speech");

    const dlBtn = host.querySelector("[data-voice-download-model='true']");
    assert.ok(dlBtn, "1-click local model download button must appear");
    dlBtn.click();
    await flush();

    assert.equal(downloadCalled, 1);
    const prog = host.querySelector("[data-voice-download-progress='true']");
    assert.ok(prog, "Inline download progress bar must render");
    assert.equal(prog.getAttribute("data-progress"), "42");
    assert.ok(prog.textContent.includes("42%"));
    assert.ok(pollCount >= 1);

    const cancelDl = host.querySelector("[data-voice-download-cancel='true']");
    assert.ok(cancelDl, "Cancel download button must render");
    cancelDl.click();
    await flush();
    assert.equal(cancelCalled, 1);
    assert.equal(host.querySelector("[data-voice-download-progress='true']"), null);

    delete dom.win.webkitSpeechRecognition;
    root.unmount();
    dom.doc.body.removeChild(host);
  }

  // ── 4. Non-Electron Browser Speech hadErrorRef guard (onend MUST NOT overwrite onerror) ──
  {
    const savedUa = dom.win.navigator.userAgent;
    const savedWb = dom.win.workbench;
    dom.win.navigator.userAgent = "Mozilla/5.0 Chrome/134.0";
    dom.win.workbench = {
      displayLanguage: async () => ({ preference: "zh-CN", locale: "zh-CN" }),
      request: async () => ({ status: 200, body: {} }),
    };

    class NetworkFailingSpeech {
      constructor() { this.onerror = null; this.onend = null; this.onresult = null; }
      start() {
        // Per Web Speech spec, Chromium fires onerror followed immediately by onend.
        if (this.onerror) this.onerror({ error: "network" });
        if (this.onend) this.onend();
      }
      stop() {}
      abort() {}
    }
    dom.win.SpeechRecognition = NetworkFailingSpeech;
    dom.win.navigator.mediaDevices = {
      getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }),
    };

    const host = dom.doc.createElement("div");
    dom.doc.body.appendChild(host);
    const root = ReactDOMClient.createRoot(host);
    root.render(
      React.createElement(
        uiLangMod.UiLanguageProvider,
        null,
        React.createElement(btnMod.VoiceDictationButton, {
          language: "zh",
          onTranscript: () => {},
          requestMicPermission: async () => ({ granted: true, status: "granted" }),
          transcribe: async () => {
            throw new clientMod.APIError(503, "stt_provider_not_configured", "none");
          },
        }),
      ),
    );
    await flush();

    const trigger = host.querySelector("[data-voice-trigger='true']");
    trigger.click();
    await flush();
    trigger.click();
    await flush();
    const browserBtn = host.querySelector("[data-voice-browser-fallback='true']");
    assert.ok(browserBtn, "Non-Electron browser env shows browser fallback");
    browserBtn.click();
    await flush();

    const netNotice = host.querySelector("[data-voice-notice='stt_network_error']");
    assert.ok(netNotice, "onend MUST NOT overwrite network onerror with empty notice");
    assert.ok(netNotice.textContent.includes("网络"), "Notice should clearly explain network error");

    delete dom.win.SpeechRecognition;
    dom.win.navigator.userAgent = savedUa;
    dom.win.workbench = savedWb;
    root.unmount();
    dom.doc.body.removeChild(host);
  }

  // ── 5. AnalyserNode live level meter + silence detection + basic OS fallback banner ──────
  {
    let transcribeCalls = 0;
    let capturedTranscript = "";
    dom.win.navigator.mediaDevices = {
      getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }),
    };

    // 5a. Digital silence detected on frontend -> mic_silent notice, ZERO transcribe uploads!
    const silentAudio = makeFakeAudioContext(0);
    dom.win.AudioContext = silentAudio.Ctor;

    const host = dom.doc.createElement("div");
    dom.doc.body.appendChild(host);
    const root = ReactDOMClient.createRoot(host);
    root.render(
      React.createElement(
        uiLangMod.UiLanguageProvider,
        null,
        React.createElement(btnMod.VoiceDictationButton, {
          language: "zh",
          onTranscript: text => { capturedTranscript += text; },
          transcribe: async () => {
            transcribeCalls += 1;
            return {
              ok: true,
              text: "检查路由配置",
              engine: "os_native_sapi",
              accuracyTier: "basic",
              fallbackNotice: { code: "os_native_basic_fallback", message: "basic", canDownloadLocalModel: true },
            };
          },
        }),
      ),
    );
    await flush();

    const trigger = host.querySelector("[data-voice-trigger='true']");
    trigger.click();
    await new Promise(r => setTimeout(r, 220)); // allow >= 3 analyser polls
    assert.ok(host.querySelector("[data-voice-level-meter='true']"), "Live level meter must render while recording");
    assert.equal(host.querySelector("[data-voice-level-meter='true']").getAttribute("data-level"), "0");
    trigger.click();
    await flush();
    assert.equal(transcribeCalls, 0, "Frontend digital silence must NOT upload empty audio");
    assert.ok(host.querySelector("[data-voice-notice='mic_silent']"), "mic_silent notice must appear");
    assert.equal(silentAudio.closed, true, "AudioContext must be closed on stop");

    // 5b. Loud speech -> non-zero meter + immediate transcript insert + subtle basic fallback banner
    const loudAudio = makeFakeAudioContext(0.25);
    dom.win.AudioContext = loudAudio.Ctor;
    trigger.click();
    await new Promise(r => setTimeout(r, 150));
    const meter = host.querySelector("[data-voice-level-meter='true']");
    assert.ok(meter && Number(meter.getAttribute("data-level")) > 50, "Live speech must animate level meter");
    trigger.click();
    await flush();
    assert.equal(transcribeCalls, 1);
    assert.equal(capturedTranscript, "检查路由配置", "Basic OS fallback must STILL insert text immediately");
    const fallbackBanner = host.querySelector("[data-voice-notice='fallback_basic']");
    assert.ok(fallbackBanner, "Subtle non-blocking basic fallback banner must show");
    assert.ok(fallbackBanner.querySelector("[data-voice-download-model='true']"), "Upgrade to SenseVoiceSmall button must show");

    delete dom.win.AudioContext;
    root.unmount();
    dom.doc.body.removeChild(host);
  }

  // ── 6. Gesture perfection: starting lock, releasedWhileStarting, drag-off capture, mousedown ─
  {
    let getUserMediaCount = 0;
    let leakedTracksStopped = 0;
    let resolveMedia = null;
    let transcribeCalls = 0;

    dom.win.navigator.mediaDevices = {
      getUserMedia: () => {
        getUserMediaCount += 1;
        return new Promise(resolve => {
          resolveMedia = () => resolve({
            getTracks: () => [{ stop: () => { leakedTracksStopped += 1; } }],
          });
        });
      },
    };

    const host = dom.doc.createElement("div");
    dom.doc.body.appendChild(host);
    const root = ReactDOMClient.createRoot(host);
    root.render(
      React.createElement(
        uiLangMod.UiLanguageProvider,
        null,
        React.createElement(btnMod.VoiceDictationButton, {
          language: "zh",
          onTranscript: () => {},
          transcribe: async () => { transcribeCalls += 1; return { ok: true, text: "hello" }; },
        }),
      ),
    );
    await flush();

    const trigger = host.querySelector("[data-voice-trigger='true']");

    // 6a. onMouseDown preventDefault preserves composer focus & caret
    const md = new dom.MiniMouseEvent("mousedown", { bubbles: true, cancelable: true });
    trigger.dispatchEvent(md);
    assert.equal(md.defaultPrevented, true, "mousedown MUST preventDefault to preserve composer focus");

    // 6b. Starting lock + double-start prevention + release while starting closes track cleanly!
    const realDateNow = Date.now;
    let fakeNow = 20_000;
    Date.now = () => fakeNow;
    try {
      trigger.dispatchEvent(new dom.MiniPointerEvent("pointerdown", { button: 0, pointerId: 7 }));
      await flush(2);
      assert.equal(trigger.getAttribute("data-state"), "starting", "State must lock to starting during async getUserMedia");
      assert.ok(trigger.capturedLog.includes(7), "setPointerCapture must be called on pointerdown");

      // Attempt double-start while starting -> ignored!
      trigger.dispatchEvent(new dom.MiniPointerEvent("pointerdown", { button: 0, pointerId: 8 }));
      trigger.click();
      await flush(2);
      assert.equal(getUserMediaCount, 1, "Double-click while starting must NOT call getUserMedia twice");

      // Release after >= 300ms while still starting (even dragged off onto window!)
      fakeNow += dictMod.HOLD_TO_TALK_THRESHOLD_MS + 50;
      dom.win.dispatchEvent(new dom.MiniPointerEvent("pointerup", { button: 0, pointerId: 7 }));
      assert.ok(trigger.releasedLog.includes(7), "releasePointerCapture must run on window pointerup");

      // Now getUserMedia resolves late -> stream must immediately stop and NOT start recording!
      resolveMedia();
      await flush();
      assert.equal(leakedTracksStopped, 1, "Late getUserMedia stream MUST be immediately stopped");
      assert.equal(trigger.getAttribute("data-state"), "idle");
      assert.ok(host.querySelector("[data-voice-notice='recording_too_short']"));

      // 6c. Drag-off hold: pointerdown on trigger, hold >= 300ms, pointerup on window -> stops & transcribes!
      dom.win.navigator.mediaDevices = {
        getUserMedia: async () => ({ getTracks: () => [{ stop: () => { leakedTracksStopped += 1; } }] }),
      };
      trigger.dispatchEvent(new dom.MiniPointerEvent("pointerdown", { button: 0, pointerId: 9 }));
      await flush();
      assert.equal(trigger.getAttribute("data-state"), "recording");
      fakeNow += dictMod.HOLD_TO_TALK_THRESHOLD_MS + 80;
      dom.win.dispatchEvent(new dom.MiniPointerEvent("pointerup", { button: 0, pointerId: 9 }));
      await flush();
      assert.equal(trigger.getAttribute("data-state"), "idle", "Window pointerup after hold stops recording even when dragged off button");
      assert.equal(transcribeCalls, 1);

      // 6d. Quick single-click (< 300ms) keeps recording open until second click!
      trigger.dispatchEvent(new dom.MiniPointerEvent("pointerdown", { button: 0, pointerId: 10 }));
      await flush();
      fakeNow += 80; // < 300ms
      trigger.dispatchEvent(new dom.MiniPointerEvent("pointerup", { button: 0, pointerId: 10 }));
      trigger.click(); // synthetic click immediately after pointerup
      await flush();
      assert.equal(trigger.getAttribute("data-state"), "recording", "Quick click (<300ms) stays recording in toggle mode");
      trigger.click(); // second click stops & transcribes
      await flush();
      assert.equal(trigger.getAttribute("data-state"), "idle");
      assert.equal(transcribeCalls, 2);
    } finally {
      Date.now = realDateNow;
    }

    root.unmount();
    dom.doc.body.removeChild(host);
  }

  // ── 7. VoiceSttSettings panel tests ────────────────────────────────────────
  {
    let currentStatus = makeVoiceStatusFixture({
      activeTier: "os_native",
      accuracyTier: "basic",
      providers: [
        {
          profileId: "p1",
          profileName: "SiliconFlow",
          providerId: "siliconflow",
          protocol: "openai_transcriptions",
          sttModel: "FunAudioLLM/SenseVoiceSmall",
          baseUrl: "https://api.siliconflow.cn/v1",
          supported: true,
          cachedUnsupported: false,
        },
      ],
      settings: {
        mode: "auto",
        baseUrl: "https://api.example.com/v1",
        model: "whisper-1",
        hasApiKey: true,
        apiKeyMasked: "sk-***9999",
        mirrorUrl: "",
        language: "zh",
      },
    });
    let savedPayloads = [];
    let deleteCount = 0;

    const host = dom.doc.createElement("div");
    dom.doc.body.appendChild(host);
    const root = ReactDOMClient.createRoot(host);
    root.render(
      React.createElement(
        uiLangMod.UiLanguageProvider,
        null,
        React.createElement(settingsMod.VoiceSttSettings, {
          pollIntervalMs: 100,
          loadStatus: async () => currentStatus,
          saveSettings: async payload => {
            savedPayloads.push(payload);
            currentStatus = makeVoiceStatusFixture({
              ...currentStatus,
              mode: payload.mode || currentStatus.mode,
              activeTier: payload.mode === "custom" ? "custom" : currentStatus.activeTier,
              settings: {
                ...currentStatus.settings,
                mode: payload.mode || currentStatus.settings.mode,
                baseUrl: payload.baseUrl ?? currentStatus.settings.baseUrl,
                model: payload.model ?? currentStatus.settings.model,
                mirrorUrl: payload.mirrorUrl ?? currentStatus.settings.mirrorUrl,
                hasApiKey: payload.clearApiKey ? false : Boolean(payload.apiKey || currentStatus.settings.hasApiKey),
                apiKeyMasked: payload.clearApiKey ? "" : "sk-***1234",
              },
            });
            return { ok: true, status: currentStatus };
          },
          startDownload: async () => {
            currentStatus = makeVoiceStatusFixture({
              ...currentStatus,
              localModel: {
                status: "downloading",
                progress: 65,
                stage: "model",
                downloadedBytes: 143 * 1024 * 1024,
                totalBytes: 220 * 1024 * 1024,
                activeMirror: "https://modelscope.cn",
              },
            });
            return { ok: true, started: true, alreadyInstalled: false, alreadyDownloading: false, localModel: currentStatus.localModel, status: currentStatus };
          },
          cancelDownload: async () => {
            currentStatus = makeVoiceStatusFixture({
              ...currentStatus,
              localModel: { status: "not_installed", progress: 0, stage: "cancelled" },
            });
            return { ok: true, cancelled: true, localModel: currentStatus.localModel, status: currentStatus };
          },
          deleteModel: async () => {
            deleteCount += 1;
            currentStatus = makeVoiceStatusFixture({
              ...currentStatus,
              activeTier: "os_native",
              localModel: { installed: false, status: "not_installed", progress: 0, diskBytes: 0 },
            });
            return { ok: true, deleted: true, localModel: currentStatus.localModel, status: currentStatus };
          },
        }),
      ),
    );
    await flush();

    assert.ok(host.querySelector("[data-voice-stt-settings='true']"), "VoiceSttSettings must render");
    assert.equal(host.querySelector("[data-voice-active-tier='os_native']").textContent.includes("系统原生"), true);
    const keyInput = host.querySelector("[data-voice-api-key='true']");
    assert.equal(keyInput.type, "password", "API Key input must be password type");
    assert.equal(keyInput.value, "", "API Key input must never prefill raw key");
    assert.ok(keyInput.getAttribute("placeholder").includes("sk-***9999"), "Masked key preview shown in placeholder");

    // 1-click download -> live progress -> cancel
    host.querySelector("[data-voice-settings-download='true']").click();
    await flush();
    const prog = host.querySelector("[data-voice-settings-progress='true']");
    assert.ok(prog, "Settings download progress bar must appear");
    assert.equal(prog.getAttribute("data-progress"), "65");
    host.querySelector("[data-voice-settings-cancel='true']").click();
    await flush();
    assert.equal(host.querySelector("[data-voice-settings-progress='true']"), null);

    // Simulate installed model -> Delete button works
    currentStatus = makeVoiceStatusFixture({
      ...currentStatus,
      activeTier: "local_neural",
      accuracyTier: "high",
      localModel: { installed: true, runtimeInstalled: true, modelInstalled: true, status: "installed", progress: 100, diskBytes: 230 * 1024 * 1024 },
    });
    host.querySelector("[data-voice-status-refresh='true']").click();
    await flush();
    assert.ok(host.querySelector("[data-voice-active-tier='local_neural']"), "Active tier badge updates to local_neural");
    const delBtn = host.querySelector("[data-voice-settings-delete='true']");
    assert.ok(delBtn, "Delete button appears when model installed");
    delBtn.click();
    await flush();
    assert.equal(deleteCount, 1, "Delete button invokes deleteModel");

    // Save settings preserves saved key when apiKey input left empty
    host.querySelector("[data-voice-save='true']").click();
    await flush();
    assert.equal(savedPayloads.length, 1);
    assert.equal(savedPayloads[0].baseUrl, "https://api.example.com/v1");
    assert.equal("apiKey" in savedPayloads[0], false, "Blank API key input must not overwrite saved key");

    // Change engine mode selector + verify clearApiKey toggle works
    const modeSel = host.querySelector("[data-voice-mode-select='true']");
    assert.ok(modeSel, "Engine mode select must render");
    assert.equal(modeSel.options.length, 5, "All 5 engine modes must be rendered");
    host.querySelector("[data-voice-clear-key='true']").click();
    await flush();
    host.querySelector("[data-voice-save='true']").click();
    await flush();
    assert.equal(savedPayloads.length, 2);
    assert.equal(savedPayloads[1].clearApiKey, true, "Clear API key toggle must send clearApiKey: true");

    root.unmount();
    dom.doc.body.removeChild(host);
  }

  // ── 8. client.ts endpoint wiring (IPC POST delete alias vs HTTP DELETE) & CSS token audit ─
  {
    const ipcCalls = [];
    dom.win.workbench.request = async req => {
      ipcCalls.push(req);
      return { status: 200, body: { ok: true, deleted: true, cancelled: true, started: true, status: makeVoiceStatusFixture(), localModel: makeVoiceStatusFixture().localModel } };
    };
    await clientMod.getVoiceStatus();
    await clientMod.saveVoiceSettings({ mode: "local_neural" });
    await clientMod.startVoiceLocalModelDownload("https://mirror.example/stt");
    await clientMod.cancelVoiceLocalModelDownload();
    await clientMod.deleteVoiceLocalModel();

    assert.equal(ipcCalls[0].path, "/api/v2/voice/status");
    assert.equal(ipcCalls[0].method, "GET");
    assert.equal(ipcCalls[1].path, "/api/v2/voice/settings");
    assert.equal(ipcCalls[1].method, "POST");
    assert.equal(ipcCalls[2].path, "/api/v2/voice/local-model/download");
    assert.equal(ipcCalls[2].body.mirrorUrl, "https://mirror.example/stt");
    assert.equal(ipcCalls[3].path, "/api/v2/voice/local-model/cancel");
    assert.equal(ipcCalls[4].path, "/api/v2/voice/local-model/delete", "IpcTransport uses POST delete alias compatible with bridge-v2.cjs");
    assert.equal(ipcCalls[4].method, "POST");

    // Non-IPC HTTP transport uses standard DELETE /api/v2/voice/local-model
    const httpCalls = [];
    clientMod.setWorkbenchTransport({
      async request(req) {
        httpCalls.push(req);
        return { status: 200, body: { ok: true, deleted: true, localModel: makeVoiceStatusFixture().localModel, status: makeVoiceStatusFixture() } };
      },
    });
    await clientMod.deleteVoiceLocalModel();
    assert.equal(httpCalls[0].path, "/api/v2/voice/local-model");
    assert.equal(httpCalls[0].method, "DELETE");
    clientMod.setWorkbenchTransport(new clientMod.IpcTransport());

    // CSS zero hardcoded hex/rgb/hsl color audit
    const cssText = fs.readFileSync(path.join(RENDERER_SRC, "voice-dictation.css"), "utf8");
    assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(cssText), false, "voice-dictation.css must contain ZERO hardcoded hex colors");
    assert.equal(/\b(?:rgba?|hsla?)\s*\(/i.test(cssText), false, "voice-dictation.css must contain ZERO hardcoded rgb/hsl colors");

    // Settings.tsx mounts VoiceSttSettings and stays within its line-limit baseline
    const settingsSrc = fs.readFileSync(path.join(RENDERER_SRC, "Settings.tsx"), "utf8");
    const lineBaseline = JSON.parse(fs.readFileSync(path.join(ROOT, "tools", "line_limit_baseline.json"), "utf8"));
    const maxSettingsLines = Number(lineBaseline?.grandfathered?.["desktop/renderer-v2/src/Settings.tsx"]) || 1590;
    assert.ok(settingsSrc.includes("VoiceSttSettings"), "Settings.tsx must mount VoiceSttSettings");
    assert.ok(settingsSrc.split(/\r?\n/).length <= maxSettingsLines, `Settings.tsx must stay <= ${maxSettingsLines} lines`);
  }

  console.log("Local-first Voice Dictation UX & Settings suite: ALL PASSED");
}

runTests().catch(err => {
  console.error(err);
  process.exit(1);
});
