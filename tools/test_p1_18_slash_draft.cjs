/**
 * P1-18 regression & verification suite:
 * Late slash-menu skill read (`readSkillDraft`) must not overwrite concurrent user edits,
 * steal focus, resurrect sent text, clobber newer requests, or corrupt IME composition.
 *
 * Uses real React 19 (`react-dom/client`), `@tanstack/react-query`, `ComposerSlashMenu.tsx`,
 * `composerSlash.ts`, `composerShortcuts.ts`, `useComposerDrafts.ts`, and `NewConversationSetup.tsx`
 * mounted in a lightweight DOM environment in Node.
 *
 * Scope boundary (honest reporting):
 * - Verified here: synthetic DOM events, synthetic `CompositionEvent` / `KeyboardEvent` IME
 *   sequences, real React 19 state/effects/refs, controlled `requestAnimationFrame` scheduling,
 *   and `AgentHome.tsx` binding checks.
 * - NOT verified here: live Electron window rendering or real OS-level IME candidates.
 */
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const { createRequire } = require("node:module");
const path = require("node:path");

// ── 1. Faithful lightweight DOM for React 19 createRoot ─────────────────────
function createMiniDom() {
  let rafSeq = 0;
  const rafQueue = new Map();

  class MiniEvent {
    constructor(type, init = {}) {
      this.type = String(type);
      this.bubbles = Boolean(init.bubbles);
      this.cancelable = Boolean(init.cancelable);
      this.composed = Boolean(init.composed);
      this.defaultPrevented = false;
      this.cancelBubble = false;
      this._stopImmediate = false;
      this.target = null;
      this.currentTarget = null;
      this.eventPhase = 0;
      this.timeStamp = Date.now();
      this.isTrusted = false;
      for (const [k, v] of Object.entries(init)) {
        if (!(k in this)) this[k] = v;
      }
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

  class MiniKeyboardEvent extends MiniEvent {
    constructor(type, init = {}) {
      super(type, { bubbles: true, cancelable: true, ...init });
      this.key = init.key ?? "";
      this.code = init.code ?? "";
      this.keyCode = init.keyCode ?? (this.key === "Enter" ? 13 : this.key === "Tab" ? 9 : 0);
      this.which = this.keyCode;
      this.shiftKey = Boolean(init.shiftKey);
      this.altKey = Boolean(init.altKey);
      this.ctrlKey = Boolean(init.ctrlKey);
      this.metaKey = Boolean(init.metaKey);
      this.isComposing = Boolean(init.isComposing);
    }
  }

  class MiniMouseEvent extends MiniEvent {
    constructor(type, init = {}) {
      super(type, { bubbles: true, cancelable: true, ...init });
      this.button = init.button ?? 0;
      this.buttons = init.buttons ?? 0;
      this.clientX = init.clientX ?? 0;
      this.clientY = init.clientY ?? 0;
    }
  }

  class MiniPointerEvent extends MiniMouseEvent {
    constructor(type, init = {}) {
      super(type, init);
      this.pointerId = init.pointerId ?? 1;
      this.pointerType = init.pointerType ?? "mouse";
    }
  }

  class MiniCompositionEvent extends MiniEvent {
    constructor(type, init = {}) {
      super(type, { bubbles: true, cancelable: true, ...init });
      this.data = init.data ?? "";
    }
  }

  class MiniClipboardEvent extends MiniEvent {
    constructor(type, init = {}) {
      super(type, { bubbles: true, cancelable: true, ...init });
      const text = init.text ?? "";
      const html = init.html ?? "";
      const files = init.files ?? [];
      this.clipboardData = {
        files,
        types: files.length ? ["Files"] : ["text/plain"],
        getData(mime) {
          if (mime === "text/plain") return text;
          if (mime === "text/html") return html;
          return "";
        },
      };
    }
  }

  class MiniEventTarget {
    constructor() {
      this._listeners = new Map();
    }
    addEventListener(type, listener, options) {
      if (!listener) return;
      const capture = typeof options === "boolean" ? options : Boolean(options?.capture);
      let list = this._listeners.get(type);
      if (!list) {
        list = [];
        this._listeners.set(type, list);
      }
      if (!list.some((item) => item.listener === listener && item.capture === capture)) {
        list.push({ listener, capture });
      }
    }
    removeEventListener(type, listener, options) {
      const capture = typeof options === "boolean" ? options : Boolean(options?.capture);
      const list = this._listeners.get(type);
      if (!list) return;
      const idx = list.findIndex((item) => item.listener === listener && item.capture === capture);
      if (idx >= 0) list.splice(idx, 1);
    }
    _invokeListeners(event, capturePhase) {
      const list = this._listeners.get(event.type);
      if (!list || !list.length) return;
      for (const entry of [...list]) {
        if (entry.capture !== capturePhase) continue;
        event.currentTarget = this;
        if (typeof entry.listener === "function") {
          entry.listener.call(this, event);
        } else if (typeof entry.listener.handleEvent === "function") {
          entry.listener.handleEvent(event);
        }
        if (event._stopImmediate) break;
      }
    }
    dispatchEvent(event) {
      event.target = this;
      const path = [];
      let cur = this;
      while (cur) {
        path.push(cur);
        cur = cur.parentNode || (cur.nodeType === 9 ? cur.defaultView : null);
      }
      event.eventPhase = 1;
      for (let i = path.length - 1; i >= 1; i--) {
        path[i]._invokeListeners(event, true);
        if (event.cancelBubble) return !event.defaultPrevented;
      }
      event.eventPhase = 2;
      this._invokeListeners(event, true);
      if (!event._stopImmediate) {
        this._invokeListeners(event, false);
      }
      if (event.cancelBubble || !event.bubbles) return !event.defaultPrevented;
      event.eventPhase = 3;
      for (let i = 1; i < path.length; i++) {
        path[i]._invokeListeners(event, false);
        if (event.cancelBubble) break;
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
    get parentElement() {
      return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null;
    }
    get firstChild() {
      return this.childNodes[0] ?? null;
    }
    get lastChild() {
      return this.childNodes[this.childNodes.length - 1] ?? null;
    }
    get previousSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.childNodes.indexOf(this);
      return idx > 0 ? this.parentNode.childNodes[idx - 1] : null;
    }
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.childNodes.indexOf(this);
      return idx >= 0 && idx + 1 < this.parentNode.childNodes.length
        ? this.parentNode.childNodes[idx + 1]
        : null;
    }
    get isConnected() {
      let cur = this;
      while (cur) {
        if (cur.nodeType === 9) return true;
        cur = cur.parentNode;
      }
      return false;
    }
    get textContent() {
      if (this.nodeType === 3 || this.nodeType === 8) return this._data ?? "";
      return this.childNodes.map((c) => c.textContent).join("");
    }
    set textContent(val) {
      const str = val == null ? "" : String(val);
      if (this.nodeType === 3 || this.nodeType === 8) {
        this._data = str;
        return;
      }
      while (this.childNodes.length) {
        this.removeChild(this.childNodes[this.childNodes.length - 1]);
      }
      if (str) {
        this.appendChild(this.ownerDocument.createTextNode(str));
      }
    }
    contains(other) {
      let cur = other;
      while (cur) {
        if (cur === this) return true;
        cur = cur.parentNode;
      }
      return false;
    }
    appendChild(child) {
      return this.insertBefore(child, null);
    }
    insertBefore(child, refNode) {
      if (child.nodeType === 11) {
        for (const c of [...child.childNodes]) {
          this.insertBefore(c, refNode);
        }
        return child;
      }
      if (child.parentNode) {
        child.parentNode.removeChild(child);
      }
      child.parentNode = this;
      if (refNode) {
        const idx = this.childNodes.indexOf(refNode);
        if (idx >= 0) {
          this.childNodes.splice(idx, 0, child);
          return child;
        }
      }
      this.childNodes.push(child);
      return child;
    }
    removeChild(child) {
      const idx = this.childNodes.indexOf(child);
      if (idx >= 0) {
        this.childNodes.splice(idx, 1);
        child.parentNode = null;
        const doc = this.ownerDocument;
        if (doc && doc.activeElement && (doc.activeElement === child || child.contains(doc.activeElement))) {
          doc.activeElement = doc.body;
        }
      }
      return child;
    }
  }

  class MiniText extends MiniNode {
    constructor(data, ownerDocument) {
      super(3, "#text", ownerDocument);
      this._data = String(data ?? "");
    }
    get nodeValue() {
      return this._data;
    }
    set nodeValue(v) {
      this._data = String(v ?? "");
    }
    get data() {
      return this._data;
    }
    set data(v) {
      this._data = String(v ?? "");
    }
  }

  class MiniComment extends MiniNode {
    constructor(data, ownerDocument) {
      super(8, "#comment", ownerDocument);
      this._data = String(data ?? "");
    }
  }

  class MiniDocumentFragment extends MiniNode {
    constructor(ownerDocument) {
      super(11, "#document-fragment", ownerDocument);
    }
  }

  function matchesSimpleSelector(el, selector) {
    if (!el || el.nodeType !== 1) return false;
    return selector.split(",").some((rawPart) => {
      const part = rawPart.trim();
      if (!part) return false;
      const tokens = part.match(/(?:^[a-zA-Z0-9_-]+|#[a-zA-Z0-9_-]+|\.[a-zA-Z0-9_-]+|\[[^\]]+\])/g);
      if (!tokens || tokens.join("") !== part) return false;
      return tokens.every((tok) => {
        if (tok.startsWith("#")) return el.id === tok.slice(1);
        if (tok.startsWith(".")) return (el.className || "").split(/\s+/).includes(tok.slice(1));
        if (tok.startsWith("[")) {
          const inner = tok.slice(1, -1);
          const eq = inner.indexOf("=");
          if (eq < 0) {
            if (inner === "hidden") return Boolean(el.hidden) || el.hasAttribute("hidden");
            if (inner === "inert") return Boolean(el.inert) || el.hasAttribute("inert");
            return el.hasAttribute(inner);
          }
          const attrName = inner.slice(0, eq).trim();
          const attrVal = inner.slice(eq + 1).trim().replace(/^["']|["']$/g, "");
          return el.getAttribute(attrName) === attrVal;
        }
        return el.tagName === tok.toUpperCase();
      });
    });
  }

  class MiniElement extends MiniNode {
    constructor(tagName, ownerDocument) {
      super(1, tagName.toUpperCase(), ownerDocument);
      this.tagName = this.nodeName;
      this.namespaceURI = "http://www.w3.org/1999/xhtml";
      this._attrs = new Map();
      this.style = {};
      this.dataset = {};
      this.hidden = false;
      this.inert = false;
      this.disabled = false;
      this.tabIndex = -1;
    }
    get id() {
      return this._attrs.get("id") ?? "";
    }
    set id(v) {
      this.setAttribute("id", v);
    }
    get className() {
      return this._attrs.get("class") ?? "";
    }
    set className(v) {
      this.setAttribute("class", v);
    }
    get children() {
      return this.childNodes.filter((c) => c.nodeType === 1);
    }
    setAttribute(name, value) {
      const key = String(name).toLowerCase();
      const str = String(value);
      this._attrs.set(key, str);
      if (key === "disabled") this.disabled = true;
      if (key === "hidden") this.hidden = true;
      if (key === "inert") this.inert = true;
      if (key.startsWith("data-")) {
        const camel = key.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        this.dataset[camel] = str;
      }
    }
    getAttribute(name) {
      const key = String(name).toLowerCase();
      return this._attrs.has(key) ? this._attrs.get(key) : null;
    }
    hasAttribute(name) {
      return this._attrs.has(String(name).toLowerCase());
    }
    removeAttribute(name) {
      const key = String(name).toLowerCase();
      this._attrs.delete(key);
      if (key === "disabled") this.disabled = false;
      if (key === "hidden") this.hidden = false;
      if (key === "inert") this.inert = false;
      if (key.startsWith("data-")) {
        const camel = key.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        delete this.dataset[camel];
      }
    }
    closest(selector) {
      let cur = this;
      while (cur && cur.nodeType === 1) {
        if (matchesSimpleSelector(cur, selector)) return cur;
        cur = cur.parentElement;
      }
      return null;
    }
    querySelectorAll(selector) {
      const out = [];
      const walk = (node) => {
        for (const child of node.childNodes) {
          if (child.nodeType === 1) {
            if (matchesSimpleSelector(child, selector)) out.push(child);
            walk(child);
          }
        }
      };
      walk(this);
      return out;
    }
    querySelector(selector) {
      return this.querySelectorAll(selector)[0] ?? null;
    }
    getBoundingClientRect() {
      return { top: 0, left: 0, bottom: 20, right: 100, width: 100, height: 20 };
    }
    getClientRects() {
      return this.isConnected ? [this.getBoundingClientRect()] : [];
    }
    scrollIntoView() {}
    focus() {
      if (this.disabled || !this.isConnected) return;
      const doc = this.ownerDocument;
      const prev = doc.activeElement;
      if (prev === this) return;
      doc.activeElement = this;
      if (prev && prev !== doc.body) {
        prev.dispatchEvent(new MiniEvent("blur", { bubbles: false }));
        prev.dispatchEvent(new MiniEvent("focusout", { bubbles: true }));
      }
      this.dispatchEvent(new MiniEvent("focus", { bubbles: false }));
      this.dispatchEvent(new MiniEvent("focusin", { bubbles: true }));
    }
    blur() {
      const doc = this.ownerDocument;
      if (doc.activeElement !== this) return;
      doc.activeElement = doc.body;
      this.dispatchEvent(new MiniEvent("blur", { bubbles: false }));
      this.dispatchEvent(new MiniEvent("focusout", { bubbles: true }));
    }
    click() {
      if (this.disabled) return;
      this.dispatchEvent(new MiniMouseEvent("click", { bubbles: true, cancelable: true }));
    }
  }

  class MiniHTMLElement extends MiniElement {}
  for (const evProp of [
    "oninput",
    "onchange",
    "onselect",
    "onclick",
    "onmousedown",
    "onpointerdown",
    "onpointermove",
    "onkeydown",
    "onkeyup",
    "onpaste",
    "oncompositionstart",
    "oncompositionend",
    "onsubmit",
    "onfocus",
    "onblur",
  ]) {
    MiniHTMLElement.prototype[evProp] = null;
  }

  class MiniHTMLTextAreaElement extends MiniHTMLElement {
    constructor(ownerDocument) {
      super("textarea", ownerDocument);
      this._value = "";
      this._defaultValue = "";
      this._selectionStart = 0;
      this._selectionEnd = 0;
      this.type = "textarea";
      this.tabIndex = 0;
    }
    get selectionStart() {
      return this._selectionStart;
    }
    set selectionStart(pos) {
      const clamped = Math.max(0, Math.min(Number(pos) || 0, this._value.length));
      this._selectionStart = clamped;
      if (this._selectionEnd < clamped) this._selectionEnd = clamped;
    }
    get selectionEnd() {
      return this._selectionEnd;
    }
    set selectionEnd(pos) {
      const clamped = Math.max(0, Math.min(Number(pos) || 0, this._value.length));
      this._selectionEnd = clamped;
      if (this._selectionStart > clamped) this._selectionStart = clamped;
    }
    setSelectionRange(start, end) {
      const len = this._value.length;
      const s = Math.max(0, Math.min(Number(start) || 0, len));
      const e = Math.max(s, Math.min(Number(end) || 0, len));
      this._selectionStart = s;
      this._selectionEnd = e;
    }
    get defaultValue() {
      return this._defaultValue;
    }
    set defaultValue(v) {
      this._defaultValue = String(v ?? "");
    }
  }

  Object.defineProperty(MiniHTMLTextAreaElement.prototype, "value", {
    configurable: true,
    enumerable: true,
    get() {
      return this._value;
    },
    set(v) {
      const next = String(v ?? "");
      this._value = next;
      this._selectionStart = next.length;
      this._selectionEnd = next.length;
    },
  });

  const nativeTextareaValueSetter = Object.getOwnPropertyDescriptor(
    MiniHTMLTextAreaElement.prototype,
    "value",
  ).set;

  class MiniHTMLInputElement extends MiniHTMLElement {
    constructor(ownerDocument) {
      super("input", ownerDocument);
      this._value = "";
      this.type = "text";
      this.tabIndex = 0;
    }
  }

  Object.defineProperty(MiniHTMLInputElement.prototype, "value", {
    configurable: true,
    enumerable: true,
    get() {
      return this._value;
    },
    set(v) {
      this._value = String(v ?? "");
    },
  });

  class MiniHTMLButtonElement extends MiniHTMLElement {
    constructor(ownerDocument) {
      super("button", ownerDocument);
      this.type = "submit";
      this.tabIndex = 0;
    }
  }

  class MiniHTMLSelectElement extends MiniHTMLElement {
    constructor(ownerDocument) {
      super("select", ownerDocument);
      this._value = "";
      this.tabIndex = 0;
    }
    get options() {
      return this.querySelectorAll("option");
    }
    get value() {
      return this._value;
    }
    set value(v) {
      this._value = String(v ?? "");
    }
  }

  class MiniHTMLFormElement extends MiniHTMLElement {
    constructor(ownerDocument) {
      super("form", ownerDocument);
    }
  }

  class MiniHTMLIFrameElement extends MiniHTMLElement {
    constructor(ownerDocument) {
      super("iframe", ownerDocument);
    }
  }

  class MiniDocument extends MiniNode {
    constructor(win) {
      super(9, "#document", null);
      this.ownerDocument = this;
      this.defaultView = win;
      this.documentElement = new MiniHTMLElement("html", this);
      this.head = new MiniHTMLElement("head", this);
      this.body = new MiniHTMLElement("body", this);
      this.documentElement.appendChild(this.head);
      this.documentElement.appendChild(this.body);
      this.appendChild(this.documentElement);
      this.activeElement = this.body;
      this.oninput = null;
      this.onchange = null;
      this.onselectionchange = null;
    }
    createElement(tag) {
      const lower = String(tag).toLowerCase();
      if (lower === "textarea") return new MiniHTMLTextAreaElement(this);
      if (lower === "input") return new MiniHTMLInputElement(this);
      if (lower === "button") return new MiniHTMLButtonElement(this);
      if (lower === "select") return new MiniHTMLSelectElement(this);
      if (lower === "form") return new MiniHTMLFormElement(this);
      return new MiniHTMLElement(lower, this);
    }
    createElementNS(_ns, tag) {
      return this.createElement(tag);
    }
    createTextNode(text) {
      return new MiniText(text, this);
    }
    createComment(text) {
      return new MiniComment(text, this);
    }
    createDocumentFragment() {
      return new MiniDocumentFragment(this);
    }
    querySelector(selector) {
      return this.documentElement.querySelector(selector);
    }
    querySelectorAll(selector) {
      return this.documentElement.querySelectorAll(selector);
    }
  }

  class MiniWindow extends MiniEventTarget {
    constructor() {
      super();
      this.document = new MiniDocument(this);
      this.window = this;
      this.self = this;
      this.Node = MiniNode;
      this.Element = MiniElement;
      this.HTMLElement = MiniHTMLElement;
      this.HTMLTextAreaElement = MiniHTMLTextAreaElement;
      this.HTMLInputElement = MiniHTMLInputElement;
      this.HTMLButtonElement = MiniHTMLButtonElement;
      this.HTMLSelectElement = MiniHTMLSelectElement;
      this.HTMLFormElement = MiniHTMLFormElement;
      this.HTMLIFrameElement = MiniHTMLIFrameElement;
      this.Document = MiniDocument;
      this.Event = MiniEvent;
      this.KeyboardEvent = MiniKeyboardEvent;
      this.MouseEvent = MiniMouseEvent;
      this.PointerEvent = MiniPointerEvent;
      this.CompositionEvent = MiniCompositionEvent;
      this.ClipboardEvent = MiniClipboardEvent;
      this.navigator = { userAgent: "node-p1-18-dom" };
      this.matchMedia = () => ({ matches: true, addEventListener() {}, removeEventListener() {} });
      this.requestAnimationFrame = (cb) => {
        const id = ++rafSeq;
        rafQueue.set(id, cb);
        return id;
      };
      this.cancelAnimationFrame = (id) => {
        rafQueue.delete(id);
      };
    }
  }

  const window = new MiniWindow();
  function flushAnimationFrames() {
    let guard = 0;
    while (rafQueue.size > 0 && guard++ < 20) {
      const batch = [...rafQueue.entries()];
      rafQueue.clear();
      for (const [, cb] of batch) {
        cb(Date.now());
      }
    }
  }
  function clearAnimationFrames() {
    rafQueue.clear();
  }
  function pendingAnimationFrameCount() {
    return rafQueue.size;
  }

  return {
    window,
    document: window.document,
    nativeTextareaValueSetter,
    flushAnimationFrames,
    clearAnimationFrames,
    pendingAnimationFrameCount,
  };
}

// Install DOM globals BEFORE requiring react-dom/client!
const dom = createMiniDom();
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
globalThis.window = dom.window;
globalThis.document = dom.document;
globalThis.Node = dom.window.Node;
globalThis.Element = dom.window.Element;
globalThis.HTMLElement = dom.window.HTMLElement;
globalThis.HTMLTextAreaElement = dom.window.HTMLTextAreaElement;
globalThis.HTMLInputElement = dom.window.HTMLInputElement;
globalThis.HTMLButtonElement = dom.window.HTMLButtonElement;
globalThis.HTMLSelectElement = dom.window.HTMLSelectElement;
globalThis.HTMLFormElement = dom.window.HTMLFormElement;
globalThis.HTMLIFrameElement = dom.window.HTMLIFrameElement;
globalThis.Document = dom.window.Document;
globalThis.Event = dom.window.Event;
globalThis.KeyboardEvent = dom.window.KeyboardEvent;
globalThis.MouseEvent = dom.window.MouseEvent;
globalThis.PointerEvent = dom.window.PointerEvent;
globalThis.CompositionEvent = dom.window.CompositionEvent;
globalThis.ClipboardEvent = dom.window.ClipboardEvent;
globalThis.requestAnimationFrame = dom.window.requestAnimationFrame;
globalThis.cancelAnimationFrame = dom.window.cancelAnimationFrame;
if (!globalThis.navigator) {
  Object.defineProperty(globalThis, "navigator", { value: dom.window.navigator, configurable: true });
}
if (!globalThis.crypto) {
  globalThis.crypto = crypto.webcrypto;
}

const rendererDir = path.resolve(__dirname, "../desktop/renderer-v2");
const deps = createRequire(path.join(rendererDir, "package.json"));
const { transformSync } = deps("esbuild");
const React = deps("react");
const jsxRuntime = deps("react/jsx-runtime");
const { createRoot } = deps("react-dom/client");
const ReactQuery = deps("@tanstack/react-query");

function loadTsModule(file, imports) {
  const source = fs.readFileSync(path.join(rendererDir, "src", file), "utf8");
  const { code } = transformSync(source, {
    loader: file.endsWith(".tsx") ? "tsx" : "ts",
    format: "cjs",
    jsx: "automatic",
  });
  const mod = { exports: {} };
  const localRequire = (name) => {
    if (name in imports) return imports[name];
    throw Error(`Unexpected import "${name}" from ${file}`);
  };
  const fn = new Function("require", "module", "exports", code);
  fn(localRequire, mod, mod.exports);
  return mod.exports;
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function flushMicrotasks(rounds = 8) {
  for (let i = 0; i < rounds; i++) {
    await Promise.resolve();
  }
}

function createHarness(options = {}) {
  const readCalls = [];
  const expandCalls = [];
  const refreshCalls = [];
  const localsRefetchCalls = [];
  let pluginInstalled = true;
  const customCommands = options.customCommands ?? [];
  const deferExpand = Boolean(options.deferExpand);

  const pkgFixture = {
    id: "pkg-demo",
    name: "Demo Plugin",
    version: "1.0.0",
    fingerprint: "fp-1",
    revision: 1,
    installed: true,
    skillsEnabled: true,
    remoteEnabled: false,
    skills: [
      {
        name: "pkg-skill",
        path: "skills/pkg-skill/SKILL.md",
        description: "Plugin test skill",
        hash: "h1",
        userInvocable: true,
        modelInvocable: true,
        unsupported: [],
      },
    ],
    servers: [],
    contributions: [],
  };

  const localSkillFixtures = [
    {
      name: "alpha",
      desc: "Alpha local skill",
      level: "项目",
      sourceToken: "tok-alpha-1",
      userInvocable: true,
      modelInvocable: true,
      unsupported: [],
    },
    {
      name: "beta",
      desc: "Beta local skill",
      level: "项目",
      sourceToken: "tok-beta-1",
      userInvocable: true,
      modelInvocable: true,
      unsupported: [],
    },
  ];

  const extensionCatalog = {
    localSkill(skill, directory) {
      const group = skill.level === "用户" ? "个人" : "项目";
      return {
        key: JSON.stringify(["local", skill.sourceToken, skill.name]),
        version: skill.sourceToken,
        name: skill.name,
        description: skill.desc,
        sourceToken: skill.sourceToken,
        source: group === "项目" ? directory : undefined,
        group,
        manual: skill.userInvocable,
        automatic: skill.modelInvocable !== false,
        unsupported: skill.unsupported,
      };
    },
    packageSkill(pkg, skill, source = pkg.name) {
      return {
        key: JSON.stringify(["package", pkg.id, skill.path, skill.name]),
        version: JSON.stringify([pkg.revision, pkg.fingerprint, skill.hash]),
        name: skill.name,
        description: skill.description,
        group: "来自插件",
        source,
        pkg,
        manual: skill.userInvocable !== false,
        automatic: skill.modelInvocable !== false,
        unsupported: skill.unsupported ?? [],
      };
    },
    skillSourceLabel(skill, t) {
      if (skill.pkg) return t("插件技能 · {source}", { source: skill.source ?? skill.pkg.name });
      return skill.group === "个人" ? t("个人技能") : t("项目技能");
    },
    installationIsCurrent(_qc, _pkg) {
      return pluginInstalled;
    },
    refreshInstalledCatalog() {
      refreshCalls.push(Date.now());
      return Promise.resolve();
    },
    readSkillDraft(skill, conversationId, resourceId) {
      const d = deferred();
      readCalls.push({ skill, conversationId, resourceId, deferred: d });
      return d.promise;
    },
    expandSlashCommand(cmd, args, opts) {
      if (deferExpand) {
        const d = deferred();
        expandCalls.push({ command: cmd, args, options: opts, deferred: d });
        return d.promise;
      }
      return Promise.resolve({ text: `EXPANDED:${cmd.name ?? cmd}:${args}` });
    },
    useInstalledPackages() {
      return {
        packages: pluginInstalled ? [pkgFixture] : [],
        complete: true,
        error: "",
        retry: () => Promise.resolve({ data: pluginInstalled ? [pkgFixture] : [] }),
      };
    },
    useLocalSkills() {
      return {
        data: { skills: localSkillFixtures, sources: [{ id: "src1", name: "repo" }] },
        error: null,
        isFetched: true,
        isFetching: false,
        refetch: () => {
          localsRefetchCalls.push(Date.now());
          return Promise.resolve({ data: { skills: localSkillFixtures, sources: [{ id: "src1", name: "repo" }] } });
        },
      };
    },
    useSlashCommands() {
      return {
        commands: customCommands,
        isFetched: true,
        isFetching: false,
        refetch: () => Promise.resolve({ data: customCommands }),
      };
    },
    useExternalMcpServers() {
      return {
        servers: [],
        allServers: [],
        error: null,
        isFetched: true,
        isFetching: false,
        refetch: () => Promise.resolve({ data: { servers: [] } }),
      };
    },
  };

  const uiLanguage = {
    useUiLanguage: () => ({
      locale: "zh-CN",
      t: (msg, vars) => {
        let out = String(msg);
        if (vars) {
          for (const [k, v] of Object.entries(vars)) {
            out = out.replaceAll(`{${k}}`, String(v));
          }
        }
        return out;
      },
    }),
  };

  const uiIcon = {
    UiIcon: ({ name }) => React.createElement("span", { "data-icon": name }),
  };

  const composerSlash = loadTsModule("composerSlash.ts", {
    "./extensionCatalog": extensionCatalog,
  });

  const composerShortcuts = loadTsModule("composerShortcuts.ts", {});

  const storageMap = new Map();
  const clientStub = {
    loadJSON(key, fallback) {
      return storageMap.has(key) ? structuredClone(storageMap.get(key)) : fallback;
    },
    saveJSON(key, value) {
      storageMap.set(key, structuredClone(value));
      return true;
    },
  };

  const toolHandoff = {
    appendDraftText(existing, addition) {
      return [existing, addition].filter(Boolean).join("\n\n");
    },
  };
  const useComposerDraftsMod = loadTsModule("useComposerDrafts.ts", {
    react: React,
    "./client": clientStub,
    "./ToolHandoff": toolHandoff,
  });

  const composerSlashMenu = loadTsModule("ComposerSlashMenu.tsx", {
    react: React,
    "react/jsx-runtime": jsxRuntime,
    "@tanstack/react-query": ReactQuery,
    "./extensionCatalog": extensionCatalog,
    "./githubIntegration": { githubConnection: () => false },
    "./composerSlash": composerSlash,
    "./UiIcon": uiIcon,
    "./UiLanguage": uiLanguage,
    "./composer-slash.css": {},
  });

  const newConversationSetup = loadTsModule("NewConversationSetup.tsx", {
    react: React,
    "react/jsx-runtime": jsxRuntime,
    "./UiLanguage": uiLanguage,
    "./ApplicationSettings": {
      useApplicationSettings: () => ({ reducedMotion: true, preferences: { interfaceMode: "minimal" } }),
    },
    "./conversationSidebarGroups": {
      groupSidebarConversations: () => ({ projects: [] }),
    },
    "./UiIcon": uiIcon,
    "./ModotBrandMark": { ModotBrandMark: () => React.createElement("span", null, "logo") },
    "./ConversationWorkspace": { WorktreeSourceSelect: () => null },
    "./ConversationTimeline": { PendingMessageBubble: () => null },
    "./composerShortcuts": composerShortcuts,
    "./AgentWaitingPresence": { AgentWaitingPresence: () => null },
    "./new-conversation-setup.css": {},
  });

  return {
    readCalls,
    expandCalls,
    refreshCalls,
    localsRefetchCalls,
    setPluginInstalled(val) {
      pluginInstalled = val;
    },
    composerSlash,
    composerShortcuts,
    useComposerDrafts: useComposerDraftsMod.useComposerDrafts,
    ComposerSlashMenu: composerSlashMenu.ComposerSlashMenu,
    useComposerSlash: composerSlashMenu.useComposerSlash,
    NewConversationHome: newConversationSetup.NewConversationHome,
  };
}

// Helpers to drive real DOM events against the React 19 mounted tree
async function userTypeInto(textarea, nextValue, caretStart = nextValue.length, caretEnd = caretStart) {
  await React.act(async () => {
    dom.nativeTextareaValueSetter.call(textarea, nextValue);
    textarea.setSelectionRange(caretStart, caretEnd);
    textarea.dispatchEvent(new dom.window.Event("input", { bubbles: true }));
  });
}

async function userKeyDown(textarea, keyInit) {
  let ev;
  await React.act(async () => {
    ev = new dom.window.KeyboardEvent("keydown", keyInit);
    textarea.dispatchEvent(ev);
  });
  return ev;
}

async function userPaste(textarea, { text = "", html = "", files = [] }) {
  let ev;
  await React.act(async () => {
    ev = new dom.window.ClipboardEvent("paste", { text, html, files });
    textarea.dispatchEvent(ev);
    // If paste was plain text and not prevented, simulate browser inserting pasted text at selection.
    if (!ev.defaultPrevented && text && !files.length) {
      const start = textarea.selectionStart;
      const end = textarea.selectionEnd;
      const next = textarea.value.slice(0, start) + text + textarea.value.slice(end);
      const nextCaret = start + text.length;
      dom.nativeTextareaValueSetter.call(textarea, next);
      textarea.setSelectionRange(nextCaret, nextCaret);
      textarea.dispatchEvent(new dom.window.Event("input", { bubbles: true }));
    }
  });
  return ev;
}

async function userMouseClickOption(optionButton) {
  await React.act(async () => {
    const md = new dom.window.MouseEvent("mousedown", { bubbles: true, cancelable: true });
    optionButton.dispatchEvent(md);
    if (!md.defaultPrevented) {
      optionButton.focus();
    }
    optionButton.dispatchEvent(new dom.window.MouseEvent("click", { bubbles: true, cancelable: true }));
  });
}

// Mounts a faithful mirror of AgentHome's existing-conversation & new-chat composer bindings
// (using the real useComposerSlash, ComposerSlashMenu, useComposerDrafts, handleComposerEnterKey,
// and real NewConversationHome from NewConversationSetup.tsx).
// Exercise the actual new-chat submit handler, replacing only the network-bound
// creation step. Menu selection and direct slash submission use distinct paths.
const homeSource = fs.readFileSync(path.join(rendererDir, "src", "AgentHome.tsx"), "utf8");
const submitStart = homeSource.indexOf("async function handleConfirmNewChat(");
const submitEnd = homeSource.indexOf("const activeCliEngine =", submitStart);
assert.ok(submitStart > 0 && submitEnd > submitStart);
const bindSubmit = new Function(
  "selectionRef", "inputOwner", "composerDrafts", "newChatSlash", "readDraftEditRevision",
  "bumpDraftEditRevision", "setDrafts", "confirmNewChat", "getNewChatBlockedReason",
  `const destination = { routeRef: { current: "test" } };
   const setupDestinationError = "", firstSendBlocked = "";
   ${transformSync(homeSource.slice(submitStart, submitEnd), { loader: "tsx" }).code}
   return handleConfirmNewChat;`,
);
const newChatSlashStart = homeSource.indexOf("const newChatSlash = useComposerSlash(");
const newChatSendExpandedStart = homeSource.indexOf("onSendExpanded:", newChatSlashStart);
const newChatSendExpandedEnd = homeSource.indexOf("onError:", newChatSendExpandedStart);
assert.ok(newChatSlashStart > 0 && newChatSendExpandedStart > newChatSlashStart && newChatSendExpandedEnd > newChatSendExpandedStart);
const newChatSendExpandedExpr = homeSource
  .slice(newChatSendExpandedStart + "onSendExpanded:".length, newChatSendExpandedEnd)
  .trim()
  .replace(/,\s*$/, "");
const bindNewChatOnSendExpanded = new Function(
  "selectionRef", "inputOwner", "bumpDraftEditRevision", "setDrafts", "confirmNewChat", "getNewChatBlockedReason",
  `const setupDestinationError = "", firstSendBlocked = "";
   return (${transformSync(`(${newChatSendExpandedExpr})`, { loader: "tsx" }).code.trim().replace(/;\s*$/, "")});`,
);

function mountAgentComposerApp(h, initialSelected = "conv-1", directSubmit = false, options = {}) {
  dom.clearAnimationFrames();
  const queryClient = new ReactQuery.QueryClient();
  const container = dom.document.createElement("div");
  dom.document.body.appendChild(container);
  const root = createRoot(container);

  const state = {
    selected: initialSelected,
    newChatProjectId: null,
    sentMessages: [],
    errors: [],
    notices: [],
    attachmentsByOwner: { "conv-1": ["att-keep-1"], "": ["newchat-att-1"], "project-draft:p1": ["proj-att-1"] },
    builtinRuns: [],
    controls: null,
  };

  function HarnessApp() {
    const [selected, setSelected] = React.useState(initialSelected);
    const selectionRef = React.useRef(selected);
    selectionRef.current = selected;
    const [newChatProjectId, setNewChatProjectId] = React.useState(null);
    const [errors, setErrors] = React.useState({});
    const inputOwner = selected || (newChatProjectId ? `project-draft:${newChatProjectId}` : "");
    const composerDrafts = h.useComposerDrafts(inputOwner);
    const { draft, setDrafts, restoreDraftToComposer } = composerDrafts;

    const draftEditRevisionsRef = React.useRef({});
    const [draftEditRevisions, setDraftEditRevisions] = React.useState({});
    function bumpDraftEditRevision(ownerKey) {
      const next = (draftEditRevisionsRef.current[ownerKey] ?? 0) + 1;
      draftEditRevisionsRef.current = { ...draftEditRevisionsRef.current, [ownerKey]: next };
      setDraftEditRevisions((old) => ({ ...old, [ownerKey]: next }));
    }
    const readDraftEditRevision = (ownerKey) => draftEditRevisionsRef.current[ownerKey] ?? 0;

    const composerInput = React.useRef(null);
    const newChatComposerInput = React.useRef(null);
    const composing = React.useRef(false);
    const newChatComposing = React.useRef(false);
    const readerHeading = React.useRef(null);

    const setError = (msg, owner = inputOwner) => {
      setErrors((old) => ({ ...old, [owner]: msg }));
      if (msg) state.errors.push({ owner, msg });
    };

    const activeBuiltins = React.useMemo(
      () => [
        {
          name: "clear",
          description: "清空输入框草稿",
          icon: "close",
          onRun: () => {
            state.builtinRuns.push({ owner: selected, name: "clear" });
            bumpDraftEditRevision(selected);
            setDrafts((old) => ({ ...old, [selected]: "" }));
            setError("", selected);
          },
        },
      ],
      [selected],
    );

    const newChatBuiltins = React.useMemo(
      () => [
        {
          name: "clear",
          description: "清空输入框草稿",
          icon: "close",
          onRun: () => {
            state.builtinRuns.push({ owner: inputOwner, name: "clear" });
            bumpDraftEditRevision(inputOwner);
            setDrafts((old) => ({ ...old, [inputOwner]: "" }));
            setError("", inputOwner);
          },
        },
      ],
      [inputOwner],
    );

    const activeSlash = h.useComposerSlash({
      owner: selected,
      draftTarget: selected,
      draftRevision: draftEditRevisions[selected] ?? 0,
      readDraftRevision: () => readDraftEditRevision(selected),
      projectId: "",
      active: Boolean(selected),
      disabled: false,
      text: selected ? draft : "",
      textareaRef: composerInput,
      composingRef: composing,
      builtins: activeBuiltins,
      onChangeText: (value) => {
        if (!selected || selectionRef.current !== selected) return;
        setDrafts((old) => ({ ...old, [selected]: value }));
        if (errors[selected]) setError("", selected);
      },
      onSendExpanded: (expandedText) => {
        bumpDraftEditRevision(selected);
        state.sentMessages.push({ owner: selected, text: expandedText });
        return Promise.resolve(true);
      },
      onError: (msg) => setError(msg, selected),
      onNotice: (msg) => state.notices.push({ owner: selected, msg }),
    });

    const newChatOnSendExpanded = options.useProductionNewChatOnSendExpanded
      ? bindNewChatOnSendExpanded(
          selectionRef,
          inputOwner,
          bumpDraftEditRevision,
          setDrafts,
          () => sendNewChat(),
          () => state.creationBlocked || "",
        )
      : (expandedText) => {
          if (selectionRef.current) return Promise.resolve(false);
          bumpDraftEditRevision(inputOwner);
          state.sentMessages.push({ owner: inputOwner, text: expandedText });
          return Promise.resolve(true);
        };

    const newChatSlash = h.useComposerSlash({
      owner: "",
      draftTarget: !selected ? inputOwner : "",
      draftRevision: !selected ? (draftEditRevisions[inputOwner] ?? 0) : 0,
      readDraftRevision: () => (!selected ? readDraftEditRevision(inputOwner) : 0),
      projectId: newChatProjectId ?? "",
      active: !selected,
      disabled: false,
      text: !selected ? draft : "",
      textareaRef: newChatComposerInput,
      composingRef: newChatComposing,
      builtins: newChatBuiltins,
      onChangeText: (value) => {
        if (selectionRef.current) return;
        setDrafts((old) => ({ ...old, [inputOwner]: value }));
        if (errors[inputOwner]) setError("", inputOwner);
      },
      onSendExpanded: newChatOnSendExpanded,
      onError: (msg) => setError(msg, inputOwner),
      onNotice: (msg) => state.notices.push({ owner: inputOwner, msg }),
      canSendReason: options.omitCanSendReason ? undefined : () => state.creationBlocked || "",
    });

    const sendActive = () => {
      const id = selected;
      const text = composerDrafts.readDraft(id);
      if (!text.trim()) return;
      bumpDraftEditRevision(id);
      state.sentMessages.push({ owner: id, text });
      setDrafts((old) => ({ ...old, [id]: "" }));
    };

    const sendNewChat = () => {
      const owner = inputOwner;
      const text = composerDrafts.readDraft(owner);
      if (!text.trim()) return;
      bumpDraftEditRevision(owner);
      state.sentMessages.push({ owner, text });
      setDrafts((old) => ({ ...old, [owner]: "" }));
    };

    const addAttachment = (ownerKey, fileName) => {
      state.attachmentsByOwner[ownerKey] = [...(state.attachmentsByOwner[ownerKey] ?? []), fileName];
    };

    state.controls = {
      setSelected: (id) => {
        state.selected = id;
        setSelected(id);
      },
      setNewChatProjectId: (pid) => {
        state.newChatProjectId = pid;
        setNewChatProjectId(pid);
      },
      readDraft: (owner) => composerDrafts.readDraft(owner),
      rewindRestoreDraft: (owner, rewindId, text) => {
        bumpDraftEditRevision(owner);
        restoreDraftToComposer(owner, rewindId, text);
      },
      getActiveSlash: () => activeSlash,
      getNewChatSlash: () => newChatSlash,
      getSelected: () => selected,
      getInputOwner: () => inputOwner,
      getComposing: () => (selected ? composing.current : newChatComposing.current),
    };

    return React.createElement(
      "div",
      { id: "app-shell" },
      React.createElement("input", { id: "external-focus-target", type: "text" }),
      selected
        ? React.createElement(
            "div",
            { className: "existing-composer" },
            React.createElement(h.ComposerSlashMenu, {
              open: activeSlash.open,
              pending: activeSlash.pending,
              loading: activeSlash.loading,
              listboxId: activeSlash.listboxId,
              menuRef: activeSlash.menuRef,
              items: activeSlash.items,
              activeIndex: activeSlash.activeIndex,
              onActiveIndexChange: activeSlash.setActiveIndex,
              onSelect: activeSlash.selectItem,
            }),
            React.createElement(
              "form",
              {
                className: "cmain",
                onSubmit: (e) => {
                  e.preventDefault();
                  if (!composing.current) sendActive();
                },
              },
              React.createElement("textarea", {
                ref: composerInput,
                id: "agent-composer",
                value: draft,
                onCompositionStart: () => {
                  composing.current = true;
                },
                onCompositionEnd: () => {
                  composing.current = false;
                },
                onPaste: (e) => {
                  bumpDraftEditRevision(selected);
                  const files = Array.from(e.clipboardData.files || []);
                  if (files.length) {
                    e.preventDefault();
                    for (const f of files) addAttachment(selected, f.name);
                  }
                },
                onKeyDown: (e) => {
                  if (activeSlash.handleKeyDown(e)) return;
                  h.composerShortcuts.handleComposerEnterKey(e, {
                    value: draft,
                    composing: composing.current,
                    onChange: (value) => {
                      bumpDraftEditRevision(selected);
                      setDrafts((old) => ({ ...old, [selected]: value }));
                      if (errors[selected]) setError("", selected);
                    },
                    onSend: () => sendActive(),
                  });
                },
                onSelect: (e) => activeSlash.setCaret(e.currentTarget.selectionStart),
                onClick: (e) => activeSlash.setCaret(e.currentTarget.selectionStart),
                onKeyUp: (e) => activeSlash.setCaret(e.currentTarget.selectionStart),
                onChange: (e) => {
                  const value = e.target.value;
                  bumpDraftEditRevision(selected);
                  setDrafts((old) => ({ ...old, [selected]: value }));
                  activeSlash.setCaret(e.currentTarget.selectionStart);
                  if (errors[selected]) setError("", selected);
                },
              }),
            ),
          )
        : React.createElement(h.NewConversationHome, {
            draft: { projectId: newChatProjectId, title: "", workFolder: true },
            text: draft,
            projects: [],
            heading: readerHeading,
            blockedReason: "",
            sendBlocked: "",
            busy: false,
            error: errors[inputOwner] || "",
            onChange: () => {},
            onFiles: (files) => {
              bumpDraftEditRevision(inputOwner);
              for (const f of files) addAttachment(inputOwner, f.name);
            },
            onPasteText: () => {
              bumpDraftEditRevision(inputOwner);
              return false;
            },
            onText: (value) => {
              bumpDraftEditRevision(inputOwner);
              setDrafts((old) => ({ ...old, [inputOwner]: value }));
              if (errors[inputOwner]) setError("", inputOwner);
            },
            onConfirm: directSubmit
              ? bindSubmit(selectionRef, inputOwner, composerDrafts, newChatSlash, readDraftEditRevision,
                           bumpDraftEditRevision, setDrafts, sendNewChat, () => state.creationBlocked || "")
              : () => sendNewChat(),
            onNewProject: () => {},
            slashMenu: React.createElement(h.ComposerSlashMenu, {
              open: newChatSlash.open,
              pending: newChatSlash.pending,
              loading: newChatSlash.loading,
              listboxId: newChatSlash.listboxId,
              menuRef: newChatSlash.menuRef,
              items: newChatSlash.items,
              activeIndex: newChatSlash.activeIndex,
              onActiveIndexChange: newChatSlash.setActiveIndex,
              onSelect: newChatSlash.selectItem,
            }),
            slashOpen: newChatSlash.open,
            slashListboxId: newChatSlash.listboxId,
            slashActiveOptionId: newChatSlash.activeOptionId,
            onSlashKeyDown: newChatSlash.handleKeyDown,
            onSlashCaretChange: newChatSlash.setCaret,
            canSubmitSlashBuiltin: newChatSlash.isBuiltinSubmission,
            composerInputRef: newChatComposerInput,
            composerComposingRef: newChatComposing,
            permissions: null,
            model: null,
          }),
    );
  }

  React.act(() => {
    root.render(
      React.createElement(
        ReactQuery.QueryClientProvider,
        { client: queryClient },
        React.createElement(HarnessApp),
      ),
    );
  });

  return {
    container,
    state,
    getTextarea: () => container.querySelector("#agent-composer"),
    getOtherInput: () => container.querySelector("#external-focus-target"),
    getSkillOption: (name) =>
      container.querySelectorAll('[role="option"]').find((btn) => btn.textContent.includes(`/${name}`)),
    unmount: () => {
      dom.clearAnimationFrames();
      React.act(() => root.unmount());
      if (container.parentNode) container.parentNode.removeChild(container);
    },
  };
}

const results = [];
async function test(name, fn) {
  try {
    await fn();
    results.push({ name, ok: true });
    console.log(`  PASS  ${name}`);
  } catch (err) {
    results.push({ name, ok: false, err });
    console.error(`  FAIL  ${name}\n`, err);
  }
}

async function selectSkillByTrigger(app, trigger, skillName = "alpha") {
  const ta = app.getTextarea();
  ta.focus();
  await userTypeInto(ta, `/${skillName}`, skillName.length + 1, skillName.length + 1);
  if (trigger === "mouse") {
    const opt = app.getSkillOption(skillName);
    assert.ok(opt, `Expected slash option /${skillName}`);
    await userMouseClickOption(opt);
  } else if (trigger === "enter") {
    await userKeyDown(ta, { key: "Enter", keyCode: 13 });
  } else if (trigger === "tab") {
    await userKeyDown(ta, { key: "Tab", keyCode: 9 });
  } else {
    throw Error("Unknown trigger: " + trigger);
  }
}

async function main() {
  console.log("Running P1-18 slash-menu late skill draft regression suite (synthetic DOM/React 19 + synthetic IME):");

  for (const submit of ["click", "enter", "paste-enter"]) {
    for (const edit of ["unchanged", "retype", "clear", "same-text", "selection", "busy"]) {
      await test(`new chat direct slash: ${submit} then ${edit}`, async () => {
        const h = createHarness();
        const app = mountAgentComposerApp(h, "", true);
        try {
          const ta = app.getTextarea();
          ta.focus();
          if (submit === "paste-enter") await userPaste(ta, { text: "/alpha do" });
          else await userTypeInto(ta, "/alpha do");
          if (submit === "click") {
            await userMouseClickOption(app.container.querySelector("#go"));
            // This DOM does not synthesize the browser's default form submission.
            await React.act(async () => {
              app.container.querySelector("form").dispatchEvent(
                new dom.window.Event("submit", { bubbles: true, cancelable: true }));
            });
          } else {
            await userKeyDown(ta, { key: "Enter", keyCode: 13 });
          }
          assert.equal(h.readCalls.length, 1);
          if (edit === "retype") await userTypeInto(ta, "my new draft");
          if (edit === "clear" || edit === "same-text") await userTypeInto(ta, "");
          if (edit === "same-text") await userTypeInto(ta, "/alpha do");
          if (edit === "selection") ta.setSelectionRange(1, 4);
          if (edit === "busy") app.state.creationBlocked = "another chat is being created";
          const editedText = ta.value;
          await React.act(async () => {
            h.readCalls[0].deferred.resolve({ text: "OLD_SKILL", version: "tok-alpha-1" });
            await flushMicrotasks();
          });
          if (edit === "unchanged") {
            assert.deepEqual(app.state.sentMessages.map(row => row.text), ["OLD_SKILL\n\ndo"]);
            assert.equal(ta.value, "");
          } else {
            assert.equal(ta.value, editedText);
            assert.deepEqual(app.state.sentMessages, []);
            if (edit === "selection") assert.deepEqual([ta.selectionStart, ta.selectionEnd], [1, 4]);
          }
          assert.equal(app.state.controls.getNewChatSlash().pending, false);
        } finally {
          app.unmount();
        }
      });
    }
  }

  // ── 1 & 2. Normal load (no concurrent edit) via keyboard (Enter/Tab) & mouse on existing + new-chat ──
  for (const mode of [
    { label: "existing conversation", initialSelected: "conv-1", expectedConvId: "conv-1", attKey: "conv-1" },
    { label: "new-chat composer", initialSelected: "", expectedConvId: "", attKey: "" },
  ]) {
    for (const trigger of ["enter", "tab", "mouse"]) {
      await test(`normal load (${mode.label}, trigger=${trigger}) replaces draft, focuses end, preserves attachments`, async () => {
        const h = createHarness();
        const app = mountAgentComposerApp(h, mode.initialSelected);
        try {
          await selectSkillByTrigger(app, trigger, "alpha");
          assert.equal(h.readCalls.length, 1);
          assert.equal(h.readCalls[0].conversationId, mode.expectedConvId);
          const ta = app.getTextarea();
          assert.equal(ta.disabled, false, "Composer must NOT be disabled while loading skill");

          const skillBody = "SKILL_ALPHA_PROMPT_CONTENT";
          await React.act(async () => {
            h.readCalls[0].deferred.resolve({ text: skillBody, version: "tok-alpha-1" });
            await flushMicrotasks();
            dom.flushAnimationFrames();
          });

          assert.equal(ta.value, skillBody);
          assert.equal(ta.selectionStart, skillBody.length);
          assert.equal(ta.selectionEnd, skillBody.length);
          assert.equal(dom.document.activeElement, ta);
          assert.equal(app.state.attachmentsByOwner[mode.attKey].length, 1);
          assert.equal(app.state.errors.length, 0);
          assert.equal(app.state.notices.length, 0);
        } finally {
          app.unmount();
        }
      });
    }
  }

  // ── 3. Concurrent edit ("这是我刚补的要求") on existing + new-chat ──
  for (const mode of [
    { label: "existing conversation", initialSelected: "conv-1", attKey: "conv-1", caret: 4 },
    { label: "new-chat composer", initialSelected: "", attKey: "", caret: 3 },
  ]) {
    await test(`concurrent edit (${mode.label}) preserves user draft, caret, focus, attachments & emits calm notice`, async () => {
      const h = createHarness();
      const app = mountAgentComposerApp(h, mode.initialSelected);
      try {
        await selectSkillByTrigger(app, "mouse", "alpha");
        const ta = app.getTextarea();
        const slash = mode.initialSelected
          ? app.state.controls.getActiveSlash()
          : app.state.controls.getNewChatSlash();
        assert.equal(slash.pending, true);
        assert.equal(ta.disabled, false);

        await userTypeInto(ta, "这是我刚补的要求", mode.caret, mode.caret);
        assert.equal(ta.value, "这是我刚补的要求");
        assert.equal(ta.selectionStart, mode.caret);
        assert.equal(ta.selectionEnd, mode.caret);

        await React.act(async () => {
          h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_PROMPT_CONTENT", version: "tok-alpha-1" });
          await flushMicrotasks();
          dom.flushAnimationFrames();
        });

        assert.equal(ta.value, "这是我刚补的要求");
        assert.equal(ta.selectionStart, mode.caret);
        assert.equal(ta.selectionEnd, mode.caret);
        assert.equal(dom.document.activeElement, ta);
        assert.equal(app.state.attachmentsByOwner[mode.attKey].length, 1);
        assert.equal(app.state.errors.length, 0);
        assert.equal(app.state.notices.length, 1, "Expected calm non-focus-stealing notice");
      } finally {
        app.unmount();
      }
    });
  }

  // ── 4. Edit occurring BETWEEN readSkillDraft resolve and requestAnimationFrame callback ──
  await test("rAF guard: edit after resolve but before rAF preserves user edit & caret (does not force caret to end)", async () => {
    const h = createHarness();
    const app = mountAgentComposerApp(h, "conv-1");
    try {
      await selectSkillByTrigger(app, "enter", "alpha");
      const ta = app.getTextarea();

      await React.act(async () => {
        h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
        await flushMicrotasks();
      });
      assert.equal(ta.value, "SKILL_ALPHA_BODY");
      assert.ok(dom.pendingAnimationFrameCount() > 0, "Expected rAF focus callback queued");

      // User edits BEFORE the animation frame runs and places caret at index 2!
      await userTypeInto(ta, "XY_SKILL_ALPHA_BODY", 2, 2);
      await React.act(async () => {
        dom.flushAnimationFrames();
      });

      assert.equal(ta.value, "XY_SKILL_ALPHA_BODY");
      assert.equal(ta.selectionStart, 2, "rAF must NOT shove caret to end after concurrent edit");
      assert.equal(ta.selectionEnd, 2);
    } finally {
      app.unmount();
    }
  });

  // ── 5. Concurrent paste (text paste AND file attachment paste) on existing + new-chat ──
  for (const mode of [
    { label: "existing conversation", initialSelected: "conv-1", attKey: "conv-1" },
    { label: "new-chat composer", initialSelected: "", attKey: "" },
  ]) {
    await test(`concurrent text paste (${mode.label}) preserves pasted text and attachments`, async () => {
      const h = createHarness();
      const app = mountAgentComposerApp(h, mode.initialSelected);
      try {
        await selectSkillByTrigger(app, "mouse", "alpha");
        const ta = app.getTextarea();
        await userPaste(ta, { text: " 粘贴的上下文" });
        assert.equal(ta.value, "/alpha 粘贴的上下文");

        await React.act(async () => {
          h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
          await flushMicrotasks();
          dom.flushAnimationFrames();
        });

        assert.equal(ta.value, "/alpha 粘贴的上下文");
        assert.equal(app.state.attachmentsByOwner[mode.attKey].length, 1);
      } finally {
        app.unmount();
      }
    });

    await test(`concurrent file paste (${mode.label}) bumps revision and preserves draft + new attachment`, async () => {
      const h = createHarness();
      const app = mountAgentComposerApp(h, mode.initialSelected);
      try {
        await selectSkillByTrigger(app, "mouse", "alpha");
        const ta = app.getTextarea();
        await userPaste(ta, { files: [{ name: "pasted-diagram.png" }] });
        assert.ok(app.state.attachmentsByOwner[mode.attKey].includes("pasted-diagram.png"));

        await React.act(async () => {
          h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
          await flushMicrotasks();
          dom.flushAnimationFrames();
        });

        assert.equal(ta.value, "/alpha", "Late skill read must not overwrite after file paste");
        assert.ok(app.state.attachmentsByOwner[mode.attKey].includes("pasted-diagram.png"));
      } finally {
        app.unmount();
      }
    });
  }

  // ── 6. Concurrent multiline edit (Alt+Enter & Shift+Enter) ──
  for (const mode of [
    { label: "existing conversation", initialSelected: "conv-1" },
    { label: "new-chat composer", initialSelected: "" },
  ]) {
    await test(`concurrent multiline edit via Alt+Enter (${mode.label}) preserves multiline text & caret`, async () => {
      const h = createHarness();
      const app = mountAgentComposerApp(h, mode.initialSelected);
      try {
        await selectSkillByTrigger(app, "mouse", "alpha");
        const ta = app.getTextarea();
        await userTypeInto(ta, "第一行内容", 5, 5);
        await userKeyDown(ta, { key: "Enter", altKey: true });
        await React.act(async () => {
          dom.flushAnimationFrames();
        });
        await userTypeInto(ta, "第一行内容\n第二行要求", 11, 11);

        await React.act(async () => {
          h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
          await flushMicrotasks();
          dom.flushAnimationFrames();
        });

        assert.equal(ta.value, "第一行内容\n第二行要求");
        assert.equal(ta.selectionStart, 11);
        assert.equal(app.state.sentMessages.length, 0);
      } finally {
        app.unmount();
      }
    });
  }

  // ── 7. Concurrent undo-edit (type extra text, then undo back to exact original "/alpha") ──
  for (const mode of [
    { label: "existing conversation", initialSelected: "conv-1" },
    { label: "new-chat composer", initialSelected: "" },
  ]) {
    await test(`concurrent undo-edit back to exact '/alpha' (${mode.label}) still blocks stale skill overwrite`, async () => {
      const h = createHarness();
      const app = mountAgentComposerApp(h, mode.initialSelected);
      try {
        await selectSkillByTrigger(app, "mouse", "alpha");
        const ta = app.getTextarea();
        await userTypeInto(ta, "/alpha补充", 8, 8);
        // Undo back to exact original text and exact original caret position!
        await userTypeInto(ta, "/alpha", 6, 6);

        await React.act(async () => {
          h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
          await flushMicrotasks();
          dom.flushAnimationFrames();
        });

        assert.equal(ta.value, "/alpha", "Edit revision must prevent overwrite even after undo back to identical text");
      } finally {
        app.unmount();
      }
    });
  }

  // ── 8. Concurrent clear (delete to empty "") ──
  for (const mode of [
    { label: "existing conversation", initialSelected: "conv-1" },
    { label: "new-chat composer", initialSelected: "" },
  ]) {
    await test(`concurrent clear to empty string (${mode.label}) keeps composer empty`, async () => {
      const h = createHarness();
      const app = mountAgentComposerApp(h, mode.initialSelected);
      try {
        await selectSkillByTrigger(app, "mouse", "alpha");
        const ta = app.getTextarea();
        await userTypeInto(ta, "", 0, 0);

        await React.act(async () => {
          h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
          await flushMicrotasks();
          dom.flushAnimationFrames();
        });

        assert.equal(ta.value, "");
      } finally {
        app.unmount();
      }
    });
  }

  // ── 9. Concurrent send-then-new-draft (NO resurrection of sent text!) ──
  for (const mode of [
    { label: "existing conversation", initialSelected: "conv-1" },
    { label: "new-chat composer", initialSelected: "" },
  ]) {
    await test(`send-then-new-draft (${mode.label}) does not resurrect sent text or overwrite new draft`, async () => {
      const h = createHarness();
      const app = mountAgentComposerApp(h, mode.initialSelected);
      try {
        await selectSkillByTrigger(app, "mouse", "alpha");
        const ta = app.getTextarea();
        await userTypeInto(ta, "立刻发送的问题", 7, 7);
        await userKeyDown(ta, { key: "Enter", keyCode: 13 });
        assert.equal(app.state.sentMessages.length, 1);
        assert.equal(app.state.sentMessages[0].text, "立刻发送的问题");
        assert.equal(ta.value, "");

        await userTypeInto(ta, "第二条全新草稿", 7, 7);
        await React.act(async () => {
          h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
          await flushMicrotasks();
          dom.flushAnimationFrames();
        });

        assert.equal(ta.value, "第二条全新草稿");
        assert.equal(app.state.sentMessages.length, 1);
      } finally {
        app.unmount();
      }
    });

    await test(`send-then-empty (${mode.label}) leaves composer empty (no resurrection)`, async () => {
      const h = createHarness();
      const app = mountAgentComposerApp(h, mode.initialSelected);
      try {
        await selectSkillByTrigger(app, "mouse", "alpha");
        const ta = app.getTextarea();
        await userTypeInto(ta, "发送完就留空", 6, 6);
        await userKeyDown(ta, { key: "Enter", keyCode: 13 });
        assert.equal(app.state.sentMessages.length, 1);
        assert.equal(ta.value, "");

        await React.act(async () => {
          h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
          await flushMicrotasks();
          dom.flushAnimationFrames();
        });

        assert.equal(ta.value, "");
      } finally {
        app.unmount();
      }
    });
  }

  // ── 10. Switch away and back (conv-1 -> conv-2 -> conv-1; new-chat -> conv-1 -> new-chat; project draft switch) ──
  await test("switch away and back (conv-1 -> conv-2 -> conv-1) ignores stale in-flight read without focus steal", async () => {
    const h = createHarness();
    const app = mountAgentComposerApp(h, "conv-1");
    try {
      await selectSkillByTrigger(app, "mouse", "alpha");
      await React.act(async () => {
        app.state.controls.setSelected("conv-2");
      });
      await React.act(async () => {
        app.state.controls.setSelected("conv-1");
      });
      const ta = app.getTextarea();
      ta.focus();

      await React.act(async () => {
        h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
        await flushMicrotasks();
        dom.flushAnimationFrames();
      });

      assert.equal(ta.value, "/alpha", "Stale request from before switching away must not overwrite");
      assert.equal(app.state.notices.length, 0, "Target-switched stale request should stay silent");
    } finally {
      app.unmount();
    }
  });

  await test("new-chat -> existing conversation -> resolve does not cross-write either target or steal focus", async () => {
    const h = createHarness();
    const app = mountAgentComposerApp(h, "");
    try {
      await selectSkillByTrigger(app, "mouse", "alpha");
      await React.act(async () => {
        app.state.controls.setSelected("conv-1");
      });
      const convTa = app.getTextarea();
      convTa.focus();
      await userTypeInto(convTa, "会话一正在写", 6, 6);

      await React.act(async () => {
        h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
        await flushMicrotasks();
        dom.flushAnimationFrames();
      });

      assert.equal(convTa.value, "会话一正在写");
      assert.equal(app.state.controls.readDraft(""), "/alpha", "Background new-chat draft must not be silently clobbered");
      assert.equal(dom.document.activeElement, convTa);
    } finally {
      app.unmount();
    }
  });

  await test("new-chat switch away and back ('' -> project-draft:p1 -> '') invalidates stale request", async () => {
    const h = createHarness();
    const app = mountAgentComposerApp(h, "");
    try {
      await selectSkillByTrigger(app, "mouse", "alpha");
      await React.act(async () => {
        app.state.controls.setNewChatProjectId("p1");
      });
      await React.act(async () => {
        app.state.controls.setNewChatProjectId(null);
      });
      const ta = app.getTextarea();
      ta.focus();

      await React.act(async () => {
        h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
        await flushMicrotasks();
        dom.flushAnimationFrames();
      });

      assert.equal(ta.value, "/alpha");
    } finally {
      app.unmount();
    }
  });

  // ── 11. Plugin uninstall while pending preserves existing error notice ──
  await test("plugin uninstall while pending preserves existing error notice and refreshes catalog", async () => {
    const h = createHarness();
    const app = mountAgentComposerApp(h, "conv-1");
    try {
      await selectSkillByTrigger(app, "mouse", "pkg-skill");
      assert.equal(h.readCalls.length, 1);

      // Plugin uninstalled while skill draft read is in flight (no user edit / blur)
      h.setPluginInstalled(false);

      await React.act(async () => {
        h.readCalls[0].deferred.resolve({ text: "PKG_SKILL_BODY", version: "v1" });
        await flushMicrotasks();
        dom.flushAnimationFrames();
      });

      const ta = app.getTextarea();
      assert.equal(ta.value, "/pkg-skill", "Uninstalled plugin skill must NOT be inserted");
      assert.equal(h.refreshCalls.length, 1, "Expected refreshInstalledCatalog to be called");
      assert.equal(app.state.errors.length, 1);
      assert.match(app.state.errors[0].msg, /插件状态已变化/);
    } finally {
      app.unmount();
    }
  });

  // ── 12. Blur / focus moved elsewhere while pending AND blur between resolve & rAF ──
  await test("focus moved to another element while pending skips overwrite and does NOT steal focus", async () => {
    const h = createHarness();
    const app = mountAgentComposerApp(h, "conv-1");
    try {
      await selectSkillByTrigger(app, "mouse", "alpha");
      const ta = app.getTextarea();
      const other = app.getOtherInput();
      other.focus();
      assert.equal(dom.document.activeElement, other);

      await React.act(async () => {
        h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
        await flushMicrotasks();
        dom.flushAnimationFrames();
      });

      assert.equal(ta.value, "/alpha");
      assert.equal(dom.document.activeElement, other, "Must NEVER steal focus back from external element");
    } finally {
      app.unmount();
    }
  });

  await test("textarea blur (activeElement=body) while pending skips overwrite and keeps body focused", async () => {
    const h = createHarness();
    const app = mountAgentComposerApp(h, "conv-1");
    try {
      await selectSkillByTrigger(app, "mouse", "alpha");
      const ta = app.getTextarea();
      ta.blur();
      assert.equal(dom.document.activeElement, dom.document.body);

      await React.act(async () => {
        h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
        await flushMicrotasks();
        dom.flushAnimationFrames();
      });

      assert.equal(ta.value, "/alpha");
      assert.equal(dom.document.activeElement, dom.document.body);
    } finally {
      app.unmount();
    }
  });

  await test("rAF guard: blur after resolve but before rAF does NOT steal focus back", async () => {
    const h = createHarness();
    const app = mountAgentComposerApp(h, "conv-1");
    try {
      await selectSkillByTrigger(app, "enter", "alpha");
      const other = app.getOtherInput();

      await React.act(async () => {
        h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
        await flushMicrotasks();
      });
      other.focus();
      assert.equal(dom.document.activeElement, other);

      await React.act(async () => {
        dom.flushAnimationFrames();
      });
      assert.equal(dom.document.activeElement, other, "rAF must NOT steal focus after user moved focus away");
    } finally {
      app.unmount();
    }
  });

  // ── 13. Out-of-order Request A (slow) vs Request B (fast) + stale A error not clearing B ──
  await test("out-of-order: slow A superseded by edit+fast B -> B applies, late A resolve ignored silently", async () => {
    const h = createHarness();
    const app = mountAgentComposerApp(h, "conv-1");
    try {
      await selectSkillByTrigger(app, "mouse", "alpha");
      assert.equal(h.readCalls.length, 1);

      // Edit to /beta and pick B while A is still pending
      await selectSkillByTrigger(app, "mouse", "beta");
      assert.equal(h.readCalls.length, 2);

      // B resolves FIRST
      await React.act(async () => {
        h.readCalls[1].deferred.resolve({ text: "SKILL_BETA_FAST", version: "tok-beta-1" });
        await flushMicrotasks();
        dom.flushAnimationFrames();
      });
      const ta = app.getTextarea();
      assert.equal(ta.value, "SKILL_BETA_FAST");

      // Slow A resolves LATER
      await React.act(async () => {
        h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_SLOW", version: "tok-alpha-1" });
        await flushMicrotasks();
        dom.flushAnimationFrames();
      });

      assert.equal(ta.value, "SKILL_BETA_FAST", "Late slow A must NOT overwrite fast B");
      assert.equal(app.state.errors.length, 0);
      assert.equal(app.state.notices.length, 0, "Superseded A must stay silent");
    } finally {
      app.unmount();
    }
  });

  await test("out-of-order: direct pick A then B -> stale A rejects while B pending (must NOT clear B pending or show error)", async () => {
    const h = createHarness();
    const app = mountAgentComposerApp(h, "conv-1");
    try {
      const ta = app.getTextarea();
      ta.focus();
      await userTypeInto(ta, "/", 1, 1);
      const optA = app.getSkillOption("alpha");
      const optB = app.getSkillOption("beta");
      assert.ok(optA && optB);

      await userMouseClickOption(optA);
      assert.equal(h.readCalls.length, 1);
      assert.equal(app.state.controls.getActiveSlash().pending, true);
      assert.equal(optB.disabled, false, "Other skill options stay selectable to supersede a slow skill read");

      await userMouseClickOption(optB);
      assert.equal(h.readCalls.length, 2);
      assert.equal(app.state.controls.getActiveSlash().pending, true);

      // Stale A FAILS while B is STILL pending!
      await React.act(async () => {
        h.readCalls[0].deferred.reject(new Error("stale A network timeout"));
        await flushMicrotasks();
      });

      assert.equal(app.state.errors.length, 0, "Stale A error must NOT surface while B is active");
      assert.equal(app.state.controls.getActiveSlash().pending, true, "Stale A error must NOT clear B pending state");

      // Now B resolves cleanly!
      await React.act(async () => {
        h.readCalls[1].deferred.resolve({ text: "SKILL_BETA_CLEAN", version: "tok-beta-1" });
        await flushMicrotasks();
        dom.flushAnimationFrames();
      });

      assert.equal(ta.value, "SKILL_BETA_CLEAN");
      assert.equal(app.state.controls.getActiveSlash().pending, false);
      assert.equal(app.state.errors.length, 0);
    } finally {
      app.unmount();
    }
  });

  await test("out-of-order: B resolves first, then slow A rejects -> stale A error does NOT clobber B", async () => {
    const h = createHarness();
    const app = mountAgentComposerApp(h, "conv-1");
    try {
      await selectSkillByTrigger(app, "mouse", "alpha");
      await selectSkillByTrigger(app, "mouse", "beta");

      await React.act(async () => {
        h.readCalls[1].deferred.resolve({ text: "SKILL_BETA_DONE", version: "tok-beta-1" });
        await flushMicrotasks();
        dom.flushAnimationFrames();
      });
      assert.equal(app.getTextarea().value, "SKILL_BETA_DONE");

      await React.act(async () => {
        h.readCalls[0].deferred.reject(new Error("late A failure"));
        await flushMicrotasks();
      });

      assert.equal(app.getTextarea().value, "SKILL_BETA_DONE");
      assert.equal(app.state.errors.length, 0);
    } finally {
      app.unmount();
    }
  });

  // ── 14. Synthetic IME composition (existing + new-chat) ──
  for (const mode of [
    { label: "existing conversation", initialSelected: "conv-1" },
    { label: "new-chat composer", initialSelected: "" },
  ]) {
    await test(`[SYNTHETIC IME] compositionstart -> resolve pending skill -> Enter confirms only -> compositionend -> Enter sends once (${mode.label})`, async () => {
      const h = createHarness();
      const app = mountAgentComposerApp(h, mode.initialSelected);
      try {
        await selectSkillByTrigger(app, "mouse", "alpha");
        const ta = app.getTextarea();

        // Start synthetic IME composition
        await React.act(async () => {
          ta.dispatchEvent(new dom.window.CompositionEvent("compositionstart", { data: "" }));
        });
        assert.equal(app.state.controls.getComposing(), true);

        // Pending skill read resolves mid-composition!
        await React.act(async () => {
          h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_BODY", version: "tok-alpha-1" });
          await flushMicrotasks();
          dom.flushAnimationFrames();
        });

        assert.equal(ta.value, "/alpha", "Late skill read MUST NOT overwrite draft during IME composition");
        assert.equal(dom.document.activeElement, ta);

        // Enter during composition confirms candidate only (0 sends)
        await userKeyDown(ta, { key: "Enter", keyCode: 229, isComposing: true });
        assert.equal(app.state.sentMessages.length, 0, "Enter during composition must NOT send");

        // End synthetic IME composition & commit composed user text
        await React.act(async () => {
          ta.dispatchEvent(new dom.window.CompositionEvent("compositionend", { data: "中文补充要求" }));
        });
        assert.equal(app.state.controls.getComposing(), false);
        await userTypeInto(ta, "中文补充要求", 6, 6);
        assert.equal(ta.value, "中文补充要求");

        // Subsequent Enter sends exactly once
        await userKeyDown(ta, { key: "Enter", keyCode: 13, isComposing: false });
        assert.equal(app.state.sentMessages.length, 1);
        assert.equal(app.state.sentMessages[0].text, "中文补充要求");
      } finally {
        app.unmount();
      }
    });
  }

  // ── 15. Built-in slash commands, normal multiline input, and P0 rewind draft restore preserved ──
  await test("built-in /clear command still executes and clears draft cleanly", async () => {
    const h = createHarness();
    const app = mountAgentComposerApp(h, "conv-1");
    try {
      const ta = app.getTextarea();
      ta.focus();
      await userTypeInto(ta, "/clear", 6, 6);
      await userKeyDown(ta, { key: "Enter", keyCode: 13 });
      assert.equal(ta.value, "");
      assert.equal(app.state.builtinRuns.length, 1);
      assert.equal(app.state.builtinRuns[0].name, "clear");
    } finally {
      app.unmount();
    }
  });

  await test("normal multiline input (Alt+Enter and Shift+Enter) works without sending", async () => {
    const h = createHarness();
    const app = mountAgentComposerApp(h, "conv-1");
    try {
      const ta = app.getTextarea();
      ta.focus();
      await userTypeInto(ta, "第一行第二行", 3, 3);
      const altEv = await userKeyDown(ta, { key: "Enter", altKey: true });
      await React.act(async () => {
        dom.flushAnimationFrames();
      });
      assert.equal(altEv.defaultPrevented, true);
      assert.equal(ta.value, "第一行\n第二行");
      assert.equal(ta.selectionStart, 4);
      assert.equal(app.state.sentMessages.length, 0);

      const shiftEv = await userKeyDown(ta, { key: "Enter", shiftKey: true });
      assert.equal(shiftEv.defaultPrevented, false, "Shift+Enter must allow native newline");
      assert.equal(app.state.sentMessages.length, 0);
    } finally {
      app.unmount();
    }
  });

  await test("P0 rewind draft restore (restoreDraftToComposer) is preserved and protected from late skill overwrite", async () => {
    const h = createHarness();
    const app = mountAgentComposerApp(h, "conv-1");
    try {
      await selectSkillByTrigger(app, "mouse", "alpha");
      // P0 rewind restores the rewound user message into composer while skill read is still pending
      await React.act(async () => {
        app.state.controls.rewindRestoreDraft("conv-1", "rewind-op-1", "被撤回恢复的用户原消息");
      });
      const ta = app.getTextarea();
      assert.equal(ta.value, "被撤回恢复的用户原消息");

      await React.act(async () => {
        h.readCalls[0].deferred.resolve({ text: "SKILL_ALPHA_LATE", version: "tok-alpha-1" });
        await flushMicrotasks();
        dom.flushAnimationFrames();
      });

      assert.equal(ta.value, "被撤回恢复的用户原消息", "Late skill read must NOT overwrite P0 rewind restored draft");
    } finally {
      app.unmount();
    }
  });

  // ── 15b. M0-7: Menu-selected custom slash command without argsHint re-checks blocked state ──
  const noArgCmd = [{ name: "quick", desc: "Quick no-arg custom command", args: "", level: "项目", source: "repo" }];
  for (const trigger of ["mouse", "enter"]) {
    await test(`M0-7 menu-selected custom command without argsHint (${trigger}): becomes blocked during async expansion -> keeps draft, 0 sends`, async () => {
      const h = createHarness({ customCommands: noArgCmd, deferExpand: true });
      const app = mountAgentComposerApp(h, "", true, { useProductionNewChatOnSendExpanded: true });
      try {
        const ta = app.getTextarea();
        ta.focus();
        await userTypeInto(ta, "/quick", 6, 6);
        if (trigger === "mouse") {
          const opt = app.getSkillOption("quick");
          assert.ok(opt, "Expected custom command option /quick");
          await userMouseClickOption(opt);
        } else {
          await userKeyDown(ta, { key: "Enter", keyCode: 13 });
        }
        assert.equal(h.expandCalls.length, 1);
        assert.equal(app.state.controls.getNewChatSlash().pending, true);

        // Target becomes blocked while expandSlashCommand is in flight
        app.state.creationBlocked = "正在创建会话，请稍候。";

        await React.act(async () => {
          h.expandCalls[0].deferred.resolve({ text: "EXPANDED_QUICK_PROMPT" });
          await flushMicrotasks();
          dom.flushAnimationFrames();
        });

        assert.equal(ta.value, "/quick", "Original draft must be preserved when blocked during async expansion");
        assert.equal(app.state.controls.readDraft(""), "/quick");
        assert.deepEqual(app.state.sentMessages, [], "0 sends must occur when blocked during expansion");
        assert.equal(app.state.controls.getNewChatSlash().pending, false);
        assert.equal(app.state.errors.length, 1);
        assert.match(app.state.errors[0].msg, /正在创建会话/);
      } finally {
        app.unmount();
      }
    });
  }

  await test("M0-7 defense-in-depth: AgentHome newChatSlash.onSendExpanded re-checks getNewChatBlockedReason even without canSendReason", async () => {
    const h = createHarness({ customCommands: noArgCmd, deferExpand: true });
    const app = mountAgentComposerApp(h, "", true, {
      useProductionNewChatOnSendExpanded: true,
      omitCanSendReason: true,
    });
    try {
      const ta = app.getTextarea();
      ta.focus();
      await userTypeInto(ta, "/quick", 6, 6);
      const opt = app.getSkillOption("quick");
      assert.ok(opt);
      await userMouseClickOption(opt);
      assert.equal(h.expandCalls.length, 1);

      app.state.creationBlocked = "正在准备项目，请稍候。";
      await React.act(async () => {
        h.expandCalls[0].deferred.resolve({ text: "EXPANDED_QUICK_PROMPT" });
        await flushMicrotasks();
        dom.flushAnimationFrames();
      });

      assert.equal(ta.value, "/quick", "newChatSlash.onSendExpanded must not overwrite draft when blocked");
      assert.equal(app.state.controls.readDraft(""), "/quick");
      assert.deepEqual(app.state.sentMessages, [], "newChatSlash.onSendExpanded must not send when blocked");
      assert.equal(app.state.controls.getNewChatSlash().pending, false);
    } finally {
      app.unmount();
    }
  });

  await test("M0-7 menu-selected custom command without argsHint still expands and sends when unblocked", async () => {
    const h = createHarness({ customCommands: noArgCmd, deferExpand: true });
    const app = mountAgentComposerApp(h, "", true, { useProductionNewChatOnSendExpanded: true });
    try {
      const ta = app.getTextarea();
      ta.focus();
      await userTypeInto(ta, "/quick", 6, 6);
      await userKeyDown(ta, { key: "Enter", keyCode: 13 });
      assert.equal(h.expandCalls.length, 1);

      await React.act(async () => {
        h.expandCalls[0].deferred.resolve({ text: "EXPANDED_QUICK_PROMPT" });
        await flushMicrotasks();
        dom.flushAnimationFrames();
      });

      assert.deepEqual(app.state.sentMessages.map((row) => row.text), ["EXPANDED_QUICK_PROMPT"]);
      assert.equal(ta.value, "");
      assert.equal(app.state.errors.length, 0);
      assert.equal(app.state.controls.getNewChatSlash().pending, false);
    } finally {
      app.unmount();
    }
  });

  // ── 16. Verify AgentHome.tsx production bindings & P1-19 null-safe scheduledWaiting.reason guard ──
  await test("AgentHome.tsx wires draftTarget/draftRevision/readDraftRevision/onNotice, preserves P0 rewind, and guards null scheduledWaiting.reason", async () => {
    const src = fs.readFileSync(path.join(rendererDir, "src/AgentHome.tsx"), "utf8");
    // activeSlash & newChatSlash both pass draftTarget, draftRevision, readDraftRevision, onNotice
    assert.match(src, /const activeSlash = useComposerSlash\(\{[\s\S]*?draftTarget:\s*selected,[\s\S]*?draftRevision:\s*draftEditRevisions\[selected\]\s*\?\?\s*0,[\s\S]*?readDraftRevision:\s*\(\)\s*=>\s*readDraftEditRevision\(selected\),[\s\S]*?onNotice:/);
    assert.match(src, /const newChatSlash = useComposerSlash\(\{[\s\S]*?draftTarget:\s*!selected\s*\?\s*inputOwner\s*:\s*"",[\s\S]*?draftRevision:\s*!selected\s*\?\s*\(draftEditRevisions\[inputOwner\]\s*\?\?\s*0\)\s*:\s*0,[\s\S]*?readDraftRevision:\s*\(\)\s*=>\s*\(!selected\s*\?\s*readDraftEditRevision\(inputOwner\)\s*:\s*0\),[\s\S]*?onSendExpanded:\s*async\s*\(expandedText\)\s*=>\s*\{[\s\S]*?getNewChatBlockedReason\(\)[\s\S]*?setDrafts\([\s\S]*?onNotice:/);
    // P0 rewind undo banner & restoreDraftToComposer intact
    assert.match(src, /composer-rewind-undo-bar/);
    assert.match(src, /handleUndoRewind/);
    assert.match(src, /bumpDraftEditRevision\(owner\);\s*restoreDraftToComposer\(/);
    // Null-safe & type-safe scheduledWaiting.reason.trim() guard (coordinates with P1-19)
    assert.match(src, /typeof thread\?\.scheduledWaiting\?\.reason === "string"\s*\?\s*thread\.scheduledWaiting\.reason\.trim\(\)\s*:\s*""/);
  });

  const passed = results.filter((r) => r.ok).length;
  const failed = results.filter((r) => !r.ok).length;
  console.log(`\nSummary: ${passed}/${results.length} passed, ${failed} failed.`);
  console.log("Note: IME cases used synthetic DOM CompositionEvent/KeyboardEvent in Node; live Electron & real OS IME are not executed by this script.");
  if (failed > 0) process.exit(1);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
