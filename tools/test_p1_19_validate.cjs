"use strict";

const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const RENDERER_SRC = path.join(ROOT, "desktop", "renderer-v2", "src");
const ts = require(path.join(ROOT, "desktop", "renderer-v2", "node_modules", "typescript"));

function createTsLoader(extraGlobals = {}) {
  const cache = new Map();
  function load(filePath) {
    const resolved = path.resolve(filePath);
    if (cache.has(resolved)) return cache.get(resolved).exports;
    const source = fs.readFileSync(resolved, "utf8");
    const transpiled = ts.transpileModule(source, {
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        target: ts.ScriptTarget.ES2022,
      },
    }).outputText;
    const mod = { exports: {} };
    cache.set(resolved, mod);
    const localRequire = (spec) => {
      if (spec.startsWith(".")) {
        const base = path.resolve(path.dirname(resolved), spec);
        for (const candidate of [base + ".ts", base + ".tsx", base + ".js", base]) {
          if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
            return load(candidate);
          }
        }
      }
      return require(spec);
    };
    const sandbox = {
      exports: mod.exports,
      module: mod,
      require: localRequire,
      URLSearchParams,
      TextEncoder,
      TextDecoder,
      Uint8Array,
      Event: globalThis.Event,
      CustomEvent: globalThis.CustomEvent,
      crypto: {
        randomUUID: () => crypto.randomUUID(),
        subtle: crypto.webcrypto.subtle,
      },
      console,
      setTimeout,
      clearTimeout,
      ...extraGlobals,
    };
    vm.runInNewContext(transpiled, sandbox, { filename: resolved });
    return mod.exports;
  }
  return { load };
}

function makeClientEnv() {
  const store = new Map();
  let nextReply = async () => ({ status: 200, body: {} });
  const localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)); },
    removeItem: (k) => { store.delete(k); },
  };
  const win = {
    workbench: {
      request: (req, file) => nextReply(req, file),
    },
    dispatchEvent: () => true,
  };
  const loader = createTsLoader({ window: win, localStorage });
  const client = loader.load(path.join(RENDERER_SRC, "client.ts"));
  const validate = loader.load(path.join(RENDERER_SRC, "validate.ts"));
  return {
    client,
    validate,
    setReply(fn) {
      nextReply = fn;
    },
  };
}

async function runReplayFile(fixturePath) {
  const fixtures = JSON.parse(fs.readFileSync(fixturePath, "utf8"));
  const { client, validate, setReply } = makeClientEnv();
  let checked = 0;

  for (const item of fixtures) {
    if (item.status === 200) {
      const actual = validate.validateReply(item.path, item.method, item.body);
      assert.equal(
        actual,
        item.expectValid,
        `Replay ${item.label} (${item.method} ${item.path}) expected validateReply=${item.expectValid}, got ${actual}`,
      );
      if (item.expectValid) {
        setReply(async () => ({ status: 200, body: item.body }));
        const out =
          item.method === "POST"
            ? await client.api(item.path, {}, true)
            : await client.api(item.path);
        assert.deepEqual(out, item.body, `client.api altered body for ${item.label}`);
      }
      checked++;
    } else if (item.status >= 400) {
      setReply(async () => ({ status: item.status, body: item.body }));
      await assert.rejects(
        item.method === "POST"
          ? client.api(item.path, {}, true)
          : client.api(item.path),
        (err) => {
          assert.ok(err instanceof client.APIError, `${item.label}: expected APIError`);
          assert.equal(err.status, item.status, `${item.label}: business status masked`);
          assert.notEqual(err.code, "protocol", `${item.label}: business error masked as protocol`);
          if (item.expectErrorCode) {
            assert.equal(err.code, item.expectErrorCode, `${item.label}: unexpected error code`);
          }
          return true;
        },
      );
      checked++;
    }
  }
  console.log(`Replayed ${checked} real backend route fixtures through validate.ts + client.ts: PASS`);
}

async function runCoreSuite() {
  const { client, validate, setReply } = makeClientEnv();
  const { validateReply, valid } = validate;

  const base = "/api/v2/conversations/threads";
  const row = { id: "c", title: "T", workspaceId: null, projectId: null };
  const basePrefs = { effective: {}, sources: {}, layers: [], revision: "1", notice: "" };
  const baseSnapshot = {
    id: "s1",
    runId: "r1",
    role: "executor",
    at: 1,
    state: "prepared",
    model: { name: "codex:gpt-5", endpoint: "cli://codex", source: "cli_engine" },
    requestVersion: "v1",
    systemVersion: "sv1",
    messageCount: 1,
    sources: [],
    results: [],
    preferences: basePrefs,
  };
  const wrapContext = (snapshot) => ({
    snapshot,
    snapshots: [],
    preferences: basePrefs,
    authority: {},
    managementNotice: "",
    offset: 0,
    hasMore: false,
    totalSnapshots: snapshot ? 1 : 0,
  });

  // 1. ScheduledWaiting & Conversation positive + negative cases
  assert.equal(validateReply(base, "GET", { threads: [row] }), true, "omitted scheduledWaiting");
  assert.equal(
    validateReply(base, "GET", { threads: [{ ...row, scheduledWaiting: null }] }),
    true,
    "null scheduledWaiting",
  );
  assert.equal(
    validateReply(base, "GET", {
      threads: [{
        ...row,
        extraFutureField: { preserved: true },
        scheduledWaiting: { planId: "p1", runId: "r1", activeRunId: "a1", reasonCode: "need_human", reason: "请确认" },
      }],
    }),
    true,
    "valid full scheduledWaiting + open additionalProperties",
  );
  const nullReasonWaiting = {
    planId: "p1",
    runId: null,
    activeRunId: null,
    reasonCode: null,
    reason: null,
  };
  assert.equal(
    validateReply(base, "GET", { threads: [{ ...row, scheduledWaiting: nullReasonWaiting }] }),
    true,
    "valid scheduledWaiting with null nullable fields",
  );
  // Mirror AgentHome.tsx:2920 null-safe reason?.trim()
  assert.equal(nullReasonWaiting.reason?.trim() || "fallback", "fallback");
  assert.equal(
    validateReply(base + "/c", "GET", { ...row, scheduledWaiting: { planId: "p1" } }),
    true,
    "single GET conversation minimal valid scheduledWaiting",
  );

  // Spec #1 combined + split counterexamples
  assert.equal(
    validateReply(base, "GET", { threads: [{ ...row, scheduledWaiting: { reason: 4 } }] }),
    false,
    "spec#1 combined: missing planId + numeric reason must fail",
  );
  assert.equal(
    validateReply(base, "GET", { threads: [{ ...row, scheduledWaiting: { reason: "ok" } }] }),
    false,
    "split#1a: missing planId only must fail",
  );
  assert.equal(
    validateReply(base, "GET", { threads: [{ ...row, scheduledWaiting: { planId: "p1", reason: 4 } }] }),
    false,
    "split#1b: numeric reason only must fail",
  );
  assert.equal(
    validateReply(base + "/c", "GET", { ...row, scheduledWaiting: { planId: "p1", reason: 4 } }),
    false,
    "single GET conversation numeric reason must fail",
  );
  assert.equal(
    validateReply(base, "GET", { threads: [{ ...row, scheduledWaiting: { planId: 123 } }] }),
    false,
    "numeric planId must fail",
  );
  assert.equal(
    validateReply(base, "GET", { threads: [{ ...row, scheduledWaiting: { planId: "p1", reasonCode: 42 } }] }),
    false,
    "numeric reasonCode must fail",
  );
  assert.equal(
    validateReply(base, "GET", { threads: [{ ...row, scheduledWaiting: "waiting" }] }),
    false,
    "string scheduledWaiting must fail",
  );

  // 2. ContextSnapshot CLI fields (0/null positive + bad type negative)
  assert.equal(
    validateReply(base + "/c/context", "GET", wrapContext({
      ...baseSnapshot,
      engineKind: "cli",
      cliEngine: "codex",
      contextWindowSource: "unknown",
      outputTokens: 0,
      reasoningTokens: 0,
      promptTokens: 0,
      cacheHitTokens: 0,
      cacheHitRate: 0,
      checkpointId: null,
    })),
    true,
    "CLI ContextSnapshot with 0 tokens and null checkpointId must pass",
  );
  assert.equal(
    validateReply(base + "/c/context", "GET", wrapContext(baseSnapshot)),
    true,
    "API ContextSnapshot without CLI optional fields must pass",
  );
  assert.equal(
    validateReply(base + "/c/context", "GET", wrapContext({ ...baseSnapshot, outputTokens: "0" })),
    false,
    "ContextSnapshot string outputTokens must fail",
  );
  assert.equal(
    validateReply(base + "/c/context", "GET", wrapContext({ ...baseSnapshot, reasoningTokens: null })),
    false,
    "ContextSnapshot null reasoningTokens must fail",
  );
  assert.equal(
    validateReply(base + "/c/context", "GET", wrapContext({ ...baseSnapshot, outputTokens: Number.NaN })),
    false,
    "ContextSnapshot NaN outputTokens must fail",
  );
  assert.equal(
    validateReply(base + "/c/context", "GET", wrapContext({ ...baseSnapshot, engineKind: 99 })),
    false,
    "ContextSnapshot numeric engineKind must fail",
  );

  // 3. ChangeTotals & WorktreeDiffSummary zero & optional preservation
  assert.equal(valid("ChangeTotals", { additions: 0, deletions: 0, uncounted: 0, imported: 0 }), true);
  assert.equal(valid("ChangeTotals", { additions: 1, deletions: 0, uncounted: 0 }), true);
  assert.equal(valid("ChangeTotals", { additions: 0, deletions: 0, uncounted: 0, imported: "0" }), false);
  assert.equal(valid("WorktreeDiffSummary", { available: true, filesChanged: 0, added: 0, removed: 0, importedCount: 0 }), true);
  assert.equal(valid("WorktreeDiffSummary", { available: true, filesChanged: 0, added: 0, removed: 0, importedCount: "0" }), false);

  // 4. GET .../events: current full, legacy minimal compat, cursor-paged strictness, broken shapes
  const fullEventsEmpty = {
    generation: "empty",
    gap: false,
    gapCount: 0,
    sequenceConflicts: 0,
    catchingUp: false,
    historyNotice: "",
    next_offset: -1,
    events: [],
    total: 0,
    has_more: false,
    next_after: 0,
    first: 0,
  };
  assert.equal(validateReply(base + "/c/events?tail=1&limit=500", "GET", fullEventsEmpty), true, "full empty events with next_offset=-1");
  assert.equal(
    validateReply(base + "/c/events?tail=1&limit=500", "GET", {
      ...fullEventsEmpty,
      generation: "gen-1",
      next_offset: 128,
      events: [{ seq: 1, act: "say", text: "hi", sourceOffset: 128 }],
      total: 1,
      has_more: true,
    }),
    true,
    "full paged events",
  );
  // Verified legacy minimal compat (bare /events with no cursor params, matching tools/test_architecture_ui.cjs:113)
  assert.equal(
    validateReply(base + "/c/events", "GET", { events: [{ seq: 1, act: "say" }], total: 1 }),
    true,
    "legacy minimal compat on bare /events",
  );
  assert.equal(
    validateReply(base + "/c/events", "GET", { events: [], total: 0 }),
    true,
    "legacy minimal empty compat on bare /events",
  );
  // Cursor-paged /events MUST require generation + next_offset + has_more (protects useThreadHistory/useThreadReader)
  assert.equal(
    validateReply(base + "/c/events?tail=1&limit=500", "GET", { events: [], total: 0 }),
    false,
    "paged tail /events missing cursor metadata must fail",
  );
  assert.equal(
    validateReply(base + "/c/events?generation=g1&before_offset=100", "GET", { events: [], total: 0 }),
    false,
    "paged before_offset /events missing cursor metadata must fail",
  );
  assert.equal(
    validateReply("/api/v2/workspaces/w1/threads/c/events?after_offset=0", "GET", { events: [], total: 0 }),
    false,
    "workspace paged /events missing cursor metadata must fail",
  );
  // Half-formed modern page or wrong-typed declared fields MUST fail even on bare /events
  assert.equal(
    validateReply(base + "/c/events", "GET", { events: [], total: 0, has_more: true }),
    false,
    "half-formed modern events (has_more without generation/next_offset) must fail",
  );
  assert.equal(
    validateReply(base + "/c/events", "GET", { ...fullEventsEmpty, generation: "" }),
    false,
    "empty string generation must fail",
  );
  assert.equal(
    validateReply(base + "/c/events", "GET", { ...fullEventsEmpty, generation: 123 }),
    false,
    "numeric generation must fail",
  );
  assert.equal(
    validateReply(base + "/c/events", "GET", { ...fullEventsEmpty, next_offset: "0" }),
    false,
    "string next_offset must fail",
  );
  assert.equal(
    validateReply(base + "/c/events", "GET", { ...fullEventsEmpty, has_more: "no" }),
    false,
    "string has_more must fail",
  );
  assert.equal(
    validateReply(base + "/c/events", "GET", { ...fullEventsEmpty, catchingUp: 1 }),
    false,
    "numeric catchingUp must fail",
  );
  assert.equal(
    validateReply(base + "/c/events", "GET", { ...fullEventsEmpty, historyNotice: 42 }),
    false,
    "numeric historyNotice must fail",
  );
  assert.equal(
    validateReply(base + "/c/events", "GET", { events: [{ seq: "bad", act: "say" }], total: 1 }),
    false,
    "bad EventRow seq must fail",
  );
  assert.equal(
    validateReply(base + "/c/events", "GET", { events: [], total: -1 }),
    false,
    "negative total must fail",
  );
  assert.equal(validateReply(base + "/c/events", "GET", {}), false, "empty events object must fail");

  // 5. POST .../rewind & POST .../rewind/undo positive + negative cases
  assert.equal(validateReply(base + "/c/rewind", "POST", {}), false, "spec#3 empty rewind {} must fail");
  assert.equal(validateReply(base + "/c/rewind", "POST", { ok: true }), false, "rewind {ok:true} missing fields must fail");
  assert.equal(
    validateReply(base + "/c/rewind", "POST", { ok: false, code: "generation_conflict", error: "changed" }),
    false,
    "rewind ok:false on 200 contract must fail",
  );
  assert.equal(
    validateReply(base + "/c/rewind", "POST", {
      ok: true,
      cancelledQueued: true,
      restoredText: "queued text",
      restoredAttachments: [{ id: "att-1" }, "att-2"],
    }),
    true,
    "rewind queued cancel valid",
  );
  assert.equal(
    validateReply(base + "/c/rewind", "POST", { ok: true, cancelledQueued: true }),
    false,
    "rewind queued cancel missing restoredText must fail",
  );
  const validRewind = {
    ok: true,
    rewindId: "28c1ef4a345440fa",
    restoredText: "hello",
    restoredAttachments: [],
    generation: "gen-2",
    remainingTurns: 0,
    stoppedRunning: false,
    cliSessionReset: false,
    fileRollback: {
      status: "partial",
      restored: ["a.txt"],
      removed: [],
      skipped: ["b.txt"],
      warnings: ["skipped b.txt"],
      conflicts: [{ path: "b.txt", rel: "b.txt", reason: "unattributed", detail: "kept" }],
    },
  };
  assert.equal(validateReply(base + "/c/rewind", "POST", validRewind), true, "real P0 partial rewind valid");
  assert.equal(
    validateReply(base + "/c/rewind", "POST", {
      ...validRewind,
      fileRollback: { ...validRewind.fileRollback, status: "bogus" },
    }),
    false,
    "invalid fileRollback status must fail",
  );
  assert.equal(
    validateReply(base + "/c/rewind", "POST", { ...validRewind, remainingTurns: -1 }),
    false,
    "negative remainingTurns must fail",
  );

  assert.equal(validateReply(base + "/c/rewind/undo", "POST", {}), false, "empty rewind/undo {} must fail");
  assert.equal(validateReply(base + "/c/rewind/undo", "POST", { ok: true }), false, "rewind/undo missing rewindId must fail");
  assert.equal(validateReply(base + "/c/rewind/undo", "POST", { ok: true, rewindId: "" }), false, "rewind/undo empty rewindId must fail");
  assert.equal(validateReply(base + "/c/rewind/undo", "POST", { ok: true, rewindId: "abc", restoredFiles: [1] }), false, "rewind/undo bad restoredFiles must fail");
  assert.equal(validateReply(base + "/c/rewind/undo", "POST", { ok: true, rewindId: "abc", partial: "yes" }), false, "rewind/undo bad partial type must fail");
  assert.equal(validateReply(base + "/c/rewind/undo", "POST", { ok: true, rewindId: "abc" }), true, "rewind/undo minimal compat valid");
  assert.equal(
    validateReply(base + "/c/rewind/undo", "POST", {
      ok: true,
      rewindId: "abc",
      generation: "gen-3",
      restoredFiles: ["a.txt"],
      warnings: [],
      partial: true,
      retryable: true,
      conflicts: [{ path: "b.txt", reason: "changed_mid_undo", detail: "kept" }],
    }),
    true,
    "rewind/undo full partial payload valid",
  );

  assert.equal(validateReply(base + "/c/rewind/undo", "POST",
    { ok: true, rewindId: "abc", partial: true, retryable: "yes" }), false);

  // Exercise the real click handler against the client boundary twice. A retryable
  // partial response must leave the saved undo, draft and attachments available.
  const home = fs.readFileSync(path.join(RENDERER_SRC, "AgentHome.tsx"), "utf8");
  const start = home.indexOf("async function handleUndoRewind(");
  const stop = home.indexOf("const canRewindThread", start);
  assert(start > 0 && stop > start);
  let saved = { c: { rewindId: "abc", restoredText: "seed", restoredAttachmentIds: ["a"] } };
  let drafts = { c: "seed" };
  let discarded = 0, refreshed = 0, undoBusy = false;
  const notices = [];
  const ctx = {
    undoingRewindRef: { current: new Set() }, rewindingRef: { current: new Set() },
    undoableRewindsRef: { get current() { return saved; } },
    setUndoableRewinds: update => { saved = update(saved); },
    clearUndoableRewind: id => { delete saved[id]; },
    setOwnerUndoingRewind: (_, busy) => { undoBusy = busy; },
    setDrafts: update => { drafts = update(drafts); },
    bumpDraftEditRevision: () => {},
    discardAttachmentSelection: () => { discarded++; },
    refreshAfterRewind: async () => { refreshed++; },
    t: s => s, toastTitleForOwner: (_, title) => title, toast: o => notices.push(o),
    base, queryString: encodeURIComponent, api: client.api, APIError: client.APIError,
    PERMANENT_UNDO_ERROR_CODES: new Set(),
  };
  const handler = ts.transpileModule(home.slice(start, stop), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText;
  const undo = vm.runInNewContext(handler + "\nhandleUndoRewind", ctx);
  setReply(async () => ({ status: 200, body: {
    ok: true, rewindId: "abc", partial: true, retryable: true, warnings: ["disk full"],
  } }));
  await undo("c", "abc");
  assert.equal(saved.c.description, "disk full");
  assert.equal(drafts.c, "seed");
  assert.equal(discarded, 0);
  assert.equal(notices.at(-1).tone, "warning");
  assert.equal(undoBusy, false);
  drafts.c = "my new draft";
  setReply(async () => ({ status: 200, body: { ok: true, rewindId: "abc", restoredFiles: ["x"] } }));
  await undo("c", "abc");
  assert.equal(saved.c, undefined);
  assert.equal(drafts.c, "my new draft");
  assert.equal(discarded, 1);
  assert.equal(refreshed, 2);
  assert.equal(undoBusy, false);
  assert.equal(notices.at(-1).tone, "success");

  const sendStart = home.indexOf("async function requestLastTurnRewind(");
  const sendEnd = home.indexOf("async function handleRewindLastTurn(", sendStart);
  assert(sendStart > 0 && sendEnd > sendStart);
  const requestBody = ts.transpileModule(home.slice(sendStart, sendEnd), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText;
  let persisted, posted;
  const request = vm.runInNewContext(requestBody + "\nrequestLastTurnRewind", {
    ...ctx, crypto, UNDOABLE_REWINDS_STORAGE_KEY: "undoable-rewinds-v1",
    saveJSON: (_, value) => { persisted = JSON.parse(JSON.stringify(value)); },
    api: async (_, body) => {
      posted = body.rewindId;
      assert.match(posted, /^[a-f0-9]{16}$/);
      assert.equal(persisted.c.rewindId, posted);
      throw new client.APIError(0, "unknown", "disconnected");
    },
  });
  await assert.rejects(request("c", {target: "last_turn"}), /disconnected/);
  saved = persisted; // simulate a renderer reload with only storage left
  assert.equal(saved.c.rewindId, posted);
  setReply(async () => ({ status: 200, body: { ok: true, rewindId: posted } }));
  await undo("c", posted);
  assert.equal(saved.c, undefined);

  // 6. client.ts:329 integration — 200 invalid => clear 502 protocol APIError; 409 business error => never masked!
  setReply(async () => ({ status: 200, body: {} }));
  await assert.rejects(
    client.api(base + "/c/rewind", { restoreFiles: true }, true),
    (err) =>
      err instanceof client.APIError &&
      err.status === 502 &&
      err.code === "protocol" &&
      typeof err.message === "string" &&
      err.message.includes("共享协议"),
  );

  setReply(async () => ({
    status: 200,
    body: { threads: [{ ...row, scheduledWaiting: { planId: "p1", reason: 4 } }] },
  }));
  await assert.rejects(
    client.api(base),
    (err) => err instanceof client.APIError && err.status === 502 && err.code === "protocol",
  );

  setReply(async () => ({
    status: 409,
    body: {
      ok: false,
      code: "rewind_undo_file_conflict",
      error: "检测到撤回后文件已被手动修改或重建（a.txt）",
      conflicts: [{ path: "a.txt", reason: "content_modified" }],
      conflictPaths: ["a.txt"],
      cleanPaths: [],
      rewindId: "abc",
      retryable: true,
    },
  }));
  await assert.rejects(
    client.api(base + "/c/rewind/undo", { rewindId: "abc" }, true),
    (err) =>
      err instanceof client.APIError &&
      err.status === 409 &&
      err.code === "rewind_undo_file_conflict" &&
      err.message.includes("a.txt"),
  );

  console.log("test_p1_19_validate.cjs: all positive, compat, negative, and client.ts status-code checks PASSED");
}

async function main() {
  const replayIdx = process.argv.indexOf("--replay");
  if (replayIdx !== -1 && process.argv[replayIdx + 1]) {
    await runReplayFile(process.argv[replayIdx + 1]);
    return;
  }
  await runCoreSuite();
}

main().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
