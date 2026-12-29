/**
 * Batch 18 M7-1 (Voice Dictation) & M7-2 (First-Run Onboarding Wizard) Node CJS test suite.
 *
 * Verifies:
 * 1. Pure transcript cursor-merge & error classification (preserving mixed ZH/EN + filenames).
 * 2. Real React 19 VoiceDictationButton interactions: click-to-toggle, hold-to-talk, cancel,
 *    NotAllowedError / Electron denied graceful degradation (draft intact!), and 503
 *    stt_provider_not_configured fallback to browser SpeechRecognition.
 * 3. Pure 4-step onboarding state machine + real React 19 FirstRunOnboardingModal interactions
 *    (detect CLIs + refresh, one-click login, engine & permission tier with full-access guard,
 *    starter task run/fill, and skip).
 * 4. Electron media permission security boundary in desktop/main.js, bridge-v2.cjs, preload-v2.cjs.
 * 5. Exact ZH/EN key & placeholder parity in uiMessages.ts for all new M7-1/M7-2 keys.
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

// ── 1. Lightweight DOM for React 19 createRoot ───────────────────────────────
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

  class MiniKeyboardEvent extends MiniEvent {
    constructor(type, init = {}) {
      super(type, { bubbles: true, cancelable: true, ...init });
      this.key = init.key ?? "";
      this.isComposing = Boolean(init.isComposing);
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
    contains(other) {
      let cur = other;
      while (cur) { if (cur === this) return true; cur = cur.parentNode; }
      return false;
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
      this.type = "";
      this.value = "";
      this.tabIndex = -1;
    }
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
      if (k.startsWith("data-")) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        this.dataset[camel] = s;
      }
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
    focus() { this.ownerDocument.activeElement = this; }
    blur() { if (this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = this.ownerDocument.body; }
    getClientRects() { return [{ width: 100, height: 24, top: 0, left: 0 }]; }
    matches(sel) {
      if (sel === ":disabled") return Boolean(this.disabled);
      return matchesSelector(this, sel);
    }
    closest(sel) {
      let cur = this;
      while (cur && cur.nodeType === 1) {
        if (cur.matches(sel)) return cur;
        cur = cur.parentElement;
      }
      return null;
    }
    click() {
      if (this.disabled) return;
      if (this.tagName === "INPUT" && this.type === "checkbox") {
        this.checked = !this.checked;
        this.dispatchEvent(new MiniMouseEvent("click", { bubbles: true, cancelable: true }));
        this.dispatchEvent(new MiniEvent("change", { bubbles: true }));
        return;
      }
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
  win.Event = MiniEvent;
  win.MouseEvent = MiniMouseEvent;
  win.PointerEvent = MiniPointerEvent;
  win.KeyboardEvent = MiniKeyboardEvent;
  win.Node = MiniNode;
  class MiniIFrameElement extends MiniElement {}
  win.HTMLElement = MiniElement;
  win.HTMLInputElement = MiniElement;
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
  win.navigator = { userAgent: "node-test", languages: ["zh-CN"], mediaDevices: {} };
  win.workbench = {
    displayLanguage: async () => ({ preference: "zh-CN", locale: "zh-CN" }),
    request: async () => ({ status: 200, body: {} }),
  };

  return { win, doc, MiniEvent, MiniMouseEvent, MiniPointerEvent, MiniKeyboardEvent };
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
        for (const cand of [base + ".tsx", base + ".ts", base + ".js", base]) {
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
    await new Promise(resolve => setTimeout(resolve, 10));
  }
}

async function runTests() {
  // ── Part A: Pure voiceDictation.ts & onboardingWizardState.ts tests ────────
  const dom = createMiniDom();
  globalThis.window = dom.win;
  globalThis.document = dom.doc;
  Object.defineProperty(globalThis, "navigator", { value: dom.win.navigator, configurable: true, writable: true });
  globalThis.HTMLElement = dom.win.HTMLElement;
  globalThis.HTMLInputElement = dom.win.HTMLInputElement;
  globalThis.HTMLIFrameElement = dom.win.HTMLIFrameElement;
  globalThis.Node = dom.win.Node;
  globalThis.Event = dom.MiniEvent;
  globalThis.MouseEvent = dom.MiniMouseEvent;
  globalThis.PointerEvent = dom.MiniPointerEvent;
  globalThis.KeyboardEvent = dom.MiniKeyboardEvent;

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
  const voiceMod = loader.load(path.join(RENDERER_SRC, "VoiceDictationButton.tsx"));
  const onboardMod = loader.load(path.join(RENDERER_SRC, "FirstRunOnboardingModal.tsx"));
  const uiLangMod = loader.load(path.join(RENDERER_SRC, "UiLanguage.tsx"));
  const uiMessagesMod = loader.load(path.join(RENDERER_SRC, "uiMessages.ts"));

  // A1. Transcript merge preserves existing draft, cursor insertion, mixed ZH/EN & filenames
  {
    const m1 = voiceMod.mergeDictationTranscript("请先看看 server.py", "和 README.md 的路由", null);
    assert.equal(m1.text, "请先看看 server.py 和 README.md 的路由");
    assert.equal(m1.caret, m1.text.length);

    const m2 = voiceMod.mergeDictationTranscript("请检查 里的鉴权", "bin/server.py", { start: 3, end: 3 });
    assert.equal(m2.text, "请检查 bin/server.py 里的鉴权");
    assert.equal(m2.caret, "请检查 bin/server.py".length);

    const m3 = voiceMod.mergeDictationTranscript("Edit old.ts now", "VoiceDictationButton.tsx", { start: 5, end: 11 });
    assert.equal(m3.text, "Edit VoiceDictationButton.tsx now");

    const m4 = voiceMod.mergeDictationTranscript("保留原草稿 README.md", "   ", { start: 2, end: 2 });
    assert.equal(m4.text, "保留原草稿 README.md");

    assert.equal(voiceMod.formatDictationDuration(0), "0:00");
    assert.equal(voiceMod.formatDictationDuration(65), "1:05");

    assert.equal(voiceMod.classifyVoiceError({ name: "NotAllowedError" }), "permission_denied");
    assert.equal(voiceMod.classifyVoiceError({ name: "NotFoundError" }), "no_device");
    assert.equal(
      voiceMod.classifyVoiceError(new clientMod.APIError(503, "stt_provider_not_configured", "unconfigured")),
      "stt_not_configured",
    );
    assert.equal(
      voiceMod.classifyVoiceError(new clientMod.APIError(413, "audio_too_large", "too big")),
      "audio_too_large",
    );
  }

  // A2. Onboarding 4-step reducer & full-access confirmation guard
  {
    const sampleStatus = {
      ok: true,
      shouldShow: true,
      completed: false,
      skipped: false,
      completedAt: null,
      selectedEngine: null,
      selectedPermissionMode: null,
      conversationCount: 0,
      defaultEngine: { kind: "cli", engine: "codex", model: "gpt-5" },
      permissionMode: "ask",
      permissionRevision: 1,
      hasApiModel: true,
      mainApiModel: "gpt-4o",
      installedCount: 2,
      readyCount: 1,
      needsLoginCount: 1,
      engines: [
        { id: "codex", name: "Codex CLI", installed: true, enabled: true, authenticated: true, status: "ready", defaultModel: "gpt-5" },
        { id: "claude", name: "Claude Code", installed: true, enabled: true, authenticated: false, status: "needs_login", defaultModel: "claude-sonnet-4" },
        { id: "gemini", name: "Gemini CLI", installed: false, enabled: true, authenticated: null, status: "not_installed" },
      ],
      starterTasks: [
        { id: "workspace_tour", titleZh: "认识环境", titleEn: "Workspace tour", summaryZh: "概览", summaryEn: "Overview", promptZh: "概览工作区", promptEn: "Inspect workspace" },
        { id: "repo_health", titleZh: "体检项目", titleEn: "Repo health", summaryZh: "检查", summaryEn: "Check", promptZh: "检查仓库", promptEn: "Check repo" },
        { id: "quick_script", titleZh: "写小脚本", titleEn: "Quick script", summaryZh: "脚本", summaryEn: "Script", promptZh: "写脚本", promptEn: "Write script" },
      ],
    };

    let s = onboardMod.createInitialOnboardingState(sampleStatus);
    assert.equal(s.step, 0);
    assert.equal(s.selectedEngine.engine, "codex");
    s = onboardMod.onboardingWizardReducer(s, { type: "next" });
    assert.equal(s.step, 1);
    s = onboardMod.onboardingWizardReducer(s, { type: "next" });
    assert.equal(s.step, 2);
    // Selecting full without confirming must block advancing to step 3
    s = onboardMod.onboardingWizardReducer(s, { type: "selectPermission", mode: "full" });
    assert.equal(onboardMod.canAdvanceOnboardingStep(s), false);
    s = onboardMod.onboardingWizardReducer(s, { type: "next" });
    assert.equal(s.step, 2, "must not advance past step 2 without full-access confirmation");
    // Confirming allows advancing to step 3
    s = onboardMod.onboardingWizardReducer(s, { type: "setConfirmFullAccess", confirmed: true });
    assert.equal(onboardMod.canAdvanceOnboardingStep(s), true);
    s = onboardMod.onboardingWizardReducer(s, { type: "next" });
    assert.equal(s.step, 3);
    // Back returns to step 2
    s = onboardMod.onboardingWizardReducer(s, { type: "prev" });
    assert.equal(s.step, 2);
  }

  // ── Part B: Real React 19 VoiceDictationButton DOM tests ───────────────────
  {
    let trackStopped = 0;
    let transcribeCalls = [];
    class FakeMediaRecorder {
      static isTypeSupported(mime) { return mime === "audio/webm"; }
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
        if (this.ondataavailable) this.ondataavailable({ data: new Blob([new Uint8Array([1, 2, 3, 4])], { type: this.mimeType }) });
        if (this.onstop) this.onstop();
      }
    }
    globalThis.MediaRecorder = FakeMediaRecorder;
    dom.win.navigator.mediaDevices = {
      getUserMedia: async () => ({ getTracks: () => [{ stop: () => { trackStopped++; } }] }),
    };

    const host = dom.doc.createElement("div");
    dom.doc.body.appendChild(host);
    const root = ReactDOMClient.createRoot(host);
    let draft = "请检查 server.py";

    root.render(
      React.createElement(
        uiLangMod.UiLanguageProvider,
        null,
        React.createElement(voiceMod.VoiceDictationButton, {
          language: "zh",
          onTranscript: text => {
            draft = voiceMod.mergeDictationTranscript(draft, text, { start: draft.length, end: draft.length }).text;
          },
          requestMicPermission: async () => ({ granted: true, status: "granted" }),
          transcribe: async req => {
            transcribeCalls.push(req);
            return { ok: true, text: "和 README.md 的鉴权逻辑" };
          },
        }),
      ),
    );
    await flush();

    // B1. Click-to-toggle start -> stop -> transcribe -> draft cursor merge
    const trigger = host.querySelector("[data-voice-trigger='true']");
    assert.ok(trigger, "VoiceDictationButton trigger should render");
    trigger.click();
    await flush();
    assert.equal(trigger.getAttribute("data-state"), "recording");
    assert.ok(host.querySelector("[data-voice-cancel='true']"), "Cancel button visible while recording");

    trigger.click();
    await flush();
    assert.equal(trigger.getAttribute("data-state"), "idle");
    assert.equal(transcribeCalls.length, 1);
    assert.equal(draft, "请检查 server.py 和 README.md 的鉴权逻辑");
    assert.ok(trackStopped >= 1, "MediaStream tracks must be released");

    // B2. Hold-to-talk (pointerdown -> hold >= 350ms -> pointerup) stops & transcribes automatically
    const realDateNow = Date.now;
    let fakeNow = 10_000;
    Date.now = () => fakeNow;
    try {
      trigger.dispatchEvent(new dom.MiniPointerEvent("pointerdown", { button: 0, bubbles: true, cancelable: true }));
      await flush();
      assert.equal(trigger.getAttribute("data-state"), "recording", "pointerdown starts recording");
      fakeNow += voiceMod.HOLD_TO_TALK_THRESHOLD_MS + 60;
      trigger.dispatchEvent(new dom.MiniPointerEvent("pointerup", { button: 0, bubbles: true, cancelable: true }));
      await flush();
      assert.equal(trigger.getAttribute("data-state"), "idle", "pointerup after hold stops recording");
      assert.equal(transcribeCalls.length, 2, "hold-to-talk release triggers transcribe");
    } finally {
      Date.now = realDateNow;
    }

    // B3. Cancel while recording must NOT call transcribe or touch draft
    const draftBeforeCancel = draft;
    trigger.click();
    await flush();
    assert.equal(trigger.getAttribute("data-state"), "recording");
    host.querySelector("[data-voice-cancel='true']").click();
    await flush();
    assert.equal(trigger.getAttribute("data-state"), "idle");
    assert.equal(transcribeCalls.length, 2, "Cancelled recording must not call transcribe");
    assert.equal(draft, draftBeforeCancel, "Cancelled recording must not alter draft");

    // B4. Electron microphone IPC denied degrades gracefully without touching draft
    root.render(
      React.createElement(
        uiLangMod.UiLanguageProvider,
        null,
        React.createElement(voiceMod.VoiceDictationButton, {
          language: "zh",
          onTranscript: text => {
            draft = voiceMod.mergeDictationTranscript(draft, text, null).text;
          },
          requestMicPermission: async () => ({ granted: false, status: "denied" }),
          transcribe: async () => ({ ok: true, text: "never" }),
        }),
      ),
    );
    await flush();
    host.querySelector("[data-voice-trigger='true']").click();
    await flush();
    assert.ok(host.querySelector("[data-voice-notice='permission_denied']"), "Electron denied permission notice must appear");
    assert.equal(draft, draftBeforeCancel, "Electron denied must preserve draft");
    host.querySelector("[data-voice-notice-dismiss='true']").click();
    await flush();

    // B5. NotAllowedError graceful degradation: non-blocking dismissible notice, draft preserved!
    root.render(
      React.createElement(
        uiLangMod.UiLanguageProvider,
        null,
        React.createElement(voiceMod.VoiceDictationButton, {
          language: "zh",
          onTranscript: text => {
            draft = voiceMod.mergeDictationTranscript(draft, text, null).text;
          },
          requestMicPermission: async () => ({ granted: true, status: "granted" }),
          transcribe: async () => ({ ok: true, text: "never" }),
        }),
      ),
    );
    await flush();
    dom.win.navigator.mediaDevices = {
      getUserMedia: async () => {
        const err = new Error("Permission denied");
        err.name = "NotAllowedError";
        throw err;
      },
    };
    host.querySelector("[data-voice-trigger='true']").click();
    await flush();
    assert.equal(host.querySelector("[data-voice-trigger='true']").getAttribute("data-state"), "idle");
    const deniedNotice = host.querySelector("[data-voice-notice='permission_denied']");
    assert.ok(deniedNotice, "Permission denied notice must be shown");
    assert.equal(draft, draftBeforeCancel, "Permission denied must NOT clear draft");
    host.querySelector("[data-voice-notice-dismiss='true']").click();
    await flush();
    assert.equal(host.querySelector("[data-voice-notice]"), null, "Notice must be dismissible");

    // B4. Backend 503 stt_provider_not_configured + browser SpeechRecognition fallback!
    let speechStarted = false;
    class FakeSpeechRecognition {
      constructor() {
        this.lang = "";
        this.continuous = false;
        this.interimResults = false;
        this.onresult = null;
        this.onerror = null;
        this.onend = null;
      }
      start() {
        speechStarted = true;
      }
      stop() {
        if (this.onresult) {
          this.onresult({
            resultIndex: 0,
            results: [{ isFinal: true, 0: { transcript: "浏览器回退转写 client.ts" } }],
          });
        }
        if (this.onend) this.onend();
      }
      abort() { if (this.onend) this.onend(); }
    }
    dom.win.SpeechRecognition = FakeSpeechRecognition;
    dom.win.navigator.mediaDevices = {
      getUserMedia: async () => ({ getTracks: () => [{ stop: () => {} }] }),
    };
    root.render(
      React.createElement(
        uiLangMod.UiLanguageProvider,
        null,
        React.createElement(voiceMod.VoiceDictationButton, {
          language: "zh",
          onTranscript: text => {
            draft = voiceMod.mergeDictationTranscript(draft, text, null).text;
          },
          requestMicPermission: async () => ({ granted: true, status: "granted" }),
          transcribe: async () => {
            throw new clientMod.APIError(503, "stt_provider_not_configured", "STT unconfigured");
          },
        }),
      ),
    );
    await flush();
    const trigger2 = host.querySelector("[data-voice-trigger='true']");
    trigger2.click();
    await flush();
    trigger2.click();
    await flush();
    const uncfgNotice = host.querySelector("[data-voice-notice='stt_not_configured']");
    assert.ok(uncfgNotice, "503 stt_provider_not_configured notice must appear");
    assert.equal(draft, draftBeforeCancel, "503 error must preserve existing draft");
    const fallbackBtn = host.querySelector("[data-voice-browser-fallback='true']");
    assert.ok(fallbackBtn, "Browser SpeechRecognition fallback button should appear when API exists");
    fallbackBtn.click();
    await flush();
    assert.ok(speechStarted, "Clicking fallback button starts browser SpeechRecognition");
    trigger2.click(); // stop speech recognition
    await flush();
    assert.ok(draft.includes("浏览器回退转写 client.ts"), "Browser SpeechRecognition transcript merged into draft");
    assert.ok(draft.startsWith(draftBeforeCancel), "Existing draft preserved after fallback merge");

    delete dom.win.SpeechRecognition;
    root.unmount();
    dom.doc.body.removeChild(host);
  }

  // ── Part C: Real React 19 FirstRunOnboardingModal DOM tests ────────────────
  {
    const host = dom.doc.createElement("div");
    dom.doc.body.appendChild(host);
    const root = ReactDOMClient.createRoot(host);

    let refreshCount = 0;
    let loginCalls = [];
    let completedArgs = null;
    let skipCount = 0;

    const statusFixture = {
      ok: true,
      shouldShow: true,
      completed: false,
      skipped: false,
      completedAt: null,
      selectedEngine: null,
      selectedPermissionMode: null,
      conversationCount: 0,
      defaultEngine: { kind: "cli", engine: "codex", model: "gpt-5" },
      permissionMode: "ask",
      permissionRevision: 1,
      hasApiModel: true,
      mainApiModel: "gpt-4o",
      installedCount: 2,
      readyCount: 1,
      needsLoginCount: 1,
      engines: [
        { id: "codex", name: "Codex CLI", installed: true, enabled: true, authenticated: true, status: "ready", version: "0.99", defaultModel: "gpt-5" },
        { id: "claude", name: "Claude Code", installed: true, enabled: true, authenticated: false, status: "needs_login", version: "1.2", defaultModel: "claude-sonnet-4" },
        { id: "gemini", name: "Gemini CLI", installed: false, enabled: true, authenticated: null, status: "not_installed", installHint: "npm i -g @google/gemini-cli" },
      ],
      starterTasks: [
        { id: "workspace_tour", titleZh: "认识当前工作环境", titleEn: "Inspect workspace", summaryZh: "快速概览", summaryEn: "Overview", promptZh: "请概览当前目录", promptEn: "Inspect cwd" },
        { id: "repo_health", titleZh: "体检项目改动与风险", titleEn: "Review risks", summaryZh: "检查风险", summaryEn: "Risks", promptZh: "请检查风险", promptEn: "Check risks" },
        { id: "quick_script", titleZh: "写一个可验证的小工具", titleEn: "Quick script", summaryZh: "写脚本", summaryEn: "Script", promptZh: "请写一个小脚本", promptEn: "Write script" },
      ],
    };

    root.render(
      React.createElement(
        uiLangMod.UiLanguageProvider,
        null,
        React.createElement(onboardMod.FirstRunOnboardingModal, {
          open: true,
          status: statusFixture,
          onRefresh: async () => { refreshCount++; },
          onLoginEngine: async id => { loginCalls.push(id); return { ok: true, notice: "Launched login" }; },
          onComplete: async (payload, launch) => { completedArgs = { payload, launch }; },
          onSkip: async () => { skipCount++; },
        }),
      ),
    );
    await flush();

    // Step 1: Detect CLIs + refresh
    assert.ok(host.querySelector("[data-onboarding-panel='detect']"));
    assert.ok(host.querySelector("[data-engine-id='codex'][data-engine-status='ready']"));
    assert.ok(host.querySelector("[data-engine-id='claude'][data-engine-status='needs_login']"));
    assert.ok(host.querySelector("[data-engine-id='gemini'][data-engine-status='not_installed']"));
    host.querySelector("[data-onboarding-refresh='true']").click();
    await flush();
    assert.equal(refreshCount, 1);

    // Step 2: One-click login
    host.querySelector("[data-onboarding-next='true']").click();
    await flush();
    assert.ok(host.querySelector("[data-onboarding-panel='login']"));
    host.querySelector("[data-login-trigger='claude']").click();
    await flush();
    assert.deepEqual(loginCalls, ["claude"]);

    // Step 3: Default engine & permission tier + full access confirmation guard
    host.querySelector("[data-onboarding-next='true']").click();
    await flush();
    assert.ok(host.querySelector("[data-onboarding-panel='preferences']"));
    host.querySelector("[data-engine-choice='codex']").click();
    host.querySelector("[data-perm-choice='full']").click();
    await flush();
    assert.equal(host.querySelector("[data-onboarding-next='true']").disabled, true, "Next disabled until full-access checkbox confirmed");
    host.querySelector("[data-perm-choice='auto']").click();
    await flush();
    assert.equal(host.querySelector("[data-onboarding-next='true']").disabled, false);

    // Step 4: Starter tasks -> Run now
    host.querySelector("[data-onboarding-next='true']").click();
    await flush();
    assert.ok(host.querySelector("[data-onboarding-panel='starter']"));
    assert.equal(host.querySelectorAll("[data-starter-task]").length, 3);
    host.querySelector("[data-starter-run='workspace_tour']").click();
    await flush();
    assert.ok(completedArgs, "onComplete should be called");
    assert.equal(completedArgs.payload.completed, true);
    assert.equal(completedArgs.payload.skipped, false);
    assert.equal(completedArgs.payload.selectedEngine.engine, "codex");
    assert.equal(completedArgs.payload.selectedPermissionMode, "auto");
    assert.equal(completedArgs.launch.prompt, "请概览当前目录");
    assert.equal(completedArgs.launch.autoSend, true);

    // Skip button works cleanly
    host.querySelector("[data-onboarding-skip='true']").click();
    await flush();
    assert.equal(skipCount, 1);

    root.unmount();
    dom.doc.body.removeChild(host);
  }

  // ── Part D: Electron microphone permission security audit ──────────────────
  {
    const mainJs = fs.readFileSync(path.join(ROOT, "desktop", "main.js"), "utf8");
    const bridgeJs = fs.readFileSync(path.join(ROOT, "desktop", "bridge-v2.cjs"), "utf8");
    const preloadJs = fs.readFileSync(path.join(ROOT, "desktop", "preload-v2.cjs"), "utf8");

    assert.ok(mainJs.includes("setPermissionCheckHandler"), "main.js must install setPermissionCheckHandler");
    assert.ok(mainJs.includes("setPermissionRequestHandler"), "main.js must install setPermissionRequestHandler");
    assert.ok(mainJs.includes("isLocalModotRendererUrl"), "main.js must restrict permission to local Modot renderer origin");
    assert.ok(mainJs.includes("askForMediaAccess('microphone')"), "main.js must support macOS askForMediaAccess('microphone')");
    assert.ok(bridgeJs.includes("workbench:request-microphone-access"), "bridge-v2.cjs must expose microphone IPC");
    assert.ok(bridgeJs.includes("/api/v2/voice/transcribe"), "bridge-v2.cjs must handle voice transcribe payload ceiling");
    assert.ok(preloadJs.includes("requestMicrophoneAccess"), "preload-v2.cjs must expose requestMicrophoneAccess");

    // Extract and directly execute isLocalModotRendererUrl, isAudioMediaPermission, and isAllowedLocalUiPermission
    const helperMatch = mainJs.match(
      /function isLocalModotRendererUrl[\s\S]*?function isAllowedLocalUiPermission[\s\S]*?\n\}/,
    );
    assert.ok(helperMatch, "Expected permission helper functions in desktop/main.js");
    const sandbox = {
      URL,
      path,
      process,
      require,
      __dirname: path.join(ROOT, "desktop"),
    };
    vm.runInNewContext(helperMatch[0], sandbox);
    const localRendererUrl = require("node:url").pathToFileURL(
      path.join(ROOT, "desktop", "renderer-v2", "dist", "index.html"),
    ).href;
    assert.equal(sandbox.isLocalModotRendererUrl(localRendererUrl), true, "Local Modot renderer must be allowed");
    assert.equal(sandbox.isLocalModotRendererUrl("https://evil.example/"), false, "Remote HTTPS origin must be rejected");
    assert.equal(sandbox.isLocalModotRendererUrl("http://127.0.0.1:8080/"), false, "Arbitrary HTTP origin must be rejected");
    assert.equal(sandbox.isLocalModotRendererUrl("file:///tmp/other.html"), false, "Other local file must be rejected");
    assert.equal(sandbox.isAudioMediaPermission("audioCapture", {}), true);
    assert.equal(sandbox.isAudioMediaPermission("media", { mediaTypes: ["audio"] }), true);
    assert.equal(sandbox.isAudioMediaPermission("media", { mediaType: "audio" }), true);
    assert.equal(sandbox.isAudioMediaPermission("media", {}), false, "Ambiguous media request without audio type must be denied");
    assert.equal(sandbox.isAudioMediaPermission("media", { mediaTypes: [] }), false, "Empty mediaTypes must be denied");
    assert.equal(sandbox.isAudioMediaPermission("media", { mediaType: "video" }), false, "Video mediaType must be denied");
    assert.equal(sandbox.isAudioMediaPermission("media", { mediaTypes: ["video"] }), false, "Camera/video must NOT be granted");
    assert.equal(sandbox.isAudioMediaPermission("media", { mediaTypes: ["audio", "video"] }), false, "Mixed audio+video must NOT be granted");
    assert.equal(sandbox.isAudioMediaPermission("geolocation", {}), false, "Unrelated permission must NOT be granted");
    assert.equal(sandbox.isAllowedLocalUiPermission("clipboard-sanitized-write"), true, "Clipboard write must remain allowed for local main window");
    assert.equal(sandbox.isAllowedLocalUiPermission("clipboard-read"), true, "Clipboard read must remain allowed for local main window");
    assert.equal(sandbox.isAllowedLocalUiPermission("fullscreen"), true, "Fullscreen must remain allowed for local main window");
    assert.equal(sandbox.isAllowedLocalUiPermission("notifications"), false, "Notifications must not be broadly allowed");
    assert.equal(sandbox.isAllowedLocalUiPermission("geolocation"), false, "Geolocation must not be allowed");
    assert.equal(sandbox.isAllowedLocalUiPermission("media"), false, "Media must go through explicit audio-only check");
  }

  // ── Part E: uiMessages.ts ZH/EN key & placeholder parity for M7-1/M7-2 ─────
  {
    const english = uiMessagesMod.english;
    const newFiles = [
      "VoiceDictationButton.tsx",
      "FirstRunOnboardingModal.tsx",
    ];
    const usedKeys = new Set([
      "快速上手引导",
      "打开首启引导",
      "打开首次启动设置与上手向导",
    ]);
    for (const fname of newFiles) {
      const src = fs.readFileSync(path.join(RENDERER_SRC, fname), "utf8");
      for (const m of src.matchAll(/\bt\(\s*"([^"]+)"/g)) {
        usedKeys.add(m[1]);
      }
    }
    assert.ok(usedKeys.size >= 40, `Expected >=40 localized keys in M7-1/M7-2, found ${usedKeys.size}`);
    const placeholderSet = s => [...String(s).matchAll(/\{(\w+)\}/g)].map(m => m[1]).sort();
    for (const key of usedKeys) {
      assert.ok(Object.hasOwn(english, key), `Missing English translation in uiMessages.ts for key: ${key}`);
      const enVal = english[key];
      assert.equal(typeof enVal, "string");
      assert.ok(enVal.trim().length > 0, `Empty English translation for key: ${key}`);
      assert.deepEqual(
        placeholderSet(enVal),
        placeholderSet(key),
        `Placeholder mismatch for key "${key}" -> "${enVal}"`,
      );
    }
  }

  console.log("Batch 18 M7-1 (Voice Dictation) & M7-2 (First-Run Onboarding) Node CJS suite: ALL PASSED");
}

runTests().catch(err => {
  console.error(err);
  process.exit(1);
});
