/**
 * Batch 22 M5-5 Part B: AgentHome.tsx modular decomposition regression & structure test (<= 400L).
 *
 * Verifies:
 * 1. Line ratchet: AgentHome.tsx <= 1,500L (<= 1,450L target) & every src/home/* <= 1,000L.
 * 2. CSS token hygiene: zero hardcoded hex colors in AgentHome.tsx and all src/home/* files.
 * 3. Pure helpers execution (home/agentHomeHelpers.ts): rewind storage/feedback/attachments,
 *    sidebar interjection filter, send guards, scheduled-waiting state, receipt notes, slash builtins.
 * 4. React 19 SSR render verification of extracted home/* UI components (header export slot,
 *    sidebar filtering, composer rewind-retry + voice slots, dialogs project-delete checkbox).
 * 5. Top-level AgentHome.tsx wiring invariants + full `tsc --noEmit --pretty false` clean pass.
 */
"use strict";

const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const { createRequire } = require("node:module");
const path = require("node:path");

const ROOT = path.resolve(__dirname, "..");
const RENDERER_DIR = path.join(ROOT, "desktop", "renderer-v2");
const RENDERER_SRC = path.join(RENDERER_DIR, "src");
const HOME_DIR = path.join(RENDERER_SRC, "home");
const rendererRequire = createRequire(path.join(RENDERER_DIR, "package.json"));
const ts = rendererRequire("typescript");
const React = rendererRequire("react");
const { renderToStaticMarkup } = rendererRequire("react-dom/server");
const HEX_RE = /#[0-9a-fA-F]{3,8}\b/;

function countLines(filePath) {
  const text = fs.readFileSync(filePath, "utf8");
  return text ? text.replace(/\r?\n$/, "").split(/\r?\n/).length : 0;
}

function loadTsModule(filePath, overrides = {}) {
  const resolved = path.resolve(filePath);
  const { outputText } = ts.transpileModule(fs.readFileSync(resolved, "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
    fileName: resolved,
  });
  const mod = { exports: {} };
  const localRequire = spec => {
    if (spec in overrides) return overrides[spec];
    if (spec.endsWith(".css")) return {};
    if (spec.startsWith(".")) {
      const base = path.resolve(path.dirname(resolved), spec);
      for (const cand of [base + ".tsx", base + ".ts", base + ".js", base]) {
        if (fs.existsSync(cand) && fs.statSync(cand).isFile()) return loadTsModule(cand, overrides);
      }
    }
    return rendererRequire(spec);
  };
  new Function("require", "module", "exports", outputText)(localRequire, mod, mod.exports);
  return mod.exports;
}

function testLineLimitsAndHygiene() {
  const agentHomePath = path.join(RENDERER_SRC, "AgentHome.tsx");
  const agentHomeLines = countLines(agentHomePath);
  assert.ok(agentHomeLines <= 1500, `AgentHome.tsx must be <= 1,500L (got ${agentHomeLines})`);
  assert.ok(agentHomeLines <= 1450, `AgentHome.tsx must meet <= 1,450L target (got ${agentHomeLines})`);
  assert.ok(fs.existsSync(HOME_DIR) && fs.statSync(HOME_DIR).isDirectory(), "src/home/ must exist");

  const homeFiles = fs.readdirSync(HOME_DIR).filter(f => /\.(ts|tsx)$/.test(f)).sort();
  assert.ok(homeFiles.length >= 6, `Expected >= 6 files in src/home/, found ${homeFiles.length}`);
  for (const file of homeFiles) {
    const full = path.join(HOME_DIR, file);
    const lines = countLines(full);
    assert.ok(lines > 0 && lines <= 1000, `src/home/${file} must be 1..1000L (got ${lines})`);
    assert.equal(HEX_RE.test(fs.readFileSync(full, "utf8")), false, `src/home/${file} has hardcoded hex`);
  }
  const agentHomeSrc = fs.readFileSync(agentHomePath, "utf8");
  assert.equal(HEX_RE.test(agentHomeSrc), false, "AgentHome.tsx must have zero hardcoded hex");
  console.log(`  PASS  Line ratchet: AgentHome.tsx=${agentHomeLines}L, ${homeFiles.length} home/* modules (all <= 1,000L, 0 hex)`);
  return { agentHomeSrc };
}

function testExtractedHelpers() {
  const mockStore = {};
  const helpers = loadTsModule(path.join(HOME_DIR, "agentHomeHelpers.ts"), {
    "../client": { loadJSON: (k, f) => (k in mockStore ? mockStore[k] : f) },
    "../ComposerInputs": { attachmentNeedsReselection: item => Boolean(item.needsReselection) },
    "../useConversationAttachments": { MAX_MESSAGE_ATTACHMENTS: 20 },
  });
  const t = (msg, vars) => (vars ? String(msg).replace(/\{(\w+)\}/g, (_, k) => String(vars[k] ?? "")) : String(msg));

  // Rewind persistence & sanitization
  mockStore[helpers.UNDOABLE_REWINDS_STORAGE_KEY] = {
    "conv-1": { rewindId: "rw-abc123", title: "已撤回", description: "partial", restoredText: "hi", restoredAttachmentIds: ["att-1", "", 42, "att-2"] },
    "conv-bad": { rewindId: "", title: "bad" },
    "conv-arr": ["invalid"],
  };
  const loaded = helpers.loadUndoableRewinds();
  assert.deepEqual(Object.keys(loaded), ["conv-1"]);
  assert.equal(loaded["conv-1"].rewindId, "rw-abc123");
  assert.deepEqual(loaded["conv-1"].restoredAttachmentIds, ["att-1", "att-2"]);
  assert.deepEqual(helpers.extractRestoredAttachmentIds([" a1 ", { id: "a2" }, { id: "a1" }, null, { id: "" }]), ["a1", "a2"]);

  // Rewind feedback formatting (queued + partial rollback warnings)
  assert.equal(helpers.formatRewindFeedback({ ok: true, cancelledQueued: true }, t).tone, "success");
  const partialFb = helpers.formatRewindFeedback({
    ok: true, stoppedRunning: true, cliSessionReset: true,
    fileRollback: { status: "partial", restored: ["a.ts"], removed: [], skipped: ["b.ts"], warnings: ["locked b.ts"] },
  }, t);
  assert.equal(partialFb.tone, "warning");
  assert.match(partialFb.description, /locked b\.ts/);

  // Receipt note never leaks raw API path
  const receiptMsg = helpers.formatReceiptNote({ id: "r1", conversationId: "c1", state: "failed" }, [{ id: "c1", title: "Demo" }], false);
  assert.match(receiptMsg, /Demo/);
  assert.doesNotMatch(receiptMsg, /\/api\//);

  // Sidebar interjection display filter & attachment filter
  const displayed = helpers.filterDisplaySidebarThreads(
    [{ id: "c1", title: "One", runtime: { active: false, state: "paused" } }, { id: "c2", title: "Two", runtime: { active: false } }],
    true, "c1",
  );
  assert.equal(displayed[0].runtime.active, true);
  assert.equal(displayed[0].runtime.state, "running");
  assert.equal(displayed[1].runtime.active, false);

  const atts = helpers.filterExistingAttachments([
    { id: "a1", permission: "read", status: "ready", uploadedAt: 10 },
    { id: "a2", permission: "read", status: "ready", uploadedAt: 30 },
    { id: "a3", permission: "read", status: "ready", needsReselection: true, uploadedAt: 50 },
    { id: "a4", permission: "denied", status: "ready", uploadedAt: 60 },
  ], false, ["a1"]);
  assert.deepEqual(atts.map(a => a.id), ["a2"]);

  // Scheduled waiting state & stale suppression
  const waiting = helpers.computeScheduledWaitingState({
    selected: "c1", currentRunId: "r1", pendingApproval: false, hasQuestion: false,
    thread: { id: "c1", scheduledPlanId: "p1", runtime: { active: false, state: "needs_human" }, scheduledWaiting: { planId: "p1", runId: "sr1", reason: null } },
  });
  assert.equal(waiting.isScheduledWaiting, true);
  assert.equal(waiting.suppressStaleScheduledWaiting, false);
  const suppressed = helpers.computeScheduledWaitingState({
    selected: "c1", currentRunId: "r1", dismissedEntry: { convRunId: "r1", schedRunId: "" }, pendingApproval: false, hasQuestion: false,
    thread: { id: "c1", scheduledPlanId: "p1", runtime: { active: false, state: "needs_human" }, scheduledWaiting: null },
  });
  assert.equal(suppressed.isScheduledWaiting, false);
  assert.equal(suppressed.suppressStaleScheduledWaiting, true);

  // Send guards & persistent feedback
  const baseSend = {
    text: "hello", hasDraftAttachments: false, tooManyDraftAttachments: false, thread: {}, selected: "c1",
    rewinding: false, undoingRewind: false, busy: false, submitting: false, interjectionHandoff: false,
    nativeEndActive: false, attachmentBusy: false, scopeBusy: false, modelUnavailable: "", hasScopeData: true,
    scopeError: false, worktreePending: false, hasExecutionData: true, executionError: false,
    awaitingQuestionNeedsConfig: false, emptyDraftFeedback: "empty", t,
  };
  assert.equal(helpers.computeSendReason(baseSend), "");
  assert.match(helpers.computeSendReason({ ...baseSend, thread: { archived: true } }), /归档/);
  assert.match(helpers.computePersistentSendFeedback({ ...baseSend, scopeError: true }), /会话状态读取失败/);

  // Slash builtins include /rewind only when eligible + /onboarding
  const noop = () => {};
  const slashBase = {
    t, newChatBlockedReason: "", canStopActiveRun: true, isSubtask: false, activeRewindBusy: false,
    canRewindThread: true, canAttachFiles: true, onStartNewChat: noop, onStopActiveRun: noop,
    onRewindLastTurn: noop, onClearDraft: noop, onPickFiles: noop, onOpenExtensions: noop,
    onOpenEngines: noop, onOpenSchedules: noop, onOpenSettings: noop, onOpenOnboarding: noop,
  };
  assert.ok(helpers.buildActiveSlashBuiltins(slashBase).some(i => i.name === "rewind"));
  assert.ok(helpers.buildActiveSlashBuiltins(slashBase).some(i => i.name === "onboarding"));
  const noRewind = helpers.buildActiveSlashBuiltins({ ...slashBase, canRewindThread: false, newChatBlockedReason: "busy" });
  assert.equal(noRewind.some(i => i.name === "rewind"), false);
  assert.equal(noRewind.find(i => i.name === "new").disabled, true);
  console.log("  PASS  Extracted home/agentHomeHelpers.ts pure logic & invariants");
}

function testExtractedUiComponents() {
  const uiLangStub = {
    useUiLanguage: () => ({
      locale: "zh-CN",
      t: (msg, vars) => (vars ? String(msg).replace(/\{(\w+)\}/g, (_, k) => String(vars[k] ?? "")) : String(msg)),
    }),
  };
  const iconStub = { UiIcon: ({ name }) => React.createElement("span", { "data-icon": name }) };
  const nullComp = () => null;
  const noop = () => {};
  const asyncNoop = async () => {};

  // 1. Header toolbar mounts exportMenu slot + SideToolbar
  const headerMod = loadTsModule(path.join(HOME_DIR, "AgentHomeHeader.tsx"), {
    "../UiLanguage": uiLangStub, "../UiIcon": iconStub,
    "../ComposerPermissions": { permissionOptions: [["ask", "按次询问"]] },
    "../ConversationSideTabs": { SideToolbar: ({ projectName }) => React.createElement("div", { "data-side-toolbar": projectName }) },
    "../ProjectActivity": { ProjectActivity: nullComp }, "../ProjectWork": { ProjectWork: nullComp },
    "../ScheduledTasks": { nextRunLabel: () => "明天" }, "../StageProgress": { StageProgress: nullComp },
    "../TurnProgressNav": { TurnProgressNav: nullComp },
  });
  const toolbarHtml = renderToStaticMarkup(React.createElement(headerMod.AgentHomeToolbar, {
    selected: "c1", modelsHasError: false, side: { tabs: [], collapsed: true }, newTabButton: { current: null }, webCount: 0,
    exportMenu: React.createElement("div", { "data-export-slot": "mounted" }),
    data: {
      thread: { id: "c1", title: "Demo", runtime: { active: false } },
      codeResources: [{ id: "r1", name: "repo-demo", path: "/repo", kind: "code", permission: "read" }],
      availableScope: { revision: "1" }, changeSummary: { data: undefined, error: null }, runIdForOverview: "",
      agents: { data: undefined, error: null }, related: [], seen: {}, resources: [{ id: "r1" }], search: [], canSwitchWorkspace: true,
    },
    onOpenSettings: noop, onOpenSideTab: noop, onToggleSide: noop, onOpenAgent: noop, onAddSource: noop, onOpenCodeReview: noop,
  }));
  assert.match(toolbarHtml, /data-export-slot="mounted"/);
  assert.match(toolbarHtml, /data-side-toolbar="repo-demo"/);

  // 2. Sidebar filters interjection handoff threads cleanly
  let forwardedThreads = [];
  const sidebarMod = loadTsModule(path.join(HOME_DIR, "AgentHomeSidebar.tsx"), {
    "../ConversationSidebar": {
      ConversationSidebar: p => { forwardedThreads = p.threads; return React.createElement("aside", { "data-sidebar": p.threads.length }); },
    },
    "./agentHomeHelpers": loadTsModule(path.join(HOME_DIR, "agentHomeHelpers.ts"), {
      "../client": { loadJSON: (_k, f) => f }, "../ComposerInputs": { attachmentNeedsReselection: () => false },
      "../useConversationAttachments": { MAX_MESSAGE_ATTACHMENTS: 20 },
    }),
  });
  const sidebarHtml = renderToStaticMarkup(React.createElement(sidebarMod.AgentHomeSidebar, {
    threads: [{ id: "c1", title: "Alpha", runtime: { active: false, state: "paused" } }],
    interjectionHandoff: true, selected: "c1", chatActive: true, sidebarDrawerOpen: false, scopeBusy: false,
    newChatBlockedReason: "", seen: {}, onRemoveProject: noop, onRestoreProject: asyncNoop, onDeleteProject: noop,
    onStartNewChat: noop, onStartNewChatWithEngine: noop, onOpenEngineSettings: noop, onSelect: noop,
    onHideSidebar: noop, onManageProjects: noop, onChanged: asyncNoop,
  }));
  assert.match(sidebarHtml, /data-sidebar="1"/);
  assert.equal(forwardedThreads[0].runtime.active, true);

  // 3. Composer mounts rewindUndoBar + voiceControl slots cleanly
  const composerMod = loadTsModule(path.join(HOME_DIR, "AgentHomeComposer.tsx"), {
    "../UiLanguage": uiLangStub, "../UiIcon": iconStub,
    "../BackgroundTasksDock": { BackgroundTasksDock: nullComp }, "../ComposerAddMenu": { ComposerAddMenu: nullComp },
    "../ComposerInputs": { attachmentNeedsReselection: () => false, LocalFileChips: nullComp, MessageAttachments: nullComp },
    "../ComposerModel": { ComposerModel: nullComp, modelInputCeiling: () => 0 },
    "../ComposerRunStatus": { ComposerFeedback: ({ children }) => React.createElement("div", { "data-feedback": true }, children) },
    "../ComposerSlashMenu": { ComposerSlashMenu: nullComp }, "../LegacyRunStatus": { LegacyContextButton: nullComp },
    "../PermissionReview": { ComposerApproval: nullComp }, "../RunChanges": { RunningChanges: nullComp },
    "../useConversationAttachments": { MAX_MESSAGE_ATTACHMENTS: 20 },
  });
  const composerHtml = renderToStaticMarkup(React.createElement(composerMod.AgentHomeComposer, {
    selected: "c1", draft: "hi", active: true, busy: false, projectBusy: false, locallyDismissedWaiting: false,
    suppressStaleScheduledWaiting: false, showScrollBottom: false, scrollHasNew: false,
    rewindUndoBar: React.createElement("div", { className: "composer-rewind-undo-bar" }, "retry"),
    recoverDrafts: null, existingAttachments: [], draftAttachmentCount: 0, localFiles: [], referenceFolders: [],
    hasActiveProject: false, filePick: { current: null }, composerInput: { current: null }, composing: { current: false },
    permissionControl: null, runningSendMode: "steer", interjectionHandoff: false, composerPrimaryMode: "send",
    rewindingOrUndoing: false, resumingRun: false, resumableRun: false, sendFeedback: "", persistentSendFeedback: "",
    error: "", isScheduledWaiting: false, dismissingWaiting: false, worktreePending: false,
    voiceControl: React.createElement("button", { "data-voice-slot": "mounted" }),
    activeSlash: { open: false, pending: false, loading: false, listboxId: "lb", menuRef: { current: null }, items: [], activeIndex: 0, setActiveIndex: noop, selectItem: noop, setCaret: noop, isBuiltinSubmission: false },
    modelControl: { models: { data: undefined } },
    data: {
      thread: { id: "c1", runtime: { active: false } }, draftOwner: { id: "c1" }, availableScope: { revision: "1" },
      currentScope: { isPending: false }, codeResources: [], historyState: { history: { data: { events: [] }, error: null } },
      conversations: { error: null }, agents: { data: undefined, error: null }, approvals: { isError: false, refetch: asyncNoop },
      delegationReply: false, execution: { data: { next: {} }, error: null }, chosen: {},
    },
    attachmentsState: {
      attachments: { data: { attachments: [] } }, scopeBusy: false, selectedAttachmentIds: [], pendingUploads: [],
      localPreviews: {}, importFiles: () => [], cancelPendingUpload: noop, addAttachmentSelection: () => true,
    },
    onOpenCodeReview: noop, onOpenAgent: noop, onInspectEvidence: noop, onSend: noop, onRemoveAttachment: noop,
    onRemoveNewChatFile: noop, onPaste: noop, onKeyDown: noop, onChangeDraft: noop, onAttachReferenceFolder: noop,
    onRemoveReferenceFolder: noop, onPickFiles: noop, onAppendDraft: noop, onOpenSettings: noop, onOpenCliSettings: noop,
    onEngineBindingChange: asyncNoop, onSaveContextLimit: asyncNoop, onSaveCompactPercent: asyncNoop,
    onSaveExecutionPatch: asyncNoop, onOpenContextDetails: noop, onRunningSendModeChange: noop,
    onStopActiveRun: noop, onResumeInterruptedRun: noop, onDismissScheduledWaiting: noop,
    onOpenHandoffTab: noop, onRetryNewWorktree: noop, onRememberWorktree: noop,
  }));
  assert.match(composerHtml, /composer-rewind-undo-bar/);
  assert.match(composerHtml, /data-voice-slot="mounted"/);

  // 4. Dialogs preserve project deletion checkbox (B06)
  const dialogsMod = loadTsModule(path.join(HOME_DIR, "AgentHomeDialogs.tsx"), {
    "react-dom": { createPortal: node => node }, "../client": { api: asyncNoop },
    "../ContextInspection": { ContextInspection: nullComp }, "../ConversationWorkflowSettings": { ConversationWorkflowSettings: nullComp },
    "../Dialog": { Dialog: ({ children, className }) => React.createElement("div", { className }, children) },
    "../DiscussionContext": { DiscussionDraftDialog: nullComp }, "../EvidenceInspector": { EvidenceInspector: nullComp },
    "../NewFolderProject": { NewFolderProject: nullComp }, "../RetainedDialog": { RetainedDialog: nullComp },
    "../UiLanguage": uiLangStub, "./agentHomeHelpers": { CONVERSATIONS_BASE: "/api/v2/conversations" },
  });
  const dialogsHtml = renderToStaticMarkup(React.createElement(dialogsMod.AgentHomeDialogs, {
    selected: "", selectionRef: { current: "" }, projectDeletionChats: 3, deleteProjectChats: true,
    workflowPane: "records", workflowVisible: false, workflowSettings: {}, modelsUnavailable: false, contextOpen: false,
    data: { thread: undefined, currentScope: { data: undefined }, execution: { error: null }, conversations: { refetch: asyncNoop } },
    projectsState: {
      newFolderProject: async () => false, adoptFolderProject: asyncNoop, closeProjectCreation: noop,
      setProjectRemoval: noop, removingProject: false, projectRemovalError: "", confirmProjectRemoval: asyncNoop,
      projectDeletion: { id: "p1", name: "SampleProject", resources: {} }, setProjectDeletion: noop,
      deletingProject: false, projectDeletionError: "", confirmProjectDeletion: async () => true,
    },
    reviewState: { inspectEvidence: noop, selectEvidence: noop, closeEvidence: noop, reviewFromEvidence: noop },
    onDeleteProjectChatsChange: noop, onWorkflowPaneChange: noop, onWorkflowError: noop, onAppendDraft: noop,
    onSelectConversation: noop, onShowConversation: noop, onDraftDelegation: asyncNoop, onDelegateRestoration: asyncNoop,
    onOpenWorkflowArtifact: noop, onOpenAgentsTab: noop, onOpenSettings: noop, onWorkbench: noop,
    onCloseContext: noop, onCloseDiscussion: noop, onSetDraftForChild: noop,
  }));
  assert.match(dialogsHtml, /project-delete-chats-option/);
  assert.match(dialogsHtml, /type="checkbox"/);
  console.log("  PASS  Extracted home/* UI components render cleanly in React 19");
}

function testSourceWiringInvariants(agentHomeSrc) {
  for (const [pattern, label] of [
    [/export function AgentHome\(/, "AgentHome named export"],
    [/composer-rewind-undo-bar/, "Rewind undo retry bar"],
    [/requestLastTurnRewind/, "Pre-selected rewindId persistence"],
    [/handleUndoRewind/, "Rewind undo handler"],
    [/ConversationExportMenu/, "M7-5 ConversationExportMenu mount"],
    [/VoiceDictationButton/, "M7-1 VoiceDictationButton mount"],
    [/FirstRunOnboardingModal/, "M7-2 FirstRunOnboardingModal mount"],
    [/handleComposerEnterKey/, "Composer Alt+Enter shortcut"],
    [/getNewChatBlockedReason/, "M0-7 blocked slash re-check"],
    [/ScheduledTasks/, "ScheduledTasks surface"],
  ]) {
    assert.match(agentHomeSrc, pattern, `Missing invariant: ${label}`);
  }
  console.log("  PASS  All AgentHome.tsx top-level wiring invariants preserved");
}

function testTypeScriptCheck() {
  const tscBin = path.join(RENDERER_DIR, "node_modules", "typescript", "bin", "tsc");
  execFileSync(process.execPath, [tscBin, "--noEmit", "--pretty", "false"], { cwd: RENDERER_DIR, stdio: "pipe" });
  console.log("  PASS  desktop/renderer-v2 tsc --noEmit passed with 0 errors");
}

console.log("Running M5-5 Part B AgentHome modular decomposition suite:");
const { agentHomeSrc } = testLineLimitsAndHygiene();
testExtractedHelpers();
testExtractedUiComponents();
testSourceWiringInvariants(agentHomeSrc);
testTypeScriptCheck();
console.log("test_m5_5_agenthome_split.cjs: ALL PASSED");
