/* Modot Atlas v0.4.5 — Bilingual (ZH/EN) Dual-Theme Spatial Schematic Canvas & 1D Traceback (Zero innerHTML) */

const SVG_NS = "http://www.w3.org/2000/svg";

export function normalizeAtlasLocale(raw) {
  const s = String(raw || "").trim().toLowerCase();
  if (!s) return "zh";
  if (s === "en" || s.startsWith("en-") || s.startsWith("en_")) return "en";
  if (s === "zh" || s.startsWith("zh-") || s.startsWith("zh_")) return "zh";
  return "en";
}

const KIND_LABELS = {
  zh: { behavior: "业务变化", fix: "问题修复", architecture: "架构演进" },
  en: { behavior: "Behavior", fix: "Bug Fix", architecture: "Architecture" },
};

const SCALE_LABELS = {
  zh: { local: "版内变更", cross_module: "多板块变更", architectural: "架构变更" },
  en: { local: "Local", cross_module: "Cross-module", architectural: "Architectural" },
};

const LINK_LABELS = {
  zh: { start: "起点", direct: "实测调用", indirect: "文件依赖", semantic: "逻辑衔接" },
  en: { start: "Start", direct: "Direct call", indirect: "File import", semantic: "Semantic link" },
};

const LAYER_TITLES = {
  zh: { "4d": "功能层", "3d": "结构层", "2d": "代码层", "1d": "函数层" },
  en: { "4d": "Functional (4D)", "3d": "Structural (3D)", "2d": "Code (2D)", "1d": "Function (1D)" },
};

const LAYER_TAG_SHORT = {
  zh: { "4d": "功能", "3d": "结构", "2d": "代码", "1d": "函数" },
  en: { "4d": "4D", "3d": "3D", "2d": "2D", "1d": "1D" },
};

const SYM_KIND_I18N = {
  zh: {
    function: "函数", method: "方法", class: "类", variable: "变量",
    constant: "常量", component: "组件", interface: "接口", type: "类型", enum: "枚举",
  },
  en: {
    function: "function", method: "method", class: "class", variable: "variable",
    constant: "constant", component: "component", interface: "interface", type: "type", enum: "enum",
  },
};

const EP_KIND_I18N = {
  zh: { http: "接口入口", cli: "命令入口", mcp: "MCP 工具", ui: "界面入口", script: "脚本入口", ipc: "进程通信", rpc: "远程调用", event: "事件入口" },
  en: { http: "HTTP", cli: "CLI", mcp: "MCP tool", ui: "UI", script: "Script", ipc: "IPC", rpc: "RPC", event: "Event" },
};

const EFFECT_I18N = {
  zh: { file_read: "读文件", file_write: "写文件", network: "网络通信", subprocess: "调用子进程", env: "读环境变量", db: "数据库操作", fs: "文件操作", shell: "执行命令" },
  en: { file_read: "file read", file_write: "file write", network: "network", subprocess: "subprocess", env: "env vars", db: "database", fs: "filesystem", shell: "shell exec" },
};

const PROGRESS_STAGE_EN = {
  init: "Preparing project worktree scan…",
  git: "Checking working tree changes…",
  scan: "Scanning worktree source files…",
  parse: "Extracting Python / TS symbols & call graph…",
  baseline: "Comparing against Git baseline…",
  graph: "Building 4-layer graph & change flows…",
  done: "Scan complete",
};

const STEP_NOTE_EN = {
  "新增符号": "Added symbol",
  "逻辑改动": "Logic modified",
  "上游入口": "Upstream entry",
  "下游落点": "Downstream sink",
  "文件内容改动": "File modified",
};

function shortPill(text, maxLen = 12) {
  const clean = String(text || "").trim();
  if (!clean) return "";
  return clean.length <= maxLen ? clean : clean.slice(0, maxLen - 1) + "…";
}

function symKindLabel(kind, locale = "zh") {
  const map = SYM_KIND_I18N[locale] || SYM_KIND_I18N.zh;
  return map[kind] || kind || (locale === "en" ? "symbol" : "符号");
}

function localizeKind(kind, locale = "zh") {
  return (KIND_LABELS[locale] || KIND_LABELS.zh)[kind] || kind || "";
}

function localizeScale(scale, fallback, locale = "zh") {
  const map = SCALE_LABELS[locale] || SCALE_LABELS.zh;
  if (map[scale]) return map[scale];
  if (locale === "en") return map.local;
  return fallback || map.local;
}

function localizeLink(link, locale = "zh") {
  const map = LINK_LABELS[locale] || LINK_LABELS.zh;
  return map[link] || (locale === "en" ? "Flow" : "流转");
}

function localizeLayer(dim, locale = "zh") {
  return (LAYER_TITLES[locale] || LAYER_TITLES.zh)[dim] || dim;
}

function localizeLayerShort(dim, locale = "zh") {
  return (LAYER_TAG_SHORT[locale] || LAYER_TAG_SHORT.zh)[dim] || dim;
}

function describe1DSymbol(sym, extInCount, extOutCount, intOutCount, locale = "zh") {
  if (sym.summary) return sym.summary;
  if (sym.doc) return sym.doc;
  const en = locale === "en";
  const epMap = EP_KIND_I18N[locale] || EP_KIND_I18N.zh;
  const effMap = EFFECT_I18N[locale] || EFFECT_I18N.zh;
  const parts = [];
  if (sym.entrypoint) {
    const epTag = epMap[String(sym.entrypoint.kind || "").toLowerCase()] || String(sym.entrypoint.kind || "").toUpperCase();
    parts.push(`${epTag} ${sym.entrypoint.name || ""}`.trim());
  }
  if (sym.effects?.length) {
    const list = sym.effects.slice(0, 2).map(e => effMap[e] || e);
    parts.push(en ? `Effects: ${list.join(", ")}` : `涉及${list.join("、")}`);
  }
  if (extInCount > 0) parts.push(en ? `${extInCount} external caller${extInCount > 1 ? "s" : ""}` : `被 ${extInCount} 处外部调用`);
  if (extOutCount > 0) parts.push(en ? `${extOutCount} external call${extOutCount > 1 ? "s" : ""}` : `调外部 ${extOutCount} 处`);
  if (intOutCount > 0 && parts.length < 2) parts.push(en ? `${intOutCount} local call${intOutCount > 1 ? "s" : ""}` : `调本文件 ${intOutCount} 处`);
  if (!parts.length) {
    const kindText = sym.kind === "variable" ? (en ? "variable" : "常量/变量") : symKindLabel(sym.kind, locale);
    if (en) return sym.exported ? `Public ${kindText}` : `Internal ${kindText}`;
    return sym.exported ? `对外公开${kindText}` : `文件内部${kindText}`;
  }
  return parts.join(" · ");
}

function describeModuleSummary(mod, locale = "zh") {
  if (mod.change === "removed" && mod.annotationSource !== "ai") {
    return locale === "en" ? "Retired / removed module" : (mod.summary || "本次已退役/移除板块");
  }
  if (locale !== "en") return mod.summary || mod.autoSummary || "";
  if (mod.annotationSource === "ai" || mod.annotationSource === "doc" || mod.annotationSource === "config") {
    return mod.summary || "";
  }
  const parts = [];
  const caps = (mod.capabilities || []).filter(c => c && !/[\u4e00-\u9fff]/.test(c)).slice(0, 3);
  if (caps.length) parts.push(`Includes ${caps.join(", ")}`);
  const facts = (mod.facts || []).filter(f => f && !/[\u4e00-\u9fff]/.test(f)).slice(0, 3);
  if (!parts.length && facts.length) parts.push(`Exports ${facts.join(", ")}`);
  parts.push(`${mod.fileCount || 0} source file${mod.fileCount === 1 ? "" : "s"}`);
  return parts.join(" · ");
}

function describeSubmoduleSummary(sub, locale = "zh") {
  if (locale !== "en") return sub.summary || sub.autoSummary || `${sub.fileCount} 个核心源码文件`;
  if (sub.annotationSource === "ai" || sub.annotationSource === "doc" || sub.annotationSource === "config") {
    return sub.summary || "";
  }
  const parts = [];
  const facts = (sub.facts || []).filter(f => f && !/[\u4e00-\u9fff]/.test(f)).slice(0, 3);
  if (facts.length) parts.push(`Contains ${facts.join(", ")}`);
  if (sub.externalIn?.length) parts.push(`Called by ${sub.externalIn[0].moduleId}`);
  if (sub.externalOut?.length) parts.push(`Uses ${sub.externalOut[0].moduleId}`);
  return parts.join(" · ") || `${sub.fileCount || 0} core source file${sub.fileCount === 1 ? "" : "s"}`;
}

function describeFileSummary(f, locale = "zh") {
  if (locale !== "en") return f.summary || f.autoSummary || "";
  if (f.annotationSource === "ai" || f.annotationSource === "doc" || f.annotationSource === "config") {
    return f.summary || "";
  }
  const parts = [];
  if (f.entrypoints?.length) parts.push(`Entry: ${f.entrypoints.slice(0, 2).join(", ")}`);
  const facts = (f.facts || []).filter(x => x && !/[\u4e00-\u9fff]/.test(x)).slice(0, 3);
  if (facts.length) parts.push(`Exports ${facts.join(", ")}`);
  if (f.effects?.length) {
    parts.push(`Effects: ${f.effects.slice(0, 2).map(e => EFFECT_I18N.en[e] || e).join(", ")}`);
  }
  if (!parts.length) {
    const bits = [];
    if (f.inCount) bits.push(`${f.inCount} incoming`);
    if (f.outCount) bits.push(`imports ${f.outCount}`);
    return bits.join(" · ") || "Standalone source file";
  }
  return parts.join(" · ");
}

function localizeFlowTitle(flow, locale = "zh") {
  if (locale !== "en" || flow.source === "ai") return flow.title;
  if (flow.title === "改动文件脉络") return "Changed File Trail";
  const m = String(flow.title || "").match(/^(.+?)\s*变更链路$/);
  if (m) return `${m[1]} change chain`;
  return flow.title;
}

function localizeFlowTrigger(flow, locale = "zh") {
  if (locale !== "en" || flow.source === "ai" || !flow.trigger) return flow.trigger;
  const startMatch = String(flow.trigger).match(/^起点：(.+)$/);
  if (startMatch) return `Start: ${startMatch[1]}`;
  const cntMatch = String(flow.trigger).match(/^共\s*(\d+)\s*个文件变更$/);
  if (cntMatch) return `${cntMatch[1]} file${cntMatch[1] === "1" ? "" : "s"} changed`;
  return flow.trigger;
}

function localizeStepChangeNote(step, locale = "zh") {
  if (locale !== "en" || !step?.changeNote) return step?.changeNote || "";
  return STEP_NOTE_EN[step.changeNote] || step.changeNote;
}

function localizeRiskNote(risk, locale = "zh") {
  if (locale !== "en" || risk.source === "ai") return risk.note;
  const symName = risk.symbolId ? risk.symbolId.split("#").pop() : basename(risk.path || "");
  if (risk.kind === "bypass") {
    const callers = risk.callers || [];
    const sample = callers.slice(0, 3).map(c => c.name || basename(c.path)).join(", ");
    const extra = callers.length > 3 ? ` (+${callers.length - 3} more)` : "";
    return `Modified ${symName}, while untouched caller${callers.length === 1 ? "" : "s"} (${sample}${extra}) still depend${callers.length === 1 ? "s" : ""} on it`;
  }
  if (risk.kind === "orphan") {
    return `Newly exported symbol ${symName} has no static callers yet`;
  }
  if (risk.kind === "effect") {
    const m = String(risk.note || "").match(/：(.+)$/);
    return m ? `${symName} introduced sensitive side effects: ${m[1]}` : `${symName} introduced sensitive side effects`;
  }
  if (risk.kind === "boundary") {
    if (risk.targetPath) return `New boundary/sensitive dependency: ${risk.path} -> ${risk.targetPath}`;
    return `New boundary/sensitive dependency from ${risk.path}`;
  }
  return risk.note;
}

function localizeProgressLabel(progress, locale = "zh") {
  if (!progress) return "";
  if (locale !== "en") return progress.label || "正在加载图谱…";
  if (progress.stage && PROGRESS_STAGE_EN[progress.stage]) return PROGRESS_STAGE_EN[progress.stage];
  if (progress.label && !/[\u4e00-\u9fff]/.test(progress.label)) return progress.label;
  return "Loading graph…";
}

function localizeProgressDetail(progress, locale = "zh") {
  if (!progress?.detail) return locale === "en" ? "Analyzing repository structure…" : "正在分析项目代码结构，请稍候…";
  if (locale === "en" && /[\u4e00-\u9fff]/.test(progress.detail)) return "";
  return progress.detail;
}

function renderSourceBadge(doc, source, stale = false, locale = "zh") {
  const en = locale === "en";
  if (source === "ai") {
    return h(doc, "span", {
      class: stale ? "av-badge-stale" : "av-badge-ai",
      text: stale ? (en ? "AI Note Stale" : "AI 注释待更新") : (en ? "AI Annotated" : "AI 语义标注"),
    });
  }
  if (source === "doc" || source === "config") {
    return h(doc, "span", {
      class: "av-badge-doc",
      title: en
        ? "Extracted from source docstrings or README. Click Annotate above for deeper semantic summaries."
        : "提取自源码文档注释或 README，可点击上方补全按钮生成中文语义摘要",
      text: en ? "From Docs" : "源自文档",
    });
  }
  return h(doc, "span", {
    class: "av-badge-facts",
    title: en
      ? "Derived from static AST structure. Click Annotate Layer or Annotate All 4 Layers for richer notes."
      : "由静态代码结构自动推导，可点「补全本层」或「全仓四层补全」生成深度解读",
    text: en ? "Static Facts" : "静态摘要",
  });
}

function h(doc, tag, attrs, ...children) {
  const node = doc.createElement(tag);
  if (attrs) {
    for (const [key, val] of Object.entries(attrs)) {
      if (val === undefined || val === null || val === false) continue;
      if (key === "class") node.className = val;
      else if (key === "text") node.textContent = String(val);
      else if (key === "dataset") {
        for (const [dk, dv] of Object.entries(val)) {
          if (dv !== undefined && dv !== null) node.dataset[dk] = String(dv);
        }
      } else if (key.startsWith("on") && typeof val === "function") {
        node.addEventListener(key.slice(2).toLowerCase(), val);
      } else if (key === "disabled" || key === "selected" || key === "open") {
        node[key] = Boolean(val);
      } else {
        node.setAttribute(key, val === true ? "" : String(val));
      }
    }
  }
  for (const child of children.flat(Infinity)) {
    if (child === undefined || child === null || child === false) continue;
    node.append(typeof child === "string" || typeof child === "number" ? doc.createTextNode(String(child)) : child);
  }
  return node;
}

function svgEl(doc, tag, attrs) {
  const node = doc.createElementNS(SVG_NS, tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== undefined && v !== null) node.setAttribute(k, String(v));
    }
  }
  return node;
}

function clearNode(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function basename(path) {
  if (!path) return "";
  const idx = path.lastIndexOf("/");
  return idx >= 0 ? path.slice(idx + 1) : path;
}

function changeLabel(change, locale = "zh") {
  const en = locale === "en";
  if (change === "added") return en ? "Added" : "新增";
  if (change === "modified") return en ? "Modified" : "改动";
  if (change === "removed") return en ? "Retired" : "已退役";
  return "";
}

function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v));
}

function renderDiffLines(doc, text) {
  const pre = h(doc, "pre", { class: "av-code-box" });
  const lines = String(text || "").split(/\r?\n/);
  for (const line of lines) {
    let cls = "av-diff-line";
    if (line.startsWith("+++") || line.startsWith("---")) cls += " av-diff-meta";
    else if (line.startsWith("@@")) cls += " av-diff-hunk";
    else if (line.startsWith("+")) cls += " av-diff-add";
    else if (line.startsWith("-")) cls += " av-diff-del";
    pre.append(h(doc, "span", { class: cls, text: line }));
  }
  return pre;
}

function renderSourceLines(doc, payload) {
  const pre = h(doc, "pre", { class: "av-code-box" });
  if (typeof payload?.historical === "boolean") {
    pre.dataset.atlasPreviewSourceView = "";
    pre.dataset.atlasPreviewSourceKind = payload.historical ? "historical" : "live";
  }
  const start = Number.isFinite(payload?.startLine) ? payload.startLine : 1;
  const lines = String(payload?.text || "").split(/\r?\n/);
  for (let i = 0; i < lines.length; i++) {
    const ln = String(start + i).padStart(4, " ");
    pre.append(h(doc, "span", { class: "av-diff-line", text: `${ln}  ${lines[i]}` }));
  }
  return pre;
}

function retainedScopeTitle(scope, locale) {
  if (locale === "en" && scope.id === "task") return "Task so far";
  const rawLabel = String(scope.label || "").trim();
  const isRawIdLabel = Boolean(scope.runId) && (!rawLabel || rawLabel === `运行 ${scope.runId}`);
  if (isRawIdLabel) {
    const shortId = /^[0-9a-f]{16,}$/i.test(scope.runId) ? scope.runId.slice(0, 6) : scope.runId;
    return locale === "en" ? `Run ${shortId}` : `历史运行 · ${shortId}`;
  }
  return rawLabel || (scope.runId ? (locale === "en" ? `Run ${scope.runId.slice(0, 6)}` : `历史运行 · ${scope.runId.slice(0, 6)}`) : scope.id);
}

export function buildPrReviewMarkdown(payload, locale = "zh") {
  const en = normalizeAtlasLocale(locale) === "en";
  const ov = payload?.overview || {};
  const repo = payload?.projectName || (en ? "Repository" : "当前仓库");
  const scope = payload?.activeScope || payload?.timeline?.activeScope || "working";
  const turn = ov.turn || null;
  const impact = ov.impact || {};
  const changedFiles = (ov.files || []).filter(f => f.change && f.change !== "unchanged");
  const changedModules = (ov.modules || []).filter(m => m.change && m.change !== "unchanged");
  const risks = ov.changeMap?.available ? (ov.changeMap.risks || []) : (ov.architectureRisks || []);
  const staleFiles = (ov.files || []).filter(f => f.annotationStale === true || f.stale === true);
  const staleModules = (ov.modules || []).filter(m => m.annotationStale === true || m.stale === true);
  const title = turn?.title || scopeLabel(payload, scope, locale);
  const lines = [];
  lines.push(`# ${en ? "Atlas Change Summary" : "Atlas 改动审查附件"} — ${repo}`);
  lines.push("");
  lines.push(`- **${en ? "Scope" : "范围"}**: ${title} (\`${scope}\`)`);
  if (turn?.kind) lines.push(`- **${en ? "Type" : "类型"}**: \`${turn.kind}\``);
  lines.push(`- **${en ? "Impact" : "变动规模"}**: ${changedModules.length} ${en ? "modules" : "个功能板块"} · ${changedFiles.length || impact.changedFileCount || 0} ${en ? "source files" : "个源码文件"}`);
  if (staleModules.length || staleFiles.length) {
    lines.push(`- **${en ? "Annotation Reconciliation" : "静态事实对账"}**: ${staleModules.length} ${en ? "stale modules" : "个模块说明待刷新"} · ${staleFiles.length} ${en ? "stale files" : "个文件说明待刷新"}`);
  }
  if (turn?.summary) {
    lines.push("", `## ${en ? "Summary" : "改动摘要"}`, "", turn.summary);
  }
  if (turn?.beforeAfter?.before || turn?.beforeAfter?.after) {
    lines.push("", `## ${en ? "Before / After" : "行为前后变化"}`, "");
    if (turn.beforeAfter.before) lines.push(`- **${en ? "Before" : "改动前"}**: ${turn.beforeAfter.before}`);
    if (turn.beforeAfter.after) lines.push(`- **${en ? "After" : "改动后"}**: ${turn.beforeAfter.after}`);
  }
  if (changedModules.length) {
    lines.push("", `## ${en ? "Affected Modules" : "涉及功能板块"}`, "");
    for (const m of changedModules.slice(0, 12)) {
      const desc = describeModuleSummary(m, locale);
      lines.push(`- **${m.name || m.id}** (\`${m.change}\`)${desc ? ` — ${desc}` : ""}`);
    }
  }
  if (changedFiles.length) {
    lines.push("", `## ${en ? "Changed Source Files" : "改动源码文件"}`, "");
    for (const f of changedFiles.slice(0, 25)) {
      const desc = describeFileSummary(f, locale);
      lines.push(`- \`${f.path}\` (${f.change})${desc ? ` — ${desc}` : ""}`);
    }
    if (changedFiles.length > 25) {
      lines.push(`- … ${en ? `and ${changedFiles.length - 25} more files` : `其余 ${changedFiles.length - 25} 个文件`}`);
    }
  }
  if (turn?.flows?.length) {
    lines.push("", `## ${en ? "Key Flows" : "关键执行链路"}`, "");
    for (const flow of turn.flows.slice(0, 6)) {
      const steps = (flow.steps || []).map(st => st.label || st.path).filter(Boolean).join(" → ");
      lines.push(`- **${flow.title || flow.id}**${steps ? `: ${steps}` : ""}`);
    }
  }
  if (risks.length) {
    lines.push("", `## ${en ? "Risks & Checkpoints" : "架构风险与审查点"}`, "");
    for (const r of risks.slice(0, 12)) {
      const loc = r.path ? `\`${r.path}\`` : (r.symbol || r.moduleId || "");
      const msg = r.note || r.message || r.kind || "";
      lines.push(`- [${r.severity || r.kind || "info"}] ${loc}${loc && msg ? " — " : ""}${msg}`);
    }
  }
  return lines.join("\n") + "\n";
}

function scopeDisplayTitle(payload, locale = "zh") {
  const en = locale === "en";
  const scope = payload?.activeScope || payload?.timeline?.activeScope || "working";
  const tl = payload?.timeline;
  if (scope === "master") return en ? "Compare local master" : "对比本地 master";
  if (scope === "baseline") {
    const cnt = payload?.overview?.impact?.changedFileCount ?? 0;
    const rawTitle = tl?.baseline?.title;
    const bTitle = rawTitle && (!en || !/[\u4e00-\u9fff]/.test(rawTitle)) ? rawTitle : (en ? "Pinned Baseline" : "已封存基线");
    return cnt > 0
      ? (en ? `📌 ${bTitle} (+${cnt} changed)` : `📌 ${bTitle} (+${cnt} 改动)`)
      : (en ? `📌 ${bTitle} (Clean)` : `📌 ${bTitle} (干净起点)`);
  }
  if (scope === "unrecorded") return en ? "Unrecorded working edits" : "未归档工作区改动";
  if (scope === "working") {
    if (payload?.overview?.changeMap?.available === false)
      return en ? "Workspace (no comparison base)" : "工作区（暂无对比基线）";
    const cnt = payload?.overview?.impact?.changedFileCount ?? 0;
    return cnt > 0
      ? (en ? `Working Tree (HEAD → Now · ${cnt})` : `工作区改动 (HEAD → 当前 · ${cnt})`)
      : (en ? "Working Tree (Clean)" : "工作区总览 (无未提交改动)");
  }
  if (scope.startsWith("repo:")) {
    const row = tl?.repositoryTurns?.find(t => t.scopeId === scope);
    return row ? "#" + row.seq + " · " + row.checkout + " · " + row.title
      : payload?.overview?.turn?.title || (en ? "Saved turn" : "封存轮次");
  }
  if (scope.startsWith("turn:") && tl?.batches) {
    const id = scope.slice(5);
    for (const batch of tl.batches) {
      const hit = batch.turns.find(t => t.id === id);
      if (hit) return `#${hit.seq} ${hit.title}`;
    }
  }
  if (scope.startsWith("topic:") && tl?.batches) {
    const id = scope.slice(6);
    const batch = tl.batches.find(b => b.id === id);
    if (batch) return en ? `Batch · ${batch.title} (${batch.turnCount} turns)` : `批次 · ${batch.title} (${batch.turnCount} 轮)`;
  }
  const retained = tl?.retainedScopes?.find(item => item.id === scope);
  if (retained) return retainedScopeTitle(retained, locale);
  return payload?.overview?.turn?.title || scope;
}

/* =====================================================================
   Deterministic Left-to-Right DAG Column Layouter & Wire Router
   ===================================================================== */
function computeLeftToRightColumns(items, edges, { maxCols = 4, maxPerCol = 6, respectHint = false } = {}) {
  if (!items.length) return [];
  const itemMap = new Map(items.map(it => [it.id, it]));
  const ids = items.map(it => it.id);

  // 1. Greedy feedback-arc removal (heaviest edges first) -> guaranteed cycle-free L->R DAG.
  const dagOut = new Map(ids.map(id => [id, []]));
  const dagIn = new Map(ids.map(id => [id, []]));
  const canReach = (start, goal) => {
    if (start === goal) return true;
    const seen = new Set([start]);
    const stack = [start];
    while (stack.length) {
      const cur = stack.pop();
      for (const nxt of dagOut.get(cur) || []) {
        if (nxt === goal) return true;
        if (!seen.has(nxt)) { seen.add(nxt); stack.push(nxt); }
      }
    }
    return false;
  };

  const validEdges = edges
    .filter(e => e.from !== e.to && itemMap.has(e.from) && itemMap.has(e.to))
    .slice()
    .sort((a, b) => (b.weight || 1) - (a.weight || 1) || a.from.localeCompare(b.from) || a.to.localeCompare(b.to));

  const seenPair = new Set();
  for (const e of validEdges) {
    const pk = `${e.from}->${e.to}`;
    if (seenPair.has(pk)) continue;
    seenPair.add(pk);
    if (!canReach(e.to, e.from)) {
      dagOut.get(e.from).push(e.to);
      dagIn.get(e.to).push(e.from);
    }
  }

  // 2. Longest-path rank assignment (respecting semantic layer hints when enabled).
  const rank = new Map();
  for (const it of items) {
    rank.set(it.id, respectHint && Number.isFinite(it.hintCol) ? it.hintCol : 0);
  }
  for (let pass = 0; pass < items.length; pass++) {
    let changed = false;
    for (const u of ids) {
      const ru = rank.get(u);
      for (const v of dagOut.get(u)) {
        if (rank.get(v) < ru + 1) {
          rank.set(v, ru + 1);
          changed = true;
        }
      }
    }
    if (!changed) break;
  }

  // 3. Compress rank gaps cleanly to 0..R-1.
  const distinctRanks = [...new Set(rank.values())].sort((a, b) => a - b);
  const rankIdx = new Map(distinctRanks.map((r, i) => [r, i]));
  const colCount = Math.min(maxCols, Math.max(1, distinctRanks.length));
  const rawCols = Array.from({ length: colCount }, () => []);

  for (const it of items) {
    const ri = rankIdx.get(rank.get(it.id)) || 0;
    const c = distinctRanks.length <= maxCols
      ? ri
      : Math.min(colCount - 1, Math.floor((ri * colCount) / distinctRanks.length));
    rawCols[c].push(it);
  }

  // 4. Split overly tall columns cleanly into balanced adjacent sub-columns for landscape clarity.
  const columns = [];
  for (const col of rawCols) {
    if (!col.length) continue;
    if (col.length <= maxPerCol) {
      columns.push(col);
    } else {
      const splits = Math.ceil(col.length / maxPerCol);
      const chunk = Math.ceil(col.length / splits);
      for (let i = 0; i < col.length; i += chunk) {
        columns.push(col.slice(i, i + chunk));
      }
    }
  }

  // 5. Barycenter vertical ordering (2 sweeps L->R and R->L) to minimize wire crossings!
  const posMap = new Map();
  const refreshPos = () => {
    posMap.clear();
    columns.forEach((col, ci) => col.forEach((it, ri) => posMap.set(it.id, { ci, ri })));
  };
  for (const col of columns) {
    col.sort((a, b) => (b.sortWeight || 0) - (a.sortWeight || 0) || a.id.localeCompare(b.id));
  }
  refreshPos();

  const neighbors = new Map(ids.map(id => [id, new Set()]));
  for (const e of validEdges) {
    neighbors.get(e.from).add(e.to);
    neighbors.get(e.to).add(e.from);
  }

  for (let sweep = 0; sweep < 2; sweep++) {
    for (let ci = 1; ci < columns.length; ci++) {
      columns[ci].sort((a, b) => {
        const score = id => {
          const prevs = [...neighbors.get(id)].map(n => posMap.get(n)).filter(p => p && p.ci < ci);
          return prevs.length ? prevs.reduce((s, p) => s + p.ri, 0) / prevs.length : posMap.get(id).ri;
        };
        return score(a.id) - score(b.id) || (b.sortWeight || 0) - (a.sortWeight || 0) || a.id.localeCompare(b.id);
      });
      refreshPos();
    }
    for (let ci = columns.length - 2; ci >= 0; ci--) {
      columns[ci].sort((a, b) => {
        const score = id => {
          const nexts = [...neighbors.get(id)].map(n => posMap.get(n)).filter(p => p && p.ci > ci);
          return nexts.length ? nexts.reduce((s, p) => s + p.ri, 0) / nexts.length : posMap.get(id).ri;
        };
        return score(a.id) - score(b.id) || (b.sortWeight || 0) - (a.sortWeight || 0) || a.id.localeCompare(b.id);
      });
      refreshPos();
    }
  }

  return columns;
}

function bezierHorizontal(sx, sy, tx, ty) {
  const dist = Math.abs(tx - sx);
  const dx = clamp(dist * 0.45, 32, 96);
  const dir = tx >= sx ? 1 : -1;
  const c1x = sx + dir * dx;
  const c2x = tx - dir * dx;
  return {
    d: `M ${sx} ${sy} C ${c1x} ${sy}, ${c2x} ${ty}, ${tx} ${ty}`,
    labelX: (sx + tx) / 2,
    labelY: (sy + ty) / 2,
  };
}

function routeSchematicEdge(srcBox, dstBox, counters, { corridorTop, corridorBottom }) {
  const sx = srcBox.x + srcBox.w;
  const sy = srcBox.y + srcBox.h / 2;
  const tx = dstBox.x;
  const ty = dstBox.y + dstBox.h / 2;

  // Adjacent forward Left -> Right (the primary calm schematic highway!)
  if (dstBox.col === srcBox.col + 1) {
    return bezierHorizontal(sx, sy, tx, ty);
  }

  // Same-column vertical link -> loop cleanly inside the open right gutter so it NEVER crosses text.
  if (dstBox.col === srcBox.col) {
    const idx = counters.same++;
    const gx = srcBox.x + srcBox.w + 26 + (idx % 3) * 14;
    const rx = dstBox.x + dstBox.w;
    return {
      d: `M ${sx} ${sy} C ${gx} ${sy}, ${gx} ${ty}, ${rx} ${ty}`,
      labelX: gx + 4,
      labelY: (sy + ty) / 2,
    };
  }

  // Multi-column forward skip -> arch cleanly through top or bottom clearance corridor.
  if (dstBox.col > srcBox.col + 1) {
    const idx = counters.skip++;
    const useTop = idx % 2 === 0;
    const lane = Math.floor(idx / 2) % 3;
    const archY = useTop ? Math.max(18, corridorTop - 22 - lane * 18) : corridorBottom + 22 + lane * 18;
    const x1 = sx + 40;
    const x2 = tx - 40;
    return {
      d: `M ${sx} ${sy} C ${sx + 26} ${sy}, ${sx + 16} ${archY}, ${x1} ${archY} L ${x2} ${archY} C ${tx - 16} ${archY}, ${tx - 26} ${ty}, ${tx} ${ty}`,
      labelX: (x1 + x2) / 2,
      labelY: archY,
    };
  }

  // Backward feedback / cycle edge -> route gently beneath the bottom corridor!
  const idx = counters.back++;
  const archY = corridorBottom + 30 + (idx % 4) * 18;
  const x1 = sx + 26;
  const x2 = tx - 26;
  return {
    d: `M ${sx} ${sy} C ${x1 + 14} ${sy}, ${x1 + 14} ${archY}, ${x1 - 12} ${archY} L ${x2 + 12} ${archY} C ${x2 - 14} ${archY}, ${x2 - 14} ${ty}, ${tx} ${ty}`,
    labelX: (sx + tx) / 2,
    labelY: archY,
    isFeedback: true,
  };
}

function computeEdgeStroke(calls = 0, imports = 0, { base = 1.15, max = 4.0, isTrunk = false } = {}) {
  const vol = Math.max(0, Number(calls) || 0) + Math.max(0, Number(imports) || 0) * 0.35;
  const score = Math.log10(Math.max(1, vol));
  const width = Number(clamp((isTrunk ? base + 0.3 : base) + score * 0.88, base, max).toFixed(2));
  const tier = vol >= 80 ? "is-weight-heavy" : vol >= 12 ? "is-weight-med" : "is-weight-light";
  return { width, tier };
}

function placeEdgeLabel(x, y, text, obstacles, placedLabels) {
  if (!text) return { x, y };
  const estW = clamp(text.length * 10 + 22, 52, 148);
  const estH = 22;
  const rectAt = (cx, cy) => ({ x: cx - estW / 2, y: cy - estH / 2, w: estW, h: estH });
  const overlaps = (a, b, pad = 4) =>
    a.x < b.x + b.w + pad && a.x + a.w + pad > b.x && a.y < b.y + b.h + pad && a.y + a.h + pad > b.y;
  const collides = (cx, cy) => {
    const r = rectAt(cx, cy);
    for (const ob of obstacles) if (overlaps(r, ob, 4)) return true;
    for (const pl of placedLabels) if (overlaps(r, pl, 4)) return true;
    return false;
  };
  const candidates = [
    [0, 0], [0, -24], [0, 24], [0, -44], [0, 44],
    [-42, 0], [42, 0], [-42, -24], [42, -24], [-42, 24], [42, 24],
    [0, -64], [0, 64],
  ];
  let bestX = x;
  let bestY = Math.max(14, y);
  for (const [dx, dy] of candidates) {
    const cx = x + dx;
    const cy = Math.max(14, y + dy);
    if (!collides(cx, cy)) {
      bestX = cx;
      bestY = cy;
      break;
    }
  }
  placedLabels.push(rectAt(bestX, bestY));
  return { x: bestX, y: bestY };
}

export function mountAtlasViewer(options) {
  const {
    root,
    css,
    theme,
    locale,
    loadSymbols,
    loadFileSymbols,
    searchGraph,
    loadSource,
    onOpenExternalSource,
    loadDiff,
    loadSymbolDiff,
    onSelectScope,
    onSelectFile,
    onPinBaseline,
    onRefresh,
    onAnnotate,
    onToggleDisplayMode,
    onDispatchAgent,
    onLocaleChange,
    hideBrand,
    onLayoutChange,
  } = options || {};
  if (!root) throw new Error("mountAtlasViewer requires a root element or ShadowRoot.");

  const doc = root.ownerDocument || (typeof document !== "undefined" ? document : null);
  if (!doc) throw new Error("Document unavailable.");

  let currentLocale = normalizeAtlasLocale(locale || doc.defaultView?.navigator?.language || "zh");
  let userPinnedLocale = false;
  const bi = (zh, en) => (currentLocale === "en" ? en : zh);
  function relationLabel(rel, compact = false) {
    if (!rel?.label) return "";
    const text = rel.labelStale ? bi("待更新", "Stale") + " · " + rel.label : rel.label;
    return compact && text.length > 16 ? text.slice(0, 15) + "…" : text;
  }
  const langTargetPhrase = () => (currentLocale === "en" ? "in English" : "in my conversation language");

  clearNode(root);
  if (css) {
    const style = doc.createElement("style");
    style.textContent = css;
    root.append(style);
  }

  // ---------------- State ----------------
  let payload = null;
  let activeScope = "";
  let progressState = null;
  let symbolsData = null;
  let symbolsPromise = null;
  let symbolsByPath = new Map();
  let symbolsById = new Map();
  let destroyed = false;
  let activeAbort = null;

  const sourceCache = new Map();
  const diffCache = new Map();
  const symDiffCache = new Map();
  const fileSymbolsCache = new Map();
  const fileSymbolsPending = new Map();
  const serverSearchCache = new Map();
  let searchTimer = 0;

  // A revision identifies a fetch. The user's viewpoint belongs to the board
  // and its object within the selected checkout, even after a fresh fetch.
  const cameras = new Map();
  let activeBoardKey = "";
  const hostCaps = { canDispatchAgent: false, canDispatchBackground: false };

  const state = {
    mode: "arch", // "flow" | "arch"
    level: "4d",  // "4d" | "3d" | "2d" | "1d"
    moduleId: null,
    submoduleId: null,
    filePath: null,
    history: [],
    historyIdx: -1,
    onlyChanged: false,
    expandedTrays: new Set(),
    expandedClasses: new Set(),
    expanded1DLimits: new Map(),
    // Selection / focus:
    selected: null, // { kind: "module"|"submodule"|"file"|"symbol"|"edge"|"portal"|"step", id, data }
    // 1D Cross-Dimension Traceback state:
    tbDir: "in", // "in" | "out"
    tbExpanded: new Set(), // keys like "4d:<mod>", "3d:<mod>:<subId>", "2d:<path>"
    tbPreviewSym: null,
    // Flow view state:
    flowModuleFilter: "",
    selectedFlowIdx: 0,
    selectedStepIdx: 0,
    codeTab: "symbolDiff", // "symbolDiff" | "diff" | "source"
    // Popovers:
    scopeOpen: false,
    repoOpen: false,
    searchOpen: false,
    aiMenuOpen: false,
    searchQuery: "",
    searchFilter: "all",
  };

  // ---------------- Shell DOM ----------------
  let currentTheme = theme === "light" ? "light" : "dark";
  let userPinnedTheme = false;
  const shell = h(doc, "div", {
    class: "av-shell",
    dataset: { theme: currentTheme, locale: currentLocale, ...(hideBrand ? { hideBrand: "1" } : {}) },
  });
  if (!root.host && doc.documentElement?.dataset) {
    doc.documentElement.dataset.atlasTheme = currentTheme;
    doc.documentElement.dataset.atlasLocale = currentLocale;
  }

  const titleEl = h(doc, "span", { class: "av-title", text: bi("Atlas 图谱", "Modot Atlas") });
  const flowCountEl = h(doc, "span", { class: "av-mode-count" });
  flowCountEl.style.display = "none";
  const modeFlowLabelEl = h(doc, "span", { text: bi("改动流程", "Change Flow") });

  const modeFlowBtn = h(doc, "button", {
    type: "button",
    class: "av-mode-btn",
    dataset: { atlasMode: "flow" },
    onClick: openChanges,
  }, modeFlowLabelEl, flowCountEl);

  const modeArchBtn = h(doc, "button", {
    type: "button",
    class: "av-mode-btn is-active",
    dataset: { atlasMode: "arch" },
    onClick: () => switchMode("arch"),
  }, bi("架构总览", "Architecture"));

  const scopeDot = h(doc, "span", { class: "av-dot av-dot-local" });
  const scopeText = h(doc, "span", { class: "av-scope-label", text: bi("工作区", "Workspace") });
  const scopeBtn = h(doc, "button", {
    type: "button",
    class: "av-scope-btn",
    dataset: { atlasScopeBtn: "1" },
    onClick: ev => {
      ev.stopPropagation();
      state.repoOpen = false;
      state.scopeOpen = !state.scopeOpen;
      state.searchOpen = false;
      renderPopovers();
    },
  }, scopeDot, scopeText, h(doc, "span", { text: "▾" }));
  const scopePopover = h(doc, "div", { class: "av-scope-popover", dataset: { atlasScopePopover: "1" } });
  const scopeWrap = h(doc, "div", { class: "av-scope-wrap" }, scopeBtn, scopePopover);
  const repoPanel = h(doc, "section", { class: "av-repo-panel", role: "dialog",
    dataset: { atlasRepoList: 1 } });
  const repoBtn = h(doc, "button", { type: "button", class: "av-chip-btn av-repo-btn",
    dataset: { atlasRepoTimeline: 1 }, onClick: ev => {
      ev.stopPropagation();
      state.repoOpen = !state.repoOpen;
      state.scopeOpen = state.searchOpen = false;
      renderPopovers();
    } });
  const repoBack = h(doc, "button", { type: "button", class: "av-chip-btn av-repo-back",
    dataset: { atlasRepoReturn: 1 }, onClick: () => openRecordedScope("working") });
  repoBtn.style.display = repoBack.style.display = "none";

  const searchInput = h(doc, "input", {
    type: "search",
    class: "av-search-input",
    placeholder: bi("搜索板块 / 文件 / 符号  /", "Search modules / files / symbols  /"),
    dataset: { atlasSearch: "1" },
  });
  const searchChips = h(doc, "div", { class: "av-search-chips" });
  const searchList = h(doc, "div", { class: "av-search-list" });
  const searchPopover = h(doc, "div", { class: "av-search-popover" }, searchChips, searchList);
  const searchWrap = h(doc, "div", { class: "av-search-wrap" }, searchInput, searchPopover);

  const refreshBtn = h(doc, "button", {
    type: "button",
    class: "av-icon-btn",
    text: bi("刷新", "Refresh"),
    dataset: { atlasRefresh: "1" },
    onClick: () => { if (onRefresh) void onRefresh(); },
  });
  const localeBtn = h(doc, "button", {
    type: "button",
    class: "av-icon-btn",
    text: currentLocale === "en" ? "中" : "EN",
    title: currentLocale === "en" ? "切换为中文" : "Switch to English",
    "aria-label": currentLocale === "en" ? "切换为中文" : "Switch UI language to English",
    dataset: { atlasLocaleToggle: "1" },
    onClick: () => {
      userPinnedLocale = true;
      setLocale(currentLocale === "en" ? "zh" : "en");
    },
  });
  const themeBtn = h(doc, "button", {
    type: "button",
    class: "av-icon-btn",
    text: currentTheme === "light" ? "☾" : "☀",
    title: bi("切换浅色/深色主题", "Toggle Light/Dark theme"),
    "aria-label": bi("切换浅色或深色主题", "Toggle Light or Dark theme"),
    dataset: { atlasThemeToggle: "1" },
    onClick: () => {
      userPinnedTheme = true;
      setTheme(currentTheme === "dark" ? "light" : "dark");
    },
  });
  const displayModeBtn = h(doc, "button", {
    type: "button",
    class: "av-icon-btn",
    dataset: { atlasDisplayMode: "1" },
    onClick: () => { if (onToggleDisplayMode) void onToggleDisplayMode(); },
  });
  displayModeBtn.style.display = "none";

  const header = h(
    doc, "header", { class: "av-header" },
    h(doc, "div", { class: "av-brand" }, h(doc, "span", { class: "av-mark", text: "A" }), titleEl),
    h(doc, "div", { class: "av-mode-tabs" }, modeFlowBtn, modeArchBtn),
    scopeWrap, repoBtn, repoBack, repoPanel,
    h(doc, "div", { class: "av-spacer" }),
    searchWrap,
    refreshBtn,
    localeBtn,
    themeBtn,
    displayModeBtn,
  );

  const subBarSlot = h(doc, "div", { style: "display:flex;align-items:center;gap:8px;flex-wrap:wrap;flex:1;min-width:0;" });
  const statusEl = h(doc, "span", { class: "av-status-msg" });
  const subBar = h(doc, "div", { class: "av-subbar", dataset: { atlasSubbar: "1" } }, subBarSlot, statusEl);
  const updateBanner = h(doc, "div", { class: "av-update-banner", dataset: { atlasUpdateNotice: "1" } });

  function syncSubBarVisibility() {
    const visible = subBarSlot.childNodes.length > 0 || Boolean(statusEl.textContent);
    subBar.classList.toggle("is-visible", visible);
  }

  const topProgressFill = h(doc, "div", { class: "av-top-progress-fill" });
  const topProgressBar = h(doc, "div", { class: "av-top-progress", dataset: { atlasTopProgress: "1" } }, topProgressFill);

  const stage = h(doc, "main", { class: "av-stage" });
  const inspector = h(doc, "aside", { class: "av-inspector", dataset: { atlasInspector: "1" } });
  const body = h(doc, "div", { class: "av-body" }, stage, inspector);

  // ---------------- 可拖拽 / 可切换停靠方向的详情面板布局状态 ----------------
  const LAYOUT_STORAGE_KEY = "modot_atlas_inspector_layout_v1";
  const layoutState = {
    pinnedDock: null, // null（按窗口宽度自动切换） | "right" | "bottom" | "float"
    rightWidth: 390,
    bottomHeight: 280,
  };
  try {
    const rawLayout = doc.defaultView?.localStorage?.getItem(LAYOUT_STORAGE_KEY);
    if (rawLayout) {
      const parsed = JSON.parse(rawLayout);
      if (parsed && typeof parsed === "object") {
        if (parsed.pinnedDock === "right" || parsed.pinnedDock === "bottom" || parsed.pinnedDock === "float") {
          layoutState.pinnedDock = parsed.pinnedDock;
        }
        if (typeof parsed.rightWidth === "number" && Number.isFinite(parsed.rightWidth)) {
          layoutState.rightWidth = Math.round(clamp(parsed.rightWidth, 260, 860));
        }
        if (typeof parsed.bottomHeight === "number" && Number.isFinite(parsed.bottomHeight)) {
          layoutState.bottomHeight = Math.round(clamp(parsed.bottomHeight, 170, 640));
        }
      }
    }
  } catch { /* ignore storage errors in restricted hosts */ }

  function saveLayoutState() {
    try {
      doc.defaultView?.localStorage?.setItem(LAYOUT_STORAGE_KEY, JSON.stringify(layoutState));
    } catch { /* ignore */ }
  }

  function effectiveDock() {
    if (layoutState.pinnedDock) return layoutState.pinnedDock;
    const width = body.clientWidth || shell.clientWidth || 1200;
    if (width < 640) return "float";
    if (width < 980) return "bottom";
    return "right";
  }

  let lastNotifiedLayout = "";
  function syncInspectorLayout() {
    const dock = effectiveDock();
    const open = inspector.classList.contains("is-open");
    body.dataset.inspectorDock = dock;
    inspector.dataset.dock = dock;
    const bodyW = body.clientWidth || shell.clientWidth || 1200;
    const bodyH = body.clientHeight || shell.clientHeight || 720;
    const clampedW = Math.round(clamp(layoutState.rightWidth, 260, Math.max(280, Math.floor(bodyW * 0.68))));
    const clampedH = Math.round(clamp(layoutState.bottomHeight, 170, Math.max(180, Math.floor(bodyH * 0.68))));
    if (inspector.style?.setProperty) {
      inspector.style.setProperty("--av-ins-width", `${clampedW}px`);
      inspector.style.setProperty("--av-ins-height", `${clampedH}px`);
    } else if (inspector.style) {
      inspector.style["--av-ins-width"] = `${clampedW}px`;
      inspector.style["--av-ins-height"] = `${clampedH}px`;
    }
    if (typeof onLayoutChange === "function") {
      const width = open && dock === "right" ? clampedW : 0;
      const height = open && dock === "bottom" ? clampedH : 0;
      const sig = `${open}:${dock}:${width}:${height}`;
      if (sig !== lastNotifiedLayout) {
        lastNotifiedLayout = sig;
        onLayoutChange({ inspectorOpen: open, dock, width, height });
      }
    }
  }

  let dragResizeCleanup = null;
  function createInspectorResizer() {
    const handle = h(doc, "div", {
      class: "av-ins-resizer",
      title: bi("拖拽调整详情面板尺寸，双击恢复默认", "Drag to resize inspector, double-click to reset"),
      dataset: { atlasInspectorResizer: "1" },
    });
    handle.addEventListener("dblclick", ev => {
      ev.preventDefault();
      ev.stopPropagation();
      if (effectiveDock() === "bottom") layoutState.bottomHeight = 280;
      else layoutState.rightWidth = 390;
      saveLayoutState();
      syncInspectorLayout();
    });
    handle.addEventListener("pointerdown", ev => {
      if (ev.button !== 0) return;
      ev.preventDefault();
      ev.stopPropagation();
      const dock = effectiveDock();
      const startX = ev.clientX;
      const startY = ev.clientY;
      const startW = inspector.getBoundingClientRect?.().width || layoutState.rightWidth;
      const startH = inspector.getBoundingClientRect?.().height || layoutState.bottomHeight;
      handle.classList.add("is-dragging");
      const onMove = moveEv => {
        const bodyW = body.clientWidth || shell.clientWidth || 1200;
        const bodyH = body.clientHeight || shell.clientHeight || 720;
        if (dock === "bottom") {
          const nextH = clamp(startH + (startY - moveEv.clientY), 170, Math.max(180, Math.floor(bodyH * 0.68)));
          layoutState.bottomHeight = Math.round(nextH);
        } else {
          const nextW = clamp(startW + (startX - moveEv.clientX), 260, Math.max(280, Math.floor(bodyW * 0.68)));
          layoutState.rightWidth = Math.round(nextW);
        }
        syncInspectorLayout();
      };
      const stop = () => {
        handle.classList.remove("is-dragging");
        doc.removeEventListener("pointermove", onMove);
        doc.removeEventListener("pointerup", stop);
        doc.removeEventListener("pointercancel", stop);
        dragResizeCleanup = null;
        saveLayoutState();
      };
      if (dragResizeCleanup) dragResizeCleanup();
      dragResizeCleanup = stop;
      doc.addEventListener("pointermove", onMove);
      doc.addEventListener("pointerup", stop);
      doc.addEventListener("pointercancel", stop);
    });
    return handle;
  }

  let bodyResizeObserver = null;
  if (typeof ResizeObserver === "function") {
    bodyResizeObserver = new ResizeObserver(() => {
      if (!destroyed) syncInspectorLayout();
    });
    bodyResizeObserver.observe(body);
  }
  syncInspectorLayout();

  // Unified AI Annotate Dispatch / Copy Modal (supports 4D/3D/2D/1D dimension & single-node enrichment)
  const modalBackdrop = h(doc, "div", {
    class: "av-modal-backdrop",
    dataset: { atlasAnnotateModal: "1" },
    onClick: () => closeAnnotateModal(),
  });
  function closeAnnotateModal() {
    modalBackdrop.classList.remove("is-open");
    clearNode(modalBackdrop);
  }

  async function dispatchToAgent(prompt, target, title) {
    if (!onDispatchAgent) return false;
    setStatus(bi(
      `正在派发${target === "new" ? "后台" : "当前对话"} Agent 补全「${title}」…`,
      `Dispatching ${target === "new" ? "background" : "current-chat"} agent for "${title}"…`,
    ));
    try {
      const res = await onDispatchAgent(prompt, { target });
      if (res?.ok) {
        setStatus(
          target === "new"
            ? bi(
              `已派发后台 Agent 补全「${title}」，稍后点右上角「刷新」即可查看新标注。`,
              `Background agent dispatched for "${title}". Click Refresh once it completes.`,
            )
            : bi(
              `已将「${title}」补全任务发送到当前对话。`,
              `Sent "${title}" annotation prompt to the current chat.`,
            ),
        );
        return true;
      }
      setStatus(res?.error || bi("当前宿主不支持直接派发消息，请复制指令到对话中执行。", "This host does not support direct message dispatch. Please copy the prompt below."), "warn");
      return false;
    } catch (err) {
      setStatus(bi(`派发失败：${err?.message || "请改用下方复制指令"}`, `Dispatch failed: ${err?.message || "use Copy Prompt below"}`), "warn");
      return false;
    }
  }

  function openAnnotateModal({ title, subtitle, prompt }) {
    clearNode(modalBackdrop);
    const promptArea = h(doc, "textarea", {
      class: "av-prompt-box",
      readonly: true,
      rows: 6,
      onClick: ev => { ev.stopPropagation(); if (typeof promptArea.select === "function") promptArea.select(); },
    });
    promptArea.value = prompt;

    const copyLabel = bi("复制指令", "Copy Prompt");
    const copyBtn = h(doc, "button", {
      type: "button",
      class: hostCaps.canDispatchAgent ? "av-btn-ghost" : "av-btn-primary",
      dataset: { atlasAiPromptCopy: "1" },
      text: copyLabel,
    });

    const doCopy = async () => {
      let copied = false;
      try {
        if (typeof promptArea.focus === "function") promptArea.focus();
        if (typeof promptArea.select === "function") promptArea.select();
        if (typeof promptArea.setSelectionRange === "function") promptArea.setSelectionRange(0, prompt.length);
        if (typeof doc.execCommand === "function") copied = Boolean(doc.execCommand("copy"));
      } catch {
        copied = false;
      }
      if (!copied && typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
        try {
          await navigator.clipboard.writeText(prompt);
          copied = true;
        } catch {
          copied = false;
        }
      }
      if (copied) {
        copyBtn.textContent = bi("已复制 ✓", "Copied ✓");
        setStatus(bi("已复制 AI 补全指令，粘贴到任意对话发送给 Agent 即可。", "Prompt copied. Paste it into any agent chat to run."));
        setTimeout(() => { if (!destroyed) copyBtn.textContent = bi("复制指令", "Copy Prompt"); }, 1800);
      } else {
        copyBtn.textContent = bi("已全选，请按 Ctrl+C", "Selected — press Ctrl+C");
        setStatus(bi("当前视图沙箱限制自动剪贴板，已为你全选下方指令，直接按 Ctrl+C 复制。", "Clipboard access is restricted here. The prompt is selected—press Ctrl+C to copy."), "warn");
      }
    };
    copyBtn.addEventListener("click", ev => { ev.stopPropagation(); void doCopy(); });

    const actions = h(doc, "div", { class: "av-modal-actions" });
    if (hostCaps.canDispatchAgent && onDispatchAgent) {
      if (hostCaps.canDispatchBackground) {
        actions.append(
          h(doc, "button", {
            type: "button",
            class: "av-btn-violet",
            dataset: { atlasDispatchBg: "1" },
            text: bi("⚡ 后台 Agent 自动补全", "⚡ Run in Background Agent"),
            onClick: async ev => {
              ev.stopPropagation();
              const ok = await dispatchToAgent(prompt, "new", title);
              if (ok) closeAnnotateModal();
            },
          }),
        );
      }
      actions.append(
        h(doc, "button", {
          type: "button",
          class: hostCaps.canDispatchBackground ? "av-btn-primary" : "av-btn-violet",
          dataset: { atlasDispatchCur: "1" },
          text: bi("💬 发到当前对话补全", "💬 Send to Current Chat"),
          onClick: async ev => {
            ev.stopPropagation();
            const ok = await dispatchToAgent(prompt, "current", title);
            if (ok) closeAnnotateModal();
          },
        }),
      );
    }
    actions.append(
      copyBtn,
      h(doc, "button", {
        type: "button",
        class: "av-btn-ghost",
        text: bi("关闭", "Close"),
        onClick: ev => { ev.stopPropagation(); closeAnnotateModal(); },
      }),
    );

    const modal = h(doc, "div", { class: "av-modal", onClick: ev => ev.stopPropagation() },
      h(doc, "div", { class: "av-modal-head" },
        h(doc, "span", { class: "av-modal-title", text: `✨ ${title}` }),
        h(doc, "button", { type: "button", class: "av-ins-close", text: "×", onClick: () => closeAnnotateModal() }),
      ),
      subtitle ? h(doc, "div", { class: "av-modal-sub", text: subtitle }) : null,
      !hostCaps.canDispatchAgent
        ? h(doc, "div", {
          class: "av-modal-tip",
          text: bi(
            "提示：在任意对话右侧「+ → Atlas 图谱」侧边窗或对话卡片内打开时，可直接一键派发后台 Agent 自动执行；当前为全局独立页，请复制下方精准指令发给对话里的 Agent。",
            "Tip: When opened inside a chat pane or inline card, Atlas can dispatch an agent in one click. In this standalone global view, copy the prompt below and paste it into a chat.",
          ),
        })
        : null,
      promptArea,
      actions,
    );
    modalBackdrop.append(modal);
    modalBackdrop.classList.add("is-open");
    if (typeof promptArea.focus === "function") promptArea.focus();
    if (typeof promptArea.select === "function") promptArea.select();
  }

  async function annotateNative(target) {
    const fallback = bi("无法启动图谱标注", "Could not start annotation");
    try {
      const result = await onAnnotate(target);
      if (!result.ok) setStatus(result.error || fallback, "error");
    } catch (error) {
      setStatus(error?.message || fallback, "error");
    }
  }

  async function triggerSingleAnnotate(spec) {
    if (onAnnotate) {
      await annotateNative(spec.target);
      return;
    }
    if (hostCaps.canDispatchAgent && onDispatchAgent) {
      const preferredTarget = hostCaps.canDispatchBackground ? "new" : "current";
      const ok = await dispatchToAgent(spec.prompt, preferredTarget, spec.title);
      if (ok) return;
    }
    openAnnotateModal(spec);
  }

  function annotateTargetLabel() {
    const proj = payload?.projectName || "this repo";
    const meta = [];
    if (payload?.worktreePath) meta.push(`path: "${payload.worktreePath}"`);
    if (payload?.runId) meta.push(`runId: "${payload.runId}"`);
    return meta.length ? `"${proj}" (${meta.join(", ")})` : `"${proj}"`;
  }

  function annotateRunHint() {
    return payload?.runId ? ` (pass runId: "${payload.runId}")` : "";
  }

  function buildCurrentDimAnnotateSpec(data) {
    const targetLabel = annotateTargetLabel();
    const runHint = annotateRunHint();
    const langPhrase = langTargetPhrase();
    if (state.level === "4d") {
      const cov = data.annotationCoverage || { modulesAnnotated: 0, modulesTotal: 0, unannotatedModules: [], unannotatedRelations: [] };
      const mods = cov.unannotatedModules?.length
        ? cov.unannotatedModules
        : (data.modules || []).filter(m => m.layerId !== "layer:tests" && m.change !== "removed").map(m => m.id);
      const rels = cov.unannotatedRelations?.length
        ? cov.unannotatedRelations
        : (data.relations || []).filter(r => r.primary).map(r => `${r.from}->${r.to}`).slice(0, 12);
      const prompt = [
        `Use Atlas's atlas_annotate${runHint} (following the atlas-annotate skill) to annotate the Functional Layer (4D modules & relations) of ${targetLabel} ${langPhrase}:`,
        mods.length ? `- Functional modules (name, beginner-friendly summary, 2-4 capabilities): ${mods.join(", ")}` : "",
        rels.length ? `- Cross-module relations ("A relies on B to ..."): ${rels.join(", ")}` : "",
        `- Also provide readable Structural Layer (3D) submodule names/summaries for large modules when helpful.`,
      ].filter(Boolean).join("\n");
      return {
        dim: "4d",
        dimLabel: localizeLayer("4d", currentLocale),
        annotated: cov.modulesAnnotated || 0,
        total: cov.modulesTotal || mods.length,
        title: bi("补全功能层板块与关系", "Annotate Functional Layer (4D)"),
        subtitle: bi(
          `覆盖 ${mods.length} 个功能板块与 ${rels.length} 条跨板块关系（按你的对话语言写入缓存）。`,
          `Covers ${mods.length} modules and ${rels.length} cross-module relations (saved to shared cache).`,
        ),
        prompt,
      };
    }

    if (state.level === "3d") {
      const mod = findModule(state.moduleId);
      const subs = (data.submodules || []).filter(s => s.moduleId === state.moduleId);
      const done = subs.filter(s => s.annotationSource === "ai" && !s.stale).length;
      const missingSubs = subs.filter(s => s.annotationSource !== "ai" || s.stale);
      const targetSubs = missingSubs.length ? missingSubs : subs;
      const subRels = (data.submoduleRelations || []).filter(r => r.moduleId === state.moduleId && (!r.label || r.labelStale));
      const prompt = [
        `Use Atlas's atlas_annotate${runHint} to annotate the Structural Layer (3D submodules) inside "${state.moduleId}" (${mod?.name || state.moduleId}) of ${targetLabel} ${langPhrase}:`,
        `- Call atlas_annotate with targetType: "submodule", target: "${state.moduleId}" to give clear beginner-friendly names & summaries to: ${targetSubs.map(s => `${s.name} (${s.fileCount} files)`).join(", ")}`,
        subRels.length ? `- Also annotate intra-module structural relations ("A relies on B to ..."): ${subRels.slice(0, 10).map(r => `${r.from}->${r.to}`).join(", ")}` : "",
      ].filter(Boolean).join("\n");
      return {
        dim: "3d",
        dimLabel: localizeLayer("3d", currentLocale),
        annotated: done,
        total: subs.length,
        title: bi(`补全「${mod?.name || state.moduleId}」结构层子模块`, `Annotate Structural Layer of "${mod?.name || state.moduleId}"`),
        subtitle: bi(
          `当前板块下共 ${subs.length} 个子模块，已补 ${done}/${subs.length}（含内部协作关系）。`,
          `${subs.length} submodules in this module (${done}/${subs.length} annotated, including internal relations).`,
        ),
        prompt,
      };
    }

    if (state.level === "2d") {
      const mod = state.moduleId ? findModule(state.moduleId) : null;
      const sub = state.submoduleId ? findSubmodule(state.submoduleId) : null;
      const files = (data.files || []).filter(f => (state.submoduleId ? f.submoduleId === state.submoduleId : (!state.moduleId || f.moduleId === state.moduleId)));
      const fileSet = new Set(files.map(f => f.path));
      const done = files.filter(f => f.annotationSource === "ai" && !f.stale).length;
      const missing = files.filter(f => f.annotationSource !== "ai" || f.stale);
      const batch = (missing.length ? missing : files).slice(0, 25);
      const coreFileEdges = (data.fileEdges || [])
        .filter(e => fileSet.has(e.from) && fileSet.has(e.to) && (!e.label || e.labelStale))
        .slice()
        .sort((a, b) => (b.calls * 3 + b.imports) - (a.calls * 3 + a.imports))
        .slice(0, 10);
      const scopeName = sub?.name || mod?.name || payload?.projectName || "this repo";
      const prompt = [
        `Use Atlas's atlas_annotate${runHint} to annotate the Code Layer (2D files & key file relations) in "${scopeName}" of ${targetLabel} ${langPhrase}:`,
        `- Inspect these ${batch.length} files and call atlas_annotate with targetType: "file" (concise beginner-friendly summary for each):`,
        ...batch.map(f => `  - ${f.path}`),
        coreFileEdges.length ? `- Also describe these key intra-container file relations (targetType: "relation", "A relies on B to ..."):` : "",
        ...coreFileEdges.map(e => `  - ${e.from}->${e.to}${e.samples?.length ? ` (${e.samples.slice(0, 2).join(", ")})` : ""}`),
        files.length > 25 ? `- (Batch 1 of ${Math.ceil(files.length / 25)}; focus on the listed core files first.)` : "",
      ].filter(Boolean).join("\n");
      return {
        dim: "2d",
        dimLabel: localizeLayer("2d", currentLocale),
        annotated: done,
        total: files.length,
        title: bi(`补全「${scopeName}」代码层文件与关系`, `Annotate Code Layer of "${scopeName}"`),
        subtitle: bi(
          `当前容器共 ${files.length} 个文件（已补 ${done}/${files.length}）${coreFileEdges.length ? `，附带 ${coreFileEdges.length} 条核心文件协作关系` : ""}。`,
          `${files.length} files in this container (${done}/${files.length} annotated)${coreFileEdges.length ? `, plus ${coreFileEdges.length} core file edges` : ""}.`,
        ),
        prompt,
      };
    }

    // 1D: Function Layer (current file's functions/classes)
    const path = state.filePath || "";
    const fileSyms = symbolsByPath.get(path) || [];
    const done = fileSyms.filter(s => s.annotationSource === "ai" && !s.stale).length;
    const missing = fileSyms.filter(s => s.annotationSource !== "ai" || s.stale);
    const batch = (missing.length ? missing : fileSyms).slice(0, 30);
    const prompt = [
      `Use Atlas's atlas_annotate${runHint} to annotate the Function Layer (file & 1D symbols) of "${path}" in ${targetLabel} ${langPhrase}:`,
      `- Read "${path}" and batch-call atlas_annotate:`,
      `  1) targetType: "file", target: "${path}" (concise summary of this file's responsibility)`,
      batch.length ? `  2) targetType: "symbol" for these functions/classes (${batch.length} items):` : "",
      ...batch.map(s => `     - ${s.id}`),
    ].filter(Boolean).join("\n");
    return {
      dim: "1d",
      dimLabel: localizeLayer("1d", currentLocale),
      annotated: done,
      total: fileSyms.length,
      title: bi(`补全「${basename(path)}」函数层注释`, `Annotate Function Layer of "${basename(path)}"`),
      subtitle: bi(
        `当前文件共 ${fileSyms.length} 个函数/类，已补 ${done}/${fileSyms.length}（单条调用语义可点连线或溯源按需补全）。`,
        `${fileSyms.length} symbols in this file (${done}/${fileSyms.length} annotated). Click any edge or traceback item for call-level semantics.`,
      ),
      prompt,
    };
  }

  function buildFullRepoAnnotateSpec(data) {
    const targetLabel = annotateTargetLabel();
    const runHint = annotateRunHint();
    const langPhrase = langTargetPhrase();
    const allMods = (data.modules || []).filter(m => m.change !== "removed");
    const totalFiles = (data.files || []).length;
    const prompt = [
      `Follow the atlas-annotate-all skill to run a complete, resumable 4-layer Atlas annotation pass (Functional 4D → Structural 3D → Code 2D → Core Function 1D) for ${targetLabel} ${langPhrase}:`,
      `- Step 0: Call atlas_annotation_plan${runHint} with { "layer": "all", "includeTests": true, "symbolScope": "core", "onlyMissing": true, "limit": 80 } to get exact verified target IDs and per-module counts.`,
      `- Stage 1 (Functional 4D): Annotate all missing/stale modules (including test & helper modules) via targetType: "module" (name, beginner-friendly summary, 2-4 capabilities) and cross-module relations ("A relies on B to ...") via targetType: "relation".`,
      `- Stage 2 (Structural 3D): Annotate all missing/stale submodules (targetType: "submodule") and intra-module structural relations (targetType: "relation").`,
      `- Stage 3 & 4 (Code 2D + Core Function 1D): Annotate all files (targetType: "file"), key intra-container file relations (targetType: "relation"), and core exported/externally-referenced functions & core call relations (targetType: "symbol" & "relation") in incremental batches of 20-40 entries via atlas_annotate${runHint}. If remaining files > 40 and subagents are supported, partition by moduleId and run parallel workers.`,
      `- Final check: Call atlas_annotation_plan${runHint} with { "layer": "all", "includeTests": true, "symbolScope": "core", "onlyMissing": true, "limit": 1 } and report 4-layer completion progress.`,
    ].join("\n");
    return {
      dim: "all",
      dimLabel: bi("全仓四层", "All 4 Layers"),
      title: bi("全仓四层一键补全（功能层 → 函数层）", "Annotate Full Repo (4D → 1D)"),
      subtitle: bi(
        `覆盖全部 ${allMods.length} 个板块（含测试与辅助脚本）、${totalFiles} 个文件及核心函数与跨层关系；自动跳过已标注项，支持断点续跑。`,
        `Covers all ${allMods.length} modules (including tests), ${totalFiles} files, core symbols & relations. Skips already-annotated items and supports resuming.`,
      ),
      prompt,
    };
  }

  shell.append(header, topProgressBar, subBar, updateBanner, body, modalBackdrop);
  root.append(shell);

  // ---------------- Data Helpers ----------------
  function abortLoads() {
    if (activeAbort) activeAbort.abort();
    activeAbort = typeof AbortController !== "undefined" ? new AbortController() : null;
    return activeAbort ? activeAbort.signal : undefined;
  }

  function ensureSymbols() {
    if (symbolsData) return Promise.resolve(symbolsData);
    if (payload?.symbols) {
      indexSymbols(payload.symbols);
      return Promise.resolve(symbolsData);
    }
    if (!loadSymbols) return Promise.resolve({ nodes: [], internalEdges: [], externalEdges: [], blastRadius: [] });
    if (!symbolsPromise) {
      const sig = activeAbort ? activeAbort.signal : undefined;
      symbolsPromise = Promise.resolve(loadSymbols(sig))
        .then(data => {
          if (destroyed || sig?.aborted) return null;
          indexSymbols(data || { nodes: [], internalEdges: [], externalEdges: [], blastRadius: [] });
          return symbolsData;
        })
        .catch(() => null);
    }
    return symbolsPromise;
  }

  function getFileSymbolsSlice(path) {
    if (!path) return null;
    if (symbolsData) {
      return {
        nodes: symbolsByPath.get(path) || [],
        internalEdges: (symbolsData.internalEdges || []).filter(e => e.path === path),
        externalEdges: (symbolsData.externalEdges || []).filter(e => e.sourcePath === path || e.targetPath === path),
      };
    }
    return fileSymbolsCache.get(path) || null;
  }

  function ensureFileSymbols(path) {
    if (!path) return Promise.resolve({ nodes: [], internalEdges: [], externalEdges: [] });
    const existing = getFileSymbolsSlice(path);
    if (existing || fileSymbolsCache.has(path)) return Promise.resolve(existing);
    if (payload?.symbols) {
      indexSymbols(payload.symbols);
      return Promise.resolve(getFileSymbolsSlice(path));
    }
    if (!loadFileSymbols) {
      return ensureSymbols().then(data => data && getFileSymbolsSlice(path));
    }
    if (!fileSymbolsPending.has(path)) {
      const sig = activeAbort ? activeAbort.signal : undefined;
      const req = Promise.resolve(loadFileSymbols(path, sig))
        .then(slice => {
          if (sig?.aborted || fileSymbolsPending.get(path) !== req) return;
          const clean = {
            nodes: slice?.nodes || [],
            internalEdges: slice?.internalEdges || [],
            externalEdges: slice?.externalEdges || [],
          };
          fileSymbolsCache.set(path, clean);
          symbolsByPath.set(path, clean.nodes);
          for (const sym of clean.nodes) symbolsById.set(sym.id, sym);
          for (const peer of slice?.peerNodes || []) {
            if (!symbolsById.has(peer.id)) symbolsById.set(peer.id, peer);
          }
          fileSymbolsPending.delete(path);
          return clean;
        })
        .catch(() => {
          if (sig?.aborted || fileSymbolsPending.get(path) !== req) return;
          // A failed read is not an empty file. Retry with the next graph, not on each redraw.
          fileSymbolsCache.set(path, null);
          fileSymbolsPending.delete(path);
        });
      fileSymbolsPending.set(path, req);
    }
    return fileSymbolsPending.get(path);
  }

  function indexSymbols(data) {
    symbolsData = data;
    symbolsByPath = new Map();
    symbolsById = new Map();
    for (const sym of data?.nodes || []) {
      symbolsById.set(sym.id, sym);
      if (!symbolsByPath.has(sym.path)) symbolsByPath.set(sym.path, []);
      symbolsByPath.get(sym.path).push(sym);
    }
  }

  function ov() { return payload?.overview || null; }
  function findModule(id) { return ov()?.modules?.find(m => m.id === id) || null; }
  function findSubmodule(id) { return ov()?.submodules?.find(s => s.id === id) || null; }
  function findFile(path) { return ov()?.files?.find(f => f.path === path) || null; }
  function find4DRelation(from, to) { return ov()?.relations?.find(r => r.from === from && r.to === to) || null; }
  function find3DRelation(from, to) { return ov()?.submoduleRelations?.find(r => r.from === from && r.to === to) || null; }
  function findFileEdge(from, to) { return ov()?.fileEdges?.find(e => e.from === from && e.to === to) || null; }

  function isTestModule(modId) {
    const mod = findModule(modId);
    if (!mod) return false;
    const layer = (ov()?.layers || []).find(l => l.id === mod.layerId);
    return layer?.emphasis === "peripheral";
  }

  function pushArchNav(next) {
    const snap = {
      level: next.level,
      moduleId: next.moduleId ?? null,
      submoduleId: next.submoduleId ?? null,
      filePath: next.filePath ?? null,
    };
    state.history = state.history.slice(0, state.historyIdx + 1);
    state.history.push(snap);
    state.historyIdx = state.history.length - 1;
    applyArchCoord(snap);
  }

  function applyArchCoord(coord) {
    state.level = coord.level;
    state.moduleId = coord.moduleId;
    state.submoduleId = coord.submoduleId;
    state.filePath = coord.filePath;
    if (coord.filePath && !repositoryScope()) onSelectFile?.(coord.filePath);
    state.selected = null;
    state.tbExpanded.clear();
    state.tbPreviewSym = null;
    renderAll();
  }

  function goBack() {
    if (state.historyIdx <= 0) return;
    state.historyIdx -= 1;
    applyArchCoord(state.history[state.historyIdx]);
  }

  function goForward() {
    if (state.historyIdx >= state.history.length - 1) return;
    state.historyIdx += 1;
    applyArchCoord(state.history[state.historyIdx]);
  }

  function drillIntoModule(moduleId) {
    const mod = findModule(moduleId);
    if (!mod || mod.change === "removed") return;
    const subs = (ov()?.submodules || []).filter(s => s.moduleId === moduleId);
    if (subs.length > 0) {
      pushArchNav({ level: "3d", moduleId });
    } else {
      pushArchNav({ level: "2d", moduleId, submoduleId: null });
    }
  }

  function drillIntoSubmodule(moduleId, submoduleId) {
    pushArchNav({ level: "2d", moduleId, submoduleId });
  }

  function drillIntoFile(path, selectSymbolId = null) {
    const f = findFile(path);
    const mid = f?.moduleId || null;
    const sid = f?.submoduleId || null;
    state.mode = "arch";
    pushArchNav({ level: "1d", moduleId: mid, submoduleId: sid, filePath: path });
    void ensureFileSymbols(path).then(slice => {
      if (!slice || destroyed || state.filePath !== path) return;
      if (selectSymbolId && symbolsById.has(selectSymbolId)) {
        select1DSymbol(symbolsById.get(selectSymbolId));
      } else {
        renderAll();
      }
    });
  }

  function select1DSymbol(sym, preferredDir = null) {
    state.selected = { kind: "symbol", id: sym.id, data: sym };
    state.codeTab = sym.change !== "unchanged" ? "symbolDiff" : "source";
    state.tbExpanded.clear();
    state.tbPreviewSym = null;
    if (preferredDir) {
      state.tbDir = preferredDir;
    } else {
      const slice = getFileSymbolsSlice(sym.path);
      const extEdges = slice?.externalEdges || [];
      const extIn = extEdges.some(e => e.target === sym.id);
      const extOut = extEdges.some(e => e.source === sym.id);
      state.tbDir = extIn ? "in" : (extOut ? "out" : "in");
    }
    renderAll();
  }

  // A checkout without HEAD can still have a recorded before/after pair.
  // Never borrow a sibling checkout, or pick a task aggregate instead of a turn.
  function openChanges() {
    const timeline = payload?.timeline;
    if (activeScope === "working" && ov()?.changeMap?.available === false && onSelectScope && timeline) {
      let latest;
      let at = -Infinity;
      const consider = (id, time) => {
        const value = Date.parse(time);
        if (value > at) { latest = id; at = value; }
      };
      for (const batch of timeline.batches || []) {
        for (const turn of batch.turns) if (turn.changedCount > 0) consider("turn:" + turn.id, turn.createdAt);
      }
      for (const run of timeline.retainedScopes || []) {
        if (run.runId && run.hasChanges) consider(run.id, run.latestAt);
      }
      if (latest) return openRecordedScope(latest);
    }
    switchMode("flow");
  }

  function switchMode(nextMode) {
    // The walkthrough and local graph are drill-downs, not sticky tab choices.
    if (state.mode === nextMode && !(nextMode === "flow" && (mapView.reading || mapView.local))) return;
    if (nextMode === "flow") {
      mapView.reading = mapView.returnToMap = false;
      mapView.local = null;
    }
    if (nextMode === "arch" && state.mode === "flow" && ov()?.changeMap?.available) mapView.returnToMap = true;
    state.mode = nextMode;
    state.selected = null;
    renderAll();
  }

  function openFlowForModule(moduleId) {
    mapView = newMapView();
    state.flowModuleFilter = moduleId || "";
    state.selectedFlowIdx = 0;
    state.selectedStepIdx = 0;
    state.mode = "flow";
    state.selected = null;
    renderAll();
  }

  // ---------------- Popovers (Timeline Scope & Search) ----------------
  function renderPopovers() {
    repoPanel.classList.toggle("is-open", state.repoOpen);
    repoBtn.setAttribute("aria-expanded", String(state.repoOpen));
    if (state.repoOpen) renderRepositoryTimeline();
    else clearNode(repoPanel);
    scopePopover.classList.toggle("is-open", state.scopeOpen);
    searchPopover.classList.toggle("is-open", state.searchOpen);
    if (state.scopeOpen) renderScopeMenu();
    if (state.searchOpen) renderSearchPopover();
  }

  // Ledger timestamps describe saved turns. Workroom ranges carry separate
  // edit or run intervals, never the time a graph was opened or refreshed.
  function recordStamp(entry) {
    const format = value => {
      if (!value) return "";
      const d = new Date(value);
      if (!Number.isFinite(d.getTime())) return "";
      const two = n => String(n).padStart(2, "0");
      return d.getFullYear() + "-" + two(d.getMonth() + 1) + "-" + two(d.getDate()) + " "
        + two(d.getHours()) + ":" + two(d.getMinutes()) + ":" + two(d.getSeconds());
    };
    const start = format(entry?.firstAt);
    const end = format(entry?.createdAt || entry?.latestAt);
    if (!end) return "";
    if (!start || start === end) return end;
    return start + " – " + (start.slice(0, 10) === end.slice(0, 10) ? end.slice(11) : end);
  }

  function repositoryScope() {
    return activeScope.startsWith("repo:");
  }

  function localHistoryScope() {
    return activeScope.startsWith("run:") || activeScope.startsWith("turn:") || activeScope === "task";
  }

  // A repository turn is a view of another recorded checkout. Selecting it
  // changes the view only; the host still owns the original working tree.
  function openRecordedScope(scopeId) {
    state.repoOpen = false;
    state.scopeOpen = false;
    renderPopovers();
    if (scopeId !== payload?.activeScope) void onSelectScope?.(scopeId);
  }

  function renderRepositoryTimeline() {
    clearNode(repoPanel);
    const entries = payload.timeline.repositoryTurns;
    const current = payload.activeScope || payload.timeline.activeScope;
    const search = h(doc, "input", { type: "search", class: "av-search-input",
      placeholder: bi("搜时间、任务或工作树", "Find time, task or worktree"),
      "aria-label": bi("筛选轮次", "Filter turns"), dataset: { atlasRepoSearch: 1 } });
    const date = h(doc, "input", { type: "date", class: "av-search-input",
      "aria-label": bi("选择日期", "Filter by date"), dataset: { atlasRepoDate: 1 } });
    const items = h(doc, "div", { class: "av-repo-items", dataset: { atlasScroll: 1 } });
    const count = h(doc, "span", { class: "av-repo-count" });
    const reset = mapButton(bi("清除", "Clear"), () => {
      search.value = date.value = "";
      list();
    }, { atlasRepoClear: 1 });

    function list() {
      clearNode(items);
      const query = search.value.trim().toLowerCase();
      reset.disabled = !date.value && !query;
      let day = "", shown = 0;
      for (const entry of entries) {
        const stamp = recordStamp(entry);
        const calendar = stamp.slice(0, 10);
        if (date.value && calendar !== date.value) continue;
        const origin = entry.current ? bi("当前", "Current") : entry.label;
        const source = [entry.checkout, origin !== entry.checkout && origin].filter(Boolean).join(" · ");
        if (query && ![stamp, "#" + entry.seq, entry.title, source].join(" ").toLowerCase().includes(query)) continue;
        const section = calendar || bi("时间未记录", "Time unavailable");
        if (day !== section) {
          day = section;
          items.append(h(doc, "div", { class: "av-repo-day", text: day }));
        }
        const active = entry.scopeId === current;
        const files = bi(entry.changedCount + " 文件", entry.changedCount + " files");
        items.append(h(doc, "button", {
          type: "button", class: "av-repo-row" + (active ? " is-active" : ""),
          title: entry.title + "\n" + source, "aria-current": String(active),
          dataset: { atlasRepoTurn: entry.id, atlasScopeOption: entry.scopeId },
          onClick: () => openRecordedScope(entry.scopeId),
        },
          h(doc, "time", { text: stamp.slice(11) || "—", title: stamp }),
          h(doc, "span", { class: "av-repo-event" },
            h(doc, "strong", { text: entry.title }),
            h(doc, "span", { class: "av-repo-source", text: "#" + entry.seq + " · " + source })),
          h(doc, "span", { class: "av-repo-files", text: files }),
        ));
        shown++;
      }
      count.textContent = bi(shown + " 轮 · 按本机保存时间", shown + " turns · Saved at (local time)");
      if (!shown) items.append(h(doc, "p", { class: "av-repo-empty",
        text: bi("没找到匹配的轮次，换个日期或清除筛选。", "No matching turns. Try another date or clear filters.") }));
      items.scrollTop = 0;
    }

    search.addEventListener("input", list);
    date.addEventListener("input", list);
    date.addEventListener("change", list);
    repoPanel.append(
      h(doc, "div", { class: "av-repo-title" },
        h(doc, "strong", { text: bi("仓库时间轴", "Repository timeline") }), count,
        mapButton("×", () => { state.repoOpen = false; renderPopovers(); repoBtn.focus?.(); }, {},
          { "aria-label": bi("关闭时间轴", "Close timeline") })),
      h(doc, "div", { class: "av-repo-filters" }, search, date, reset), items);
    list();
  }

  function activeRecord() {
    const id = payload?.activeScope || payload?.timeline?.activeScope;
    if (id === "task" || id?.startsWith("run:")) {
      return payload?.timeline?.retainedScopes?.find(s => s.id === id);
    }
    if (recordStamp(ov()?.turn)) return ov().turn;
    const batches = payload?.timeline?.batches || [];
    const entry = id?.startsWith("turn:") ? batches.flatMap(b => b.turns).find(t => "turn:" + t.id === id)
      : id?.startsWith("topic:") ? batches.find(b => "topic:" + b.id === id) : null;
    return entry || payload?.timeline?.repositoryTurns?.find(t => t.scopeId === id);
  }

  function timeLabel(record, stamp) {
    if (!stamp) return record?.runId || record?.id === "task" ? bi("时间未记录", "Time not recorded") : "";
    if (record?.timeKind === "change") return bi("改动时间 ", "Edited ") + stamp;
    if (record?.timeKind === "run") return bi("运行时间 ", "Run time ") + stamp;
    return bi("记录于 ", "Saved ") + stamp;
  }

  function turnTime() {
    const record = activeRecord();
    const text = timeLabel(record, recordStamp(record));
    return text && h(doc, "time", { class: "av-record-time", text, dataset: { atlasTurnTime: 1 } });
  }

  function renderScopeMenu() {
    clearNode(scopePopover);
    if (!payload) return;
    const active = payload.activeScope || payload.timeline?.activeScope || "working";
    const tl = payload.timeline;

    const addOption = (scopeId, title, { kind, scale, sub, record, indent = false } = {}) => {
      const top = h(doc, "div", { class: "av-scope-item-top" });
      if (kind && localizeKind(kind, currentLocale)) {
        top.append(h(doc, "span", { class: `av-pill av-kind-${kind}`, text: localizeKind(kind, currentLocale) }));
      }
      top.append(h(doc, "span", { class: "av-scope-item-title", text: title }));
      if (scale) {
        top.append(h(doc, "span", { class: `av-pill av-scale-${scale}`, text: localizeScale(scale, null, currentLocale) }));
      }
      const btn = h(doc, "button", {
        type: "button",
        class: `av-scope-item${active === scopeId ? " is-active" : ""}${indent ? " av-scope-turn-child" : ""}`,
        dataset: { atlasScopeOption: scopeId },
        onClick: () => {
          state.scopeOpen = false;
          renderPopovers();
          if (onSelectScope && scopeId !== active) void onSelectScope(scopeId);
        },
      }, top);
      const stamp = recordStamp(record);
      if (sub || stamp) btn.append(h(doc, "div", { class: "av-scope-item-sub" },
        stamp && h(doc, "span", { class: "av-record-time", text: record.timeKind ? timeLabel(record, stamp) : stamp,
          title: bi("本地时间", "Local time") }),
        sub || ""));
      scopePopover.append(btn);
    };

    if (onPinBaseline && !repositoryScope()) {
      scopePopover.append(h(doc, "button", {
        type: "button",
        class: "av-scope-pin-btn",
        dataset: { atlasPinBaseline: "1" },
        onClick: () => {
          state.scopeOpen = false;
          renderPopovers();
          void onPinBaseline();
        },
      },
        h(doc, "span", { text: bi("📌 封存当前为干净基线", "📌 Pin Current State as Clean Baseline") }),
        h(doc, "span", { class: "av-scope-pin-sub", text: bi("不动 Git", "No Git commit") }),
      ));
    }

    if (tl?.baseline) {
      scopePopover.append(h(doc, "div", { class: "av-scope-sec", text: bi("Vibe 封存基线", "Pinned Baseline") }));
      const rawBaseTitle = tl.baseline.title;
      const baseTitle = rawBaseTitle && (currentLocale !== "en" || !/[\u4e00-\u9fff]/.test(rawBaseTitle))
        ? rawBaseTitle
        : bi("已封存基线", "Pinned Baseline");
      addOption("baseline", `📌 ${baseTitle}`, {
        sub: tl.hasSinceBaseline
          ? bi("查看自封存基线以来的全部变动", "View all edits since pinned baseline")
          : bi("当前与封存基线完全一致（0 改动）", "Matches pinned baseline (0 changes)"),
      });
    }

    if (tl?.hasUnrecorded && tl?.batches?.length) {
      scopePopover.append(h(doc, "div", { class: "av-scope-sec", text: bi("实时工作区", "Live Working Tree") }));
      addOption("unrecorded", bi("未归档工作区改动", "Unrecorded working edits"), {
        sub: bi("自上一轮记录以来的最新修改", "Edits made since the latest recorded turn"),
      });
    }

    if (tl?.batches?.length) {
      scopePopover.append(h(doc, "div", { class: "av-scope-sec", text: bi("Agent 改动批次与轮次", "Agent Batches & Turns") }));
      for (const batch of tl.batches) {
        if (batch.turnCount > 1) {
          addOption(`topic:${batch.id}`, bi(`批次 · ${batch.title}`, `Batch · ${batch.title}`), {
            record: batch,
            kind: batch.latestKind,
            scale: batch.scale,
            sub: bi(`合并 ${batch.turnCount} 轮 · 共 ${batch.changedCount} 文件变动`, `${batch.turnCount} turns · ${batch.changedCount} files changed`),
          });
        }
        for (const turn of batch.turns) {
          addOption(`turn:${turn.id}`, `#${turn.seq} ${turn.title}`, {
            record: turn,
            kind: turn.kind,
            scale: turn.scale,
            sub: bi(`${turn.changedCount} 文件变动`, `${turn.changedCount} file${turn.changedCount === 1 ? "" : "s"} changed`),
            indent: batch.turnCount > 1,
          });
        }
      }
    }

    if (payload.timelinePending) {
      scopePopover.append(h(doc, "div", { class: "av-scope-sec", text: bi("正在读取本机运行记录…", "Loading local run history…") }));
    }
    const visibleRetained = (tl?.retainedScopes || []).filter(s => s.hasChanges !== false || s.id === active);
    if (visibleRetained.length) {
      scopePopover.append(h(doc, "div", {
        class: "av-scope-sec",
        text: bi("保留运行", "Retained runs"),
      }));
      for (const scope of visibleRetained) {
        const fc = Number(scope.changedFileCount || 0);
        const filesHint = Array.isArray(scope.changedFiles) && scope.changedFiles.length
          ? scope.changedFiles.join(", ")
          : "";
        const sub = fc > 0
          ? bi(`改动 ${fc} 个文件${filesHint ? " · " + filesHint : ""}`, `${fc} file${fc === 1 ? "" : "s"} changed${filesHint ? " · " + filesHint : ""}`)
          : "";
        addOption(scope.id, retainedScopeTitle(scope, currentLocale), { record: scope, sub });
      }
    }

    scopePopover.append(h(doc, "div", { class: "av-scope-sec", text: bi("Git 对照基准", "Git Reference") }));
    if (tl?.hasGit === false || (active === "working" && ov()?.changeMap?.available === false)) {
      addOption("working", bi("当前工作区", "Current workspace"));
    } else addOption("working", bi("全部未提交改动 (HEAD → 当前)", "All uncommitted changes (HEAD → Now)"), {
      sub: tl
        ? bi(`工作区 ${tl.workingChangedCount} 个代码文件改动`, `${tl.workingChangedCount} modified source file${tl.workingChangedCount === 1 ? "" : "s"}`)
        : bi("当前工作区相对基线", "Current working tree vs baseline"),
    });
    if (tl?.canCompareMaster || payload.canCompareMaster) {
      addOption("master", bi("与本地 master 对比", "Compare with local master"), {
        sub: bi("当前工作区相对本地 master 提交", "Working tree vs local master commit"),
      });
    }
  }

  function showSearchFailure() {
    if (!searchList.querySelector("[data-atlas-search-result]")) clearNode(searchList);
    searchList.append(h(doc, "div", { class: "av-empty", text: bi(
      "无法读取符号，请刷新图谱后重试。", "Could not read symbols. Refresh the graph and try again.",
    ) }));
  }

  function renderSearchPopover() {
    if (searchTimer) { clearTimeout(searchTimer); searchTimer = 0; }
    clearNode(searchChips);
    const filterChoices = [
      ["all", bi("全部", "All")],
      ["changed", bi("仅改动", "Changed")],
      ["orphan", bi("孤立符号", "Orphans")],
    ];
    for (const [key, label] of filterChoices) {
      searchChips.append(h(doc, "button", {
        type: "button",
        class: `av-chip-btn${state.searchFilter === key ? " is-active" : ""}`,
        text: label,
        onClick: () => { state.searchFilter = key; renderSearchPopover(); },
      }));
    }

    clearNode(searchList);
    if (!ov()) return;
    const query = state.searchQuery.trim();
    const q = query.toLowerCase();
    const filter = state.searchFilter;
    const suggesting = !q && filter === "all";
    const results = [];

    if (state.searchFilter !== "orphan") {
      for (const m of ov().modules || []) {
        if (results.length >= 40) break;
        if (state.searchFilter === "changed" && m.change === "unchanged") continue;
        const sum = describeModuleSummary(m, currentLocale);
        const hay = `${m.id} ${m.name} ${m.summary} ${(m.capabilities || []).join(" ")}`.toLowerCase();
        if (!q || hay.includes(q)) {
          results.push({ tag: localizeLayerShort("4d", currentLocale), name: m.name, sub: sum || m.scope, go: () => { state.mode = "arch"; drillIntoModule(m.id); } });
        }
      }
      for (const s of ov().submodules || []) {
        if (results.length >= 40) break;
        if (state.searchFilter === "changed" && s.change === "unchanged") continue;
        const sum = describeSubmoduleSummary(s, currentLocale);
        const hay = `${s.name} ${s.moduleId} ${s.summary}`.toLowerCase();
        if (!q || hay.includes(q)) {
          results.push({ tag: localizeLayerShort("3d", currentLocale), name: `${s.moduleId} / ${s.name}`, sub: sum, go: () => { state.mode = "arch"; drillIntoSubmodule(s.moduleId, s.id); } });
        }
      }
      for (const f of ov().files || []) {
        if (results.length >= 40) break;
        if (state.searchFilter === "changed" && f.change === "unchanged") continue;
        const sum = describeFileSummary(f, currentLocale);
        const hay = `${f.path} ${f.summary} ${(f.facts || []).join(" ")}`.toLowerCase();
        if (!q || hay.includes(q)) {
          results.push({ tag: localizeLayerShort("2d", currentLocale), name: basename(f.path), sub: sum ? `${f.path} · ${sum}` : f.path, go: () => drillIntoFile(f.path) });
        }
      }
    }

    // 空搜索按原顺序展示板块、结构、文件和函数。总览填满列表时不用再读函数。
    const needsSymbols = !suggesting || results.length < 40;
    const cacheKey = `${state.searchFilter}\0${q}`;
    let failed = false;
    if (needsSymbols && !symbolsData && searchGraph) {
      const cached = serverSearchCache.get(cacheKey);
      failed = cached?.failed;
      if (cached?.results) {
        const rowTag = row => {
          if (row.kind === "module") return localizeLayerShort("4d", currentLocale);
          if (row.kind === "submodule") return localizeLayerShort("3d", currentLocale);
          if (row.kind === "file") return localizeLayerShort("2d", currentLocale);
          if (row.kind === "symbol") return localizeLayerShort("1d", currentLocale);
          return row.tag || "";
        };
        if (!suggesting) results.length = 0;
        for (const row of cached.results) {
          if (suggesting && row.kind !== "symbol") continue;
          results.push({
            tag: rowTag(row),
            name: row.kind === "submodule" && row.moduleId ? `${row.moduleId} / ${row.name}` : row.name,
            sub: row.sub || "",
            go: () => {
              if (row.kind === "module") { state.mode = "arch"; drillIntoModule(row.moduleId || row.id); }
              else if (row.kind === "submodule") { state.mode = "arch"; drillIntoSubmodule(row.moduleId, row.submoduleId || row.id); }
              else if (row.kind === "file") drillIntoFile(row.path || row.id);
              else drillIntoFile(row.path, row.id);
            },
          });
        }
      }
      if (!cached) searchTimer = setTimeout(async () => {
        searchTimer = 0;
        if (destroyed || !state.searchOpen) return;
        // Reserve the query while the host reads it. setGraph clears these entries on revision changes.
        const entry = {};
        serverSearchCache.set(cacheKey, entry);
        try {
          entry.results = (await searchGraph(query, filter, activeAbort?.signal))?.results || [];
        } catch {
          entry.failed = true;
        }
        if (!destroyed && serverSearchCache.get(cacheKey) === entry && state.searchOpen &&
            state.searchFilter === filter && state.searchQuery.trim().toLowerCase() === q) renderSearchPopover();
      }, 60);
    } else if (needsSymbols && symbolsData?.nodes) {
      const extra = [];
      for (const sym of symbolsData.nodes) {
        if (results.length >= 40) break;
        if (state.searchFilter === "changed" && sym.change === "unchanged") continue;
        if (state.searchFilter === "orphan" && !sym.orphan) continue;
        const hay = `${sym.name} ${sym.qualifiedName} ${sym.path} ${sym.doc || ""}`.toLowerCase();
        const primary = !q || hay.includes(q);
        if (!primary && (extra.length >= 40 || !sym.summary?.toLowerCase().includes(q))) continue;
        const description = primary ? sym.doc : sym.summary;
        (primary ? results : extra).push({
          tag: localizeLayerShort("1d", currentLocale),
          name: sym.qualifiedName || sym.name,
          sub: `${sym.path}:${sym.startLine}${description ? " · " + description : ""}`,
          go: () => drillIntoFile(sym.path, sym.id),
        });
      }
      results.push(...extra);
    } else if (needsSymbols && !symbolsData && loadSymbols) {
      const sig = activeAbort?.signal;
      void ensureSymbols().then(data => {
        if (destroyed || sig?.aborted || !state.searchOpen || state.searchFilter !== filter ||
            state.searchQuery.trim().toLowerCase() !== q) return;
        if (data) renderSearchPopover();
        else showSearchFailure();
      });
    }

    if (!results.length) {
      if (failed) return showSearchFailure();
      searchList.append(h(doc, "div", { class: "av-empty", text: bi("没有匹配的板块、文件或符号", "No matching modules, files, or symbols") }));
      return;
    }
    for (const item of results.slice(0, 40)) {
      searchList.append(h(doc, "button", {
        type: "button",
        class: "av-search-row",
        dataset: { atlasSearchResult: "1" },
        onClick: () => {
          state.searchOpen = false;
          renderPopovers();
          item.go();
        },
      },
        h(doc, "span", { class: "av-search-tag", text: item.tag }),
        h(doc, "div", { class: "av-search-main" },
          h(doc, "div", { class: "av-search-name", text: item.name }),
          h(doc, "div", { class: "av-search-sub", text: item.sub }),
        ),
      ));
    }
    if (failed) showSearchFailure();
  }

  // ---------------- Spatial Board Viewport Factory (Pan + Zoom + Instant Hover Glow) ----------------
  function createSpatialBoard(boardW, boardH, viewKey, { onBackgroundClick, hintText = "" } = {}) {
    const previous = cameras.get(viewKey);
    const boardCam = previous ?? { x: 0, y: 0, scale: 1 };
    activeBoardKey = viewKey;
    const viewport = h(doc, "div", {
      class: "av-board-viewport",
      dataset: { atlasBoard: "1" },
      onClick: () => {
        if (viewport._suppressNextClick) return;
        if (onBackgroundClick) onBackgroundClick();
      },
    });
    const world = h(doc, "div", { class: "av-board-world" });
    world.style.width = `${boardW}px`;
    world.style.height = `${boardH}px`;

    const svg = svgEl(doc, "svg", { class: "av-board-svg", width: boardW, height: boardH, viewBox: `0 0 ${boardW} ${boardH}` });
    const defs = svgEl(doc, "defs");
    const markers = [
      ["arr-def", "var(--wire-arrow)"],
      ["arr-lit", "var(--accent)"],
      ["arr-proto", "var(--violet)"],
      ["arr-add", "var(--green)"],
      ["arr-drop", "var(--red)"],
      ["arr-mod", "var(--amber)"],
      ["arr-hub", "var(--wire-hub)"],
    ];
    for (const [id, color] of markers) {
      const m = svgEl(doc, "marker", {
        id,
        viewBox: "0 0 10 10",
        refX: "7.8",
        refY: "5",
        markerUnits: "userSpaceOnUse",
        markerWidth: "9",
        markerHeight: "9",
        orient: "auto-start-reverse",
      });
      m.append(svgEl(doc, "path", { d: "M 0 1.6 L 8.6 5 L 0 8.4 z", fill: color }));
      defs.append(m);
    }
    svg.append(defs);

    const labelsLayer = h(doc, "div", { class: "av-board-labels" });
    labelsLayer.style.width = `${boardW}px`;
    labelsLayer.style.height = `${boardH}px`;

    world.append(svg, labelsLayer);
    viewport.append(world);
    if (hintText) {
      viewport.append(h(doc, "div", { class: "av-board-hint", text: hintText }));
    }

    const zoomReadout = h(doc, "span", { class: "av-hud-btn", text: "100%" });
    const budgetHintEl = h(doc, "span", { class: "av-hud-budget", style: "display:none;" });
    let animTimer = 0, fitFrame = 0;
    const cancelFit = () => {
      if (fitFrame) cancelAnimationFrame(fitFrame);
      fitFrame = 0;
    };
    const stopAnim = () => {
      if (animTimer) { clearTimeout(animTimer); animTimer = 0; }
      world.classList.remove("is-animating");
    };
    const applyCam = (animate = false) => {
      if (animate) {
        stopAnim();
        world.classList.add("is-animating");
        animTimer = setTimeout(() => {
          animTimer = 0;
          world.classList.remove("is-animating");
        }, 240);
      }
      world.style.transform = `translate(${Math.round(boardCam.x)}px, ${Math.round(boardCam.y)}px) scale(${boardCam.scale.toFixed(3)})`;
      zoomReadout.textContent = `${Math.round(boardCam.scale * 100)}%`;
      viewport.classList.toggle("is-zoom-far", boardCam.scale < 0.72);
      viewport.classList.toggle("is-zoom-mid", boardCam.scale >= 0.72 && boardCam.scale < 0.86);
    };

    const fit = (allowWideFit = false) => {
      cancelFit();
      stopAnim();
      const vw = viewport.clientWidth || 960;
      const vh = viewport.clientHeight || 580;
      const pad = 48;
      const minScale = allowWideFit ? 0.36 : 0.48;
      const scale = clamp(Math.min((vw - pad) / Math.max(1, boardW), (vh - pad) / Math.max(1, boardH)), minScale, 1.02);
      boardCam.scale = scale;
      boardCam.x = Math.max(20, (vw - boardW * scale) / 2);
      boardCam.y = Math.max(20, (vh - boardH * scale) / 2);
      cameras.set(viewKey, boardCam);
      applyCam();
    };

    const zoomAt = (factor, cx, cy) => {
      cancelFit();
      stopAnim();
      const prev = boardCam.scale;
      const next = clamp(prev * factor, 0.3, 2.2);
      boardCam.x = cx - ((cx - boardCam.x) / prev) * next;
      boardCam.y = cy - ((cy - boardCam.y) / prev) * next;
      boardCam.scale = next;
      applyCam();
    };

    const zoomBy = factor => {
      const vw = viewport.clientWidth || 960;
      const vh = viewport.clientHeight || 580;
      zoomAt(factor, vw / 2, vh / 2);
    };

    if (!previous) {
      fit();
      if (typeof requestAnimationFrame === "function") {
        // The board is not attached yet. Refit once it can be measured, unless
        // a gesture or a different board has already taken over.
        fitFrame = requestAnimationFrame(() => {
          fitFrame = 0;
          if (!destroyed && viewport.clientWidth > 0) {
            fit();
            if (inspector.classList.contains("is-open") && state.selected && activeBoardSyncInspector) {
              activeBoardSyncInspector(false, true, state.selected);
            }
          }
        });
      }
    } else {
      applyCam();
    }

    // Drag-to-pan on open canvas background
    let dragging = false;
    let startX = 0, startY = 0, origX = 0, origY = 0, moved = false;
    viewport.addEventListener("mousedown", ev => {
      if (ev.button !== 0) return;
      const t = ev.target;
      if (t && typeof t.closest === "function" && t.closest("button,article,.av-node,.av-portal-card,.av-sym-node,.av-hub-bus,.av-wall-port,.av-edge-pill,.av-canvas-hud,.av-floor-dock")) {
        return;
      }
      stopAnim();
      cancelFit();
      dragging = true;
      moved = false;
      startX = ev.clientX;
      startY = ev.clientY;
      origX = boardCam.x;
      origY = boardCam.y;
      viewport.classList.add("is-panning");
    });
    const onMove = ev => {
      if (!dragging) return;
      const dx = ev.clientX - startX;
      const dy = ev.clientY - startY;
      if (Math.abs(dx) > 3 || Math.abs(dy) > 3) moved = true;
      boardCam.x = origX + dx;
      boardCam.y = origY + dy;
      applyCam();
    };
    const onUp = () => {
      if (!dragging) return;
      dragging = false;
      viewport.classList.remove("is-panning");
      if (moved) {
        viewport._suppressNextClick = true;
        setTimeout(() => { viewport._suppressNextClick = false; }, 0);
      }
    };
    if (typeof window !== "undefined") {
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
      // Cleanup when stage is cleared on next render
      viewport._cleanupPan = () => {
        if (fitFrame) {
          cameras.delete(viewKey);
          cancelFit();
        }
        stopAnim();
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", onUp);
      };
    } else {
      viewport._cleanupPan = () => { stopAnim(); };
    }

    viewport.addEventListener("wheel", ev => {
      if (ev.target?.closest?.(".av-dock-drawer,[data-atlas-scroll]")) return;
      if (typeof ev.preventDefault === "function") ev.preventDefault();
      const dy = ev.deltaY || 0;
      if (!dy) return;
      const rect = typeof viewport.getBoundingClientRect === "function"
        ? viewport.getBoundingClientRect()
        : { left: 0, top: 0, width: 960, height: 580 };
      const mx = Number.isFinite(ev.clientX) ? ev.clientX - rect.left : rect.width / 2;
      const my = Number.isFinite(ev.clientY) ? ev.clientY - rect.top : rect.height / 2;
      const factor = Math.exp(-clamp(dy, -140, 140) * 0.0018);
      zoomAt(factor, mx, my);
    }, { passive: false });

    const hud = h(doc, "div", { class: "av-canvas-hud", onClick: ev => ev.stopPropagation() },
      h(doc, "button", { type: "button", class: "av-hud-btn", text: "−", title: bi("缩小", "Zoom out"), onClick: () => zoomBy(0.86) }),
      zoomReadout,
      h(doc, "button", { type: "button", class: "av-hud-btn", text: "+", title: bi("放大", "Zoom in"), onClick: () => zoomBy(1.16) }),
      h(doc, "span", { class: "av-hud-sep" }),
      h(doc, "button", { type: "button", class: "av-hud-btn", text: bi("自适应", "Fit"), title: bi("自适应画布居中", "Fit canvas to view"), onClick: () => fit(true) }),
      budgetHintEl,
    );
    viewport.append(hud);

    const setBudgetHint = (visibleCount, totalCount) => {
      if (totalCount > visibleCount) {
        budgetHintEl.textContent = bi(
          `· 主干连线 ${visibleCount}/${totalCount}（悬停显全量）`,
          `· Trunk edges ${visibleCount}/${totalCount} (hover for all)`,
        );
        budgetHintEl.style.display = "inline";
      } else {
        budgetHintEl.style.display = "none";
      }
    };

    // Lightweight instant hover-highlight controller (zero DOM rebuild!) + Node/Edge box registry for Inspector auto-pan & keyboard nav
    const nodeRegistry = new Map(); // id -> el
    const boxRegistry = new Map();  // id -> { x, y, w, h }
    const edgeBoxRegistry = new Map(); // edgeKey -> { x, y, w, h }
    const kbdRegistry = new Map();  // id -> { onSelect, onDrill }
    const wireRegistry = [];        // { from, to, pathEl, pillEl, baseMarker, litMarker, strokeWidth, matchIds: Set }

    const setBox = (id, box) => {
      if (id && box) boxRegistry.set(id, box);
    };

    const moveFocusDir = (fromId, key) => {
      const src = boxRegistry.get(fromId);
      if (!src) return;
      const sx = src.x + src.w / 2;
      const sy = src.y + src.h / 2;
      let bestId = null;
      let bestScore = Infinity;
      for (const [candId, b] of boxRegistry.entries()) {
        if (candId === fromId || !kbdRegistry.has(candId)) continue;
        const cx = b.x + b.w / 2;
        const cy = b.y + b.h / 2;
        const dx = cx - sx;
        const dy = cy - sy;
        const ok = (key === "ArrowRight" && dx > 24)
          || (key === "ArrowLeft" && dx < -24)
          || (key === "ArrowDown" && dy > 20)
          || (key === "ArrowUp" && dy < -20);
        if (!ok) continue;
        const primary = (key === "ArrowRight" || key === "ArrowLeft") ? Math.abs(dx) : Math.abs(dy);
        const cross = (key === "ArrowRight" || key === "ArrowLeft") ? Math.abs(dy) : Math.abs(dx);
        const score = primary + cross * 2.2;
        if (score < bestScore) {
          bestScore = score;
          bestId = candId;
        }
      }
      if (bestId) {
        const targetEl = nodeRegistry.get(bestId);
        const targetAct = kbdRegistry.get(bestId);
        if (targetEl && typeof targetEl.focus === "function") targetEl.focus();
        if (targetAct?.onSelect) targetAct.onSelect();
      }
    };

    const bindKeyboardNode = (el, { id, label, onSelect, onDrill } = {}) => {
      if (!el || !id) return;
      el.setAttribute("tabindex", "0");
      el.setAttribute("role", "button");
      if (label) el.setAttribute("aria-label", label);
      el.setAttribute("aria-selected", state.selected?.id === id ? "true" : "false");
      kbdRegistry.set(id, { onSelect, onDrill });
      el.addEventListener("focus", () => applyHighlight(id));
      el.addEventListener("blur", () => applyHighlight(null));
      el.addEventListener("keydown", ev => {
        if (ev.key === "Enter" || ev.key === " ") {
          if (typeof ev.preventDefault === "function") ev.preventDefault();
          if (typeof ev.stopPropagation === "function") ev.stopPropagation();
          if (ev.key === "Enter" && onDrill && state.selected?.id === id) {
            onDrill();
          } else if (onSelect) {
            onSelect();
          }
          return;
        }
        if (ev.key === "ArrowRight" || ev.key === "ArrowLeft" || ev.key === "ArrowUp" || ev.key === "ArrowDown") {
          if (typeof ev.preventDefault === "function") ev.preventDefault();
          if (typeof ev.stopPropagation === "function") ev.stopPropagation();
          moveFocusDir(id, ev.key);
        }
      });
    };

    const panToBox = (box, { inspectorJustOpened = false } = {}) => {
      if (!box) return;
      const vw = viewport.clientWidth || (inspector.classList.contains("is-open") ? 530 : 960);
      const vh = viewport.clientHeight || 580;
      if (vw < 220) return;
      const s = boardCam.scale || 1;
      const scaledW = boardW * s;
      const scaledH = boardH * s;

      const left = boardCam.x + box.x * s;
      const right = boardCam.x + (box.x + box.w) * s;
      const top = boardCam.y + box.y * s;
      const bottom = boardCam.y + (box.y + box.h) * s;

      const padL = 28;
      const padR = Math.min(156, Math.max(44, Math.round(vw * 0.17)));
      let nextX = boardCam.x;
      let nextY = boardCam.y;

      if (inspectorJustOpened || right > vw - padR || left < padL) {
        if (scaledW <= vw - 32) {
          nextX = (vw - scaledW) / 2;
        } else {
          const idealX = vw * 0.44 - (box.x + box.w / 2) * s;
          nextX = clamp(idealX, vw - scaledW - 28, 28);
        }
      }
      if (top < 28 || bottom > vh - 58) {
        if (scaledH <= vh - 40) {
          nextY = (vh - scaledH) / 2;
        } else {
          const idealY = vh * 0.48 - (box.y + box.h / 2) * s;
          nextY = clamp(idealY, vh - scaledH - 58, 28);
        }
      }
      if (Math.abs(nextX - boardCam.x) > 1.5 || Math.abs(nextY - boardCam.y) > 1.5) {
        boardCam.x = nextX;
        boardCam.y = nextY;
        applyCam(true);
      }
    };

    const reframeAfterInspectorClose = () => {
      const vw = viewport.clientWidth || 960;
      const s = boardCam.scale || 1;
      const scaledW = boardW * s;
      let nextX = boardCam.x;
      if (scaledW <= vw - 32) {
        nextX = (vw - scaledW) / 2;
      } else {
        nextX = clamp(boardCam.x, vw - scaledW - 28, 28);
      }
      if (Math.abs(nextX - boardCam.x) > 1.5) {
        boardCam.x = nextX;
        applyCam(true);
      }
    };

    const applyHighlight = focusId => {
      const activeEdgeId = state.selected?.kind === "edge" ? state.selected.id : null;
      const effectiveFocus = focusId || (
        state.selected && ["module", "submodule", "file", "symbol", "portal"].includes(state.selected.kind)
          ? state.selected.id
          : null
      );
      if (!effectiveFocus && !activeEdgeId) {
        for (const el of nodeRegistry.values()) {
          el.classList.remove("is-dim", "is-lit-peer", "is-lit");
        }
        for (const w of wireRegistry) {
          w.pathEl.classList.remove("is-lit", "is-dim");
          w.pathEl.setAttribute("marker-end", w.baseMarker);
          if (w.strokeWidth) w.pathEl.style.strokeWidth = `${w.strokeWidth}px`;
          if (w.pillEl) w.pillEl.classList.remove("is-lit", "is-dim");
        }
        return;
      }

      const connected = new Set();
      if (effectiveFocus) connected.add(effectiveFocus);
      for (const w of wireRegistry) {
        const hit = Boolean(
          (effectiveFocus && (w.from === effectiveFocus || w.to === effectiveFocus || w.matchIds.has(effectiveFocus)))
          || (activeEdgeId && w.edgeKey === activeEdgeId),
        );
        if (hit) {
          connected.add(w.from);
          connected.add(w.to);
        }
        w.pathEl.classList.toggle("is-lit", hit);
        w.pathEl.classList.toggle("is-dim", !hit);
        w.pathEl.setAttribute("marker-end", hit ? w.litMarker : w.baseMarker);
        if (w.strokeWidth) {
          const litW = Number(Math.min(4.8, w.strokeWidth + 0.85).toFixed(2));
          w.pathEl.style.strokeWidth = `${hit ? litW : w.strokeWidth}px`;
        }
        if (w.pillEl) {
          w.pillEl.classList.toggle("is-lit", hit);
          w.pillEl.classList.toggle("is-dim", !hit);
        }
      }
      for (const [id, el] of nodeRegistry.entries()) {
        const isMe = id === effectiveFocus;
        const isPeer = !isMe && connected.has(id);
        el.classList.toggle("is-dim", !isMe && !isPeer);
        el.classList.toggle("is-lit-peer", isPeer);
        el.classList.toggle("is-lit", isMe);
      }
    };

    const addWire = ({
      d, from, to, edgeKey, cls = "", marker = "url(#arr-def)", litMarker = "url(#arr-lit)",
      label = "", labelTitle = "", labelX = 0, labelY = 0, isProto = false, ambientHidden = false,
      strokeWidth = null, tags = [], onClick,
    }) => {
      const hiddenCls = ambientHidden ? " is-ambient-hidden" : "";
      const attrs = { d, class: `av-edge-path ${cls}${hiddenCls}`.trim(), "marker-end": marker };
      if (strokeWidth) attrs["stroke-width"] = String(strokeWidth);
      const pathEl = svgEl(doc, "path", attrs);
      if (strokeWidth) pathEl.style.strokeWidth = `${strokeWidth}px`;
      const hitEl = svgEl(doc, "path", { d, class: `av-edge-hit${hiddenCls}` });
      if (onClick) {
        const handler = ev => { ev.stopPropagation(); onClick(); };
        pathEl.addEventListener("click", handler);
        hitEl.addEventListener("click", handler);
      }
      svg.append(pathEl, hitEl);

      let pillEl = null;
      if (label) {
        pillEl = h(doc, "button", {
          type: "button",
          class: `av-edge-pill${isProto ? " is-proto" : ""}${hiddenCls}`,
          text: label,
          title: labelTitle || label,
          onClick: ev => { ev.stopPropagation(); if (onClick) onClick(); },
        });
        pillEl.style.left = `${Math.round(labelX)}px`;
        pillEl.style.top = `${Math.round(labelY)}px`;
        labelsLayer.append(pillEl);
      }
      const key = edgeKey || `${from}->${to}`;
      if ((labelX || labelY) && !edgeBoxRegistry.has(key)) {
        edgeBoxRegistry.set(key, { x: labelX - 52, y: labelY - 14, w: 104, h: 28 });
      }
      wireRegistry.push({ from, to, edgeKey: key, pathEl, pillEl, baseMarker: marker, litMarker, strokeWidth, matchIds: new Set(tags) });
    };

    activeBoardResetHighlight = () => {
      for (const el of nodeRegistry.values()) {
        el.classList.remove("is-selected");
        if (el.getAttribute?.("role") === "button") el.setAttribute("aria-selected", "false");
      }
      applyHighlight(null);
    };

    activeBoardSyncInspector = (wasOpen, isOpen, sel) => {
      if (!isOpen && wasOpen) {
        reframeAfterInspectorClose();
        return;
      }
      if (!isOpen || !sel) return;
      const box = boxRegistry.get(sel.id) || (sel.kind === "edge" ? edgeBoxRegistry.get(sel.id) : null);
      if (box) panToBox(box, { inspectorJustOpened: !wasOpen });
    };

    return { viewport, world, svg, labelsLayer, nodeRegistry, setBox, bindKeyboardNode, addWire, applyHighlight, fit, setBudgetHint };
  }

  let activeBoardCleanup = null;
  let activeBoardResetHighlight = null;
  let activeBoardSyncInspector = null;
  let activeAiMenuEl = null;
  let lastInspectorPan = null;
  function clearStage() {
    hideRisks();
    if (activeBoardCleanup) { activeBoardCleanup(); activeBoardCleanup = null; }
    activeBoardResetHighlight = null;
    activeBoardSyncInspector = null;
    activeAiMenuEl = null;
    state.aiMenuOpen = false;
    clearNode(stage);
  }

  // ---------------- VIEW 1: Adaptive Change Flow Review (Left-to-Right Flow Ribbon) ----------------
  function visibleFlows(data) {
    const flows = data.changeFlows || [];
    return state.flowModuleFilter
      ? flows.filter(flow => flow.steps.some(step => step.moduleId === state.flowModuleFilter))
      : flows;
  }

  function flowSelection(flow, stepIdx) {
    return { kind: "step", id: `${flow.id}:${stepIdx}`, data: { flow, step: flow.steps[stepIdx], stepIdx } };
  }

  // A focus keeps the exact file and symbol as the user moves up to a larger unit.
  // The same function can then be recovered without guessing from its display name.
  function newMapView() {
    return { level: "4d", anchor: null, local: null, peerPage: 0, page: 0, reading: false, returnToMap: false };
  }
  let mapView = newMapView();
  const levels = () => [["4d", bi("功能", "Features")], ["3d", bi("模块", "Modules")],
    ["2d", bi("文件", "Files")], ["1d", bi("函数", "Functions")]];
  const isChanged = obj => !!obj?.change && obj.change !== "unchanged";
  const rowCount = rows => rows.reduce((n, row) => n + (row.count || 1), 0);
  const relationKind = kind => {
    if (kind === "call") return bi("调用", "call");
    if (kind === "jsx") return bi("组件", "JSX");
    if (kind === "import") return bi("引用", "import");
    if (kind === "export") return bi("导出", "export");
    if (kind === "route") return bi("路由", "route");
    if (kind === "tool") return bi("工具", "tool");
    if (kind === "indirect") return bi("间接", "indirect");
    if (kind === "ai") return bi("模型推断", "inferred");
    return kind;
  };
  const symbolTitle = node => node.kind === "module" ? bi("文件顶层", "Top level") : node.name;
  const relationSummary = rows => {
    const kinds = new Map();
    for (const r of rows) {
      if (!kinds.has(r.kind)) kinds.set(r.kind, { added: 0, removed: 0, current: 0 });
      kinds.get(r.kind)[r.change || "current"] += r.count || 1;
    }
    return Array.from(kinds, ([kind, v]) => relationKind(kind) + " " +
      [v.added && "+" + v.added, v.removed && "−" + v.removed, v.current].filter(Boolean).join(" ")).join(" · ");
  };

  // Roll up occurrence evidence by identity. Keep the raw direction, change and
  // location on every link, including changes inside a single file or module.
  function projectMap(data, level, local) {
    const delta = data.changeMap;
    const files = new Map([...data.files, ...delta.removedFiles].map(f => [f.path, f]));
    const modules = new Map(data.modules.map(m => [m.id, m]));
    const subs = new Map(data.submodules.map(m => [m.id, m]));
    const syms = new Map(delta.nodes.map(s => [s.id, s]));
    const idAt = (f, symbol) => {
      if (level === "1d") return symbol;
      if (level === "2d") return f.path;
      if (level === "3d") return f.submoduleId || "direct:" + f.moduleId;
      return f.moduleId;
    };
    const nodes = new Map();
    const get = (path, sid) => {
      const f = files.get(path);
      if (!f) return null;
      const id = idAt(f, sid);
      if (!id) return null;
      if (!nodes.has(id)) {
        if (level !== "1d") sid = undefined;
        const sym = sid && (syms.get(sid) || symbolsById.get(sid));
        const mod = modules.get(f.moduleId);
        const sub = subs.get(f.submoduleId);
        const title = level === "1d" ? (sym ? symbolTitle(sym) : sid.split("#").pop())
          : level === "2d" ? basename(path) : level === "3d"
            ? sub?.name || (f.submoduleId ? f.submoduleId.split("::").pop() : (mod?.name || f.moduleId) + bi(" · 直属文件", " · Direct files"))
            : mod?.name || f.moduleId;
        const subTitle = level === "1d" ? basename(path) + (sym?.startLine ? " · L" + sym.startLine : "")
          : level === "2d" ? (f.dir || path) : level === "3d" ? (mod?.name || f.moduleId) : mod?.scope || f.moduleId;
        const layer = level === "4d" && data.layers.find(l => l.id === mod?.layerId);
        nodes.set(id, { id, title, subTitle, layer, f, sym, sid, files: new Map(), links: [], internal: [],
          change: "unchanged", level });
      }
      const target = nodes.get(id);
      if (!target.files.has(path)) {
        target.files.set(path, f);
        const change = level === "1d" ? syms.get(sid)?.change : f.change;
        if (change && change !== "unchanged") {
          if (!isChanged(target) || target.change === change) target.change = change;
          else target.change = "modified";
          if (!isChanged(target.f)) target.f = f;
        }
      }
      return target;
    };
    const connect = row => {
      const a = get(row.sourcePath, row.source), b = get(row.targetPath, row.target);
      if (!a || !b) return;
      if (a === b) a.internal.push(row);
      else {
        a.links.push({ peer: b, row, incoming: false });
        b.links.push({ peer: a, row, incoming: true });
      }
    };
    if (level === "1d") {
      for (const sym of delta.nodes) get(sym.path, sym.id);
    } else {
      for (const f of files.values()) if (isChanged(f)) get(f.path);
    }
    if (local) get(local.path, local.id);
    if (!local) {
      for (const row of delta.edges) connect(row);
    } else if (level === "1d") {
      const slice = getFileSymbolsSlice(local.path);
      for (const row of [...(slice?.internalEdges || []), ...(slice?.externalEdges || [])]) {
        if (row.change === "removed" || (row.source !== local.id && row.target !== local.id)) continue;
        connect({ ...row, change: "current",
          sourcePath: row.sourcePath || symbolsById.get(row.source)?.path,
          targetPath: row.targetPath || symbolsById.get(row.target)?.path });
      }
    } else {
      // Architecture counts cover existing relationships only. They never
      // substitute for the before/after evidence in the change map.
      for (const edge of data.fileEdges) {
        const a = files.get(edge.from), b = files.get(edge.to);
        if (!a || !b || (idAt(a) !== local.id && idAt(b) !== local.id)) continue;
        for (const [kind, count] of [["call", edge.calls], ["import", edge.imports]]) {
          if (count) connect({ sourcePath: a.path, targetPath: b.path, kind, count, change: "current" });
        }
      }
    }
    const byImpact = (a, b) => Number(isChanged(b)) - Number(isChanged(a))
      || b.links.length - a.links.length || b.internal.length - a.internal.length || a.id.localeCompare(b.id);
    const all = [...nodes.values()].sort(byImpact);
    const anchor = mapView.anchor;
    const ref = anchor && files.get(anchor.path);
    const chosen = local ? nodes.get(local.id) : (ref && nodes.get(idAt(ref, anchor.sid)))
      || all.find(n => n.files.has(anchor?.path))
      || all.find(n => n.f.moduleId === state.flowModuleFilter) || all[0];
    return { all, chosen, nodes, files };
  }

  function anchorOf(node) {
    const old = mapView.anchor;
    if (!node.sid && old && node.files.has(old.path)) return old;
    return { path: node.f.path, sid: node.sid };
  }
  function focusChange(node, inspect = false) {
    mapView.anchor = anchorOf(node);
    mapView.peerPage = 0;
    state.selected = inspect ? { kind: "delta", id: node.id, data: node } : null;
    state.codeTab = node.change === "removed" ? "symbolDiff" : "source";
    renderAll();
  }
  function returnToMapButton() {
    return h(doc, "button", { type: "button", class: "av-chip-btn av-map-return",
      text: bi("← 返回改动图", "← Back to changes"), dataset: { atlasReturnMap: 1 }, onClick: () => switchMode("flow") });
  }
  function changeLevel(next) {
    if (next === mapView.level) return;
    mapView.level = next;
    mapView.peerPage = 0;
    state.selected = null;
    renderAll();
  }
  function mapButton(text, onClick, dataset, extra = {}) {
    return h(doc, "button", { type: "button", class: "av-chip-btn", text, dataset, onClick, ...extra });
  }
  function locateNode(n) {
    mapView.returnToMap = true;
    state.mode = "arch";
    state.onlyChanged = false;
    const f = n.f;
    if (n.level === "1d") {
      drillIntoFile(f.path, n.sid);
      return;
    }
    if (n.level === "4d" && ov().mode !== "2d") {
      if (isTestModule(n.id)) state.expandedTrays.add("4d:tests");
      pushArchNav({ level: "4d" });
      state.selected = { kind: "module", id: n.id, data: findModule(n.id) };
    } else if (n.level === "3d" && findSubmodule(n.id)) {
      if (findSubmodule(n.id).isTest) state.expandedTrays.add("3d:" + f.moduleId + ":tests");
      pushArchNav({ level: "3d", moduleId: f.moduleId });
      state.selected = { kind: "submodule", id: n.id, data: findSubmodule(n.id) };
    } else {
      state.expandedTrays.add("2d:" + f.moduleId + ":" + (f.submoduleId || "all"));
      pushArchNav({ level: "2d", moduleId: f.moduleId, submoduleId: f.submoduleId });
      state.selected = { kind: "file", id: f.path, data: f };
    }
    renderAll();
    stage.querySelector?.(".av-dock-row.is-selected")?.scrollIntoView?.({ block: "nearest" });
  }

  // Risks belong to the scope, never to the currently highlighted neighbor.
  let riskSheet = null;
  function hideRisks() {
    if (riskSheet) riskSheet.parentNode?.removeChild(riskSheet);
    riskSheet = null;
  }
  function riskButton(arch) {
    const data = ov();
    const rows = arch ? data.architectureRisks : data.changeMap?.available ? data.changeMap.risks : null;
    const title = arch ? bi("全库风险", "Repository risks") : bi("本轮风险", "Change risks");
    return mapButton(title + "  " + (rows ? rows.length : "—"), ev => {
      ev.stopPropagation();
      if (riskSheet) { hideRisks(); return; }
      riskSheet = h(doc, "section", { class: "av-map-risks", role: "dialog", "aria-label": title,
        dataset: { atlasScroll: 1 } },
        h(doc, "div", { class: "av-map-risks-head" }, h(doc, "strong", { text: title }),
          mapButton("×", hideRisks, {}, { "aria-label": bi("关闭", "Close") })));
      const explain = !rows ? bi("这份图谱没有可核对的风险记录。", "Risk evidence is unavailable.")
        : arch ? bi("当前仓库的边界和调用线索，含本轮之前就存在的情况。", "Current findings, including pre-existing ones.")
        : bi("只列前后对比发现的新增问题和本轮涉及的检查点。", "New findings and checkpoints linked to this change.");
      riskSheet.append(h(doc, "p", { text: explain }));
      const groups = new Map();
      for (const r of rows || []) {
        if (!groups.has(r.kind)) groups.set(r.kind, []);
        groups.get(r.kind).push(r);
      }
      for (const [kind, items] of groups) {
        const labels = { orphan: bi("未找到库内调用方", "No static caller"), bypass: bi("调用方未同步修改", "Untouched callers"),
          effect: bi("新增外部操作", "New side effects"), boundary: bi("边界依赖", "Boundary dependencies"),
          ai_risk: bi("模型提示", "Model notes") };
        const section = h(doc, "details", { open: items.length <= 5 },
          h(doc, "summary", { text: (labels[kind] || kind) + " · " + items.length }));
        const load = () => {
          if (!section.open) return;
          section.removeEventListener("toggle", load);
          for (const item of items) section.append(renderRiskCard(item));
        };
        section.addEventListener("toggle", load);
        load();
        riskSheet.append(section);
      }
      if (rows && !rows.length) riskSheet.append(h(doc, "p", { text: bi("暂无检查点", "No findings") }));
      stage.append(riskSheet);
    }, { atlasRiskScope: arch ? "architecture" : "change" }, { class: "av-chip-btn av-map-risk-btn" });
  }

  function exportPrButton() {
    const exportBtn = mapButton(bi("导出 PR 说明", "Export PR"), ev => {
      ev.stopPropagation();
      const md = buildPrReviewMarkdown(payload, currentLocale);
      const copyDone = () => {
        exportBtn.textContent = bi("✓ 已复制 PR 说明", "✓ Copied PR");
        setTimeout(() => { exportBtn.textContent = bi("导出 PR 说明", "Export PR"); }, 1800);
      };
      try {
        if (doc.defaultView?.navigator?.clipboard?.writeText) {
          void doc.defaultView.navigator.clipboard.writeText(md).then(copyDone).catch(() => {});
        } else {
          copyDone();
        }
      } catch { /* ignore */ }
      try {
        if (typeof Blob !== "undefined" && doc.defaultView?.URL?.createObjectURL) {
          const safeRepo = String(payload?.projectName || "atlas").replace(/[^a-zA-Z0-9._-]+/g, "-");
          const a = doc.createElement("a");
          a.href = doc.defaultView.URL.createObjectURL(new Blob([md], { type: "text/markdown;charset=utf-8" }));
          a.download = `atlas-pr-${safeRepo}.md`;
          a.click();
        }
      } catch { /* ignore in headless DOM */ }
    }, { atlasExportPr: 1 }, { class: "av-chip-btn av-map-export-btn" });
    return exportBtn;
  }

  function renderMapBar(data, graph) {
    const bar = h(doc, "div", { class: "av-map-bar" });
    if (mapView.local) {
      bar.append(returnToMapButton(), h(doc, "b", { text: bi("局部关系", "Direct relationships") + " · " + graph.chosen.title }));
    } else {
      const dims = h(doc, "div", { class: "av-map-levels", role: "group", "aria-label": bi("改动层级", "Change level") });
      for (const [level, label] of levels()) {
        dims.append(mapButton(level.toUpperCase() + " " + label, () => changeLevel(level),
          { atlasChangeLevel: level }, { "aria-pressed": String(level === mapView.level) }));
      }
      bar.append(dims);
      if (graph.chosen) {
        const picker = h(doc, "select", { class: "av-mod-select av-map-picker", dataset: { atlasChangePicker: 1 },
          "aria-label": bi("定位改动对象", "Find a change"), title: graph.chosen.id,
          onChange: ev => focusChange(graph.nodes.get(ev.target.value)) });
        for (const n of graph.all) {
          const title = n.level === "1d" ? n.id : n.level === "2d" ? n.f.path : n.title + " · " + n.subTitle;
          picker.append(h(doc, "option", { text: (isChanged(n) ? "" : bi("未改 · ", "Unchanged · ")) + title,
            value: n.id, selected: n === graph.chosen }));
        }
        bar.append(picker);
      }
      if (data.changeFlows?.length) bar.append(mapButton(bi("流程解读", "Walkthrough"), () => {
        mapView.reading = true;
        state.selected = null;
        renderAll();
      }, { atlasReadFlow: 1 }));
    }
    bar.append(riskButton(!!mapView.local), exportPrButton());
    stage.append(bar);
  }

  function mapStatus(n) {
    if (n.level === "4d" || n.level === "3d") {
      const count = [...n.files.values()].filter(isChanged).length;
      return count ? bi(count + " 文件改动", count + " files changed") : bi("未改动", "Unchanged");
    }
    return changeLabel(n.change, currentLocale) || bi("未改动", "Unchanged");
  }

  function renderChangeMap(data) {
    const level = mapView.level;
    const local = mapView.local;
    // Refresh replaces the graph and evicts its per-file slices. A missing
    // slice is still loading, not evidence that this symbol has no neighbors.
    if (local && level === "1d" && !getFileSymbolsSlice(local.path)) {
      const current = payload;
      const hint = h(doc, "div", { class: "av-empty", text: bi("正在读取函数关系…", "Loading direct links…") });
      state.selected = null;
      renderInspector();
      stage.append(h(doc, "div", { class: "av-map-bar" }, returnToMapButton()), hint);
      void ensureFileSymbols(local.path).then(slice => {
        if (destroyed || payload !== current || mapView.local !== local || state.mode !== "flow") return;
        if (slice && getFileSymbolsSlice(local.path)) renderAll();
        else hint.textContent = bi("未能读取函数关系", "Could not load symbol links");
      });
      return;
    }
    const graph = projectMap(data, level, local);
    const focus = graph.chosen;
    if (local && !focus) {
      mapView.local = null;
      state.selected = null;
      return renderChangeMap(data);
    }
    if (state.selected?.kind === "delta") {
      const fresh = graph.nodes.get(state.selected.id);
      state.selected = fresh ? { kind: "delta", id: fresh.id, data: fresh } : null;
    }
    renderMapBar(data, graph);
    if (!focus) {
      stage.append(h(doc, "div", { class: "av-empty" }, turnTime(), level === "1d"
        ? bi("这次没有识别到函数改动或新的关系，切到文件层查看。", "No symbol changes detected. Check the file view.")
        : bi("本次对比没有改动。", "No changes in this comparison.")));
      return renderInspector();
    }
    if (!local) mapView.anchor = anchorOf(focus);
    // Each page shows all changed objects on the left, one object's links on
    // the right. A peer can also have changed; it keeps its own status.
    const changes = graph.all.filter(isChanged);
    const left = local ? [focus] : isChanged(focus) ? changes : [focus, ...changes];
    const chunk = 5;
    const page = Math.floor(left.indexOf(focus) / chunk);
    const visible = left.slice(page * chunk, (page + 1) * chunk);
    const peers = new Map();
    for (const { peer, row, incoming } of focus.links) {
      const key = (incoming ? "in:" : "out:") + peer.id;
      if (!peers.has(key)) peers.set(key, { peer, incoming, rows: [] });
      peers.get(key).rows.push(row);
    }
    const relations = [...peers.values()].sort((a, b) => Number(a.incoming) - Number(b.incoming) || rowCount(b.rows) - rowCount(a.rows));
    if (focus.internal.length) relations.push({ rows: focus.internal, internal: true });
    const peerIndex = local ? "page" : "peerPage";
    const relPage = mapView[peerIndex] = clamp(mapView[peerIndex], 0, Math.max(0, Math.ceil(relations.length / chunk) - 1));
    const related = relations.slice(relPage * chunk, (relPage + 1) * chunk);
    const cardWidth = 229;
    const centerX = local ? 20 : 298, rightX = centerX + cardWidth + 180;
    const height = Math.max(3, related.length, visible.length) * 99 + 68;
    const board = createSpatialBoard(rightX + cardWidth + 18, height,
      JSON.stringify(["delta", level, local?.id || "", page, relPage]), {
        hintText: local ? bi("箭头从使用方指向被使用方", "Arrows point from user to dependency")
          : bi("橙色虚线表示改动 · 绿线新增 · 红线移除", "Orange edits · Green additions · Red removals"),
        onBackgroundClick: () => { state.selected = null; renderInspector(); },
      });
    activeBoardCleanup = board.viewport._cleanupPan;
    stage.append(board.viewport);
    const place = (el, x, y, w, height, id) => {
      Object.assign(el.style, { left: x + "px", top: y + "px", width: w + "px", height: height + "px" });
      if (id) {
        board.nodeRegistry.set(id, el);
        board.setBox(id, { x, y, w, h: height });
      }
      board.world.append(el);
    };
    const caption = (label, x, count, idx, move) => {
      const el = h(doc, "div", { class: "av-map-caption" }, h(doc, "span", { text: label }));
      if (count > chunk) {
        const pages = Math.ceil(count / chunk);
        el.append(mapButton("‹", () => move(idx - 1), {}, { disabled: idx === 0, "aria-label": bi("上一页", "Previous") }),
          h(doc, "span", { text: (idx + 1) + "/" + pages }),
          mapButton("›", () => move(idx + 1), {}, { disabled: idx + 1 === pages, "aria-label": bi("下一页", "Next") }));
      }
      place(el, x, 11, cardWidth, 31);
    };
    caption(local ? bi("关系中心", "Focus") : bi("本轮改动", "Changes") + " · " + changes.length, centerX,
      left.length, page, idx => focusChange(left[idx * chunk]));
    caption((local ? bi("直接关系", "Direct links") : bi("所选对象的关系变化", "Changed links")) + " · " + relations.length,
      rightX, relations.length, relPage, idx => { mapView[peerIndex] = idx; renderAll(); });
    const centerY = height / 2 + 15;
    const atY = (i, total) => centerY + (i - (total - 1) / 2) * 99;
    const nodeCard = (n, x, y, secondary, key) => {
      const selected = n === focus && !secondary;
      const loc = n.level === "1d" ? n.id : n.level === "2d" ? n.f.path : n.subTitle;
      const type = n.level === "1d"
        ? n.sym?.kind === "module" ? bi("顶层", "Module") : symKindLabel(n.sym?.kind || "symbol", currentLocale)
        : n.level.toUpperCase() + (n.layer && currentLocale === "zh" ? " · " + n.layer.title : "");
      const item = h(doc, "button", { class: "av-map-card" + (selected ? " is-focus" : ""), type: "button",
        title: loc, dataset: secondary ? { atlasChangePeer: n.id } : { atlasChangeNode: n.id },
        onClick: ev => {
          ev.stopPropagation();
          if (!local && !secondary) focusChange(n, true);
          else { state.selected = { kind: "delta", id: n.id, data: n }; state.codeTab = "source"; renderInspector(); }
        } },
        h(doc, "span", { class: "av-map-meta" }, h(doc, "span", { text: type }),
          h(doc, "span", { class: "av-map-badge is-" + n.change, text: mapStatus(n) })),
        h(doc, "strong", { text: n.title }),
        h(doc, "span", { class: "av-map-path", text: n.subTitle }));
      place(item, x, y - 42, cardWidth, 84, key);
    };
    if (!local) {
      const run = activeScope.startsWith("run:");
      const title = data.turn?.title || scopeDisplayTitle(payload, currentLocale);
      const turn = h(doc, "div", { class: "av-map-turn", dataset: { atlasChangeTurn: 1 }, title },
        h(doc, "span", { text: data.turn || run ? bi("本轮任务", "This turn") : bi("对比范围", "Comparison") }),
        run ? turnTime() : h(doc, "strong", { text: title }),
        run ? h(doc, "div", { class: "av-map-run-id", text: title }) : turnTime(),
        h(doc, "div", { text: bi("修改 ", "Changed ") + [...graph.files.values()].filter(isChanged).length + bi(" 个文件", " files") }),
        h(doc, "div", { class: "av-map-totals", text: relationSummary(data.changeMap.edges) || bi("无关系增删", "No link changes") }));
      place(turn, 20, centerY - 114, 210, 228, "@turn");
    }
    visible.forEach((n, i) => {
      const y = atY(i, visible.length);
      nodeCard(n, centerX, y, false, n.id);
      if (local || !isChanged(n)) return;
      board.addWire({ d: "M230 " + centerY + " C278 " + centerY + ",266 " + y + "," + centerX + " " + y,
        from: "@turn", to: n.id, marker: "none", cls: "av-map-edit" });
    });
    const y0 = atY(visible.indexOf(focus), visible.length);
    related.forEach(({ peer, incoming, rows, internal }, i) => {
      const y = atY(i, related.length);
      const key = "peer:" + i;
      const inspect = () => {
        state.selected = { kind: "delta", id: focus.id, data: focus };
        state.codeTab = "source";
        renderInspector();
        const line = inspector.querySelector?.('[data-atlas-link-to="' + focus.links.findIndex(x => x.row === rows[0]) + '"]');
        line?.scrollIntoView?.({ block: "nearest" });
      };
      const summary = relationSummary(rows);
      if (internal) {
        const details = h(doc, "button", { type: "button", class: "av-map-card av-map-internal", onClick: ev => { ev.stopPropagation(); inspect(); } },
          h(doc, "strong", { text: bi("内部关系", "Internal links") }),
          h(doc, "span", { text: summary, title: summary }));
        place(details, rightX, y - 42, cardWidth, 84);
      } else nodeCard(peer, rightX, y, true, key);
      const x = centerX + cardWidth;
      const mid = x + 68;
      const start = x + " " + y0;
      const end = rightX + " " + y;
      const bend = mid + " " + y0 + "," + (mid - 36) + " " + y;
      const d = incoming ? "M" + end + " H" + mid + " C" + mid + " " + y + "," + (mid - 36) + " " + y0 + "," + start
        : "M" + start + " C" + bend + "," + mid + " " + y + " H" + rightX;
      const added = rows.every(r => r.change === "added"), dropped = rows.every(r => r.change === "removed");
      const marker = internal ? "none" : added ? "url(#arr-add)" : dropped ? "url(#arr-drop)" : "url(#arr-def)";
      board.addWire({ d, from: incoming ? key : focus.id, to: incoming ? focus.id : key, marker,
        cls: internal ? "av-map-inner" : added ? "is-added" : dropped ? "av-map-drop" : "",
        label: internal ? bi("展开明细", "Details") : (incoming ? "← " : "") + summary + (incoming ? "" : " →"),
        labelTitle: summary, labelX: x + 105, labelY: y, onClick: inspect });
    });
    if (!related.length) place(h(doc, "div", { class: "av-map-empty",
      text: local ? bi("未识别到直接关系", "No direct links detected") : bi("此对象没有新增或移除的关系", "No links added or removed") }),
      rightX, centerY - 32, cardWidth, 64);
    renderInspector();
  }

  function renderChangeInspector(n, kicker, title, body) {
    const local = mapView.local;
    const gone = n.change === "removed" && (n.level === "1d" || n.level === "2d" || !findFile(n.f.path));
    kicker.textContent = n.level.toUpperCase() + " · " + mapStatus(n);
    title.textContent = n.title;
    const buttons = h(doc, "div", { class: "av-map-tools" });
    const canLocate = !gone && (n.level !== "4d" || findModule(n.id));
    if (canLocate) {
      buttons.append(mapButton(bi("在架构中定位 ↗", "Locate in architecture ↗"), () => locateNode(n), { atlasLocate: 1 }));
      if (local?.id !== n.id) buttons.append(mapButton(bi("局部关系", "Direct links"), () => {
        mapView.local = { id: n.id, path: n.f.path };
        mapView.page = 0;
        state.selected = null;
        renderAll();
      }, { atlasNeighbors: 1 }));
    }
    if (!local && n.level !== "1d") {
      const next = n.level === "4d" ? "3d" : n.level === "3d" ? "2d" : "1d";
      buttons.append(mapButton(bi("下钻 ", "Open ") + next.toUpperCase(), () => {
        mapView.anchor = anchorOf(n);
        changeLevel(next);
      }, { atlasChangeDrill: next }));
    }
    body.append(buttons);
    if (n.level === "1d" || n.level === "2d") {
      body.append(h(doc, "p", { class: "av-map-location", text: n.id }));
    } else {
      for (const file of n.files.values()) {
        body.append(mapButton(file.path, () => {
          mapView.anchor = { path: file.path };
          mapView.local = null;
          changeLevel("2d");
        }, {}, { class: "av-map-file" }));
      }
    }
    const rows = [...n.links.map(link => link.row), ...n.internal];
    if (rows.length) {
      body.append(h(doc, "h4", { text: local ? bi("当前直接关系", "Direct links") : bi("关系变化", "Link changes") }));
      for (const [i, row] of rows.entries()) {
        const old = row.change === "removed";
        const mark = old ? bi("移除", "Removed") : row.change === "added" ? bi("新增", "Added") : "";
        const line = row.line ? " · " + (old ? bi("改前 ", "Before ") : "") + "L" + row.line : "";
        const endpoint = (id, path) => !id ? basename(path) : id.endsWith("#<module>") ? basename(path) : id.split("#").pop();
        const label = endpoint(row.source, row.sourcePath) + " → " + endpoint(row.target, row.targetPath);
        const open = () => {
          mapView.returnToMap = true;
          drillIntoFile(row.sourcePath, row.source);
        };
        const canOpen = findFile(row.sourcePath)?.change !== "removed" && findFile(row.sourcePath);
        body.append(h(doc, canOpen ? "button" : "div", { type: "button", class: "av-map-link is-" + row.change,
          dataset: { atlasLinkTo: i >= n.links.length ? -1 : i }, onClick: canOpen ? open : undefined,
          title: (row.source || row.sourcePath) + " → " + (row.target || row.targetPath) },
          h(doc, "span", { text: mark + " " + relationKind(row.kind) + (row.count > 1 ? " ×" + row.count : "") + line }),
          h(doc, "div", { text: label })));
      }
    }
    if (n.level === "1d" || n.level === "2d") {
      mountCodeViewer(body, { path: n.f.path, symbolId: n.sid, allowSymbolDiff: !!n.sid && isChanged(n) });
    }
  }

  function renderFlowView() {
    clearStage();
    const data = ov();
    if (!data) {
      stage.append(h(doc, "div", { class: "av-empty", text: bi("正在等待图谱数据…", "Waiting for graph data…") }));
      return;
    }
    if (data.changeMap && !mapView.reading) {
      if (data.changeMap.available) return renderChangeMap(data);
      renderMapBar(data, {});
      stage.append(h(doc, "div", { class: "av-empty av-map-unavailable" },
        turnTime(),
        h(doc, "div", { text: payload.timelinePending
          ? bi("正在读取当前工作区的改动记录…", "Loading workspace changes…")
          : bi("当前范围缺少前后版本，无法绘制改动关系。", "This scope has no before/after snapshots for a change map.") }),
        mapButton(bi("查看架构总览", "Open architecture"), () => switchMode("arch"))));
      state.selected = null;
      return renderInspector();
    }
    if (data.changeMap) stage.append(h(doc, "div", { class: "av-map-bar" }, returnToMapButton(), riskButton(false), exportPrButton()));
    else stage.append(h(doc, "div", { class: "av-map-bar" },
      h(doc, "div", { class: "av-map-unavailable",
        text: bi("缺少改动前后的关系记录，无法判断调用增删。", "Before/after evidence unavailable. Link changes are unknown.") }),
      exportPrButton()));
    const scroll = h(doc, "div", { class: "av-stage-scroll" });
    stage.append(scroll);

    const impact = data.impact || { scale: "local", label: localizeScale("local", null, currentLocale), changedFileCount: 0, changedModuleCount: 0 };
    const turn = data.turn;

    const filteredFlows = visibleFlows(data);

    const banner = h(doc, "section", { class: "av-flow-banner", dataset: { atlasFlowBanner: "1" } });
    const topRow = h(doc, "div", { class: "av-flow-banner-top" });
    if (turn?.kind && localizeKind(turn.kind, currentLocale)) {
      topRow.append(h(doc, "span", { class: `av-pill av-kind-${turn.kind}`, text: localizeKind(turn.kind, currentLocale) }));
    }
    topRow.append(h(doc, "span", {
      class: `av-pill av-scale-${impact.scale}`,
      dataset: { atlasImpactScale: impact.scale },
      text: localizeScale(impact.scale, impact.label, currentLocale),
    }));
    topRow.append(h(doc, "div", {
      class: "av-flow-banner-title",
      text: turn?.title || scopeDisplayTitle(payload, currentLocale),
    }));
    const when = turnTime();
    if (when) topRow.append(when);

    const changedMods = (data.modules || []).filter(m => m.change !== "unchanged");
    if (changedMods.length > 1) {
      const sel = h(doc, "select", {
        class: "av-mod-select",
        dataset: { atlasFlowModFilter: "1" },
        onChange: ev => {
          state.flowModuleFilter = ev.target.value;
          state.selectedFlowIdx = 0;
          state.selectedStepIdx = 0;
          renderAll();
        },
      });
      sel.append(h(doc, "option", { value: "", text: bi(`全部改动板块 (${changedMods.length})`, `All changed modules (${changedMods.length})`), selected: !state.flowModuleFilter }));
      for (const m of changedMods) {
        sel.append(h(doc, "option", {
          value: m.id,
          text: bi(`${m.name} (${m.changedCount} 文件)`, `${m.name} (${m.changedCount} files)`),
          selected: state.flowModuleFilter === m.id,
        }));
      }
      topRow.append(sel);
    }
    banner.append(topRow);

    if (turn?.beforeAfter) {
      banner.append(h(doc, "div", { class: "av-ba-grid" },
        h(doc, "div", { class: "av-ba-box" },
          h(doc, "div", { class: "av-ba-kicker", text: bi("改前（Before）", "Before") }),
          h(doc, "div", { text: turn.beforeAfter.before }),
        ),
        h(doc, "div", { class: "av-ba-arrow", text: "→" }),
        h(doc, "div", { class: "av-ba-box" },
          h(doc, "div", { class: "av-ba-kicker", text: bi("改后（After）", "After") }),
          h(doc, "div", { text: turn.beforeAfter.after }),
        ),
      ));
    } else if (turn?.summary) {
      banner.append(h(doc, "div", { style: "font-size:12.5px;color:var(--text-muted);", text: turn.summary }));
    }

    if (impact.scale === "cross_module" || impact.scale === "architectural") {
      const skel = h(doc, "div", { class: "av-skeleton-bar", dataset: { atlasReviewSkeleton: "1" } });
      skel.append(h(doc, "span", {
        class: "av-skel-chip",
        text: bi(
          `波及 ${impact.changedModuleCount} 个板块 · ${impact.changedFileCount} 文件`,
          `${impact.changedModuleCount} module${impact.changedModuleCount === 1 ? "" : "s"} · ${impact.changedFileCount} file${impact.changedFileCount === 1 ? "" : "s"}`,
        ),
      }));
      if (impact.addedModules?.length) {
        skel.append(h(doc, "span", { class: "av-skel-chip", text: bi(`+新增板块: ${impact.addedModules.join(", ")}`, `+Added: ${impact.addedModules.join(", ")}`) }));
      }
      if (impact.retiredModules?.length) {
        skel.append(h(doc, "span", { class: "av-skel-chip is-danger", text: bi(`-退役板块: ${impact.retiredModules.join(", ")}`, `-Retired: ${impact.retiredModules.join(", ")}`) }));
      }
      if (impact.bypassCallerCount > 0) {
        skel.append(h(doc, "span", { class: "av-skel-chip is-warn", text: bi(`⚠ 旁路波及 ${impact.bypassCallerCount} 处未改动调用方`, `⚠ ${impact.bypassCallerCount} untouched caller${impact.bypassCallerCount === 1 ? "" : "s"}`) }));
      }
      if (impact.boundaryViolationCount > 0) {
        skel.append(h(doc, "span", { class: "av-skel-chip is-danger", text: bi(`⚠ 越界/敏感依赖 ${impact.boundaryViolationCount}`, `⚠ Boundary / sensitive ${impact.boundaryViolationCount}`) }));
      }
      if (impact.orphanCount > 0) {
        skel.append(h(doc, "span", { class: "av-skel-chip is-warn", text: bi(`孤儿导出 ${impact.orphanCount}`, `Orphan exports ${impact.orphanCount}`) }));
      }
      if (impact.newEffectCount > 0) {
        skel.append(h(doc, "span", { class: "av-skel-chip is-warn", text: bi(`新增副作用 ${impact.newEffectCount}`, `New side effects ${impact.newEffectCount}`) }));
      }
      banner.append(skel);
    }
    scroll.append(banner);

    if (!filteredFlows.length) {
      scroll.append(h(doc, "div", { class: "av-empty" },
        h(doc, "div", { text: bi("当前时间片暂无代码改动，可直接浏览整仓功能层→函数层架构总览。", "No code changes in this scope. Switch to the 4D → 1D Architecture view to explore the repo.") }),
        h(doc, "button", {
          type: "button",
          class: "av-btn-primary",
          text: bi("进入功能层总览 →", "Open Functional Overview (4D) →"),
          onClick: () => switchMode("arch"),
        }),
      ));
      state.selected = null;
      renderInspector();
      return;
    }

    if (state.selectedFlowIdx >= filteredFlows.length) state.selectedFlowIdx = 0;
    const activeFlow = filteredFlows[state.selectedFlowIdx];
    if (activeFlow && state.selectedStepIdx >= activeFlow.steps.length) state.selectedStepIdx = 0;
    const isNarrowViewport = typeof window !== "undefined" && Number(window.innerWidth) > 0 && window.innerWidth <= 680;
    if (activeFlow && !isNarrowViewport && (!state.selected || state.selected.kind !== "step")) {
      state.selected = flowSelection(activeFlow, state.selectedStepIdx);
    }

    const flowsList = h(doc, "div", { class: "av-flows-list" });
    filteredFlows.forEach((flow, fIdx) => {
      const group = h(doc, "section", { class: "av-flow-group", dataset: { atlasFlow: flow.id } });
      const fTitle = localizeFlowTitle(flow, currentLocale);
      const fTrigger = localizeFlowTrigger(flow, currentLocale);
      group.append(h(doc, "div", { class: "av-flow-group-head" },
        h(doc, "div", null,
          h(doc, "div", { class: "av-flow-group-title", text: fTitle }),
          fTrigger ? h(doc, "div", { class: "av-flow-group-trigger", text: fTrigger }) : null,
        ),
        h(doc, "span", {
          class: flow.source === "ai" ? "av-badge-ai" : "av-search-tag",
          text: flow.source === "ai" ? bi("AI 语义流程", "AI Flow") : bi("静态调用推导", "Static Call Chain"),
        }),
      ));

      const ribbon = h(doc, "div", { class: "av-step-ribbon" });
      flow.steps.forEach((step, sIdx) => {
        if (sIdx > 0) {
          ribbon.append(h(doc, "div", { class: "av-step-arrow-col" },
            h(doc, "span", { class: "av-step-arrow-glyph", text: "→" }),
            h(doc, "span", { text: localizeLink(step.verifiedLink, currentLocale) }),
          ));
        }
        const isSel = state.selected?.kind === "step" && state.selected.id === `${flow.id}:${sIdx}`;
        const mod = findModule(step.moduleId);
        const sub = step.submoduleId ? findSubmodule(step.submoduleId) : null;
        const fileRef = step.symbolName ? `${basename(step.path)}#${step.symbolName}` : basename(step.path);
        const scopeRef = [sub?.name, mod?.name || step.moduleId].filter(Boolean).join(" · ");
        const coordText = scopeRef ? `${fileRef} · ${scopeRef}` : fileRef;

        let cardCls = "av-step-card";
        if (isSel) cardCls += " is-selected";
        if (step.change === "added") cardCls += " is-added";
        else if (step.change === "modified") cardCls += " is-changed";

        const selectStep = () => {
          state.selectedFlowIdx = fIdx;
          state.selectedStepIdx = sIdx;
          state.codeTab = step.symbolId ? "symbolDiff" : "diff";
          state.selected = flowSelection(flow, sIdx);
          renderAll();
        };
        const stepNote = localizeStepChangeNote(step, currentLocale);
        ribbon.append(h(doc, "div", {
          class: cardCls,
          tabindex: "0",
          role: "button",
          "aria-label": bi(`步骤 ${sIdx + 1}：${step.label}`, `Step ${sIdx + 1}: ${step.label}`),
          "aria-selected": isSel ? "true" : "false",
          dataset: { atlasFlowStep: `${fIdx}:${sIdx}` },
          onClick: selectStep,
          onKeydown: ev => {
            if (ev.key === "Enter" || ev.key === " ") {
              if (typeof ev.preventDefault === "function") ev.preventDefault();
              selectStep();
            }
          },
        },
          h(doc, "div", { class: "av-step-top" },
            h(doc, "span", { class: "av-step-num", text: String(sIdx + 1) }),
            h(doc, "span", { class: "av-step-label", text: step.label, title: step.label }),
            step.change && step.change !== "unchanged"
              ? h(doc, "span", { class: `av-pill av-chg-${step.change}`, text: changeLabel(step.change, currentLocale) })
              : null,
          ),
          h(doc, "div", { class: "av-step-loc", text: coordText, title: `${step.path}${step.symbolName ? "#" + step.symbolName : ""} (${[mod?.name || step.moduleId, sub?.name].filter(Boolean).join(" › ")})` }),
          step.summary ? h(doc, "div", { class: "av-step-sub", text: step.summary, title: step.summary }) : null,
          stepNote ? h(doc, "div", { class: "av-step-note", text: stepNote }) : null,
          step.riskCount > 0
            ? h(doc, "div", { class: "av-step-risks" },
              h(doc, "span", { class: `av-skel-chip ${step.highRisk ? "is-danger" : "is-warn"}`, text: bi(`⚠ ${step.riskCount} 风险提示`, `⚠ ${step.riskCount} risk${step.riskCount === 1 ? "" : "s"}`) }),
            )
            : null,
        ));
      });
      group.append(ribbon);
      flowsList.append(group);
    });
    scroll.append(flowsList);

    const allRisks = data.changeMap ? [] : data.risks || [];
    if (allRisks.length > 0 && (impact.scale !== "local" || allRisks.some(r => r.severity === "high"))) {
      const riskSec = h(doc, "section", { class: "av-flow-group", style: "margin-top:14px;" },
        h(doc, "div", { class: "av-flow-group-head" },
          h(doc, "div", { class: "av-flow-group-title", text: bi(`本次边界与潜在 Bug 检查点 (${allRisks.length})`, `Boundary & Potential Risk Checkpoints (${allRisks.length})`) }),
        ),
      );
      for (const risk of allRisks.slice(0, 12)) riskSec.append(renderRiskCard(risk));
      scroll.append(riskSec);
    }

    renderInspector();
  }

  // ---------------- VIEW 2: Left-to-Right Spatial Architecture Schematic (4D -> 3D -> 2D -> 1D) ----------------
  function renderArchView() {
    clearStage();
    const data = ov();
    if (!data) {
      stage.append(h(doc, "div", { class: "av-empty", text: bi("正在等待图谱数据…", "Waiting for graph data…") }));
      return;
    }

    if (data.mode === "2d" && state.level === "4d") {
      state.level = "2d";
      state.moduleId = data.modules[0]?.id || null;
    }

    // Breadcrumb & Spatial Navigation Bar (single-row crisp bar + compact AI menu on narrow stages!)
    const crumbs = h(doc, "div", { class: "av-crumb-bar", dataset: { atlasBreadcrumbs: "1" } });
    const trail = h(doc, "div", { class: "av-crumb-trail" },
      h(doc, "button", { type: "button", class: "av-nav-btn", text: "←", title: bi("后退 (Alt+←)", "Back (Alt+←)"), disabled: state.historyIdx <= 0, onClick: goBack }),
      h(doc, "button", { type: "button", class: "av-nav-btn", text: "→", title: bi("前进 (Alt+→)", "Forward (Alt+→)"), disabled: state.historyIdx >= state.history.length - 1, onClick: goForward }),
    );

    if (data.mode !== "2d") {
      trail.append(h(doc, "button", {
        type: "button",
        class: `av-crumb${state.level === "4d" ? " is-current" : ""}`,
        onClick: () => { if (state.level !== "4d") pushArchNav({ level: "4d" }); },
      }, h(doc, "span", { class: "av-dim-tag", text: localizeLayer("4d", currentLocale) }), h(doc, "span", { class: "av-crumb-text", text: bi("整仓总览", "Overview") })));
    }
    if (state.moduleId && (state.level === "3d" || state.level === "2d" || state.level === "1d")) {
      const mod = findModule(state.moduleId);
      if (data.mode !== "2d") trail.append(h(doc, "span", { class: "av-crumb-sep", text: "›" }));
      const has3d = (data.submodules || []).some(s => s.moduleId === state.moduleId);
      const modLabel = mod?.name || state.moduleId;
      trail.append(h(doc, "button", {
        type: "button",
        class: `av-crumb${state.level === "3d" || (!has3d && state.level === "2d") ? " is-current" : ""}`,
        title: modLabel,
        onClick: () => drillIntoModule(state.moduleId),
      }, h(doc, "span", { class: "av-dim-tag", text: localizeLayer(has3d ? "3d" : "2d", currentLocale) }), h(doc, "span", { class: "av-crumb-text", text: modLabel })));
    }
    if (state.submoduleId && (state.level === "2d" || state.level === "1d")) {
      const sub = findSubmodule(state.submoduleId);
      const subLabel = sub?.name || state.submoduleId;
      trail.append(
        h(doc, "span", { class: "av-crumb-sep", text: "›" }),
        h(doc, "button", {
          type: "button",
          class: `av-crumb${state.level === "2d" ? " is-current" : ""}`,
          title: subLabel,
          onClick: () => drillIntoSubmodule(state.moduleId, state.submoduleId),
        }, h(doc, "span", { class: "av-dim-tag", text: localizeLayer("2d", currentLocale) }), h(doc, "span", { class: "av-crumb-text", text: subLabel })),
      );
    }
    if (state.filePath && state.level === "1d") {
      const fname = basename(state.filePath);
      trail.append(
        h(doc, "span", { class: "av-crumb-sep", text: "›" }),
        h(doc, "span", { class: "av-crumb is-current", title: state.filePath },
          h(doc, "span", { class: "av-dim-tag", text: localizeLayer("1d", currentLocale) }), h(doc, "span", { class: "av-crumb-text", text: fname })),
      );
    }

    const actions = h(doc, "div", { class: "av-crumb-actions" });
    const aiButtons = [];
    const closeAiMenu = () => {
      state.aiMenuOpen = false;
      if (activeAiMenuEl) activeAiMenuEl.classList.remove("is-open");
    };

    const layer = state.level;
    const dimSpec = onAnnotate ? null : buildCurrentDimAnnotateSpec(data);
    const icon = hostCaps.canDispatchAgent ? "⚡" : "✨";
    if (!repositoryScope() && (onAnnotate || dimSpec)) {
      const progress = dimSpec ? ` (${dimSpec.annotated}/${dimSpec.total})` : "";
      const layerName = dimSpec?.dimLabel || localizeLayer(layer, currentLocale);
      const filled = dimSpec && dimSpec.total > 0 && dimSpec.annotated >= dimSpec.total;
      const title = filled
        ? bi(`重补${layerName}${progress}`, `Refresh ${layerName}${progress}`)
        : bi(`补全${layerName}${progress}`, `Annotate ${layerName}${progress}`);
      aiButtons.push(h(doc, "button", {
        type: "button",
        class: "av-ai-nudge-btn",
        dataset: { atlasAiPromptBtn: layer },
        title: onAnnotate ? title : hostCaps.canDispatchAgent
          ? bi(`点击派发 Agent 补全当前${layerName}`, `Dispatch an agent to annotate ${layerName}`)
          : bi(`点击获取或复制当前${layerName}的精准 AI 补全指令`, `Copy a targeted AI prompt for ${layerName}`),
        text: onAnnotate ? title : `${icon} ${title}`,
        onClick: ev => {
          ev.stopPropagation();
          closeAiMenu();
          if (onAnnotate) void annotateNative({ scope: "layer", layer });
          else openAnnotateModal(dimSpec);
        },
      }));
    }

    if (state.level === "4d" || (data.mode === "2d" && state.level === "2d")) {
      aiButtons.push(h(doc, "button", {
        type: "button",
        class: "av-annotate-all-btn",
        dataset: { atlasAnnotateAll: "1" },
        title: onAnnotate
          ? (currentLocale === "en" ? "Start annotation across all four layers" : "启动全仓四层标注")
          : bi("一次性从功能层到核心函数层全仓补全说明（含测试目录，支持断点续跑）", "Annotate all four layers (including tests) in resumable batches"),
        text: bi("🚀 全仓四层补全", "Annotate all four layers"),
        onClick: ev => {
          ev.stopPropagation();
          closeAiMenu();
          if (onAnnotate) void annotateNative({ scope: "all" });
          else openAnnotateModal(buildFullRepoAnnotateSpec(data));
        },
      }));
    }

    if (aiButtons.length) {
      const aiMenu = h(doc, "div", { class: `av-ai-menu${aiButtons.length > 1 ? " has-multi" : ""}` });
      const menuTrigger = h(doc, "button", {
        type: "button",
        class: "av-ai-menu-trigger",
        dataset: { atlasAiMenuBtn: "1" },
        text: onAnnotate ? bi("AI 注释 ▾", "AI annotations ▾") : hostCaps.canDispatchAgent ? bi("⚡ AI 注释 ▾", "⚡ AI Notes ▾") : bi("✨ AI 注释 ▾", "✨ AI Notes ▾"),
        onClick: ev => {
          ev.stopPropagation();
          state.aiMenuOpen = !state.aiMenuOpen;
          state.scopeOpen = false;
          state.searchOpen = false;
          renderPopovers();
          aiMenu.classList.toggle("is-open", state.aiMenuOpen);
        },
      });
      const menuItems = h(doc, "div", { class: "av-ai-menu-items" }, aiButtons);
      aiMenu.append(menuTrigger, menuItems);
      activeAiMenuEl = aiMenu;
      actions.append(aiMenu);
    }

    if ((data.impact?.changedFileCount || 0) > 0) {
      actions.append(h(doc, "button", {
        type: "button",
        class: `av-chip-btn${state.onlyChanged ? " is-active" : ""}`,
        text: state.onlyChanged ? bi("仅看变动项 ✓", "Changed only ✓") : bi("只看变动项", "Changed only"),
        onClick: () => { state.onlyChanged = !state.onlyChanged; renderArchView(); },
      }));
    }

    if (mapView.returnToMap) trail.prepend(returnToMapButton());
    actions.append(riskButton(true), exportPrButton());
    crumbs.append(trail, actions);
    stage.append(crumbs);

    const dirLabel = state.level === "4d"
      ? bi("滚轮缩放 · 拖拽平移 · 左(入口) → 右(依赖)", "Wheel zoom · Drag pan · Left (Entry) → Right (Deps)")
      : state.level === "3d"
        ? bi("滚轮缩放 · 外部上游 → 功能板块边界 → 外部依赖", "Wheel zoom · Upstream → Module Boundary → Downstream")
        : state.level === "2d"
          ? bi("滚轮缩放 · 外部调用 → 代码文件流 → 外部依赖", "Wheel zoom · Callers → File Flow → Dependencies")
          : bi("滚轮缩放 · 左(入口) → 右(辅助) · 点连线/端口查看调用语义", "Wheel zoom · Left (Entry) → Right (Helpers) · Click edges/ports to trace");

    if (state.level === "4d") renderLevel4D(data, dirLabel);
    else if (state.level === "3d") renderLevel3D(data, dirLabel);
    else if (state.level === "2d") renderLevel2D(data, dirLabel);
    else renderLevel1D(data, dirLabel);

    renderInspector();
  }

  // ---- 4D Spatial Left-to-Right Schematic ----
  function renderLevel4D(data, hintText = "") {
    const primaryLayerIds = new Set((data.layers || []).filter(l => l.emphasis !== "peripheral").map(l => l.id));
    const layerRank = new Map((data.layers || []).map(l => [l.id, l.rank]));

    let prodMods = (data.modules || []).filter(m => primaryLayerIds.has(m.layerId));
    let testMods = (data.modules || []).filter(m => !primaryLayerIds.has(m.layerId));
    if (state.onlyChanged) {
      prodMods = prodMods.filter(m => m.change !== "unchanged");
      testMods = testMods.filter(m => m.change !== "unchanged");
    }
    if (!prodMods.length && testMods.length) {
      prodMods = testMods;
      testMods = [];
    }

    const prodIds = new Set(prodMods.map(m => m.id));
    const prodRels = (data.relations || []).filter(r => prodIds.has(r.from) && prodIds.has(r.to));

    const items = prodMods.map(m => ({
      id: m.id,
      mod: m,
      hintCol: layerRank.get(m.layerId) ?? 1,
      sortWeight: m.fileCount + (m.change !== "unchanged" ? 1000 : 0),
    }));
    const columns = computeLeftToRightColumns(items, prodRels, { maxCols: 4, maxPerCol: 5, respectHint: true });

    const NODE_W = 258, NODE_H = 148, COL_GAP = 168, ROW_GAP = 28;
    const PAD_X = 72, PAD_TOP = 116, PAD_BOTTOM = 104;

    const maxRows = Math.max(1, ...columns.map(c => c.length));
    const contentH = maxRows * NODE_H + (maxRows - 1) * ROW_GAP;
    const boardW = Math.max(820, PAD_X * 2 + columns.length * NODE_W + Math.max(0, columns.length - 1) * COL_GAP);
    const boardH = Math.max(480, PAD_TOP + contentH + PAD_BOTTOM);

    const viewKey = JSON.stringify(["4d", state.onlyChanged]);
    const board = createSpatialBoard(boardW, boardH, viewKey, {
      hintText,
      onBackgroundClick: () => { state.selected = null; board.applyHighlight(null); renderInspector(); },
    });
    activeBoardCleanup = board.viewport._cleanupPan;

    // Position nodes & column headers
    const boxes = new Map();
    const labelObstacles = [];
    const hasIn = new Set(prodRels.map(r => r.to));
    const hasOut = new Set(prodRels.map(r => r.from));

    const colTitles = columns.length === 1
      ? [bi("核心架构板块", "Core Architecture")]
      : columns.length === 2
        ? [bi("上游入口与调用层", "Entrypoints & Callers"), bi("核心实现与底座", "Core & Engine")]
        : columns.length === 3
          ? [bi("入口与交互", "Entry & UI"), bi("核心业务主干", "Core Backbone"), bi("支撑与底层引擎", "Support & Engine")]
          : columns.map((_, i) => i === 0 ? bi("入口与交互", "Entry & UI") : i === columns.length - 1 ? bi("底层引擎与底座", "Engine & Foundation") : bi(`核心流转 L${i}`, `Core Flow L${i}`));

    columns.forEach((col, ci) => {
      const cx = PAD_X + ci * (NODE_W + COL_GAP);
      const colH = col.length * NODE_H + (col.length - 1) * ROW_GAP;
      const startY = PAD_TOP + (contentH - colH) / 2;
      const hdrTop = PAD_TOP - 34;

      const hdr = h(doc, "div", { class: "av-col-header" },
        h(doc, "span", { text: colTitles[ci] || bi(`层级 ${ci + 1}`, `Tier ${ci + 1}`) }),
        h(doc, "span", { class: "av-col-header-line" }),
      );
      hdr.style.left = `${cx}px`;
      hdr.style.top = `${hdrTop}px`;
      hdr.style.width = `${NODE_W}px`;
      board.world.append(hdr);
      labelObstacles.push({ x: cx, y: hdrTop - 4, w: NODE_W, h: 24 });

      col.forEach((item, ri) => {
        const mod = item.mod;
        const cy = startY + ri * (NODE_H + ROW_GAP);
        const box = { x: cx, y: cy, w: NODE_W, h: NODE_H, col: ci, row: ri };
        boxes.set(mod.id, box);
        board.setBox(mod.id, box);
        labelObstacles.push({ x: cx, y: cy, w: NODE_W, h: NODE_H });

        const isSel = state.selected?.kind === "module" && state.selected.id === mod.id;
        let cls = "av-node";
        if (mod.change === "added") cls += " is-added";
        else if (mod.change === "modified") cls += " is-changed";
        else if (mod.change === "removed") cls += " is-removed";
        if (isSel) cls += " is-selected";

        const metaBits = [];
        if (mod.change !== "unchanged") {
          metaBits.push(h(doc, "span", { class: `av-dot av-dot-${mod.change}` }));
          metaBits.push(h(doc, "span", { text: mod.changedCount ? bi(`${mod.changedCount}改`, `${mod.changedCount} chg`) : changeLabel(mod.change, currentLocale) }));
        }
        metaBits.push(h(doc, "span", { text: bi(`${mod.fileCount}文件`, `${mod.fileCount}f`) }));

        const summaryText = describeModuleSummary(mod, currentLocale);
        const caps = (mod.capabilities || []).slice(0, 3);

        const selectMod = () => {
          state.selected = { kind: "module", id: mod.id, data: mod };
          for (const el of board.nodeRegistry.values()) {
            el.classList.remove("is-selected");
            if (el.getAttribute?.("role") === "button") el.setAttribute("aria-selected", "false");
          }
          card.classList.add("is-selected");
          card.setAttribute("aria-selected", "true");
          board.applyHighlight(mod.id);
          renderInspector();
        };
        const card = h(doc, "article", {
          class: cls,
          dataset: { atlasModule: mod.id },
          onMouseEnter: () => board.applyHighlight(mod.id),
          onMouseLeave: () => board.applyHighlight(null),
          onClick: ev => { ev.stopPropagation(); selectMod(); },
          onDblClick: ev => { ev.stopPropagation(); drillIntoModule(mod.id); },
        },
          h(doc, "span", { class: `av-port-dot is-left${hasIn.has(mod.id) ? " has-link" : ""}` }),
          h(doc, "span", { class: `av-port-dot is-right${hasOut.has(mod.id) ? " has-link" : ""}` }),
          h(doc, "div", { class: "av-node-top" },
            h(doc, "span", { class: "av-node-name", text: mod.name, title: `${mod.name} (${mod.id})` }),
            h(doc, "span", { class: "av-node-meta" }, metaBits),
          ),
          h(doc, "div", { class: "av-node-summary", text: summaryText }),
          caps.length ? h(doc, "div", { class: "av-caps" }, caps.map(c => h(doc, "span", { class: "av-cap", text: c }))) : h(doc, "div", { class: "av-caps" }),
          h(doc, "div", { class: "av-node-foot" },
            h(doc, "span", { class: "av-node-foot-left" },
              mod.annotationSource === "ai"
                ? h(doc, "span", { class: "av-dot av-dot-ai", title: bi("AI 语义抽象", "AI semantic annotation") })
                : renderSourceBadge(doc, mod.annotationSource, false, currentLocale),
              h(doc, "span", { text: mod.scope }),
              mod.stale ? h(doc, "span", { class: "av-badge-stale", text: bi("待更新", "Stale") }) : null,
            ),
            mod.change !== "removed"
              ? h(doc, "button", {
                type: "button",
                class: "av-drill-btn",
                dataset: { atlasDrillMod: mod.id },
                text: mod.hasSubmodules
                  ? bi(`进入结构层 (${mod.submoduleCount}) →`, `Structural 3D (${mod.submoduleCount}) →`)
                  : bi("进入代码层 →", "Code 2D →"),
                onClick: ev => { ev.stopPropagation(); drillIntoModule(mod.id); },
              })
              : h(doc, "span", { text: bi("已退役", "Retired") }),
          ),
        );
        card.style.left = `${cx}px`;
        card.style.top = `${cy}px`;
        card.style.width = `${NODE_W}px`;
        card.style.height = `${NODE_H}px`;
        board.world.append(card);
        board.nodeRegistry.set(mod.id, card);
        board.bindKeyboardNode(card, {
          id: mod.id,
          label: bi(`功能板块 ${mod.name}（${mod.fileCount} 文件）`, `Module ${mod.name} (${mod.fileCount} files)`),
          onSelect: selectMod,
          onDrill: mod.change !== "removed" ? () => drillIntoModule(mod.id) : null,
        });
      });
    });

    // Draw L->R schematic edges with log-scaled thickness & obstacle-aware gutter pills
    const counters = { same: 0, skip: 0, back: 0 };
    const placedLabels = [];
    for (const rel of prodRels) {
      const a = boxes.get(rel.from);
      const b = boxes.get(rel.to);
      if (!a || !b) continue;
      const geom = routeSchematicEdge(a, b, counters, { corridorTop: PAD_TOP - 52, corridorBottom: PAD_TOP + contentH + 14 });
      const sw = computeEdgeStroke(rel.calls, rel.imports);
      const cls = [
        rel.protocol ? "is-proto" : "",
        !rel.primary && !rel.protocol ? "is-secondary" : sw.tier,
        rel.change === "added" ? "is-added" : rel.change === "modified" ? "is-modified" : "",
      ].filter(Boolean).join(" ");

      const showPill = rel.primary || rel.protocol || prodRels.length <= 8;
      let pillText = "";
      if (showPill) {
        if (rel.label) pillText = relationLabel(rel, true);
        else if (rel.protocol) pillText = bi("协议桥接", "Protocol bridge");
        else pillText = rel.calls ? bi(`${rel.calls} 调用`, `${rel.calls} calls`) : bi(`${rel.imports} 导入`, `${rel.imports} imports`);
      }
      const lblPos = placeEdgeLabel(geom.labelX, geom.labelY, pillText, labelObstacles, placedLabels);
      board.addWire({
        d: geom.d,
        from: rel.from,
        to: rel.to,
        edgeKey: `${rel.from}->${rel.to}`,
        cls,
        strokeWidth: rel.protocol ? Math.max(1.7, sw.width) : sw.width,
        marker: rel.protocol ? "url(#arr-proto)" : "url(#arr-def)",
        litMarker: rel.protocol ? "url(#arr-proto)" : rel.change === "added" ? "url(#arr-add)" : rel.change === "modified" ? "url(#arr-mod)" : "url(#arr-lit)",
        label: pillText,
        labelTitle: relationLabel(rel) || pillText,
        labelX: lblPos.x,
        labelY: lblPos.y,
        isProto: Boolean(rel.protocol),
        onClick: () => {
          state.selected = { kind: "edge", id: `${rel.from}->${rel.to}`, data: { edge: rel, dim: "4d" } };
          board.applyHighlight(null);
          renderInspector();
        },
      });
    }

    // Peripheral test modules dock quietly in bottom-right floor drawer so they never hijack main spine.
    if (testMods.length) {
      const dockKey = "4d:tests";
      const open = state.expandedTrays.has(dockKey);
      const dock = h(doc, "div", { class: "av-floor-dock", onClick: ev => ev.stopPropagation() });
      if (open) {
        const drawer = h(doc, "div", { class: "av-dock-drawer" });
        for (const m of testMods) {
          drawer.append(h(doc, "button", {
            type: "button",
            class: "av-dock-row" + (state.selected?.id === m.id ? " is-selected" : ""),
            dataset: { atlasModule: m.id },
            onClick: () => drillIntoModule(m.id),
          },
            h(doc, "span", { text: bi(`${m.name} (${m.fileCount} 文件)`, `${m.name} (${m.fileCount} files)`) }),
            h(doc, "span", { style: "color:var(--accent);font-size:11px;", text: m.hasSubmodules ? bi("进入结构层 →", "Structural 3D →") : bi("进入代码层 →", "Code 2D →") }),
          ));
        }
        dock.append(drawer);
      }
      const totalTestFiles = testMods.reduce((s, m) => s + m.fileCount, 0);
      dock.append(h(doc, "button", {
        type: "button",
        class: "av-dock-pill",
        onClick: () => {
          if (open) state.expandedTrays.delete(dockKey); else state.expandedTrays.add(dockKey);
          renderArchView();
        },
      },
        h(doc, "span", { text: bi(`测试与验证板块 (${testMods.length} 个 · ${totalTestFiles} 文件)`, `Tests & Verification (${testMods.length} · ${totalTestFiles} files)`) }),
        h(doc, "span", { text: open ? bi("收起 ▾", "Hide ▾") : bi("展开 ▴", "Show ▴") }),
      ));
      board.viewport.append(dock);
    }

    board.applyHighlight(null);
    stage.append(board.viewport);
  }

  // ---- 3D Fractal Nested Container Board (Outward Wall Ports + Visible Foundation Bus!) ----
  function renderLevel3D(data, hintText = "") {
    const mid = state.moduleId;
    const mod = findModule(mid);
    const allSubs = (data.submodules || []).filter(s => s.moduleId === mid);
    const subRels = (data.submoduleRelations || []).filter(r => r.moduleId === mid);

    const business = allSubs.filter(s => !s.isHub && !s.isTest && (!state.onlyChanged || s.change !== "unchanged"));
    const hubs = allSubs.filter(s => s.isHub && (!state.onlyChanged || s.change !== "unchanged"));
    const tests = allSubs.filter(s => s.isTest && (!state.onlyChanged || s.change !== "unchanged"));

    const bizIds = new Set(business.map(s => s.id));
    const bizRels = subRels.filter(r => bizIds.has(r.from) && bizIds.has(r.to));
    const hubIds = new Set(hubs.map(s => s.id));
    const hubRels = subRels.filter(r => bizIds.has(r.from) && hubIds.has(r.to));

    // External 4D relationships crossing into / out of this 4D container frame!
    const sortExt = (a, b) => (isTestModule(a.peer) ? 1 : 0) - (isTestModule(b.peer) ? 1 : 0) || (b.rel.weight || 0) - (a.rel.weight || 0);
    const extIn = (data.relations || []).filter(r => r.to === mid).map(r => ({ peer: r.from, rel: r })).sort(sortExt);
    const extOut = (data.relations || []).filter(r => r.from === mid).map(r => ({ peer: r.to, rel: r })).sort(sortExt);

    const bizItems = business.map(s => ({
      id: s.id,
      sub: s,
      sortWeight: s.fileCount + (s.change !== "unchanged" ? 500 : 0),
    }));
    const columns = computeLeftToRightColumns(bizItems, bizRels, { maxCols: 3, maxPerCol: 4 });

    const NODE_W = 248, NODE_H = 132, COL_GAP = 112, ROW_GAP = 26;
    const PORTAL_W = 188, PORTAL_H = 74, PORTAL_GAP = 20, EXT_GAP = 128;
    const FRAME_PAD_X = 64, FRAME_PAD_TOP = 64, FRAME_PAD_BOTTOM = 44;
    const HUB_BUS_H = 54, HUB_BUS_GAP = 56;

    const maxBizRows = Math.max(1, ...columns.map(c => c.length));
    const bizAreaW = Math.max(NODE_W, columns.length * NODE_W + Math.max(0, columns.length - 1) * COL_GAP);
    const bizAreaH = maxBizRows * NODE_H + (maxBizRows - 1) * ROW_GAP;
    const hubExtraH = hubs.length ? (HUB_BUS_GAP + hubs.length * HUB_BUS_H + (hubs.length - 1) * 12) : 0;

    const frameW = bizAreaW + FRAME_PAD_X * 2;
    const frameH = Math.max(
      FRAME_PAD_TOP + bizAreaH + hubExtraH + FRAME_PAD_BOTTOM,
      Math.max(extIn.length, extOut.length) * (PORTAL_H + PORTAL_GAP) + 84,
    );

    const hasLeftZone = extIn.length > 0;
    const hasRightZone = extOut.length > 0;
    const frameX = 48 + (hasLeftZone ? PORTAL_W + EXT_GAP : 0);
    const frameY = 58;
    const boardW = frameX + frameW + (hasRightZone ? EXT_GAP + PORTAL_W : 0) + 48;
    const boardH = frameY + frameH + 74;

    const viewKey = JSON.stringify(["3d", mid, state.onlyChanged]);
    const board = createSpatialBoard(boardW, boardH, viewKey, {
      hintText,
      onBackgroundClick: () => { state.selected = null; board.applyHighlight(null); renderInspector(); },
    });
    activeBoardCleanup = board.viewport._cleanupPan;

    // 1. Visible Functional Module Boundary Frame!
    const frameEl = h(doc, "div", { class: "av-container-frame", dataset: { atlasContainerFrame: "3d" } },
      h(doc, "div", { class: "av-frame-badge" },
        h(doc, "span", { class: "av-dim-tag", text: bi("功能板块容器", "Module Container") }),
        h(doc, "span", { text: mod?.name || mid }),
        h(doc, "span", { class: "av-frame-meta", text: bi(`${mod?.fileCount || 0} 文件 · ${allSubs.length} 个子模块`, `${mod?.fileCount || 0} files · ${allSubs.length} submodules`) }),
      ),
    );
    frameEl.style.left = `${frameX}px`;
    frameEl.style.top = `${frameY}px`;
    frameEl.style.width = `${frameW}px`;
    frameEl.style.height = `${frameH}px`;
    board.world.append(frameEl);

    // 2. Internal Business 3D Submodules (L->R inside the 4D Container Frame)
    const boxes = new Map();
    const labelObstacles = [];
    const hasBizIn = new Set(bizRels.map(r => r.to));
    const hasBizOut = new Set(bizRels.map(r => r.from));
    for (const s of business) {
      if (s.externalIn?.length) hasBizIn.add(s.id);
      if (s.externalOut?.length) hasBizOut.add(s.id);
    }

    const bizTopY = frameY + FRAME_PAD_TOP;
    columns.forEach((col, ci) => {
      const cx = frameX + FRAME_PAD_X + ci * (NODE_W + COL_GAP);
      const colH = col.length * NODE_H + (col.length - 1) * ROW_GAP;
      const startY = bizTopY + (bizAreaH - colH) / 2;

      col.forEach((item, ri) => {
        const sub = item.sub;
        const cy = startY + ri * (NODE_H + ROW_GAP);
        const box = { x: cx, y: cy, w: NODE_W, h: NODE_H, col: ci, row: ri, isBottomInCol: ri === col.length - 1 };
        boxes.set(sub.id, box);
        board.setBox(sub.id, box);
        labelObstacles.push({ x: cx, y: cy, w: NODE_W, h: NODE_H });

        const isSel = state.selected?.kind === "submodule" && state.selected.id === sub.id;
        let cls = "av-node";
        if (sub.change === "added") cls += " is-added";
        else if (sub.change === "modified") cls += " is-changed";
        if (isSel) cls += " is-selected";

        const selectSub = () => {
          state.selected = { kind: "submodule", id: sub.id, data: sub };
          for (const el of board.nodeRegistry.values()) {
            el.classList.remove("is-selected");
            if (el.getAttribute?.("role") === "button") el.setAttribute("aria-selected", "false");
          }
          card.classList.add("is-selected");
          card.setAttribute("aria-selected", "true");
          board.applyHighlight(sub.id);
          renderInspector();
        };
        const card = h(doc, "article", {
          class: cls,
          dataset: { atlasSubmodule: sub.id },
          onMouseEnter: () => board.applyHighlight(sub.id),
          onMouseLeave: () => board.applyHighlight(null),
          onClick: ev => { ev.stopPropagation(); selectSub(); },
          onDblClick: ev => { ev.stopPropagation(); drillIntoSubmodule(mid, sub.id); },
        },
          h(doc, "span", { class: `av-port-dot is-left${hasBizIn.has(sub.id) ? " has-link" : ""}` }),
          h(doc, "span", { class: `av-port-dot is-right${hasBizOut.has(sub.id) ? " has-link" : ""}` }),
          h(doc, "div", { class: "av-node-top" },
            h(doc, "span", { class: "av-node-name", text: sub.name, title: sub.name }),
            h(doc, "span", { class: "av-node-meta" },
              sub.change !== "unchanged" ? h(doc, "span", { class: `av-dot av-dot-${sub.change}` }) : null,
              h(doc, "span", { text: bi(`${sub.fileCount}文件`, `${sub.fileCount}f`) }),
            ),
          ),
          h(doc, "div", { class: "av-node-summary", text: describeSubmoduleSummary(sub, currentLocale) }),
          sub.facts?.length ? h(doc, "div", { class: "av-caps" }, sub.facts.slice(0, 3).map(f => h(doc, "span", { class: "av-cap", text: f }))) : h(doc, "div", { class: "av-caps" }),
          h(doc, "div", { class: "av-node-foot" },
            h(doc, "span", { class: "av-node-foot-left" },
              sub.annotationSource === "ai" ? h(doc, "span", { class: "av-badge-ai", text: bi("AI 归组", "AI Grouped") }) : renderSourceBadge(doc, sub.annotationSource, false, currentLocale),
              sub.externalIn?.length || sub.externalOut?.length
                ? h(doc, "span", { text: bi(`· 外连 ${(sub.externalIn?.length || 0) + (sub.externalOut?.length || 0)}`, `· ${(sub.externalIn?.length || 0) + (sub.externalOut?.length || 0)} ext`) })
                : null,
            ),
            h(doc, "button", {
              type: "button",
              class: "av-drill-btn",
              dataset: { atlasDrillSub: sub.id },
              text: bi("进入代码层 →", "Code 2D →"),
              onClick: ev => { ev.stopPropagation(); drillIntoSubmodule(mid, sub.id); },
            }),
          ),
        );
        card.style.left = `${cx}px`;
        card.style.top = `${cy}px`;
        card.style.width = `${NODE_W}px`;
        card.style.height = `${NODE_H}px`;
        board.world.append(card);
        board.nodeRegistry.set(sub.id, card);
        board.bindKeyboardNode(card, {
          id: sub.id,
          label: bi(`结构子模块 ${sub.name}（${sub.fileCount} 文件）`, `Submodule ${sub.name} (${sub.fileCount} files)`),
          onSelect: selectSub,
          onDrill: () => drillIntoSubmodule(mid, sub.id),
        });
      });
    });

    // 3. Visible Horizontal `共享底座总线` (Foundation Bus) along the Container Floor!
    const hubBoxes = new Map();
    hubs.forEach((hub, hIdx) => {
      const hx = frameX + FRAME_PAD_X;
      const hy = bizTopY + bizAreaH + HUB_BUS_GAP + hIdx * (HUB_BUS_H + 12);
      const hw = bizAreaW;
      const hBox = { x: hx, y: hy, w: hw, h: HUB_BUS_H };
      hubBoxes.set(hub.id, hBox);
      board.setBox(hub.id, hBox);
      labelObstacles.push(hBox);

      const isSel = state.selected?.kind === "submodule" && state.selected.id === hub.id;
      const selectHub = () => {
        state.selected = { kind: "submodule", id: hub.id, data: hub };
        for (const el of board.nodeRegistry.values()) {
          el.classList.remove("is-selected");
          if (el.getAttribute?.("role") === "button") el.setAttribute("aria-selected", "false");
        }
        busEl.classList.add("is-selected");
        busEl.setAttribute("aria-selected", "true");
        board.applyHighlight(hub.id);
        renderInspector();
      };
      const busEl = h(doc, "div", {
        class: `av-hub-bus${isSel ? " is-selected" : ""}${hub.change !== "unchanged" ? " is-changed" : ""}`,
        dataset: { atlasHubBus: "1", atlasSubmodule: hub.id },
        onMouseEnter: () => board.applyHighlight(hub.id),
        onMouseLeave: () => board.applyHighlight(null),
        onClick: ev => { ev.stopPropagation(); selectHub(); },
        onDblClick: ev => { ev.stopPropagation(); drillIntoSubmodule(mid, hub.id); },
      },
        h(doc, "span", { class: "av-hub-bus-tag", text: bi("共享底座总线", "Shared Hub Bus") }),
        h(doc, "div", { class: "av-hub-bus-main" },
          h(doc, "span", { class: "av-hub-bus-name", text: bi(`${hub.name} (${hub.fileCount} 文件)`, `${hub.name} (${hub.fileCount} files)`) }),
          h(doc, "div", { class: "av-hub-bus-facts" }, (hub.facts || []).slice(0, 4).map(f => h(doc, "span", { class: "av-cap", text: f }))),
        ),
        h(doc, "button", {
          type: "button",
          class: "av-drill-btn",
          dataset: { atlasDrillSub: hub.id },
          text: bi("进入代码层 →", "Code 2D →"),
          onClick: ev => { ev.stopPropagation(); drillIntoSubmodule(mid, hub.id); },
        }),
      );
      busEl.style.left = `${hx}px`;
      busEl.style.top = `${hy}px`;
      busEl.style.width = `${hw}px`;
      busEl.style.height = `${HUB_BUS_H}px`;
      board.world.append(busEl);
      board.nodeRegistry.set(hub.id, busEl);
      board.bindKeyboardNode(busEl, {
        id: hub.id,
        label: bi(`共享底座 ${hub.name}（${hub.fileCount} 文件）`, `Shared hub ${hub.name} (${hub.fileCount} files)`),
        onSelect: selectHub,
        onDrill: () => drillIntoSubmodule(mid, hub.id),
      });
    });

    // 4. Intra-Module Business 3D Wires (Budgeted top 10 ambient, rest reveal on hover!) + Hub Bus Drops
    const counters = { same: 0, skip: 0, back: 0 };
    const placedLabels3d = [];
    const orderedBizRels = bizRels.slice().sort((a, b) =>
      ((b.change !== "unchanged" ? 1 : 0) - (a.change !== "unchanged" ? 1 : 0))
      || ((b.label ? 1 : 0) - (a.label ? 1 : 0))
      || ((b.weight || 0) - (a.weight || 0)),
    );
    const MAX_AMBIENT_3D = 10;
    let ambient3dVisible = 0;
    let total3dWires = 0;
    for (const rel of orderedBizRels) {
      const a = boxes.get(rel.from);
      const b = boxes.get(rel.to);
      if (!a || !b) continue;
      total3dWires += 1;
      const keepVisible = ambient3dVisible < MAX_AMBIENT_3D || rel.change !== "unchanged";
      if (keepVisible) ambient3dVisible += 1;
      const geom = routeSchematicEdge(a, b, counters, { corridorTop: bizTopY - 10, corridorBottom: bizTopY + bizAreaH + 8 });
      const sw = computeEdgeStroke(rel.calls, rel.imports, { base: 1.15, max: 3.6 });
      const label = relationLabel(rel, true) || (bizRels.length <= 6 && rel.calls ? bi(`${rel.calls} 调用`, `${rel.calls} calls`) : "");
      const lblPos = placeEdgeLabel(geom.labelX, geom.labelY, label, labelObstacles, placedLabels3d);
      board.addWire({
        d: geom.d,
        from: rel.from,
        to: rel.to,
        edgeKey: `${rel.from}->${rel.to}`,
        cls: [sw.tier, rel.change === "added" ? "is-added" : rel.change === "modified" ? "is-modified" : ""].filter(Boolean).join(" "),
        strokeWidth: sw.width,
        label,
        labelTitle: relationLabel(rel) || label,
        labelX: lblPos.x,
        labelY: lblPos.y,
        ambientHidden: !keepVisible,
        onClick: () => {
          state.selected = { kind: "edge", id: `${rel.from}->${rel.to}`, data: { edge: rel, dim: "3d" } };
          board.applyHighlight(null);
          renderInspector();
        },
      });
    }
    board.setBudgetHint(ambient3dVisible, total3dWires);

    let hubLane = 0;
    for (const rel of hubRels) {
      const a = boxes.get(rel.from);
      const hb = hubBoxes.get(rel.to);
      if (!a || !hb) continue;
      let d, lx, ly;
      if (a.isBottomInCol) {
        const dropX = a.x + a.w * 0.5;
        d = `M ${dropX} ${a.y + a.h} L ${dropX} ${hb.y}`;
        lx = dropX;
        ly = (a.y + a.h + hb.y) / 2;
      } else {
        const gx = a.x + a.w + 18 + (hubLane++ % 3) * 9;
        const sy = a.y + a.h - 18;
        d = `M ${a.x + a.w} ${sy} C ${gx} ${sy}, ${gx} ${sy + 14}, ${gx} ${sy + 28} L ${gx} ${hb.y}`;
        lx = gx;
        ly = hb.y - 18;
      }
      const sw = computeEdgeStroke(rel.calls, rel.imports, { base: 1.1, max: 2.6 });
      const lblPos = placeEdgeLabel(lx, ly, relationLabel(rel), labelObstacles, placedLabels3d);
      board.addWire({
        d,
        from: rel.from,
        to: rel.to,
        edgeKey: `${rel.from}->${rel.to}`,
        cls: "is-hub",
        strokeWidth: sw.width,
        marker: "url(#arr-hub)",
        litMarker: "url(#arr-lit)",
        label: relationLabel(rel),
        labelX: lblPos.x,
        labelY: lblPos.y,
        onClick: () => {
          state.selected = { kind: "edge", id: `${rel.from}->${rel.to}`, data: { edge: rel, dim: "3d" } };
          board.applyHighlight(null);
          renderInspector();
        },
      });
    }

    // 5. Left & Right Exterior 4D Portals + Boundary Wall Ports + Unbroken Fractal Wires!
    const placeExteriorSide = (list, side) => {
      if (!list.length) return;
      const isLeft = side === "in";
      const px = isLeft ? 48 : frameX + frameW + EXT_GAP;
      const wallX = isLeft ? frameX : frameX + frameW;
      const totalH = list.length * PORTAL_H + (list.length - 1) * PORTAL_GAP;
      const startY = frameY + (frameH - totalH) / 2;

      const zTitle = h(doc, "div", {
        class: "av-zone-title",
        text: isLeft
          ? bi(`外部调用来源 (功能层 · ${list.length})`, `External Callers (4D · ${list.length})`)
          : bi(`外部依赖去向 (功能层 · ${list.length})`, `External Dependencies (4D · ${list.length})`),
      });
      zTitle.style.left = `${px}px`;
      zTitle.style.top = `${Math.max(16, startY - 26)}px`;
      zTitle.style.width = `${PORTAL_W}px`;
      board.world.append(zTitle);

      list.forEach(({ peer, rel }, idx) => {
        const py = startY + idx * (PORTAL_H + PORTAL_GAP);
        const portY = py + PORTAL_H / 2;
        const peerMod = findModule(peer);
        const portalId = `ext-${side}:${peer}`;
        const testFlag = isTestModule(peer);

        const portalEl = h(doc, "div", {
          class: `av-portal-card${testFlag ? " is-test" : ""}${rel.protocol ? " is-proto" : ""}`,
          dataset: { atlasExtPortal: `${side}:${peer}` },
          onMouseEnter: () => board.applyHighlight(portalId),
          onMouseLeave: () => board.applyHighlight(null),
          onClick: ev => {
            ev.stopPropagation();
            state.selected = { kind: "edge", id: `${rel.from}->${rel.to}`, data: { edge: rel, dim: "4d" } };
            board.applyHighlight(portalId);
            renderInspector();
          },
          onDblClick: ev => { ev.stopPropagation(); drillIntoModule(peer); },
        },
          h(doc, "div", { class: "av-portal-top" },
            h(doc, "span", { class: "av-portal-name", text: peerMod?.name || peer }),
            testFlag ? h(doc, "span", { class: "av-search-tag", text: bi("测试", "Test") }) : null,
            rel.protocol ? h(doc, "span", { class: "av-badge-proto", text: bi("协议", "Proto") }) : null,
          ),
          h(doc, "div", { class: "av-portal-sub", text: relationLabel(rel) || (rel.protocol ? bi("跨语言协议桥接", "Cross-language protocol bridge") : bi(`${rel.calls} 调用 · ${rel.imports} 导入`, `${rel.calls} calls · ${rel.imports} imports`)) }),
          h(doc, "div", { class: "av-portal-foot" },
            h(doc, "span", { text: bi("外部功能板块", "External module") }),
            h(doc, "button", {
              type: "button",
              class: "av-portal-jump",
              text: bi("切入板块 ↗", "Open ↗"),
              onClick: ev => { ev.stopPropagation(); drillIntoModule(peer); },
            }),
          ),
        );
        portalEl.style.left = `${px}px`;
        portalEl.style.top = `${py}px`;
        portalEl.style.width = `${PORTAL_W}px`;
        portalEl.style.height = `${PORTAL_H}px`;
        board.world.append(portalEl);
        board.nodeRegistry.set(portalId, portalEl);
        board.setBox(portalId, { x: px, y: py, w: PORTAL_W, h: PORTAL_H });

        // Glowing Wall Port Terminal right ON the 4D container wall!
        const wallPort = h(doc, "div", {
          class: `av-wall-port${rel.protocol ? " is-proto" : ""}`,
          title: `${isLeft ? `${peerMod?.name || peer} → ${mod?.name || mid}` : `${mod?.name || mid} → ${peerMod?.name || peer}`}${rel.label ? `：${relationLabel(rel)}` : ""}`,
          dataset: { atlasWallPort: `${side}:${peer}` },
          onMouseEnter: () => board.applyHighlight(portalId),
          onMouseLeave: () => board.applyHighlight(null),
          onClick: ev => {
            ev.stopPropagation();
            state.selected = { kind: "edge", id: `${rel.from}->${rel.to}`, data: { edge: rel, dim: "4d" } };
            board.applyHighlight(portalId);
            renderInspector();
          },
        });
        wallPort.style.left = `${wallX}px`;
        wallPort.style.top = `${portY}px`;
        board.world.append(wallPort);

        // Identify which internal 3D submodules (business or hub) connect through this wall port!
        const matchedSubs = [];
        for (const s of [...business, ...hubs]) {
          const extList = isLeft ? (s.externalIn || []) : (s.externalOut || []);
          const hit = extList.find(x => x.moduleId === peer);
          if (hit) matchedSubs.push({ sub: s, ext: hit });
        }
        const matchedSubIds = matchedSubs.map(m => m.sub.id);

        // Segment 1 (Exterior Trunk: Portal <-> Wall Port)
        const trunkGeom = isLeft
          ? bezierHorizontal(px + PORTAL_W, portY, wallX - 6, portY)
          : bezierHorizontal(wallX + 6, portY, px, portY);
        const trunkLabel = rel.protocol ? bi("协议桥接", "Protocol") : (rel.calls ? bi(`${rel.calls} 调用`, `${rel.calls} calls`) : bi(`${rel.imports} 导入`, `${rel.imports} imports`));
        const trunkSw = computeEdgeStroke(rel.calls, rel.imports, { base: 1.35, max: 4.0, isTrunk: true });
        board.addWire({
          d: trunkGeom.d,
          from: isLeft ? portalId : mid,
          to: isLeft ? mid : portalId,
          edgeKey: `${rel.from}->${rel.to}`,
          cls: `is-trunk${rel.protocol ? " is-proto" : ""}${testFlag ? " is-test" : ""}`,
          strokeWidth: trunkSw.width,
          marker: rel.protocol ? "url(#arr-proto)" : "url(#arr-def)",
          litMarker: rel.protocol ? "url(#arr-proto)" : "url(#arr-lit)",
          label: trunkLabel,
          labelX: trunkGeom.labelX,
          labelY: trunkGeom.labelY - 12,
          isProto: Boolean(rel.protocol),
          tags: [portalId, ...matchedSubIds],
          onClick: () => {
            state.selected = { kind: "edge", id: `${rel.from}->${rel.to}`, data: { edge: rel, dim: "4d" } };
            board.applyHighlight(portalId);
            renderInspector();
          },
        });

        // Segment 2 (Interior Fan-In / Fan-Out: Wall Port <-> exact internal 3D Submodules!)
        matchedSubs.forEach(({ sub, ext }, mIdx) => {
          const bBox = boxes.get(sub.id) || hubBoxes.get(sub.id);
          if (!bBox) return;
          let fanD;
          if (isLeft) {
            const tx = bBox.x;
            const ty = bBox.y + bBox.h / 2;
            if (bBox.col === undefined || bBox.col === 0) {
              fanD = bezierHorizontal(wallX + 6, portY, tx, ty).d;
            } else {
              // Target sits in col >= 1: arc cleanly along top inner frame margin!
              const archY = frameY + 26 + (mIdx % 3) * 10;
              fanD = `M ${wallX + 6} ${portY} C ${wallX + 26} ${portY}, ${wallX + 22} ${archY}, ${wallX + 46} ${archY} L ${tx - 32} ${archY} C ${tx - 14} ${archY}, ${tx - 16} ${ty}, ${tx} ${ty}`;
            }
          } else {
            const sx = bBox.x + bBox.w;
            const sy = bBox.y + bBox.h / 2;
            const lastCol = Math.max(0, columns.length - 1);
            if (bBox.col === undefined || bBox.col === lastCol) {
              fanD = bezierHorizontal(sx, sy, wallX - 6, portY).d;
            } else {
              const archY = frameY + 26 + (mIdx % 3) * 10;
              fanD = `M ${sx} ${sy} C ${sx + 16} ${sy}, ${sx + 14} ${archY}, ${sx + 32} ${archY} L ${wallX - 46} ${archY} C ${wallX - 22} ${archY}, ${wallX - 26} ${portY}, ${wallX - 6} ${portY}`;
            }
          }
          board.addWire({
            d: fanD,
            from: isLeft ? portalId : sub.id,
            to: isLeft ? sub.id : portalId,
            edgeKey: `${rel.from}->${rel.to}`,
            cls: testFlag ? "is-test" : "",
            marker: "url(#arr-def)",
            litMarker: "url(#arr-lit)",
            tags: [portalId, sub.id],
            onClick: () => {
              state.selected = { kind: "edge", id: `${rel.from}->${rel.to}`, data: { edge: rel, dim: "4d", focusSub: sub.id, extDetail: ext } };
              board.applyHighlight(sub.id);
              renderInspector();
            },
          });
        });
      });
    };

    placeExteriorSide(extIn, "in");
    placeExteriorSide(extOut, "out");

    // Test 3D submodules dock quietly in bottom-right drawer
    if (tests.length) {
      const dockKey = `3d:${mid}:tests`;
      const open = state.expandedTrays.has(dockKey);
      const dock = h(doc, "div", { class: "av-floor-dock", onClick: ev => ev.stopPropagation() });
      if (open) {
        const drawer = h(doc, "div", { class: "av-dock-drawer" });
        for (const t of tests) {
          drawer.append(h(doc, "button", {
            type: "button",
            class: "av-dock-row" + (state.selected?.id === t.id ? " is-selected" : ""),
            dataset: { atlasSubmodule: t.id },
            onClick: () => drillIntoSubmodule(mid, t.id),
          }, h(doc, "span", { text: bi(`${t.name} (${t.fileCount} 文件)`, `${t.name} (${t.fileCount} files)`) }), h(doc, "span", { style: "color:var(--accent);", text: bi("进入代码层 →", "Code 2D →") })));
        }
        dock.append(drawer);
      }
      dock.append(h(doc, "button", {
        type: "button",
        class: "av-dock-pill",
        onClick: () => {
          if (open) state.expandedTrays.delete(dockKey); else state.expandedTrays.add(dockKey);
          renderArchView();
        },
      }, h(doc, "span", { text: bi(`板块内测试子模块 (${tests.length})`, `Test Submodules (${tests.length})`) }), h(doc, "span", { text: open ? bi("收起 ▾", "Hide ▾") : bi("展开 ▴", "Show ▴") })));
      board.viewport.append(dock);
    }

    board.applyHighlight(null);
    stage.append(board.viewport);
  }

  // ---- 2D Fractal Nested Container Board (Files L->R + Crossing External 3D/4D Portals) ----
  function renderLevel2D(data, hintText = "") {
    const mid = state.moduleId;
    const sid = state.submoduleId;
    const mod = mid ? findModule(mid) : null;
    const sub = sid ? findSubmodule(sid) : null;

    let files = (data.files || []).filter(f => (sid ? f.submoduleId === sid : (!mid || f.moduleId === mid)));
    if (state.onlyChanged) files = files.filter(f => f.change !== "unchanged");

    const ranked = files.slice().sort((a, b) => {
      const ca = a.change !== "unchanged" ? 0 : 1;
      const cb = b.change !== "unchanged" ? 0 : 1;
      if (ca !== cb) return ca - cb;
      const ea = a.entrypoints?.length ? 1 : 0;
      const eb = b.entrypoints?.length ? 1 : 0;
      if (ea !== eb) return eb - ea;
      const degA = (a.inCount || 0) + (a.outCount || 0);
      const degB = (b.inCount || 0) + (b.outCount || 0);
      if (degA !== degB) return degB - degA;
      return a.path.localeCompare(b.path);
    });

    const trayKey = `2d:${mid}:${sid || "all"}`;
    const expandAll = state.expandedTrays.has(trayKey) || ranked.length <= 16;
    const primaryLimit = Math.max(12, ranked.filter(f => f.change !== "unchanged").length);
    const shown = expandAll ? ranked : ranked.slice(0, primaryLimit);
    const hidden = expandAll ? [] : ranked.slice(primaryLimit);

    const shownSet = new Set(shown.map(f => f.path));
    const allContainerSet = new Set(files.map(f => f.path));
    const internalEdges = (data.fileEdges || []).filter(e => shownSet.has(e.from) && shownSet.has(e.to));

    // Aggregate crossing edges into external 3D/4D portals!
    const fileByPath = new Map((data.files || []).map(f => [f.path, f]));
    const inPortalsMap = new Map();
    const outPortalsMap = new Map();

    const groupKeyFor = extFile => {
      if (!extFile) return null;
      if (extFile.moduleId === mid && extFile.submoduleId) {
        const peerSub = findSubmodule(extFile.submoduleId);
        return {
          key: `sub:${extFile.submoduleId}`,
          label: peerSub?.name || extFile.submoduleId,
          tag: bi("同板块结构", "Sibling 3D"),
          moduleId: extFile.moduleId,
          submoduleId: extFile.submoduleId,
          isTest: Boolean(peerSub?.isTest),
        };
      }
      const peerMod = findModule(extFile.moduleId);
      return {
        key: `mod:${extFile.moduleId}`,
        label: peerMod?.name || extFile.moduleId,
        tag: bi("外部板块", "External 4D"),
        moduleId: extFile.moduleId,
        submoduleId: null,
        isTest: isTestModule(extFile.moduleId),
      };
    };

    for (const fe of data.fileEdges || []) {
      const fromIn = allContainerSet.has(fe.from);
      const toIn = allContainerSet.has(fe.to);
      if (fromIn && !toIn && shownSet.has(fe.from)) {
        const g = groupKeyFor(fileByPath.get(fe.to));
        if (!g) continue;
        if (!outPortalsMap.has(g.key)) outPortalsMap.set(g.key, { ...g, calls: 0, imports: 0, edges: [], localFiles: new Set() });
        const rec = outPortalsMap.get(g.key);
        rec.calls += fe.calls || 0;
        rec.imports += fe.imports || 0;
        rec.edges.push(fe);
        rec.localFiles.add(fe.from);
      } else if (!fromIn && toIn && shownSet.has(fe.to)) {
        const g = groupKeyFor(fileByPath.get(fe.from));
        if (!g) continue;
        if (!inPortalsMap.has(g.key)) inPortalsMap.set(g.key, { ...g, calls: 0, imports: 0, edges: [], localFiles: new Set() });
        const rec = inPortalsMap.get(g.key);
        rec.calls += fe.calls || 0;
        rec.imports += fe.imports || 0;
        rec.edges.push(fe);
        rec.localFiles.add(fe.to);
      }
    }

    const rankPortal = (a, b) => (a.isTest ? 1 : 0) - (b.isTest ? 1 : 0) || (b.calls * 3 + b.imports) - (a.calls * 3 + a.imports);
    const inPortals = [...inPortalsMap.values()].sort(rankPortal).slice(0, 6);
    const outPortals = [...outPortalsMap.values()].sort(rankPortal).slice(0, 6);

    const fileItems = shown.map(f => ({
      id: f.path,
      file: f,
      sortWeight: (f.change !== "unchanged" ? 500 : 0) + (f.inCount || 0) + (f.outCount || 0),
    }));
    const cols2d = shown.length > 24 ? 5 : 4;
    const perCol2d = shown.length > 24 ? Math.max(6, Math.ceil(shown.length / cols2d)) : 5;
    const columns = computeLeftToRightColumns(fileItems, internalEdges.map(e => ({ from: e.from, to: e.to, weight: e.calls * 3 + e.imports })), {
      maxCols: cols2d, maxPerCol: perCol2d,
    });

    const NODE_W = 232, NODE_H = 114, COL_GAP = 104, ROW_GAP = 22;
    const PORTAL_W = 184, PORTAL_H = 68, PORTAL_GAP = 18, EXT_GAP = 116;
    const FRAME_PAD_X = 56, FRAME_PAD_TOP = 58, FRAME_PAD_BOTTOM = 44;

    const maxRows = Math.max(1, ...columns.map(c => c.length));
    const innerW = Math.max(NODE_W, columns.length * NODE_W + Math.max(0, columns.length - 1) * COL_GAP);
    const innerH = maxRows * NODE_H + (maxRows - 1) * ROW_GAP;
    const frameW = innerW + FRAME_PAD_X * 2;
    const frameH = Math.max(FRAME_PAD_TOP + innerH + FRAME_PAD_BOTTOM, Math.max(inPortals.length, outPortals.length) * (PORTAL_H + PORTAL_GAP) + 72);

    const frameX = 44 + (inPortals.length ? PORTAL_W + EXT_GAP : 0);
    const frameY = 52;
    const boardW = frameX + frameW + (outPortals.length ? EXT_GAP + PORTAL_W : 0) + 44;
    const boardH = frameY + frameH + 72;

    const viewKey = JSON.stringify(["2d", mid, sid, state.expandedTrays.has(trayKey), state.onlyChanged]);
    const board = createSpatialBoard(boardW, boardH, viewKey, {
      hintText,
      onBackgroundClick: () => { state.selected = null; board.applyHighlight(null); renderInspector(); },
    });
    activeBoardCleanup = board.viewport._cleanupPan;

    // Container Frame
    const frameTitle = sub ? sub.name : (mod?.name || bi("项目文件", "Project Files"));
    const frameTag = sub ? bi("结构子模块", "Submodule") : bi("代码容器", "Code Container");
    const frameEl = h(doc, "div", { class: "av-container-frame", dataset: { atlasContainerFrame: "2d" } },
      h(doc, "div", { class: "av-frame-badge" },
        h(doc, "span", { class: "av-dim-tag", text: frameTag }),
        h(doc, "span", { text: frameTitle }),
        h(doc, "span", { class: "av-frame-meta", text: bi(`显示 ${shown.length} / ${files.length} 文件`, `Showing ${shown.length} / ${files.length} files`) }),
      ),
    );
    frameEl.style.left = `${frameX}px`;
    frameEl.style.top = `${frameY}px`;
    frameEl.style.width = `${frameW}px`;
    frameEl.style.height = `${frameH}px`;
    board.world.append(frameEl);

    const boxes = new Map();
    const labelObstacles2d = [];
    const hasIn = new Set(internalEdges.map(e => e.to));
    const hasOut = new Set(internalEdges.map(e => e.from));
    for (const p of inPortals) for (const lf of p.localFiles) hasIn.add(lf);
    for (const p of outPortals) for (const lf of p.localFiles) hasOut.add(lf);

    const innerTopY = frameY + FRAME_PAD_TOP;
    columns.forEach((col, ci) => {
      const cx = frameX + FRAME_PAD_X + ci * (NODE_W + COL_GAP);
      const colH = col.length * NODE_H + (col.length - 1) * ROW_GAP;
      const startY = innerTopY + (innerH - colH) / 2;

      col.forEach((item, ri) => {
        const f = item.file;
        const cy = startY + ri * (NODE_H + ROW_GAP);
        const box = { x: cx, y: cy, w: NODE_W, h: NODE_H, col: ci, row: ri };
        boxes.set(f.path, box);
        board.setBox(f.path, box);
        labelObstacles2d.push({ x: cx, y: cy, w: NODE_W, h: NODE_H });

        const isSel = state.selected?.kind === "file" && state.selected.id === f.path;
        let cls = "av-node";
        if (f.change === "added") cls += " is-added";
        else if (f.change === "modified") cls += " is-changed";
        if (isSel) cls += " is-selected";

        const selectFileCard = () => {
          state.selected = { kind: "file", id: f.path, data: f };
          if (!repositoryScope()) onSelectFile?.(f.path);
          state.codeTab = "diff";
          for (const el of board.nodeRegistry.values()) {
            el.classList.remove("is-selected");
            if (el.getAttribute?.("role") === "button") el.setAttribute("aria-selected", "false");
          }
          card.classList.add("is-selected");
          card.setAttribute("aria-selected", "true");
          board.applyHighlight(f.path);
          renderInspector();
        };
        const pills = [...(f.entrypoints || []), ...(f.facts || [])].slice(0, 3);
        const card = h(doc, "article", {
          class: cls,
          dataset: { atlasFile: f.path },
          onMouseEnter: () => board.applyHighlight(f.path),
          onMouseLeave: () => board.applyHighlight(null),
          onClick: ev => { ev.stopPropagation(); selectFileCard(); },
          onDblClick: ev => { ev.stopPropagation(); drillIntoFile(f.path); },
        },
          h(doc, "span", { class: `av-port-dot is-left${hasIn.has(f.path) ? " has-link" : ""}` }),
          h(doc, "span", { class: `av-port-dot is-right${hasOut.has(f.path) ? " has-link" : ""}` }),
          h(doc, "div", { class: "av-node-top" },
            h(doc, "span", { class: "av-node-name", text: basename(f.path), title: f.path }),
            h(doc, "span", { class: "av-node-meta" },
              f.change !== "unchanged" ? h(doc, "span", { class: `av-dot av-dot-${f.change}` }) : null,
              h(doc, "span", { text: bi(`入${f.inCount}·出${f.outCount}`, `in ${f.inCount}·out ${f.outCount}`) }),
            ),
          ),
          h(doc, "div", { class: "av-node-summary", text: describeFileSummary(f, currentLocale) || (f.dir === "." ? "./" : f.dir) }),
          pills.length ? h(doc, "div", { class: "av-caps" }, pills.map(p => h(doc, "span", { class: "av-cap", text: p }))) : h(doc, "div", { class: "av-caps" }),
          h(doc, "div", { class: "av-node-foot" },
            h(doc, "span", { class: "av-node-foot-left" },
              f.annotationSource === "ai" ? h(doc, "span", { class: "av-dot av-dot-ai", title: bi("AI 文件注释", "AI file annotation") }) : null,
              h(doc, "span", { text: f.dir === "." ? "./" : f.dir }),
            ),
            h(doc, "button", {
              type: "button",
              class: "av-drill-btn",
              dataset: { atlasDrillFile: f.path },
              text: bi("进入函数层 →", "Function 1D →"),
              onClick: ev => { ev.stopPropagation(); drillIntoFile(f.path); },
            }),
          ),
        );
        card.style.left = `${cx}px`;
        card.style.top = `${cy}px`;
        card.style.width = `${NODE_W}px`;
        card.style.height = `${NODE_H}px`;
        board.world.append(card);
        board.nodeRegistry.set(f.path, card);
        board.bindKeyboardNode(card, {
          id: f.path,
          label: bi(`代码文件 ${basename(f.path)}`, `File ${basename(f.path)}`),
          onSelect: selectFileCard,
          onDrill: () => drillIntoFile(f.path),
        });
      });
    });

    // Intra-container 2D file wires (strict anti-spiderweb budget: top 10 ambient, rest reveal on hover!)
    const counters = { same: 0, skip: 0, back: 0 };
    const placedLabels2d = [];
    let labeledShown2d = 0;
    const MAX_AMBIENT_2D = 10;
    let ambient2dVisible = 0;
    let total2dWires = 0;
    const ordered2dEdges = internalEdges.slice().sort((a, b) =>
      ((b.added > 0 ? 1 : 0) - (a.added > 0 ? 1 : 0))
      || ((b.label ? 1 : 0) - (a.label ? 1 : 0))
      || ((b.calls * 3 + b.imports) - (a.calls * 3 + a.imports)),
    );
    for (const fe of ordered2dEdges) {
      const a = boxes.get(fe.from);
      const b = boxes.get(fe.to);
      if (!a || !b) continue;
      total2dWires += 1;
      const keepVisible = ambient2dVisible < MAX_AMBIENT_2D || fe.added > 0;
      if (keepVisible) ambient2dVisible += 1;
      const geom = routeSchematicEdge(a, b, counters, { corridorTop: innerTopY - 8, corridorBottom: innerTopY + innerH + 8 });
      const sw = computeEdgeStroke(fe.calls, fe.imports, { base: 1.15, max: 3.4 });
      const showPill = Boolean(fe.label) && labeledShown2d < 10;
      if (showPill) labeledShown2d += 1;
      const pillLabel = showPill ? shortPill(fe.label, 12) : "";
      const lblPos = placeEdgeLabel(geom.labelX, geom.labelY, pillLabel, labelObstacles2d, placedLabels2d);
      board.addWire({
        d: geom.d,
        from: fe.from,
        to: fe.to,
        edgeKey: `${fe.from}->${fe.to}`,
        cls: [sw.tier, fe.added > 0 ? "is-added" : ""].filter(Boolean).join(" "),
        strokeWidth: sw.width,
        label: pillLabel,
        labelTitle: fe.label || "",
        labelX: lblPos.x,
        labelY: lblPos.y,
        ambientHidden: !keepVisible,
        onClick: () => {
          state.selected = { kind: "edge", id: `${fe.from}->${fe.to}`, data: { edge: fe, dim: "2d" } };
          board.applyHighlight(null);
          renderInspector();
        },
      });
    }

    // Exterior 3D/4D Portals crossing the 2D container walls!
    const place2DExterior = (list, side) => {
      if (!list.length) return;
      const isLeft = side === "in";
      const px = isLeft ? 44 : frameX + frameW + EXT_GAP;
      const wallX = isLeft ? frameX : frameX + frameW;
      const totalH = list.length * PORTAL_H + (list.length - 1) * PORTAL_GAP;
      const startY = frameY + (frameH - totalH) / 2;

      const zTitle = h(doc, "div", { class: "av-zone-title", text: isLeft ? bi(`外部上游调用 (${list.length})`, `Upstream Callers (${list.length})`) : bi(`外部下游依赖 (${list.length})`, `Downstream Deps (${list.length})`) });
      zTitle.style.left = `${px}px`;
      zTitle.style.top = `${Math.max(14, startY - 24)}px`;
      zTitle.style.width = `${PORTAL_W}px`;
      board.world.append(zTitle);

      list.forEach((p, idx) => {
        const py = startY + idx * (PORTAL_H + PORTAL_GAP);
        const portY = py + PORTAL_H / 2;
        const pid = `ext2d-${side}:${p.key}`;
        const localIds = [...p.localFiles];

        const jumpPeer = () => {
          if (p.submoduleId) drillIntoSubmodule(p.moduleId, p.submoduleId);
          else drillIntoModule(p.moduleId);
        };

        const portalEl = h(doc, "div", {
          class: `av-portal-card${p.isTest ? " is-test" : ""}`,
          dataset: { atlasExtPortal: `${side}:${p.key}` },
          onMouseEnter: () => board.applyHighlight(pid),
          onMouseLeave: () => board.applyHighlight(null),
          onClick: ev => {
            ev.stopPropagation();
            state.selected = { kind: "portal", id: pid, data: { portal: p, side } };
            board.applyHighlight(pid);
            renderInspector();
          },
          onDblClick: ev => { ev.stopPropagation(); jumpPeer(); },
        },
          h(doc, "div", { class: "av-portal-top" },
            h(doc, "span", { class: "av-portal-name", text: p.label }),
            h(doc, "span", { class: "av-search-tag", text: p.tag }),
          ),
          h(doc, "div", { class: "av-portal-foot" },
            h(doc, "span", { text: bi(`${p.calls}调用·${p.imports}导入`, `${p.calls}c·${p.imports}i`) }),
            h(doc, "button", { type: "button", class: "av-portal-jump", text: bi("切入 ↗", "Open ↗"), onClick: ev => { ev.stopPropagation(); jumpPeer(); } }),
          ),
        );
        portalEl.style.left = `${px}px`;
        portalEl.style.top = `${py}px`;
        portalEl.style.width = `${PORTAL_W}px`;
        portalEl.style.height = `${PORTAL_H}px`;
        board.world.append(portalEl);
        board.nodeRegistry.set(pid, portalEl);
        board.setBox(pid, { x: px, y: py, w: PORTAL_W, h: PORTAL_H });

        const wallPort = h(doc, "div", {
          class: "av-wall-port",
          dataset: { atlasWallPort: `${side}:${p.key}` },
          onMouseEnter: () => board.applyHighlight(pid),
          onMouseLeave: () => board.applyHighlight(null),
          onClick: ev => {
            ev.stopPropagation();
            state.selected = { kind: "portal", id: pid, data: { portal: p, side } };
            board.applyHighlight(pid);
            renderInspector();
          },
        });
        wallPort.style.left = `${wallX}px`;
        wallPort.style.top = `${portY}px`;
        board.world.append(wallPort);

        const trunk = isLeft
          ? bezierHorizontal(px + PORTAL_W, portY, wallX - 6, portY)
          : bezierHorizontal(wallX + 6, portY, px, portY);
        const trunkSw = computeEdgeStroke(p.calls, p.imports, { base: 1.35, max: 3.6, isTrunk: true });
        board.addWire({
          d: trunk.d,
          from: isLeft ? pid : frameTitle,
          to: isLeft ? frameTitle : pid,
          edgeKey: pid,
          cls: `is-trunk${p.isTest ? " is-test" : ""}`,
          strokeWidth: trunkSw.width,
          label: p.calls ? bi(`${p.calls} 调用`, `${p.calls} calls`) : bi(`${p.imports} 导入`, `${p.imports} imports`),
          labelX: trunk.labelX,
          labelY: trunk.labelY - 11,
          tags: [pid, ...localIds],
          onClick: () => {
            state.selected = { kind: "portal", id: pid, data: { portal: p, side } };
            board.applyHighlight(pid);
            renderInspector();
          },
        });

        const fanAmbientCap = shown.length > 16 ? 0 : 1;
        localIds.forEach((lf, li) => {
          const fBox = boxes.get(lf);
          if (!fBox) return;
          total2dWires += 1;
          const keepFan = li < fanAmbientCap;
          if (keepFan) ambient2dVisible += 1;
          let fanD;
          if (isLeft) {
            const ty = fBox.y + fBox.h / 2;
            fanD = fBox.col === 0
              ? bezierHorizontal(wallX + 6, portY, fBox.x, ty).d
              : `M ${wallX + 6} ${portY} C ${wallX + 24} ${portY}, ${wallX + 20} ${frameY + 24 + (li % 3) * 9}, ${wallX + 44} ${frameY + 24 + (li % 3) * 9} L ${fBox.x - 28} ${frameY + 24 + (li % 3) * 9} C ${fBox.x - 14} ${frameY + 24 + (li % 3) * 9}, ${fBox.x - 14} ${ty}, ${fBox.x} ${ty}`;
          } else {
            const sy = fBox.y + fBox.h / 2;
            const lastCol = Math.max(0, columns.length - 1);
            fanD = fBox.col === lastCol
              ? bezierHorizontal(fBox.x + fBox.w, sy, wallX - 6, portY).d
              : `M ${fBox.x + fBox.w} ${sy} C ${fBox.x + fBox.w + 14} ${sy}, ${fBox.x + fBox.w + 14} ${frameY + 24 + (li % 3) * 9}, ${fBox.x + fBox.w + 28} ${frameY + 24 + (li % 3) * 9} L ${wallX - 44} ${frameY + 24 + (li % 3) * 9} C ${wallX - 20} ${frameY + 24 + (li % 3) * 9}, ${wallX - 24} ${portY}, ${wallX - 6} ${portY}`;
          }
          board.addWire({
            d: fanD,
            from: isLeft ? pid : lf,
            to: isLeft ? lf : pid,
            edgeKey: pid,
            cls: p.isTest ? "is-test" : "",
            ambientHidden: !keepFan,
            tags: [pid, lf],
          });
        });
      });
    };

    place2DExterior(inPortals, "in");
    place2DExterior(outPortals, "out");
    board.setBudgetHint(ambient2dVisible, total2dWires);

    // Collapsed long-tail file dock (bandwidth hygiene + collapse-back toggle!)
    if (hidden.length) {
      const dock = h(doc, "div", { class: "av-floor-dock", onClick: ev => ev.stopPropagation() },
        h(doc, "button", {
          type: "button",
          class: "av-dock-pill",
          onClick: () => { state.expandedTrays.add(trayKey); renderArchView(); },
        },
          h(doc, "span", { text: bi(`已收起 ${hidden.length} 个未改动/低频文件（按 / 可直搜）`, `${hidden.length} unchanged/low-traffic files folded (press / to search)`) }),
          h(doc, "span", { style: "color:var(--accent);", text: bi("展开全部 ▴", "Show all ▴") }),
        ),
      );
      board.viewport.append(dock);
    } else if (ranked.length > 16 && state.expandedTrays.has(trayKey)) {
      const dock = h(doc, "div", { class: "av-floor-dock", onClick: ev => ev.stopPropagation() },
        h(doc, "button", {
          type: "button",
          class: "av-dock-pill",
          onClick: () => { state.expandedTrays.delete(trayKey); renderArchView(); },
        },
          h(doc, "span", { text: bi(`已展示全部 ${ranked.length} 个文件`, `Showing all ${ranked.length} files`) }),
          h(doc, "span", { style: "color:var(--accent);", text: bi("收起回核心 12 个 ▾", "Fold to top 12 ▾") }),
        ),
      );
      board.viewport.append(dock);
    }

    board.applyHighlight(null);
    stage.append(board.viewport);
  }

  // ---- 1D Clean File Schematic (NO External 1D Clutter — Compact Ports -> Hierarchical Traceback!) ----
  function renderLevel1D(data, hintText = "") {
    const path = state.filePath;
    const slice = getFileSymbolsSlice(path);
    if (!slice) {
      const loading = h(doc, "div", { class: "av-empty", text: bi("正在按需加载当前文件的函数层调用图…", "Loading function call graph for this file…") });
      stage.append(loading);
      void ensureFileSymbols(path).then(() => {
        if (destroyed || state.level !== "1d" || state.filePath !== path || loading.parentNode !== stage) return;
        if (getFileSymbolsSlice(path)) renderArchView();
        else loading.textContent = bi("暂时无法读取此文件的函数层，请刷新图谱。", "Function graph unavailable. Refresh the graph to retry.");
      });
      return;
    }

    const fileRow = findFile(path);
    const mod = fileRow?.moduleId ? findModule(fileRow.moduleId) : null;
    const sub = fileRow?.submoduleId ? findSubmodule(fileRow.submoduleId) : null;

    const fileSyms = (slice.nodes || []).slice().sort((a, b) => a.startLine - b.startLine);
    const internal = slice.internalEdges || [];
    const extInBySym = new Map();
    const extOutBySym = new Map();
    const fileByPath = new Map((data.files || []).map(f => [f.path, f]));

    for (const e of slice.externalEdges || []) {
      if (e.targetPath === path) {
        if (!extInBySym.has(e.target)) extInBySym.set(e.target, []);
        extInBySym.get(e.target).push(e);
      }
      if (e.sourcePath === path) {
        if (!extOutBySym.has(e.source)) extOutBySym.set(e.source, []);
        extOutBySym.get(e.source).push(e);
      }
    }

    // 1. Group class methods under their parent Class card (auto-fold on busy files > 16 symbols!)
    const classMap = new Map(); // classId -> { cls, methods: [] }
    const methodOwner = new Map(); // methodId -> classId
    for (const s of fileSyms) {
      if (s.kind === "class") classMap.set(s.id, { cls: s, methods: [] });
    }
    const classEntries = [...classMap.values()];
    for (const s of fileSyms) {
      if (s.kind !== "method") continue;
      const qn = s.qualifiedName || "";
      const owner = classEntries.find(c => {
        const prefix = `${c.cls.qualifiedName || c.cls.name}.`;
        return qn.startsWith(prefix);
      });
      if (owner) {
        owner.methods.push(s);
        methodOwner.set(s.id, owner.cls.id);
      }
    }

    // Auto-expand class if the currently selected symbol is one of its folded methods.
    const selectedSymId = state.selected?.kind === "symbol" ? state.selected.id : null;
    if (selectedSymId && methodOwner.has(selectedSymId)) {
      state.expandedClasses.add(methodOwner.get(selectedSymId));
    }

    const foldThreshold = fileSyms.length > 16;
    const foldedMethodIds = new Set();
    const foldedToClass = new Map(); // foldedMethodId -> classId
    const classMethodCounts = new Map(); // classId -> { total, folded }
    for (const { cls, methods } of classEntries) {
      const shouldFold = foldThreshold && methods.length >= 2 && !state.expandedClasses.has(cls.id);
      classMethodCounts.set(cls.id, { total: methods.length, folded: shouldFold });
      if (shouldFold) {
        for (const m of methods) {
          foldedMethodIds.add(m.id);
          foldedToClass.set(m.id, cls.id);
        }
      }
    }

    const resolveSymNode = id => foldedToClass.get(id) || id;

    // Aggregate external edges & internal degrees (rolling folded methods up onto their Class card!)
    const effExtIn = new Map();
    const effExtOut = new Map();
    const addMapArr = (map, k, item) => {
      if (!map.has(k)) map.set(k, []);
      map.get(k).push(item);
    };
    for (const [sid, list] of extInBySym.entries()) {
      const key = resolveSymNode(sid);
      for (const e of list) addMapArr(effExtIn, key, e);
    }
    for (const [sid, list] of extOutBySym.entries()) {
      const key = resolveSymNode(sid);
      for (const e of list) addMapArr(effExtOut, key, e);
    }

    const intDeg = new Map();
    const effInternal = [];
    const seenEffInt = new Set();
    for (const ie of internal) {
      const src = resolveSymNode(ie.source);
      const dst = resolveSymNode(ie.target);
      if (src === dst) continue;
      const key = `${src}->${dst}`;
      if (seenEffInt.has(key)) continue;
      seenEffInt.add(key);
      effInternal.push({ ...ie, effSource: src, effTarget: dst });
      intDeg.set(src, (intDeg.get(src) || 0) + 1);
      intDeg.set(dst, (intDeg.get(dst) || 0) + 1);
    }

    // 2. Core-first shelf for large files (default 18 core symbols; progressive expand up to 120!)
    const unFoldedSyms = fileSyms.filter(s => !foldedMethodIds.has(s.id));
    const score1D = s => (
      (s.id === selectedSymId ? 5000 : 0)
      + (s.change !== "unchanged" ? 1000 : 0)
      + (s.entrypoint ? 400 : 0)
      + (((effExtIn.get(s.id)?.length || 0) + (effExtOut.get(s.id)?.length || 0)) > 0 ? 220 : 0)
      + (s.kind === "class" ? 160 : 0)
      + (s.exported ? 100 : 0)
      + Math.min(80, (intDeg.get(s.id) || 0) * 8)
      - s.startLine * 0.001
    );
    const ranked1D = unFoldedSyms.slice().sort((a, b) => score1D(b) - score1D(a));
    const DEFAULT_1D_LIMIT = 18;
    const MAX_1D_CANVAS = 120;
    const requestedLimit = state.expanded1DLimits.get(path) || DEFAULT_1D_LIMIT;
    const effectiveLimit = ranked1D.length <= 22 ? ranked1D.length : Math.min(MAX_1D_CANVAS, Math.max(requestedLimit, ranked1D.filter(s => s.change !== "unchanged").length));
    const shown1D = ranked1D.slice(0, effectiveLimit);
    const hidden1DCount = Math.max(0, ranked1D.length - shown1D.length);
    const shown1DSet = new Set(shown1D.map(s => s.id));
    const visibleInternal = effInternal.filter(ie => shown1DSet.has(ie.effSource) && shown1DSet.has(ie.effTarget));

    const symItems = shown1D.map(s => ({
      id: s.id,
      sym: s,
      sortWeight: score1D(s),
    }));
    const cols1d = shown1D.length > 24 ? 5 : 4;
    const perCol1d = Math.max(6, Math.ceil(shown1D.length / cols1d));
    const columns = computeLeftToRightColumns(symItems, visibleInternal.map(e => ({ from: e.effSource, to: e.effTarget, weight: 2 })), {
      maxCols: cols1d, maxPerCol: perCol1d,
    });

    const NODE_W = 256, NODE_H = 104, COL_GAP = 108, ROW_GAP = 22;
    const FRAME_PAD_X = 56, FRAME_PAD_TOP = 64, FRAME_PAD_BOTTOM = 44;

    const maxRows = Math.max(1, ...columns.map(c => c.length));
    const innerW = Math.max(NODE_W, columns.length * NODE_W + Math.max(0, columns.length - 1) * COL_GAP);
    const innerH = maxRows * NODE_H + (maxRows - 1) * ROW_GAP;
    const frameW = innerW + FRAME_PAD_X * 2;
    const frameH = FRAME_PAD_TOP + innerH + FRAME_PAD_BOTTOM;
    const frameX = 64, frameY = 56;
    const boardW = Math.max(760, frameX * 2 + frameW);
    const boardH = Math.max(420, frameY + frameH + 72);

    const expanded = [...state.expandedClasses].filter(id => classMap.has(id)).sort();
    const viewKey = JSON.stringify(["1d", path, requestedLimit, expanded]);
    const board = createSpatialBoard(boardW, boardH, viewKey, {
      hintText,
      onBackgroundClick: () => { state.selected = null; board.applyHighlight(null); renderInspector(); },
    });
    activeBoardCleanup = board.viewport._cleanupPan;

    // 2D File Container Frame
    const ownerChainText = [mod?.name || fileRow?.moduleId, sub?.name].filter(Boolean).join(" › ");
    const frameMetaBits = [];
    if (ownerChainText) frameMetaBits.push(bi(`归属：${ownerChainText}`, `Owner: ${ownerChainText}`));
    if (shown1D.length < fileSyms.length) {
      frameMetaBits.push(bi(`显示 ${shown1D.length} / ${fileSyms.length} 符号`, `Showing ${shown1D.length} / ${fileSyms.length} symbols`));
    }
    const frameEl = h(doc, "div", { class: "av-container-frame is-file-frame", dataset: { atlasContainerFrame: "1d" } },
      h(doc, "div", { class: "av-frame-badge" },
        h(doc, "span", { class: "av-dim-tag", text: bi("代码文件", "Source File") }),
        h(doc, "span", { text: basename(path) }),
        frameMetaBits.length ? h(doc, "span", { class: "av-frame-meta", text: frameMetaBits.join(" · ") }) : null,
      ),
    );
    frameEl.style.left = `${frameX}px`;
    frameEl.style.top = `${frameY}px`;
    frameEl.style.width = `${frameW}px`;
    frameEl.style.height = `${frameH}px`;
    board.world.append(frameEl);

    const boxes = new Map();
    const labelObstacles1d = [];
    const hasIntIn = new Set(visibleInternal.map(e => e.effTarget));
    const hasIntOut = new Set(visibleInternal.map(e => e.effSource));
    const innerTopY = frameY + FRAME_PAD_TOP;

    const countModSpread = (edgeList, side) => {
      const mods = new Set();
      for (const e of edgeList) {
        const p = side === "in" ? e.sourcePath : e.targetPath;
        const m = fileByPath.get(p)?.moduleId;
        if (m) mods.add(m);
      }
      return mods.size;
    };

    columns.forEach((col, ci) => {
      const cx = frameX + FRAME_PAD_X + ci * (NODE_W + COL_GAP);
      const colH = col.length * NODE_H + (col.length - 1) * ROW_GAP;
      const startY = innerTopY + (innerH - colH) / 2;

      col.forEach((item, ri) => {
        const sym = item.sym;
        const cy = startY + ri * (NODE_H + ROW_GAP);
        const box = { x: cx, y: cy, w: NODE_W, h: NODE_H, col: ci, row: ri };
        boxes.set(sym.id, box);
        board.setBox(sym.id, box);
        labelObstacles1d.push({ x: cx, y: cy, w: NODE_W, h: NODE_H });

        const inEdges = effExtIn.get(sym.id) || [];
        const outEdges = effExtOut.get(sym.id) || [];
        const inModCount = countModSpread(inEdges, "in");
        const outModCount = countModSpread(outEdges, "out");
        const isSel = state.selected?.kind === "symbol" && state.selected.id === sym.id;
        const clsInfo = classMethodCounts.get(sym.id);

        let cls = "av-sym-node";
        if (sym.change === "added") cls += " is-added";
        else if (sym.change === "modified") cls += " is-changed";
        if (isSel) cls += " is-selected";

        const portStrip = h(doc, "div", { class: "av-sym-ports" },
          inEdges.length
            ? h(doc, "button", {
              type: "button",
              class: "av-sym-port-pill",
              dataset: { atlasSymPortIn: sym.id },
              title: bi(
                "点击溯源：本函数 → 功能层 → 关系 → 外部调用方功能层 → 结构层 → 代码层 → 函数层",
                "Trace callers: Symbol → 4D Module → Relation → Caller 4D → 3D → 2D → 1D",
              ),
              text: bi(`◀ 外部入 ${inEdges.length} (${inModCount}板块)`, `◀ In ${inEdges.length} (${inModCount} mod${inModCount === 1 ? "" : "s"})`),
              onClick: ev => { ev.stopPropagation(); select1DSymbol(sym, "in"); },
            })
            : h(doc, "span", { class: "av-sym-port-empty", text: bi("无外部调用", "No external calls") }),
          outEdges.length
            ? h(doc, "button", {
              type: "button",
              class: "av-sym-port-pill is-out",
              dataset: { atlasSymPortOut: sym.id },
              title: bi(
                "点击溯源：本函数 → 功能层 → 关系 → 外部目标功能层 → 结构层 → 代码层 → 函数层",
                "Trace callees: Symbol → 4D Module → Relation → Target 4D → 3D → 2D → 1D",
              ),
              text: bi(`外部出 ${outEdges.length} (${outModCount}板块) ▶`, `Out ${outEdges.length} (${outModCount} mod${outModCount === 1 ? "" : "s"}) ▶`),
              onClick: ev => { ev.stopPropagation(); select1DSymbol(sym, "out"); },
            })
            : h(doc, "span", { class: "av-sym-port-empty", text: "" }),
        );

        const fullSymLabel = sym.qualifiedName || sym.name;
        const displaySymLabel = (fullSymLabel.includes(".") && fullSymLabel.length > 22 && sym.name)
          ? (sym.kind === "method" ? `${fullSymLabel.split(".").slice(-2).join(".")}` : sym.name)
          : fullSymLabel;

        const symDescText = describe1DSymbol(sym, inEdges.length, outEdges.length, visibleInternal.filter(e => e.effSource === sym.id).length, currentLocale);
        const symDescTitle = sym.signature ? `${symDescText}\n${bi("签名：", "Signature: ")}${sym.signature}` : symDescText;
        const card = h(doc, "div", {
          class: cls,
          dataset: { atlasSymbol: sym.id },
          onMouseEnter: () => board.applyHighlight(sym.id),
          onMouseLeave: () => board.applyHighlight(null),
          onClick: ev => { ev.stopPropagation(); select1DSymbol(sym); },
        },
          h(doc, "span", { class: `av-port-dot is-left${hasIntIn.has(sym.id) || inEdges.length ? " has-link" : ""}` }),
          h(doc, "span", { class: `av-port-dot is-right${hasIntOut.has(sym.id) || outEdges.length ? " has-link" : ""}` }),
          h(doc, "div", { class: "av-sym-head" },
            h(doc, "span", { class: "av-sym-kind", text: symKindLabel(sym.kind, currentLocale), title: sym.kind }),
            h(doc, "span", { class: "av-sym-name", text: displaySymLabel, title: fullSymLabel }),
            clsInfo && clsInfo.total >= 2 && foldThreshold
              ? h(doc, "button", {
                type: "button",
                class: "av-sym-fold-btn",
                dataset: { atlasToggleClass: sym.id },
                title: clsInfo.folded ? bi("展开该类下的全部方法", "Expand methods of this class") : bi("收起该类下的方法", "Fold class methods"),
                text: clsInfo.folded ? bi(`${clsInfo.total} 方法 ▾`, `${clsInfo.total} methods ▾`) : bi("收起 ▴", "Fold ▴"),
                onClick: ev => {
                  ev.stopPropagation();
                  if (state.expandedClasses.has(sym.id)) state.expandedClasses.delete(sym.id);
                  else state.expandedClasses.add(sym.id);
                  renderArchView();
                },
              })
              : null,
            sym.annotationSource === "ai" ? h(doc, "span", { class: "av-dot av-dot-ai", title: bi("AI 函数注释", "AI symbol annotation") }) : null,
            sym.stale ? h(doc, "span", { class: "av-badge-stale", text: bi("待更新", "Stale") }) : null,
            sym.change !== "unchanged" ? h(doc, "span", { class: `av-dot av-dot-${sym.change}` }) : null,
            h(doc, "span", { class: "av-sym-line", text: `L${sym.startLine}` }),
          ),
          h(doc, "div", { class: "av-sym-doc", text: symDescText, title: symDescTitle }),
          portStrip,
        );
        card.style.left = `${cx}px`;
        card.style.top = `${cy}px`;
        card.style.width = `${NODE_W}px`;
        card.style.height = `${NODE_H}px`;
        board.world.append(card);
        board.nodeRegistry.set(sym.id, card);
        board.bindKeyboardNode(card, {
          id: sym.id,
          label: `${symKindLabel(sym.kind, currentLocale)} ${fullSymLabel}`,
          onSelect: () => select1DSymbol(sym),
        });
      });
    });

    // Crisp budgeted intra-file 1D wires (top 10 ambient, rest reveal on hover — ZERO spaghetti or pill pileups!)
    const counters = { same: 0, skip: 0, back: 0 };
    const placedLabels1d = [];
    const MAX_AMBIENT_1D = 10;
    let ambient1dVisible = 0;
    let total1dWires = 0;
    const ordered1dEdges = visibleInternal.slice().sort((a, b) =>
      ((b.change !== "unchanged" ? 1 : 0) - (a.change !== "unchanged" ? 1 : 0))
      || ((b.label ? 1 : 0) - (a.label ? 1 : 0))
      || ((a.line || 0) - (b.line || 0)),
    );
    for (const ie of ordered1dEdges) {
      const a = boxes.get(ie.effSource);
      const b = boxes.get(ie.effTarget);
      if (!a || !b) continue;
      total1dWires += 1;
      const keepVisible = ambient1dVisible < MAX_AMBIENT_1D || ie.change !== "unchanged" || Boolean(ie.label);
      if (keepVisible) ambient1dVisible += 1;
      const geom = routeSchematicEdge(a, b, counters, { corridorTop: innerTopY - 8, corridorBottom: innerTopY + innerH + 8 });
      const pillText = ie.label ? `L${ie.line} ✦` : `L${ie.line}`;
      const lblPos = keepVisible
        ? placeEdgeLabel(geom.labelX, geom.labelY, pillText, labelObstacles1d, placedLabels1d)
        : { x: geom.labelX, y: geom.labelY };
      board.addWire({
        d: geom.d,
        from: ie.effSource,
        to: ie.effTarget,
        edgeKey: `${ie.source}->${ie.target}`,
        cls: ie.change === "added" ? "is-added" : ie.change === "modified" ? "is-modified" : "",
        strokeWidth: 1.45,
        label: pillText,
        labelTitle: ie.label ? `${ie.label} (L${ie.line})` : bi(`L${ie.line} · 点击查看或补全调用语义`, `L${ie.line} · Click to inspect or annotate call semantics`),
        labelX: lblPos.x,
        labelY: lblPos.y,
        ambientHidden: !keepVisible,
        onClick: () => {
          state.selected = {
            kind: "edge",
            id: `${ie.source}->${ie.target}`,
            data: {
              edge: {
                from: ie.source,
                to: ie.target,
                label: ie.label || "",
                labelStale: Boolean(ie.labelStale),
                calls: 1,
                imports: 0,
                line: ie.line,
                kind: ie.kind,
              },
              dim: "1d",
            },
          };
          board.applyHighlight(null);
          renderInspector();
        },
      });
    }
    board.setBudgetHint(ambient1dVisible, total1dWires);

    // Bottom-right shelf for folded/collapsed symbols on huge files!
    if (hidden1DCount > 0 || (ranked1D.length > 22 && effectiveLimit > DEFAULT_1D_LIMIT)) {
      const dock = h(doc, "div", { class: "av-floor-dock", dataset: { atlasSymShelf: "1" }, onClick: ev => ev.stopPropagation() });
      const pill = h(doc, "div", { class: "av-dock-pill", style: "cursor:default;" });
      if (hidden1DCount > 0) {
        const atCanvasCap = effectiveLimit >= MAX_1D_CANVAS;
        pill.append(
          h(doc, "span", {
            text: atCanvasCap
              ? bi(`画布已达上限 ${MAX_1D_CANVAS} 个，其余 ${hidden1DCount} 个符号请按 / 直搜`, `Canvas cap ${MAX_1D_CANVAS} reached — press / to search remaining ${hidden1DCount} symbols`)
              : bi(`已收起 ${hidden1DCount} 个内部/低频符号（按 / 可直搜）`, `${hidden1DCount} internal/low-traffic symbols folded (press / to search)`),
          }),
        );
        if (!atCanvasCap) {
          const nextStep = Math.min(MAX_1D_CANVAS, effectiveLimit + 24);
          pill.append(h(doc, "button", {
            type: "button",
            class: "av-drill-btn",
            dataset: { atlasSymExpand: "more" },
            text: nextStep >= ranked1D.length ? bi("展开全部 ▴", "Show all ▴") : bi(`再展 ${nextStep - effectiveLimit} 个 ▴`, `Show +${nextStep - effectiveLimit} ▴`),
            onClick: () => { state.expanded1DLimits.set(path, nextStep); renderArchView(); },
          }));
        }
      } else {
        pill.append(h(doc, "span", { text: bi(`已展示全部 ${ranked1D.length} 个顶级符号`, `Showing all ${ranked1D.length} top-level symbols`) }));
      }
      if (effectiveLimit > DEFAULT_1D_LIMIT) {
        pill.append(h(doc, "button", {
          type: "button",
          class: "av-drill-btn",
          dataset: { atlasSymCollapse: "1" },
          text: bi("仅看核心 ▾", "Core only ▾"),
          onClick: () => { state.expanded1DLimits.delete(path); renderArchView(); },
        }));
      }
      dock.append(pill);
      board.viewport.append(dock);
    }

    board.applyHighlight(null);
    stage.append(board.viewport);
  }

  // ---------------- 1D Cross-Dimension Hierarchical Traceback Builder ----------------
  function renderTracebackSection(container, sym) {
    const data = ov();
    const myFile = findFile(sym.path);
    const myModId = sym.moduleId || myFile?.moduleId || "root";
    const mySubId = sym.submoduleId || myFile?.submoduleId || null;
    const myMod = findModule(myModId);
    const mySub = mySubId ? findSubmodule(mySubId) : null;
    const fileByPath = new Map((data.files || []).map(f => [f.path, f]));

    const slice = getFileSymbolsSlice(sym.path);
    const matchSymIds = new Set([sym.id]);
    if (sym.kind === "class" && !state.expandedClasses.has(sym.id)) {
      const prefix = `${sym.qualifiedName || sym.name}.`;
      for (const s of slice?.nodes || []) {
        if (s.kind === "method" && (s.qualifiedName || "").startsWith(prefix)) matchSymIds.add(s.id);
      }
    }
    const extEdges = slice?.externalEdges || [];
    const inEdges = extEdges.filter(e => matchSymIds.has(e.target));
    const outEdges = extEdges.filter(e => matchSymIds.has(e.source));
    const activeDir = state.tbDir === "out" ? "out" : "in";
    const activeEdges = activeDir === "in" ? inEdges : outEdges;

    // Group edges hierarchically: 4D Module -> 3D Submodule (nullable) -> 2D File -> 1D Symbol Edges!
    const tree4D = new Map();
    for (const edge of activeEdges) {
      const peerPath = activeDir === "in" ? edge.sourcePath : edge.targetPath;
      const peerSymId = activeDir === "in" ? edge.source : edge.target;
      const peerSymName = activeDir === "in" ? edge.sourceName : edge.targetName;
      const peerFile = fileByPath.get(peerPath);
      const peerModId = peerFile?.moduleId || "root";
      const peerSubId = peerFile?.submoduleId || null;

      if (!tree4D.has(peerModId)) tree4D.set(peerModId, { modId: peerModId, subs: new Map(), count: 0 });
      const g4 = tree4D.get(peerModId);
      g4.count += 1;

      const subKey = peerSubId || "__direct__";
      if (!g4.subs.has(subKey)) g4.subs.set(subKey, { subId: peerSubId, files: new Map(), count: 0 });
      const g3 = g4.subs.get(subKey);
      g3.count += 1;

      if (!g3.files.has(peerPath)) g3.files.set(peerPath, { path: peerPath, edges: [] });
      g3.files.get(peerPath).edges.push({ edge, peerPath, peerSymId, peerSymName });
    }

    const groups4D = [...tree4D.values()].sort((a, b) => {
      const sameA = a.modId === myModId ? 1 : 0;
      const sameB = b.modId === myModId ? 1 : 0;
      const testA = isTestModule(a.modId) ? 2 : 0;
      const testB = isTestModule(b.modId) ? 2 : 0;
      return (testA + sameA) - (testB + sameB) || b.count - a.count || a.modId.localeCompare(b.modId);
    });

    const sec = h(doc, "div", { class: "av-ins-section", dataset: { atlasTraceback: "1" } });
    const expandAll = () => {
      for (const g4 of groups4D) {
        state.tbExpanded.add(`4d:${activeDir}:${g4.modId}`);
        for (const [sk, g3] of g4.subs.entries()) {
          state.tbExpanded.add(`3d:${activeDir}:${g4.modId}:${sk}`);
          for (const p of g3.files.keys()) state.tbExpanded.add(`2d:${activeDir}:${p}`);
        }
      }
      renderInspector();
    };
    const collapseAll = () => {
      state.tbExpanded.clear();
      renderInspector();
    };

    sec.append(h(doc, "div", { class: "av-ins-sec-title" },
      h(doc, "span", { text: bi("跨层逐级溯源 (函数层 → 功能层 ↔ 对端函数)", "Cross-Layer Traceback (1D → 4D ↔ Peer 1D)") }),
      activeEdges.length
        ? h(doc, "button", {
          type: "button",
          class: "av-tb-mini-btn",
          text: state.tbExpanded.size ? bi("收起回功能层", "Collapse to 4D") : bi("展开全部层级", "Expand all"),
          onClick: () => { if (state.tbExpanded.size) collapseAll(); else expandAll(); },
        })
        : null,
    ));

    const box = h(doc, "div", { class: "av-tb-box" });

    // Stage 1: Upward Ownership Chain (1D -> 2D -> 3D -> 4D)
    const ownerRow = h(doc, "div", { class: "av-tb-owner" },
      h(doc, "span", { class: "av-dim-tag", text: bi("本源归属", "Owner") }),
      h(doc, "span", { style: "font-family:var(--font-mono);font-weight:600;", text: sym.name }),
      h(doc, "span", { class: "av-tb-arrow", text: "▲" }),
      h(doc, "button", {
        type: "button", class: "av-tb-owner-step", text: `${localizeLayerShort("2d", currentLocale)} ${basename(sym.path)}`,
        onClick: () => { if (mySubId) drillIntoSubmodule(myModId, mySubId); else drillIntoModule(myModId); },
      }),
    );
    if (mySub) {
      ownerRow.append(
        h(doc, "span", { class: "av-tb-arrow", text: "▲" }),
        h(doc, "button", { type: "button", class: "av-tb-owner-step", text: `${localizeLayerShort("3d", currentLocale)} ${mySub.name}`, onClick: () => drillIntoSubmodule(myModId, mySub.id) }),
      );
    }
    ownerRow.append(
      h(doc, "span", { class: "av-tb-arrow", text: "▲" }),
      h(doc, "button", { type: "button", class: "av-tb-owner-step", text: `${localizeLayerShort("4d", currentLocale)} ${myMod?.name || myModId}`, onClick: () => drillIntoModule(myModId) }),
    );
    box.append(ownerRow);

    // Direction Switcher
    box.append(h(doc, "div", { class: "av-tb-tabs" },
      h(doc, "button", {
        type: "button",
        class: `av-tb-tab${activeDir === "in" ? " is-active" : ""}`,
        dataset: { atlasTbDir: "in" },
        text: bi(`◀ 溯源谁调用了我 (${inEdges.length})`, `◀ Callers (${inEdges.length})`),
        onClick: () => { state.tbDir = "in"; state.tbExpanded.clear(); renderInspector(); },
      }),
      h(doc, "button", {
        type: "button",
        class: `av-tb-tab${activeDir === "out" ? " is-active" : ""}`,
        dataset: { atlasTbDir: "out" },
        text: bi(`▶ 溯源我调用了谁 (${outEdges.length})`, `▶ Callees (${outEdges.length})`),
        onClick: () => { state.tbDir = "out"; state.tbExpanded.clear(); renderInspector(); },
      }),
    ));

    if (!groups4D.length) {
      box.append(h(doc, "div", {
        style: "font-size:11.5px;color:var(--text-dim);padding:4px 2px;",
        text: activeDir === "in"
          ? bi("当前函数暂无跨文件调用方。", "No cross-file callers for this symbol.")
          : bi("当前函数暂未调用其他文件的函数。", "This symbol does not call symbols in other files."),
      }));
      sec.append(box);
      container.append(sec);
      return;
    }

    // Stage 2 -> 3 -> 4 -> 5 Interactive Expandable Ladder
    const treeEl = h(doc, "div", { class: "av-tb-tree" });
    for (const g4 of groups4D) {
      const peerMod = findModule(g4.modId);
      const isSame4D = g4.modId === myModId;
      const k4 = `4d:${activeDir}:${g4.modId}`;
      const open4 = state.tbExpanded.has(k4);

      const rel4D = isSame4D
        ? null
        : (activeDir === "in" ? find4DRelation(g4.modId, myModId) : find4DRelation(myModId, g4.modId));
      const bridgeText = isSame4D
        ? bi(`同功能板块内部协作（${myMod?.name || myModId}）`, `Intra-module collaboration (${myMod?.name || myModId})`)
        : rel4D?.label
          ? bi(`关系：${rel4D.label}`, `Relation: ${rel4D.label}`)
          : activeDir === "in"
            ? bi(
              `功能层关系：${peerMod?.name || g4.modId} → ${myMod?.name || myModId} (${rel4D ? `${rel4D.calls}调用` : `${g4.count}处`})`,
              `4D edge: ${peerMod?.name || g4.modId} → ${myMod?.name || myModId} (${rel4D ? `${rel4D.calls} calls` : `${g4.count} refs`})`,
            )
            : bi(
              `功能层关系：${myMod?.name || myModId} → ${peerMod?.name || g4.modId} (${rel4D ? `${rel4D.calls}调用` : `${g4.count}处`})`,
              `4D edge: ${myMod?.name || myModId} → ${peerMod?.name || g4.modId} (${rel4D ? `${rel4D.calls} calls` : `${g4.count} refs`})`,
            );

      const groupEl = h(doc, "div", { class: "av-tb-group" });
      groupEl.append(h(doc, "button", {
        type: "button",
        class: "av-tb-head",
        dataset: { atlasTb4d: g4.modId },
        onClick: () => {
          if (open4) state.tbExpanded.delete(k4); else state.tbExpanded.add(k4);
          renderInspector();
        },
      },
        h(doc, "div", { class: "av-tb-head-row" },
          h(doc, "span", { text: open4 ? "▾" : "▸" }),
          h(doc, "span", { class: "av-dim-tag", text: localizeLayer("4d", currentLocale) }),
          h(doc, "span", { style: "flex:1;", text: peerMod?.name || g4.modId }),
          h(doc, "span", { style: "font-size:11px;color:var(--text-dim);font-weight:400;", text: bi(`${g4.count} 处`, `${g4.count} refs`) }),
        ),
        h(doc, "div", { class: "av-tb-rel-bridge", text: bridgeText }),
      ));

      if (open4) {
        const ch4 = h(doc, "div", { class: "av-tb-children" });
        for (const [subKey, g3] of g4.subs.entries()) {
          const peerSub = g3.subId ? findSubmodule(g3.subId) : null;
          const k3 = `3d:${activeDir}:${g4.modId}:${subKey}`;
          const renderFilesInto = parentEl => {
            for (const [peerPath, g2] of g3.files.entries()) {
              const k2 = `2d:${activeDir}:${peerPath}`;
              const open2 = state.tbExpanded.has(k2);
              const fEdge = activeDir === "in" ? findFileEdge(peerPath, sym.path) : findFileEdge(sym.path, peerPath);
              parentEl.append(h(doc, "button", {
                type: "button",
                class: "av-tb-sub-btn",
                dataset: { atlasTb2d: peerPath },
                onClick: () => {
                  if (open2) state.tbExpanded.delete(k2); else state.tbExpanded.add(k2);
                  renderInspector();
                },
              },
                h(doc, "span", { text: `${open2 ? "▾" : "▸"} [${localizeLayerShort("2d", currentLocale)}] ${peerPath}` }),
                h(doc, "span", { style: "font-size:10.5px;color:var(--text-dim);", text: fEdge?.label || bi(`${g2.edges.length} 调用`, `${g2.edges.length} calls`) }),
              ));

              if (open2) {
                const ch2 = h(doc, "div", { class: "av-tb-children" });
                for (const item of g2.edges) {
                  const isModTop = item.peerSymName === "<module>";
                  const labelName = isModTop
                    ? bi(`模块顶层代码 (L${item.edge.line})`, `Module top-level (L${item.edge.line})`)
                    : `${item.peerSymName} (L${item.edge.line})`;
                  const canPreview = Boolean(!isModTop && loadSource && symbolsById.has(item.peerSymId));
                  const previewOpen = state.tbPreviewSym === item.peerSymId;
                  const edgeFromId = item.edge.source;
                  const edgeToId = item.edge.target;
                  const edgeFromLabel = item.edge.sourceName || edgeFromId.split("#")[1] || edgeFromId;
                  const edgeToLabel = item.edge.targetName || edgeToId.split("#")[1] || edgeToId;

                  const leaf = h(doc, "div", { class: "av-tb-leaf", dataset: { atlasTb1d: item.peerSymId } },
                    h(doc, "div", { class: "av-tb-leaf-top" },
                      h(doc, "span", { class: "av-tb-leaf-name", text: `[${localizeLayerShort("1d", currentLocale)}] ${labelName}` }),
                      h(doc, "div", { class: "av-tb-leaf-actions" },
                        h(doc, "button", {
                          type: "button",
                          class: "av-tb-mini-btn",
                          dataset: { atlasTbAnnotateEdge: `${edgeFromId}->${edgeToId}` },
                          title: bi("补全此函数调用的「A 靠 B 干什么」说明", "Annotate what this function relies on the target to do"),
                          text: hostCaps.canDispatchAgent ? bi("⚡ 补语义", "⚡ Annotate") : bi("✨ 补语义", "✨ Annotate"),
                          onClick: () => {
                            void triggerSingleAnnotate({
                              target: { scope: "node", layer: "1d", targetId: `${edgeFromId}->${edgeToId}` },
                              title: bi(`补全调用语义「${edgeFromLabel} → ${edgeToLabel}」`, `Annotate call "${edgeFromLabel} → ${edgeToLabel}"`),
                              subtitle: bi(
                                `说明函数「${edgeFromLabel}」调用「${edgeToLabel}」(L${item.edge.line}) 具体完成什么任务。`,
                                `Explain what "${edgeFromLabel}" relies on "${edgeToLabel}" (L${item.edge.line}) to do.`,
                              ),
                              prompt: [
                                `Use Atlas's atlas_annotate${annotateRunHint()} to describe the Function Layer call relation "${edgeFromId}->${edgeToId}" in ${annotateTargetLabel()} ${langTargetPhrase()}:`,
                                `- Inspect the call at ${item.edge.sourcePath || edgeFromId.split("#")[0]}:${item.edge.line} calling "${edgeToId}".`,
                                `- Call atlas_annotate with targetType: "relation", target: "${edgeFromId}->${edgeToId}" with a concise one-line explanation of what "${edgeFromLabel}" relies on "${edgeToLabel}" to do.`,
                              ].join("\n"),
                            });
                          },
                        }),
                        canPreview ? h(doc, "button", {
                          type: "button",
                          class: "av-tb-mini-btn",
                          text: previewOpen ? bi("收起代码", "Hide code") : bi("看代码", "Source"),
                          onClick: () => {
                            state.tbPreviewSym = previewOpen ? null : item.peerSymId;
                            renderInspector();
                          },
                        }) : null,
                        h(doc, "button", {
                          type: "button",
                          class: "av-tb-mini-btn",
                          text: bi("跳至函数层 ↗", "Jump 1D ↗"),
                          onClick: () => drillIntoFile(item.peerPath, isModTop ? null : item.peerSymId),
                        }),
                      ),
                    ),
                    item.edge.label ? h(doc, "div", { class: "av-rel-label", style: "font-size:11px;margin-top:2px;", text: `${bi("语义：", "Note: ")}${item.edge.label}` }) : null,
                  );
                  if (previewOpen && canPreview) {
                    const previewHost = h(doc, "div");
                    if (sourceCache.has(item.peerSymId)) {
                      previewHost.append(renderSourceLines(doc, sourceCache.get(item.peerSymId)));
                    } else {
                      previewHost.append(h(doc, "div", { style: "font-size:11px;color:var(--text-dim);", text: bi("正在读取调用方源码…", "Loading caller source…") }));
                      const sig = activeAbort ? activeAbort.signal : undefined;
                      void Promise.resolve(loadSource(item.peerSymId, sig)).then(res => {
                        if (destroyed) return;
                        sourceCache.set(item.peerSymId, res);
                        if (state.tbPreviewSym === item.peerSymId) renderInspector();
                      }).catch(() => {});
                    }
                    leaf.append(previewHost);
                  }
                  ch2.append(leaf);
                }
                parentEl.append(ch2);
              }
            }
          };

          if (!peerSub) {
            renderFilesInto(ch4);
          } else {
            const open3 = state.tbExpanded.has(k3);
            const rel3D = isSame4D && mySubId && peerSub.id !== mySubId
              ? (activeDir === "in" ? find3DRelation(peerSub.id, mySubId) : find3DRelation(mySubId, peerSub.id))
              : null;
            ch4.append(h(doc, "button", {
              type: "button",
              class: "av-tb-sub-btn",
              dataset: { atlasTb3d: peerSub.id },
              onClick: () => {
                if (open3) state.tbExpanded.delete(k3); else state.tbExpanded.add(k3);
                renderInspector();
              },
            },
              h(doc, "span", { text: `${open3 ? "▾" : "▸"} [${localizeLayerShort("3d", currentLocale)}] ${peerSub.name}${rel3D?.label ? ` · ${rel3D.label}` : ""}` }),
              h(doc, "span", { style: "font-size:10.5px;color:var(--text-dim);", text: bi(`${g3.files.size} 文件 · ${g3.count} 处`, `${g3.files.size}f · ${g3.count} refs`) }),
            ));
            if (open3) {
              const ch3 = h(doc, "div", { class: "av-tb-children" });
              renderFilesInto(ch3);
              ch4.append(ch3);
            }
          }
        }
        groupEl.append(ch4);
      }
      treeEl.append(groupEl);
    }

    box.append(treeEl);
    sec.append(box);
    container.append(sec);
  }

  // ---------------- Right Contextual Focus Inspector ----------------
  function renderRiskCard(risk) {
    const card = h(doc, "div", { class: `av-risk-card is-${risk.severity || "warn"}` },
      h(doc, "div", { class: "av-risk-head" },
        h(doc, "span", {
          class: risk.source === "ai" ? "av-badge-ai" : "av-search-tag",
          text: risk.source === "ai" ? bi("AI 检查点", "AI Checkpoint") : bi("静态实测", "Measured"),
        }),
        risk.stale ? h(doc, "span", { class: "av-badge-stale", text: bi("已过期", "Stale") }) : null,
        h(doc, "span", { text: risk.path }),
      ),
      h(doc, "div", { text: localizeRiskNote(risk, currentLocale) }),
    );
    if (risk.callers?.length) {
      const chips = h(doc, "div", { class: "av-caller-chips" });
      for (const c of risk.callers) {
        chips.append(h(doc, "button", {
          type: "button",
          class: "av-caller-btn",
          text: `${basename(c.path)}#${c.name} ↗`,
          title: bi(`跳转到旁路调用方 ${c.path}`, `Jump to untouched caller ${c.path}`),
          onClick: () => drillIntoFile(c.path, c.id),
        }));
      }
      card.append(chips);
    }
    return card;
  }

  function mountCodeViewer(container, { path, symbolId, allowSymbolDiff }) {
    const tabs = h(doc, "div", { class: "av-code-tabs" });
    const choices = [];
    if (allowSymbolDiff && symbolId && loadSymbolDiff) choices.push(["symbolDiff", bi("符号 Diff", "Symbol Diff")]);
    if (path && loadDiff) choices.push(["diff", bi("整文件 Diff", "File Diff")]);
    if (symbolId && loadSource) choices.push(["source", bi("源码", "Source")]);
    if (!choices.length) return;

    if (!choices.some(([k]) => k === state.codeTab)) state.codeTab = choices[0][0];
    const codeHost = h(doc, "div");

    function showSource(source) {
      const removed = symbolsById.get(symbolId)?.change === "removed";
      if (onOpenExternalSource && (source.path !== path || (removed && !source.historical))) {
        codeHost.append(h(doc, "div", { role: "alert",
          text: bi("图谱源码版本已变化，请重新读取。", "The source revision changed. Refresh the graph to reload it."),
        }));
        return;
      }
      if (source.historical) {
        codeHost.append(h(doc, "span", { class: "av-search-tag",
          text: bi("保留源码 · 只读", "Retained source · Read-only"),
        }));
      }
      if (onOpenExternalSource && !removed && source.historical === false && source.sha256) {
        const jump = h(doc, "button", {
          type: "button",
          class: "av-code-tab",
          dataset: { atlasPreviewOpenSource: "" },
          text: bi("在工作间打开源码", "Open source in Workroom"),
          onClick: async () => {
            const signal = activeAbort?.signal;
            jump.disabled = true;
            try {
              await onOpenExternalSource(symbolId, source, signal);
            } catch (error) {
              if (!destroyed && !signal?.aborted) setStatus(error.message, "error");
            } finally {
              if (jump.isConnected) jump.disabled = false;
            }
          },
        });
        codeHost.append(jump);
      }
      codeHost.append(renderSourceLines(doc, source));
    }

    const loadActive = () => {
      clearNode(codeHost);
      const tab = state.codeTab;
      if (tab === "symbolDiff" && symbolId && loadSymbolDiff) {
        if (symDiffCache.has(symbolId)) {
          codeHost.append(renderDiffLines(doc, symDiffCache.get(symbolId).text));
          return;
        }
        codeHost.append(h(doc, "div", { style: "font-size:12px;color:var(--text-dim);", text: bi("正在读取符号级 Diff…", "Loading symbol diff…") }));
        const sig = activeAbort ? activeAbort.signal : undefined;
        void Promise.resolve(loadSymbolDiff(symbolId, sig)).then(res => {
          if (destroyed) return;
          symDiffCache.set(symbolId, res);
          if (state.codeTab === "symbolDiff") {
            clearNode(codeHost);
            codeHost.append(renderDiffLines(doc, res.text));
          }
        }).catch(err => {
          if (!destroyed) { clearNode(codeHost); codeHost.append(h(doc, "div", { style: "color:var(--red);font-size:12px;", text: err.message })); }
        });
      } else if (tab === "diff" && path && loadDiff) {
        if (diffCache.has(path)) {
          codeHost.append(renderDiffLines(doc, diffCache.get(path).text));
          return;
        }
        codeHost.append(h(doc, "div", { style: "font-size:12px;color:var(--text-dim);", text: bi("正在读取文件 Diff…", "Loading file diff…") }));
        const sig = activeAbort ? activeAbort.signal : undefined;
        void Promise.resolve(loadDiff(path, sig)).then(res => {
          if (destroyed) return;
          diffCache.set(path, res);
          if (state.codeTab === "diff") {
            clearNode(codeHost);
            codeHost.append(renderDiffLines(doc, res.text));
          }
        }).catch(err => {
          if (!destroyed) { clearNode(codeHost); codeHost.append(h(doc, "div", { style: "color:var(--red);font-size:12px;", text: err.message })); }
        });
      } else if (tab === "source" && symbolId && loadSource) {
        if (sourceCache.has(symbolId)) {
          showSource(sourceCache.get(symbolId));
          return;
        }
        codeHost.append(h(doc, "div", { style: "font-size:12px;color:var(--text-dim);", text: bi("正在读取源码…", "Loading source…") }));
        const sig = activeAbort ? activeAbort.signal : undefined;
        void Promise.resolve(loadSource(symbolId, sig)).then(res => {
          if (destroyed || sig?.aborted) return;
          sourceCache.set(symbolId, res);
          if (state.codeTab === "source") {
            clearNode(codeHost);
            showSource(res);
          }
        }).catch(err => {
          if (!destroyed && !sig?.aborted) { clearNode(codeHost); codeHost.append(h(doc, "div", { style: "color:var(--red);font-size:12px;", text: err.message })); }
        });
      }
    };

    for (const [key, label] of choices) {
      tabs.append(h(doc, "button", {
        type: "button",
        class: `av-code-tab${state.codeTab === key ? " is-active" : ""}`,
        dataset: { atlasCodeTab: key },
        text: label,
        onClick: () => {
          state.codeTab = key;
          for (const btn of tabs.childNodes) btn.classList.toggle("is-active", btn.textContent === label);
          loadActive();
        },
      }));
    }

    container.append(
      h(doc, "div", { class: "av-ins-sec-title" }, h(doc, "span", { text: bi("代码与差异", "Code & Diff") }), tabs),
      codeHost,
    );
    loadActive();
  }

  function renderInspector() {
    clearNode(inspector);
    const wasOpen = inspector.classList.contains("is-open");
    const sel = state.selected;
    const sameBoard = lastInspectorPan?.viewKey === activeBoardKey;
    if (!sel || !ov()) {
      inspector.classList.remove("is-open");
      lastInspectorPan = null;
      syncInspectorLayout();
      // Closing a detail while going back must not recenter the destination.
      if (wasOpen && sameBoard && activeBoardSyncInspector) activeBoardSyncInspector(true, false, null);
      return;
    }
    if (sel.kind === "symbol" && symbolsById.has(sel.id)) sel.data = symbolsById.get(sel.id);
    inspector.classList.add("is-open");
    syncInspectorLayout();
    if (activeBoardSyncInspector && (!wasOpen || !sameBoard || sel.kind !== lastInspectorPan.kind || sel.id !== lastInspectorPan.id)) {
      lastInspectorPan = { viewKey: activeBoardKey, kind: sel.kind, id: sel.id };
      activeBoardSyncInspector(wasOpen, true, sel);
    }

    const data = ov();
    const headKicker = h(doc, "div", { class: "av-ins-kicker" });
    const headTitle = h(doc, "div", { class: "av-ins-title" });
    const insBody = h(doc, "div", { class: "av-ins-body" });
    const currentDock = effectiveDock();
    const dockButtons = [
      ["right", bi("右侧", "Right"), bi("停靠右侧分栏", "Dock inspector right")],
      ["bottom", bi("底部", "Bottom"), bi("停靠底部抽屉（窄窗推荐）", "Dock inspector bottom")],
      ["float", bi("浮层", "Float"), bi("浮动覆盖在画布右侧", "Float inspector over canvas")],
    ].map(([mode, label, titleText]) => h(doc, "button", {
      type: "button",
      class: `av-ins-dock-btn${currentDock === mode ? " is-active" : ""}`,
      text: label,
      title: titleText,
      "aria-pressed": currentDock === mode ? "true" : "false",
      dataset: { atlasInspectorDock: mode },
      onClick: () => {
        layoutState.pinnedDock = mode;
        saveLayoutState();
        syncInspectorLayout();
        renderInspector();
      },
    }));

    inspector.append(
      createInspectorResizer(),
      h(doc, "div", { class: "av-ins-head" },
        h(doc, "div", { class: "av-ins-title-wrap" }, headKicker, headTitle),
        h(doc, "div", { class: "av-ins-head-controls" },
          h(doc, "div", { class: "av-ins-dock-group", role: "group", "aria-label": bi("详情栏布局", "Inspector layout") }, ...dockButtons),
          h(doc, "button", {
            type: "button",
            class: "av-ins-close",
            text: "×",
            title: bi("关闭详情面板", "Close Inspector"),
            onClick: () => {
              state.selected = null;
              if (activeBoardResetHighlight) activeBoardResetHighlight();
              renderInspector();
            },
          }),
        ),
      ),
      insBody,
    );

    if (sel.kind === "delta") return renderChangeInspector(sel.data, headKicker, headTitle, insBody);
    if (sel.kind === "step") {
      const { step, stepIdx } = sel.data;
      const mod = findModule(step.moduleId);
      const sub = step.submoduleId ? findSubmodule(step.submoduleId) : null;
      const fileLoc = step.symbolName ? `${basename(step.path)}#${step.symbolName}` : basename(step.path);
      headKicker.append(
        h(doc, "span", { class: "av-dim-tag", text: `STEP ${stepIdx + 1}` }),
        h(doc, "span", { text: [fileLoc, mod?.name || step.moduleId, sub?.name].filter(Boolean).join(" · ") }),
      );
      headTitle.textContent = step.label;

      insBody.append(h(doc, "div", { class: "av-ins-actions" },
        h(doc, "button", {
          type: "button",
          class: "av-btn-primary",
          dataset: { atlasLocateArch: "1" },
          text: bi("在函数层定位 ↗", "Locate in Function (1D) ↗"),
          onClick: () => drillIntoFile(step.path, step.symbolId || null),
        }),
        mod ? h(doc, "button", {
          type: "button",
          class: "av-btn-ghost",
          text: bi(`查看板块 ${mod.name}`, `Open Module ${mod.name}`),
          onClick: () => { state.mode = "arch"; drillIntoModule(mod.id); },
        }) : null,
      ));

      if (step.summary) {
        insBody.append(h(doc, "div", { class: "av-ins-section" },
          h(doc, "div", { class: "av-ins-sec-title", text: bi("函数说明", "Summary") }),
          h(doc, "div", { text: step.summary }),
        ));
      }

      const stepNoteText = localizeStepChangeNote(step, currentLocale);
      if (stepNoteText) {
        insBody.append(h(doc, "div", { class: "av-ins-section" },
          h(doc, "div", { class: "av-ins-sec-title", text: bi("本步变化", "Step Change") }),
          h(doc, "div", { text: stepNoteText }),
        ));
      }

      const codeSec = h(doc, "div", { class: "av-ins-section" });
      mountCodeViewer(codeSec, { path: step.path, symbolId: step.symbolId, allowSymbolDiff: step.change !== "unchanged" });
      if (codeSec.childNodes.length) insBody.append(codeSec);

      const matchedRisks = (data.changeMap?.risks || data.risks || []).filter(r => (step.symbolId ? r.symbolId === step.symbolId : r.path === step.path));
      if (matchedRisks.length) {
        const rSec = h(doc, "div", { class: "av-ins-section" },
          h(doc, "div", { class: "av-ins-sec-title", text: bi(`关联风险与旁路边界 (${matchedRisks.length})`, `Risks & Untouched Callers (${matchedRisks.length})`) }),
        );
        for (const r of matchedRisks) rSec.append(renderRiskCard(r));
        insBody.append(rSec);
      }

      const flowSteps = sel.data.flow?.steps || [];
      if (flowSteps.length > 1) {
        const navList = h(doc, "div", { class: "av-step-neighbors" });
        const addNeighbor = (idx, tag) => {
          const targetStep = flowSteps[idx];
          if (!targetStep) return;
          navList.append(h(doc, "button", {
            type: "button",
            class: "av-step-neighbor-btn",
            dataset: { atlasStepNeighbor: String(idx) },
            onClick: () => {
              state.selectedStepIdx = idx;
              state.codeTab = targetStep.symbolId ? "symbolDiff" : "diff";
              state.selected = flowSelection(sel.data.flow, idx);
              renderAll();
            },
          },
            h(doc, "span", { class: "av-step-neighbor-tag", text: tag }),
            h(doc, "span", { class: "av-step-neighbor-label", text: `${idx + 1}. ${targetStep.label}` }),
          ));
        };
        addNeighbor(stepIdx - 1, bi("← 上一步", "← Prev"));
        addNeighbor(stepIdx + 1, bi("下一步 →", "Next →"));
        insBody.append(h(doc, "div", { class: "av-ins-section" },
          h(doc, "div", { class: "av-ins-sec-title", text: bi(`所属链路上下文（第 ${stepIdx + 1}/${flowSteps.length} 步）`, `Flow Context (Step ${stepIdx + 1}/${flowSteps.length})`) }),
          navList,
        ));
      }
      return;
    }

    if (sel.kind === "module") {
      const mod = sel.data;
      headKicker.append(h(doc, "span", { class: "av-dim-tag", text: bi("功能层板块", "Functional Module (4D)") }), h(doc, "span", { text: mod.scope }));
      headTitle.textContent = mod.name;

      const actions = h(doc, "div", { class: "av-ins-actions" });
      if (mod.change !== "removed") {
        actions.append(h(doc, "button", {
          type: "button",
          class: "av-btn-primary",
          text: mod.hasSubmodules
            ? bi(`进入结构层 (${mod.submoduleCount}) →`, `Structural 3D (${mod.submoduleCount}) →`)
            : bi(`进入代码层 (${mod.fileCount}) →`, `Code 2D (${mod.fileCount}) →`),
          onClick: () => drillIntoModule(mod.id),
        }));
      }
      if (mod.change !== "unchanged") {
        actions.append(h(doc, "button", {
          type: "button",
          class: "av-btn-ghost",
          text: bi("查看此板块改动流程 →", "View Module Change Flow →"),
          onClick: () => openFlowForModule(mod.id),
        }));
      }
      if (mod.change !== "removed") {
        const icon = hostCaps.canDispatchAgent ? "⚡" : "✨";
        actions.append(h(doc, "button", {
          type: "button",
          class: "av-btn-violet",
          dataset: { atlasAnnotateOne: "module" },
          text: onAnnotate ? bi("补全此板块", "Annotate this module") : bi(`${icon} 补全此板块（含结构层）`, `${icon} Annotate Module (+3D)`),
          onClick: () => {
            const connRels = (data.relations || []).filter(r => r.from === mod.id || r.to === mod.id).map(r => `${r.from}->${r.to}`);
            void triggerSingleAnnotate({
              target: { scope: "node", layer: "4d", targetId: mod.id },
              title: bi(`补全功能板块「${mod.name}」`, `Annotate Module "${mod.name}"`),
              subtitle: bi(
                `为板块 ${mod.id} 补充职责、能力标签、内部结构子模块与相邻跨板块关系说明。`,
                `Annotate role, capabilities, internal 3D submodules, and neighboring relations for ${mod.id}.`,
              ),
              prompt: [
                `Use Atlas's atlas_annotate${annotateRunHint()} to annotate Functional Layer module "${mod.id}" (${mod.scope}) of ${annotateTargetLabel()} ${langTargetPhrase()}:`,
                `- Inspect entry files under ${mod.scope} and update targetType: "module", target: "${mod.id}" (name, summary, 2-4 capabilities).`,
                mod.hasSubmodules ? `- Also refine its Structural Layer (3D) submodules via targetType: "submodule", target: "${mod.id}".` : "",
                connRels.length ? `- Also ensure connected Functional Layer relations are explained ("A relies on B to ..."): ${connRels.join(", ")}` : "",
              ].filter(Boolean).join("\n"),
            });
          },
        }));
      }
      insBody.append(actions);

      const modSum = describeModuleSummary(mod, currentLocale);
      if (modSum || mod.detail) {
        insBody.append(h(doc, "div", { class: "av-ins-section" },
          h(doc, "div", { class: "av-ins-sec-title" },
            h(doc, "span", { text: bi("板块职责与能力概述", "Module Responsibility") }),
            renderSourceBadge(doc, mod.annotationSource, mod.stale, currentLocale),
          ),
          modSum ? h(doc, "div", { text: modSum }) : null,
          currentLocale !== "en" && mod.autoSummary && mod.autoSummary !== mod.summary && mod.annotationSource !== "ai"
            ? h(doc, "div", { style: "color:var(--text-muted);font-size:12px;", text: mod.autoSummary })
            : null,
          mod.detail ? h(doc, "div", { style: "color:var(--text-muted);font-size:12px;", text: mod.detail }) : null,
        ));
      }

      if (mod.capabilities?.length) {
        insBody.append(h(doc, "div", { class: "av-ins-section" },
          h(doc, "div", { class: "av-ins-sec-title", text: bi("核心子能力", "Capabilities") }),
          h(doc, "div", { class: "av-caps", style: "flex-wrap:wrap;" }, mod.capabilities.map(c => h(doc, "span", { class: "av-cap", text: c }))),
        ));
      }

      const rels = (data.relations || []).filter(r => r.from === mod.id || r.to === mod.id);
      if (rels.length) {
        const sec = h(doc, "div", { class: "av-ins-section" },
          h(doc, "div", { class: "av-ins-sec-title", text: bi(`协作关系：A 靠 B 干什么 (${rels.length})`, `Relations: A relies on B to… (${rels.length})`) }),
        );
        for (const r of rels) {
          const isOut = r.from === mod.id;
          const peer = findModule(isOut ? r.to : r.from);
          sec.append(h(doc, "button", {
            type: "button",
            class: "av-rel-row",
            onClick: () => { state.selected = { kind: "edge", id: `${r.from}->${r.to}`, data: { edge: r, dim: "4d" } }; renderInspector(); },
          },
            h(doc, "div", { class: "av-rel-top" },
              h(doc, "span", { text: isOut ? bi(`依赖 → ${peer?.name || r.to}`, `Uses → ${peer?.name || r.to}`) : bi(`被 ${peer?.name || r.from} 依赖`, `Used by ${peer?.name || r.from}`) }),
              h(doc, "span", { style: "font-size:11px;color:var(--text-dim);", text: r.protocol ? bi("协议桥接", "Protocol") : bi(`${r.calls}调用·${r.imports}导入`, `${r.calls}c·${r.imports}i`) }),
            ),
            r.label ? h(doc, "div", { class: "av-rel-label", text: r.label }) : null,
            r.samples?.length ? h(doc, "div", { class: "av-rel-samples", text: r.samples.slice(0, 2).join("  |  ") }) : null,
          ));
        }
        insBody.append(sec);
      }
      return;
    }

    if (sel.kind === "submodule") {
      const sub = sel.data;
      headKicker.append(
        h(doc, "span", { class: "av-dim-tag", text: sub.isHub ? bi("结构层 · 共享底座", "Structural · Shared Hub") : bi("结构层 · 子模块", "Structural · Submodule") }),
        h(doc, "span", { text: bi(`${sub.fileCount} 文件`, `${sub.fileCount} files`) }),
      );
      headTitle.textContent = sub.name;
      const subIcon = hostCaps.canDispatchAgent ? "⚡" : "✨";
      insBody.append(h(doc, "div", { class: "av-ins-actions" },
        h(doc, "button", { type: "button", class: "av-btn-primary", text: bi("进入代码层文件协作 →", "Open Code Layer (2D) →"), onClick: () => drillIntoSubmodule(sub.moduleId, sub.id) }),
        h(doc, "button", {
          type: "button",
          class: "av-btn-violet",
          dataset: { atlasAnnotateOne: "submodule" },
          text: onAnnotate ? bi("补全此子模块", "Annotate this submodule") : bi(`${subIcon} 补全此子模块（含代码层）`, `${subIcon} Annotate Submodule (+2D)`),
          onClick: () => {
            const batchPaths = (sub.paths || []).slice(0, 25);
            void triggerSingleAnnotate({
              target: { scope: "node", layer: "3d", targetId: sub.id },
              title: bi(`补全结构子模块「${sub.name}」及代码层文件`, `Annotate Submodule "${sub.name}" & Files`),
              subtitle: bi(`为子模块 ${sub.name} 及前 ${batchPaths.length} 个源码文件补充说明。`, `Annotate submodule "${sub.name}" and its first ${batchPaths.length} files.`),
              prompt: [
                `Use Atlas's atlas_annotate${annotateRunHint()} to annotate Structural Layer submodule "${sub.name}" (${sub.id}) and its Code Layer files in ${annotateTargetLabel()} ${langTargetPhrase()}:`,
                `- Inspect these ${batchPaths.length} files and batch-call atlas_annotate with targetType: "file" for each:`,
                ...batchPaths.map(p => `  - ${p}`),
                `- Also refine the Structural Layer submodule summary for "${sub.moduleId}" if needed.`,
              ].join("\n"),
            });
          },
        }),
      ));
      const subSum = describeSubmoduleSummary(sub, currentLocale);
      if (subSum) {
        insBody.append(h(doc, "div", { class: "av-ins-section" },
          h(doc, "div", { class: "av-ins-sec-title" },
            h(doc, "span", { text: bi("子模块职责", "Submodule Role") }),
            renderSourceBadge(doc, sub.annotationSource, sub.stale, currentLocale),
          ),
          h(doc, "div", { text: subSum }),
          currentLocale !== "en" && sub.autoSummary && sub.autoSummary !== sub.summary && sub.annotationSource !== "ai"
            ? h(doc, "div", { style: "color:var(--text-muted);font-size:12px;", text: sub.autoSummary })
            : null,
        ));
      }

      // Show how this 3D submodule extends outward through the 4D container walls!
      const extRows = [
        ...(sub.externalIn || []).map(x => ({ dir: "in", ...x })),
        ...(sub.externalOut || []).map(x => ({ dir: "out", ...x })),
      ];
      if (extRows.length) {
        const eSec = h(doc, "div", { class: "av-ins-section" },
          h(doc, "div", { class: "av-ins-sec-title", text: bi(`穿透功能板块的外延接口 (${extRows.length})`, `Cross-Boundary Links (${extRows.length})`) }),
        );
        for (const x of extRows) {
          const peer = findModule(x.moduleId);
          const parentRel = x.dir === "in" ? find4DRelation(x.moduleId, sub.moduleId) : find4DRelation(sub.moduleId, x.moduleId);
          eSec.append(h(doc, "button", {
            type: "button",
            class: "av-rel-row",
            onClick: () => drillIntoModule(x.moduleId),
          },
            h(doc, "div", { class: "av-rel-top" },
              h(doc, "span", { text: x.dir === "in" ? bi(`◀ 来自外部板块：${peer?.name || x.moduleId}`, `◀ From external: ${peer?.name || x.moduleId}`) : bi(`▶ 指向外部板块：${peer?.name || x.moduleId}`, `▶ To external: ${peer?.name || x.moduleId}`) }),
              h(doc, "span", { style: "font-size:11px;color:var(--text-dim);", text: bi(`${x.calls || 0}调用·${x.imports || 0}导入`, `${x.calls || 0}c·${x.imports || 0}i`) }),
            ),
            parentRel?.label ? h(doc, "div", { class: "av-rel-label", text: relationLabel(parentRel) }) : null,
            x.samples?.length ? h(doc, "div", { class: "av-rel-samples", text: x.samples.slice(0, 2).join("  |  ") }) : null,
          ));
        }
        insBody.append(eSec);
      }

      const fSec = h(doc, "div", { class: "av-ins-section" },
        h(doc, "div", { class: "av-ins-sec-title", text: bi(`包含文件 (前 12 / ${sub.paths.length})`, `Files (Top 12 / ${sub.paths.length})`) }),
      );
      for (const p of sub.paths.slice(0, 12)) {
        fSec.append(h(doc, "button", {
          type: "button",
          class: "av-rel-row",
          onClick: () => drillIntoFile(p),
        }, h(doc, "div", { class: "av-rel-top" }, h(doc, "span", { text: basename(p) }), h(doc, "span", { style: "font-size:11px;color:var(--text-dim);", text: bi("函数层 →", "1D →") }))));
      }
      insBody.append(fSec);
      return;
    }

    if (sel.kind === "edge") {
      const { edge, dim } = sel.data;
      const symLabel = id => symbolsById.get(id)?.qualifiedName || symbolsById.get(id)?.name || (String(id).includes("#") ? String(id).split("#")[1] : id);
      const fromName = dim === "4d" ? (findModule(edge.from)?.name || edge.from)
        : dim === "3d" ? (findSubmodule(edge.from)?.name || edge.from)
        : dim === "1d" ? symLabel(edge.from)
        : basename(edge.from);
      const toName = dim === "4d" ? (findModule(edge.to)?.name || edge.to)
        : dim === "3d" ? (findSubmodule(edge.to)?.name || edge.to)
        : dim === "1d" ? symLabel(edge.to)
        : basename(edge.to);
      const dimName = localizeLayer(dim, currentLocale);
      headKicker.append(
        h(doc, "span", { class: "av-dim-tag", text: bi(`${dimName}关系`, `${dimName} Relation`) }),
        edge.protocol ? h(doc, "span", { class: "av-badge-proto", text: bi("跨语言协议桥接", "Protocol Bridge") }) : null,
        dim === "1d" && edge.line ? h(doc, "span", { text: bi(`调用行 L${edge.line}`, `Line L${edge.line}`) }) : null,
      );
      headTitle.textContent = `${fromName} → ${toName}`;

      const edgeIcon = hostCaps.canDispatchAgent ? "⚡" : "✨";
      const edgeActions = h(doc, "div", { class: "av-ins-actions" });
      if (dim === "4d") {
        edgeActions.append(
          h(doc, "button", { type: "button", class: "av-btn-ghost", text: bi(`进入 ${fromName} →`, `Open ${fromName} →`), onClick: () => drillIntoModule(edge.from) }),
          h(doc, "button", { type: "button", class: "av-btn-primary", text: bi(`进入 ${toName} →`, `Open ${toName} →`), onClick: () => drillIntoModule(edge.to) }),
        );
      } else if (dim === "1d") {
        const srcSym = symbolsById.get(edge.from);
        const dstSym = symbolsById.get(edge.to);
        if (srcSym) edgeActions.append(h(doc, "button", { type: "button", class: "av-btn-ghost", text: bi(`查看 ${fromName}`, `Inspect ${fromName}`), onClick: () => select1DSymbol(srcSym) }));
        if (dstSym) edgeActions.append(h(doc, "button", { type: "button", class: "av-btn-primary", text: bi(`查看 ${toName}`, `Inspect ${toName}`), onClick: () => select1DSymbol(dstSym) }));
      }
      edgeActions.append(h(doc, "button", {
        type: "button",
        class: "av-btn-violet",
        dataset: { atlasAnnotateOne: "edge" },
        text: onAnnotate ? bi("补全此关系语义", "Annotate this relationship") : bi(`${edgeIcon} 补全此关系语义`, `${edgeIcon} Annotate Relation`),
        onClick: () => {
          void triggerSingleAnnotate({
            target: { scope: "node", layer: dim, targetId: `${edge.from}->${edge.to}` },
            title: bi(`补全${dimName}关系「${fromName} → ${toName}」`, `Annotate ${dimName} Relation "${fromName} → ${toName}"`),
            subtitle: bi(`说明「${fromName}」依赖「${toName}」具体完成什么职责。`, `Explain what "${fromName}" relies on "${toName}" to do.`),
            prompt: [
              `Use Atlas's atlas_annotate${annotateRunHint()} to describe the ${localizeLayer(dim, "en")} (${dim.toUpperCase()}) relation "${edge.from}->${edge.to}" in ${annotateTargetLabel()} ${langTargetPhrase()}:`,
              `- Inspect the call sites between "${edge.from}" and "${edge.to}"${edge.line ? ` (line ${edge.line})` : ""}${edge.samples?.length ? ` (samples: ${edge.samples.join(", ")})` : ""}.`,
              `- Call atlas_annotate with targetType: "relation", target: "${edge.from}->${edge.to}" explaining concretely what "${fromName}" relies on "${toName}" to do.`,
            ].join("\n"),
          });
        },
      }));
      insBody.append(edgeActions);

      insBody.append(h(doc, "div", { class: "av-ins-section" },
        h(doc, "div", { class: "av-ins-sec-title", text: bi("协作语义（A 靠 B 干什么）", "Semantics (A relies on B to…)") }),
        edge.label && edge.labelStale ? renderSourceBadge(doc, "ai", true, currentLocale) : null,
        h(doc, "div", { class: "av-rel-label", text: edge.label || bi("（尚未补充 AI 语义标注，以下为实测底层调用）", "(Not yet annotated — measured static edges shown below)") }),
        h(doc, "div", {
          style: "font-size:12px;color:var(--text-muted);",
          text: edge.protocol
            ? bi("运行时跨语言协议/IPC 桥接（无直接静态 import）", "Runtime cross-language protocol/IPC bridge (no static import)")
            : dim === "1d"
              ? bi(`实测函数调用：第 ${edge.line || "?"} 行`, `Measured function call at line ${edge.line || "?"}`)
              : bi(`实测：${edge.calls || 0} 次调用 · ${edge.imports || 0} 次导入`, `Measured: ${edge.calls || 0} calls · ${edge.imports || 0} imports`),
        }),
      ));

      // Fractal Structural Decomposition of a Functional Relation!
      if (edge.subBreakdown?.length) {
        const bSec = h(doc, "div", { class: "av-ins-section" },
          h(doc, "div", { class: "av-ins-sec-title", text: bi(`向下拆解：由以下结构子模块承接 (${edge.subBreakdown.length})`, `Submodule Breakdown (${edge.subBreakdown.length})`) }),
        );
        for (const b of edge.subBreakdown.slice(0, 8)) {
          const fs = b.fromSub ? findSubmodule(b.fromSub) : null;
          const ts = b.toSub ? findSubmodule(b.toSub) : null;
          bSec.append(h(doc, "button", {
            type: "button",
            class: "av-rel-row",
            onClick: () => {
              if (ts) drillIntoSubmodule(ts.moduleId, ts.id);
              else if (fs) drillIntoSubmodule(fs.moduleId, fs.id);
              else drillIntoModule(edge.to);
            },
          },
            h(doc, "div", { class: "av-rel-top" },
              h(doc, "span", { text: `${fs?.name || fromName} → ${ts?.name || toName}` }),
              h(doc, "span", { style: "font-size:11px;color:var(--text-dim);", text: bi(`${b.calls}调用·${b.imports}导入`, `${b.calls}c·${b.imports}i`) }),
            ),
            b.samples?.length ? h(doc, "div", { class: "av-rel-samples", text: b.samples.join("  |  ") }) : null,
          ));
        }
        insBody.append(bSec);
      }

      if (edge.samples?.length) {
        const sSec = h(doc, "div", { class: "av-ins-section" }, h(doc, "div", { class: "av-ins-sec-title", text: bi("真实底层调用样本", "Measured Call Samples") }));
        for (const sample of edge.samples) sSec.append(h(doc, "div", { class: "av-rel-samples", text: sample }));
        insBody.append(sSec);
      }
      return;
    }

    if (sel.kind === "portal") {
      const { portal, side } = sel.data;
      headKicker.append(h(doc, "span", { class: "av-dim-tag", text: side === "in" ? bi("外部上游端口", "Upstream Portal") : bi("外部下游端口", "Downstream Portal") }), h(doc, "span", { text: portal.tag }));
      headTitle.textContent = portal.label;
      insBody.append(h(doc, "div", { class: "av-ins-actions" },
        h(doc, "button", {
          type: "button",
          class: "av-btn-primary",
          text: portal.submoduleId ? bi("进入该结构子模块 →", "Open Submodule (3D) →") : bi("进入该功能板块 →", "Open Module (4D) →"),
          onClick: () => { if (portal.submoduleId) drillIntoSubmodule(portal.moduleId, portal.submoduleId); else drillIntoModule(portal.moduleId); },
        }),
      ));
      const eSec = h(doc, "div", { class: "av-ins-section" },
        h(doc, "div", { class: "av-ins-sec-title", text: bi(`穿透边界的文件调用 (${portal.edges.length})`, `Boundary-Crossing File Calls (${portal.edges.length})`) }),
      );
      for (const fe of portal.edges.slice(0, 12)) {
        eSec.append(h(doc, "button", {
          type: "button",
          class: "av-rel-row",
          onClick: () => drillIntoFile(side === "in" ? fe.from : fe.to),
        },
          h(doc, "div", { class: "av-rel-top" },
            h(doc, "span", { text: `${basename(fe.from)} → ${basename(fe.to)}` }),
            h(doc, "span", { style: "font-size:11px;color:var(--text-dim);", text: bi(`${fe.calls}调用·${fe.imports}导入`, `${fe.calls}c·${fe.imports}i`) }),
          ),
          fe.samples?.length ? h(doc, "div", { class: "av-rel-samples", text: fe.samples.slice(0, 2).join("  |  ") }) : null,
        ));
      }
      insBody.append(eSec);
      return;
    }

    if (sel.kind === "file") {
      const f = sel.data;
      headKicker.append(h(doc, "span", { class: "av-dim-tag", text: bi("代码层文件", "Code File (2D)") }), h(doc, "span", { text: f.path }));
      headTitle.textContent = basename(f.path);
      const fileIcon = hostCaps.canDispatchAgent ? "⚡" : "✨";
      insBody.append(h(doc, "div", { class: "av-ins-actions" },
        h(doc, "button", { type: "button", class: "av-btn-primary", text: bi("进入函数层与逐级溯源 →", "Open Function Layer (1D) →"), onClick: () => drillIntoFile(f.path) }),
        h(doc, "button", {
          type: "button",
          class: "av-btn-violet",
          dataset: { atlasAnnotateOne: "file" },
          text: onAnnotate ? bi("补全此文件", "Annotate this file") : bi(`${fileIcon} 补全此文件（含函数层）`, `${fileIcon} Annotate File (+1D)`),
          onClick: async () => {
            // 共享预览的指令需要具体函数编号。普通会话直接把文件交给副核心。
            if (!onAnnotate && loadFileSymbols && !symbolsByPath.has(f.path)) {
              const signal = activeAbort?.signal;
              await ensureFileSymbols(f.path);
              if (destroyed || signal?.aborted || state.selected !== sel) return;
            }
            const fSyms = (symbolsByPath.get(f.path) || []).slice(0, 30);
            void triggerSingleAnnotate({
              target: { scope: "node", layer: "2d", targetId: f.path },
              title: bi(`补全文件「${basename(f.path)}」及内部函数`, `Annotate File "${basename(f.path)}" & Symbols`),
              subtitle: bi(`读取 ${f.path} 并一次补全该源码文件与内部关键函数/类注释。`, `Read ${f.path} and annotate this file along with its key functions/classes.`),
              prompt: [
                `Use Atlas's atlas_annotate${annotateRunHint()} to annotate Code Layer file "${f.path}" and its Function Layer symbols in ${annotateTargetLabel()} ${langTargetPhrase()}:`,
                `- Read "${f.path}" and batch-call atlas_annotate:`,
                `  1) targetType: "file", target: "${f.path}" (concise summary & optional detail)`,
                fSyms.length
                  ? `  2) targetType: "symbol" for its key functions/classes: ${fSyms.map(s => s.id).join(", ")}`
                  : `  2) targetType: "symbol" ("${f.path}#<symbol>") for each key exported/core function or class in this file.`,
              ].join("\n"),
            });
          },
        }),
      ));
      const fSum = describeFileSummary(f, currentLocale);
      if (fSum || f.detail) {
        insBody.append(h(doc, "div", { class: "av-ins-section" },
          h(doc, "div", { class: "av-ins-sec-title" },
            h(doc, "span", { text: bi("文件职责", "File Role") }),
            renderSourceBadge(doc, f.annotationSource, f.stale, currentLocale),
          ),
          fSum ? h(doc, "div", { text: fSum }) : null,
          currentLocale !== "en" && f.autoSummary && f.autoSummary !== f.summary && f.annotationSource !== "ai"
            ? h(doc, "div", { style: "color:var(--text-muted);font-size:12px;", text: f.autoSummary })
            : null,
          f.detail ? h(doc, "div", { style: "color:var(--text-muted);font-size:12px;", text: f.detail }) : null,
        ));
      }
      if (f.change !== "unchanged") {
        const codeSec = h(doc, "div", { class: "av-ins-section" });
        mountCodeViewer(codeSec, { path: f.path, symbolId: null, allowSymbolDiff: false });
        if (codeSec.childNodes.length) insBody.append(codeSec);
      }
      return;
    }

    if (sel.kind === "symbol") {
      const sym = sel.data;
      headKicker.append(
        h(doc, "span", { class: "av-dim-tag", text: `${localizeLayer("1d", currentLocale)} · ${symKindLabel(sym.kind, currentLocale)}`, title: sym.kind }),
        h(doc, "span", { text: `${sym.path}:${sym.startLine}-${sym.endLine}` }),
      );
      headTitle.textContent = sym.qualifiedName || sym.name;
      const symIcon = hostCaps.canDispatchAgent ? "⚡" : "✨";
      insBody.append(h(doc, "div", { class: "av-ins-actions" },
        h(doc, "button", {
          type: "button",
          class: "av-btn-violet",
          dataset: { atlasAnnotateOne: "symbol" },
          text: onAnnotate ? bi("补全此函数注释", "Annotate this symbol") : bi(`${symIcon} 补全此函数注释`, `${symIcon} Annotate Symbol`),
          onClick: () => {
            void triggerSingleAnnotate({
              target: { scope: "node", layer: "1d", targetId: sym.id },
              title: bi(`补全函数「${sym.qualifiedName || sym.name}」`, `Annotate Symbol "${sym.qualifiedName || sym.name}"`),
              subtitle: bi(`读取 ${sym.path}:${sym.startLine}-${sym.endLine} 并写入该函数的精准注释。`, `Read ${sym.path}:${sym.startLine}-${sym.endLine} and record its summary.`),
              prompt: [
                `Use Atlas's atlas_annotate${annotateRunHint()} to annotate Function Layer symbol "${sym.id}" (${sym.path}:${sym.startLine}-${sym.endLine}) in ${annotateTargetLabel()} ${langTargetPhrase()}:`,
                `- Read lines ${sym.startLine}-${sym.endLine} of "${sym.path}".`,
                `- Call atlas_annotate with targetType: "symbol", target: "${sym.id}" (clear beginner-friendly summary and optional detail).`,
              ].join("\n"),
            });
          },
        }),
      ));
      const symSlice = getFileSymbolsSlice(sym.path);
      const symDesc = describe1DSymbol(
        sym,
        (symSlice?.externalEdges || []).filter(e => e.target === sym.id).length,
        (symSlice?.externalEdges || []).filter(e => e.source === sym.id).length,
        (symSlice?.internalEdges || []).filter(e => e.source === sym.id).length,
        currentLocale,
      );
      if (sym.signature || symDesc || sym.detail) {
        insBody.append(h(doc, "div", { class: "av-ins-section" },
          h(doc, "div", { class: "av-ins-sec-title" },
            h(doc, "span", { text: bi("函数职责说明", "Symbol Summary") }),
            renderSourceBadge(doc, sym.annotationSource || (sym.doc ? "doc" : "facts"), sym.stale, currentLocale),
          ),
          sym.signature ? h(doc, "div", { class: "av-rel-samples", text: sym.signature }) : null,
          symDesc ? h(doc, "div", { text: symDesc }) : null,
          sym.detail ? h(doc, "div", { style: "color:var(--text-muted);font-size:12px;", text: sym.detail }) : null,
        ));
      }

      // Cross-Dimension Hierarchical Traceback Ladder (1D -> 4D <-> 4D -> 3D -> 2D -> 1D)!
      renderTracebackSection(insBody, sym);

      const codeSec = h(doc, "div", { class: "av-ins-section" });
      mountCodeViewer(codeSec, { path: sym.path, symbolId: sym.id, allowSymbolDiff: sym.change !== "unchanged" });
      if (codeSec.childNodes.length) insBody.append(codeSec);

      const symRisks = (data.architectureRisks || data.risks || []).filter(r => r.symbolId === sym.id);
      if (symRisks.length) {
        const rSec = h(doc, "div", { class: "av-ins-section" },
          h(doc, "div", { class: "av-ins-sec-title", text: bi(`边界与风险 (${symRisks.length})`, `Boundary & Risks (${symRisks.length})`) }),
        );
        for (const r of symRisks) rSec.append(renderRiskCard(r));
        insBody.append(rSec);
      }
    }
  }

  // ---------------- Top Header Sync & Full Render ----------------
  function syncStaticLocaleText() {
    modeFlowLabelEl.textContent = bi("改动流程", "Change Flow");
    modeArchBtn.textContent = bi("架构总览", "Architecture");
    searchInput.setAttribute("placeholder", bi("搜索板块 / 文件 / 符号  /", "Search modules / files / symbols  /"));
    refreshBtn.textContent = bi("刷新", "Refresh");
    localeBtn.textContent = currentLocale === "en" ? "中" : "EN";
    localeBtn.setAttribute("title", currentLocale === "en" ? "切换为中文" : "Switch to English");
    localeBtn.setAttribute("aria-label", currentLocale === "en" ? "切换为中文" : "Switch UI language to English");
    themeBtn.setAttribute(
      "title",
      currentTheme === "light" ? bi("切换为深色主题", "Switch to Dark theme") : bi("切换为浅色主题", "Switch to Light theme"),
    );
    themeBtn.setAttribute("aria-label", bi("切换浅色或深色主题", "Toggle Light or Dark theme"));
    if (!payload) {
      titleEl.textContent = bi("Atlas 图谱", "Modot Atlas");
      scopeText.textContent = bi("工作区", "Workspace");
    }
  }

  function renderHeader() {
    const repo = repositoryScope();
    const canBrowse = !!(onSelectScope && payload?.timeline?.repositoryTurns?.length);
    if (!canBrowse) state.repoOpen = false;
    repoBtn.textContent = bi("仓库时间轴", "Timeline");
    repoBtn.style.display = canBrowse ? "" : "none";
    repoPanel.setAttribute("aria-label", bi("仓库时间轴", "Repository timeline"));
    repoBack.style.display = repo || (localHistoryScope() && onSelectScope) ? "" : "none";
    repoBack.textContent = bi("← 原工作区", "← Workspace");
    scopeWrap.style.display = repo && !payload ? "none" : "";
    shell.classList.toggle("av-foreign-turn", repo);
    if (!payload) {
      titleEl.textContent = bi("Atlas 图谱", "Modot Atlas");
      flowCountEl.textContent = "";
      flowCountEl.style.display = "none";
      scopeDot.className = "av-dot av-dot-local";
      scopeText.textContent = bi("工作区", "Workspace");
      return;
    }
    titleEl.textContent = payload.projectName || bi("Atlas 图谱", "Modot Atlas");
    const impact = ov()?.impact || { scale: "local", changedFileCount: 0 };
    const changed = impact.changedFileCount || 0;
    const prodChanged = (ov()?.modules || []).some(
      m => m.layerId !== "layer:tests" && m.change !== "unchanged",
    );
    const peripheralOnly = changed > 0 && !prodChanged && !ov()?.turn;
    flowCountEl.textContent = String(changed);
    flowCountEl.style.display = changed > 0 ? "inline-flex" : "none";
    flowCountEl.classList.toggle("is-peripheral-only", peripheralOnly);
    modeFlowBtn.setAttribute(
      "title",
      peripheralOnly
        ? bi("仅测试 / 外围板块有改动（点击仍可查看改动流程）", "Only test / peripheral modules changed (click to inspect Change Flow)")
        : bi("查看本次改动流程与影响范围", "Inspect Change Flow and impact scope"),
    );

    modeFlowBtn.classList.toggle("is-active", state.mode === "flow");
    modeArchBtn.classList.toggle("is-active", state.mode === "arch");

    scopeDot.className = `av-dot av-dot-${impact.scale || "local"}`;
    const record = activeRecord();
    const stamp = recordStamp(record);
    scopeText.textContent = (stamp ? stamp.slice(5, 16) + " · " : "") + scopeDisplayTitle(payload, currentLocale);
    scopeText.setAttribute("title", timeLabel(record, stamp));
  }

  function renderProgressIntoStage() {
    clearStage();
    if (!progressState) {
      stage.append(h(doc, "div", { class: "av-empty", text: bi("请选择或打开项目图谱", "Select or open a project graph") }));
      return;
    }
    const pct = clamp(Number(progressState.percent) || 0, 0, 100);
    const stepBadge = progressState.step && progressState.totalSteps
      ? bi(`步骤 ${progressState.step}/${progressState.totalSteps}`, `Step ${progressState.step}/${progressState.totalSteps}`)
      : bi("加载中", "Loading");
    const elapsed = Number.isFinite(progressState.elapsedMs) && progressState.elapsedMs > 0
      ? `${(progressState.elapsedMs / 1000).toFixed(1)}s`
      : "";
    const fill = h(doc, "div", { class: "av-loader-fill" });
    fill.style.width = `${pct}%`;
    stage.append(
      h(doc, "div", { class: "av-loader-wrap", dataset: { atlasProgress: "1" } },
        h(doc, "div", { class: "av-loader-card" },
          h(doc, "div", { class: "av-loader-head" },
            h(doc, "div", { class: "av-loader-title" },
              h(doc, "span", { class: "av-dim-tag", text: stepBadge }),
              h(doc, "span", { text: localizeProgressLabel(progressState, currentLocale) }),
            ),
            h(doc, "span", { class: "av-loader-pct", text: `${pct}%` }),
          ),
          h(doc, "div", { class: "av-loader-bar" }, fill),
          h(doc, "div", { class: "av-loader-detail" },
            h(doc, "span", { text: localizeProgressDetail(progressState, currentLocale) }),
            elapsed ? h(doc, "span", { text: elapsed }) : null,
          ),
        ),
      ),
    );
  }

  function renderAll() {
    if (destroyed) return;
    renderHeader();
    renderPopovers();
    if (!payload) {
      renderProgressIntoStage();
      inspector.classList.remove("is-open");
      syncInspectorLayout();
      return;
    }
    if (state.mode === "flow") renderFlowView();
    else renderArchView();
  }

  // ---------------- Event Listeners ----------------
  searchInput.addEventListener("focus", () => {
    state.repoOpen = false;
    state.searchOpen = true;
    state.scopeOpen = false;
    renderPopovers();
  });
  searchInput.addEventListener("input", () => {
    state.searchQuery = searchInput.value;
    state.searchOpen = true;
    renderSearchPopover();
  });
  searchInput.addEventListener("keydown", ev => {
    if (ev.key === "Enter") {
      const first = searchList.querySelector("button[data-atlas-search-result]");
      if (first) first.click();
    } else if (ev.key === "Escape") {
      state.searchOpen = false;
      renderPopovers();
      searchInput.blur();
    }
  });

  const onDocClick = ev => {
    const path = ev.composedPath ? ev.composedPath() : [ev.target];
    let changed = false;
    if (riskSheet && !path.includes(riskSheet)) hideRisks();
    if (state.repoOpen && !path.includes(repoPanel)) { state.repoOpen = false; changed = true; }
    if (state.scopeOpen && !path.includes(scopeWrap)) { state.scopeOpen = false; changed = true; }
    if (state.searchOpen && !path.includes(searchWrap)) { state.searchOpen = false; changed = true; }
    if (state.aiMenuOpen && activeAiMenuEl && !path.includes(activeAiMenuEl)) {
      state.aiMenuOpen = false;
      activeAiMenuEl.classList.remove("is-open");
    }
    if (changed) renderPopovers();
  };
  const onKeyDown = ev => {
    if (ev.key === "Escape" && state.repoOpen) {
      ev.preventDefault();
      state.repoOpen = false;
      renderPopovers();
      repoBtn.focus?.();
      return;
    }
    if (ev.key === "Escape" && riskSheet) { hideRisks(); return; }
    if (ev.key === "Escape" && modalBackdrop.classList.contains("is-open")) {
      ev.preventDefault();
      closeAnnotateModal();
      return;
    }
    if (ev.key === "Escape" && (state.searchOpen || state.scopeOpen || state.aiMenuOpen)) {
      ev.preventDefault();
      state.searchOpen = false;
      state.scopeOpen = false;
      state.aiMenuOpen = false;
      if (activeAiMenuEl) activeAiMenuEl.classList.remove("is-open");
      renderPopovers();
      return;
    }
    if (ev.key === "Escape" && state.selected && inspector.classList.contains("is-open")) {
      ev.preventDefault();
      state.selected = null;
      if (activeBoardResetHighlight) activeBoardResetHighlight();
      renderInspector();
      return;
    }
    const keyTarget = ev.composedPath ? ev.composedPath()[0] : ev.target;
    const keyTag = keyTarget?.tagName;
    const inEditable = keyTag === "INPUT" || keyTag === "TEXTAREA" || keyTag === "SELECT";
    if (ev.key === "/" && !ev.ctrlKey && !ev.metaKey && !ev.altKey) {
      if (!inEditable && payload) {
        ev.preventDefault();
        searchInput.focus();
        state.searchOpen = true;
        renderPopovers();
        return;
      }
    }
    if (ev.key === "Backspace" && !inEditable && !ev.ctrlKey && !ev.metaKey && !ev.altKey && state.mode === "arch" && state.historyIdx > 0) {
      ev.preventDefault();
      goBack();
      return;
    }
    if (ev.altKey && ev.key === "ArrowLeft") { ev.preventDefault(); goBack(); }
    else if (ev.altKey && ev.key === "ArrowRight") { ev.preventDefault(); goForward(); }
  };

  doc.addEventListener("click", onDocClick);
  doc.addEventListener("keydown", onKeyDown);

  // ---------------- Formal Host Controller API ----------------
  function setGraph(nextPayload, notice = "", requestedScope = "") {
    if (destroyed) return;
    abortLoads();
    symbolsData = null;
    symbolsPromise = null;
    symbolsByPath = new Map();
    symbolsById = new Map();
    sourceCache.clear();
    diffCache.clear();
    symDiffCache.clear();
    fileSymbolsCache.clear();
    fileSymbolsPending.clear();
    serverSearchCache.clear();
    if (searchTimer) { clearTimeout(searchTimer); searchTimer = 0; }
    const checkout = graph => graph?.worktreePath || graph?.scope?.projectRoot;
    const isFreshOpen = !payload || payload.runId !== nextPayload?.runId || checkout(payload) !== checkout(nextPayload);
    const scopeId = graph => graph?.activeScope || graph?.timeline?.activeScope || graph?.overview?.turn?.scopeId;
    const scopeChanged = scopeId(payload) !== scopeId(nextPayload);
    // An early Change Flow click was made on the shared first paint, before
    // this checkout's own runs were available. Resolve it once, on that checkout only.
    const pendingChanges = !isFreshOpen && !scopeChanged && payload?.timelinePending && !nextPayload?.timelinePending
      && state.mode === "flow" && !mapView.reading && ov()?.changeMap?.available === false;
    const leavingHistory = scopeChanged && (repositoryScope() ||
      (scopeId(nextPayload) === "working" && localHistoryScope()));
    if (!nextPayload || isFreshOpen || scopeChanged) {
      state.repoOpen = false;
      mapView = newMapView();
      cameras.clear();
      activeBoardKey = "";
      lastInspectorPan = null;
      state.expandedClasses.clear();
      state.expanded1DLimits.clear();
      state.expandedTrays.clear();
    }
    payload = nextPayload;
    // A failed read clears the graph, but the host can still be viewing a repository turn.
    activeScope = payload?.activeScope || payload?.timeline?.activeScope || requestedScope;
    setUpdateNotice(null);
    if (notice) setStatus(notice);

    if (!payload) {
      state.selected = null;
      state.searchOpen = false;
      state.scopeOpen = false;
      state.searchQuery = "";
      searchInput.value = "";
      clearNode(inspector);
      clearNode(searchList);
      clearNode(scopePopover);
      renderAll();
      return;
    }
    if (payload.symbols) indexSymbols(payload.symbols);

    const prodChanged = (payload.overview?.modules || []).some(
      m => m.layerId !== "layer:tests" && m.change !== "unchanged",
    );
    const hasTurn = Boolean(payload.overview?.turn);
    const hasChanges = hasTurn
      || prodChanged
      || (payload.activeScope !== "working" && (
        (payload.overview?.impact?.changedFileCount || 0) > 0
        || (payload.overview?.changeFlows?.length || 0) > 0
      ));

    const recorded = hasTurn || localHistoryScope();
    if (isFreshOpen || leavingHistory || (scopeChanged && recorded && payload.overview?.changeMap)) {
      state.mode = hasChanges || recorded ? "flow" : "arch";
      state.level = payload.overview?.mode === "2d" ? "2d" : "4d";
      state.moduleId = payload.overview?.mode === "2d" ? (payload.overview?.modules?.[0]?.id || null) : null;
      state.submoduleId = null;
      state.filePath = null;
      state.history = [{ level: state.level, moduleId: state.moduleId, submoduleId: null, filePath: null }];
      state.historyIdx = 0;
      state.flowModuleFilter = "";
      state.selectedFlowIdx = 0;
      state.selectedStepIdx = 0;
      state.selected = null;
      state.tbExpanded.clear();
    } else if (scopeChanged) {
      state.flowModuleFilter = "";
      state.selectedFlowIdx = 0;
      state.selectedStepIdx = 0;
      state.selected = null;
      state.tbExpanded.clear();
    } else if (state.selected) {
      if (state.selected.kind === "delta" && !payload.overview?.changeMap?.available) state.selected = null;
      const selected = state.selected || {};
      if (selected.kind === "step") {
        // Static flow IDs reflect display order. Match the target in the new graph instead.
        const previous = selected.data.step;
        const matches = [];
        const flows = visibleFlows(payload.overview);
        flows.forEach((flow, flowIdx) => {
          flow.steps.forEach((step, stepIdx) => {
            if (step.path === previous.path && step.symbolId === previous.symbolId) {
              matches.push({ flow, flowIdx, stepIdx });
            }
          });
        });
        const match = matches.length === 1 ? matches[0] : null;
        // With no unique match, only a single visible step has an unambiguous default.
        const soleStep = flows.length === 1 && flows[0].steps.length === 1;
        state.selectedFlowIdx = match?.flowIdx ?? (soleStep ? 0 : null);
        state.selectedStepIdx = match?.stepIdx ?? 0;
        state.selected = match ? flowSelection(match.flow, match.stepIdx) : null;
      } else if (selected.kind === "module") {
        const module = findModule(selected.id);
        state.selected = module ? { ...selected, data: module } : null;
      } else if (selected.kind === "submodule") {
        const submodule = findSubmodule(selected.id);
        state.selected = submodule ? { ...selected, data: submodule } : null;
      } else if (selected.kind === "file") {
        const file = findFile(selected.id);
        state.selected = file ? { ...selected, data: file } : null;
      } else if (selected.kind === "edge") {
        const { edge, dim } = selected.data;
        const relation = dim === "4d" ? find4DRelation(edge.from, edge.to)
          : dim === "3d" ? find3DRelation(edge.from, edge.to)
          : dim === "2d" ? findFileEdge(edge.from, edge.to) : null;
        if (relation) selected.data = { ...selected.data, edge: relation };
      }
    }

    renderAll();
    if (pendingChanges) openChanges();
  }

  function setSubBar(node) {
    clearNode(subBarSlot);
    if (node) subBarSlot.append(node);
    syncSubBarVisibility();
  }

  function setStatus(text, isError = false) {
    statusEl.textContent = text || "";
    statusEl.className = "av-status-msg" + (isError === true || isError === "error" ? " is-error" : isError === "warn" ? " is-warn" : "");
    syncSubBarVisibility();
  }

  function setProgress(nextProgress) {
    if (destroyed) return;
    progressState = nextProgress && typeof nextProgress === "object" ? nextProgress : null;
    if (progressState) {
      const pct = clamp(Number(progressState.percent) || 0, 0, 100);
      topProgressBar.classList.add("is-active");
      topProgressFill.style.width = `${pct}%`;
      if (payload) {
        const stepTag = progressState.step && progressState.totalSteps
          ? `[${progressState.step}/${progressState.totalSteps}] `
          : "";
        const detText = localizeProgressDetail(progressState, currentLocale);
        const det = progressState.detail && detText ? ` · ${detText}` : "";
        setStatus(`${stepTag}${localizeProgressLabel(progressState, currentLocale)} (${pct}%)${det}`);
      } else {
        renderProgressIntoStage();
      }
    } else {
      topProgressBar.classList.remove("is-active");
      topProgressFill.style.width = "0%";
      if (!payload) renderProgressIntoStage();
    }
  }

  function setUpdateNotice(notice) {
    if (destroyed) return;
    clearNode(updateBanner);
    if (!notice || !notice.message) {
      updateBanner.classList.remove("is-visible");
      return;
    }
    updateBanner.append(
      h(doc, "span", { class: "av-update-banner-left" },
        h(doc, "span", { class: "av-dot av-dot-added" }),
        h(doc, "span", { text: `✨ ${notice.message}` }),
      ),
      h(doc, "div", { class: "av-update-banner-actions" },
        notice.onAction
          ? h(doc, "button", {
            type: "button",
            class: "av-btn-primary",
            dataset: { atlasUpdateRefresh: "1" },
            text: notice.actionLabel || bi("立即刷新", "Refresh"),
            onClick: () => {
              setUpdateNotice(null);
              notice.onAction();
            },
          })
          : null,
        h(doc, "button", {
          type: "button",
          class: "av-ins-close",
          text: "×",
          title: bi("暂不提醒", "Dismiss"),
          onClick: () => setUpdateNotice(null),
        }),
      ),
    );
    updateBanner.classList.add("is-visible");
  }

  function setTheme(theme, { fromHost = false } = {}) {
    if (destroyed) return;
    if (fromHost && userPinnedTheme) return;
    const next = theme === "light" ? "light" : "dark";
    currentTheme = next;
    shell.dataset.theme = next;
    if (!root.host && doc.documentElement?.dataset) doc.documentElement.dataset.atlasTheme = next;
    themeBtn.textContent = next === "light" ? "☾" : "☀";
    themeBtn.setAttribute(
      "title",
      next === "light" ? bi("切换为深色主题", "Switch to Dark theme") : bi("切换为浅色主题", "Switch to Light theme"),
    );
  }

  function setLocale(nextLocale, { fromHost = false } = {}) {
    if (destroyed) return;
    if (fromHost && userPinnedLocale) return;
    const next = normalizeAtlasLocale(nextLocale);
    const changed = next !== currentLocale;
    currentLocale = next;
    shell.dataset.locale = next;
    if (!root.host && doc.documentElement?.dataset) doc.documentElement.dataset.atlasLocale = next;
    syncStaticLocaleText();
    if (changed) {
      closeAnnotateModal();
      renderAll();
      if (typeof onLocaleChange === "function") onLocaleChange(next);
    }
  }

  function getLocale() {
    return currentLocale;
  }

  function setBusy(busy) {
    refreshBtn.disabled = Boolean(busy);
    scopeBtn.disabled = repoBtn.disabled = repoBack.disabled = Boolean(busy);
  }

  function setHostCapabilities(caps) {
    hostCaps.canDispatchAgent = Boolean(caps?.canDispatchAgent);
    hostCaps.canDispatchBackground = caps?.canDispatchBackground !== undefined
      ? Boolean(caps.canDispatchBackground)
      : hostCaps.canDispatchAgent;
    if (payload && state.mode === "arch") renderArchView();
  }

  function setDisplayModeAction(labelOrSpec, disabled = false) {
    if (!labelOrSpec) {
      displayModeBtn.style.display = "none";
      return;
    }
    if (typeof labelOrSpec === "string") {
      displayModeBtn.textContent = labelOrSpec;
      displayModeBtn.disabled = Boolean(disabled);
    } else {
      displayModeBtn.textContent = labelOrSpec.label;
      displayModeBtn.disabled = false;
      displayModeBtn.onclick = labelOrSpec.onClick;
    }
    displayModeBtn.style.display = "inline-flex";
  }

  function focusFile(path) {
    if (!payload || !path) return;
    drillIntoFile(path);
  }

  function destroy() {
    destroyed = true;
    abortLoads();
    if (dragResizeCleanup) { dragResizeCleanup(); dragResizeCleanup = null; }
    if (bodyResizeObserver) { bodyResizeObserver.disconnect(); bodyResizeObserver = null; }
    if (activeBoardCleanup) { activeBoardCleanup(); activeBoardCleanup = null; }
    if (searchTimer) { clearTimeout(searchTimer); searchTimer = 0; }
    doc.removeEventListener("click", onDocClick);
    doc.removeEventListener("keydown", onKeyDown);
    clearNode(root);
  }

  return {
    setGraph, setSubBar, setStatus, setProgress, setUpdateNotice, setTheme, setLocale, getLocale,
    setBusy, setHostCapabilities, setDisplayModeAction, focusFile, destroy,
  };
}
