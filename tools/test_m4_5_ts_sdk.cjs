"use strict";

// Run with node tools/test_m4_5_ts_sdk.cjs. Uses the existing offline renderer toolchain.
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { webcrypto } = require("node:crypto");
const root = path.resolve(__dirname, "..");
const { buildSync } = require(path.join(root, "desktop/renderer-v2/node_modules/esbuild"));
const python = process.env.PYTHON || process.env.HARNESS_PYTHON || (process.platform === "win32" ? "python" : "python3");
const server = path.join(root, "bin/server.py");

function bundle(source) {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), "v2-compile-"));
  try {
    const outfile = path.join(temp, "entry.cjs");
    buildSync({ entryPoints: [path.join(root, source)], bundle: true, platform: "node", target: "node18", outfile });
    return require(outfile);
  } finally {
    fs.rmSync(temp, { force: true, recursive: true });
  }
}

const sdk = bundle("sdk/typescript/index.ts");
const renderer = bundle("desktop/renderer-v2/src/client.ts");

test("IPC keeps request identity and native File, HTTP requires a loopback origin", async () => {
  const request = { path: "/api/v2/conversations/threads/sample/attachments", method: "POST", requestId: "receipt01" };
  const file = { name: "example.txt" };
  globalThis.window = { workbench: { request: async (received, attachment) => {
    assert.equal(received, request);
    assert.equal(attachment, file);
    return { status: 200, body: { ok: true } };
  } } };
  try {
    assert.equal((await new renderer.IpcTransport().request(request, file)).status, 200);
  } finally {
    delete globalThis.window;
  }
  assert.throws(() => new renderer.HttpTransport("http://example.invalid", "fixture"), /loopback/);
  const direct = new renderer.HttpTransport("http://127.0.0.1:1", "fixture");
  assert.equal((await direct.request(request, file)).body.code, "attachment_pathless");
});

test("fetch stream handles split UTF-8, incomplete frames and automatic resume", async () => {
  const cursors = [];
  const fixture = http.createServer((req, res) => {
    cursors.push(req.headers["last-event-id"]);
    assert.equal(req.headers.authorization, "Bearer fixture");
    assert.equal(req.headers["x-harness-client-version"], "2");
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    if (cursors.length === 1) {
      const bytes = Buffer.from(': keepalive\r\n\r\nid: 7\r\ndata: {"id":7,"name":"图"}\r\n\r\nid: 8\ndata: {"id":');
      const split = bytes.indexOf(Buffer.from("图")) + 1;
      res.write(bytes.subarray(0, split));
      setTimeout(() => res.end(bytes.subarray(split)), 20);
    } else {
      res.end('id: 8\ndata: {"id":8}\n\n');
    }
  });
  fixture.listen(0, "127.0.0.1");
  await once(fixture, "listening");
  try {
    const direct = new sdk.HttpTransport("http://127.0.0.1:" + fixture.address().port, "fixture");
    const stream = direct.events({ lastEventId: 6, signal: AbortSignal.timeout(6000) });
    assert.deepEqual((await stream.next()).value, { id: 7, name: "图" });
    assert.equal((await stream.next()).value.id, 8);
    await stream.return();
    assert.deepEqual(cursors, ["6", "7"]);
  } finally {
    fixture.close();
    fixture.closeAllConnections?.();
  }
});

test("real launch, MCP discovery, host context, SSE replay, decisions and graceful exit", async () => {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "modot-node-"));
  const env = Object.fromEntries(Object.entries(process.env).filter(([k]) => !/^(HARNESS_|MODOT_)/i.test(k)));
  const saved = process.env;
  let host;
  try {
    process.env = env;
    host = await sdk.HeadlessServer.start({ dataDir, server, python });
    process.env = saved;
    const ready = JSON.parse(fs.readFileSync(host.readyPath, "utf8"));
    assert.equal(host.child.pid, ready.pid);
    assert.equal(ready.headless, true);
    assert.equal(ready.token, undefined);
    assert.equal(path.resolve(ready.tokenPath), path.resolve(dataDir, "api-token"));
    const client = host.client;
    assert.equal(client.transport.baseUrl, ready.baseUrl);
    const bad = new sdk.ModotClient(new sdk.HttpTransport(ready.baseUrl, "invalid"));
    await assert.rejects(bad.request({ path: "/api/v2/lifecycle" }), e => e.status === 401);

    const service = await client.registerMcp({
      id: "sample", command: python, transport: "stdio", allowWrite: false,
      args: ["-B", path.join(root, "sdk/examples/local_mcp.py")],
    });
    assert.equal(service.pluginId, "host:sample");
    const catalog = await client.request({ path: "/api/v2/plugins/host:sample/tools", method: "POST",
      body: { server: "sample" } });
    assert.equal(catalog.tools[0].spec.name, "read_selection");
    const conversation = await client.createConversation("SDK test");
    const sessionId = conversation.id;
    const context = await client.setHostContext(sessionId, { focus: "context only" });
    assert.deepEqual(await client.getHostContext(sessionId), context);
    const history = await client.request({ path: "/api/v2/conversations/threads/" + sessionId + "/events" });
    assert.ok(!JSON.stringify(history).includes("context only"));

    // Exercise the actual renderer API with no preload. Its receipts still round-trip X-Request-ID.
    const storage = new Map();
    if (!globalThis.crypto) globalThis.crypto = webcrypto;
    const oldStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value),
    } });
    const direct = new renderer.HttpTransport(ready.baseUrl, fs.readFileSync(ready.tokenPath, "utf8"));
    renderer.setWorkbenchTransport(direct);
    let first;
    try {
      const list = await renderer.api("/api/v2/conversations/threads");
      assert.equal(list.threads[0].id, sessionId);
      const requestId = "renderer-receipt-1";
      const event = await renderer.api("/api/v2/events/trigger", { event: "host.changed" }, false, requestId);
      assert.equal(event.request_id, requestId);
      assert.deepEqual(event.dispatched, []);
      assert.deepEqual(await renderer.reconcileReceipts(), []);
      const stream = renderer.workbenchEvents({ sessionId, lastEventId: 0, signal: AbortSignal.timeout(8000) });
      first = (await stream.next()).value;
      assert.equal(first.type, "host_context.updated");
      await stream.return();
    } finally {
      renderer.setWorkbenchTransport(new renderer.IpcTransport());
      if (oldStorage) Object.defineProperty(globalThis, "localStorage", oldStorage);
      else delete globalThis.localStorage;
    }

    await client.setHostContext(sessionId, { selection: "新" }, { merge: true });
    const events = client.events({ sessionId, lastEventId: first.id, signal: AbortSignal.timeout(15000), reconnect: false });
    try {
      const second = (await events.next()).value;
      assert.ok(second.id > first.id);
      assert.equal(second.payload.revision, 2);
      assert.equal((await client.getHostContext(sessionId)).context.focus, "context only");
      const trigger = { event: "host.changed", eventId: "example-two" };
      const receipt = await client.triggerEvent(trigger);
      assert.deepEqual(receipt.dispatched, []);
      assert.equal(receipt.deduplicated, false);
      assert.equal((await client.triggerEvent(trigger)).deduplicated, true);

      const worker = spawn(python, ["-B", path.join(root, "tests/m4_5_approval_worker.py"), sessionId],
        { cwd: root, env: { ...env, HARNESS_DATA: dataDir }, windowsHide: true, stdio: ["ignore", "pipe", "inherit"] });
      let result = "";
      worker.stdout.on("data", chunk => { result += chunk; });
      const finished = once(worker, "close");
      try {
        const pending = (await events.next()).value;
        assert.equal(pending.type, "approval.requested");
        const { requestId, fingerprint } = pending.payload;
        await assert.rejects(client.decideApproval(requestId, { decision: "allow", fingerprint: "stale" }),
          e => e.status === 409 && e.body.code === "approval_expired");
        assert.equal((await client.decideApproval(requestId, { decision: "allow", fingerprint })).ok, true);
        const decided = (await events.next()).value;
        assert.equal(decided.type, "approval.decided");
        assert.equal(decided.payload.requestId, requestId);
        assert.equal(decided.payload.decision, "allow");
        assert.equal((await finished)[0], 0);
        assert.equal(result.trim(), "allowed");
      } finally {
        if (worker.exitCode === null) worker.kill();
        await finished;
      }
    } finally {
      await events.return();
    }
    assert.equal((await client.clearHostContext(sessionId)).cleared, true);
    assert.equal((await client.request({ method: "DELETE", path: "/api/v2/host/mcp-servers/sample" })).removed, "sample");
    assert.deepEqual((await client.request({ path: "/api/v2/lifecycle" })).processes, []);
    const shutdown = await host.shutdown();
    assert.equal(shutdown.serverShuttingDown, true);
    assert.equal(host.child.exitCode, 0);
    assert.equal(host.child.signalCode, null);
    assert.equal(fs.existsSync(host.readyPath), false);
  } finally {
    process.env = saved;
    if (host && host.child.exitCode === null) await host.shutdown();
    fs.rmSync(dataDir, { force: true, recursive: true });
  }
});
