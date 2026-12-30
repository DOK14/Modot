/**
 * Batch 21 M7-5 Node CJS UI test suite (<= 280L).
 * Verifies ConversationExportMenu.tsx interactions, Blob download trigger,
 * ZH/EN parity, AgentHome wiring, and CSS-token hygiene (0 hardcoded hex colors).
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
    constructor(type, init = {}) { Object.assign(this, { type: String(type), bubbles: Boolean(init.bubbles), cancelable: Boolean(init.cancelable), defaultPrevented: false, cancelBubble: false, target: null, currentTarget: null }, init); }
    preventDefault() { if (this.cancelable) this.defaultPrevented = true; }
    stopPropagation() { this.cancelBubble = true; }
  }
  class MiniMouseEvent extends MiniEvent { constructor(t, i = {}) { super(t, { bubbles: true, cancelable: true, button: 0, ...i }); } }
  class MiniKeyboardEvent extends MiniEvent { constructor(t, i = {}) { super(t, { bubbles: true, cancelable: true, key: "", ...i }); } }
  class MiniEventTarget {
    constructor() { this._l = new Map(); }
    addEventListener(type, fn, opts) { if (!fn) return; const cap = typeof opts === "boolean" ? opts : Boolean(opts?.capture), arr = this._l.get(type) || []; if (!arr.some(e => e.fn === fn && e.cap === cap)) { arr.push({ fn, cap }); this._l.set(type, arr); } }
    removeEventListener(type, fn, opts) { const cap = typeof opts === "boolean" ? opts : Boolean(opts?.capture), arr = this._l.get(type); if (!arr) return; const i = arr.findIndex(e => e.fn === fn && e.cap === cap); if (i >= 0) arr.splice(i, 1); }
    _fire(ev, cap) { for (const e of [...(this._l.get(ev.type) || [])]) if (e.cap === cap) { ev.currentTarget = this; e.fn.call(this, ev); } }
    dispatchEvent(ev) {
      ev.target = this; const chain = [];
      for (let c = this; c; c = c.parentNode || (c.nodeType === 9 ? c.defaultView : null)) chain.push(c);
      for (let i = chain.length - 1; i >= 1; i--) { chain[i]._fire(ev, true); if (ev.cancelBubble) return !ev.defaultPrevented; }
      this._fire(ev, true); this._fire(ev, false);
      if (!ev.cancelBubble && ev.bubbles) for (let i = 1; i < chain.length; i++) { chain[i]._fire(ev, false); if (ev.cancelBubble) break; }
      return !ev.defaultPrevented;
    }
  }
  class MiniNode extends MiniEventTarget {
    constructor(t, n, doc) { super(); Object.assign(this, { nodeType: t, nodeName: n, ownerDocument: doc, parentNode: null, childNodes: [] }); }
    get firstChild() { return this.childNodes[0] ?? null; }
    get lastChild() { return this.childNodes[this.childNodes.length - 1] ?? null; }
    get nextSibling() { const a = this.parentNode?.childNodes, i = a ? a.indexOf(this) : -1; return i >= 0 && i + 1 < a.length ? a[i + 1] : null; }
    get textContent() { return this.nodeType === 3 || this.nodeType === 8 ? (this._data ?? "") : this.childNodes.map(c => c.textContent).join(""); }
    set textContent(v) { const s = v == null ? "" : String(v); if (this.nodeType === 3 || this.nodeType === 8) { this._data = s; return; } while (this.childNodes.length) this.removeChild(this.childNodes.at(-1)); if (s) this.appendChild(this.ownerDocument.createTextNode(s)); }
    contains(o) { for (let c = o; c; c = c.parentNode) if (c === this) return true; return false; }
    appendChild(c) { return this.insertBefore(c, null); }
    insertBefore(c, ref) { if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = this; const i = ref ? this.childNodes.indexOf(ref) : -1; if (i >= 0) this.childNodes.splice(i, 0, c); else this.childNodes.push(c); return c; }
    removeChild(c) { const i = this.childNodes.indexOf(c); if (i >= 0) { this.childNodes.splice(i, 1); c.parentNode = null; } return c; }
  }
  class MiniText extends MiniNode {
    constructor(d, doc) { super(3, "#text", doc); this._data = String(d ?? ""); }
    get nodeValue() { return this._data; }
    set nodeValue(v) { this._data = String(v ?? ""); }
  }
  class MiniComment extends MiniNode { constructor(d, doc) { super(8, "#comment", doc); this._data = String(d ?? ""); } }
  const matches = (el, sel) => el && el.nodeType === 1 && sel.split(",").some(raw => {
    const p = raw.trim(), toks = p.match(/(?:^[a-zA-Z0-9_-]+|#[a-zA-Z0-9_-]+|\.[a-zA-Z0-9_-]+|\[[^\]]+\])/g);
    return Boolean(toks && toks.join("") === p && toks.every(tok => {
      if (tok.startsWith("#")) return el.id === tok.slice(1);
      if (tok.startsWith(".")) return (el.className || "").split(/\s+/).includes(tok.slice(1));
      if (tok.startsWith("[")) {
        const inner = tok.slice(1, -1), eq = inner.indexOf("=");
        return eq < 0 ? el.hasAttribute(inner) : el.getAttribute(inner.slice(0, eq).trim()) === inner.slice(eq + 1).trim().replace(/^["']|["']$/g, "");
      }
      return el.tagName === tok.toUpperCase();
    }));
  });
  const clickedAnchors = [];
  class MiniElement extends MiniNode {
    constructor(tag, doc, ns = "http://www.w3.org/1999/xhtml") {
      super(1, tag.toUpperCase(), doc);
      Object.assign(this, { tagName: this.nodeName, namespaceURI: ns, _attrs: new Map(), style: {}, disabled: false, type: "" });
    }
    get id() { return this._attrs.get("id") ?? ""; } set id(v) { this.setAttribute("id", v); }
    get className() { return this._attrs.get("class") ?? ""; } set className(v) { this.setAttribute("class", v); }
    setAttribute(n, v) { const k = String(n).toLowerCase(); this._attrs.set(k, String(v)); if (k === "disabled") this.disabled = true; if (k === "type") this.type = String(v); }
    getAttribute(n) { const k = String(n).toLowerCase(); return this._attrs.has(k) ? this._attrs.get(k) : null; }
    hasAttribute(n) { return this._attrs.has(String(n).toLowerCase()); }
    removeAttribute(n) { const k = String(n).toLowerCase(); this._attrs.delete(k); if (k === "disabled") this.disabled = false; }
    click() {
      if (this.disabled) return;
      if (this.tagName === "A") clickedAnchors.push({ href: this.getAttribute("href"), download: this.getAttribute("download") });
      this.dispatchEvent(new MiniMouseEvent("click"));
    }
    querySelectorAll(sel) { const out = []; const w = n => { for (const c of n.childNodes) if (c.nodeType === 1) { if (matches(c, sel)) out.push(c); w(c); } }; w(this); return out; }
    querySelector(sel) { return this.querySelectorAll(sel)[0] ?? null; }
  }
  class MiniDocument extends MiniNode {
    constructor(win) {
      super(9, "#document", null);
      this.defaultView = win; this.documentElement = new MiniElement("html", this); this.documentElement.lang = locale;
      this.body = new MiniElement("body", this); this.documentElement.appendChild(this.body); this.appendChild(this.documentElement);
    }
    createElement(tag) { return new MiniElement(tag, this); }
    createElementNS(ns, tag) { return new MiniElement(tag, this, ns); }
    createTextNode(text) { return new MiniText(text, this); }
    createComment(text) { return new MiniComment(text, this); }
  }
  const win = new MiniEventTarget(), doc = new MiniDocument(win);
  Object.assign(win, {
    document: doc, window: win, Event: MiniEvent, MouseEvent: MiniMouseEvent, KeyboardEvent: MiniKeyboardEvent,
    Node: MiniNode, HTMLElement: MiniElement, HTMLInputElement: MiniElement, HTMLButtonElement: MiniElement,
    SVGElement: MiniElement, HTMLIFrameElement: class extends MiniElement {},
    navigator: { userAgent: "node-test", languages: [locale] },
    workbench: { request: async () => ({ status: 200, body: { ok: true } }) },
  });
  return { win, doc, clickedAnchors, MiniKeyboardEvent };
}

function createTsLoader(globals) {
  const cache = new Map();
  const load = filePath => {
    const resolved = path.resolve(filePath);
    if (cache.has(resolved)) return cache.get(resolved).exports;
    if (resolved.endsWith(".css")) return {};
    const out = ts.transpileModule(fs.readFileSync(resolved, "utf8"), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX }, fileName: resolved,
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
      crypto: { randomUUID: () => crypto.randomUUID(), subtle: crypto.webcrypto.subtle }, setTimeout, clearTimeout, ...globals,
    }, { filename: resolved });
    return mod.exports;
  };
  return { load };
}

const flush = async (n = 6) => { for (let i = 0; i < n; i++) await new Promise(r => setTimeout(r, 10)); };

async function runTests() {
  const dom = createMiniDom("zh-CN"), blobUrls = [];
  const origCreate = URL.createObjectURL, origRevoke = URL.revokeObjectURL;
  URL.createObjectURL = blob => { const u = `blob:mock/${blobUrls.length + 1}`; blobUrls.push({ url: u, size: blob.size, type: blob.type }); return u; };
  URL.revokeObjectURL = () => {};

  try {
    Object.assign(globalThis, {
      window: dom.win, document: dom.doc, HTMLElement: dom.win.HTMLElement, HTMLInputElement: dom.win.HTMLInputElement,
      HTMLIFrameElement: dom.win.HTMLIFrameElement, Node: dom.win.Node, Event: dom.win.Event,
      MouseEvent: dom.win.MouseEvent, KeyboardEvent: dom.win.KeyboardEvent,
      localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    });
    const loader = createTsLoader({
      window: dom.win, document: dom.doc, navigator: dom.win.navigator, localStorage: globalThis.localStorage,
      HTMLElement: dom.win.HTMLElement, HTMLIFrameElement: dom.win.HTMLIFrameElement, Node: dom.win.Node, queueMicrotask,
    });
    const React = rendererRequire("react"), ReactDOMClient = rendererRequire("react-dom/client");
    const mod = loader.load(path.join(RENDERER_SRC, "ConversationExportMenu.tsx"));

    // 1. 100% ZH/EN key & placeholder parity + filename sanitization
    const zh = mod.exportMenuMessages["zh-CN"], en = mod.exportMenuMessages.en;
    assert.deepEqual(Object.keys(zh).sort(), Object.keys(en).sort(), "ZH/EN export message keys must match 100%");
    const varsOf = s => [...String(s).matchAll(/\{(\w+)\}/g)].map(m => m[1]).sort();
    for (const k of Object.keys(zh)) {
      assert.ok(zh[k].trim().length > 0 && en[k].trim().length > 0);
      assert.deepEqual(varsOf(zh[k]), varsOf(en[k]), `Placeholder mismatch for ${k}`);
    }
    assert.equal(zh.exportMarkdown, "导出 Markdown（已脱敏）");
    assert.equal(zh.exportHtml, "导出 HTML（已脱敏）");
    assert.equal(mod.resolveExportLocale("en-US"), "en");
    assert.equal(mod.resolveExportLocale("zh-CN"), "zh-CN");
    assert.equal(mod.sanitizeExportFilename("../../evil<script>.txt", "markdown"), "evil-script-.txt.md");
    assert.equal(mod.sanitizeExportFilename("chat-demo.html", "html"), "chat-demo.html");

    // 2. React 19 DOM interaction: ZH Markdown download, Escape close, EN HTML download, error toast
    const calls = [], notices = [], host = dom.doc.createElement("div");
    dom.doc.body.appendChild(host);
    const root = ReactDOMClient.createRoot(host);
    const renderMenu = (lang, onExport) => root.render(
      React.createElement(mod.ConversationExportMenu, { sessionId: "sess-ui-9", lang, onExport, onNotify: n => notices.push(n) }),
    );
    renderMenu("zh-CN", async fmt => {
      calls.push(fmt);
      return { ok: true, filename: "demo-redacted.md", contentType: "text/markdown; charset=utf-8", content: "# Redacted\n", redactionCount: 4 };
    });
    await flush();

    const trigger = host.querySelector('[data-export-trigger="true"]');
    assert.equal(trigger.getAttribute("aria-expanded"), "false");
    trigger.click(); await flush();
    assert.equal(trigger.getAttribute("aria-expanded"), "true");
    assert.equal(host.querySelector('[data-export-option="markdown"]').textContent.trim(), "导出 Markdown（已脱敏）");
    assert.equal(host.querySelector('[data-export-option="html"]').textContent.trim(), "导出 HTML（已脱敏）");

    dom.doc.dispatchEvent(new dom.MiniKeyboardEvent("keydown", { key: "Escape" })); await flush();
    assert.equal(host.querySelector('[data-export-dropdown="true"]'), null, "Escape must close dropdown");

    trigger.click(); await flush();
    host.querySelector('[data-export-option="markdown"]').click(); await flush();
    assert.deepEqual(calls, ["markdown"]);
    assert.equal(dom.clickedAnchors.at(-1).download, "demo-redacted.md");
    assert.equal(blobUrls.at(-1).type, "text/markdown; charset=utf-8");
    assert.equal(notices.at(-1).tone, "success");
    assert.ok(notices.at(-1).description.includes("4"));

    renderMenu("en", async fmt => {
      calls.push(fmt);
      if (fmt === "html") return { ok: true, filename: "../unsafe/chat.html", contentType: "text/html; charset=utf-8", content: "<!DOCTYPE html>", redactionCount: 2 };
      throw new Error("export_boom");
    });
    await flush();
    host.querySelector('[data-export-trigger="true"]').click(); await flush();
    assert.equal(host.querySelector('[data-export-option="html"]').textContent.trim(), "Export HTML (Redacted)");
    host.querySelector('[data-export-option="html"]').click(); await flush();
    assert.equal(dom.clickedAnchors.at(-1).download, "chat.html");
    assert.equal(notices.at(-1).tone, "success");
    assert.ok(notices.at(-1).title.includes("exported"));

    host.querySelector('[data-export-trigger="true"]').click(); await flush();
    host.querySelector('[data-export-option="markdown"]').click(); await flush();
    assert.equal(notices.at(-1).tone, "danger");
    assert.equal(notices.at(-1).description, "export_boom");

    // 3. Fallback client API route check
    const reqs = [];
    dom.win.workbench.request = async req => {
      reqs.push(req);
      return { status: 200, body: { ok: true, filename: "s.md", contentType: "text/markdown; charset=utf-8", content: "# ok", redactionCount: 0 } };
    };
    await mod.requestConversationExport("sess 9", "html");
    assert.ok(reqs.length === 1 && reqs[0].path.includes("/api/v2/conversations/threads/sess%209/export"));

    root.unmount();
    dom.doc.body.removeChild(host);

    // 4. CSS token hygiene & AgentHome wiring
    const menuSrc = fs.readFileSync(path.join(RENDERER_SRC, "ConversationExportMenu.tsx"), "utf8");
    assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(menuSrc), false, "ConversationExportMenu.tsx must have ZERO hardcoded hex colors");
    const homeSrc = fs.readFileSync(path.join(RENDERER_SRC, "AgentHome.tsx"), "utf8");
    assert.ok(homeSrc.includes("ConversationExportMenu"), "AgentHome.tsx must wire ConversationExportMenu");

    console.log("test_m7_5_export_ui.cjs: ALL PASSED (ZH/EN parity + Blob download + error toast + token hygiene)");
  } finally {
    URL.createObjectURL = origCreate;
    URL.revokeObjectURL = origRevoke;
  }
}

runTests().catch(err => { console.error(err); process.exit(1); });
