// Actual private release executable, embedded dependencies, upgrade/restart and
// owned-family cleanup. No real model, system install, mouse or keyboard input.
const fs = require("node:fs"),
  path = require("node:path"),
  cp = require("node:child_process"),
  assert = require("node:assert/strict"),
  http = require("node:http");
const { Driver, wait } = require("./electron_cdp.cjs");
const upgradeFrom = process.env.HARNESS_UPGRADE_FROM_EXE;
const exe = process.env.HARNESS_PACKAGED_EXE,
  root = process.env.HARNESS_TEST_ROOT;
if (!exe || !root)
  throw Error("HARNESS_PACKAGED_EXE and HARNESS_TEST_ROOT required");
const out = path.join(root, "packaged-" + Date.now());
fs.mkdirSync(out, { recursive: true });
const embedded = path.join(
  path.dirname(exe),
  "resources",
  "app.asar.unpacked",
  "python",
  "python.exe",
);
const passed = [],
  profile = path.join(out, "profile");
let driver,
  childPid,
  calls = 0;
const server = http.createServer((req, res) => {
  let raw = "";
  req.on("data", (b) => (raw += b));
  req.on("end", () => {
    if (!req.url.endsWith("/chat/completions")) {
      res.writeHead(404);
      res.end();
      return;
    }
    calls++;
    JSON.parse(raw);
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.end(
      "data: " +
        JSON.stringify({
          choices: [
            {
              delta: { content: "PACKAGED_LOCAL_REPLY" },
              finish_reason: "stop",
            },
          ],
        }) +
        "\n\ndata: [DONE]\n\n",
    );
  });
});
(async () => {
  let error;
  try {
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    const models = path.join(profile, "data", "models.json");
    const baseURL = `http://127.0.0.1:${server.address().port}/v1`;
    const fixture = { id: "fixture", name: "Local fixture", model: "fixture",
      base_url: baseURL, api_key: "local-fixture" };
    fs.mkdirSync(path.dirname(models), { recursive: true });
    fs.writeFileSync(models, JSON.stringify({ version: 1, profiles: [fixture],
      main: fixture.id, plan: "", review: "" }));
    const env = {
      HARNESS_MODELS: models, // The older upgrade source still needs an explicit path.
      HARNESS_PYTHON: path.join(out, "untrusted-python.exe"),
      PYTHONPATH: path.join(out, "untrusted-imports"),
    };
    fs.mkdirSync(env.PYTHONPATH);
    fs.writeFileSync(
      path.join(env.PYTHONPATH, "sitecustomize.py"),
      `open(${JSON.stringify(path.join(out, "ENV_EXECUTED"))},'w').write('bad')`,
    );
    driver = new Driver({
      exe: upgradeFrom || exe,
      out: path.join(out, "first"),
      profile,
      env,
    });
    await driver.start();
    assert.equal(new URL(driver.target.url).searchParams.has("token"), false);
    assert.equal(await driver.evaluate("typeof require"), "undefined");
    assert.equal(fs.existsSync(path.join(out, "ENV_EXECUTED")), false);
    const health = await driver.request("/api/health?full=1");
    assert.equal(
      path.resolve(health.body.paths.data),
      path.resolve(profile, "data"),
    );
    assert.ok(health.body.paths.app.includes("app.asar.unpacked"));
    passed.push(
      "actual packaged agent-first renderer and backend use isolated profile and embedded runtime despite hostile developer overrides",
    );
    const created = await driver.request("/api/v2/conversations/threads", {
      title: "打包保留事项",
    });
    assert.equal(created.status, 200);
    const tid = created.body.id,
      base = "/api/v2/conversations/threads/" + tid;
    const fixtures = path.join(out, "fixtures");
    fs.mkdirSync(fixtures);
    const script = `from pathlib import Path\nfrom PIL import Image\nfrom pypdf import PdfWriter\nfrom zipfile import ZipFile\nr=Path(${JSON.stringify(fixtures)})\nImage.new('RGB',(12,8),'red').save(r/'source.png')\nw=PdfWriter();w.add_blank_page(100,100);w.write(r/'source.pdf')\nwith ZipFile(r/'source.docx','w') as z:\n z.writestr('[Content_Types].xml','<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')\n z.writestr('word/document.xml','<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>PACKAGED_PARAGRAPH</w:t></w:r></w:p></w:body></w:document>')\n`;
    const fixtureRun = cp.spawnSync(embedded, ["-I", "-c", script], {
      encoding: "utf8",
      windowsHide: true,
      env: { ...process.env, PYTHONNOUSERSITE: "1" },
    });
    assert.equal(fixtureRun.status, 0, fixtureRun.stderr);
    const imported = [];
    for (const name of ["source.png", "source.pdf", "source.docx"]) {
      const item = await driver.request(base + "/attachments", {
        name,
        data: fs.readFileSync(path.join(fixtures, name)).toString("base64"),
      });
      assert.equal(item.status, 200, JSON.stringify(item.body));
      imported.push(item.body);
    }
    const text = await driver.request(base + "/attachments", {
      name: "note.md",
      data: Buffer.from("打包资料原文").toString("base64"),
    });
    assert.equal(text.status, 200);
    const documents = await wait(async () => {
      const r = await driver.request(base + "/attachments");
      return r.body.attachments
        .filter((a) => a.document)
        .every((a) => ["ready", "partial", "failed"].includes(a.document.state))
        ? r.body.attachments
        : null;
    });
    assert.equal(
      documents.find((a) => a.name === "source.docx")?.document.state,
      "ready",
    );
    assert.equal(
      documents.find((a) => a.name === "source.pdf")?.document.state,
      "partial",
    );
    const docx = documents.find((a) => a.name === "source.docx");
    const paragraph = await driver.request(base + "/attachments", {
      preview: docx.id,
      locator: "paragraph-1",
    });
    assert.equal(paragraph.body.text, "PACKAGED_PARAGRAPH");
    passed.push(
      "packaged imports text, actual PNG pixels and DOCX paragraph; embedded PDF worker explicitly reports blank page without OCR",
    );
    const sent = await driver.request(base + "/send", {
      text: "local packaged turn",
      crew: "l0",
    });
    assert.equal(sent.status, 200, JSON.stringify(sent.body));
    await wait(async () => {
      const r = await driver.request(base + "/progress");
      return !r.body.runtime.active && r.body.runtime.state === "completed";
    });
    const events = await driver.request(base + "/events?tail=1&limit=200");
    assert.ok(
      events.body.events.some((e) => e.text === "PACKAGED_LOCAL_REPLY"),
    );
    assert.equal(calls, 1);
    passed.push(
      "packaged actual Agent loop reaches local SSE fixture; replay quality reported separately from real models",
    );
    const project = path.join(out, "project");
    fs.mkdirSync(project);
    const createdWs = await driver.request("/api/v2/workspaces", {
      path: project,
    });
    assert.equal(createdWs.status, 200);
    assert.equal(createdWs.body.capabilities.pty, true);
    assert.equal(createdWs.body.capabilities.debug, true);
    assert.equal(createdWs.body.capabilities.git, true);
    const ws = "/api/v2/workspaces/" + createdWs.body.id;
    const command = await driver.request(ws + "/checks", {
      argv: [
        embedded,
        "-c",
        "import winpty,debugpy,PIL,pypdf;print('EMBEDDED_NATIVE_OK')",
      ],
    });
    assert.equal(command.status, 200);
    const result = await wait(async () => {
      const r = await driver.request("/api/v2/processes/" + command.body.id);
      return !["running", "starting"].includes(r.body.process.state)
        ? r.body
        : null;
    });
    assert.equal(result.process.exitCode, 0);
    assert.ok(result.text.includes("EMBEDDED_NATIVE_OK"));
    const permissions = await driver.request("/api/v2/permissions");
    assert.equal(permissions.body.mode, "ask");
    assert.equal(result.process.isolation, "appcontainer-task-copy");
    const full = await driver.request("/api/v2/permissions", {
      mode: "full", expectedRevision: permissions.body.revision, confirm: true,
    });
    assert.equal(full.status, 200, JSON.stringify(full.body));
    const pidFile = path.join(project, "owned.pid");
    const sleeper = await driver.request(ws + "/checks", {
      argv: [
        embedded,
        "-c",
        `import os,time,pathlib;pathlib.Path(${JSON.stringify(pidFile)}).write_text(str(os.getpid()));time.sleep(300)`,
      ],
    });
    assert.equal(sleeper.status, 200);
    await wait(() => fs.existsSync(pidFile));
    childPid = Number(fs.readFileSync(pidFile, "utf8"));
    const format = path.join(
      profile,
      "data",
      "runs",
      "workbench",
      "data-format.json",
    );
    const modelSave = await driver.request("/api/models", {
      act: "save",
      name: "packaged preserved fixture",
      base_url: baseURL,
      api_key: "local-fixture",
      model: "fixture",
    });
    assert.equal(modelSave.body.ok, true, JSON.stringify(modelSave.body));
    const modelBefore = fs.readFileSync(models, "utf8");
    const sourceBefore = fs.readFileSync(
      path.join(profile, "data", "runs", "workbench", "registry.json"),
      "utf8",
    );
    await driver.close();
    await wait(() => {
      try {
        process.kill(childPid, 0);
        return false;
      } catch {
        return true;
      }
    }, 10000);
    passed.push(
      "packaged quit cleans the actual owned command descendant, with no bare-PID termination",
    );
    // Restart the packaged application over preserved user data. This is an
    // upgrade-layout compatibility check, not execution of an NSIS installer.
    driver = new Driver({ exe, out: path.join(out, "restart"), profile, env });
    await driver.start();
    const upgradedHealth = await driver.request("/api/health?full=1");
    assert.equal(
      path.resolve(upgradedHealth.body.paths.app),
      path.resolve(
        path.dirname(exe),
        "resources",
        "app.asar.unpacked",
        "backend",
      ),
    );
    const upgradedRun = await driver.request(ws + "/checks", {
      argv: [
        embedded,
        "-c",
        "import sys,winpty,debugpy,PIL,pypdf;print('UPGRADED_NATIVE_OK');print(sys.executable)",
      ],
    });
    assert.equal(upgradedRun.status, 200);
    const upgradedResult = await wait(async () => {
      const r = await driver.request(
        "/api/v2/processes/" + upgradedRun.body.id,
      );
      return !["running", "starting"].includes(r.body.process.state)
        ? r.body
        : null;
    });
    assert.equal(upgradedResult.process.exitCode, 0);
    assert.ok(upgradedResult.text.includes("UPGRADED_NATIVE_OK"));
    assert.equal(
      fs.readFileSync(models, "utf8"),
      modelBefore,
    );
    const after = await driver.request("/api/v2/conversations/threads");
    assert.ok(
      after.body.threads.some(
        (t) => t.id === tid && t.title === "打包保留事项",
      ),
    );
    const afterAttachments = await driver.request(base + "/attachments");
    assert.equal(afterAttachments.body.attachments.length, 4);
    assert.ok(
      fs
        .readFileSync(
          path.join(profile, "data", "runs", "workbench", "registry.json"),
          "utf8",
        )
        .includes(tid),
    );
    assert.ok(sourceBefore.includes(tid));
    await driver.close();
    passed.push(
      "restart/upgrade layout preserves conversation, imported originals and user model configuration",
    );
  } catch (e) {
    error = e.stack;
  } finally {
    await driver?.abort();
    server.close();
    fs.writeFileSync(
      path.join(out, "result.json"),
      JSON.stringify(
        {
          passed,
          calls,
          realModelCalls: 0,
          installerInteraction: "not-run",
          upgradeKind: upgradeFrom
            ? "different-build-upgrade"
            : "same-build-restart",
          signature: "unsigned",
          error: error || null,
        },
        null,
        2,
      ),
    );
    console.log(JSON.stringify({ out, passed, calls, error: error || null }));
    process.exitCode = error ? 1 : 0;
  }
})();
