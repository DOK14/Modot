/**
 * Batch 19 M6-4 Node CJS UI & i18n parity test suite (<= 400L).
 * Verifies traceUiMessages.ts ZH/EN parity, pure replay/client helpers,
 * real React 19 DesktopTraceReplay stepping/redaction/export DOM flows, and token hygiene.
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
      Object.assign(this, init);
    }
    preventDefault() { if (this.cancelable) this.defaultPrevented = true; }
    stopPropagation() { this.cancelBubble = true; }
  }
  class MiniMouseEvent extends MiniEvent {
    constructor(type, init = {}) { super(type, { bubbles: true, cancelable: true, button: 0, ...init }); }
  }
  class MiniEventTarget {
    constructor() { this._l = new Map(); }
    addEventListener(type, listener, opts) {
      if (!listener) return;
      const cap = typeof opts === "boolean" ? opts : Boolean(opts?.capture);
      const arr = this._l.get(type) || [];
      if (!arr.some(e => e.listener === listener && e.cap === cap)) { arr.push({ listener, cap }); this._l.set(type, arr); }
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
        if (e.cap === cap) { ev.currentTarget = this; e.listener.call(this, ev); }
      }
    }
    dispatchEvent(ev) {
      ev.target = this;
      const chain = [];
      for (let cur = this; cur; cur = cur.parentNode || (cur.nodeType === 9 ? cur.defaultView : null)) chain.push(cur);
      for (let i = chain.length - 1; i >= 1; i--) { chain[i]._fire(ev, true); if (ev.cancelBubble) return !ev.defaultPrevented; }
      this._fire(ev, true);
      this._fire(ev, false);
      if (!ev.cancelBubble && ev.bubbles) {
        for (let i = 1; i < chain.length; i++) { chain[i]._fire(ev, false); if (ev.cancelBubble) break; }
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
    get textContent() { return this.nodeType === 3 || this.nodeType === 8 ? (this._data ?? "") : this.childNodes.map(c => c.textContent).join(""); }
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
      if (idx >= 0) this.childNodes.splice(idx, 0, child); else this.childNodes.push(child);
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
      this.type = "";
      this.value = "";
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
      if (k === "value") this.value = s;
    }
    getAttribute(name) { const k = String(name).toLowerCase(); return this._attrs.has(k) ? this._attrs.get(k) : null; }
    hasAttribute(name) { return this._attrs.has(String(name).toLowerCase()); }
    removeAttribute(name) { const k = String(name).toLowerCase(); this._attrs.delete(k); if (k === "disabled") this.disabled = false; }
    click() { if (!this.disabled) this.dispatchEvent(new MiniMouseEvent("click")); }
    querySelectorAll(sel) {
      const out = [];
      const walk = n => { for (const c of n.childNodes) if (c.nodeType === 1) { if (matches(c, sel)) out.push(c); walk(c); } };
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
    }
    createElement(tag) { return new MiniElement(tag, this); }
    createElementNS(ns, tag) { return new MiniElement(tag, this, ns); }
    createTextNode(text) { return new MiniText(text, this); }
    createComment(text) { return new MiniComment(text, this); }
  }
  const win = new MiniEventTarget();
  const doc = new MiniDocument(win);
  Object.assign(win, {
    document: doc, window: win, Event: MiniEvent, MouseEvent: MiniMouseEvent, Node: MiniNode,
    HTMLElement: MiniElement, HTMLInputElement: MiniElement, HTMLButtonElement: MiniElement,
    SVGElement: MiniElement, HTMLIFrameElement: class extends MiniElement {},
    navigator: { userAgent: "node-test", languages: [locale], clipboard: { writeText: async () => {} } },
    workbench: {
      displayLanguage: async () => ({ preference: locale, locale }),
      request: async () => ({ status: 200, body: { ok: true } }),
    },
  });
  return { win, doc, MiniEvent, MiniMouseEvent };
}

function createTsLoader(globals) {
  const cache = new Map();
  function load(filePath) {
    const resolved = path.resolve(filePath);
    if (cache.has(resolved)) return cache.get(resolved).exports;
    if (resolved.endsWith(".css")) return {};
    const out = ts.transpileModule(fs.readFileSync(resolved, "utf8"), {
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
    vm.runInNewContext(out, {
      exports: mod.exports, module: mod, require: localRequire, console, Date, Blob, URL, URLSearchParams, TextEncoder,
      crypto: { randomUUID: () => crypto.randomUUID(), subtle: crypto.webcrypto.subtle },
      setTimeout, clearTimeout, ...globals,
    }, { filename: resolved });
    return mod.exports;
  }
  return { load };
}

const flush = async (n = 6) => { for (let i = 0; i < n; i++) await new Promise(r => setTimeout(r, 10)); };

async function runTests() {
  const dom = createMiniDom("zh-CN");
  let clipboardText = "";
  dom.win.navigator.clipboard = { writeText: async txt => { clipboardText = txt; } };
  Object.assign(globalThis, {
    window: dom.win, document: dom.doc, HTMLElement: dom.win.HTMLElement, HTMLInputElement: dom.win.HTMLInputElement,
    HTMLIFrameElement: dom.win.HTMLIFrameElement, Node: dom.win.Node, Event: dom.MiniEvent, MouseEvent: dom.MiniMouseEvent,
    localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  });
  Object.defineProperty(globalThis, "navigator", { value: dom.win.navigator, configurable: true, writable: true });

  const loader = createTsLoader({
    window: dom.win, document: dom.doc, navigator: dom.win.navigator, localStorage: globalThis.localStorage,
    HTMLElement: dom.win.HTMLElement, Node: dom.win.Node, queueMicrotask,
  });
  const React = rendererRequire("react");
  const ReactDOMClient = rendererRequire("react-dom/client");
  const traceI18n = loader.load(path.join(RENDERER_SRC, "traceUiMessages.ts"));
  const clientMod = loader.load(path.join(RENDERER_SRC, "client.ts"));
  const replayMod = loader.load(path.join(RENDERER_SRC, "DesktopTraceReplay.tsx"));
  const uiLangMod = loader.load(path.join(RENDERER_SRC, "UiLanguage.tsx"));
  const uiMod = loader.load(path.join(RENDERER_SRC, "ui", "index.ts"));

  // 1. 100% ZH/EN key & placeholder parity in traceUiMessages.ts
  const zhKeys = Object.keys(traceI18n.traceChinese).sort();
  const enKeys = Object.keys(traceI18n.traceEnglish).sort();
  assert.deepEqual(zhKeys, enKeys, "traceChinese and traceEnglish keys must match 100%");
  assert.ok(zhKeys.length >= 20, `Expected >= 20 keys, got ${zhKeys.length}`);
  const varsOf = s => [...String(s).matchAll(/\{(\w+)\}/g)].map(m => m[1]).sort();
  for (const key of zhKeys) {
    assert.ok(traceI18n.traceChinese[key].trim().length > 0 && traceI18n.traceEnglish[key].trim().length > 0);
    assert.deepEqual(varsOf(traceI18n.traceChinese[key]), varsOf(traceI18n.traceEnglish[key]), `Placeholder mismatch: ${key}`);
  }
  assert.equal(traceI18n.traceTranslator("zh-CN")("第 {current} / {total} 步", { current: 2, total: 5 }), "第 2 / 5 步");
  assert.equal(traceI18n.traceTranslator("en")("第 {current} / {total} 步", { current: 2, total: 5 }), "Step 2 / 5");

  // 2. Pure helpers + client.ts trace helpers
  assert.equal(replayMod.clampTraceIndex(-3, 5), 0);
  assert.equal(replayMod.clampTraceIndex(9, 5), 4);
  assert.equal(replayMod.stepTraceIndex(1, 1, 3), 2);
  assert.equal(replayMod.resolveTraceStepStatus({ ok: true, errorCode: "", effectVerified: true }), "ok");
  assert.equal(replayMod.resolveTraceStepStatus({ ok: true, errorCode: "", effectVerified: false }), "effect_unverified");
  assert.equal(replayMod.resolveTraceStepStatus({ ok: false, errorCode: "stale_snapshot", effectVerified: null }), "failed");
  assert.equal(replayMod.shortObsHash("abcdef1234567890"), "abcdef12");
  assert.equal(replayMod.formatTraceBytes(2048), "2 KB");
  assert.equal(clientMod.desktopTraceFrameUrl("sess 1", "step_0001_ab"), "/api/v2/desktop/trace/sess%201/frame/step_0001_ab");

  const reqLog = [];
  dom.win.workbench.request = async req => {
    reqLog.push(req);
    if (req.path.includes("/export-bench")) return { status: 200, body: { ok: true, filename: "t.cu-bench.json", benchCase: { schema_version: 1 } } };
    if (req.path.includes("/frame/")) return { status: 200, body: { ok: true, stepId: "step_1", mime: "image/jpeg", bytes: 12, sha256: "abc", cacheControl: "no-store", dataUrl: "data:image/jpeg;base64,AA==" } };
    return { status: 200, body: { ok: true, conversationId: "s1", steps: [], totalSteps: 0, totalBytes: 0, maxSteps: 100, maxBytes: 12582912 } };
  };
  await clientMod.getDesktopTrace("s1", 50);
  await clientMod.getDesktopTraceFrame("s1", "step_1");
  await clientMod.exportDesktopTraceBench("s1", { title: "Demo" });
  assert.equal(reqLog[0].path, "/api/v2/desktop/trace/s1?limit=50");
  assert.equal(reqLog[1].path, "/api/v2/desktop/trace/s1/frame/step_1");
  assert.equal(reqLog[2].path, "/api/v2/desktop/trace/s1/export-bench");
  assert.equal(reqLog[2].method, "POST");

  // 3. Real React 19 DesktopTraceReplay DOM test (stepping, redaction placeholder, caching, export)
  const fixtureTrace = {
    ok: true, conversationId: "sess_ui_1", totalSteps: 3, totalBytes: 42000, maxSteps: 100, maxBytes: 12 * 1024 * 1024,
    steps: [
      { stepId: "step_0001_aaa", seq: 1, ts: 1700000001, stepKind: "observe", targetId: "win:1", targetTitle: "Notes Editor", targetExe: "notepad.exe", action: "observe", params: {}, ok: true, errorCode: "", effectVerified: true, elapsedMs: 45, obsHash: "deadbeef12345678", hasThumbnail: true, thumbnailFile: "step_0001_aaa.jpg", redacted: false, sensitive: false },
      { stepId: "step_0002_bbb", seq: 2, ts: 1700000002, stepKind: "act", targetId: "win:2", targetTitle: "[已隐藏敏感窗口标题]", targetExe: "", action: "type", params: {}, ok: true, errorCode: "", effectVerified: null, elapsedMs: 18, obsHash: "1122334455667788", hasThumbnail: false, thumbnailFile: null, redacted: true, sensitive: true },
      { stepId: "step_0003_ccc", seq: 3, ts: 1700000003, stepKind: "act", targetId: "win:1", targetTitle: "Notes Editor", targetExe: "notepad.exe", action: "click", params: {}, ok: false, errorCode: "stale_snapshot", effectVerified: false, elapsedMs: 72, obsHash: "99aabbccddeeff00", hasThumbnail: false, thumbnailFile: null, redacted: false, sensitive: false },
    ],
  };
  const frameCalls = [];
  const exportCalls = [];
  let exportedResult = null;
  const host = dom.doc.createElement("div");
  dom.doc.body.appendChild(host);
  const root = ReactDOMClient.createRoot(host);
  root.render(
    React.createElement(uiLangMod.UiLanguageProvider, null,
      React.createElement(uiMod.ToastProvider, null,
        React.createElement(replayMod.DesktopTraceReplay, {
          conversationId: "sess_ui_1",
          defaultTitle: "Notes Regression",
          fetchTrace: async () => fixtureTrace,
          fetchFrame: async (_sid, stepId) => {
            frameCalls.push(stepId);
            return { ok: true, stepId, mime: "image/jpeg", bytes: 128, sha256: "abc", cacheControl: "no-store", dataUrl: "data:image/jpeg;base64,RkFLRQ==" };
          },
          exportBench: async (sid, opts) => {
            exportCalls.push({ sid, opts });
            return { ok: true, filename: "trace_notes_01.cu-bench.json", benchCase: { schema_version: 1, task: { id: "trace_notes_01" } } };
          },
          onExportSuccess: res => { exportedResult = res; },
        }),
      ),
    ),
  );
  await flush();

  assert.equal(host.querySelector("[data-trace-counter='true']").textContent.trim(), "1 / 3");
  assert.equal(host.querySelector("[data-trace-prev='true']").disabled, true);
  assert.equal(host.querySelector("[data-trace-frame-img='true']").getAttribute("src"), "data:image/jpeg;base64,RkFLRQ==");
  assert.equal(host.querySelector("[data-trace-obshash='true']").textContent.trim(), "#deadbeef");
  assert.equal(host.querySelector("[data-trace-elapsed='true']").textContent.trim(), "45 ms");
  assert.deepEqual(frameCalls, ["step_0001_aaa"]);

  host.querySelector("[data-trace-next='true']").click();
  await flush();
  assert.equal(host.querySelector("[data-trace-counter='true']").textContent.trim(), "2 / 3");
  assert.ok(host.querySelector("[data-trace-redacted='true']").textContent.includes("敏感窗口已脱敏"));
  assert.equal(host.querySelector("[data-trace-frame-img='true']"), null, "Sensitive step must NOT render <img>");
  assert.deepEqual(frameCalls, ["step_0001_aaa"], "Sensitive step must NOT fetch frame");

  host.querySelector("[data-trace-next='true']").click();
  await flush();
  assert.equal(host.querySelector("[data-trace-counter='true']").textContent.trim(), "3 / 3");
  assert.equal(host.querySelector("[data-trace-next='true']").disabled, true);
  assert.ok(host.querySelector("[data-trace-status='failed']"));
  assert.equal(host.querySelector("[data-trace-errorcode='true']").textContent.trim(), "stale_snapshot");

  host.querySelector("[data-trace-prev='true']").click();
  await flush();
  host.querySelector("[data-trace-prev='true']").click();
  await flush();
  assert.equal(host.querySelector("[data-trace-counter='true']").textContent.trim(), "1 / 3");
  assert.deepEqual(frameCalls, ["step_0001_aaa"], "Cached thumbnail should not refetch");

  const origCreateObjUrl = URL.createObjectURL;
  URL.createObjectURL = undefined;
  try {
    host.querySelector("[data-trace-export='true']").click();
    await flush();
  } finally { URL.createObjectURL = origCreateObjUrl; }
  assert.equal(exportCalls.length, 1);
  assert.equal(exportedResult?.filename, "trace_notes_01.cu-bench.json");
  assert.ok(clipboardText.includes('"trace_notes_01"'));
  root.unmount();
  dom.doc.body.removeChild(host);

  // 4. Design token hygiene & DesktopActivityCards wiring check
  const replaySrc = fs.readFileSync(path.join(RENDERER_SRC, "DesktopTraceReplay.tsx"), "utf8");
  assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(replaySrc), false, "DesktopTraceReplay.tsx must have zero hardcoded hex colors");
  const cardsSrc = fs.readFileSync(path.join(RENDERER_SRC, "DesktopActivityCards.tsx"), "utf8");
  assert.ok(cardsSrc.includes("DesktopTraceReplay") && cardsSrc.includes('data-trace-toggle="true"'));

  console.log("test_b19_trace_ui.cjs: ALL PASSED (28 i18n keys parity + helpers + React 19 replay/redaction/export + token hygiene)");
}

runTests().catch(err => { console.error(err); process.exit(1); });
