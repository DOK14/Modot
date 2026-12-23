import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { buildPrReviewMarkdown, mountAtlasViewer } from "../atlas-ui/viewer.js";
import { mountAtlasMcpApp } from "../atlas-ui/mcp-app.js";

function createDom() {
  const docListeners = new Map();

  class FakeClassList {
    constructor(el) { this.el = el; this.set = new Set(); }
    sync() {
      this.set = new Set((this.el.className || "").split(/\s+/).filter(Boolean));
    }
    commit() { this.el.className = [...this.set].join(" "); }
    add(...names) { this.sync(); for (const n of names) this.set.add(n); this.commit(); }
    remove(...names) { this.sync(); for (const n of names) this.set.delete(n); this.commit(); }
    toggle(name, force) {
      this.sync();
      const on = force === undefined ? !this.set.has(name) : Boolean(force);
      if (on) this.set.add(name); else this.set.delete(name);
      this.commit();
      return on;
    }
    contains(name) { this.sync(); return this.set.has(name); }
  }

  class FakeNode {
    constructor(nodeType, tag = "") {
      this.nodeType = nodeType;
      this.tagName = tag.toUpperCase();
      this.childNodes = [];
      this.parentNode = null;
      this.attributes = new Map();
      this.dataset = new Proxy({}, {
        get: (_, k) => this.attributes.get("data-" + String(k).replace(/[A-Z]/g, m => "-" + m.toLowerCase())),
        set: (_, k, v) => {
          this.attributes.set("data-" + String(k).replace(/[A-Z]/g, m => "-" + m.toLowerCase()), String(v));
          return true;
        },
      });
      this.style = {};
      this.className = "";
      this.classList = new FakeClassList(this);
      this.listeners = new Map();
      this.value = "";
      this.disabled = false;
      this.selected = false;
      this.options = [];
      this.ownerDocument = doc;
      this._text = "";
    }
    get firstChild() { return this.childNodes[0] || null; }
    get textContent() {
      if (this.nodeType === 3) return this._text;
      return this.childNodes.map(c => c.textContent).join("");
    }
    set textContent(v) {
      if (this.nodeType === 3) { this._text = String(v); return; }
      this.childNodes = [];
      if (v !== "" && v !== null && v !== undefined) {
        this.append(doc.createTextNode(String(v)));
      }
    }
    append(...items) {
      for (const item of items) {
        if (item == null) continue;
        const n = typeof item === "string" ? doc.createTextNode(item) : item;
        n.parentNode = this;
        this.childNodes.push(n);
        if (this.tagName === "SELECT" && n.tagName === "OPTION") this.options.push(n);
      }
    }
    prepend(...items) {
      const previous = this.childNodes;
      this.childNodes = [];
      this.append(...items);
      this.childNodes.push(...previous);
    }
    add(opt) { this.append(opt); }
    removeChild(child) {
      const idx = this.childNodes.indexOf(child);
      if (idx >= 0) { this.childNodes.splice(idx, 1); child.parentNode = null; }
      return child;
    }
    setAttribute(k, v) {
      this.attributes.set(k, String(v));
      if (k === "class") this.className = String(v);
      if (k === "value") this.value = String(v);
    }
    getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    }
    removeEventListener(type, fn) {
      const arr = this.listeners.get(type);
      if (!arr) return;
      const idx = arr.indexOf(fn);
      if (idx >= 0) arr.splice(idx, 1);
    }
    dispatchEvent(ev) {
      ev.target = ev.target || this;
      ev.stopPropagation = ev.stopPropagation || (() => { ev._stopped = true; });
      ev.preventDefault = ev.preventDefault || (() => {});
      for (const fn of [...(this.listeners.get(ev.type) || [])]) fn(ev);
    }
    click() {
      this.dispatchEvent({ type: "click" });
      if (typeof this.onclick === "function") this.onclick({ type: "click", target: this });
    }
    focus() { this.dispatchEvent({ type: "focus" }); }
    blur() {}
    getBoundingClientRect() { return { left: 0, top: 0, right: 200, bottom: 80, width: 200, height: 80 }; }
    querySelectorAll(sel) {
      const out = [];
      const attrMatch = sel.match(/^([a-z0-9_-]*)\[([a-z0-9_-]+)(?:="([^"]*)")?\]$/i);
      const walk = node => {
        for (const child of node.childNodes) {
          if (child.nodeType === 1) {
            if (attrMatch) {
              const [, tag, attr, val] = attrMatch;
              const tagOk = !tag || child.tagName === tag.toUpperCase();
              const attrOk = val === undefined ? child.attributes.has(attr) : child.attributes.get(attr) === val;
              if (tagOk && attrOk) out.push(child);
            } else if (sel.startsWith(".") && child.classList.contains(sel.slice(1))) {
              out.push(child);
            } else if (child.tagName === sel.toUpperCase()) {
              out.push(child);
            }
            walk(child);
          }
        }
      };
      walk(this);
      return out;
    }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  }

  const doc = {
    documentElement: null,
    createElement: tag => new FakeNode(1, tag),
    createElementNS: (_, tag) => new FakeNode(1, tag),
    createTextNode: text => { const n = new FakeNode(3); n._text = String(text); return n; },
    getElementById: () => null,
    addEventListener: (type, fn) => {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    removeEventListener: (type, fn) => {
      const arr = docListeners.get(type);
      if (!arr) return;
      const idx = arr.indexOf(fn);
      if (idx >= 0) arr.splice(idx, 1);
    },
  };
  doc.documentElement = doc.createElement("html");
  return { doc, FakeNode };
}

function samplePayload({ scale = "local", kind = "behavior", withTurn = true } = {}) {
  return {
    runId: "run-v03",
    revision: "rev-1",
    activeScope: withTurn ? "turn:turn-001" : "working",
    projectName: "demo-repo",
    hasGit: true,
    canCompareMaster: true,
    overview: {
      mode: "4d",
      summary: "2 层 · 2 大板块 · 9 文件",
      impact: {
        scale,
        label: scale === "local" ? "版内变更" : scale === "cross_module" ? "多板块变更" : "架构变更",
        changedFileCount: 1,
        changedModuleCount: scale === "local" ? 1 : 2,
        addedModules: [],
        retiredModules: scale === "architectural" ? ["legacy"] : [],
        bypassCallerCount: scale === "local" ? 0 : 2,
        orphanCount: 0,
        boundaryViolationCount: 0,
        newEffectCount: 0,
      },
      turn: withTurn ? {
        scopeId: "turn:turn-001",
        title: "提交按钮改为直发审批",
        topicTitle: "订单提交流程改造",
        kind,
        summary: "跳过本地草稿直接提交审批",
        beforeAfter: { before: "点击保存本地草稿", after: "点击直接提交审批" },
        turnCount: 1,
      } : null,
      layers: [
        { id: "layer:entry", title: "入口与交互", emphasis: "standard", rank: 0 },
        { id: "layer:core", title: "核心主干", emphasis: "primary", rank: 1 },
      ],
      modules: [
        {
          id: "ui", layerId: "layer:entry", name: "前端交互", scope: "ui/",
          summary: "承载提交表单与状态呈现", capabilities: ["提交表单", "状态反馈"],
          annotationSource: "ai", stale: false, facts: ["SubmitBtn"], change: "unchanged",
          fileCount: 2, changedCount: 0, hasSubmodules: false, submoduleCount: 0, paths: ["ui/btn.ts"],
        },
        {
          id: "api", layerId: "layer:core", name: "订单接口", scope: "api/",
          summary: "负责订单校验与审批流转", capabilities: ["订单提交", "审批校验"],
          annotationSource: "ai", stale: false, facts: ["submit"], change: "modified",
          fileCount: 8, changedCount: 1, hasSubmodules: true, submoduleCount: 2, paths: ["api/orders.py", "api/helper.py"],
        },
      ],
      relations: [
        { from: "ui", to: "api", label: "前端靠订单接口直发审批", calls: 2, imports: 1, weight: 7, primary: true, samples: ["onClick -> submit"], change: "unchanged" },
      ],
      submodules: [
        {
          id: "api::orders", moduleId: "api", name: "订单提交流程", summary: "核心下单提交逻辑",
          annotationSource: "ai", stale: false, isHub: false, isTest: false, change: "modified",
          fileCount: 5, changedCount: 1, paths: ["api/orders.py"], facts: ["submit"], externalIn: [{ moduleId: "ui", weight: 7 }], externalOut: [],
        },
        {
          id: "api::hub", moduleId: "api", name: "共享底座", summary: "",
          annotationSource: "facts", stale: false, isHub: true, isTest: false, change: "unchanged",
          fileCount: 3, changedCount: 0, paths: ["api/helper.py"], facts: ["log"], externalIn: [], externalOut: [],
        },
      ],
      submoduleRelations: [
        { moduleId: "api", from: "api::orders", to: "api::hub", label: "写入审计日志", calls: 1, imports: 1, weight: 4, samples: ["submit -> log"], change: "unchanged" },
      ],
      files: [
        { path: "ui/btn.ts", moduleId: "ui", submoduleId: null, dir: "ui", summary: "提交按钮组件", annotationSource: "ai", stale: false, facts: ["onClick"], change: "unchanged", inCount: 0, outCount: 1 },
        { path: "api/orders.py", moduleId: "api", submoduleId: "api::orders", dir: "api", summary: "订单提交入口", annotationSource: "ai", stale: false, facts: ["submit"], change: "modified", inCount: 1, outCount: 1 },
      ],
      fileEdges: [{ from: "ui/btn.ts", to: "api/orders.py", calls: 1, imports: 1, added: 0, toNames: ["submit"], fromSymbols: ["ui/btn.ts#onClick"], samples: ["onClick -> submit"] }],
      changeFlows: [{
        id: "flow-1", title: "按钮直发审批链路", trigger: "点击提交按钮", source: "ai",
        steps: [
          { path: "ui/btn.ts", symbolId: "ui/btn.ts#onClick", symbolName: "onClick", moduleId: "ui", submoduleId: null, label: "点击触发提交", changeNote: "", change: "unchanged", verifiedLink: "start", riskCount: 0, highRisk: false },
          { path: "api/orders.py", symbolId: "api/orders.py#submit", symbolName: "submit", moduleId: "api", submoduleId: "api::orders", label: "直接提交审批", summary: "跳过本地草稿直接提交审批", changeNote: "draft -> live", change: "modified", verifiedLink: "direct", riskCount: 1, highRisk: false },
        ],
      }],
      risks: [{
        kind: "bypass", severity: "warn", path: "api/orders.py", symbolId: "api/orders.py#submit", source: "static",
        note: "修改了 submit，但未修改的旁路调用方也在依赖它",
        callers: [{ id: "ui/btn.ts#onClick", path: "ui/btn.ts", name: "onClick", moduleId: "ui" }],
      }],
      stats: { fileCount: 2, changedFileCount: 1, moduleCount: 2, changedModuleCount: 1 },
    },
    timeline: {
      activeScope: "turn:turn-001",
      hasGit: true,
      canCompareMaster: true,
      workingChangedCount: 1,
      hasUnrecorded: false,
      latestTurnId: "turn-001",
      batches: [{
        id: "topic-1", title: "订单提交流程改造", turnCount: 1, latestSeq: 1, latestKind: kind, scale,
        scaleLabel: scale === "local" ? "版内变更" : "架构变更", changedCount: 1,
        turns: [{ id: "turn-001", seq: 1, topicId: "topic-1", topicTitle: "订单提交流程改造", title: "提交按钮改为直发审批", kind, summary: "", createdAt: "2026-12-09T00:00:00Z", changedCount: 1, scale, scaleLabel: "版内变更" }],
      }],
    },
    symbols: {
      nodes: [
        { id: "ui/btn.ts#onClick", path: "ui/btn.ts", moduleId: "ui", name: "onClick", qualifiedName: "onClick", kind: "function", startLine: 1, endLine: 4, exported: true, change: "unchanged", inCount: 0, outCount: 1, orphan: false },
        { id: "api/orders.py#submit", path: "api/orders.py", moduleId: "api", submoduleId: "api::orders", name: "submit", qualifiedName: "submit", kind: "function", startLine: 1, endLine: 4, exported: true, change: "modified", inCount: 1, outCount: 1, orphan: false, doc: "直发订单审批" },
        { id: "api/orders.py#validate", path: "api/orders.py", moduleId: "api", submoduleId: "api::orders", name: "validate", qualifiedName: "validate", kind: "function", startLine: 6, endLine: 9, exported: false, change: "unchanged", inCount: 1, outCount: 0, orphan: false },
      ],
      internalEdges: [{ path: "api/orders.py", source: "api/orders.py#submit", target: "api/orders.py#validate", kind: "call", line: 3, change: "unchanged" }],
      externalEdges: [{ source: "ui/btn.ts#onClick", target: "api/orders.py#submit", sourcePath: "ui/btn.ts", targetPath: "api/orders.py", sourceName: "onClick", targetName: "submit", kind: "call", line: 2, change: "unchanged" }],
      blastRadius: [],
      unresolvedCount: 0,
    },
  };
}

function sampleChangeMap() {
  const graph = samplePayload();
  const { overview, symbols } = graph;
  const submit = symbols.nodes.find(n => n.name === "submit");
  const destination = (path, name) => {
    const file = { path, moduleId: "api", submoduleId: "api::hub", change: "unchanged" };
    const node = { ...file, id: path + "#" + name, name, qualifiedName: name, kind: "function", startLine: 2, endLine: 3 };
    overview.files.push(file);
    symbols.nodes.push(node);
    return node;
  };
  const log = destination("api/helper.py", "log");
  const save = destination("api/draft.py", "save");
  const link = (to, change) => ({
    source: submit.id, target: to.id, sourcePath: submit.path, targetPath: to.path,
    kind: "call", line: 3, count: 1, change,
  });
  const added = link(log, "added");
  symbols.externalEdges.push(added);
  overview.fileEdges.push({ from: submit.path, to: log.path, calls: 1, imports: 0, added: 1 });
  overview.changeMap = {
    available: true, nodes: [submit, log, save], removedFiles: [],
    edges: [added, link(save, "removed")],
    risks: [{ ...overview.risks[0], note: "本轮订单调用风险" }],
  };
  overview.architectureRisks = [{ ...overview.risks[0], note: "全库依赖风险" }];
  return graph;
}

test("change canvas keeps the same edit through four levels and excludes unrelated files and functions", () => {
  const root = createDom().doc.createElement("div");
  const viewer = mountAtlasViewer({ root });
  viewer.setGraph(sampleChangeMap());
  for (const [level, id] of [
    ["4d", "api"], ["3d", "api::orders"], ["2d", "api/orders.py"], ["1d", "api/orders.py#submit"],
  ]) {
    root.querySelector(`button[data-atlas-change-level="${level}"]`).click();
    const picker = root.querySelector("select[data-atlas-change-picker]");
    assert.equal(picker.options.find(option => option.selected)?.value, id, level + " change target");
    assert.ok(root.querySelector("[data-atlas-change-turn]"));
    const target = root.querySelector(`button[data-atlas-change-node="${id}"]`);
    assert.ok(target, id);
    target.click();
    if (level === "2d") {
      assert.ok(!picker.options.some(option => option.value === "ui/btn.ts"));
      assert.ok(root.querySelector('[data-atlas-change-peer="api/helper.py"]'));
      assert.ok(root.querySelector('[data-atlas-change-peer="api/draft.py"]'));
    }
  }
  const picker = root.querySelector("select[data-atlas-change-picker]");
  assert.ok(!picker.options.some(option => option.value === "api/orders.py#validate"));
  assert.match(root.querySelector('[data-atlas-change-peer="api/helper.py#log"]').textContent, /未改动/);
  assert.match(root.querySelector('[data-atlas-change-peer="api/draft.py#save"]').textContent, /未改动/);
  const notes = root.querySelector(".av-inspector").textContent;
  assert.match(notes, /新增 调用 · L3.*submit → log/);
  assert.match(notes, /移除 调用 · 改前 L3.*submit → save/);
  picker.value = "api/helper.py#log";
  picker.dispatchEvent({ type: "change" });
  root.querySelector('[data-atlas-change-level="4d"]').click();
  root.querySelector('[data-atlas-change-level="1d"]').click();
  assert.equal(root.querySelector("select[data-atlas-change-picker]").options.find(o => o.selected)?.value, picker.value);
  viewer.destroy();
});

test("local relationships show live callers and exclude the removed call until returning to changes", async () => {
  const root = createDom().doc.createElement("div");
  const viewer = mountAtlasViewer({ root });
  viewer.setGraph(sampleChangeMap());
  root.querySelector('[data-atlas-change-level="1d"]').click();
  root.querySelector('[data-atlas-change-node="api/orders.py#submit"]').click();
  root.querySelector("[data-atlas-neighbors]").click();
  await new Promise(resolve => setImmediate(resolve));
  const peers = () => root.querySelectorAll("[data-atlas-change-peer]").map(el => el.dataset.atlasChangePeer).sort();
  assert.deepEqual(peers(), ["api/helper.py#log", "api/orders.py#validate", "ui/btn.ts#onClick"]);
  assert.equal(root.querySelector("[data-atlas-change-turn]"), null);
  root.querySelector("[data-atlas-return-map]").click();
  assert.deepEqual(peers(), ["api/draft.py#save", "api/helper.py#log"]);
  viewer.destroy();
});

test("refreshing a local 1D view requests a fresh file slice and recovers direct links", async () => {
  const root = createDom().doc.createElement("div");
  const { symbols, ...payload } = sampleChangeMap();
  const reads = [];
  const viewer = mountAtlasViewer({
    root, loadFileSymbols: async path => {
      reads.push(path);
      return { ...symbols, nodes: symbols.nodes.filter(n => n.path === path), peerNodes: symbols.nodes };
    },
  });
  viewer.setGraph(payload);
  root.querySelector('[data-atlas-change-level="1d"]').click();
  root.querySelector('[data-atlas-change-node="api/orders.py#submit"]').click();
  root.querySelector("[data-atlas-neighbors]").click();
  await new Promise(resolve => setImmediate(resolve));
  const peers = () => root.querySelectorAll("[data-atlas-change-peer]").map(el => el.dataset.atlasChangePeer).sort();
  const before = peers();
  assert.equal(before.length, 3);
  viewer.setGraph({ ...payload, revision: "next" });
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(peers(), before);
  assert.deepEqual(reads, ["api/orders.py", "api/orders.py"]);
  viewer.destroy();
});

test("locating a changed peripheral module opens its architecture drawer", () => {
  const root = createDom().doc.createElement("div");
  const graph = sampleChangeMap();
  graph.overview.layers.push({ id: "layer:test-map", emphasis: "peripheral", rank: 4, title: "Test" });
  graph.overview.modules.find(m => m.id === "api").layerId = "layer:test-map";
  const viewer = mountAtlasViewer({ root });
  viewer.setGraph(graph);
  root.querySelector('[data-atlas-change-node="api"]').click();
  root.querySelector("[data-atlas-locate]").click();
  const selected = root.querySelector('[data-atlas-module="api"]');
  assert.ok(selected.classList.contains("av-dock-row") && selected.classList.contains("is-selected"));
  root.querySelector("[data-atlas-return-map]").click();
  assert.ok(root.querySelector('[data-atlas-change-node="api"]'));
  viewer.destroy();
});

test("change canvas opens the selected function in architecture and returns to the same change", async () => {
  const root = createDom().doc.createElement("div");
  const source = {
    path: "api/orders.py", startLine: 1, endLine: 4, text: "def submit():\n    log()",
    historical: false, sha256: "a".repeat(64),
  };
  const opened = [];
  const viewer = mountAtlasViewer({
    root,
    loadSource: async id => ({ ...source, text: source.text + " # " + id }),
    onOpenExternalSource: (id, record) => opened.push([id, record.path, record.startLine]),
  });
  viewer.setGraph(sampleChangeMap());
  root.querySelector('[data-atlas-change-level="1d"]').click();
  const target = '[data-atlas-change-node="api/orders.py#submit"]';
  root.querySelector(target).click();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(root.querySelector(".av-inspector").textContent, /log\(\) # api\/orders\.py#submit/);
  root.querySelector("[data-atlas-preview-open-source]").click();
  assert.deepEqual(opened, [["api/orders.py#submit", "api/orders.py", 1]]);
  root.querySelector("[data-atlas-locate]").click();
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(root.querySelector('[data-atlas-symbol="api/orders.py#submit"]'));
  root.querySelector("[data-atlas-return-map]").click();
  assert.ok(root.querySelector(target));
  viewer.destroy();
});

test("Change Flow always reopens the layered map, including from the walkthrough itself", () => {
  const root = createDom().doc.createElement("div");
  const viewer = mountAtlasViewer({ root });
  const graph = sampleChangeMap();
  viewer.setGraph(graph);
  const button = name => root.querySelector('[data-atlas-mode="' + name + '"]');
  root.querySelector('[data-atlas-change-level="2d"]').click();
  for (const viaArchitecture of [true, false]) {
    root.querySelector("[data-atlas-read-flow]").click();
    assert.ok(root.querySelector("[data-atlas-flow-banner]"));
    if (viaArchitecture) button("arch").click();
    button("flow").click();
    assert.ok(root.querySelector('[data-atlas-change-node="api/orders.py"]'));
    assert.equal(root.querySelector("[data-atlas-flow-banner]"), null);
  }
  viewer.destroy();
});

test("workroom runs retain the actual edit interval in the menu, map and walkthrough", () => {
  const root = createDom().doc.createElement("div");
  const viewer = mountAtlasViewer({ root });
  const graph = sampleChangeMap();
  const firstAt = new Date(2026, 11, 15, 18, 3, 1).toISOString();
  const latestAt = new Date(2026, 11, 15, 18, 4, 9).toISOString();
  const edit = { firstAt, latestAt, timeKind: "change", hasChanges: true };
  graph.timeline.retainedScopes = [
    { ...edit, id: "task", label: "本任务累计" },
    { ...edit, id: "run:alpha", label: "运行 alpha", runId: "alpha" },
    { id: "run:beta", label: "运行 beta", runId: "beta", timeKind: "run", firstAt, latestAt },
  ];
  graph.activeScope = "working";
  graph.overview.turn = null;
  viewer.setGraph(graph);
  assert.equal(root.querySelector("[data-atlas-turn-time]"), null);
  root.querySelector("[data-atlas-scope-btn]").click();
  const interval = /2026-12-15 18:03:01 – 18:04:09/;
  for (const id of ["task", "run:alpha"]) {
    assert.match(root.querySelector('[data-atlas-scope-option="' + id + '"]').textContent, interval);
  }
  root.querySelector('[data-atlas-mode="arch"]').click();
  viewer.setGraph({ ...graph, activeScope: "run:alpha" });
  const stamp = () => root.querySelector("[data-atlas-turn-time]")?.textContent || "";
  assert.match(stamp(), interval);
  assert.match(stamp(), /改动/);
  assert.match(root.querySelector(".av-scope-label").textContent, /12-15 18:03/);
  root.querySelector("[data-atlas-read-flow]").click();
  assert.match(stamp(), interval);
  viewer.setGraph({ ...graph, activeScope: "run:beta" });
  assert.match(stamp(), /运行/);
  assert.doesNotMatch(stamp(), /改动/);
  viewer.destroy();
});

test("an empty retained comparison shows its own time, never a fabricated edit date", () => {
  const root = createDom().doc.createElement("div");
  const viewer = mountAtlasViewer({ root });
  const graph = sampleChangeMap();
  graph.overview.turn = null;
  graph.overview.files = [];
  graph.overview.changeMap.nodes = [];
  graph.overview.changeMap.edges = [];
  graph.overview.changeFlows = [];
  graph.overview.impact.changedFileCount = 0;
  for (const m of graph.overview.modules) m.change = "unchanged";
  const last = new Date(2026, 11, 15, 22, 9, 3).toISOString();
  graph.timeline.retainedScopes = [
    { id: "run:reverted", runId: "reverted", timeKind: "change", latestAt: last },
    { id: "run:empty", runId: "empty", timeKind: "run", latestAt: last },
    { id: "run:undated", runId: "undated" },
  ];
  for (const [id, label] of [["reverted", "改动时间 2026-12-15 22:09:03"],
      ["empty", "运行时间 2026-12-15 22:09:03"], ["undated", "时间未记录"]]) {
    viewer.setGraph({ ...graph, activeScope: "run:" + id });
    assert.equal(root.querySelector("[data-atlas-change-turn]"), null);
    assert.equal(root.querySelector("[data-atlas-turn-time]")?.textContent, label);
  }
  viewer.destroy();
});

test("a workspace without HEAD opens the latest changed local scope only on Change Flow", () => {
  const root = createDom().doc.createElement("div");
  const chosen = [];
  const viewer = mountAtlasViewer({ root, onSelectScope: id => chosen.push(id) });
  const graph = sampleChangeMap();
  graph.activeScope = "working";
  graph.hasGit = false;
  graph.overview.turn = null;
  graph.overview.changeMap.available = false;
  graph.overview.changeFlows = [];
  graph.overview.impact.changedFileCount = 0;
  for (const mod of graph.overview.modules) mod.change = "unchanged";
  const write = { id: "run:a", runId: "a", label: "运行 a", hasChanges: true, latestAt: "2026-12-15T01:00:00Z" };
  graph.timeline = { batches: [], retainedScopes: [
    { id: "task", label: "本任务累计", hasChanges: true, latestAt: "2026-12-15T02:00:00Z" },
    { ...write, id: "run:n", runId: "n", hasChanges: false, latestAt: "2026-12-15T01:30:00Z" },
    write,
  ], repositoryTurns: [{ scopeId: "repo:elsewhere", createdAt: "2026-12-16T01:00:00Z", changedCount: 7 }] };
  viewer.setGraph(graph);
  assert.deepEqual(chosen, []);
  const flow = () => root.querySelector('[data-atlas-mode="flow"]').click();
  flow();
  assert.deepEqual(chosen, ["run:a"]);
  const saved = sampleChangeMap();
  saved.overview.turn = null;
  viewer.setGraph({ ...saved, timeline: graph.timeline, activeScope: "run:a" });
  assert.ok(root.querySelector("[data-atlas-change-level]"));
  const back = root.querySelector("[data-atlas-repo-return]");
  assert.notEqual(back.style.display, "none");
  back.click();
  viewer.setGraph(graph);
  assert.deepEqual(chosen, ["run:a", "working"]);
  graph.timeline.batches = [{ id: "batch", turns: [
    { id: "t5", changedCount: 1, createdAt: "2026-12-15T02:05:45Z" },
  ] }];
  viewer.setGraph(graph);
  flow();
  assert.equal(chosen.at(-1), "turn:t5");
  viewer.setGraph({ ...graph, timeline: { batches: [], retainedScopes: [] } });
  flow();
  assert.ok(root.querySelector("[data-atlas-change-level]"));
  assert.ok(root.querySelector(".av-map-unavailable"));
  assert.equal(root.querySelector("[data-atlas-flow-banner]"), null);
  assert.equal(chosen.length, 3);
  viewer.destroy();
});

test("one click on the shared first paint survives the live timeline unless the user navigates away", () => {
  for (const action of ["wait", "architecture", "other checkout"]) {
    const root = createDom().doc.createElement("div");
    const calls = [];
    const viewer = mountAtlasViewer({ root, onSelectScope: id => calls.push(id) });
    const graph = sampleChangeMap();
    graph.activeScope = "working";
    graph.worktreePath = "/original";
    graph.overview.turn = null;
    graph.overview.impact.changedFileCount = 0;
    for (const m of graph.overview.modules) m.change = "unchanged";
    graph.overview.changeMap.available = false;
    graph.overview.changeFlows = [];
    graph.timeline = { batches: [] };
    viewer.setGraph({ ...graph, timelinePending: true });
    root.querySelector('[data-atlas-mode="flow"]').click();
    assert.deepEqual(calls, []);
    if (action === "architecture") root.querySelector('[data-atlas-mode="arch"]').click();
    if (action === "other checkout") graph.worktreePath = "/different";
    graph.timeline = { batches: [], retainedScopes: [
      { id: "run:x", runId: "x", label: "运行 x", hasChanges: true, latestAt: "2026-12-15T11:01:02Z" },
    ] };
    viewer.setGraph(graph);
    viewer.setGraph(graph);
    assert.deepEqual(calls, action === "wait" ? ["run:x"] : [], action);
    viewer.destroy();
  }
});

test("the menu, scope label and turn card use local ledger times, never the refresh clock", () => {
  const root = createDom().doc.createElement("div");
  const viewer = mountAtlasViewer({ root });
  const graph = sampleChangeMap();
  const firstAt = new Date(2026, 11, 9, 23, 54, 0).toISOString();
  const latestAt = new Date(2026, 11, 10, 0, 55, 43).toISOString();
  const turn = { id: "fifth", title: "Viewer change", createdAt: latestAt, seq: 5, changedCount: 1 };
  const batch = { id: "week", title: "Atlas", turnCount: 2, firstAt, latestAt, changedCount: 2,
    turns: [{ ...turn, id: "fourth", seq: 4, createdAt: firstAt }, turn] };
  graph.timeline = { batches: [batch] };
  graph.overview.turn = turn;
  graph.activeScope = "turn:fifth";
  viewer.setGraph(graph);
  const time = () => root.querySelector("[data-atlas-turn-time]")?.textContent;
  assert.match(time(), /2026-12-10 00:55:43/);
  assert.match(root.querySelector("[data-atlas-scope-btn]").textContent, /12-10 00:55/);
  root.querySelector("[data-atlas-scope-btn]").click();
  assert.match(root.querySelector('[data-atlas-scope-option="turn:fifth"]').textContent, /2026-12-10 00:55:43/);
  assert.match(root.querySelector('[data-atlas-scope-option="topic:week"]').textContent, /2026-12-09 23:54:00 – 2026-12-10 00:55:43/);
  viewer.setGraph({ ...graph, overview: { ...graph.overview, turn: { title: turn.title } } });
  assert.match(time(), /2026-12-10 00:55:43/);
  viewer.setGraph({ ...graph, timeline: null, overview: { ...graph.overview, turn: { title: turn.title } } });
  assert.equal(time(), undefined);
  viewer.destroy();
});

test("repository history filters by local date, time and title and keeps duplicate turn IDs distinct", () => {
  const root = createDom().doc.createElement("div");
  const calls = [];
  const viewer = mountAtlasViewer({ root, onSelectScope: scope => calls.push(scope) });
  const graph = sampleChangeMap();
  const remote = "repo:" + "b".repeat(64) + ":turn-001";
  const common = { id: "turn-001", seq: 1, changedCount: 3 };
  const sibling = { ...common, scopeId: remote, checkout: "B/src", label: "Review", title: "跨层搜索",
    createdAt: new Date(2026, 11, 10, 0, 55, 43).toISOString(), current: false };
  const local = { ...common, scopeId: "turn:turn-001", checkout: "A/src", label: "", title: "本轮编辑",
    createdAt: new Date(2026, 11, 9, 23, 30, 10).toISOString(), current: true };
  graph.timeline.repositoryTurns = [sibling, local];
  viewer.setGraph(graph);
  const select = key => root.querySelector("[data-atlas-repo-" + key + "]");
  const matches = () => root.querySelectorAll("[data-atlas-repo-turn]").map(r => r.dataset.atlasScopeOption);
  const filter = (key, value) => {
    select(key).value = value;
    select(key).dispatchEvent({ type: "input" });
  };
  select("timeline").click();
  assert.deepEqual(matches(), [remote, local.scopeId]);
  filter("search", "00:55");
  assert.deepEqual(matches(), [remote]);
  filter("date", "2026-12-09");
  assert.deepEqual(matches(), []);
  select("clear").click();
  filter("date", "2026-12-09");
  assert.deepEqual(matches(), [local.scopeId]);
  select("clear").click();
  filter("search", "跨层");
  assert.deepEqual(matches(), [remote]);
  select("turn").click();
  assert.deepEqual(calls, [remote]);
  viewer.setGraph({ ...graph, activeScope: remote, overview: { ...graph.overview, turn: sibling } });
  assert.match(root.querySelector("[data-atlas-scope-btn]").textContent, /B\/src/);
  assert.match(root.querySelector("[data-atlas-turn-time]").textContent, /00:55:43/);
  assert.equal(select("return").style.display, "");
  select("return").click();
  assert.deepEqual(calls, [remote, "working"]);
  const clean = samplePayload({ withTurn: false });
  clean.overview.modules.forEach(m => { m.change = "unchanged"; });
  clean.overview.impact.changedFileCount = 0;
  clean.overview.changeFlows = [];
  viewer.setGraph({ ...clean, runId: graph.runId, activeScope: "working", timeline: null });
  assert.ok(root.querySelector('[data-atlas-mode="arch"]').classList.contains("is-active"));
  assert.equal(select("timeline").style.display, "none");
  assert.equal(select("return").style.display, "none");
  viewer.destroy();
});

test("a failed repository turn refresh clears its source and keeps the way back to the original workspace", async () => {
  const root = createDom().doc.createElement("div");
  const working = samplePayload({ withTurn: false });
  const remote = "repo:" + "b".repeat(64) + ":turn-001";
  working.timeline.repositoryTurns = [{ ...working.timeline.batches[0].turns[0], scopeId: remote, checkout: "B" }];
  let scope = "working";
  const viewer = mountAtlasViewer({
    root,
    onSelectScope: next => { scope = next; },
    loadSource: async () => ({ text: scope === remote ? "B_ONLY_SOURCE" : "A_SOURCE", historical: scope === remote }),
    onRefresh: () => {
      viewer.setBusy(true);
      viewer.setGraph(null, "", scope);
      viewer.setStatus("404", "error");
      viewer.setBusy(false);
    },
  });
  viewer.setGraph(working);
  root.querySelector("[data-atlas-repo-timeline]").click();
  root.querySelector("[data-atlas-repo-turn]").click();
  assert.equal(scope, remote);
  viewer.setGraph({ ...samplePayload(), activeScope: remote });
  await Promise.resolve();
  assert.match(root.textContent, /B_ONLY_SOURCE/);
  root.querySelector("[data-atlas-refresh]").click();
  assert.doesNotMatch(root.textContent, /B_ONLY_SOURCE/);
  assert.equal(root.querySelector(".av-status-msg").textContent, "404");
  const back = root.querySelector("[data-atlas-repo-return]");
  assert.equal(back.style.display, "");
  assert.equal(back.disabled, false);
  back.click();
  assert.equal(scope, "working");
  viewer.setGraph(working);
  await Promise.resolve();
  assert.match(root.textContent, /A_SOURCE/);
  assert.doesNotMatch(root.textContent, /B_ONLY_SOURCE/);
  assert.equal(back.style.display, "none");
  viewer.destroy();
});

test("risk details open on demand and never mix this turn with repository-wide risks", () => {
  const root = createDom().doc.createElement("div");
  const viewer = mountAtlasViewer({ root });
  viewer.setGraph(sampleChangeMap());
  assert.doesNotMatch(root.textContent, /全库依赖风险|本轮订单调用风险/);
  root.querySelector('button[data-atlas-risk-scope="change"]').click();
  assert.match(root.textContent, /本轮订单调用风险/);
  assert.doesNotMatch(root.textContent, /全库依赖风险/);
  root.querySelector('[data-atlas-mode="arch"]').click();
  assert.doesNotMatch(root.textContent, /全库依赖风险|本轮订单调用风险/);
  root.querySelector('button[data-atlas-risk-scope="architecture"]').click();
  assert.match(root.textContent, /全库依赖风险/);
  assert.doesNotMatch(root.textContent, /本轮订单调用风险/);
  root.querySelector('button[data-atlas-risk-scope="architecture"]').click();
  assert.equal(root.querySelector(".av-map-risks"), null);
  viewer.destroy();
});

test("refreshing a renamed flow step shows the current symbol in the inspector, diff and source", async () => {
  const { doc } = createDom();
  const root = doc.createElement("div");
  const reads = [];
  const viewer = mountAtlasViewer({
    root,
    loadSymbolDiff: async id => { reads.push(id); return { text: "+" + id }; },
    loadSource: async id => { reads.push(id); return { path: "api/orders.py", startLine: 6, endLine: 6, text: id }; },
  });
  const before = samplePayload({ withTurn: false });
  before.overview.changeFlows[0].steps.shift();
  viewer.setGraph(before);
  const inspector = root.querySelector(".av-inspector");
  assert.match(inspector.textContent, /orders\.py#submit/);
  reads.length = 0;

  const after = structuredClone(before);
  after.revision = "rev-2";
  Object.assign(after.overview.changeFlows[0].steps[0], {
    symbolId: "api/orders.py#publish", symbolName: "publish", label: "发布订单",
  });
  viewer.setGraph(after);
  assert.equal(inspector.querySelector(".av-ins-title").textContent, "发布订单");
  assert.match(inspector.textContent, /orders\.py#publish/);
  assert.doesNotMatch(inspector.textContent, /orders\.py#submit/);
  inspector.querySelector('[data-atlas-code-tab="source"]').click();
  await Promise.resolve();
  assert.deepEqual(reads, ["api/orders.py#publish", "api/orders.py#publish"]);
  viewer.destroy();
});

test("refresh follows the selected symbol across reordered flows and uses its new neighbors", () => {
  const { doc } = createDom();
  const root = doc.createElement("div");
  const viewer = mountAtlasViewer({ root });
  const before = samplePayload({ withTurn: false });
  viewer.setGraph(before);
  root.querySelector('[data-atlas-flow-step="0:1"]').click();
  const after = structuredClone(before);
  after.revision = "rev-2";
  const flow = after.overview.changeFlows[0];
  const [click, submit] = flow.steps;
  flow.steps = [click];
  after.overview.changeFlows.push({
    ...flow, id: "flow-2", steps: [
      { ...submit, label: "提交最新订单" },
      { ...submit, symbolId: "api/orders.py#validate", symbolName: "validate", label: "重新校验" },
    ],
  });
  viewer.setGraph(after);
  assert.equal(root.querySelector('[data-atlas-flow-step="1:0"]').getAttribute("aria-selected"), "true");
  assert.equal(root.querySelector(".av-ins-title").textContent, "提交最新订单");
  root.querySelector('[data-atlas-step-neighbor="1"]').click();
  assert.equal(root.querySelector(".av-ins-title").textContent, "重新校验");
  viewer.destroy();
});

test("refresh clears a missing or ambiguous step without guessing a different source", () => {
  const { doc } = createDom();
  for (const change of ["removed", "ambiguous", "empty"]) {
    const root = doc.createElement("div");
    const reads = [];
    const viewer = mountAtlasViewer({
      root,
      loadSource: async id => { reads.push(id); return { text: id, startLine: 1 }; },
    });
    const before = samplePayload({ withTurn: false });
    viewer.setGraph(before);
    root.querySelector('[data-atlas-flow-step="0:1"]').click();
    const after = structuredClone(before);
    const [flow] = after.overview.changeFlows;
    if (change === "removed") {
      Object.assign(flow.steps[1], { symbolId: "api/orders.py#validate", symbolName: "validate" });
    } else if (change === "ambiguous") {
      after.overview.changeFlows.push({ ...flow, id: "flow-2", steps: [flow.steps[1]] });
    } else {
      after.overview.changeFlows = [];
    }
    reads.length = 0;
    viewer.setGraph(after);
    assert.equal(root.querySelector(".av-inspector").classList.contains("is-open"), false, change);
    assert.deepEqual(reads, [], change);
    viewer.destroy();
  }
});

test("viewer defaults to Change Flow when changes exist, hides skeleton for 版内变更, shows skeleton for 架构变更, and drills 4D->3D->2D->1D", async () => {
  const { doc } = createDom();
  const root = doc.createElement("div");
  let requestedScope = null;
  let baselinePinned = 0;
  const dispatched = [];

  const viewer = mountAtlasViewer({
    root,
    loadSymbolDiff: async id => ({ path: "api/orders.py", text: `@@ -1,2 +1,2 @@\n-return 'draft' # ${id}\n+return 'live'\n` }),
    loadDiff: async path => ({ path, text: "@@ -1,2 +1,2 @@\n-old\n+new\n" }),
    loadSource: async id => ({ path: "api/orders.py", startLine: 1, endLine: 4, text: `def submit(): # ${id}\n    return 'live'` }),
    onSelectScope: scope => { requestedScope = scope; },
    onPinBaseline: () => { baselinePinned += 1; },
    onDispatchAgent: async (prompt, opts) => {
      dispatched.push({ prompt, opts });
      return { ok: true, conversationId: "bg-conv-1" };
    },
  });

  // 0. Before graph loads, setProgress renders a visible staged progress card!
  viewer.setProgress({ step: 2, totalSteps: 5, percent: 42, label: "扫描工作树源码…", detail: "120 个文件", elapsedMs: 1200 });
  assert.ok(root.querySelector('[data-atlas-progress="1"]'));
  assert.match(root.textContent, /42%/);
  assert.match(root.textContent, /扫描工作树源码/);
  viewer.setProgress(null);

  // 1. 版内变更 -> lands on 改动流程 with Before->After and NO heavy Review Skeleton.
  viewer.setGraph(samplePayload({ scale: "local", kind: "behavior" }));
  assert.ok(root.querySelector('[data-atlas-flow-banner="1"]'));
  assert.equal(root.querySelector('[data-atlas-review-skeleton="1"]'), null);
  assert.match(root.textContent, /点击保存本地草稿/);
  assert.match(root.textContent, /点击直接提交审批/);

  // Click step 2 -> verifies file#symbol appears FIRST in step coordinates + summary renders, then loads symbol diff!
  const step2El = root.querySelector('[data-atlas-flow-step="0:1"]');
  assert.match(step2El.querySelector(".av-step-loc").textContent, /^orders\.py#submit · /);
  assert.match(step2El.querySelector(".av-step-sub").textContent, /跳过本地草稿直接提交审批/);
  step2El.click();
  await new Promise(r => setTimeout(r, 10));
  assert.match(root.textContent, /return 'live'/);

  // Jump from flow step -> 1D architecture view of api/orders.py!
  root.querySelector('[data-atlas-locate-arch="1"]').click();
  await new Promise(r => setTimeout(r, 10));
  assert.ok(root.querySelector('[data-atlas-container-frame="1d"]'));
  assert.ok(root.querySelector('[data-atlas-symbol="api/orders.py#submit"]'));
  assert.ok(root.querySelector('[data-atlas-symbol="api/orders.py#validate"]'));
  // Clean 1D canvas must NOT dump external 1D caller cards onto the canvas; it exposes compact port pills instead!
  assert.equal(root.querySelector('[data-atlas-symbol="ui/btn.ts#onClick"]'), null);
  assert.ok(root.querySelector('[data-atlas-sym-port-in="api/orders.py#submit"]'));

  // Click incoming port pill -> Cross-Dimension Hierarchical Traceback (1D -> 4D <-> Relation <-> Caller 4D -> 2D -> 1D)!
  root.querySelector('[data-atlas-sym-port-in="api/orders.py#submit"]').click();
  assert.ok(root.querySelector('[data-atlas-traceback="1"]'));
  assert.match(root.textContent, /前端靠订单接口直发审批/);
  assert.equal(root.querySelector('[data-atlas-tb1d="ui/btn.ts#onClick"]'), null); // Collapsed at 4D by default
  root.querySelector('[data-atlas-tb4d="ui"]').click();
  assert.ok(root.querySelector('[data-atlas-tb2d="ui/btn.ts"]'));
  root.querySelector('[data-atlas-tb2d="ui/btn.ts"]').click();
  const callerLeaf = root.querySelector('[data-atlas-tb1d="ui/btn.ts#onClick"]');
  assert.ok(callerLeaf);

  // Jump straight to caller 1D (ui/btn.ts#onClick) and trace OUTGOING across full 4D -> 3D -> 2D -> 1D hierarchy!
  viewer.focusFile("ui/btn.ts");
  await new Promise(r => setTimeout(r, 10));
  root.querySelector('[data-atlas-sym-port-out="ui/btn.ts#onClick"]').click();
  root.querySelector('[data-atlas-tb4d="api"]').click();
  assert.ok(root.querySelector('[data-atlas-tb3d="api::orders"]'));
  root.querySelector('[data-atlas-tb3d="api::orders"]').click();
  assert.ok(root.querySelector('[data-atlas-tb2d="api/orders.py"]'));
  root.querySelector('[data-atlas-tb2d="api/orders.py"]').click();
  assert.ok(root.querySelector('[data-atlas-tb1d="api/orders.py#submit"]'));

  // 2. Refresh preserves user's current view; switching back to 改动流程 renders the 架构变更 Review Skeleton,
  //    then switching to 架构总览 tests L->R 4D -> 3D Nested Container (+ Outward Wall Port + Visible Hub Bus) -> 2D!
  viewer.setGraph(samplePayload({ scale: "architectural", kind: "architecture" }));
  root.querySelector('[data-atlas-mode="flow"]').click();
  assert.ok(root.querySelector('[data-atlas-review-skeleton="1"]'));
  root.querySelector('[data-atlas-mode="arch"]').click();
  // Return to 4D via first breadcrumb button
  root.querySelector('[data-atlas-breadcrumbs="1"]').querySelector(".av-crumb").click();
  assert.ok(root.querySelector('[data-atlas-board="1"]'));
  assert.ok(root.querySelector('[data-atlas-module="api"]'));
  assert.match(root.textContent, /订单提交/);
  // Dimension-level AI annotate button stays available across 4D -> 3D -> 2D -> 1D (even when 4D is annotated).
  assert.ok(root.querySelector('[data-atlas-ai-prompt-btn="4d"]'));
  // Single-item Inspector annotate opens modal in non-dispatch host, and dispatches directly when canDispatchAgent is true.
  root.querySelector('[data-atlas-module="api"]').click();
  assert.ok(root.querySelector('[data-atlas-annotate-one="module"]'));
  root.querySelector('[data-atlas-annotate-one="module"]').click();
  await new Promise(r => setTimeout(r, 10));
  assert.ok(root.querySelector('[data-atlas-annotate-modal="1"]').classList.contains("is-open"));
  assert.ok(root.querySelector('[data-atlas-ai-prompt-copy="1"]'));
  root.querySelector('[data-atlas-annotate-modal="1"]').click(); // backdrop closes modal

  // Enable direct Agent dispatch capability and test 4D/3D/2D/1D dimension & single-node buttons!
  viewer.setHostCapabilities({ canDispatchAgent: true });
  root.querySelector('[data-atlas-drill-mod="api"]').click();
  // 3D Nested Container Board has visible container frame, exterior 4D portal, wall port terminal, and visible Foundation Bus!
  assert.ok(root.querySelector('[data-atlas-container-frame="3d"]'));
  assert.ok(root.querySelector('[data-atlas-ai-prompt-btn="3d"]'));
  assert.ok(root.querySelector('[data-atlas-submodule="api::orders"]'));
  assert.ok(root.querySelector('[data-atlas-hub-bus="1"]'));
  assert.ok(root.querySelector('[data-atlas-ext-portal="in:ui"]'));
  assert.ok(root.querySelector('[data-atlas-wall-port="in:ui"]'));
  root.querySelector('[data-atlas-submodule="api::orders"]').click();
  root.querySelector('[data-atlas-annotate-one="submodule"]').click();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(dispatched.length, 1);
  assert.equal(dispatched[0].opts.target, "new");
  assert.match(dispatched[0].prompt, /api::orders/);

  root.querySelector('[data-atlas-drill-sub="api::orders"]').click();
  assert.ok(root.querySelector('[data-atlas-container-frame="2d"]'));
  assert.ok(root.querySelector('[data-atlas-ai-prompt-btn="2d"]'));
  assert.ok(root.querySelector('[data-atlas-file="api/orders.py"]'));
  assert.ok(root.querySelector('[data-atlas-ext-portal="in:mod:ui"]'));
  root.querySelector('[data-atlas-file="api/orders.py"]').click();
  root.querySelector('[data-atlas-annotate-one="file"]').click();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(dispatched.length, 2);
  assert.match(dispatched[1].prompt, /api\/orders\.py/);

  viewer.focusFile("api/orders.py");
  await new Promise(r => setTimeout(r, 10));
  assert.ok(root.querySelector('[data-atlas-ai-prompt-btn="1d"]'));
  root.querySelector('[data-atlas-symbol="api/orders.py#submit"]').click();
  root.querySelector('[data-atlas-annotate-one="symbol"]').click();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(dispatched.length, 3);
  assert.match(dispatched[2].prompt, /api\/orders\.py#submit/);

  // 3. Global timeline scope switcher dispatches onSelectScope & onPinBaseline, and top progress bar activates over loaded graph.
  root.querySelector('[data-atlas-scope-btn="1"]').click();
  assert.ok(root.querySelector('[data-atlas-pin-baseline="1"]'));
  root.querySelector('[data-atlas-pin-baseline="1"]').click();
  assert.equal(baselinePinned, 1);

  root.querySelector('[data-atlas-scope-btn="1"]').click();
  root.querySelector('[data-atlas-scope-option="master"]').click();
  assert.equal(requestedScope, "master");

  viewer.setProgress({ step: 3, totalSteps: 5, percent: 65, label: "解析符号…" });
  assert.ok(root.querySelector('[data-atlas-top-progress="1"]').classList.contains("is-active"));
  viewer.setProgress(null);
  assert.equal(root.querySelector('[data-atlas-top-progress="1"]').classList.contains("is-active"), false);
  viewer.destroy();
});

test("native Atlas requests precise annotation targets and keeps the inspected node on refresh", async () => {
  const { doc } = createDom();
  const root = doc.createElement("div");
  const targets = [];
  const scopes = [];
  const payload = samplePayload({ withTurn: false });
  payload.timeline.retainedScopes = [
    { id: "task", label: "本任务累计" },
    { id: "run:verified", label: "运行 verified", runId: "verified" },
  ];
  const viewer = mountAtlasViewer({
    root,
    locale: "en",
    onSelectScope: scope => { scopes.push(scope); },
    onAnnotate: async target => {
      targets.push(target);
      return target.scope === "all" ? { ok: false, error: "No model configured" } : { ok: true };
    },
  });
  try {
    viewer.setGraph(payload);
    assert.equal(root.querySelector('[data-atlas-mode="arch"]').textContent, "Architecture");
    assert.equal(root.querySelector('[data-atlas-refresh="1"]').textContent, "Refresh");
    root.querySelector('[data-atlas-mode="arch"]').click();
    const annotateLayer = root.querySelector('[data-atlas-ai-prompt-btn="4d"]');
    assert.equal(annotateLayer.textContent, "Annotate Functional (4D)");
    annotateLayer.click();
    root.querySelector('[data-atlas-annotate-all="1"]').click();
    root.querySelector('[data-atlas-module="api"]').click();
    assert.match(root.querySelector('[data-atlas-inspector="1"]').textContent, /负责订单校验与审批流转/);
    const annotateModule = root.querySelector('[data-atlas-annotate-one="module"]');
    assert.equal(annotateModule.textContent, "Annotate this module");
    annotateModule.click();
    await Promise.resolve();
    assert.deepEqual(targets, [
      { scope: "layer", layer: "4d" },
      { scope: "all" },
      { scope: "node", layer: "4d", targetId: "api" },
    ]);
    assert.match(root.querySelector(".av-status-msg").textContent, /No model configured/);
    assert.equal(root.querySelector(".av-annotate-modal"), null);

    const refreshed = structuredClone(payload);
    refreshed.revision = "rev-2";
    refreshed.overview.modules.find(module => module.id === "api").summary = "刚写回的接口职责";
    viewer.setGraph(refreshed);
    assert.match(root.querySelector('[data-atlas-inspector="1"]').textContent, /刚写回的接口职责/);

    root.querySelector('[data-atlas-scope-btn="1"]').click();
    assert.match(root.querySelector('[data-atlas-scope-popover="1"]').textContent, /Retained runs/);
    assert.equal(root.querySelector('[data-atlas-scope-option="task"]').textContent, "Task so far");
    root.querySelector('[data-atlas-scope-option="run:verified"]').click();
    assert.deepEqual(scopes, ["run:verified"]);
    viewer.setGraph({ ...refreshed, activeScope: "run:verified" });
    assert.match(root.querySelector('[data-atlas-scope-btn="1"]').textContent, /Run verified/);
  } finally {
    viewer.destroy();
  }
});

test("mcp-app bridge handshakes v0.3, reads overview+timeline pages, and switches scopes via atlas_select_scope", async () => {
  const { doc } = createDom();
  const sibling = "repo:" + "a".repeat(64) + ":turn-001";
  const root = doc.createElement("div");
  const listeners = [];
  const posted = [];
  const fakeParent = {
    postMessage(msg) {
      posted.push(msg);
      if (msg.method === "ui/initialize") {
        queueMicrotask(() => dispatch({
          jsonrpc: "2.0",
          id: msg.id,
          result: { protocolVersion: "2026-01-26", hostContext: {}, hostCapabilities: { message: {} } },
        }));
      } else if (msg.method === "ui/message") {
        queueMicrotask(() => dispatch({
          jsonrpc: "2.0",
          id: msg.id,
          result: { isError: false, _meta: { "com.google.antigravity/message": { conversationId: "bg-1" } } },
        }));
      } else if (msg.method === "tools/call") {
        const { name, arguments: args } = msg.params;
        let sc = {};
        if (name === "atlas_read_graph") {
          sc = { runId: args.runId, revision: "r1", activeScope: "working", projectName: "demo", hasGit: true, canCompareMaster: true };
          if (args.runId === "sealed-B") {
            sc.activeScope = sibling;
            sc.comparison = { kind: "repositoryTurn", originalRunId: "run-1", scopeId: sibling };
          }
        } else if (name === "atlas_read_graph_page") {
          const sample = samplePayload({ scale: "local" });
          sample.timeline.repositoryTurns = [{ ...sample.timeline.batches[0].turns[0], scopeId: sibling, checkout: "B", label: "dev" }];
          const payload = args.section === "overview" ? sample.overview : sample.timeline;
          sc = { runId: args.runId, revision: args.revision, section: args.section, offset: 0, nextOffset: null, chunk: JSON.stringify(payload) };
        } else if (name === "atlas_select_scope") {
          sc = { runId: args.scope === sibling ? "sealed-B" : args.runId, revision: "r2", activeScope: args.scope };
        } else if (name === "atlas_pin_baseline") {
          sc = { runId: args.runId, revision: "r3", activeScope: "baseline", baselineId: "base-1", title: "新起点", fileCount: 2 };
        } else if (name === "atlas_refresh_graph") {
          sc = { state: "pending", jobId: "job-1", runId: args.runId, progress: { step: 2, totalSteps: 5, percent: 35, label: "扫描源码…" } };
        } else if (name === "atlas_poll_job") {
          sc = { state: "done", jobId: args.jobId, runId: "run-1", progress: { step: 5, totalSteps: 5, percent: 100, label: "完成" }, result: { runId: "run-1", revision: "r4" } };
        }
        queueMicrotask(() => dispatch({ jsonrpc: "2.0", id: msg.id, result: { isError: false, structuredContent: sc } }));
      }
    },
  };
  const dispatch = data => { for (const fn of [...listeners]) fn({ source: fakeParent, data }); };

  globalThis.window = {
    parent: fakeParent,
    addEventListener: (t, fn) => { if (t === "message") listeners.push(fn); },
    removeEventListener: (t, fn) => {
      const i = listeners.indexOf(fn);
      if (i >= 0) listeners.splice(i, 1);
    },
  };
  globalThis.document = doc;
  globalThis.Option = function(text, value) { const o = doc.createElement("option"); o.textContent = text; o.value = value; return o; };

  mountAtlasMcpApp(root, { mountViewer: mountAtlasViewer });
  await new Promise(r => setTimeout(r, 20));
  dispatch({ jsonrpc: "2.0", method: "ui/notifications/tool-result", params: { isError: false, structuredContent: { runId: "run-1" } } });
  await new Promise(r => setTimeout(r, 40));

  const pageCalls = posted.filter(m => m.method === "tools/call" && m.params.name === "atlas_read_graph_page").map(m => m.params.arguments.section);
  assert.deepEqual(pageCalls.slice(0, 2), ["overview", "timeline"]);
  assert.ok(pageCalls.includes("diff"));

  // A saved turn must refresh against the original checkout, never the temporary read-only run.
  root.querySelector("[data-atlas-repo-timeline]").click();
  root.querySelector("[data-atlas-repo-turn]").click();
  await new Promise(r => setTimeout(r, 30));
  root.querySelector("[data-atlas-refresh]").click();
  await new Promise(r => setTimeout(r, 30));
  root.querySelector("[data-atlas-repo-return]").click();
  await new Promise(r => setTimeout(r, 30));
  const switches = posted.filter(m => m.params?.name === "atlas_select_scope").map(m => m.params.arguments);
  assert.deepEqual(switches, [sibling, sibling, "working"].map(scope => ({ runId: "run-1", scope })));
  assert.ok(!posted.some(m => m.params?.name === "atlas_refresh_graph"));

  root.querySelector('[data-atlas-scope-btn="1"]').click();
  root.querySelector('[data-atlas-scope-option="master"]').click();
  await new Promise(r => setTimeout(r, 30));
  assert.ok(posted.some(m => m.method === "tools/call" && m.params.name === "atlas_select_scope" && m.params.arguments.scope === "master"));

  // Switch to architecture view and dispatch a background Agent annotation via ui/message!
  root.querySelector('[data-atlas-mode="arch"]').click();
  root.querySelector('[data-atlas-ai-prompt-btn="4d"]').click();
  assert.ok(root.querySelector('[data-atlas-dispatch-bg="1"]'));
  root.querySelector('[data-atlas-dispatch-bg="1"]').click();
  await new Promise(r => setTimeout(r, 30));
  const msgCall = posted.find(m => m.method === "ui/message");
  assert.ok(msgCall);
  assert.equal(msgCall.params.role, "user");
  assert.ok(Array.isArray(msgCall.params.content));
  assert.equal(msgCall.params.content[0].type, "text");
  assert.match(msgCall.params.content[0].text, /atlas_annotate/);
  assert.match(msgCall.params.content[0].text, /runId: "run-1"/);
  assert.equal(msgCall.params._meta?.["com.google.antigravity/message"]?.target, "new");

  // Pin baseline from scope picker calls atlas_pin_baseline!
  root.querySelector('[data-atlas-scope-btn="1"]').click();
  root.querySelector('[data-atlas-pin-baseline="1"]').click();
  await new Promise(r => setTimeout(r, 40));
  assert.ok(posted.some(m => m.method === "tools/call" && m.params.name === "atlas_pin_baseline" && m.params.arguments.runId === "run-1"));

  // Refresh calls atlas_refresh_graph(asyncMode: true) -> atlas_poll_job!
  root.querySelector('[data-atlas-refresh="1"]').click();
  await new Promise(r => setTimeout(r, 240));
  assert.ok(posted.some(m => m.method === "tools/call" && m.params.name === "atlas_refresh_graph" && m.params.arguments.asyncMode === true));
  assert.ok(posted.some(m => m.method === "tools/call" && m.params.name === "atlas_poll_job" && m.params.arguments.jobId === "job-1"));
});

test("unified 4-layer naming, calm anti-spiderweb 2D/1D relation interactions, and Codex host dispatch fallback", async () => {
  const { doc } = createDom();
  const root = doc.createElement("div");
  const dispatched = [];

  const payload = samplePayload({ scale: "local", withTurn: false });
  // Add a second & third file inside api::orders to exercise calm 2D labeled vs unlabeled edges + 2D prompt relations!
  payload.overview.files.push(
    { path: "api/validator.py", moduleId: "api", submoduleId: "api::orders", dir: "api", summary: "字段校验", annotationSource: "ai", stale: false, facts: ["verify"], change: "unchanged", inCount: 1, outCount: 1 },
    { path: "api/audit.py", moduleId: "api", submoduleId: "api::orders", dir: "api", summary: "", annotationSource: "facts", stale: false, facts: ["record"], change: "unchanged", inCount: 1, outCount: 0 },
  );
  payload.overview.fileEdges.push(
    { from: "api/orders.py", to: "api/validator.py", label: "订单提交前靠校验器检查参数合法性", labelStale: false, calls: 2, imports: 1, added: 0, toNames: ["verify"], fromSymbols: ["api/orders.py#submit"], samples: ["submit -> verify"] },
    { from: "api/validator.py", to: "api/audit.py", label: "", labelStale: false, calls: 1, imports: 1, added: 0, toNames: ["record"], fromSymbols: ["api/validator.py#verify"], samples: ["verify -> record"] },
  );
  // Annotate both an intra-file 1D edge and an external 1D edge!
  payload.symbols.internalEdges[0].label = "提交前靠 validate 校验关键字段";
  payload.symbols.externalEdges[0].label = "按钮点击靠 submit 触发直发审批";

  const viewer = mountAtlasViewer({
    root,
    onDispatchAgent: async (prompt, opts) => {
      dispatched.push({ prompt, opts });
      return { ok: true };
    },
  });
  viewer.setHostCapabilities({ canDispatchAgent: true, canDispatchBackground: true });
  viewer.setGraph(payload);

  // Switch to architecture view -> unified Chinese 4-layer naming + one-click full-repo annotate button!
  root.querySelector('[data-atlas-mode="arch"]').click();
  assert.match(root.querySelector('[data-atlas-breadcrumbs="1"]').textContent, /功能层/);
  assert.match(root.querySelector('[data-atlas-ai-prompt-btn="4d"]').textContent, /功能层/);
  assert.doesNotMatch(root.textContent, /进入 2D/);
  const fullBtn = root.querySelector('[data-atlas-annotate-all="1"]');
  assert.ok(fullBtn);
  fullBtn.click();
  const fullPrompt = root.querySelector("textarea").value;
  assert.match(fullPrompt, /atlas-annotate-all/);
  assert.match(fullPrompt, /atlas_annotation_plan/);
  assert.match(fullPrompt, /"includeTests": true/);
  assert.match(fullPrompt, /"symbolScope": "core"/);
  root.querySelector('[data-atlas-annotate-modal="1"]').click();

  // Drill into 结构层 -> 代码层
  root.querySelector('[data-atlas-drill-mod="api"]').click();
  assert.match(root.querySelector('[data-atlas-breadcrumbs="1"]').textContent, /结构层/);
  assert.match(root.querySelector('[data-atlas-ai-prompt-btn="3d"]').textContent, /结构层/);

  root.querySelector('[data-atlas-drill-sub="api::orders"]').click();
  assert.match(root.querySelector('[data-atlas-breadcrumbs="1"]').textContent, /代码层/);
  assert.match(root.querySelector('[data-atlas-ai-prompt-btn="2d"]').textContent, /代码层/);

  // Calm anti-spiderweb 2D check: ONLY the labeled internal edge gets a compact short pill (<=12 chars), NOT the unlabeled edge!
  const pills2d = root.querySelectorAll(".av-edge-pill").map(el => el.textContent);
  assert.ok(pills2d.some(t => t.startsWith("订单提交前靠校验") && t.endsWith("…") && t.length <= 12));
  assert.ok(!pills2d.some(t => t.includes("audit")));

  // 2D dimension annotate modal includes the unannotated intra-container file relation!
  root.querySelector('[data-atlas-ai-prompt-btn="2d"]').click();
  const prompt2d = root.querySelector("textarea").value;
  assert.match(prompt2d, /api\/validator\.py->api\/audit\.py/);
  root.querySelector('[data-atlas-annotate-modal="1"]').click();

  // Drill into 函数层 (api/orders.py):
  viewer.focusFile("api/orders.py");
  await new Promise(r => setTimeout(r, 10));
  assert.match(root.querySelector('[data-atlas-breadcrumbs="1"]').textContent, /函数层/);
  assert.match(root.querySelector('[data-atlas-ai-prompt-btn="1d"]').textContent, /函数层/);

  // Calm anti-spiderweb 1D check: annotated internal edge shows crisp "L3 ✦" pill (NEVER long prose on canvas!).
  const internalPill = root.querySelectorAll(".av-edge-pill").find(el => el.textContent === "L3 ✦");
  assert.ok(internalPill);
  internalPill.click();
  assert.match(root.textContent, /函数层关系/);
  assert.match(root.textContent, /提交前靠 validate 校验关键字段/);
  root.querySelector('[data-atlas-annotate-one="edge"]').click();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(dispatched.length, 1);
  assert.match(dispatched[0].prompt, /api\/orders\.py#submit->api\/orders\.py#validate/);

  // External 1D call stays inside Traceback ladder with semantic label + "⚡ 补语义" button!
  root.querySelector('[data-atlas-sym-port-in="api/orders.py#submit"]').click();
  root.querySelector('[data-atlas-tb4d="ui"]').click();
  root.querySelector('[data-atlas-tb2d="ui/btn.ts"]').click();
  assert.match(root.textContent, /语义：按钮点击靠 submit 触发直发审批/);
  const tbAnnotateBtn = root.querySelector('[data-atlas-tb-annotate-edge="ui/btn.ts#onClick->api/orders.py#submit"]');
  assert.ok(tbAnnotateBtn);
  tbAnnotateBtn.click();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(dispatched.length, 2);
  assert.match(dispatched[1].prompt, /ui\/btn\.ts#onClick->api\/orders\.py#submit/);
  viewer.destroy();

  // Codex host bridge: detects hostInfo.name === "Codex", hides background button, and omits Antigravity _meta!
  const codexRoot = doc.createElement("div");
  const listeners = [];
  const posted = [];
  const fakeCodexParent = {
    postMessage(msg) {
      posted.push(msg);
      if (msg.method === "ui/initialize") {
        queueMicrotask(() => dispatchCodex({
          jsonrpc: "2.0",
          id: msg.id,
          result: {
            protocolVersion: "2026-01-26",
            hostInfo: { name: "Codex", version: "26.12" },
            hostContext: {},
            hostCapabilities: { message: {} },
          },
        }));
      } else if (msg.method === "ui/message") {
        queueMicrotask(() => dispatchCodex({ jsonrpc: "2.0", id: msg.id, result: { isError: false } }));
      } else if (msg.method === "tools/call") {
        const { name, arguments: args } = msg.params;
        const sc = name === "atlas_read_graph"
          ? { runId: args.runId, revision: "rc1", activeScope: "working", projectName: "demo", hasGit: true }
          : { runId: args.runId, revision: args.revision, section: args.section, offset: 0, nextOffset: null, chunk: JSON.stringify(args.section === "overview" ? payload.overview : payload.timeline) };
        queueMicrotask(() => dispatchCodex({ jsonrpc: "2.0", id: msg.id, result: { isError: false, structuredContent: sc } }));
      }
    },
  };
  const dispatchCodex = data => { for (const fn of [...listeners]) fn({ source: fakeCodexParent, data }); };
  globalThis.window = {
    parent: fakeCodexParent,
    addEventListener: (t, fn) => { if (t === "message") listeners.push(fn); },
    removeEventListener: (t, fn) => { const i = listeners.indexOf(fn); if (i >= 0) listeners.splice(i, 1); },
  };
  globalThis.document = doc;
  globalThis.Option = function(text, value) { const o = doc.createElement("option"); o.textContent = text; o.value = value; return o; };

  mountAtlasMcpApp(codexRoot, { mountViewer: mountAtlasViewer });
  await new Promise(r => setTimeout(r, 20));
  dispatchCodex({ jsonrpc: "2.0", method: "ui/notifications/tool-result", params: { isError: false, structuredContent: { runId: "run-codex" } } });
  await new Promise(r => setTimeout(r, 40));

  codexRoot.querySelector('[data-atlas-mode="arch"]').click();
  codexRoot.querySelector('[data-atlas-ai-prompt-btn="4d"]').click();
  assert.equal(codexRoot.querySelector('[data-atlas-dispatch-bg="1"]'), null);
  assert.ok(codexRoot.querySelector('[data-atlas-dispatch-cur="1"]'));
  codexRoot.querySelector('[data-atlas-dispatch-cur="1"]').click();
  await new Promise(r => setTimeout(r, 30));

  const codexMsg = posted.find(m => m.method === "ui/message");
  assert.ok(codexMsg);
  assert.equal(codexMsg.params._meta, undefined);
  assert.ok(Array.isArray(codexMsg.params.content));
  assert.match(codexMsg.params.content[0].text, /atlas_annotate/);
});

function fillSuggestionPage(graph) {
  const { files, modules, submodules } = graph.overview;
  while (modules.length + submodules.length + files.length < 40) {
    files.push({ ...files[0], path: `ui/component-${files.length}.ts` });
  }
}

test("small graphs keep function suggestions, original docs and annotations in local search", async () => {
  const root = createDom().doc.createElement("div");
  const { symbols, ...overview } = samplePayload({ withTurn: false });
  symbols.nodes[1].summary = "签批入口白话";
  let loads = 0;
  const viewer = mountAtlasViewer({ root, loadSymbols: async () => { loads++; return symbols; } });
  const names = () => root.querySelectorAll(".av-search-name").map(row => row.textContent);
  try {
    viewer.setGraph(overview);
    const input = root.querySelector("[data-atlas-search]");
    input.focus();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(names().slice(-3), ["onClick", "submit", "validate"]);
    for (const word of ["直发订单审批", "签批入口白话"]) {
      input.value = word;
      input.dispatchEvent({ type: "input" });
      assert.ok(names().includes("submit"), word);
      assert.ok(root.querySelector(".av-search-list").textContent.includes(word));
    }
    symbols.nodes[0].summary = "审核";
    symbols.nodes.push(...Array.from({length: 40}, (_, index) => ({
      path: "api/orders.py", name: "审核" + index, id: "api/orders.py#审核" + index, startLine: 10 + index,
    })));
    input.value = "审核";
    input.dispatchEvent({ type: "input" });
    assert.deepEqual(names(), Array.from({length: 40}, (_, index) => "审核" + index));
    assert.equal(loads, 1);
  } finally {
    viewer.destroy();
  }
});

test("shared suggestions fill empty slots without replacing the overview, and label same-named submodules", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const root = createDom().doc.createElement("div");
  const { symbols, ...overview } = samplePayload({ withTurn: false });
  const calls = [];
  let downloads = 0;
  const viewer = mountAtlasViewer({
    root,
    loadSymbols: async () => { downloads++; return symbols; },
    searchGraph: async (query, filter) => {
      calls.push([query, filter]);
      if (!query) return { results: [
        { kind: "module", id: "ui", name: "前端交互" },
        { kind: "symbol", id: "api/orders.py#submit", name: "submit", path: "api/orders.py" },
      ] };
      return { results: ["ui", "api"].map(moduleId => ({
        kind: "submodule", id: moduleId + "::plugin", name: "plugin", moduleId,
      })) };
    },
  });
  const names = () => root.querySelectorAll(".av-search-name").map(row => row.textContent);
  try {
    viewer.setGraph(overview);
    const input = root.querySelector("[data-atlas-search]");
    input.focus();
    const initial = names();
    assert.ok(initial.includes("orders.py"));
    t.mock.timers.tick(100);
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(names(), [...initial, "submit"]);
    input.value = "plugin";
    input.dispatchEvent({ type: "input" });
    t.mock.timers.tick(100);
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(names(), ["ui / plugin", "api / plugin"]);
    assert.deepEqual(calls, [["", "all"], ["plugin", "all"]]);
    assert.equal(downloads, 0);
  } finally {
    viewer.destroy();
  }
});

test("a failed symbols request settles once and search recovers on a fresh graph", async () => {
  const root = createDom().doc.createElement("div");
  const { symbols, ...overview } = samplePayload({ withTurn: false });
  fillSuggestionPage(overview);
  let calls = 0;
  const viewer = mountAtlasViewer({
    root,
    loadSymbols: async () => {
      if (++calls === 1) throw Error("409: shared graph changed");
      return symbols;
    },
  });
  const input = root.querySelector("[data-atlas-search]");
  try {
    viewer.setGraph(overview);
    input.focus();
    assert.equal(calls, 0);
    input.value = "submit";
    input.dispatchEvent({ type: "input" });
    // Keep this check bounded even if a broken renderer loops in microtasks.
    for (let i = 0; i < 8; ++i) await Promise.resolve();
    const chip = root.querySelector(".av-search-chips").firstChild;
    for (let i = 0; i < 8; ++i) await Promise.resolve();
    assert.equal(chip === root.querySelector(".av-search-chips").firstChild, true);
    assert.equal(calls, 1);
    assert.match(root.querySelector(".av-search-list").textContent, /刷新图谱/);
    viewer.setGraph({ ...overview, revision: "rev-2" });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(calls, 2);
    assert.match(root.querySelector(".av-search-list").textContent, /submit/);
  } finally {
    input.dispatchEvent({ type: "keydown", key: "Escape" });
    viewer.destroy();
  }
});

test("a full suggestion page skips empty searches, deduplicates pending queries and ignores stale results", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const root = createDom().doc.createElement("div");
  const { symbols, ...overview } = samplePayload({ withTurn: false });
  fillSuggestionPage(overview);
  const pending = [];
  let full = 0;
  const viewer = mountAtlasViewer({
    root,
    loadSymbols: async () => { full++; return symbols; },
    searchGraph: (query, filter, signal) => new Promise(resolve => pending.push({ query, filter, signal, resolve })),
  });
  const input = root.querySelector("[data-atlas-search]");
  const type = value => {
    input.value = value;
    input.dispatchEvent({ type: "input" });
    t.mock.timers.tick(100);
  };
  try {
    viewer.setGraph(overview);
    input.focus();
    t.mock.timers.tick(100);
    type("  ");
    assert.equal(pending.length, 0);
    assert.equal(root.querySelectorAll("[data-atlas-search-result]").length, 40);
    type("submit");
    type("submit");
    assert.equal(pending.length, 1);
    viewer.setGraph({ ...overview, revision: "rev-2" });
    t.mock.timers.tick(100);
    assert.equal(pending[0].signal.aborted, true);
    assert.equal(pending.length, 2);
    const answer = name => ({ results: [{ kind: "symbol", id: "api/orders.py#submit", name, path: "api/orders.py" }] });
    pending[1].resolve(answer("submitNew"));
    await Promise.resolve();
    pending[0].resolve(answer("submitOld"));
    await new Promise(resolve => setImmediate(resolve));
    const list = root.querySelector(".av-search-list");
    assert.match(list.textContent, /submitNew/);
    assert.doesNotMatch(list.textContent, /submitOld/);
    assert.equal(full, 0);
  } finally {
    viewer.destroy();
  }
});

test("failed shared search waits for refresh and preserves single-file drill-down", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const root = createDom().doc.createElement("div");
  const { symbols, ...overview } = samplePayload({ withTurn: false });
  let searches = 0;
  const files = [];
  const viewer = mountAtlasViewer({
    root,
    searchGraph: async () => {
      if (++searches === 1) throw Error("409: shared graph changed");
      return { results: [{ kind: "symbol", id: "api/orders.py#submit", name: "submit", path: "api/orders.py" }] };
    },
    loadFileSymbols: async path => {
      files.push(path);
      return { nodes: symbols.nodes.filter(n => n.path === path) };
    },
  });
  try {
    viewer.setGraph(overview);
    const input = root.querySelector("[data-atlas-search]");
    input.value = "submit";
    input.dispatchEvent({ type: "input" });
    t.mock.timers.tick(100);
    await new Promise(resolve => setImmediate(resolve));
    assert.match(root.querySelector(".av-search-list").textContent, /刷新图谱/);
    input.focus();
    t.mock.timers.tick(100);
    assert.equal(searches, 1);
    viewer.setGraph({ ...overview, revision: "rev-2" });
    t.mock.timers.tick(100);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(searches, 2);
    root.querySelector("[data-atlas-search-result]").click();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(files, ["api/orders.py"]);
    assert.ok(root.querySelector('[data-atlas-symbol="api/orders.py#submit"]'));
  } finally {
    viewer.destroy();
  }
});

test("an unavailable file slice waits for a refreshed graph instead of retrying on every render", async () => {
  const { doc } = createDom();
  const root = doc.createElement("div");
  const payload = samplePayload({ scale: "local", withTurn: false });
  payload.symbols = null;
  const path = payload.overview.files[0].path;
  let calls = 0;
  const viewer = mountAtlasViewer({
    root,
    loadFileSymbols: async () => {
      calls += 1;
      if (calls === 1) throw Error("The selected graph is still loading");
      return { nodes: [], internalEdges: [], externalEdges: [] };
    },
  });
  try {
    viewer.setGraph(payload);
    viewer.focusFile(path);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(calls, 1);
    assert.match(root.textContent, /暂时无法读取此文件的函数层/);
    viewer.focusFile(path);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(calls, 1);
    viewer.setGraph({ ...payload });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(calls, 2);
    assert.doesNotMatch(root.textContent, /暂时无法读取此文件的函数层/);
  } finally {
    viewer.destroy();
  }
});

test("Batch 2 dense-repo controls: 1D class folding, 18-symbol core shelf, wire budgets, on-demand fileSymbols, and server search", async () => {
  const { doc } = createDom();
  const root = doc.createElement("div");

  // Build a busy file with 1 class (3 methods) + 25 standalone functions + 15 internal edges!
  const nodes = [
    { id: "big.py#Engine", path: "big.py", moduleId: "core", name: "Engine", qualifiedName: "Engine", kind: "class", startLine: 1, endLine: 40, exported: true, change: "unchanged", inCount: 1, outCount: 1, orphan: false },
    { id: "big.py#Engine.start", path: "big.py", moduleId: "core", name: "start", qualifiedName: "Engine.start", kind: "method", startLine: 5, endLine: 12, exported: false, change: "unchanged", inCount: 2, outCount: 0, orphan: false },
    { id: "big.py#Engine.stop", path: "big.py", moduleId: "core", name: "stop", qualifiedName: "Engine.stop", kind: "method", startLine: 14, endLine: 20, exported: false, change: "unchanged", inCount: 1, outCount: 0, orphan: false },
    { id: "big.py#Engine.tick", path: "big.py", moduleId: "core", name: "tick", qualifiedName: "Engine.tick", kind: "method", startLine: 22, endLine: 30, exported: false, change: "unchanged", inCount: 0, outCount: 1, orphan: false },
  ];
  for (let i = 0; i < 25; i++) {
    nodes.push({
      id: `big.py#fn_${i}`, path: "big.py", moduleId: "core", name: `fn_${i}`, qualifiedName: `fn_${i}`,
      kind: "function", startLine: 50 + i * 5, endLine: 54 + i * 5, exported: i < 12, change: "unchanged",
      inCount: 0, outCount: 0, orphan: false,
    });
  }
  const internalEdges = [];
  for (let i = 0; i < 14; i++) {
    internalEdges.push({ path: "big.py", source: `big.py#fn_${i}`, target: `big.py#fn_${i + 1}`, kind: "call", line: 52 + i * 5, change: "unchanged" });
  }
  const externalEdges = [
    { source: "caller.py#main", target: "big.py#Engine.start", sourcePath: "caller.py", targetPath: "big.py", sourceName: "main", targetName: "start", kind: "call", line: 3, change: "unchanged" },
  ];

  const fileSymbolCalls = [];
  const searchCalls = [];
  const viewer = mountAtlasViewer({
    root,
    loadFileSymbols: async path => {
      fileSymbolCalls.push(path);
      return { path, nodes, internalEdges, externalEdges, peerNodes: [{ id: "caller.py#main", path: "caller.py", name: "main", qualifiedName: "main", kind: "function", startLine: 1, endLine: 4 }] };
    },
    searchGraph: async (query, filter) => {
      searchCalls.push({ query, filter });
      return { results: [{ kind: "symbol", tag: "函数", id: "big.py#fn_24", path: "big.py", name: "fn_24", sub: "big.py:170" }], totalMatched: 1 };
    },
  });

  const payload = samplePayload({ scale: "local", withTurn: false });
  payload.symbols = null; // Force on-demand loadFileSymbols & server search!
  payload.overview.files.push(
    { path: "big.py", moduleId: "api", submoduleId: "api::orders", dir: "api", summary: "大文件测试", annotationSource: "ai", stale: false, facts: ["Engine"], change: "unchanged", inCount: 1, outCount: 0 },
    { path: "caller.py", moduleId: "ui", submoduleId: null, dir: "ui", summary: "调用方", annotationSource: "ai", stale: false, facts: ["main"], change: "unchanged", inCount: 0, outCount: 1 },
  );
  viewer.setGraph(payload);
  viewer.focusFile("big.py");
  await new Promise(r => setTimeout(r, 25));

  // 1. On-demand fileSymbols fetched ONLY big.py!
  assert.deepEqual(fileSymbolCalls, ["big.py"]);
  // 2. Class Engine is auto-folded (3 methods collapsed into Engine card + external caller rolled up onto Engine!)
  assert.ok(root.querySelector('[data-atlas-symbol="big.py#Engine"]'));
  assert.equal(root.querySelector('[data-atlas-symbol="big.py#Engine.start"]'), null);
  assert.ok(root.querySelector('[data-atlas-toggle-class="big.py#Engine"]'));
  assert.ok(root.querySelector('[data-atlas-sym-port-in="big.py#Engine"]'));
  // 3. Core-first 18-symbol shelf hides tail symbols and offers expand button!
  assert.ok(root.querySelector('[data-atlas-sym-shelf="1"]'));
  assert.ok(root.querySelector('[data-atlas-sym-expand="more"]'));
  assert.equal(root.querySelectorAll('[data-atlas-symbol]').length, 18);
  // 4. Wire budget keeps ambient edges capped at 10 (excess wires carry is-ambient-hidden)!
  const hiddenWires = root.querySelectorAll(".av-edge-path").filter(p => p.classList.contains("is-ambient-hidden"));
  assert.ok(hiddenWires.length >= 1);

  // Expanding class Engine reveals its methods on canvas!
  root.querySelector('[data-atlas-toggle-class="big.py#Engine"]').click();
  assert.ok(root.querySelector('[data-atlas-symbol="big.py#Engine.start"]'));

  // Expanding the 1D shelf reveals the remaining symbols and shows "仅看核心" collapse button!
  root.querySelector('[data-atlas-sym-expand="more"]').click();
  assert.ok(root.querySelector('[data-atlas-sym-collapse="1"]'));
  assert.ok(root.querySelectorAll('[data-atlas-symbol]').length > 18);

  // 5. Server-side search uses searchGraph instead of downloading full symbols!
  const input = root.querySelector("input");
  input.value = "fn_24";
  input.dispatchEvent({ type: "input" });
  await new Promise(r => setTimeout(r, 90));
  assert.ok(searchCalls.some(c => c.query === "fn_24"));
  assert.match(root.textContent, /fn_24/);
  viewer.destroy();
});

test("stale relation notes stay readable but visibly out of date on the edge and in its inspector", () => {
  for (const stale of [true, false]) {
    const { doc } = createDom();
    const root = doc.createElement("div");
    const payload = samplePayload({ withTurn: false });
    const rel = payload.overview.relations[0];
    rel.labelStale = stale;
    const viewer = mountAtlasViewer({ root });
    viewer.setGraph(payload);
    root.querySelector('[data-atlas-mode="arch"]').click();
    const pill = root.querySelector(".av-edge-pill");
    assert.equal(pill.textContent.includes("待更新"), stale);
    assert.equal(pill.getAttribute("title").includes("待更新"), stale);
    assert.ok(pill.getAttribute("title").includes(rel.label));
    pill.click();
    const detail = root.querySelector(".av-rel-label");
    assert.equal(detail.textContent, rel.label);
    assert.equal(Boolean(detail.parentNode.querySelector(".av-badge-stale")), stale);
    viewer.destroy();
  }
});

test("Batch 3 layout polish: compact AI menu, log-scaled edge weights, header-safe bypass labels, and Inspector auto-pan", async () => {
  const { doc } = createDom();
  const root = doc.createElement("div");

  // 3-column 4D graph modeled after Modot: heavy spine (978 calls), medium (39 calls), top skip (18 calls), bottom skip (2 calls)
  const payload = samplePayload({ scale: "local", withTurn: false });
  payload.overview.layers = [
    { id: "layer:entry", title: "入口与交互", emphasis: "standard", rank: 0 },
    { id: "layer:core", title: "核心业务主干", emphasis: "primary", rank: 1 },
    { id: "layer:base", title: "支撑与底层引擎", emphasis: "standard", rank: 2 },
  ];
  payload.overview.modules = [
    { id: "desktop", layerId: "layer:entry", name: "desktop", scope: "desktop/", summary: "桌面端", capabilities: [], annotationSource: "ai", stale: false, facts: [], change: "unchanged", fileCount: 100, changedCount: 0, hasSubmodules: false, submoduleCount: 0, paths: ["desktop/a.ts"] },
    { id: "bin", layerId: "layer:entry", name: "bin", scope: "bin/", summary: "命令入口", capabilities: [], annotationSource: "ai", stale: false, facts: [], change: "unchanged", fileCount: 50, changedCount: 0, hasSubmodules: false, submoduleCount: 0, paths: ["bin/b.py"] },
    { id: "loop", layerId: "layer:core", name: "loop", scope: "loop/", summary: "核心循环", capabilities: [], annotationSource: "ai", stale: false, facts: [], change: "unchanged", fileCount: 200, changedCount: 0, hasSubmodules: false, submoduleCount: 0, paths: ["loop/c.py"] },
    { id: "ui", layerId: "layer:base", name: "atlas-ui", scope: "atlas-ui/", summary: "前端画布", capabilities: [], annotationSource: "ai", stale: false, facts: [], change: "unchanged", fileCount: 5, changedCount: 0, hasSubmodules: false, submoduleCount: 0, paths: ["atlas-ui/d.js"] },
    { id: "core", layerId: "layer:base", name: "atlas-core", scope: "atlas-core/", summary: "核心引擎", capabilities: [], annotationSource: "ai", stale: false, facts: [], change: "unchanged", fileCount: 12, changedCount: 0, hasSubmodules: false, submoduleCount: 0, paths: ["atlas-core/e.py"] },
  ];
  payload.overview.relations = [
    { from: "desktop", to: "ui", label: "", calls: 18, imports: 1, weight: 55, primary: true, samples: [], change: "unchanged" },
    { from: "bin", to: "loop", label: "", calls: 978, imports: 12, weight: 2946, primary: true, samples: [], change: "unchanged" },
    { from: "loop", to: "core", label: "", calls: 39, imports: 3, weight: 120, primary: true, samples: [], change: "unchanged" },
    { from: "bin", to: "core", label: "", calls: 2, imports: 1, weight: 7, primary: true, samples: [], change: "unchanged" },
  ];

  const viewer = mountAtlasViewer({ root });
  viewer.setGraph(payload);
  root.querySelector('[data-atlas-mode="arch"]').click();

  // 1. Breadcrumb bar uses compact AI menu wrapper & moves directional hint onto the canvas viewport!
  const crumbs = root.querySelector('[data-atlas-breadcrumbs="1"]');
  assert.equal(crumbs.querySelector(".av-flow-dir-hint"), null);
  assert.ok(root.querySelector('[data-atlas-board="1"]').querySelector(".av-board-hint"));
  const aiMenuBtn = root.querySelector('[data-atlas-ai-menu-btn="1"]');
  assert.ok(aiMenuBtn);
  aiMenuBtn.click();
  assert.ok(aiMenuBtn.parentNode.classList.contains("is-open"));
  assert.ok(root.querySelector('[data-atlas-ai-prompt-btn="4d"]'));
  assert.ok(root.querySelector('[data-atlas-annotate-all="1"]'));

  // 2. Log-scaled edge weights & userSpaceOnUse markers: 978-call highway is strictly thicker than 2-call wire!
  const markers = root.querySelectorAll("marker");
  assert.ok(markers.length > 0 && markers.every(m => m.getAttribute("markerUnits") === "userSpaceOnUse"));
  const paths = root.querySelectorAll(".av-edge-path");
  const widths = paths.map(p => Number(p.getAttribute("stroke-width")));
  assert.ok(Math.max(...widths) >= 3.5, `expected heavy edge >=3.5px, got ${widths}`);
  assert.ok(Math.min(...widths) <= 1.6, `expected light edge <=1.6px, got ${widths}`);
  assert.ok(paths.some(p => p.classList.contains("is-weight-heavy")));

  // 3. Top bypass pill ("18 调用") sits cleanly ABOVE every column header (zero overlap!)
  const colHeaders = root.querySelectorAll(".av-col-header");
  const minHdrTop = Math.min(...colHeaders.map(h => parseFloat(h.style.top)));
  const skipPill = root.querySelectorAll(".av-edge-pill").find(p => p.textContent === "18 调用");
  assert.ok(skipPill);
  const skipTop = parseFloat(skipPill.style.top);
  assert.ok(skipTop + 14 < minHdrTop, `expected top bypass pill (${skipTop}) well above column header (${minHdrTop})`);

  // 4. Opening Inspector auto-pans canvas horizontally without changing zoom scale, and closing reframes!
  const world = root.querySelector(".av-board-world");
  const parseTransform = tr => {
    const m = String(tr || "").match(/translate\((-?\d+)px,\s*(-?\d+)px\)\s*scale\(([0-9.]+)\)/);
    return m ? { x: Number(m[1]), y: Number(m[2]), s: Number(m[3]) } : null;
  };
  const beforeCam = parseTransform(world.style.transform);
  assert.ok(beforeCam);
  root.querySelector('[data-atlas-module="core"]').click();
  const openedCam = parseTransform(world.style.transform);
  assert.ok(openedCam);
  assert.equal(openedCam.s, beforeCam.s, "auto-pan must preserve zoom scale");
  assert.ok(openedCam.x < beforeCam.x, `expected canvas to pan left when clicking rightmost column (${openedCam.x} < ${beforeCam.x})`);

  // Close Inspector via close button -> reframes canvas back!
  root.querySelector(".av-ins-close").click();
  const closedCam = parseTransform(world.style.transform);
  assert.ok(closedCam.x > openedCam.x, `expected canvas to reframe right after closing Inspector (${closedCam.x} > ${openedCam.x})`);
  viewer.destroy();
});

test("Batch 4 polish: plain-Chinese 1D fallback, source badges, peripheral flow cue, theme sync, keyboard nav, and background refresh notice", async () => {
  const { doc } = createDom();
  const root = doc.createElement("div");
  const payload = samplePayload({ scale: "local", withTurn: true });
  payload.overview.modules[0].annotationSource = "doc";
  payload.overview.modules[1].annotationSource = "facts";
  payload.overview.modules[1].summary = "";
  payload.overview.modules[1].autoSummary = "含 submit · 被 ui 调用";
  // Unannotated symbols in api/orders.py to verify plain-Chinese fallback copy + hover signature!
  payload.symbols.nodes.push(
    { id: "api/orders.py#TIMEOUT", path: "api/orders.py", moduleId: "api", submoduleId: "api::orders", name: "TIMEOUT", qualifiedName: "TIMEOUT", kind: "variable", startLine: 11, endLine: 11, exported: false, change: "unchanged", inCount: 0, outCount: 0, orphan: false },
    { id: "api/orders.py#raw_helper", path: "api/orders.py", moduleId: "api", submoduleId: "api::orders", name: "raw_helper", qualifiedName: "raw_helper", kind: "function", signature: "raw_helper(x, y)", startLine: 13, endLine: 15, exported: true, change: "unchanged", inCount: 0, outCount: 0, orphan: false },
  );

  const viewer = mountAtlasViewer({ root });
  viewer.setGraph(payload);

  // 1. Flow step Inspector exposes neighbor step navigation button ("下一步 →")
  const nextStepBtn = root.querySelector('[data-atlas-step-neighbor="1"]');
  assert.ok(nextStepBtn);
  nextStepBtn.click();
  assert.match(root.querySelector('[data-atlas-inspector="1"]').textContent, /直接提交审批/);

  // 2. Theme toggle flips dark <-> light on .av-shell
  const shell = root.querySelector(".av-shell");
  assert.equal(shell.dataset.theme, "dark");
  root.querySelector('[data-atlas-theme-toggle="1"]').click();
  assert.equal(shell.dataset.theme, "light");
  root.querySelector('[data-atlas-theme-toggle="1"]').click();
  assert.equal(shell.dataset.theme, "dark");

  // 3. Switch to 4D -> verify source badges ("源自文档" & "静态摘要") + ARIA keyboard navigation (Enter -> ArrowRight -> Enter drill -> Backspace -> Escape)
  root.querySelector('[data-atlas-mode="arch"]').click();
  assert.match(root.textContent, /源自文档/);
  assert.match(root.textContent, /静态摘要/);
  const uiCard = root.querySelector('[data-atlas-module="ui"]');
  assert.equal(uiCard.getAttribute("tabindex"), "0");
  assert.equal(uiCard.getAttribute("role"), "button");
  uiCard.dispatchEvent({ type: "keydown", key: "Enter" });
  assert.ok(root.querySelector('[data-atlas-inspector="1"]').classList.contains("is-open"));
  assert.equal(uiCard.getAttribute("aria-selected"), "true");

  // ArrowRight moves spatial focus from col 0 ("ui") -> col 1 ("api")!
  uiCard.dispatchEvent({ type: "keydown", key: "ArrowRight" });
  const apiCard = root.querySelector('[data-atlas-module="api"]');
  assert.equal(apiCard.getAttribute("aria-selected"), "true");

  // Second Enter on already-selected "api" drills into Structural Layer (3D)!
  apiCard.dispatchEvent({ type: "keydown", key: "Enter" });
  assert.ok(root.querySelector('[data-atlas-container-frame="3d"]'));

  // 4. Plain-Chinese 1D symbol fallback copy (no raw "exported" / "variable" text, signature in title tooltip!)
  viewer.focusFile("api/orders.py");
  await new Promise(r => setTimeout(r, 10));
  const varCard = root.querySelector('[data-atlas-symbol="api/orders.py#TIMEOUT"]');
  assert.match(varCard.querySelector(".av-sym-kind").textContent, /变量/);
  assert.match(varCard.querySelector(".av-sym-doc").textContent, /文件内部常量\/变量/);
  assert.doesNotMatch(varCard.textContent, /\bvariable\b/);
  const fnCard = root.querySelector('[data-atlas-symbol="api/orders.py#raw_helper"]');
  assert.match(fnCard.querySelector(".av-sym-doc").textContent, /对外公开函数/);
  assert.match(fnCard.querySelector(".av-sym-doc").getAttribute("title"), /raw_helper\(x, y\)/);

  // 5. Peripheral-only change cue on header when only test module changed!
  const testOnly = samplePayload({ scale: "local", withTurn: false });
  testOnly.runId = "run-peripheral";
  testOnly.overview.layers.push({ id: "layer:tests", title: "测试与验证", emphasis: "peripheral", rank: 2 });
  testOnly.overview.modules.forEach(m => { m.change = "unchanged"; m.changedCount = 0; });
  testOnly.overview.modules.push({
    id: "tests", layerId: "layer:tests", name: "测试", scope: "tests/", summary: "",
    capabilities: [], annotationSource: "facts", stale: false, facts: [], change: "modified",
    fileCount: 3, changedCount: 2, hasSubmodules: false, submoduleCount: 0, paths: ["tests/a.py"],
  });
  testOnly.overview.impact.changedFileCount = 2;
  viewer.setGraph(testOnly);
  const flowBtn = root.querySelector('[data-atlas-mode="flow"]');
  assert.ok(flowBtn.querySelector(".av-mode-count").classList.contains("is-peripheral-only"));
  assert.match(flowBtn.getAttribute("title"), /仅测试/);
  viewer.destroy();

  // 6. MCP App bridge: host theme sync (never leaks dark --color-* into light mode, respects manual pin!) & background refresh notice!
  const appRoot = doc.createElement("div");
  const cssVars = {};
  appRoot.style.setProperty = (k, v) => { cssVars[k] = v; };
  const listeners = [];
  const posted = [];
  let pollReadCount = 0;
  const fakeParent = {
    postMessage(msg) {
      posted.push(msg);
      if (msg.method === "ui/initialize") {
        queueMicrotask(() => dispatch({
          jsonrpc: "2.0",
          id: msg.id,
          result: {
            protocolVersion: "2026-01-26",
            hostContext: { theme: "light", styles: { variables: { "--color-background-primary": "#111622", "--font-sans": "Inter" } } },
            hostCapabilities: { message: {} },
          },
        }));
      } else if (msg.method === "ui/message") {
        queueMicrotask(() => dispatch({
          jsonrpc: "2.0",
          id: msg.id,
          result: { isError: false, _meta: { "com.google.antigravity/message": { conversationId: "bg-ann" } } },
        }));
      } else if (msg.method === "tools/call") {
        const { name, arguments: args } = msg.params;
        let sc = {};
        if (name === "atlas_read_graph") {
          pollReadCount += 1;
          sc = pollReadCount >= 2
            ? { runId: args.runId, revision: "r-ann-2", activeScope: "working", projectName: "demo", hasGit: true, annotationCount: 5 }
            : { runId: args.runId, revision: "r-ann-1", activeScope: "working", projectName: "demo", hasGit: true, annotationCount: 0 };
        } else if (name === "atlas_read_graph_page") {
          const sample = samplePayload({ scale: "local", withTurn: false });
          sc = { runId: args.runId, revision: args.revision, section: args.section, offset: 0, nextOffset: null, chunk: JSON.stringify(args.section === "overview" ? sample.overview : sample.timeline) };
        }
        queueMicrotask(() => dispatch({ jsonrpc: "2.0", id: msg.id, result: { isError: false, structuredContent: sc } }));
      }
    },
  };
  const dispatch = data => { for (const fn of [...listeners]) fn({ source: fakeParent, data }); };
  globalThis.window = {
    parent: fakeParent,
    addEventListener: (t, fn) => { if (t === "message") listeners.push(fn); },
    removeEventListener: (t, fn) => { const i = listeners.indexOf(fn); if (i >= 0) listeners.splice(i, 1); },
  };
  globalThis.document = doc;
  globalThis.Option = function(text, value) { const o = doc.createElement("option"); o.textContent = text; o.value = value; return o; };

  mountAtlasMcpApp(appRoot, { mountViewer: mountAtlasViewer, annotationPollMs: 20 });
  await new Promise(r => setTimeout(r, 20));
  assert.equal(appRoot.querySelector(".av-shell").dataset.theme, "light");
  assert.equal(doc.documentElement.dataset.atlasTheme, "light");
  // Dark host --color-* variables must NOT be injected to poison Atlas's theme switch; --font-* still passes cleanly!
  assert.equal(cssVars["--color-background-primary"], undefined);
  assert.equal(cssVars["--font-sans"], "Inter");

  // Manual toggle pins user theme so later host-context-changed updates do not stomp it!
  appRoot.querySelector('[data-atlas-theme-toggle="1"]').click();
  assert.equal(appRoot.querySelector(".av-shell").dataset.theme, "dark");
  dispatch({ jsonrpc: "2.0", method: "ui/notifications/host-context-changed", params: { theme: "light" } });
  assert.equal(appRoot.querySelector(".av-shell").dataset.theme, "dark");

  // 7. Strict CSS dual-theme hygiene: ZERO hardcoded #hex or rgb/rgba color literals outside the Dark/Light token blocks!
  const cssPath = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../atlas-ui/viewer.css");
  const cssText = fs.readFileSync(cssPath, "utf8");
  const afterTokens = cssText.slice(cssText.indexOf("* { box-sizing: border-box; }"));
  assert.ok(afterTokens.length > 5000);
  const badColorMatch = afterTokens.match(/#[0-9a-fA-F]{3,8}\b|rgba?\(/);
  assert.equal(badColorMatch, null, `found hardcoded color outside theme token blocks: ${badColorMatch?.[0]}`);

  dispatch({ jsonrpc: "2.0", method: "ui/notifications/tool-result", params: { isError: false, structuredContent: { runId: "run-bg" } } });
  await new Promise(r => setTimeout(r, 40));

  // Dispatch background annotation -> watcher polls atlas_read_graph -> detects 5 new annotations -> displays refresh banner!
  appRoot.querySelector('[data-atlas-mode="arch"]').click();
  appRoot.querySelector('[data-atlas-ai-prompt-btn="4d"]').click();
  appRoot.querySelector('[data-atlas-dispatch-bg="1"]').click();
  await new Promise(r => setTimeout(r, 80));

  const notice = appRoot.querySelector('[data-atlas-update-notice="1"]');
  assert.ok(notice.classList.contains("is-visible"));
  assert.match(notice.textContent, /后台已写入 5 条新注释/);
  const refreshNow = appRoot.querySelector('[data-atlas-update-refresh="1"]');
  assert.ok(refreshNow);
  refreshNow.click();
  await new Promise(r => setTimeout(r, 40));
  assert.equal(notice.classList.contains("is-visible"), false);
  assert.ok(posted.some(m => m.method === "tools/call" && m.params.name === "atlas_read_graph_page" && m.params.arguments.revision === "r-ann-2"));
});

test("Bilingual ZH/EN switcher: host locale sync, manual toggle lock, and strict zero-CJK English UI chrome across all views", async () => {
  const { doc } = createDom();
  const root = doc.createElement("div");

  // Build an English-titled payload that still carries backend Chinese static defaults (as produced by graph.py)
  const payload = samplePayload({ scale: "architectural", withTurn: true });
  payload.projectName = "orders-app";
  payload.overview.turn = {
    title: "Switch submit button to direct approval",
    topicTitle: "Order submission flow",
    kind: "behavior",
    summary: "Skip draft save and submit directly",
    beforeAfter: { before: "Save local draft on click", after: "Submit directly to approval" },
    turnCount: 1,
  };
  payload.overview.modules = [
    {
      id: "ui", layerId: "layer:entry", name: "ui", scope: "ui/",
      summary: "含 submit · 涉及网络通信", autoSummary: "含 submit · 涉及网络通信",
      capabilities: ["submitForm"], annotationSource: "facts", stale: false,
      facts: ["submitForm"], change: "modified", fileCount: 2, changedCount: 1,
      hasSubmodules: false, submoduleCount: 0, paths: ["ui/form.ts", "ui/view.ts"],
    },
    {
      id: "api", layerId: "layer:core", name: "api", scope: "api/",
      summary: "含 submit · 被 ui 调用", autoSummary: "含 submit · 被 ui 调用",
      capabilities: ["orders"], annotationSource: "facts", stale: false,
      facts: ["submit"], change: "modified", fileCount: 2, changedCount: 1,
      hasSubmodules: true, submoduleCount: 2, paths: ["api/orders.py", "api/base.py"],
    },
  ];
  payload.overview.relations = [
    { from: "ui", to: "api", label: "", calls: 3, imports: 1, weight: 10, primary: true, samples: ["ui/form.ts -> api/orders.py"], change: "modified" },
  ];
  payload.overview.submodules = [
    {
      id: "api::orders", moduleId: "api", name: "orders", summary: "含 submit", autoSummary: "含 submit",
      annotationSource: "facts", stale: false, isHub: false, isTest: false, change: "modified",
      fileCount: 1, changedCount: 1, paths: ["api/orders.py"], facts: ["submit"],
      externalIn: [{ moduleId: "ui", calls: 2, imports: 1, weight: 7, samples: ["ui/form.ts#onSubmit -> submit"] }],
      externalOut: [],
    },
    {
      id: "api::base", moduleId: "api", name: "base", summary: "含 util", autoSummary: "含 util",
      annotationSource: "facts", stale: false, isHub: true, isTest: false, change: "unchanged",
      fileCount: 1, changedCount: 0, paths: ["api/base.py"], facts: ["util"],
      externalIn: [], externalOut: [],
    },
  ];
  payload.overview.files = [
    { path: "ui/form.ts", moduleId: "ui", submoduleId: null, dir: "ui", summary: "依赖 1 个文件", autoSummary: "依赖 1 个文件", annotationSource: "facts", stale: false, facts: ["onSubmit"], change: "modified", inCount: 0, outCount: 1 },
    { path: "api/orders.py", moduleId: "api", submoduleId: "api::orders", dir: "api", summary: "被 1 处引用", autoSummary: "被 1 处引用", annotationSource: "facts", stale: false, facts: ["submit"], change: "modified", inCount: 1, outCount: 0 },
    { path: "api/base.py", moduleId: "api", submoduleId: "api::base", dir: "api", summary: "独立源码文件", autoSummary: "独立源码文件", annotationSource: "facts", stale: false, facts: ["util"], change: "unchanged", inCount: 0, outCount: 0 },
  ];
  payload.overview.changeFlows = [
    {
      id: "flow-1", title: "submit 变更链路", trigger: "起点：api/orders.py#submit", source: "static",
      steps: [
        { path: "ui/form.ts", symbolId: "ui/form.ts#onSubmit", symbolName: "onSubmit", moduleId: "ui", label: "onSubmit", changeNote: "逻辑改动", change: "modified", verifiedLink: "start", riskCount: 0 },
        { path: "api/orders.py", symbolId: "api/orders.py#submit", symbolName: "submit", moduleId: "api", submoduleId: "api::orders", label: "submit", changeNote: "新增符号", change: "added", verifiedLink: "direct", riskCount: 1, highRisk: true },
      ],
    },
  ];
  payload.overview.risks = [
    {
      kind: "bypass", severity: "high", path: "api/orders.py", symbolId: "api/orders.py#submit", source: "static",
      note: "修改了 submit，但未修改的旁路调用方（onSubmit）也在依赖它",
      callers: [{ id: "ui/form.ts#onSubmit", path: "ui/form.ts", name: "onSubmit", moduleId: "ui" }],
    },
  ];
  payload.symbols = {
    nodes: [
      { id: "ui/form.ts#onSubmit", path: "ui/form.ts", moduleId: "ui", name: "onSubmit", qualifiedName: "onSubmit", kind: "function", startLine: 1, endLine: 4, exported: true, change: "modified", inCount: 0, outCount: 1, orphan: false },
      { id: "api/orders.py#submit", path: "api/orders.py", moduleId: "api", submoduleId: "api::orders", name: "submit", qualifiedName: "submit", kind: "function", startLine: 1, endLine: 4, exported: true, change: "added", inCount: 1, outCount: 1, orphan: false, doc: "Submit order directly" },
      { id: "api/orders.py#validate", path: "api/orders.py", moduleId: "api", submoduleId: "api::orders", name: "validate", qualifiedName: "validate", kind: "function", startLine: 6, endLine: 9, exported: false, change: "unchanged", inCount: 1, outCount: 0, orphan: false },
    ],
    internalEdges: [{ path: "api/orders.py", source: "api/orders.py#submit", target: "api/orders.py#validate", kind: "call", line: 3, change: "unchanged" }],
    externalEdges: [{ source: "ui/form.ts#onSubmit", target: "api/orders.py#submit", sourcePath: "ui/form.ts", targetPath: "api/orders.py", sourceName: "onSubmit", targetName: "submit", kind: "call", line: 2, change: "unchanged" }],
    blastRadius: [],
    unresolvedCount: 0,
  };
  payload.timeline.baseline = { id: "b1", title: "已封存干净基线", createdAt: "2026-12-10", revision: "rev-b1" };
  payload.timeline.hasSinceBaseline = true;
  payload.timeline.batches = [
    {
      id: "topic-1", title: "Order refactor", turnCount: 2, latestSeq: 2, latestAt: "2026-12-10",
      latestKind: "behavior", scale: "architectural", scaleLabel: "架构变更", changedCount: 2,
      turns: [
        { id: "t1", seq: 1, topicId: "topic-1", topicTitle: "Order refactor", title: "Step 1", kind: "behavior", summary: "", createdAt: "2026-12-10", changedCount: 1, scale: "local", scaleLabel: "版内变更" },
        { id: "t2", seq: 2, topicId: "topic-1", topicTitle: "Order refactor", title: "Step 2", kind: "fix", summary: "", createdAt: "2026-12-10", changedCount: 2, scale: "architectural", scaleLabel: "架构变更" },
      ],
    },
  ];

  // Helper to collect all user-visible text/attributes while ignoring the "中" locale toggle button itself
  const collectChromeText = node => {
    const out = [];
    const walk = el => {
      if (!el) return;
      if (el.dataset?.atlasLocaleToggle === "1") return;
      if (el.tag === "#text") { out.push(el.textContent || ""); return; }
      for (const attr of ["placeholder", "title", "aria-label"]) {
        const v = el.getAttribute?.(attr);
        if (v) out.push(v);
      }
      for (const ch of el.childNodes || []) walk(ch);
    };
    walk(node);
    return out.join("\n");
  };
  const assertNoCjk = label => {
    const text = collectChromeText(root);
    const hit = text.match(/[\u4e00-\u9fff]+/);
    assert.equal(hit, null, `[EN mode ${label}] found stray CJK text: "${hit?.[0]}"`);
  };

  const viewer = mountAtlasViewer({
    root,
    loadSource: async () => ({ path: "api/orders.py", startLine: 1, endLine: 2, text: "def submit():\n  return True" }),
    loadDiff: async () => ({ path: "api/orders.py", text: "+def submit():\n+  return True" }),
    loadSymbolDiff: async () => ({ path: "api/orders.py", text: "+def submit():\n+  return True" }),
    onPinBaseline: async () => {},
  });
  assert.equal(viewer.getLocale(), "zh");
  viewer.setGraph(payload);

  // 1. Toggle to English via header button [data-atlas-locale-toggle="1"]
  const localeBtn = root.querySelector('[data-atlas-locale-toggle="1"]');
  assert.ok(localeBtn);
  assert.equal(localeBtn.textContent, "EN");
  localeBtn.click();
  assert.equal(viewer.getLocale(), "en");
  assert.equal(localeBtn.textContent, "中");
  assert.equal(root.querySelector(".av-shell").dataset.locale, "en");
  assert.equal(doc.documentElement.dataset.atlasLocale, "en");

  // 2. Change Flow + Inspector + Scope Popover + Search Popover must have ZERO CJK!
  assertNoCjk("Change Flow + Step Inspector");
  root.querySelector('[data-atlas-scope-btn="1"]').click();
  assertNoCjk("Scope Popover");
  root.querySelector('[data-atlas-scope-btn="1"]').click();
  const searchEl = root.querySelector('[data-atlas-search="1"]');
  searchEl.dispatchEvent({ type: "focus" });
  assertNoCjk("Search Popover");

  // 3. 4D Overview + Module Inspector + Annotate Modal must have ZERO CJK!
  root.querySelector('[data-atlas-mode="arch"]').click();
  root.querySelector('[data-atlas-module="api"]').click();
  assertNoCjk("4D Overview + Module Inspector");
  root.querySelector('[data-atlas-ai-prompt-btn="4d"]').click();
  assertNoCjk("4D Annotate Modal");
  root.querySelector('[data-atlas-annotate-modal="1"]').click();

  // 4. 3D Submodule + Hub Bus + Exterior Portals must have ZERO CJK!
  root.querySelector('[data-atlas-drill-mod="api"]').click();
  root.querySelector('[data-atlas-submodule="api::orders"]').click();
  assertNoCjk("3D Container + Submodule Inspector");

  // 5. 2D Code Layer + File Inspector must have ZERO CJK!
  root.querySelector('[data-atlas-drill-sub="api::orders"]').click();
  root.querySelector('[data-atlas-file="api/orders.py"]').click();
  assertNoCjk("2D Code Layer + File Inspector");

  // 6. 1D Function Layer + Symbol Inspector + Expanded Traceback Ladder must have ZERO CJK!
  viewer.focusFile("api/orders.py");
  await new Promise(r => setTimeout(r, 10));
  root.querySelector('[data-atlas-symbol="api/orders.py#submit"]').click();
  root.querySelector('[data-atlas-tb4d="ui"]').click();
  assertNoCjk("1D Function Layer + Traceback Ladder");

  // 7. Toggle back to Chinese cleanly restores Chinese labels!
  localeBtn.click();
  assert.equal(viewer.getLocale(), "zh");
  assert.match(root.textContent, /改动流程/);
  assert.match(root.textContent, /架构总览/);
  viewer.destroy();

  // 8. MCP App hostContext.locale="en-US" auto-switches UI & displayMode button, and manual click pins against host updates!
  const appRoot = doc.createElement("div");
  const listeners = [];
  const fakeParent = {
    postMessage(msg) {
      if (msg.method === "ui/initialize") {
        queueMicrotask(() => dispatch({
          jsonrpc: "2.0",
          id: msg.id,
          result: {
            protocolVersion: "2026-01-26",
            hostContext: { locale: "en-US", displayMode: "inline", availableDisplayModes: ["inline", "fullscreen"] },
            hostCapabilities: {},
          },
        }));
      }
    },
  };
  const dispatch = data => { for (const fn of [...listeners]) fn({ source: fakeParent, data }); };
  globalThis.window = {
    parent: fakeParent,
    addEventListener: (t, fn) => { if (t === "message") listeners.push(fn); },
    removeEventListener: (t, fn) => { const i = listeners.indexOf(fn); if (i >= 0) listeners.splice(i, 1); },
  };
  globalThis.document = doc;
  const appViewer = mountAtlasMcpApp(appRoot, { mountViewer: mountAtlasViewer });
  await new Promise(r => setTimeout(r, 20));
  assert.equal(appViewer.getLocale(), "en");
  assert.equal(appRoot.querySelector('[data-atlas-display-mode="1"]').textContent, "Fullscreen");

  // User clicks 中 -> switches to Chinese & pins so later host locale notification cannot overwrite it!
  appRoot.querySelector('[data-atlas-locale-toggle="1"]').click();
  assert.equal(appViewer.getLocale(), "zh");
  assert.equal(appRoot.querySelector('[data-atlas-display-mode="1"]').textContent, "全屏");
  dispatch({ jsonrpc: "2.0", method: "ui/notifications/host-context-changed", params: { locale: "en-US" } });
  assert.equal(appViewer.getLocale(), "zh");
  appViewer.destroy();
});

test("Inspector supports hideBrand, dock mode switching (right/bottom/float), resizer handle, and onLayoutChange", () => {
  const { doc } = createDom();
  const root = doc.createElement("div");
  const layouts = [];
  const viewer = mountAtlasViewer({
    root,
    hideBrand: true,
    onLayoutChange: info => layouts.push(info),
  });
  assert.equal(root.querySelector('[data-hide-brand="1"]') !== null, true);

  const payload = samplePayload({ scale: "local", withTurn: false });
  payload.overview.changeFlows = [];
  viewer.setGraph(payload);
  root.querySelector('[data-atlas-mode="arch"]').click();
  root.querySelector('[data-atlas-module="api"]').click();
  assert.ok(root.querySelector('[data-atlas-inspector-resizer="1"]'), "resizer handle rendered");
  assert.equal(layouts.at(-1).inspectorOpen, true);
  assert.equal(layouts.at(-1).dock, "right");
  assert.ok(layouts.at(-1).width >= 260);

  // Switch to bottom dock -> height reported, width cleared!
  root.querySelector('[data-atlas-inspector-dock="bottom"]').click();
  assert.equal(layouts.at(-1).dock, "bottom");
  assert.equal(layouts.at(-1).width, 0);
  assert.ok(layouts.at(-1).height >= 170);

  // Switch to float dock -> overlays canvas with zero stage inset!
  root.querySelector('[data-atlas-inspector-dock="float"]').click();
  assert.equal(layouts.at(-1).dock, "float");
  assert.equal(layouts.at(-1).width, 0);
  assert.equal(layouts.at(-1).height, 0);

  viewer.destroy();
});

test("file annotation reads just the selected file for a shared prompt and sends native targets directly", async () => {
  for (const native of [false, true]) {
    const root = createDom().doc.createElement("div");
    const { symbols, ...overview } = samplePayload({ withTurn: false });
    const reads = [], targets = [];
    const viewer = mountAtlasViewer({
      root,
      loadFileSymbols: async path => {
        reads.push(path);
        return { nodes: symbols.nodes.filter(node => node.path === path) };
      },
      onAnnotate: native ? async target => { targets.push(target); return { ok: true }; } : undefined,
    });
    try {
      viewer.setGraph(overview);
      root.querySelector('[data-atlas-mode="arch"]').click();
      if (!native) {
        root.querySelector('[data-atlas-drill-mod="ui"]').click();
        root.querySelector('[data-atlas-drill-file="ui/btn.ts"]').click();
        await new Promise(resolve => setImmediate(resolve));
        root.querySelector(".av-crumb").click();
      }
      root.querySelector('[data-atlas-drill-mod="api"]').click();
      root.querySelector('[data-atlas-drill-sub="api::orders"]').click();
      root.querySelector('[data-atlas-file="api/orders.py"]').click();
      assert.deepEqual(reads, native ? [] : ["ui/btn.ts"]);
      root.querySelector('[data-atlas-annotate-one="file"]').click();
      await new Promise(resolve => setImmediate(resolve));
      if (native) {
        assert.deepEqual(reads, []);
        assert.deepEqual(targets, [{ scope: "node", layer: "2d", targetId: "api/orders.py" }]);
      } else {
        assert.deepEqual(reads, ["ui/btn.ts", "api/orders.py"]);
        const prompt = root.querySelector(".av-prompt-box").value;
        assert.ok(prompt.includes("api/orders.py#submit") && prompt.includes("api/orders.py#validate"));
        assert.ok(!prompt.includes("ui/btn.ts#onClick"));
      }
    } finally {
      viewer.destroy();
    }
  }
});

test("scope menu hides 0-change runs, shortens raw 32-hex run IDs, and exports PR review Markdown", () => {
  const { doc } = createDom();
  const root = doc.createElement("div");
  const payload = samplePayload({ withTurn: true });
  payload.projectName = "yituanGZT";
  payload.overview.files[0].annotationStale = true;
  payload.timeline.retainedScopes = [
    { id: "task", label: "本任务累计", hasChanges: false, latestAt: "2026-12-20T02:18:47Z" },
    { id: "run:5012eece9b34461aacf82dc540d4ddb1", runId: "5012eece9b34461aacf82dc540d4ddb1", label: "运行 5012eece9b34461aacf82dc540d4ddb1", hasChanges: false, latestAt: "2026-12-20T02:18:47Z" },
    { id: "run:a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4", runId: "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4", label: "修复 Grok 恢复参数互斥", hasChanges: true, changedFileCount: 2, changedFiles: ["cli_engines.py", "run-task.py"], latestAt: "2026-12-20T02:20:00Z" },
  ];
  const viewer = mountAtlasViewer({ root, locale: "zh" });
  try {
    viewer.setGraph(payload);
    root.querySelector('[data-atlas-scope-btn="1"]').click();
    const pop = root.querySelector('[data-atlas-scope-popover="1"]');
    assert.equal(pop.querySelector('[data-atlas-scope-option="run:5012eece9b34461aacf82dc540d4ddb1"]'), null);
    assert.equal(pop.querySelector('[data-atlas-scope-option="task"]'), null);
    const changedOpt = pop.querySelector('[data-atlas-scope-option="run:a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"]');
    assert.ok(changedOpt);
    assert.match(changedOpt.textContent, /修复 Grok 恢复参数互斥/);
    assert.match(changedOpt.textContent, /改动 2 个文件/);
    assert.ok(root.querySelector('[data-atlas-export-pr="1"]'));

    const md = buildPrReviewMarkdown(payload, "zh");
    assert.match(md, /Atlas 改动审查附件 — yituanGZT/);
    assert.match(md, /静态事实对账/);
    assert.match(md, /改动源码文件/);
  } finally {
    viewer.destroy();
  }
});
