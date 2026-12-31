/**
 * Scheduled-task frontend UX & permission contract regression suite.
 *
 * Mounts real React 19 + @tanstack/react-query components (`PermissionReview.tsx`
 * and `ScheduledTasks.tsx`) in a lightweight Node DOM and verifies:
 * 1. Approval card preserves ordinary-session write/execute (never silently zeroes),
 *    renders write/execute checkboxes unconditionally, exposes interactive enabled
 *    and workingDirectory overrides, and lists installed CLI engines (`cli:<id>`).
 * 2. ScheduledTasks form sends `enabled` in SavePlan, renders paused banners & badges,
 *    fixes opened-folder primary-root write/execute deadlock, preserves write/execute
 *    across location changes, inherits profile.mode & persists `independent`, supports
 *    workingDirectory picker, unlocks idle target re-binding (while locking active runs),
 *    and uses `planPath(current.id)` in actions.
 * 3. Line limits (<= 1,500L) and CSS/color hygiene (0 hardcoded hex/rgb colors, narrow
 *    viewport paused visibility preserved).
 */
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const { createRequire } = require("node:module");
const path = require("node:path");
const vm = require("node:vm");
const webCrypto = globalThis.crypto;

const ROOT = path.resolve(__dirname, "..");
const RENDERER_DIR = path.join(ROOT, "desktop", "renderer-v2");
const RENDERER_SRC = path.join(RENDERER_DIR, "src");
const rendererRequire = createRequire(path.join(RENDERER_DIR, "package.json"));
const ts = rendererRequire("typescript");

function createMiniDom(locale = "zh-CN") {
  class MiniEvent {
    constructor(type, init = {}) {
      this.type = String(type);
      this.bubbles = Boolean(init.bubbles);
      this.cancelable = Boolean(init.cancelable);
      this.defaultPrevented = false;
      this.cancelBubble = false;
      this._stopImmediate = false;
      this.target = null;
      this.currentTarget = null;
      this.eventPhase = 0;
      Object.assign(this, init);
    }
    preventDefault() {
      if (this.cancelable) this.defaultPrevented = true;
    }
    stopPropagation() {
      this.cancelBubble = true;
    }
    stopImmediatePropagation() {
      this.cancelBubble = true;
      this._stopImmediate = true;
    }
  }
  class MiniMouseEvent extends MiniEvent {
    constructor(type, init = {}) {
      super(type, { bubbles: true, cancelable: true, button: 0, ...init });
    }
  }
  class MiniEventTarget {
    constructor() {
      this._listeners = new Map();
    }
    addEventListener(type, listener, opts) {
      if (!listener) return;
      const cap = typeof opts === "boolean" ? opts : Boolean(opts?.capture);
      const arr = this._listeners.get(type) || [];
      if (!arr.some(e => e.listener === listener && e.cap === cap)) {
        arr.push({ listener, cap });
        this._listeners.set(type, arr);
      }
    }
    removeEventListener(type, listener, opts) {
      const cap = typeof opts === "boolean" ? opts : Boolean(opts?.capture);
      const arr = this._listeners.get(type);
      if (!arr) return;
      const idx = arr.findIndex(e => e.listener === listener && e.cap === cap);
      if (idx >= 0) arr.splice(idx, 1);
    }
    _fire(ev, cap) {
      for (const e of [...(this._listeners.get(ev.type) || [])]) {
        if (e.cap === cap) {
          ev.currentTarget = this;
          e.listener.call(this, ev);
          if (ev._stopImmediate) break;
        }
      }
    }
    dispatchEvent(ev) {
      ev.target = this;
      const chain = [];
      for (let cur = this; cur; cur = cur.parentNode || (cur.nodeType === 9 ? cur.defaultView : null)) {
        chain.push(cur);
      }
      ev.eventPhase = 1;
      for (let i = chain.length - 1; i >= 1; i--) {
        chain[i]._fire(ev, true);
        if (ev.cancelBubble) return !ev.defaultPrevented;
      }
      ev.eventPhase = 2;
      this._fire(ev, true);
      if (!ev._stopImmediate) this._fire(ev, false);
      if (ev.cancelBubble || !ev.bubbles) return !ev.defaultPrevented;
      ev.eventPhase = 3;
      for (let i = 1; i < chain.length; i++) {
        chain[i]._fire(ev, false);
        if (ev.cancelBubble) break;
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
    get parentElement() {
      return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null;
    }
    get firstChild() { return this.childNodes[0] ?? null; }
    get lastChild() { return this.childNodes[this.childNodes.length - 1] ?? null; }
    get nextSibling() {
      const a = this.parentNode?.childNodes;
      const i = a ? a.indexOf(this) : -1;
      return i >= 0 && i + 1 < a.length ? a[i + 1] : null;
    }
    get isConnected() {
      for (let cur = this; cur; cur = cur.parentNode) if (cur.nodeType === 9) return true;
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
    contains(other) {
      for (let cur = other; cur; cur = cur.parentNode) if (cur === this) return true;
      return false;
    }
    appendChild(c) { return this.insertBefore(c, null); }
    insertBefore(c, ref) {
      if (c.parentNode) c.parentNode.removeChild(c);
      c.parentNode = this;
      const i = ref ? this.childNodes.indexOf(ref) : -1;
      if (i >= 0) this.childNodes.splice(i, 0, c);
      else this.childNodes.push(c);
      return c;
    }
    removeChild(c) {
      const i = this.childNodes.indexOf(c);
      if (i >= 0) { this.childNodes.splice(i, 1); c.parentNode = null; }
      return c;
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
  function matchesSimple(el, part) {
    if (!el || el.nodeType !== 1) return false;
    const toks = part.match(/(?:^[a-zA-Z0-9_-]+|#[a-zA-Z0-9_-]+|\.[a-zA-Z0-9_-]+|\[[^\]]+\])/g);
    return Boolean(toks && toks.join("") === part && toks.every(tok => {
      if (tok.startsWith("#")) return el.id === tok.slice(1);
      if (tok.startsWith(".")) return (el.className || "").split(/\s+/).includes(tok.slice(1));
      if (tok.startsWith("[")) {
        const inner = tok.slice(1, -1), eq = inner.indexOf("=");
        if (eq < 0) return el.hasAttribute(inner);
        const name = inner.slice(0, eq).trim();
        const val = inner.slice(eq + 1).trim().replace(/^["']|["']$/g, "");
        return el.getAttribute(name) === val;
      }
      return el.tagName === tok.toUpperCase();
    }));
  }
  function matches(el, sel) {
    if (!el || el.nodeType !== 1) return false;
    return sel.split(",").some(raw => {
      const parts = raw.trim().split(/\s+/).filter(Boolean);
      if (!parts.length || !matchesSimple(el, parts[parts.length - 1])) return false;
      let cur = el.parentElement;
      for (let i = parts.length - 2; i >= 0; i--) {
        while (cur && !matchesSimple(cur, parts[i])) cur = cur.parentElement;
        if (!cur) return false;
        cur = cur.parentElement;
      }
      return true;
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
      this._disabled = false;
      this.hidden = false;
      this.tabIndex = -1;
    }
    get id() { return this._attrs.get("id") ?? ""; }
    set id(v) { this.setAttribute("id", v); }
    get className() { return this._attrs.get("class") ?? ""; }
    set className(v) { this.setAttribute("class", v); }
    get disabled() { return this._disabled; }
    set disabled(v) {
      this._disabled = Boolean(v);
      if (this._disabled) this._attrs.set("disabled", "");
      else this._attrs.delete("disabled");
    }
    get type() { return this._attrs.get("type") ?? ""; }
    set type(v) { this._attrs.set("type", String(v ?? "")); }
    get children() { return this.childNodes.filter(c => c.nodeType === 1); }
    setAttribute(n, v) {
      const k = String(n).toLowerCase();
      const s = String(v);
      this._attrs.set(k, s);
      if (k === "disabled") this._disabled = true;
      if (k === "hidden") this.hidden = true;
      if (k.startsWith("data-")) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        this.dataset[camel] = s;
      }
    }
    getAttribute(n) {
      const k = String(n).toLowerCase();
      return this._attrs.has(k) ? this._attrs.get(k) : null;
    }
    hasAttribute(n) { return this._attrs.has(String(n).toLowerCase()); }
    removeAttribute(n) {
      const k = String(n).toLowerCase();
      this._attrs.delete(k);
      if (k === "disabled") this._disabled = false;
      if (k === "hidden") this.hidden = false;
    }
    closest(sel) {
      for (let cur = this; cur && cur.nodeType === 1; cur = cur.parentElement) {
        if (matches(cur, sel)) return cur;
      }
      return null;
    }
    focus() { if (this.ownerDocument) this.ownerDocument.activeElement = this; }
    blur() {}
    click() {
      if (this.disabled || this.closest("fieldset[disabled]")) return;
      if (this.tagName === "INPUT" && this.type === "checkbox") {
        const desc = Object.getOwnPropertyDescriptor(MiniHTMLInputElement.prototype, "checked");
        desc.set.call(this, !this.checked);
      }
      const ev = new MiniMouseEvent("click", { bubbles: true, cancelable: true });
      this.dispatchEvent(ev);
      if (!ev.defaultPrevented && this.tagName === "BUTTON" && (this.type === "submit" || !this.type)) {
        const form = this.closest("form");
        if (form) form.dispatchEvent(new MiniEvent("submit", { bubbles: true, cancelable: true }));
      }
    }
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
  class MiniHTMLElement extends MiniElement {}
  for (const p of ["oninput", "onchange", "onclick", "onsubmit", "onfocus", "onblur", "ontoggle"]) {
    MiniHTMLElement.prototype[p] = null;
  }
  class MiniHTMLInputElement extends MiniHTMLElement {
    constructor(doc) {
      super("input", doc);
      this._value = "";
      this._checked = false;
      this.defaultValue = "";
      this.defaultChecked = false;
    }
    get type() { return this._attrs.get("type") || "text"; }
    set type(v) { this._attrs.set("type", String(v ?? "")); }
  }
  Object.defineProperty(MiniHTMLInputElement.prototype, "value", {
    configurable: true, enumerable: true,
    get() { return this._value; },
    set(v) { this._value = v == null ? "" : String(v); },
  });
  Object.defineProperty(MiniHTMLInputElement.prototype, "checked", {
    configurable: true, enumerable: true,
    get() { return this._checked; },
    set(v) { this._checked = Boolean(v); },
  });
  class MiniHTMLTextAreaElement extends MiniHTMLElement {
    constructor(doc) {
      super("textarea", doc);
      this._value = "";
      this.type = "textarea";
      this.defaultValue = "";
    }
  }
  Object.defineProperty(MiniHTMLTextAreaElement.prototype, "value", {
    configurable: true, enumerable: true,
    get() { return this._value; },
    set(v) { this._value = v == null ? "" : String(v); },
  });
  class MiniHTMLOptionElement extends MiniHTMLElement {
    constructor(doc) {
      super("option", doc);
      this.selected = false;
      this.defaultSelected = false;
    }
    get value() { return this._attrs.has("value") ? this._attrs.get("value") : this.textContent; }
    set value(v) { this.setAttribute("value", v == null ? "" : String(v)); }
  }
  class MiniHTMLSelectElement extends MiniHTMLElement {
    constructor(doc) {
      super("select", doc);
      this._value = "";
      this.multiple = false;
      this.type = "select-one";
    }
    get options() { return this.querySelectorAll("option"); }
    get value() { return this._value; }
    set value(v) {
      this._value = v == null ? "" : String(v);
      for (const opt of this.options) opt.selected = opt.value === this._value;
    }
  }
  class MiniDocument extends MiniNode {
    constructor(win) {
      super(9, "#document", null);
      this.defaultView = win;
      this.documentElement = new MiniHTMLElement("html", this);
      this.body = new MiniHTMLElement("body", this);
      this.activeElement = this.body;
      this.oninput = null;
      this.onchange = null;
      this.documentElement.appendChild(this.body);
      this.appendChild(this.documentElement);
    }
    createElement(tag) {
      const lc = String(tag).toLowerCase();
      if (lc === "input") return new MiniHTMLInputElement(this);
      if (lc === "textarea") return new MiniHTMLTextAreaElement(this);
      if (lc === "select") return new MiniHTMLSelectElement(this);
      if (lc === "option") return new MiniHTMLOptionElement(this);
      return new MiniHTMLElement(lc, this);
    }
    createElementNS(ns, tag) { return new MiniElement(tag, this, ns); }
    createTextNode(text) { return new MiniText(text, this); }
    createComment(text) { return new MiniComment(text, this); }
  }
  const win = new MiniEventTarget();
  const doc = new MiniDocument(win);
  const storage = new Map();
  const localStorage = {
    getItem: k => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => { storage.set(k, String(v)); },
    removeItem: k => { storage.delete(k); },
  };
  Object.assign(win, {
    document: doc,
    window: win,
    Event: MiniEvent,
    MouseEvent: MiniMouseEvent,
    Node: MiniNode,
    HTMLElement: MiniHTMLElement,
    HTMLInputElement: MiniHTMLInputElement,
    HTMLTextAreaElement: MiniHTMLTextAreaElement,
    HTMLSelectElement: MiniHTMLSelectElement,
    HTMLOptionElement: MiniHTMLOptionElement,
    HTMLButtonElement: MiniHTMLElement,
    SVGElement: MiniElement,
    HTMLIFrameElement: class extends MiniHTMLElement {},
    localStorage,
    crypto: webCrypto,
    navigator: { userAgent: "node-test", platform: "Win32", languages: [locale] },
  });
  return { win, doc, MiniEvent, MiniMouseEvent, MiniHTMLInputElement, MiniHTMLTextAreaElement, MiniHTMLSelectElement };
}

function setInputValue(dom, el, nextVal) {
  const proto = el.tagName === "TEXTAREA"
    ? dom.MiniHTMLTextAreaElement.prototype
    : el.tagName === "SELECT"
      ? dom.MiniHTMLSelectElement.prototype
      : dom.MiniHTMLInputElement.prototype;
  const desc = Object.getOwnPropertyDescriptor(proto, "value");
  desc.set.call(el, nextVal);
  el.dispatchEvent(new dom.MiniEvent(el.tagName === "SELECT" ? "change" : "input", { bubbles: true }));
}

function setCheckbox(dom, el, checked) {
  if (Boolean(el.checked) === Boolean(checked)) return;
  el.click();
}

function createTsLoader(globals) {
  const cache = new Map();
  function load(filePath) {
    const resolved = path.resolve(filePath);
    if (cache.has(resolved)) return cache.get(resolved).exports;
    if (resolved.endsWith(".css")) return {};
    const rawSrc = fs
      .readFileSync(resolved, "utf8")
      .replace(/\bimport\.meta\.url\b/g, JSON.stringify("file:///" + resolved.replace(/\\/g, "/")));
    const out = ts.transpileModule(rawSrc, {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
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
    vm.runInNewContext(
      out,
      {
        exports: mod.exports,
        module: mod,
        require: localRequire,
        console,
        Date,
        URL,
        URLSearchParams,
        Intl,
        setTimeout,
        clearTimeout,
        crypto: webCrypto,
        TextEncoder,
        TextDecoder,
        AbortController,
        AbortSignal,
        performance,
        structuredClone,
        ...globals,
      },
      { filename: resolved },
    );
    return mod.exports;
  }
  return { load };
}

const flush = async (n = 8) => {
  for (let i = 0; i < n; i++) await new Promise(r => setTimeout(r, 12));
};
const plain = v => JSON.parse(JSON.stringify(v));

function findLabelCheckbox(rootEl, textFragment) {
  const labels = rootEl.querySelectorAll("label");
  for (const label of labels) {
    if (label.textContent.includes(textFragment)) {
      const cb = label.querySelector('input[type="checkbox"]');
      if (cb) return cb;
    }
  }
  return null;
}

function findButton(rootEl, textFragment) {
  return rootEl.querySelectorAll("button").find(b => b.textContent.trim().includes(textFragment)) || null;
}

function findSelectByLabel(rootEl, textFragment) {
  for (const label of rootEl.querySelectorAll("label")) {
    if (label.textContent.includes(textFragment)) {
      const sel = label.querySelector("select");
      if (sel) return sel;
    }
  }
  return null;
}

async function runTests() {
  const dom = createMiniDom("zh-CN");
  let nextPickedFolder = null;
  const requests = [];
  let mockHandler = async () => ({ status: 200, body: {} });

  dom.win.workbench = {
    displayLanguage: async () => ({ preference: "zh-CN", locale: "zh-CN" }),
    chooseProject: async () => nextPickedFolder,
    request: async req => {
      requests.push(req);
      return mockHandler(req);
    },
  };

  Object.assign(globalThis, {
    window: dom.win,
    document: dom.doc,
    HTMLElement: dom.win.HTMLElement,
    HTMLInputElement: dom.win.HTMLInputElement,
    HTMLTextAreaElement: dom.win.HTMLTextAreaElement,
    HTMLSelectElement: dom.win.HTMLSelectElement,
    HTMLOptionElement: dom.win.HTMLOptionElement,
    HTMLIFrameElement: dom.win.HTMLIFrameElement,
    Node: dom.win.Node,
    Event: dom.MiniEvent,
    MouseEvent: dom.MiniMouseEvent,
    localStorage: dom.win.localStorage,
  });
  Object.defineProperty(globalThis, "navigator", { value: dom.win.navigator, configurable: true, writable: true });

  const loader = createTsLoader({
    window: dom.win,
    document: dom.doc,
    navigator: dom.win.navigator,
    HTMLElement: dom.win.HTMLElement,
    HTMLInputElement: dom.win.HTMLInputElement,
    HTMLTextAreaElement: dom.win.HTMLTextAreaElement,
    HTMLSelectElement: dom.win.HTMLSelectElement,
    Node: dom.win.Node,
    localStorage: dom.win.localStorage,
    queueMicrotask,
  });

  const React = rendererRequire("react");
  const ReactDOMClient = rendererRequire("react-dom/client");
  const { QueryClient, QueryClientProvider } = rendererRequire("@tanstack/react-query");
  const { UiLanguageProvider } = loader.load(path.join(RENDERER_SRC, "UiLanguage.tsx"));
  const { ComposerApproval } = loader.load(path.join(RENDERER_SRC, "PermissionReview.tsx"));
  const { ScheduledTasks } = loader.load(path.join(RENDERER_SRC, "ScheduledTasks.tsx"));

  function makeApp(element) {
    const qc = new QueryClient({
      defaultOptions: {
        queries: { retry: false, gcTime: 0, refetchInterval: false, refetchOnWindowFocus: false },
      },
    });
    return {
      qc,
      node: React.createElement(
        QueryClientProvider,
        { client: qc },
        React.createElement(UiLanguageProvider, null, element),
      ),
    };
  }

  // ── Suite 1: PermissionReview approval card fixes ───────────────────────────
  {
    const mount = dom.doc.createElement("div");
    dom.doc.body.appendChild(mount);
    const root = ReactDOMClient.createRoot(mount);

    const rowA = {
      id: "req-ordinary-1",
      fingerprint: "fp-1",
      sessionId: "sess-1",
      runId: "run-1",
      state: "pending",
      reviewer: "human",
      reason: "等待批准",
      action: {
        kind: "scheduled-task-create",
        title: "每日例行检查",
        enabled: true,
        hasProject: false,
        targetLabel: "普通会话（独立定时工作目录）",
        targetPath: null,
        timingSummary: "每天 09:00",
        authority: { mode: "full", write: true, execute: true },
        instructionsPreview: "运行脚本并输出报告",
      },
    };
    requests.length = 0;
    mockHandler = async req => {
      if (req.method === "GET" && req.path === `/api/v2/permissions/${rowA.id}`) return { status: 200, body: rowA };
      if (req.method === "GET" && req.path === "/api/models") {
        return {
          status: 200,
          body: {
            profiles: [{ id: "prof-fast", name: "Fast", model: "fast-1", has_key: true }],
            effective: { main: { model: "main-1" } },
          },
        };
      }
      if (req.method === "GET" && req.path === "/api/v2/cli-engines") {
        return {
          status: 200,
          body: {
            ok: true,
            engines: [
              { id: "codex", name: "Codex CLI", installed: true, enabled: true, defaultModel: "o3-mini" },
              { id: "disabled-cli", name: "Disabled CLI", installed: true, enabled: false, defaultModel: "none" },
            ],
          },
        };
      }
      if (req.method === "POST" && req.path === `/api/v2/permissions/${rowA.id}`) {
        return { status: 200, body: { ok: true } };
      }
      return { status: 200, body: {} };
    };

    const appA = makeApp(React.createElement(ComposerApproval, { row: rowA, refetch: async () => {} }));
    root.render(appA.node);
    await flush();

    // 1a. Both write & execute checkboxes MUST be visible and checked when !scheduledHasProject
    const writeCb = findLabelCheckbox(mount, "允许写文件");
    const execCb = findLabelCheckbox(mount, "允许运行命令");
    assert.ok(writeCb, "Ordinary-session approval card MUST render 允许写文件 checkbox");
    assert.ok(execCb, "Ordinary-session approval card MUST render 允许运行命令 checkbox");
    assert.equal(writeCb.checked, true, "允许写文件 must initialize from scheduledAction.authority.write=true");
    assert.equal(execCb.checked, true, "允许运行命令 must initialize from scheduledAction.authority.execute=true");

    // CLI engine option must be present in model dropdown
    const modelSel = mount.querySelector('select[aria-label="任务模型"]');
    assert.ok(modelSel, "Task model select must render");
    const optionValues = modelSel.querySelectorAll("option").map(o => o.value);
    assert.ok(optionValues.includes("prof-fast"), "API profile must be in dropdown");
    assert.ok(optionValues.includes("cli:codex"), "Installed+enabled CLI engine must be in dropdown");
    assert.ok(!optionValues.includes("cli:disabled-cli"), "Disabled CLI engine must NOT be in dropdown");

    // Approve immediately without editing -> must NOT silently zero write/execute!
    const approveBtn = findButton(mount, "批准这一次");
    assert.ok(approveBtn && !approveBtn.disabled, "Approve button must be enabled");
    approveBtn.click();
    await flush();

    const postA = requests.find(r => r.method === "POST" && r.path === `/api/v2/permissions/${rowA.id}`);
    assert.ok(postA, "POST approval decision must be sent");
    assert.equal(postA.body.overrides.authority.mode, "full");
    assert.equal(postA.body.overrides.authority.write, true, "Must NEVER zero write for ordinary session");
    assert.equal(postA.body.overrides.authority.execute, true, "Must NEVER zero execute for ordinary session");
    assert.equal(postA.body.overrides.authority.independent, true, "Full authority must preserve independent=true");
    assert.equal(postA.body.overrides.enabled, true, "Interactive enabled toggle must be sent in overrides");
    assert.equal("workingDirectory" in postA.body.overrides, false, "Untouched empty workingDirectory omitted");

    // 1b. Interactive enabled toggle (starts false -> toggle ON), CLI engine select, and folder picker
    const rowB = {
      ...rowA,
      id: "req-ordinary-2",
      fingerprint: "fp-2",
      action: {
        ...rowA.action,
        enabled: false,
        authority: { mode: "auto", write: false, execute: true },
      },
    };
    requests.length = 0;
    nextPickedFolder = "/tmp/sched-custom-workdir";
    mockHandler = async req => {
      if (req.method === "GET" && req.path === `/api/v2/permissions/${rowB.id}`) return { status: 200, body: rowB };
      if (req.method === "GET" && req.path === "/api/models") {
        return { status: 200, body: { profiles: [{ id: "prof-fast", name: "Fast", model: "fast-1", has_key: true }] } };
      }
      if (req.method === "GET" && req.path === "/api/v2/cli-engines") {
        return {
          status: 200,
          body: { ok: true, engines: [{ id: "codex", name: "Codex CLI", installed: true, enabled: true, defaultModel: "o3-mini" }] },
        };
      }
      return { status: 200, body: { ok: true } };
    };
    const appB = makeApp(React.createElement(ComposerApproval, { row: rowB, refetch: async () => {} }));
    root.render(appB.node);
    await flush();

    const enabledToggle = mount.querySelector('[data-schedule-enabled-toggle="true"] input[type="checkbox"]');
    assert.ok(enabledToggle, "Interactive enabled toggle must exist on scheduled-task-create card");
    assert.equal(enabledToggle.checked, false, "Must initialize false when scheduledAction.enabled === false");
    setCheckbox(dom, enabledToggle, true);
    await flush(3);
    assert.equal(enabledToggle.checked, true);

    const writeCbB = findLabelCheckbox(mount, "允许写文件");
    assert.equal(writeCbB.checked, false);
    setCheckbox(dom, writeCbB, true);
    await flush(3);

    const modelSelB = mount.querySelector('select[aria-label="任务模型"]');
    setInputValue(dom, modelSelB, "cli:codex");
    await flush(3);

    const pickBtn = findButton(mount, "选择文件夹");
    assert.ok(pickBtn, "Working directory picker button must render when !scheduledHasProject");
    pickBtn.click();
    await flush();

    const dirInput = mount.querySelector('input[aria-label="执行工作目录"]');
    assert.equal(dirInput.value, "/tmp/sched-custom-workdir");

    findButton(mount, "批准这一次").click();
    await flush();

    const postB = requests.find(r => r.method === "POST" && r.path === `/api/v2/permissions/${rowB.id}`);
    assert.ok(postB);
    assert.equal(postB.body.overrides.modelProfileId, "cli:codex");
    assert.equal(postB.body.overrides.enabled, true);
    assert.equal(postB.body.overrides.workingDirectory, "/tmp/sched-custom-workdir");
    assert.deepEqual(plain(postB.body.overrides.authority), {
      mode: "auto",
      write: true,
      execute: true,
      independent: true,
    });

    // 1c. Clearing a proposed workingDirectory sends workingDirectory: null
    const rowC = {
      ...rowA,
      id: "req-ordinary-3",
      fingerprint: "fp-3",
      action: {
        ...rowA.action,
        workingDirectory: "/tmp/proposed-dir",
        targetPath: "/tmp/proposed-dir",
      },
    };
    requests.length = 0;
    mockHandler = async req => {
      if (req.method === "GET" && req.path === `/api/v2/permissions/${rowC.id}`) return { status: 200, body: rowC };
      if (req.method === "GET" && req.path === "/api/models") return { status: 200, body: { profiles: [] } };
      if (req.method === "GET" && req.path === "/api/v2/cli-engines") return { status: 200, body: { ok: true, engines: [] } };
      return { status: 200, body: { ok: true } };
    };
    const appC = makeApp(React.createElement(ComposerApproval, { row: rowC, refetch: async () => {} }));
    root.render(appC.node);
    await flush();
    const clearBtn = findButton(mount, "清除");
    assert.ok(clearBtn, "Clear button must render when workingDirectory is populated");
    clearBtn.click();
    await flush(3);
    findButton(mount, "批准这一次").click();
    await flush();
    const postC = requests.find(r => r.method === "POST" && r.path === `/api/v2/permissions/${rowC.id}`);
    assert.equal(postC.body.overrides.workingDirectory, null, "Clearing proposed workingDirectory sends null");

    root.unmount();
    appA.qc.clear();
    appB.qc.clear();
    appC.qc.clear();
  }

  // ── Suite 2: ScheduledTasks.tsx form, pause visibility, opened-folder, target rebind ──
  {
    const mount = dom.doc.createElement("div");
    dom.doc.body.appendChild(mount);
    const root = ReactDOMClient.createRoot(mount);

    const openedProject = {
      id: "proj-open",
      name: "LocalFolderProj",
      folderResourceId: "res-primary",
      resources: {
        "res-primary": {
          id: "res-primary",
          name: "LocalFolderProj",
          kind: "code",
          permission: "read",
          path: "/tmp/local-folder-proj",
          write: false,
          execute: false,
        },
        "res-readonly-extra": {
          id: "res-readonly-extra",
          name: "ReadOnlyDocs",
          kind: "code",
          permission: "read",
          path: "/tmp/readonly-docs",
          write: false,
          execute: false,
        },
      },
    };

    const pausedPlan = {
      id: "plan-paused",
      revision: 2,
      title: "夜间巡检任务",
      instructions: "执行巡检脚本并汇总状态",
      enabled: false,
      nextRunAt: null,
      conversationId: "conv-paused",
      timing: { frequency: "daily", time: "09:00", timezone: "UTC" },
      target: { projectId: null },
      authority: { mode: "full", write: true, execute: true, revision: 3 },
      modelProfileId: null,
      model: null,
    };

    let currentPlans = [pausedPlan];
    requests.length = 0;
    mockHandler = async req => {
      if (req.method === "GET" && req.path === "/api/v2/scheduled-tasks") {
        return { status: 200, body: { plans: currentPlans } };
      }
      if (req.method === "GET" && req.path === "/api/v2/permissions?view=profile") {
        return { status: 200, body: { mode: "full", revision: 5 } };
      }
      if (req.method === "GET" && req.path === "/api/models") {
        return { status: 200, body: { profiles: [] } };
      }
      if (req.method === "GET" && req.path === "/api/v2/cli-engines") {
        return { status: 200, body: { ok: true, engines: [] } };
      }
      if (req.method === "GET" && req.path.includes("/runs")) {
        return { status: 200, body: { runs: [], nextCursor: null } };
      }
      if (req.method === "POST" && req.path === "/api/v2/scheduled-tasks/plan-paused/enabled") {
        return { status: 200, body: pausedPlan };
      }
      if (req.method === "POST" && req.path === "/api/v2/scheduled-tasks/plan-paused") {
        const saved = { ...pausedPlan, ...req.body, revision: pausedPlan.revision + 1 };
        currentPlans = [saved];
        return { status: 200, body: saved };
      }
      if (req.method === "POST" && req.path === "/api/v2/scheduled-tasks") {
        const created = {
          id: "plan-new",
          revision: 1,
          nextRunAt: 1900000000,
          ...req.body,
          authority: { ...req.body.authority, revision: 5 },
        };
        currentPlans = [created, ...currentPlans];
        return { status: 200, body: created };
      }
      return { status: 200, body: {} };
    };

    const idleConvs = [{ id: "conv-paused", title: "定时会话", projectId: null, runtime: { active: false } }];
    const app = makeApp(
      React.createElement(ScheduledTasks, {
        active: true,
        returnLabel: "返回会话",
        onReturn: () => {},
        onOpenConversation: () => {},
        projects: [openedProject],
        projectsUnavailable: false,
        conversations: idleConvs,
        conversationsUnavailable: false,
      }),
    );
    root.render(app.node);
    await flush();

    // 2a. Unmistakable paused badge in list & paused callout in detail header
    const pausedRow = mount.querySelector('.schedule-preview-row[data-paused="true"]');
    assert.ok(pausedRow, "Paused plan list row must carry data-paused=true");
    assert.ok(pausedRow.querySelector(".schedule-paused-pill")?.textContent.includes("已暂停"));
    const detailPausedBanner = mount.querySelector('[data-paused-banner="detail"]');
    assert.ok(detailPausedBanner, "Paused plan detail header must display warning banner");
    const quickEnableBtn = findButton(detailPausedBanner, "立即启用");
    assert.ok(quickEnableBtn, "Detail paused banner must expose one-click 立即启用 CTA");

    // Verify clicking 立即启用 invokes planPath(current.id) + "/enabled" with enabled: true
    quickEnableBtn.click();
    await flush();
    const toggleReq = requests.find(r => r.method === "POST" && r.path === "/api/v2/scheduled-tasks/plan-paused/enabled");
    assert.ok(toggleReq, "Quick enable CTA must POST /api/v2/scheduled-tasks/<id>/enabled");
    assert.equal(toggleReq.body.enabled, true);

    // Open Edit Plan on paused plan (mock returns pausedPlan unchanged so plan stays paused for edit test)
    findButton(mount, "编辑计划").click();
    await flush();

    assert.ok(mount.querySelector('[data-paused-banner="form"]'), "Edit form must display paused warning banner");
    const enableCb = mount.querySelector(".schedule-preview-enable-toggle input[type=\"checkbox\"]");
    assert.ok(enableCb && enableCb.checked === false, "Edit form enabled checkbox starts false for paused plan");

    // Idle plan MUST unlock location selector!
    const projectSel = findSelectByLabel(mount, "归属");
    assert.ok(projectSel, "Location select must render");
    assert.equal(projectSel.disabled, false, "Idle plan must allow editing location/target");

    // Pick local workingDirectory via folder picker button
    nextPickedFolder = "/tmp/rebound-local-dir";
    findButton(mount, "选择文件夹").click();
    await flush();
    const workDirInput = mount.querySelector('input[aria-label="工作目录（可选）"]');
    assert.equal(workDirInput.value, "/tmp/rebound-local-dir");

    // Click one-click "立即勾选启用" in paused banner
    findButton(mount, "立即勾选启用").click();
    await flush(3);
    assert.equal(enableCb.checked, true);
    assert.ok(mount.querySelector('[data-paused-banner="form-resuming"]'), "Resuming info banner shown after enabling");

    // Check independent toggle is checked by default for full mode
    const indepCb = mount.querySelector('.schedule-independent-toggle input[type="checkbox"]');
    assert.ok(indepCb && indepCb.checked === true, "Independent permission ceiling checkbox defaults to true");

    // Confirm and save
    const confirmCb = mount.querySelector('.schedule-preview-confirm input[type="checkbox"]');
    assert.ok(confirmCb && !confirmCb.disabled, "Confirm checkbox must be enabled");
    setCheckbox(dom, confirmCb, true);
    await flush(3);
    findButton(mount, "保存计划").click();
    await flush();

    const saveReq = requests.find(r => r.method === "POST" && r.path === "/api/v2/scheduled-tasks/plan-paused");
    assert.ok(saveReq, "SavePlan POST must be issued");
    assert.equal(saveReq.body.enabled, true, "SavePlan payload MUST include enabled: true");
    assert.deepEqual(plain(saveReq.body.target), { projectId: null, workingDirectory: "/tmp/rebound-local-dir" });
    assert.equal(saveReq.body.authority.mode, "full");
    assert.equal(saveReq.body.authority.write, true);
    assert.equal(saveReq.body.authority.execute, true);
    assert.equal(saveReq.body.authority.independent, true);

    // 2b. New plan inherits profile.mode ("full" -> write=true, execute=true, independent=true),
    //     setLocation preserves write/execute, AND opened-folder primary root allows write/execute!
    requests.length = 0;
    findButton(mount, "新建计划").click();
    await flush();

    const newWriteCb = findLabelCheckbox(mount, "允许写入");
    const newExecCb = findLabelCheckbox(mount, "允许运行命令");
    const newEnableCb = mount.querySelector('.schedule-preview-enable-toggle input[type="checkbox"]');
    assert.equal(newEnableCb.checked, true, "New plan defaults to enabled=true");
    assert.equal(newWriteCb.checked, true, "New plan under global full inherits write=true");
    assert.equal(newExecCb.checked, true, "New plan under global full inherits execute=true");

    // Fill title and instructions
    const titleInput = mount.querySelector("form input[required]");
    const instrTextarea = mount.querySelector("form textarea[required]");
    setInputValue(dom, titleInput, "打开目录项目巡检");
    setInputValue(dom, instrTextarea, "在本地打开目录项目中运行脚本并写报告");
    await flush(3);

    // Switch location to opened-folder project (whose root.write=false, root.execute=false!)
    const newProjSel = findSelectByLabel(mount, "归属");
    setInputValue(dom, newProjSel, "proj-open");
    await flush(4);

    // Verify setLocation PRESERVED write/execute AND primary folder does NOT deadlock checkboxes!
    const afterWriteCb = findLabelCheckbox(mount, "允许写入");
    const afterExecCb = findLabelCheckbox(mount, "允许运行命令");
    assert.equal(afterWriteCb.checked, true, "setLocation MUST preserve write=true");
    assert.equal(afterExecCb.checked, true, "setLocation MUST preserve execute=true");
    assert.equal(afterWriteCb.disabled, false, "Primary project folder MUST allow write checkbox");
    assert.equal(afterExecCb.disabled, false, "Primary project folder MUST allow execute checkbox");

    const newConfirmCb = mount.querySelector('.schedule-preview-confirm input[type="checkbox"]');
    assert.equal(newConfirmCb.disabled, false, "Primary opened-folder project must be confirmable with write+execute");
    setCheckbox(dom, newConfirmCb, true);
    await flush(3);
    findButton(mount, "创建计划").click();
    await flush();

    const createReq = requests.find(r => r.method === "POST" && r.path === "/api/v2/scheduled-tasks");
    assert.ok(createReq, "CreatePlan POST must be issued");
    assert.equal(createReq.body.enabled, true);
    assert.deepEqual(plain(createReq.body.target), { projectId: "proj-open", resourceId: "res-primary" });
    assert.equal(createReq.body.authority.mode, "full");
    assert.equal(createReq.body.authority.write, true);
    assert.equal(createReq.body.authority.execute, true);
    assert.equal(createReq.body.authority.independent, true);

    // 2c. Non-primary secondary resource with write=false/execute=false still blocks write/execute
    findButton(mount, "新建计划").click();
    await flush();
    setInputValue(dom, findSelectByLabel(mount, "归属"), "proj-open");
    await flush(3);
    setInputValue(dom, findSelectByLabel(mount, "代码目录"), "res-readonly-extra");
    await flush(3);
    assert.ok(
      mount.textContent.includes("权限上限超出当前授权，请调整后确认。"),
      "Secondary non-primary read-only resource must still enforce write/execute ceiling",
    );

    // 2d. Active running plan locks target selector in edit form
    const runningApp = makeApp(
      React.createElement(ScheduledTasks, {
        key: "running-check",
        active: true,
        returnLabel: "返回会话",
        onReturn: () => {},
        onOpenConversation: () => {},
        projects: [openedProject],
        projectsUnavailable: false,
        conversations: [{ id: "conv-paused", title: "运行中定时会话", projectId: null, runtime: { active: true } }],
        conversationsUnavailable: false,
      }),
    );
    currentPlans = [pausedPlan];
    root.render(runningApp.node);
    await flush();
    findButton(mount, "编辑计划").click();
    await flush();
    const lockedProjSel = findSelectByLabel(mount, "归属");
    assert.equal(lockedProjSel.disabled, true, "Actively running plan MUST keep target selector locked");

    root.unmount();
    app.qc.clear();
    runningApp.qc.clear();
  }

  // ── Suite 3: Static line limits, closure fix, and CSS hygiene assertions ────
  {
    const permPath = path.join(RENDERER_SRC, "PermissionReview.tsx");
    const schedPath = path.join(RENDERER_SRC, "ScheduledTasks.tsx");
    const cssPath = path.join(RENDERER_SRC, "scheduled-tasks-preview.css");

    const permSrc = fs.readFileSync(permPath, "utf8");
    const schedSrc = fs.readFileSync(schedPath, "utf8");
    const cssSrc = fs.readFileSync(cssPath, "utf8");
    const selfSrc = fs.readFileSync(__filename, "utf8");

    assert.ok(permSrc.split(/\r?\n/).length <= 1500, "PermissionReview.tsx must stay <= 1500 lines");
    assert.ok(schedSrc.split(/\r?\n/).length <= 1500, "ScheduledTasks.tsx must stay <= 1500 lines");
    assert.ok(selfSrc.split(/\r?\n/).length <= 1500, "test_sched_ui_fixes.cjs must stay <= 1500 lines");

    // Zero hardcoded hex or rgb/rgba colors across edited frontend files
    const hexColorRe = /#[0-9a-fA-F]{3,8}\b/;
    const rgbColorRe = /\brgba?\s*\(/i;
    for (const [name, src] of [
      ["PermissionReview.tsx", permSrc],
      ["ScheduledTasks.tsx", schedSrc],
      ["scheduled-tasks-preview.css", cssSrc],
    ]) {
      assert.equal(hexColorRe.test(src), false, `${name} must not contain hardcoded hex colors`);
      assert.equal(rgbColorRe.test(src), false, `${name} must not contain hardcoded rgb/rgba colors`);
    }

    // Narrow viewport must NOT hide .conversation-schedule-next
    assert.equal(
      /\.conversation-schedule-next\s*\{\s*display\s*:\s*none\s*;?\s*\}/.test(cssSrc),
      false,
      "scheduled-tasks-preview.css must not hide .conversation-schedule-next on narrow viewports",
    );

    // Closure bug fix: setEnabled & trigger must use planPath(current.id)
    assert.ok(schedSrc.includes('planPath(current.id) + "/enabled"'), "setEnabled must use planPath(current.id)");
    assert.ok(
      schedSrc.includes('planPath(current.id) + (missedRunId ? "/catch-up" : "/run-now")'),
      "trigger must use planPath(current.id)",
    );

    // PermissionReview must no longer gate write/execute on scheduledHasProject
    assert.equal(
      /write:\s*scheduledHasProject\s*\?/.test(permSrc),
      false,
      "PermissionReview.tsx must not zero write when !scheduledHasProject",
    );
    assert.equal(
      /execute:\s*scheduledHasProject\s*\?/.test(permSrc),
      false,
      "PermissionReview.tsx must not zero execute when !scheduledHasProject",
    );
  }

  console.log("PASS test_sched_ui_fixes (PermissionReview + ScheduledTasks + CSS hygiene)");
  process.exit(0);
}

runTests().catch(err => {
  console.error(err);
  process.exit(1);
});
