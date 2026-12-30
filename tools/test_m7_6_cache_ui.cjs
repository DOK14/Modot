/**
 * Batch 21 M7-6 Node CJS UI, i18n parity & token hygiene test suite (<= 250L).
 */
"use strict";

const assert = require("node:assert/strict");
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
      Object.assign(this, { type: String(type), bubbles: Boolean(init.bubbles), cancelable: Boolean(init.cancelable), defaultPrevented: false, cancelBubble: false }, init);
    }
    preventDefault() { if (this.cancelable) this.defaultPrevented = true; }
    stopPropagation() { this.cancelBubble = true; }
  }
  class MiniMouseEvent extends MiniEvent {
    constructor(type, init = {}) { super(type, { bubbles: true, cancelable: true, button: 0, ...init }); }
  }
  class MiniEventTarget {
    constructor() { this._l = new Map(); }
    addEventListener(t, fn, opts) {
      if (!fn) return;
      const cap = typeof opts === "boolean" ? opts : Boolean(opts?.capture), arr = this._l.get(t) || [];
      if (!arr.some(e => e.fn === fn && e.cap === cap)) { arr.push({ fn, cap }); this._l.set(t, arr); }
    }
    removeEventListener(t, fn, opts) {
      const cap = typeof opts === "boolean" ? opts : Boolean(opts?.capture), arr = this._l.get(t);
      const i = arr ? arr.findIndex(e => e.fn === fn && e.cap === cap) : -1;
      if (i >= 0) arr.splice(i, 1);
    }
    _fire(ev, cap) { for (const e of [...(this._l.get(ev.type) || [])]) if (e.cap === cap) { ev.currentTarget = this; e.fn.call(this, ev); } }
    dispatchEvent(ev) {
      ev.target = this;
      const chain = [];
      for (let cur = this; cur; cur = cur.parentNode || (cur.nodeType === 9 ? cur.defaultView : null)) chain.push(cur);
      for (let i = chain.length - 1; i >= 1; i--) { chain[i]._fire(ev, true); if (ev.cancelBubble) return !ev.defaultPrevented; }
      this._fire(ev, true); this._fire(ev, false);
      if (!ev.cancelBubble && ev.bubbles) for (let i = 1; i < chain.length; i++) { chain[i]._fire(ev, false); if (ev.cancelBubble) break; }
      return !ev.defaultPrevented;
    }
  }
  class MiniNode extends MiniEventTarget {
    constructor(nodeType, nodeName, doc) { super(); Object.assign(this, { nodeType, nodeName, ownerDocument: doc, parentNode: null, childNodes: [] }); }
    get firstChild() { return this.childNodes[0] ?? null; }
    get lastChild() { return this.childNodes[this.childNodes.length - 1] ?? null; }
    get nextSibling() { const a = this.parentNode?.childNodes, i = a ? a.indexOf(this) : -1; return i >= 0 && i + 1 < a.length ? a[i + 1] : null; }
    get textContent() { return this.nodeType === 3 || this.nodeType === 8 ? (this._data ?? "") : this.childNodes.map(c => c.textContent).join(""); }
    set textContent(v) { const s = v == null ? "" : String(v); if (this.nodeType === 3 || this.nodeType === 8) { this._data = s; return; } while (this.childNodes.length) this.removeChild(this.lastChild); if (s) this.appendChild(this.ownerDocument.createTextNode(s)); }
    appendChild(c) { return this.insertBefore(c, null); }
    insertBefore(c, ref) { if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = this; const i = ref ? this.childNodes.indexOf(ref) : -1; if (i >= 0) this.childNodes.splice(i, 0, c); else this.childNodes.push(c); return c; }
    removeChild(c) { const i = this.childNodes.indexOf(c); if (i >= 0) { this.childNodes.splice(i, 1); c.parentNode = null; } return c; }
  }
  class MiniText extends MiniNode { constructor(d, doc) { super(3, "#text", doc); this._data = String(d ?? ""); } get nodeValue() { return this._data; } set nodeValue(v) { this._data = String(v ?? ""); } }
  class MiniComment extends MiniNode { constructor(d, doc) { super(8, "#comment", doc); this._data = String(d ?? ""); } }
  const matches = (el, sel) => Boolean(el && el.nodeType === 1 && sel.split(",").some(raw => {
    const p = raw.trim(), toks = p.match(/(?:^[a-zA-Z0-9_-]+|\.[a-zA-Z0-9_-]+|\[[^\]]+\])/g);
    return Boolean(toks && toks.join("") === p && toks.every(tok => {
      if (tok.startsWith(".")) return (el.className || "").split(/\s+/).includes(tok.slice(1));
      if (tok.startsWith("[")) {
        const inner = tok.slice(1, -1), eq = inner.indexOf("=");
        return eq < 0 ? el.hasAttribute(inner) : el.getAttribute(inner.slice(0, eq).trim()) === inner.slice(eq + 1).trim().replace(/^["']|["']$/g, "");
      }
      return el.tagName === tok.toUpperCase();
    }));
  }));
  class MiniElement extends MiniNode {
    constructor(tag, doc, ns = "http://www.w3.org/1999/xhtml") {
      super(1, tag.toUpperCase(), doc);
      Object.assign(this, { tagName: this.nodeName, namespaceURI: ns, _attrs: new Map(), style: {}, disabled: false });
    }
    get className() { return this._attrs.get("class") ?? ""; }
    set className(v) { this.setAttribute("class", v); }
    setAttribute(n, v) { const k = String(n).toLowerCase(); this._attrs.set(k, String(v)); if (k === "disabled") this.disabled = true; }
    getAttribute(n) { const k = String(n).toLowerCase(); return this._attrs.has(k) ? this._attrs.get(k) : null; }
    hasAttribute(n) { return this._attrs.has(String(n).toLowerCase()); }
    removeAttribute(n) { const k = String(n).toLowerCase(); this._attrs.delete(k); if (k === "disabled") this.disabled = false; }
    click() { if (!this.disabled) this.dispatchEvent(new MiniMouseEvent("click")); }
    querySelectorAll(sel) { const out = []; const walk = n => { for (const c of n.childNodes) if (c.nodeType === 1) { if (matches(c, sel)) out.push(c); walk(c); } }; walk(this); return out; }
    querySelector(sel) { return this.querySelectorAll(sel)[0] ?? null; }
  }
  class MiniDocument extends MiniNode {
    constructor(win) { super(9, "#document", null); this.defaultView = win; this.documentElement = new MiniElement("html", this); this.body = new MiniElement("body", this); this.documentElement.appendChild(this.body); this.appendChild(this.documentElement); }
    createElement(t) { return new MiniElement(t, this); }
    createElementNS(ns, t) { return new MiniElement(t, this, ns); }
    createTextNode(t) { return new MiniText(t, this); }
    createComment(t) { return new MiniComment(t, this); }
  }
  const win = new MiniEventTarget(), doc = new MiniDocument(win);
  let curLocale = locale;
  Object.assign(win, {
    document: doc, window: win, Event: MiniEvent, MouseEvent: MiniMouseEvent, Node: MiniNode,
    HTMLElement: MiniElement, HTMLInputElement: MiniElement, HTMLButtonElement: MiniElement,
    SVGElement: MiniElement, HTMLIFrameElement: class extends MiniElement {},
    navigator: { userAgent: "node-test", languages: [locale] },
    workbench: { displayLanguage: async () => ({ preference: curLocale, locale: curLocale }), request: async () => ({ status: 200, body: { ok: true } }) },
    setLocale(next) { curLocale = next; },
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
        for (const c of [base + ".tsx", base + ".ts", base + ".js", path.join(base, "index.ts"), base])
          if (fs.existsSync(c) && fs.statSync(c).isFile()) return load(c);
      }
      return rendererRequire(spec);
    };
    vm.runInNewContext(out, { exports: mod.exports, module: mod, require: localRequire, console, Date, URL, URLSearchParams, setTimeout, clearTimeout, ...globals }, { filename: resolved });
    return mod.exports;
  }
  return { load };
}

const flush = async (n = 6) => { for (let i = 0; i < n; i++) await new Promise(r => setTimeout(r, 10)); };

async function runTests() {
  const dom = createMiniDom("zh-CN");
  Object.assign(globalThis, {
    window: dom.win, document: dom.doc, HTMLElement: dom.win.HTMLElement, HTMLInputElement: dom.win.HTMLInputElement,
    HTMLIFrameElement: dom.win.HTMLIFrameElement, Node: dom.win.Node, Event: dom.MiniEvent, MouseEvent: dom.MiniMouseEvent,
    localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  });
  Object.defineProperty(globalThis, "navigator", { value: dom.win.navigator, configurable: true, writable: true });
  const loader = createTsLoader({ window: dom.win, document: dom.doc, navigator: dom.win.navigator, localStorage: globalThis.localStorage, HTMLElement: dom.win.HTMLElement, Node: dom.win.Node, queueMicrotask });
  const React = rendererRequire("react"), ReactDOMClient = rendererRequire("react-dom/client");
  const cacheMod = loader.load(path.join(RENDERER_SRC, "CacheMetricsSettings.tsx"));
  const uiLangMod = loader.load(path.join(RENDERER_SRC, "UiLanguage.tsx"));

  // 1. ZH/EN 100% key and placeholder parity
  const zhKeys = Object.keys(cacheMod.CACHE_METRICS_I18N["zh-CN"]).sort();
  assert.deepEqual(zhKeys, Object.keys(cacheMod.CACHE_METRICS_I18N.en).sort(), "ZH/EN keys must match 100%");
  const varsOf = s => [...String(s).matchAll(/\{(\w+)\}/g)].map(m => m[1]).sort();
  for (const key of zhKeys) {
    assert.ok(cacheMod.CACHE_METRICS_I18N["zh-CN"][key].trim() && cacheMod.CACHE_METRICS_I18N.en[key].trim());
    assert.deepEqual(varsOf(cacheMod.CACHE_METRICS_I18N["zh-CN"][key]), varsOf(cacheMod.CACHE_METRICS_I18N.en[key]), `Placeholder mismatch: ${key}`);
  }

  // 2. Formatting helpers
  assert.equal(cacheMod.formatHitRate(0.7654), "76.5%");
  assert.equal(cacheMod.formatHitRate(1.5), "100.0%");
  assert.equal(cacheMod.formatTokenCount(76500), "76.5K");
  assert.equal(cacheMod.formatTokenCount(1250000), "1.25M");
  assert.equal(cacheMod.formatSavingsUsd(0.1148), "$0.115");
  assert.equal(cacheMod.formatSavingsUsd(0.0024), "$0.0024");
  assert.equal(cacheMod.shortPrefixHash("a1b2c3d4e5f67890"), "a1b2c3d4e5");

  // 3. Stable 10-turn state in zh-CN + 10-bar spark
  const stableFixture = {
    ok: true,
    global: { turns: 10, inputTokens: 100000, cacheReadTokens: 76500, cacheWriteTokens: 8500, hitRate: 0.765, estimatedSavingsUsd: 0.1148 },
    session: { sessionId: "s-10", turns: 10, inputTokens: 100000, cacheReadTokens: 76500, cacheWriteTokens: 8500, hitRate: 0.765, estimatedSavingsUsd: 0.1148 },
    prefixStability: { stable: true, consecutiveStableTurns: 10, driftCount: 0, lastPrefixHash: "abcdef1234567890", drifts: [] },
    recentTurns: Array.from({ length: 10 }, (_, i) => ({
      ts: 1700000000 + i, sessionId: "s-10", model: "claude-sonnet", inputTokens: 10000,
      cacheReadTokens: i === 0 ? 0 : 8500, cacheWriteTokens: i === 0 ? 8500 : 0, outputTokens: 200,
      hitRate: i === 0 ? 0 : 0.85, estimatedSavingsUsd: i === 0 ? 0 : 0.0127,
      prefixHash: "abcdef1234567890", systemHash: "sys1", toolsHash: "tools1",
    })),
  };
  let loadCalls = 0;
  const host = dom.doc.createElement("div");
  dom.doc.body.appendChild(host);
  let root = ReactDOMClient.createRoot(host);
  root.render(React.createElement(uiLangMod.UiLanguageProvider, null, React.createElement(cacheMod.CacheMetricsSettings, {
    sessionId: "s-10", loadMetrics: async () => { loadCalls += 1; return stableFixture; },
  })));
  await flush();
  assert.equal(loadCalls, 1);
  assert.equal(host.querySelector("[data-prefix-stability='stable']").textContent.trim(), "稳定");
  assert.equal(host.querySelector("[data-cache-hit-rate='true']").textContent.trim(), "76.5%");
  assert.equal(host.querySelector("[data-cache-tokens='true']").textContent.trim(), "76.5K / 100.0K");
  assert.equal(host.querySelector("[data-cache-savings='true']").textContent.trim(), "$0.115");
  assert.equal(host.querySelectorAll("[data-cache-bar-idx]").length, 10);
  assert.equal(host.querySelector("[data-cache-drift-alert='true']"), null);
  assert.ok(host.querySelector("[data-cache-stable-note='true']").textContent.includes("10"));
  root.unmount();

  // 4. Drift state in English + client.getCacheMetrics integration
  dom.win.setLocale("en");
  const reqPaths = [];
  const driftFixture = {
    ok: true,
    global: { turns: 5, inputTokens: 50000, cacheReadTokens: 24000, cacheWriteTokens: 16000, hitRate: 0.48, estimatedSavingsUsd: 0.036 },
    session: null,
    prefixStability: {
      stable: false, consecutiveStableTurns: 1, driftCount: 1, lastPrefixHash: "9988776655443322",
      drifts: [{ turnIndex: 5, prevHash: "11223344", nextHash: "9988776655443322", cause: "timestamp_or_nonce_detected", hint: "Move dynamic clock out of system prompt." }],
    },
    recentTurns: [],
  };
  dom.win.workbench.request = async req => { reqPaths.push(req.path); return { status: 200, body: driftFixture }; };
  root = ReactDOMClient.createRoot(host);
  root.render(React.createElement(uiLangMod.UiLanguageProvider, null, React.createElement(cacheMod.CacheMetricsSettings, { sessionId: "sess_en" })));
  await flush();
  assert.equal(reqPaths[0], "/api/v2/metrics/cache?sessionId=sess_en");
  assert.equal(host.querySelector("[data-prefix-stability='drift']").textContent.trim(), "Prefix Drift Detected");
  const alertEl = host.querySelector("[data-cache-drift-alert='true']");
  assert.ok(alertEl && alertEl.getAttribute("data-cache-drift-cause") === "timestamp_or_nonce_detected");
  assert.ok(alertEl.textContent.includes("Volatile timestamp or nonce detected"));
  assert.ok(host.querySelector("[data-cache-empty='true']"));
  root.unmount();
  dom.doc.body.removeChild(host);

  // 5. CSS-token hygiene & Settings.tsx wiring
  const panelSrc = fs.readFileSync(path.join(RENDERER_SRC, "CacheMetricsSettings.tsx"), "utf8");
  assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(panelSrc), false, "CacheMetricsSettings.tsx must have zero hardcoded hex colors");
  const settingsSrc = fs.readFileSync(path.join(RENDERER_SRC, "Settings.tsx"), "utf8");
  assert.ok(settingsSrc.includes("CacheMetricsSettings") && settingsSrc.includes('data-setting-item="cache-metrics"'));
  console.log(`test_m7_6_cache_ui.cjs: ALL PASSED (${zhKeys.length} i18n keys parity + stable/drift/empty React 19 UI + token hygiene)`);
}

runTests().catch(err => { console.error(err); process.exit(1); });
