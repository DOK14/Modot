/**
 * Batch 21 M7-3 Node CJS UI & i18n parity test suite (<= 300L).
 * Verifies PlanProgressCard.tsx rendering, progress math, status badges, ZH/EN parity, and CSS-token hygiene.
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
    _fire(ev, cap) { for (const e of [...(this._l.get(ev.type) || [])]) if (e.cap === cap) { ev.currentTarget = this; e.listener.call(this, ev); } }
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
    constructor(nodeType, nodeName, doc) { super(); this.nodeType = nodeType; this.nodeName = nodeName; this.ownerDocument = doc; this.parentNode = null; this.childNodes = []; }
    get firstChild() { return this.childNodes[0] ?? null; }
    get lastChild() { return this.childNodes[this.childNodes.length - 1] ?? null; }
    get nextSibling() { const a = this.parentNode?.childNodes; const i = a ? a.indexOf(this) : -1; return i >= 0 && i + 1 < a.length ? a[i + 1] : null; }
    get textContent() { return this.nodeType === 3 || this.nodeType === 8 ? (this._data ?? "") : this.childNodes.map(c => c.textContent).join(""); }
    set textContent(v) {
      const s = v == null ? "" : String(v);
      if (this.nodeType === 3 || this.nodeType === 8) { this._data = s; return; }
      while (this.childNodes.length) this.removeChild(this.childNodes[this.childNodes.length - 1]);
      if (s) this.appendChild(this.ownerDocument.createTextNode(s));
    }
    appendChild(c) { return this.insertBefore(c, null); }
    insertBefore(c, ref) {
      if (c.parentNode) c.parentNode.removeChild(c);
      c.parentNode = this;
      const i = ref ? this.childNodes.indexOf(ref) : -1;
      if (i >= 0) this.childNodes.splice(i, 0, c); else this.childNodes.push(c);
      return c;
    }
    removeChild(c) { const i = this.childNodes.indexOf(c); if (i >= 0) { this.childNodes.splice(i, 1); c.parentNode = null; } return c; }
  }
  class MiniText extends MiniNode {
    constructor(data, doc) { super(3, "#text", doc); this._data = String(data ?? ""); }
    get nodeValue() { return this._data; }
    set nodeValue(v) { this._data = String(v ?? ""); }
  }
  class MiniComment extends MiniNode { constructor(data, doc) { super(8, "#comment", doc); this._data = String(data ?? ""); } }
  function matches(el, sel) {
    if (!el || el.nodeType !== 1) return false;
    return sel.split(",").some(raw => {
      const p = raw.trim();
      const toks = p.match(/(?:^[a-zA-Z0-9_-]+|#[a-zA-Z0-9_-]+|\.[a-zA-Z0-9_-]+|\[[^\]]+\])/g);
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
  }
  class MiniElement extends MiniNode {
    constructor(tag, doc, ns = "http://www.w3.org/1999/xhtml") {
      super(1, tag.toUpperCase(), doc);
      this.tagName = this.nodeName; this.namespaceURI = ns; this._attrs = new Map(); this.style = {}; this.disabled = false; this.type = "";
    }
    get id() { return this._attrs.get("id") ?? ""; }
    set id(v) { this.setAttribute("id", v); }
    get className() { return this._attrs.get("class") ?? ""; }
    set className(v) { this.setAttribute("class", v); }
    setAttribute(n, v) { const k = String(n).toLowerCase(); this._attrs.set(k, String(v)); if (k === "disabled") this.disabled = true; if (k === "type") this.type = String(v); }
    getAttribute(n) { const k = String(n).toLowerCase(); return this._attrs.has(k) ? this._attrs.get(k) : null; }
    hasAttribute(n) { return this._attrs.has(String(n).toLowerCase()); }
    removeAttribute(n) { const k = String(n).toLowerCase(); this._attrs.delete(k); if (k === "disabled") this.disabled = false; }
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
      this.defaultView = win; this.documentElement = new MiniElement("html", this); this.body = new MiniElement("body", this);
      this.documentElement.appendChild(this.body); this.appendChild(this.documentElement);
    }
    createElement(tag) { return new MiniElement(tag, this); }
    createElementNS(ns, tag) { return new MiniElement(tag, this, ns); }
    createTextNode(text) { return new MiniText(text, this); }
    createComment(text) { return new MiniComment(text, this); }
  }
  const win = new MiniEventTarget(), doc = new MiniDocument(win);
  Object.assign(win, {
    document: doc, window: win, Event: MiniEvent, MouseEvent: MiniMouseEvent, Node: MiniNode,
    HTMLElement: MiniElement, HTMLButtonElement: MiniElement, SVGElement: MiniElement, HTMLIFrameElement: class extends MiniElement {},
    navigator: { userAgent: "node-test", languages: [locale] },
    workbench: { displayLanguage: async () => ({ preference: locale, locale }), request: async () => ({ status: 200, body: { ok: true, items: [], revision: 0 } }) },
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
    vm.runInNewContext(out, { exports: mod.exports, module: mod, require: localRequire, console, Date, URL, URLSearchParams, setTimeout, clearTimeout, ...globals }, { filename: resolved });
    return mod.exports;
  }
  return { load };
}

const flush = async (n = 5) => { for (let i = 0; i < n; i++) await new Promise(r => setTimeout(r, 10)); };
const plain = v => JSON.parse(JSON.stringify(v));

async function runTests() {
  const dom = createMiniDom("zh-CN");
  Object.assign(globalThis, { window: dom.win, document: dom.doc, HTMLElement: dom.win.HTMLElement, HTMLIFrameElement: dom.win.HTMLIFrameElement, Node: dom.win.Node, Event: dom.MiniEvent, MouseEvent: dom.MiniMouseEvent });
  Object.defineProperty(globalThis, "navigator", { value: dom.win.navigator, configurable: true, writable: true });

  const loader = createTsLoader({ window: dom.win, document: dom.doc, navigator: dom.win.navigator, HTMLElement: dom.win.HTMLElement, Node: dom.win.Node, queueMicrotask });
  const React = rendererRequire("react");
  const ReactDOMClient = rendererRequire("react-dom/client");
  const planMod = loader.load(path.join(RENDERER_SRC, "PlanProgressCard.tsx"));

  // 1. ZH/EN i18n parity check (keys + interpolation placeholders)
  const zhKeys = Object.keys(planMod.PLAN_UI_MESSAGES["zh-CN"]).sort();
  const enKeys = Object.keys(planMod.PLAN_UI_MESSAGES.en).sort();
  assert.deepEqual(zhKeys, enKeys, "ZH and EN message keys must match 100%");
  for (const k of zhKeys) {
    const zh = planMod.PLAN_UI_MESSAGES["zh-CN"][k], en = planMod.PLAN_UI_MESSAGES.en[k];
    assert.ok(zh && zh.trim() && en && en.trim(), `Non-empty translations required for ${k}`);
    assert.deepEqual([...zh.matchAll(/\{(\w+)\}/g)].map(m => m[1]).sort(), [...en.matchAll(/\{(\w+)\}/g)].map(m => m[1]).sort(), `Placeholder mismatch for ${k}`);
  }

  // 2. Progress percentage & event extraction math
  assert.deepEqual(plain(planMod.computePlanSummary([])), { total: 0, done: 0, inProgress: 0, pending: 0, blocked: 0, percent: 0 });
  const sampleItems = [
    { id: "s1", title: "Inspect files", status: "done" },
    { id: "s2", title: "Patch logic", status: "in_progress", note: "Handling edge case" },
    { id: "s3", title: "Fix CI blocker", status: "blocked", note: "Needs env check" },
    { id: "s4", title: "Verify tests", status: "pending" },
  ];
  assert.deepEqual(plain(planMod.computePlanSummary(sampleItems)), { total: 4, done: 1, inProgress: 1, pending: 1, blocked: 1, percent: 25 });
  assert.equal(planMod.computePlanSummary([{ id: "a", title: "A", status: "done" }, { id: "b", title: "B", status: "done" }, { id: "c", title: "C", status: "pending" }]).percent, 67);

  const events = [
    { seq: 1, act: "user", text: "Fix bug" },
    { seq: 2, act: "plan_updated", revision: 1, items: [{ id: "s1", title: "Old", status: "pending" }] },
    { seq: 3, act: "plan_updated", revision: 2, sessionId: "sid-1", items: sampleItems },
  ];
  const extracted = planMod.extractLatestPlanFromEvents(events);
  assert.equal(extracted.revision, 2);
  assert.equal(extracted.summary.percent, 25);

  // 3. React DOM rendering: empty events renders nothing
  const mount = dom.doc.createElement("div");
  dom.doc.body.appendChild(mount);
  const root = ReactDOMClient.createRoot(mount);
  root.render(React.createElement(planMod.PlanProgressCard, { events: [{ seq: 1, act: "user", text: "hi" }], lang: "en" }));
  await flush();
  assert.equal(mount.querySelector("[data-plan-progress-card]"), null, "No card when no plan exists");

  // 4. EN render from events -> progress bar, all 4 status badges, note, collapse toggle
  root.render(React.createElement(planMod.PlanProgressCard, { events, lang: "en" }));
  await flush();
  const card = mount.querySelector("[data-plan-progress-card]");
  assert.ok(card && card.getAttribute("data-plan-revision") === "2" && card.getAttribute("data-plan-percent") === "25");
  assert.ok(card.textContent.includes("Execution Plan") && card.textContent.includes("1/4 done") && card.textContent.includes("25%") && card.textContent.includes("Handling edge case"));
  assert.equal(card.querySelector('[role="progressbar"]').getAttribute("aria-valuenow"), "25");
  for (const st of ["done", "in_progress", "blocked", "pending"]) assert.ok(card.querySelector(`[data-plan-status-badge="${st}"]`), `Missing badge: ${st}`);
  assert.equal(card.querySelectorAll("[data-plan-item-id]").length, 4);

  const toggleBtn = card.querySelector("[data-plan-toggle]");
  assert.equal(toggleBtn.getAttribute("aria-expanded"), "true");
  toggleBtn.click(); await flush();
  assert.equal(toggleBtn.getAttribute("aria-expanded"), "false");
  assert.equal(mount.querySelector("[data-plan-items]"), null);
  toggleBtn.click(); await flush();
  assert.equal(toggleBtn.getAttribute("aria-expanded"), "true");
  assert.equal(mount.querySelectorAll("[data-plan-item-id]").length, 4);

  // 5. ZH locale rendering + async loadPlan merging higher revision
  let fetchedSid = "";
  root.render(React.createElement(planMod.PlanProgressCard, {
    conversationId: "sid-async",
    events,
    lang: "zh-CN",
    loadPlan: async sid => {
      fetchedSid = sid;
      return {
        ok: true, sessionId: sid, revision: 4, updatedAt: 1700000000,
        items: [{ id: "s1", title: "检查代码", status: "done" }, { id: "s2", title: "补齐测试", status: "done" }],
        summary: { total: 2, done: 2, inProgress: 0, pending: 0, blocked: 0, percent: 100 },
      };
    },
  }));
  await flush(8);
  assert.equal(fetchedSid, "sid-async");
  const zhCard = mount.querySelector("[data-plan-progress-card]");
  assert.equal(zhCard.getAttribute("data-plan-revision"), "4");
  assert.equal(zhCard.getAttribute("data-plan-percent"), "100");
  assert.ok(zhCard.textContent.includes("执行计划") && zhCard.textContent.includes("已完成 2/2") && zhCard.textContent.includes("已完成"));
  root.unmount();

  // 6. CSS-token hygiene check (0 hardcoded hex/rgb/hsl colors)
  const src = fs.readFileSync(path.join(RENDERER_SRC, "PlanProgressCard.tsx"), "utf8");
  assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(src), false, "Hardcoded hex color detected in PlanProgressCard.tsx");
  assert.equal(/\b(?:rgb|rgba|hsl|hsla)\s*\(/.test(src), false, "Hardcoded rgb/hsl color detected in PlanProgressCard.tsx");
  assert.ok(src.includes("var(--border-hairline)") && src.includes("var(--accent)") && src.includes("var(--success-text)"));

  console.log("test_m7_3_plan_ui.cjs: ALL 6 CHECKS PASSED");
}

runTests().catch(err => { console.error(err); process.exit(1); });
