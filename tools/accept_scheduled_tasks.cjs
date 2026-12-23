// Run via Node. An isolated Electron process drives the real v2 IPC and backend.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const {randomUUID} = require("node:crypto");
const {once} = require("node:events");
const {execFileSync, spawn} = require("node:child_process");
const {Driver, wait, sleep} = require("./electron_cdp.cjs");

const source = path.resolve(__dirname, "..");
const base = "/api/v2/scheduled-tasks";
const read = file => JSON.parse(fs.readFileSync(file, "utf8"));
const write = (file, content) => fs.writeFileSync(file, JSON.stringify(content, null, 2));

function electronHost() {
  const electron = require("electron");
  const {app} = electron;
  const mailbox = process.env.MODOT_SCHEDULE_TRAY_TEST;
  if (mailbox) {
    process.env.HARNESS_TEST_ROOT = "";
    let tray = null;
    let backgroundSelected = false;
    const showMessageBox = electron.dialog.showMessageBox;
    electron.dialog.showMessageBox = function (...args) {
      const buttons = args.at(-1)?.buttons || [];
      const choice = buttons.indexOf("后台保留");
      if (args.at(-1)?.title === "关闭 Modot" && choice >= 0) {
        backgroundSelected = true;
        return Promise.resolve({response:choice});
      }
      return showMessageBox.apply(this,args);
    };
    const setToolTip = electron.Tray.prototype.setToolTip;
    electron.Tray.prototype.setToolTip = function (value) {
      const result = setToolTip.call(this, value);
      if (value === "Modot · 后台运行") tray = this;
      return result;
    };
    app.once("browser-window-created", (_event, win) => {
      const timer = setInterval(() => {
        if (!fs.existsSync(mailbox + ".close")) return;
        clearInterval(timer);
        win.close();
        setTimeout(() => write(mailbox + ".result", {
          pid:process.pid, retained:!win.isDestroyed(),
          hidden:!win.isDestroyed() && !win.isVisible(),
          tray:!!tray && !tray.isDestroyed(),
          backgroundSelected,
        }), 30);
      }, 40);
      win.once("closed", () => clearInterval(timer));
    });
  }
  require(path.join(process.env.HARNESS_APP || source, "desktop", "main.js"));
}

async function nodeDriver() {
  const out = process.env.MODOT_SCHEDULE_REPORT || fs.mkdtempSync(path.join(os.tmpdir(), "modot-schedule-report-"));
  fs.mkdirSync(out, {recursive:true});
  const runtime = fs.mkdtempSync(path.join(os.tmpdir(), "modot-schedule-"));
  const profile = path.join(runtime, "profile"), data = path.join(runtime, "data");
  fs.mkdirSync(profile);
  write(path.join(profile,"display-language.json"),"zh-CN");
  console.log(runtime);
  const report = {tree:process.env.MODOT_SCHEDULE_TREE, runtime, checks:[], cases:{}};
  let driver, registryGate, stage = "start";
  const seen = [];
  const freshRequests = new Map();
  const held = new Map();
  const tool = (name, args) => ({tool_calls:[{index:0, id:name, type:"function",
    function:{name, arguments:JSON.stringify(args)}}]});
  const model = http.createServer(async (req, res) => {
    if (req.method === "GET") {
      res.setHeader("Content-Type","application/json");
      res.end(JSON.stringify({object:"list",data:[{id:"schedule-fixture",object:"model"}]}));
      return;
    }
    try {
      let raw = "";
      for await (const chunk of req) raw += chunk;
      const request = JSON.parse(raw);
      const marker = request.messages.filter(message => message.role === "user")
        .map(message => JSON.stringify(message.content).match(/SCHEDULE_[A-Z0-9_]+/)?.[0])
        .filter(Boolean).at(-1) || "unmarked";
      seen.push(marker);
      if (["SCHEDULE_MANUAL","SCHEDULE_TIMED_SAME","SCHEDULE_CATCH_UP"].includes(marker)) {
        freshRequests.set(marker, JSON.stringify(request.messages));
      }
      if (marker.startsWith("SCHEDULE_HOLD_")) {
        await new Promise(resolve => {
          held.set(marker, resolve);
          res.once("close",resolve);
        });
        held.delete(marker);
        if (res.destroyed) return;
      }
      let reply = {content:"固定验收结果 " + marker};
      if (marker === "SCHEDULE_ASK" && !request.messages.some(message => JSON.stringify(message).includes("确认继续原任务"))) {
        reply = tool("ask_human",{question:"本次汇总保留原条件？",options:["确认继续原任务","停止"]});
      }
      if (marker === "SCHEDULE_APPROVAL") {
        const results = request.messages.filter(message => message.role === "tool");
        if (!results.length) {
          reply = tool("list_plugin_catalog",{});
        } else if (results.length === 1) {
          const catalog = JSON.parse(results[0].content);
          const candidate = catalog.plugins?.find(item => item.catalogId === "github");
          assert.ok(candidate?.fingerprint,"内置插件目录须返回真实指纹");
          reply = tool("install_catalog_plugin",{catalog_id:"github",fingerprint:candidate.fingerprint});
        }
      }
      const chunk = {choices:[{index:0, delta:reply, message:reply,finish_reason:reply.tool_calls ? "tool_calls":"stop"}]};
      res.setHeader("Content-Type",request.stream ? "text/event-stream" : "application/json");
      res.end(request.stream ? "data: " + JSON.stringify(chunk) + "\n\ndata: [DONE]\n\n":JSON.stringify(chunk));
    } catch (error) {
      report.modelError = String(error.message);
      res.writeHead(500);
      res.end();
    }
  });
  model.listen(0, "127.0.0.1");
  await once(model, "listening");

  async function launch(name, mailbox, application=source) {
    driver = new Driver({
      exe:path.join(source,"desktop/node_modules/electron/dist/electron.exe"),
      entry:__filename, out:path.join(runtime,name), profile,
      env:{
        USERPROFILE:profile, HARNESS_DATA:data, HARNESS_APP:application, HARNESS_UI:"v2",
        HARNESS_PYTHON:process.env.MODOT_SCHEDULE_PYTHON, HARNESS_GIT:process.env.MODOT_SCHEDULE_GIT,
        HARNESS_WORKBENCH_DEPENDENCIES:process.env.MODOT_SCHEDULE_DEPS,
        PYTHONPATH:process.env.MODOT_SCHEDULE_DEPS, PYTHONDONTWRITEBYTECODE:"1",
        PYTHONNOUSERSITE:"1", PYTHONUTF8:"1",
        HARNESS_MODEL:"schedule-fixture", HARNESS_API_KEY:"isolated-schedule-test",
        HARNESS_BASE_URL:"http://127.0.0.1:" + model.address().port + "/v1",
        MODOT_SCHEDULE_TRAY_TEST:mailbox || "",
      },
    });
    await driver.start();
  }
  async function api(route, body, status=200) {
    const reply = await driver.request(route, body);
    assert.equal(reply.status, status, route + " " + JSON.stringify(reply.body).slice(0,350));
    return reply.body;
  }
  const day = {frequency:"daily", time:"11:00", timezone:"Asia/Hong_Kong"};
  async function plan(marker, fields={}) {
    const permission = await api("/api/v2/permissions");
    return api(base,{
      title:marker, instructions:"处理 " + marker, timing:day,
      target:{projectId:null}, authority:{mode:"ask",expectedRevision:permission.revision},
      confirm:true,...fields,
    },201);
  }
  const planPath = plan => base + "/" + plan.id;
  const detail = (plan, id) => api(planPath(plan) + "/runs/" + id);
  const check = name => { report.checks.push(name); console.log("PASS " + name); };
  const manualRun = (plan, requestId=randomUUID()) =>
    api(planPath(plan) + "/run-now", {expectedRevision:plan.revision, requestId},202);
  async function untilRun(plan, id, state) {
    let last;
    return wait(async () => {
      last = await detail(plan,id);
      return last.state === state && last;
    }, 20000).catch(error => {
      throw Error(error.message + " · got " + last?.state + " (" + last?.reasonCode + ") " + (last?.reason || ""));
    });
  }
  const rows = plan => api(planPath(plan) + "/runs");
  const threadPath = row => "/api/v2/conversations/threads/" + row.conversationId;
  const count = marker => seen.filter(item=>item===marker).length;
  const form = ".schedule-preview-form";
  const caption = ".conversation-header #feedcap";
  const visible = selector => driver.evaluate(`!!document.querySelector(${JSON.stringify(selector)})?.getClientRects().length`);
  const content = selector => driver.evaluate(`document.querySelector(${JSON.stringify(selector)})?.innerText ?? ""`);
  const waitForText = (selector, text) => wait(async () => {
    const actual = await content(selector);
    assert.ok(actual.includes(text), selector + " expected " + text + ", got " + actual);
    return true;
  },8000);
  async function clickElement(selector) {
    await wait(() => visible(selector),7000);
    assert.ok(await driver.evaluate(`(()=>{const element=document.querySelector(${JSON.stringify(selector)});
      if(element.disabled)return false;
      element.click();
      return true;
    })()`),selector);
  }
  const field = label => `[...document.querySelectorAll(${JSON.stringify(form + " label")})]
    .find(row=>row.firstChild?.textContent.trim()===${JSON.stringify(label)})?.querySelector("input,select,textarea")`;
  async function switchLanguage(locale) {
    await clickElement(".application-settings-trigger"); await clickElement("#tab-general");
    await driver.evaluate("(()=>{const s=document.querySelector('#display-language');s.value="+JSON.stringify(locale)+";s.dispatchEvent(new Event('change',{bubbles:true}))})()");
    await wait(()=>driver.evaluate("document.documentElement.lang==="+JSON.stringify(locale)));
    await clickElement(".settings-dialog header button");
  }
  async function fill(label, value) {
    const actual = await driver.evaluate(`(()=>{const input=${field(label)};
      if(!input||input.disabled)return null;
      Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input),"value").set.call(input,${JSON.stringify(value)});
      input.dispatchEvent(new Event("input",{bubbles:true}));
      return input.value;
    })()`);
    assert.equal(actual,value,label);
  }
  async function confirmForm() {
    await wait(()=>driver.evaluate(`document.querySelector(".schedule-preview-confirm input")?.disabled===false`),8000);
    await clickElement(".schedule-preview-confirm input");
  }
  function after(seconds, frequency="once") {
    const formatter = new Intl.DateTimeFormat("en-CA",{timeZone:"Asia/Hong_Kong",
      year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"});
    const value = Object.fromEntries(formatter.formatToParts(new Date(Date.now()+seconds*1000))
      .map(part=>[part.type,part.value]));
    const timing = {frequency,timezone:"Asia/Hong_Kong",time:value.hour+":"+value.minute+":"+value.second};
    if (frequency==="once") timing.date=value.year+"-"+value.month+"-"+value.day;
    return timing;
  }
  function gitAt(directory,...args) {
    return execFileSync(process.env.MODOT_SCHEDULE_GIT || "git",args,
      {cwd:directory,windowsHide:true,stdio:["ignore","pipe","pipe"],encoding:"utf8"}).trim();
  }
  const pidAlive = pid => {
    try { process.kill(pid,0); return true; }
    catch (error) { if (error.code==="ESRCH") return false; throw error; }
  };

  async function holdRegistry() {
    const registryLock = path.join(data,"runs","workbench","registry.lock");
    registryGate = spawn(process.env.MODOT_SCHEDULE_PYTHON,["-c",[
      "import sys",
      "from loop.filelock import FileLock",
      "with FileLock(sys.argv[1]):",
      "    print('locked', flush=True)",
      "    sys.stdin.readline()",
    ].join("\n"),registryLock],{cwd:source,windowsHide:true,stdio:["pipe","pipe","pipe"]});
    let locked = false;
    registryGate.stdout.once("data",chunk => { locked = String(chunk).trim() === "locked"; });
    await wait(()=>locked,8000);
  }

  async function forceQuit() {
    const gateExit = once(registryGate,"exit");
    const owners = path.join(data,"runs","desktop-owners");
    const owner = fs.readdirSync(owners).map(id=>read(path.join(owners,id,"ownership.json")))
      .find(row=>pidAlive(row.memberPid));
    const previousPid = driver.child.pid;
    const exited = once(driver.child,"exit");
    assert.ok(driver.child.kill("SIGKILL"));
    assert.equal((await exited)[1],"SIGKILL");
    await wait(()=>!pidAlive(owner.memberPid)&&!pidAlive(owner.controllerPid),10000);
    registryGate.stdin.end("\n");
    assert.equal((await gateExit)[0],0);
    return previousPid;
  }

  try {
    const mailbox = path.join(runtime,"tray-control");
    const previousSource = process.env.MODOT_SCHEDULE_PREVIOUS_SOURCE;
    let legacy, legacyRun;
    if (previousSource) {
      await launch("old-version",undefined,previousSource);
      legacy = await plan("SCHEDULE_LEGACY_FIXED");
      assert.ok(!legacy.conversationId);
      legacyRun = await untilRun(legacy,(await manualRun(legacy)).id,"completed");
      await driver.close();
    }
    await launch("initial",mailbox);
    if (legacy) {
      stage = "existing plans bind at the first new dispatch and retain their old run";
      assert.ok(!(await api(planPath(legacy))).conversationId);
      assert.equal((await detail(legacy,legacyRun.id)).conversationId,legacyRun.conversationId);
      assert.equal((await detail(legacy,legacyRun.id)).runId,legacyRun.runId);
      const newRun = await untilRun(legacy,(await manualRun(legacy)).id,"completed");
      const bound = await api(planPath(legacy));
      assert.equal(newRun.conversationId,bound.conversationId);
      assert.notEqual(bound.conversationId,legacyRun.conversationId);
      assert.equal((await detail(legacy,legacyRun.id)).conversationId,legacyRun.conversationId);
      report.cases.legacy = {previous:legacyRun, updated:bound, current:newRun};
      check(stage);
    }
    stage = "manual receipt reaches native L0";
    const firstInstructions = "处理 SCHEDULE_MANUAL，专属要求 P0_FIRST_TASK_PRIVATE";
    const manual = await plan("SCHEDULE_MANUAL",{instructions:firstInstructions});
    const visibleThread = (await api("/api/v2/conversations/threads")).threads
      .filter(row=>row.scheduledPlanId===manual.id);
    assert.deepEqual(visibleThread.map(row=>row.id),[manual.conversationId]);
    assert.equal((await rows(manual)).runs.length,0);
    const route = planPath(manual);
    const command = {expectedRevision:manual.revision, requestId:randomUUID()};
    const duplicates = await Promise.all([
      driver.request(route + "/run-now",command),
      driver.request(route + "/run-now",command),
    ]);
    assert.deepEqual(duplicates.map(reply=>reply.status).sort(),[200,202]);
    const first = duplicates.find(reply=>reply.status===202).body;
    const repeated = duplicates.find(reply=>reply.status===200).body;
    assert.equal(repeated.id,first.id);
    assert.equal(first.dispatchState,"queued");
    const completed = await untilRun(manual,first.id,"completed");
    assert.equal(completed.dispatchState,"accepted");
    assert.equal(completed.conversationId,manual.conversationId);
    assert.ok(completed.conversationId && completed.runId);
    assert.ok(Number.isFinite(completed.startedAt) && Number.isFinite(completed.endedAt));
    assert.ok(completed.endedAt>=completed.startedAt);
    const thread = "/api/v2/conversations/threads/" + completed.conversationId;
    const execution = await api(thread + "/execution");
    assert.equal(execution.current.runId,completed.runId);
    assert.equal(execution.current.config.crew,"l0");
    assert.equal((await api(thread + "/scope")).projectId,null);
    assert.equal((await api(route)).nextRunAt,manual.nextRunAt);
    assert.equal(count("SCHEDULE_MANUAL"),1);
    assert.match(freshRequests.get("SCHEDULE_MANUAL"),/P0_FIRST_TASK_PRIVATE/);
    report.cases.manual = completed;
    check(stage);
    stage = "versioned settings and calendar stay intact";
    const weekly = await plan("SCHEDULE_WEEKLY",{timing:{frequency:"weekly",weekday:2,
      time:"08:30",timezone:"America/New_York"}});
    const weeklyAt = new Intl.DateTimeFormat("en-US",{timeZone:weekly.timing.timezone,
      weekday:"short",hour:"2-digit",minute:"2-digit",hourCycle:"h23"}).format(new Date(weekly.nextRunAt*1000));
    assert.match(weeklyAt,/Tue.*08:30/);
    const weeklyPaused = await api(planPath(weekly)+"/enabled",{expectedRevision:1,enabled:false});
    assert.equal(weeklyPaused.nextRunAt,null);
    assert.equal((await api(planPath(weekly)+"/enabled",{expectedRevision:1,enabled:true},409)).code,"schedule_changed");
    const editProfile = await api("/api/v2/permissions");
    const updated = await api(planPath(manual),{
      title:"改后的计划说明", instructions:"处理后续任务", timing:day, target:{projectId:null},
      authority:{mode:"ask",expectedRevision:editProfile.revision}, confirm:true,expectedRevision:1,
    });
    assert.equal(updated.revision,2);
    assert.equal((await detail(manual,first.id)).plan.instructions,firstInstructions);
    report.cases.plan = {updated,weeklyAt,paused:weeklyPaused};
    check(stage);

    stage = "timer uses the same conversation with a fresh model input";
    const timed = await api(planPath(manual),{
      title:updated.title, instructions:"继续：SCHEDULE_TIMED_SAME 专属要求 P0_TIMED_TASK_PRIVATE", timing:after(5),
      target:{projectId:null}, authority:{mode:"ask",expectedRevision:editProfile.revision},
      confirm:true, expectedRevision:updated.revision,
    });
    const automatic = await wait(async()=> (await rows(timed)).runs.find(
      row=>row.source==="scheduled"&&row.state==="completed"),18000);
    assert.equal(automatic.conversationId,manual.conversationId);
    assert.notEqual(automatic.runId,completed.runId);
    assert.match(freshRequests.get("SCHEDULE_TIMED_SAME"),/P0_TIMED_TASK_PRIVATE/);
    assert.doesNotMatch(freshRequests.get("SCHEDULE_TIMED_SAME"),/P0_FIRST_TASK_PRIVATE|固定验收结果 SCHEDULE_MANUAL/);
    report.cases.isolation = {initial:completed,timed:automatic};
    check(stage);

    stage = "in-flight overlap and stable history pages";
    const overlap = await plan("SCHEDULE_HOLD_OVERLAP",{timing:after(5)});
    const overlapRun = await manualRun(overlap);
    await wait(()=>held.has("SCHEDULE_HOLD_OVERLAP"),15000);
    const running = await untilRun(overlap,overlapRun.id,"running");
    const skipped = await wait(async()=>{
      const history = await rows(overlap);
      return history.runs.find(row=>row.source==="scheduled"&&row.state==="skipped");
    },10000);
    assert.equal(skipped.scheduledAt,overlap.nextRunAt);
    assert.equal(skipped.blockingRunId,overlapRun.id);
    const page = await api(planPath(overlap)+"/runs?limit=1");
    assert.equal(page.runs[0].id,skipped.id);
    const newer = await manualRun(overlap);
    assert.equal(newer.state,"skipped");
    const nextPage = await api(planPath(overlap)+"/runs?cursor="+encodeURIComponent(page.nextCursor));
    assert.deepEqual(nextPage.runs.map(row=>row.id),[overlapRun.id]);
    assert.equal((await api(planPath(weekly)+"/runs?cursor="+encodeURIComponent(page.nextCursor),undefined,400)).code,"invalid_cursor");
    const disabled = await api(planPath(overlap)+"/enabled",{enabled:false,expectedRevision:1});
    assert.equal(disabled.enabled,false);
    assert.equal((await detail(overlap,overlapRun.id)).state,"running");
    assert.equal((await api(planPath(overlap)+"/runs/"+overlapRun.id+"/stop",{expectedRunId:"stale"},409)).code,"schedule_run_changed");
    await api(planPath(overlap)+"/runs/"+overlapRun.id+"/stop",{expectedRunId:running.activeRunId});
    held.get("SCHEDULE_HOLD_OVERLAP")?.();
    const stopped = await untilRun(overlap,overlapRun.id,"stopped");
    assert.equal(count("SCHEDULE_HOLD_OVERLAP"),1);
    report.cases.overlap = {running,skipped,stopped,pageIds:[skipped.id,overlapRun.id]};
    check(stage);

    stage = "live resource and permission intersection";
    const folder = path.join(runtime,"checkout");
    fs.mkdirSync(folder);
    gitAt(folder,"init","-b","agent/scheduled-checkout");
    gitAt(folder,"config","user.name","Scheduled test");
    gitAt(folder,"config","user.email","schedule@example.invalid");
    fs.writeFileSync(path.join(folder,"scope-marker.txt"),"scheduled source\n");
    gitAt(folder,"add","--","scope-marker.txt");
    gitAt(folder,"commit","-m","Fixture checkout");
    // 主目录权限随会话预设，单独收紧写入和撤销读取用已附加的仓库。
    const primary = path.join(runtime,"project-home");
    fs.mkdirSync(primary);
    const project = await api("/api/v2/projects",{path:primary,confirm:true});
    const parent = await api("/api/v2/conversations/threads",{title:"原始工作树会话",projectId:project.id});
    const ownerPath = threadPath({conversationId:parent.id});
    const {resourceId} = await api("/api/v2/workroom/attach-repository",{
      conversationId:parent.id,path:folder,confirm:true,scopeRevision:(await api(ownerPath+"/scope")).revision});
    const grant = "/api/v2/projects/"+project.id+"/resources/"+resourceId+"/permission";
    await api(grant,{permission:"read",write:true,execute:true,confirm:true});
    const permission = await api("/api/v2/permissions");
    const full = await api("/api/v2/permissions",{mode:"full",expectedRevision:permission.revision,confirm:true});
    const authorized = await plan("SCHEDULE_SCOPE",{target:{projectId:project.id,resourceId},
      authority:{mode:"full",expectedRevision:full.revision,write:true,execute:true}});
    await api("/api/v2/permissions",{mode:"ask",expectedRevision:full.revision});
    await api(grant,{permission:"read",write:false,execute:true,confirm:true});
    const scoped = await manualRun(authorized);
    const scopedDone = await untilRun(authorized,scoped.id,"completed");
    assert.equal(scopedDone.execution.projectId,project.id);
    assert.equal(scopedDone.execution.path,folder);
    assert.equal(scopedDone.execution.authority.mode,"ask");
    const scopedResources = (await api(threadPath(scopedDone)+"/scope")).resources;
    assert.deepEqual(scopedResources.map(r=>[r.id,r.write,r.execute]),[[resourceId,false,true]]);
    await api(grant,{permission:"none"});
    const denied = await manualRun(authorized);
    const failed = await untilRun(authorized,denied.id,"failed");
    assert.equal(failed.reasonCode,"schedule_access_revoked");
    assert.equal(failed.conversationId,null);
    assert.equal(count("SCHEDULE_SCOPE"),1);
    report.cases.scope = {scopedDone,failed};
    check(stage);

    stage = "confirmed worktree survives owner switching back to the original checkout";
    await api(grant,{permission:"read",confirm:true});
    const handoff = ownerPath+"/worktree-session";
    const preview = await api(handoff+"?resource="+resourceId);
    assert.deepEqual(preview.blocked,[]);
    const switched = await api(handoff,{confirm:true,resourceId,token:preview.token,skipSetup:true});
    assert.equal(switched.state,"switched");
    const isolated = await plan("SCHEDULE_WORKTREE",{target:{projectId:project.id,resourceId,checkoutConversationId:parent.id}});
    assert.equal(isolated.target.path,switched.path);
    const checkoutRun = await manualRun(isolated);
    const checkoutDone = await untilRun(isolated,checkoutRun.id,"completed");
    assert.equal(checkoutDone.execution.path,switched.path);
    assert.equal((await api(threadPath(checkoutDone)+"/scope")).resources[0].path,switched.path);
    const back = await api(handoff+"?resource="+resourceId);
    assert.deepEqual(back.blocked,[]);
    await api(handoff,{confirm:true,resourceId,token:back.token});
    const rerun = await manualRun(isolated);
    const pinnedCheckout = await untilRun(isolated,rerun.id,"completed");
    assert.equal(pinnedCheckout.execution.path,switched.path);
    assert.equal(pinnedCheckout.execution.resourceId,isolated.target.checkoutResourceId);
    assert.deepEqual((await api(threadPath(pinnedCheckout)+"/scope")).resources.map(r=>r.path),[switched.path]);
    assert.equal((await api(ownerPath+"/scope")).resources.find(r=>r.id===resourceId).path,folder);
    assert.equal(count("SCHEDULE_WORKTREE"),2);
    const moved = await plan("SCHEDULE_MOVED",{target:{projectId:project.id,resourceId}});
    fs.renameSync(folder,folder+"-moved");
    fs.mkdirSync(folder);
    const movedRun = await manualRun(moved);
    const movedFailure = await untilRun(moved,movedRun.id,"failed");
    assert.equal(movedFailure.reasonCode,"schedule_checkout_changed");
    assert.equal(count("SCHEDULE_MOVED"),0);
    // Restore the test repository before validating the independent cold boot.
    fs.renameSync(folder,folder+"-replacement");
    fs.renameSync(folder+"-moved",folder);
    report.cases.checkout = {checkoutDone,pinnedCheckout,movedFailure};
    check(stage);

    stage = "waiting for a user reply follows the existing L0 session";
    const asking = await plan("SCHEDULE_ASK");
    const askingRun = await manualRun(asking);
    const waiting = await untilRun(asking,askingRun.id,"waiting");
    assert.equal(waiting.reasonCode,"response_required");
    await api(threadPath(waiting)+"/send",{text:"确认继续原任务",crew:"l0"});
    const answered = await untilRun(asking,askingRun.id,"completed");
    assert.equal(answered.runId,waiting.runId);
    assert.notEqual(answered.activeRunId,answered.runId);
    report.cases.reply = {waiting,answered};
    check(stage);

    stage = "existing approval receipt keeps the scheduled run waiting";
    const askingApproval = await plan("SCHEDULE_APPROVAL");
    const approvalRun = await manualRun(askingApproval);
    const needsApproval = await untilRun(askingApproval,approvalRun.id,"waiting");
    assert.equal(needsApproval.reasonCode,"approval_required");
    const profilePermissions = await api("/api/v2/permissions");
    const approval = profilePermissions.requests.find(row=>row.runId===needsApproval.activeRunId && row.state==="pending");
    assert.equal(approval.sessionId,needsApproval.conversationId);
    await api("/api/v2/permissions/"+approval.id,{decision:"allow",fingerprint:approval.fingerprint});
    const approved = await untilRun(askingApproval,approvalRun.id,"completed");
    assert.equal(needsApproval.runId,approved.runId);
    report.cases.approval = {needsApproval, approved, requestId:approval.id};
    check(stage);

    stage = "scheduled trigger with real tray and hidden renderer";
    const trayPlan = await plan("SCHEDULE_TRAY",{timing:after(4)});
    write(mailbox+".close",{});
    const tray = await wait(()=>read(mailbox+".result"),8000);
    assert.equal(tray.pid,driver.child.pid);
    assert.ok(tray.retained && tray.hidden && tray.tray);
    const trayRun = await wait(async()=>{
      const history = await rows(trayPlan);
      return history.runs.find(row=>row.source==="scheduled"&&row.state==="completed");
    },15000);
    assert.equal(trayRun.scheduledAt,trayPlan.nextRunAt);
    assert.equal(count("SCHEDULE_TRAY"),1);
    report.cases.tray = {tray,run:trayRun};
    check(stage);

    stage = "actual restart keeps original dispatch and records missed-time recovery";
    const crashPlan = await plan("SCHEDULE_HOLD_CRASH");
    const crashKey = randomUUID();
    const crashRun = await manualRun(crashPlan,crashKey);
    await wait(()=>held.has("SCHEDULE_HOLD_CRASH"),15000);
    const accepted = await untilRun(crashPlan,crashRun.id,"running");
    const currentPermissions = await api("/api/v2/permissions");
    const dailyMissed = await api(planPath(manual),{
      title:timed.title, instructions:"处理 SCHEDULE_CATCH_UP", timing:after(7,"daily"),
      target:{projectId:null}, authority:{mode:"ask",expectedRevision:currentPermissions.revision},
      confirm:true, expectedRevision:timed.revision,
    });
    const never = await plan("SCHEDULE_PAUSED_OFFLINE",{timing:after(5)});
    const paused = await api(planPath(never)+"/enabled",{enabled:false,expectedRevision:1});
    const unconfirmedPlan = await plan("SCHEDULE_NEVER_SENT");
    const unconfirmedKey = randomUUID();
    // A real competing process delays attaching the scope after the durable claim.
    await holdRegistry();
    const unconfirmed = await manualRun(unconfirmedPlan,unconfirmedKey);
    const claimed = await untilRun(unconfirmedPlan,unconfirmed.id,"dispatching");
    assert.equal(claimed.conversationId,null);
    const previousPid = await forceQuit();
    await wait(()=>!held.has("SCHEDULE_HOLD_CRASH"),10000);
    await sleep(Math.max(0,(dailyMissed.nextRunAt+1)*1000-Date.now()));
    await launch("restart");
    assert.notEqual(driver.child.pid,previousPid);
    const uncertain = await untilRun(crashPlan,crashRun.id,"unknown");
    assert.equal(uncertain.dispatchState,"accepted");
    assert.equal(uncertain.runId,accepted.runId);
    assert.equal(uncertain.conversationId,accepted.conversationId);
    const receipt = (await api("/api/operations/"+uncertain.dispatchReceiptId)).operation;
    assert.equal(receipt.state,"completed");
    assert.equal(receipt.response.runId,accepted.runId);
    const same = await api(planPath(crashPlan)+"/run-now",{expectedRevision:1,requestId:crashKey});
    assert.equal(same.id,uncertain.id);
    assert.equal(count("SCHEDULE_HOLD_CRASH"),1);
    const unresolved = await untilRun(unconfirmedPlan,unconfirmed.id,"unknown");
    assert.equal(unresolved.dispatchState,"unknown");
    assert.equal(unresolved.reasonCode,"schedule_dispatch_unknown");
    assert.equal(unresolved.runId,null);
    assert.equal((await api(planPath(unconfirmedPlan)+"/run-now",
      {expectedRevision:1,requestId:unconfirmedKey})).id,unconfirmed.id);
    assert.equal(count("SCHEDULE_NEVER_SENT"),0);
    const {request_id:pauseReceipt,...savedPause} = paused;
    assert.ok(pauseReceipt);
    assert.deepEqual(await api(planPath(never)),savedPause);
    assert.equal((await rows(never)).runs.length,0);
    const missed = await wait(async()=>{
      const history=await rows(dailyMissed);
      return history.runs.find(row=>row.state==="missed");
    },7000);
    assert.equal(missed.scheduledAt,dailyMissed.nextRunAt);
    assert.equal(missed.runId,null);
    assert.equal(count("SCHEDULE_CATCH_UP"),0);
    const recoveredSchedule = await api(planPath(dailyMissed));
    assert.equal(recoveredSchedule.nextRunAt,dailyMissed.nextRunAt+86400);
    assert.equal((await api(planPath(dailyMissed)+"/catch-up",{expectedRevision:dailyMissed.revision,
      missedRunId:"a".repeat(32)},409)).code,"missed_changed");
    const recoverCommand = {expectedRevision:recoveredSchedule.revision,missedRunId:missed.id};
    const catchUp = await api(planPath(dailyMissed)+"/catch-up",recoverCommand,202);
    const caughtUp = await untilRun(dailyMissed,catchUp.id,"completed");
    assert.equal(caughtUp.missedRunId,missed.id);
    assert.equal(caughtUp.scheduledAt,missed.scheduledAt);
    assert.equal(caughtUp.conversationId,manual.conversationId);
    assert.equal(new Set([completed.runId,automatic.runId,caughtUp.runId]).size,3);
    assert.doesNotMatch(freshRequests.get("SCHEDULE_CATCH_UP"),
      /P0_FIRST_TASK_PRIVATE|P0_TIMED_TASK_PRIVATE|固定验收结果 SCHEDULE_(?:MANUAL|TIMED_SAME)/);
    assert.equal((await api(planPath(dailyMissed)+"/catch-up",recoverCommand)).id,catchUp.id);
    assert.equal((await api(planPath(dailyMissed))).nextRunAt,recoveredSchedule.nextRunAt);
    assert.equal(count("SCHEDULE_CATCH_UP"),1);
    report.cases.restart = {previousPid,restartedPid:driver.child.pid,uncertain,unresolved,
      missed,caughtUp,recoveredSchedule,paused};
    check(stage);

    stage = "force quit after a plan reserves its conversation";
    const profileBeforeSave = await api("/api/v2/permissions");
    const saveId = randomUUID();
    const save = {title:"强退前保存的计划", instructions:"保持唯一会话", timing:day, target:{projectId:null},
      authority:{mode:"ask",expectedRevision:profileBeforeSave.revision}, confirm:true};
    const folders = path.join(data,"runs","workbench","conversations");
    const previousFolders = new Set(fs.readdirSync(folders));
    await holdRegistry();
    const pending = driver.evaluate("window.workbench.request(" +
      JSON.stringify({path:base,method:"POST",body:save,requestId:saveId}) + ")").catch(()=>null);
    const newlyReserved = await wait(()=>fs.readdirSync(folders).find(name=>!previousFolders.has(name)),8000);
    assert.match(newlyReserved,/^scheduled-/);
    await forceQuit();
    await pending;
    await launch("save-recovery");
    const saveReceipt = await wait(async()=>{
      const receipt = (await api("/api/operations/"+saveId)).operation;
      return receipt.state==="completed" && receipt;
    },12000);
    const saved = await api(planPath(saveReceipt.response));
    assert.equal(saveReceipt.response.conversationId,saved.conversationId);
    const retried = await driver.evaluate("window.workbench.request(" +
      JSON.stringify({path:base,method:"POST",body:save,requestId:saveId}) + ")");
    assert.equal(retried.status,201);
    assert.equal(retried.body.id,saved.id);
    assert.deepEqual((await api("/api/v2/conversations/threads")).threads
      .filter(row=>row.scheduledPlanId===saved.id).map(row=>row.id),[saved.conversationId]);
    assert.deepEqual(fs.readdirSync(folders).filter(name=>!previousFolders.has(name)),[newlyReserved]);
    report.cases.saveRecovery = {planId:saved.id, conversationId:saved.conversationId, receipt:saveId};
    check(stage);

    stage = "save through the renderer, find its labeled chat, and edit its plan";
    const uiTitle = "界面验收 · 一条计划一条会话";
    const previousDraft = await driver.evaluate("window.scheduleChatInput=document.querySelector('#agent-composer');window.scheduleChatInput.value");
    await driver.type("schedule navigation draft");
    await clickElement('[data-builtin-app="schedules"]');
    assert.ok(await visible('[data-surface="schedules"] #schedule-heading'));
    assert.equal(await visible('[data-surface="agent"]'),false);
    assert.equal(await driver.evaluate("document.querySelector('[data-builtin-app=schedules]').getAttribute('aria-current')"),"page");
    await clickElement('[data-builtin-app="agent"]');
    assert.equal(await driver.evaluate("document.querySelector('#agent-composer')===window.scheduleChatInput"),true);
    assert.equal(await driver.evaluate("window.scheduleChatInput.value"),"schedule navigation draft");
    await driver.type(previousDraft);
    await clickElement('[data-builtin-app="schedules"]');
    await wait(()=>driver.evaluate(`document.querySelector(".schedule-preview-list > button")?.disabled===false`),7000);
    await driver.click("新建计划");
    await wait(()=>visible(form),7000);
    await fill("计划名称",uiTitle);
    await fill("任务说明","界面保存后查看固定会话");
    await fill("时间","17:22:00");
    await confirmForm();
    await driver.click("创建计划");
    await waitForText(caption + " h1",uiTitle);
    const uiPlan = (await api(base)).plans.find(item=>item.title===uiTitle);
    assert.ok(uiPlan?.conversationId);
    const selectedRow = `[data-conversation-id="${uiPlan.conversationId}"] > button[aria-current="page"]`;
    await waitForText(selectedRow + " .sidebar-schedule-badge","定时任务");
    await waitForText(caption + " .conversation-schedule-label","定时任务");
    await waitForText(caption + " .conversation-schedule-next","17:22");
    await driver.click("计划设置");
    await waitForText("#schedule-plan-heading",uiTitle);
    await driver.click("编辑计划");
    assert.equal(await driver.evaluate(`(${field("归属")})?.disabled`),true);
    await fill("时间","17:23:00");
    await confirmForm();
    await driver.click("保存计划");
    await waitForText(".schedule-preview-notice","计划已保存");
    const uiEdited = await api(planPath(uiPlan));
    assert.equal(uiEdited.conversationId,uiPlan.conversationId);
    assert.equal(uiEdited.timing.time,"17:23:00");
    await switchLanguage("en");
    await waitForText("#schedule-plan-heading",uiTitle);
    await waitForText("#schedule-heading","Scheduled tasks");
    await waitForText("#schedule-history-heading","Run history");
    await driver.click("Pause schedule");
    await waitForText(".schedule-preview-notice","Schedule paused");
    assert.equal((await api(planPath(uiPlan))).enabled,false);
    await switchLanguage("zh-CN");
    await driver.click("恢复计划");
    await waitForText(".schedule-preview-notice","计划已恢复");
    assert.equal((await api(planPath(uiPlan))).enabled,true);
    await driver.click("返回会话");
    await waitForText(caption + " .conversation-schedule-next","17:23");
    report.cases.rendererBinding = {planId:uiPlan.id, conversationId:uiPlan.conversationId,
      sidebarLabel:"定时任务", nextRuns:[uiPlan.nextRunAt,uiEdited.nextRunAt]};
    check(stage);

    stage = "later history pages jump to the original run and keep old chat links";
    const shared = await api(planPath(manual));
    const pagingPlan = await api(planPath(shared),{
      title:shared.title, instructions:"处理 SCHEDULE_HOLD_UI_PAGES", timing:shared.timing, target:{projectId:null},
      authority:{mode:"ask",expectedRevision:profileBeforeSave.revision}, confirm:true, expectedRevision:shared.revision,
    });
    // Fill an isolated copy of the event log to place the real target outside the renderer's latest window.
    const eventFile = path.join(data,"runs",manual.conversationId,"events.jsonl");
    let seq = Math.max(...fs.readFileSync(eventFile,"utf8").trim().split("\n").map(line=>JSON.parse(line).seq || 0));
    const fillerRun = randomUUID().replaceAll("-","");
    const filler = Array.from({length:525},(_,index)=>JSON.stringify({
      seq:++seq, at:Date.now()/1000, t:"17:00:00", run_id:fillerRun, act:index===0 ? "user" : "agent_message_chunk",
      role:index===0 ? "user" : "executor", turn:1, text:index===0 ? "分页测试占位请求" : "分页占位 ",
    }));
    fs.appendFileSync(eventFile,filler.join("\n")+"\n","utf8");
    const current = await manualRun(pagingPlan);
    await wait(()=>held.has("SCHEDULE_HOLD_UI_PAGES"),15000);
    for (let i=0;i<21;i++) assert.equal((await manualRun(pagingPlan)).state,"skipped");
    held.get("SCHEDULE_HOLD_UI_PAGES")();
    const recent = await untilRun(pagingPlan,current.id,"completed");
    const oldAnchor = `[data-history-run="${completed.runId}"]`;
    const tail = await api(threadPath(completed)+"/events?tail=1&limit=500");
    assert.ok(tail.has_more && !tail.events.some(event=>event.run_id===completed.runId));
    const historyRow = id => `[data-schedule-run-id="${id}"]`;
    const selectPlan = title => clickElement(`.schedule-preview-row[title=${JSON.stringify(title)}]`);
    await clickElement('[data-builtin-app="schedules"]');
    await selectPlan(pagingPlan.title);
    await wait(()=>visible(".schedule-preview-history-row"),8000);
    assert.equal(await visible(historyRow(completed.id)),false);
    await driver.click("更早记录");
    await clickElement(historyRow(completed.id));
    await waitForText(".schedule-preview-run",firstInstructions);
    await driver.click("打开关联会话");
    await waitForText("#feed","固定验收结果 SCHEDULE_MANUAL");
    await wait(()=>visible(oldAnchor + "[data-history-landed]"),7000);
    assert.equal(await visible(`[data-history-run="${recent.runId}"]`),false);
    assert.equal(await visible(`[data-conversation-id="${manual.conversationId}"] > button[aria-current="page"]`),true);
    if (legacy) {
      await clickElement('[data-builtin-app="schedules"]');
      await selectPlan(legacy.title);
      await clickElement(historyRow(legacyRun.id));
      await waitForText("#schedule-run-heading",legacy.title);
      await driver.click("打开关联会话");
      await wait(()=>visible(`[data-conversation-id="${legacyRun.conversationId}"] > button[aria-current="page"]`),7000);
      await wait(()=>visible(`[data-history-run="${legacyRun.runId}"]`),7000);
      assert.equal(await visible(caption + " .conversation-schedule-label"),false);
    }
    report.cases.rendererHistory = {planId:pagingPlan.id, conversationId:completed.conversationId,
      historicalRunId:completed.runId, latestRunId:recent.runId, originalLegacyConversationId:legacyRun?.conversationId};
    check(stage);

    assert.ok(!report.modelError,report.modelError);
  } catch (error) {
    report.error = {stage, message:error.stack};
    console.error(error.stack);
  } finally {
    if (registryGate?.exitCode === null) registryGate.stdin.end("\n");
    await driver?.abort();
    model.closeAllConnections();
    await new Promise(resolve => model.close(resolve));
    report.modelRequests = seen;
    write(path.join(out,"result.json"),report);
    console.log(path.join(out,"result.json"));
  }
  process.exitCode = report.error ? 1 : 0;
}

if (process.versions.electron) electronHost();
else nodeDriver().catch(error => { console.error(error.stack); process.exitCode = 1; });
