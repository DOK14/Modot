/**
 * Batch 22 M5-5 Part A Node CJS unit + 500-turn performance benchmark suite (<= 450L).
 * Tests computeVisibleRange, VirtualTimelineList dynamic scroll/jump/reset/sticky/passthrough,
 * ResizeObserver measurement + fallback, 500-turn DOM & render/switch benchmarks, and M3-6 line ratchets.
 */
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const { createRequire } = require("node:module");
const path = require("node:path");
const { performance } = require("node:perf_hooks");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const RENDERER_DIR = path.join(ROOT, "desktop", "renderer-v2");
const RENDERER_SRC = path.join(RENDERER_DIR, "src");
const TIMELINE_DIR = path.join(RENDERER_SRC, "timeline");
const rendererRequire = createRequire(path.join(RENDERER_DIR, "package.json"));
const ts = rendererRequire("typescript");
const plain = v => JSON.parse(JSON.stringify(v));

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
      Object.assign(this, init);
    }
    preventDefault() { if (this.cancelable) this.defaultPrevented = true; }
    stopPropagation() { this.cancelBubble = true; }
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
      this._fire(ev, true);
      this._fire(ev, false);
      if (!ev.cancelBubble && ev.bubbles) for (let i = 1; i < chain.length; i++) { chain[i]._fire(ev, false); if (ev.cancelBubble) break; }
      return !ev.defaultPrevented;
    }
  }
  class MiniNode extends MiniEventTarget {
    constructor(nodeType, nodeName, doc) { super(); this.nodeType = nodeType; this.nodeName = nodeName; this.ownerDocument = doc; this.parentNode = null; this.childNodes = []; }
    get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; }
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
    constructor(tag, doc) {
      super(1, tag.toUpperCase(), doc);
      this.tagName = this.nodeName; this.namespaceURI = "http://www.w3.org/1999/xhtml";
      this._attrs = new Map(); this.style = {}; this.scrollTop = 0; this.clientHeight = 0; this.scrollHeight = 0; this.offsetHeight = 0;
    }
    get id() { return this._attrs.get("id") ?? ""; }
    set id(v) { this.setAttribute("id", v); }
    get className() { return this._attrs.get("class") ?? ""; }
    set className(v) { this.setAttribute("class", v); }
    setAttribute(n, v) { this._attrs.set(String(n).toLowerCase(), String(v)); }
    getAttribute(n) { const k = String(n).toLowerCase(); return this._attrs.has(k) ? this._attrs.get(k) : null; }
    hasAttribute(n) { return this._attrs.has(String(n).toLowerCase()); }
    removeAttribute(n) { this._attrs.delete(String(n).toLowerCase()); }
    getBoundingClientRect() { return { top: 0, left: 0, bottom: this.offsetHeight, right: 800, width: 800, height: this.offsetHeight }; }
    scrollTo(opts) { this.scrollTop = typeof opts === "number" ? opts : (opts?.top ?? 0); }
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
    createTextNode(text) { return new MiniText(text, this); }
    createComment(text) { return new MiniComment(text, this); }
    getElementById(id) { return this.documentElement.querySelector(`#${id}`); }
  }
  const win = new MiniEventTarget(), doc = new MiniDocument(win);
  Object.assign(win, {
    document: doc, window: win, Event: MiniEvent, Node: MiniNode, HTMLElement: MiniElement,
    HTMLIFrameElement: class extends MiniElement {},
    getComputedStyle: el => ({ overflowY: el?.style?.overflowY || "visible" }),
  });
  return { win, doc, MiniEvent };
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
    const ctx = { exports: mod.exports, module: mod, require: localRequire, console, Date, setTimeout, clearTimeout, ...globals };
    Object.defineProperty(ctx, "ResizeObserver", { get: () => globalThis.ResizeObserver, enumerable: true, configurable: true });
    vm.runInNewContext(out, ctx, { filename: resolved });
    return mod.exports;
  }
  return { load };
}

function makeTurns(prefix, count) {
  return Array.from({ length: count }, (_, i) => ({
    id: `${prefix}-turn-${i}`,
    role: i % 2 === 0 ? "user" : "executor",
    title: `Turn #${i} summary for ${prefix}`,
    body: `Detailed content for turn ${i} in ${prefix} covering steps, logs, and checks (${"x".repeat(48)}).`,
    tokens: 180 + (i % 7) * 45,
  }));
}

async function runTests() {
  const dom = createMiniDom();
  Object.assign(globalThis, {
    window: dom.win, document: dom.doc, HTMLElement: dom.win.HTMLElement,
    HTMLIFrameElement: dom.win.HTMLIFrameElement, Node: dom.win.Node, Event: dom.MiniEvent,
  });

  const observedObservers = [];
  class MockResizeObserver {
    constructor(cb) { this.cb = cb; this.nodes = new Set(); observedObservers.push(this); }
    observe(node) { this.nodes.add(node); }
    unobserve(node) { this.nodes.delete(node); }
    disconnect() { this.nodes.clear(); }
    trigger(node, height) { this.cb([{ target: node, borderBoxSize: [{ blockSize: height }], contentRect: { height } }]); }
  }

  const loader = createTsLoader({
    window: dom.win, document: dom.doc, HTMLElement: dom.win.HTMLElement, Node: dom.win.Node,
    queueMicrotask, get ResizeObserver() { return globalThis.ResizeObserver; },
  });
  const React = rendererRequire("react");
  const ReactDOM = rendererRequire("react-dom");
  const ReactDOMServer = rendererRequire("react-dom/server");
  const ReactDOMClient = rendererRequire("react-dom/client");
  const vMod = loader.load(path.join(TIMELINE_DIR, "VirtualTimelineList.tsx"));
  const { computeVisibleRange, VirtualTimelineList } = vMod;

  // 1. Pure computeVisibleRange math & exact totalHeight invariant across 500 dynamic heights
  assert.deepEqual(plain(computeVisibleRange([], 0, 800, 4)), {
    startIndex: 0, endIndex: 0, topSpacerHeight: 0, bottomSpacerHeight: 0, totalHeight: 0, offsets: [],
  });
  const dynHeights = Array.from({ length: 500 }, (_, i) => 90 + (i % 6) * 35);
  const expectedTotal = dynHeights.reduce((a, b) => a + b, 0);
  for (const scrollPos of [0, Math.floor(expectedTotal * 0.25), Math.floor(expectedTotal * 0.5), Math.max(0, expectedTotal - 800)]) {
    const r = computeVisibleRange(dynHeights, scrollPos, 800, 4);
    assert.equal(r.totalHeight, expectedTotal, "Exact total scroll height preserved");
    const renderedH = dynHeights.slice(r.startIndex, r.endIndex).reduce((a, b) => a + b, 0);
    assert.equal(r.topSpacerHeight + renderedH + r.bottomSpacerHeight, expectedTotal, "top + rendered + bottom === totalHeight");
    assert.ok(r.endIndex - r.startIndex <= 25, `Expected <= 25 rendered items, got ${r.endIndex - r.startIndex}`);
  }
  assert.equal(computeVisibleRange([0, -20, Number.NaN, 120], 0, 500, 1).totalHeight, vMod.DEFAULT_ESTIMATED_ITEM_HEIGHT * 3 + 120);

  // 2. 500-turn SSR render benchmark: BEFORE (unvirtualized 500) vs AFTER (virtualized 500)
  const renderRichTurn = turn => React.createElement(
    "article",
    { className: "conversation-item message", "data-turn-card": turn.id, "data-role": turn.role },
    React.createElement("header", { className: "mhead" }, React.createElement("strong", null, turn.title)),
    React.createElement("div", { className: "body md" },
      React.createElement("p", null, turn.body),
      React.createElement("pre", null, `step=${turn.id} tokens=${turn.tokens}`),
    ),
    React.createElement("footer", { className: "conversation-message-footer" }, `${turn.tokens} tokens`),
  );

  const conv500A = makeTurns("conv-a", 500);
  const conv500B = makeTurns("conv-b", 500);
  const origRO = globalThis.ResizeObserver;
  globalThis.ResizeObserver = undefined; // Verify SSR/Node fallback without ResizeObserver
  dom.win.ResizeObserver = undefined;

  ReactDOMServer.renderToStaticMarkup(React.createElement(VirtualTimelineList, {
    items: conv500A.slice(0, 10), getItemKey: x => x.id, renderItem: renderRichTurn,
  }));

  const ITER = 12;
  const tBeforeStart = performance.now();
  let unvirtHtml = "";
  for (let i = 0; i < ITER; i++) {
    unvirtHtml = ReactDOMServer.renderToStaticMarkup(React.createElement(VirtualTimelineList, {
      items: conv500A, getItemKey: x => x.id, renderItem: renderRichTurn,
      conversationId: "conv-a", virtualizeThreshold: 1000,
    }));
  }
  const beforeRenderMs = (performance.now() - tBeforeStart) / ITER;

  const tAfterStart = performance.now();
  let virtHtml = "";
  for (let i = 0; i < ITER; i++) {
    virtHtml = ReactDOMServer.renderToStaticMarkup(React.createElement(VirtualTimelineList, {
      items: conv500A, getItemKey: x => x.id, renderItem: renderRichTurn,
      conversationId: "conv-a", virtualizeThreshold: 40, estimatedItemHeight: 140, overscan: 4, defaultViewportHeight: 800,
    }));
  }
  const afterRenderMs = (performance.now() - tAfterStart) / ITER;

  const beforeTurnNodes = (unvirtHtml.match(/data-turn-card=/g) || []).length;
  const afterTurnNodes = (virtHtml.match(/data-turn-card=/g) || []).length;
  const domReductionPct = ((beforeTurnNodes - afterTurnNodes) / beforeTurnNodes) * 100;
  assert.equal(beforeTurnNodes, 500);
  assert.ok(afterTurnNodes > 0 && afterTurnNodes <= 25, `Expected <= 25 mounted turns, got ${afterTurnNodes}`);
  assert.ok(domReductionPct >= 95, `Expected >= 95% DOM reduction, got ${domReductionPct.toFixed(1)}%`);
  assert.ok(afterRenderMs < beforeRenderMs, `Expected virtual render (${afterRenderMs.toFixed(2)}ms) < unvirtualized (${beforeRenderMs.toFixed(2)}ms)`);
  assert.match(virtHtml, /data-virtual-spacer="top"/);

  // 3. Below-threshold passthrough (< 40 items): zero wrapper overhead
  const smallHtml = ReactDOMServer.renderToStaticMarkup(React.createElement(VirtualTimelineList, {
    items: makeTurns("small", 12), getItemKey: x => x.id, renderItem: renderRichTurn, conversationId: "small-chat",
  }));
  assert.equal((smallHtml.match(/data-turn-card=/g) || []).length, 12);
  assert.equal(smallHtml.includes("virtual-timeline-list"), false, "Small chat (<40) must render with zero wrapper overhead");
  assert.equal(smallHtml.includes("data-virtual-spacer"), false, "Small chat (<40) must render zero spacers");

  // 4. Real React 19 DOM lifecycle: scroll top->middle->bottom, scrollToIndex, ResizeObserver, switch reset, sticky streaming
  globalThis.ResizeObserver = MockResizeObserver;
  dom.win.ResizeObserver = MockResizeObserver;
  const feed = dom.doc.createElement("div");
  feed.id = "feed";
  feed.style.overflowY = "auto";
  feed.clientHeight = 800;
  feed.scrollHeight = 70000;
  feed.scrollTop = 69200;
  dom.doc.body.appendChild(feed);

  const root = ReactDOMClient.createRoot(feed);
  const listRef = React.createRef();
  const scrollContainerRef = { current: feed };
  const commit = el => ReactDOM.flushSync(() => root.render(el));

  commit(React.createElement(VirtualTimelineList, {
    ref: listRef, items: conv500A, getItemKey: x => x.id, renderItem: renderRichTurn,
    conversationId: "conv-a", scrollContainerRef, estimatedItemHeight: 140, overscan: 4, defaultViewportHeight: 800,
  }));

  let listEl = feed.querySelector(".virtual-timeline-list");
  assert.ok(listEl && listEl.getAttribute("data-virtual-end") === "500");
  assert.ok(feed.querySelectorAll("[data-turn-card]").length <= 25);

  // Dynamic scroll: TOP (0) -> MIDDLE (35000) -> BOTTOM (69200)
  ReactDOM.flushSync(() => { feed.scrollTop = 0; feed.dispatchEvent(new dom.MiniEvent("scroll")); });
  assert.equal(listEl.getAttribute("data-virtual-start"), "0");
  assert.ok(feed.querySelector('[data-turn-card="conv-a-turn-0"]'));
  assert.ok(feed.querySelectorAll("[data-turn-card]").length <= 25);

  ReactDOM.flushSync(() => { feed.scrollTop = 35000; feed.dispatchEvent(new dom.MiniEvent("scroll")); });
  const midStart = Number(listEl.getAttribute("data-virtual-start"));
  const midEnd = Number(listEl.getAttribute("data-virtual-end"));
  assert.ok(midStart <= 250 && midEnd > 250, `Middle scroll should include turn 250, got [${midStart}, ${midEnd})`);
  assert.ok(feed.querySelector('[data-turn-card="conv-a-turn-250"]'));
  assert.ok(feed.querySelectorAll("[data-turn-card]").length <= 25);

  ReactDOM.flushSync(() => { feed.scrollTop = 69200; feed.dispatchEvent(new dom.MiniEvent("scroll")); });
  assert.equal(listEl.getAttribute("data-virtual-end"), "500");
  assert.ok(feed.querySelector('[data-turn-card="conv-a-turn-499"]'));

  // scrollToIndex jump-to-turn
  let jumpedTop = 0;
  ReactDOM.flushSync(() => { jumpedTop = listRef.current.scrollToIndex(180, { align: "center", behavior: "smooth" }); });
  assert.ok(jumpedTop > 20000 && jumpedTop < 30000);
  assert.equal(feed.scrollTop, jumpedTop);
  assert.ok(feed.querySelector('[data-virtual-index="180"]'), "Target turn #180 mounted after scrollToIndex");

  // ResizeObserver dynamic height measurement updates total height accurately
  const item180Node = feed.querySelector('[data-virtual-index="180"]');
  const itemObserver = observedObservers.find(o => o.nodes.has(item180Node));
  assert.ok(itemObserver, "ResizeObserver should observe mounted virtual items");
  const heightBeforeResize = listRef.current.getVisibleRange().totalHeight;
  ReactDOM.flushSync(() => { itemObserver.trigger(item180Node, 260); });
  assert.equal(listRef.current.getVisibleRange().totalHeight, heightBeforeResize + 120);
  assert.ok(listRef.current.getMeasuredCount() >= 1);

  // Conversation-ID switch reset benchmark (500-turn conv-a -> 500-turn conv-b)
  const tSwitchVirtStart = performance.now();
  commit(React.createElement(VirtualTimelineList, {
    ref: listRef, items: conv500B, getItemKey: x => x.id, renderItem: renderRichTurn,
    conversationId: "conv-b", scrollContainerRef, estimatedItemHeight: 140, overscan: 4, defaultViewportHeight: 800,
  }));
  const virtSwitchMs = performance.now() - tSwitchVirtStart;
  listEl = feed.querySelector(".virtual-timeline-list");
  assert.equal(listEl.getAttribute("data-conversation-id"), "conv-b");
  assert.equal(listEl.getAttribute("data-virtual-end"), "500", "Conversation switch resets anchor cleanly to bottom");
  assert.equal(listRef.current.getMeasuredCount(), 0, "Old conversation height cache cleared on conversationId switch");
  assert.equal(feed.querySelector('[data-turn-card="conv-a-turn-180"]'), null, "No stale items from previous conversation");
  assert.ok(feed.querySelector('[data-turn-card="conv-b-turn-499"]'), "New conversation tail mounted immediately");
  assert.ok(feed.querySelectorAll("[data-turn-card]").length <= 25);

  // Sticky-to-bottom streaming auto-scroll (500 -> 505 turns)
  const conv505B = [...conv500B, ...makeTurns("conv-b-live", 5)];
  feed.scrollHeight = 70700;
  commit(React.createElement(VirtualTimelineList, {
    ref: listRef, items: conv505B, getItemKey: x => x.id, renderItem: renderRichTurn,
    conversationId: "conv-b", scrollContainerRef, streaming: true, stickyToBottom: true,
    estimatedItemHeight: 140, overscan: 4, defaultViewportHeight: 800,
  }));
  assert.equal(listEl.getAttribute("data-virtual-end"), "505", "Sticky bottom tracks appended streaming turns");
  assert.equal(feed.scrollTop, 70700 - 800, "Sticky bottom advances container scrollTop");

  // Unvirtualized 500-turn switch baseline for direct comparison
  commit(React.createElement(VirtualTimelineList, {
    items: conv500A, getItemKey: x => x.id, renderItem: renderRichTurn,
    conversationId: "conv-a", virtualizeThreshold: 1000,
  }));
  const tSwitchUnvirtStart = performance.now();
  commit(React.createElement(VirtualTimelineList, {
    items: conv500B, getItemKey: x => x.id, renderItem: renderRichTurn,
    conversationId: "conv-b", virtualizeThreshold: 1000,
  }));
  const unvirtSwitchMs = performance.now() - tSwitchUnvirtStart;
  assert.ok(virtSwitchMs < unvirtSwitchMs, `Expected virtual switch (${virtSwitchMs.toFixed(2)}ms) < unvirtualized (${unvirtSwitchMs.toFixed(2)}ms)`);

  ReactDOM.flushSync(() => root.unmount());
  dom.doc.body.removeChild(feed);
  globalThis.ResizeObserver = origRO;

  // 5. M3-6 line-count ratchet, wiring integrity, and zero-hardcoded-color hygiene
  const mainTimelineSrc = fs.readFileSync(path.join(RENDERER_SRC, "ConversationTimeline.tsx"), "utf8");
  const mainLines = mainTimelineSrc.split(/\r?\n/).length;
  assert.ok(mainLines <= 1500 && mainLines <= 1450, `ConversationTimeline.tsx must be <= 1,450L (got ${mainLines}L)`);
  for (const sym of ["export function ConversationTimeline", "export function PendingMessageBubble", "clearTimelineSessionCache", "VirtualTimelineList", "PlanProgressCard"]) {
    assert.ok(mainTimelineSrc.includes(sym), `ConversationTimeline.tsx missing expected symbol: ${sym}`);
  }
  const timelineFiles = fs.readdirSync(TIMELINE_DIR).filter(f => /\.(ts|tsx)$/.test(f)).sort();
  assert.ok(timelineFiles.length >= 4, `Expected modular files under src/timeline/, got ${timelineFiles.length}`);
  const lineSummary = [];
  for (const f of timelineFiles) {
    const src = fs.readFileSync(path.join(TIMELINE_DIR, f), "utf8");
    const lines = src.split(/\r?\n/).length;
    assert.ok(lines <= 1000 && lines <= 1500, `src/timeline/${f} must be <= 1,000L (got ${lines}L)`);
    assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(src), false, `Hardcoded hex color detected in src/timeline/${f}`);
    assert.equal(/\b(?:rgb|rgba|hsl|hsla)\s*\(/.test(src), false, `Hardcoded rgb/hsl color detected in src/timeline/${f}`);
    lineSummary.push(`${f}:${lines}L`);
  }

  const renderSpeedup = beforeRenderMs / Math.max(0.01, afterRenderMs);
  const switchSpeedup = unvirtSwitchMs / Math.max(0.01, virtSwitchMs);
  console.log(
    `[BENCHMARK 500-turn] DOM: ${beforeTurnNodes} -> ${afterTurnNodes} (-${domReductionPct.toFixed(1)}%) | ` +
    `SSR render: ${beforeRenderMs.toFixed(2)}ms -> ${afterRenderMs.toFixed(2)}ms (${renderSpeedup.toFixed(1)}x faster) | ` +
    `Switch(500t): ${unvirtSwitchMs.toFixed(2)}ms -> ${virtSwitchMs.toFixed(2)}ms (${switchSpeedup.toFixed(1)}x faster)`,
  );
  console.log(`[LINES] ConversationTimeline.tsx:${mainLines}L | timeline/: ${lineSummary.join(", ")}`);
  console.log("test_m5_5_timeline_virtual.cjs: ALL CHECKS PASSED");
}

runTests().catch(err => { console.error(err); process.exit(1); });
