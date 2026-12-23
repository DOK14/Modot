// Exercise the backend handoff through the existing, hidden Electron and its preload.
const assert = require("node:assert/strict");
const {execFileSync} = require("node:child_process");
const {randomUUID} = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");

const root = path.resolve(__dirname, "..");
const samples = path.join(root, "examples", "plugin-catalog");
const {Driver, wait} = require("./electron_cdp.cjs");
const readJSON = file => JSON.parse(fs.readFileSync(file, "utf8"));

function mockModel() {
  let calls = 0, turn = 0, resource, failure;
  const server = http.createServer(async (req, res) => {
    try {
      if (req.method === "GET" && req.url === "/v1/models") {
        res.writeHead(200, {"Content-Type":"application/json"});
        res.end(JSON.stringify({object:"list",data:[{id:"handoff-fixture",object:"model"}]}));
        return;
      }
      assert.equal(req.method, "POST");
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const request = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      calls++;
      assert.ok(++turn <= 5);
      const previous = request.messages.findLast(row => row.role === "tool");
      const receipt = previous ? JSON.parse(previous.content) : {};
      let delta = {content:"已记录实际检查结果。"};
      let tool;
      if (turn === 1) {
        tool = {name:"run_project_check", arguments: JSON.stringify({
          resource_id:resource, argv:["python","-m","unittest","-v","test_calc"],
          yield_time_ms:20000, timeout:35,
        })};
      } else if (receipt.background && ["starting","running","finalizing"].includes(receipt.execution?.state)) {
        tool = {name:"read_check_output", arguments: JSON.stringify({
          resource_id:resource, operation_id:receipt.operationId, wait_ms:20000,
        })};
      }
      if (tool) delta = {tool_calls:[{index:0, id:randomUUID(), type:"function", function:tool}]};
      const result = {choices:[{index:0, delta, message:delta, finish_reason:tool ? "tool_calls" : "stop"}]};
      res.writeHead(200, {"Content-Type":request.stream ? "text/event-stream" : "application/json"});
      res.end(request.stream ? "data: "+JSON.stringify(result)+"\n\ndata: [DONE]\n\n" : JSON.stringify(result));
    } catch (error) {
      failure = error;
      res.writeHead(500);
      res.end();
    }
  });
  return {server, start: id => { resource = id; turn = 0; }, calls: () => calls, failure: () => failure};
}

async function verifyEvidence(api, out, model) {
  const checkout = path.join(out, "code");
  fs.mkdirSync(checkout);
  fs.writeFileSync(path.join(checkout, "test_calc.py"), [
    "import unittest", "from calc import value", "class Expectation(unittest.TestCase):",
    "    def test_contract(self):", "        self.assertEqual(value(), 5)", "",
  ].join("\n"));
  fs.writeFileSync(path.join(checkout, "calc.py"), "def value(): return 4\n");
  fs.writeFileSync(path.join(checkout, ".gitignore"), "__pycache__/\n.harness-check/\n");
  for (const args of [
    ["init","-b","agent/handoff-fixture"], ["add","."],
    ["-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-m","base"],
  ]) execFileSync(process.env.HARNESS_GIT || "git", args, {cwd:checkout, windowsHide:true, stdio:"pipe"});
  const project = await api("/api/v2/projects", {name:"07 证据交接"});
  const resources = "/api/v2/projects/" + project.id + "/resources";
  const resource = await api(resources, {path:checkout, kind:"code"});
  const permission = resources + "/" + resource.id + "/permission";
  await api(permission, {permission:"read", write:false, execute:true, confirm:true});
  const conversation = await api("/api/v2/conversations/threads", {title:"07 证据交接", projectId:project.id});
  const thread = "/api/v2/conversations/threads/" + conversation.id;
  await api(thread+"/scope", {projectId:project.id, resourceIds:[resource.id]});
  const resolve = (kind, id, runId) => api(thread+"/evidence/targets/resolve?"+new URLSearchParams({kind,id,runId}));
  async function run(previous) {
    model.start(resource.id);
    await api(thread+"/send", {text:"运行项目已有的公开检查并记录结果。"});
    const state = await wait(async () => {
      if (model.failure()) throw model.failure();
      const progress = await api(thread+"/progress");
      return progress.runtime.run_id && progress.runtime.run_id !== previous && !progress.runtime.active
        && progress.runtime.state === "completed" && progress.run;
    }, 65000);
    const {actions} = await api(thread+"/evidence?run="+state.id+"&tool=run_project_check");
    assert.equal(actions.length,1);
    const action = actions[0];
    const resolved = await resolve("check", action.id, state.id);
    assert.equal(resolved.target.kind, "check-log");
    assert.equal(resolved.target.actionId, action.id);
    return resolved.target;
  }

  const first = await run();
  const logURL = thread+"/code-operations/"+first.operationId+"/output?evidenceRevision="+first.evidenceRevision;
  assert.match((await api(logURL)).text, /AssertionError/);
  assert.equal((await api(logURL.replace(first.evidenceRevision,"0".repeat(64)),undefined,409)).code,"evidence_changed");
  const ledger = thread+"/delivery";
  const {record:requirement, revision} = await api(ledger, {
    id:randomUUID(), operation:"requirement", text:"沿用公开接口检查",
    expectedRevision:(await api(ledger)).revision,
  });
  const {record:coverage} = await api(ledger, {id:randomUUID(), operation:"coverage", expectedRevision:revision,
    requirementId:requirement.id, kind:"automatic", target:first.version, actionId:first.actionId, note:"首轮实际断言失败"});
  assert.equal((await resolve("requirement",requirement.id,first.runId)).target.reviewRecordId,coverage.id);

  fs.writeFileSync(path.join(checkout,"calc.py"),"def value(): return 5\n");
  const second = await run(first.runId);
  assert.notEqual(second.version.revision, first.version.revision);
  assert.equal((await resolve("check",first.operationId,second.runId)).target,null);
  assert.equal((await resolve("requirement",requirement.id,second.runId)).target,null);
  assert.deepEqual((await resolve("check",first.operationId,first.runId)).target,first);
  const calls = model.calls();
  await api(thread+"/archive",{archived:true});
  assert.equal((await resolve("requirement",requirement.id,first.runId)).archived,true);
  const original = path.join(out,"data","runs",conversation.id,"evidence-output",first.actionId+".json");
  fs.renameSync(original, original+".fixture-withheld");
  assert.equal((await resolve("requirement",requirement.id,first.runId)).reason,"evidence_missing");
  fs.renameSync(original+".fixture-withheld", original);
  await api(permission,{permission:"none"});
  assert.equal((await resolve("check",first.operationId,first.runId)).reason,"resource_denied");
  assert.equal((await api(logURL,undefined,403)).code,"resource_denied");
  assert.equal(model.calls(), calls);
  return {first, second, requirementId:requirement.id, coverageId:coverage.id, checks:["actual check log", "stale receipt",
    "same test across runs", "archived evidence", "missing output", "scope revocation", "no replay"]};
}

async function verifyCatalog(api, driver, out) {
  const base = "/api/v2/plugins/";
  const preview = dir => api(base+"preview",{path:dir});
  const install = async dir => api(base+"install",{path:dir,fingerprint:(await preview(dir)).fingerprint});
  const change = (pkg,body) => api(base+pkg.id,{expectedRevision:pkg.revision,...body});
  const icon = ({id,fingerprint,revision},theme,status) => api(base+"contributions/"+id+"/icon?"+
    new URLSearchParams({fingerprint,revision:String(revision),theme}),undefined,status);
  const legacy = await install(path.join(samples,"legacy-skill"));
  const namesake = await install(path.join(samples,"namesake"));
  const studio = await install(path.join(samples,"studio-v1"));
  assert.equal((await icon(legacy,"dark",404)).code,"plugin_icon_missing");
  const light = await icon(studio,"light"), dark = await icon(studio,"dark");
  assert.notEqual(light.data,dark.data);
  const neighbor = await icon(namesake,"dark");
  assert.equal(neighbor.resolvedTheme,"default");
  assert.notEqual(neighbor.data,dark.data);
  const dimensions = await driver.evaluate(
    `new Promise((resolve,reject)=>{const image=new Image();image.onload=()=>resolve([image.naturalWidth,image.naturalHeight]);`+
    `image.onerror=reject;image.src=${JSON.stringify("data:image/png;base64,"+dark.data)};})`);
  assert.deepEqual(dimensions,[32,32]);

  const brokenDir = path.join(out,"bad-icon-package");
  fs.cpSync(path.join(samples,"studio-v1"),brokenDir,{recursive:true});
  fs.writeFileSync(path.join(brokenDir,"icons/dark.png"),"not a PNG");
  const broken = await install(brokenDir);
  assert.equal((await icon(broken,"dark",422)).code,"plugin_icon_invalid");
  const on = await change(studio,{remoteEnabled:true,confirm:true});
  const off = await change(on,{remoteEnabled:false});
  assert.equal((await icon(on,"dark",409)).code,"plugin_changed");
  assert.equal((await icon(off,"dark")).data,dark.data);

  const Ajv = require("../desktop/node_modules/ajv/dist/2020.js").default;
  const validate = new Ajv().compile(readJSON(path.join(root,"docs/contracts/plugin-data-page-v1.schema.json")));
  const page = readJSON(path.join(samples,"studio-v1/data-pages/overview.json"));
  assert.ok(validate(page), JSON.stringify(validate.errors));
  for (const invalid of [{...page,version:2}, {...page,entry:"./index.js"}, {...page,actions:["send"]},
                         {...page,conversationId:"arbitrary-thread"}, {...page,examples:[{title:"x",text:"y",script:"x()"}]}])
    assert.equal(validate(invalid),false);
  const catalog = (await api(base+"contributions")).plugins;
  const owner = catalog.find(row=>row.id===off.id);
  assert.equal(page.packageKey,owner.packageKey);
  assert.equal(owner.contributions.find(row=>row.kind==="page"&&row.localId===page.pageId).status,"disabled");
  assert.notEqual(catalog.find(row=>row.id===namesake.id).packageKey,page.packageKey);

  const next = path.join(samples,"studio-v2");
  const {installed} = await api(base+studio.id+"/replace",{path:next, fingerprint:(await preview(next)).fingerprint,
    expectedRevision:off.revision, requestId:randomUUID()});
  assert.equal((await icon(off,"dark",410)).code,"plugin_missing");
  assert.notEqual((await icon(installed,"dark")).data,dark.data);
  assert.deepEqual(await icon(namesake,"dark"),neighbor);
  await change(installed,{remove:true});
  assert.equal((await icon(installed,"default",410)).code,"plugin_missing");
  const again = await install(next);
  assert.equal(again.id,installed.id);
  assert.equal((await icon(installed,"default",409)).code,"plugin_changed");
  const {data,...example} = dark;
  return {icon:example, page, pageStatus:"disabled",
    checks:["legacy fallback","same-name isolation","light and dark","browser decodes PNG","bad PNG rejected",
      "MCP off","replace and uninstall","same-content reinstall","page schema and installed declaration"]};
}

async function main() {
  const out = fs.mkdtempSync(path.join(process.env.MODOT_HANDOFF_OUTPUT || os.tmpdir(),"modot-handoff-"));
  const model = mockModel();
  await new Promise((resolve,reject)=>model.server.listen(0,"127.0.0.1",resolve).once("error",reject));
  const visibility = path.join(out,"window.json");
  const report = {out,passed:false};
  const driver = new Driver({exe:process.env.MODOT_HANDOFF_ELECTRON || path.join(root,"desktop/node_modules/electron/dist/electron.exe"),
    out, entry:__filename, env:{HARNESS_DATA:path.join(out,"data"), HARNESS_UI:"v2",
      HARNESS_PYTHON:process.env.HARNESS_PYTHON, HARNESS_GIT:process.env.HARNESS_GIT,
      HARNESS_SANDBOX_PYTHON_ROOT:process.env.HARNESS_SANDBOX_PYTHON_ROOT,
      HARNESS_WORKBENCH_DEPENDENCIES:process.env.HARNESS_WORKBENCH_DEPENDENCIES,
      PYTHONPATH:process.env.PYTHONPATH, PYTHONUTF8:"1", PYTHONDONTWRITEBYTECODE:"1",
      HARNESS_MODEL:"handoff-fixture", HARNESS_API_KEY:"local-fixture", HARNESS_BASE_URL:"http://127.0.0.1:"+model.server.address().port+"/v1",
      MODOT_HANDOFF_VISIBILITY:visibility}});
  try {
    await driver.start();
    async function api(route,body,status=200) {
      const reply = await driver.request(route,body);
      assert.equal(reply.status,status,route+" "+JSON.stringify(reply.body).slice(0,600));
      return reply.body;
    }
    report.catalog = await verifyCatalog(api,driver,out);
    console.log("PASS", "47 icon lifecycle and 48 data-page contract");
    report.evidence = await verifyEvidence(api,out,model);
    console.log("PASS", "07 precise and revoked evidence");
    report.window = readJSON(visibility);
    assert.deepEqual({visible:report.window.visible,shown:report.window.shown}, {visible:false,shown:0});
    report.passed = true;
  } catch (error) {
    report.error = (model.failure() || error).stack;
    console.error(report.error);
    process.exitCode = 1;
  } finally {
    await driver.abort();
    model.server.closeAllConnections();
    model.server.close();
    const file = path.join(out,"result.json");
    fs.writeFileSync(file,JSON.stringify(report,null,2));
    console.log(file);
  }
}

if (process.versions.electron && process.type === "browser") {
  const {app} = require("electron");
  app.once("browser-window-created", (_,win) => {
    let shown = 0;
    const observe = () => fs.writeFileSync(process.env.MODOT_HANDOFF_VISIBILITY,
      JSON.stringify({electron:process.versions.electron,visible:win.isVisible(),shown}));
    win.once("ready-to-show",observe);
    win.on("show",()=>{shown++;observe();});
  });
  require("../desktop/main.js");
} else {
  main().catch(error=>{console.error(error);process.exitCode=1;});
}
