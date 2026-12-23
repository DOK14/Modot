// Replay the retained 85/20 case in the installed Electron runtime, using a fresh data directory.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
if (process.versions.electron) {
  const {app}=require("electron");
  const out=path.dirname(process.env.HARNESS_TEST_ROOT);
  app.on("browser-window-created",(_,win)=>{
    let original;
    win.webContents.on("console-message",async ({message})=>{
      if(message==="citation-fixture:narrow"){
        original=win.getBounds();win.setMinimumSize(360,500);win.setContentSize(420,760);
      } else if(message==="citation-fixture:restore" && original) win.setBounds(original);
      else if(message==="citation-fixture:screenshot"){
        try {
          assert.equal(win.isVisible(),false);
          const expected=await win.webContents.executeJavaScript(`(()=>{const p=document.querySelector(".citation-panel"),r=p.getBoundingClientRect();
            return {color:getComputedStyle(p).backgroundColor.match(/\\d+/g).map(Number),top:r.top,width:innerWidth,height:innerHeight};})()`);
          let picture, samples;
          for(let frame=0;frame<12;frame++){
            win.webContents.invalidate();
            await new Promise(resolve=>setTimeout(resolve,220));
            picture=await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true});
            const {width,height}=picture.getSize(),pixels=picture.toBitmap();
            const y=Math.floor((expected.top+8)*height/expected.height);
            samples=[.25,.4,.55,.8].map(f=>{
              const offset=4*(y*width+Math.floor(f*width));
              return [pixels[offset+2],pixels[offset+1],pixels[offset]];
            });
            if(samples.every(rgb=>rgb.every((v,i)=>Math.abs(v-expected.color[i])<=1)))break;
          }
          assert.ok(samples.every(rgb=>rgb.every((v,i)=>Math.abs(v-expected.color[i])<=1)),
            "Printed frame still contains a covering layer: "+JSON.stringify({expected,samples}));
          assert.equal(win.isVisible(),false);
          fs.writeFileSync(path.join(out,"narrow.png"),picture.toPNG());
          fs.writeFileSync(path.join(out,"hidden-capture.json"),JSON.stringify({visible:win.isVisible(),size:picture.getSize(),samples}));
        } catch(e){fs.writeFileSync(path.join(out,"capture-error.txt"),String(e));}
      }
    });
  });
  require("../desktop/main.js");
  return;
}
const {randomUUID,createHash} = require("node:crypto");
const {DatabaseSync} = require("node:sqlite");
const {Driver, wait} = require("./electron_cdp.cjs");

const root = path.resolve(__dirname, "..");
const fixture = path.resolve(process.argv[2]);
const out = fs.mkdtempSync(path.join(process.argv[3] || os.tmpdir(), "answer-citations-"));
const data = path.join(out, "data"), runs = path.join(data,"runs"), workbench = path.join(runs,"workbench");
const originalData = path.join(fixture,"data"), originalRuns = path.join(originalData,"runs");
const config = JSON.parse(fs.readFileSync(path.join(fixture,"case.json"),"utf8"));
const thread = config.thread, archive = path.join(runs,thread), original = path.join(originalRuns,thread);
const base = "/api/v2/conversations/threads/"+thread;
const refs = {
  self:"fbc2942545564e9899034df251a3c770", test:"fb3443c3eb6048dabf8a3b14ba1c7a3f",
  poll:"2d3634f2dbe3444482a11b82f393cf40", scan:"a5dfe563cc3f4bdcab14d65b642fdfd8",
  middle:"b431d030ee754c64ad52b2043122e44c", expired:"43c25d59b60047f999e8b1ff442b1c5e",
  bridge:"b180fee525a851a9dd66d3fc2a94bae0", panel:"e0e07ba5f4c131999d523b8d181f3181",
};
const uuid = () => randomUUID().replaceAll("-","");
const decoy = uuid(), decoyRun=uuid(), decoyOp=uuid(), decoyProcess=uuid(), notStarted=uuid(), mismatch=uuid(), unknown=uuid();
const preparing=uuid(), preparingPoll=uuid(), preparingOp=uuid(), preparingProcess=uuid(), reused=uuid();
let startPreparation, finishPreparation;
const read = p => JSON.parse(fs.readFileSync(p,"utf8"));
const digest = p => createHash("sha256").update(fs.readFileSync(p)).digest("hex");
const save = (p,d) => fs.writeFileSync(p,JSON.stringify(d,null,2));
function copyJson(file) {
  const source = path.join(originalData,file), target=path.join(data,file);
  // Move only the fixture's own paths. Keep the recorded IDs and source revisions.
  const relocate = v => typeof v==="string" && (v===originalData || v.startsWith(originalData+path.sep))
    ? path.join(data,path.relative(originalData,v)) : v;
  const obj=JSON.parse(fs.readFileSync(source,"utf8"),(_,v)=>relocate(v));
  fs.mkdirSync(path.dirname(target),{recursive:true});
  save(target,obj);
  return obj;
}
function prepare() {
  fs.mkdirSync(archive,{recursive:true});
  const reg=copyJson("runs/workbench/registry.json");
  for (const w of Object.values(reg.workspaces)) {
    assert.ok(w.path.startsWith(data+path.sep));
    fs.mkdirSync(w.path,{recursive:true});
  }
  for(const name of fs.readdirSync(path.join(originalRuns,"workbench/conversation-snapshots")))
    copyJson(path.join("runs/workbench/conversation-snapshots",name));
  const session=read(path.join(original,"session.json"));
  save(path.join(archive,"session.json"),{id:thread,run_id:session.run_id,status:session.status,final:session.final});
  fs.copyFileSync(path.join(original,"events.jsonl"),path.join(archive,"events.jsonl"));
  fs.cpSync(path.join(original,"evidence-output"),path.join(archive,"evidence-output"),{recursive:true});
  fs.cpSync(path.join(originalRuns,"workbench/processes"),path.join(workbench,"processes"),{recursive:true});
  const dbFile="code-operations.sqlite3";
  const archiveDb = new DatabaseSync(path.join(originalRuns,"workbench",dbFile),{readOnly:true});
  archiveDb.prepare("VACUUM INTO ?").run(path.join(workbench,dbFile));
  archiveDb.close();
  const db=new DatabaseSync(path.join(workbench,dbFile));
  const old=JSON.parse(db.prepare("SELECT data FROM operations WHERE thread=? AND id=?").get(thread,"0a5fd9cafe5ef8005c7576eb17a023ca").data);
  assert.equal(old.result.assessment.testCounts.passed,85);
  assert.equal(old.result.assessment.testCounts.failed,20);
  const op={...old,id:decoyOp,processId:decoyProcess,source:{...old.source,actionId:decoy,runId:decoyRun}};
  const process={...old.result.process,id:decoyProcess,operationId:decoyOp,source:op.source,state:"completed",exitCode:0};
  op.result={process,execution:{executed:true,state:"completed",exitCode:0},assessment:{kind:"command"}};
  db.prepare("INSERT INTO operations(id,thread,data) VALUES(?,?,?)").run(decoyOp,thread,JSON.stringify(op));
  const inProgress={...op,id:preparingOp,processId:undefined,result:undefined,state:"running",
    source:{...op.source,actionId:preparing},finished:undefined};
  db.close();
  // Replay this operation after startup recovery has inspected the historical records.
  startPreparation=()=>{
    const live=new DatabaseSync(path.join(workbench,dbFile));
    live.prepare("INSERT INTO operations(id,thread,data) VALUES(?,?,?)").run(preparingOp,thread,JSON.stringify(inProgress));
    live.close();
  };
  save(path.join(workbench,"processes",decoyProcess+".json"),process);
  fs.writeFileSync(path.join(workbench,"processes",decoyProcess+".log"),"SAME_COMMAND_OTHER_RUN\n");
  const file=path.join(archive,"events.jsonl");
  const rows=fs.readFileSync(file,"utf8").trimEnd().split(/\r?\n/).map(l=>JSON.parse(l));
  let seq=rows.at(-1).seq;
  const args={resource_id:op.resourceId,argv:op.target.argv};
  const row=(act,id,tool,extra)=>({seq:++seq,act,role:"executor",run_id:decoyRun,action_id:id,tool,at:rows.at(-1).at+seq/10000,...extra});
  const extras=[
    row("action",decoy,"run_project_check",{args,state:"completed",impact:{operationId:decoyOp,process}}),
    row("action",notStarted,"run_project_check",{args:{...args,argv:["missing-fixture-runtime"]},state:"failed",
      error:"Fixture executable was not found",impact:{code:"command_not_found"}}),
    row("action",mismatch,"read_check_output",{args:{resource_id:op.resourceId,process_id:decoyProcess},state:"completed",
      impact:{operationId:old.id,process:old.result.process}}),
    row("action",reused,"run_project_check",{args,state:"failed",run_id:uuid()}),
    row("action",reused,"run_project_check",{args,state:"failed"}),
    row("action",preparing,"run_project_check",{args,state:"running",impact:{operationId:preparingOp}}),
    row("action",preparingPoll,"read_check_output",{args:{resource_id:op.resourceId,operation_id:preparingOp},
      state:"completed",impact:{operationId:preparingOp}}),
    row("say",undefined,undefined,{text:"引用边界回放 "+[refs.poll,refs.scan,refs.middle,refs.expired,notStarted,decoy,unknown,preparingPoll].map(id=>"[[action:"+id+"]]").join(" "),roleSummary:true}),
  ];
  fs.appendFileSync(file,extras.map(e=>JSON.stringify(e)).join("\n")+"\n");
  finishPreparation=()=>{
    const proc={...old.result.process,id:preparingProcess,operationId:preparingOp,source:inProgress.source};
    save(path.join(workbench,"processes",preparingProcess+".json"),proc);
    fs.writeFileSync(path.join(workbench,"processes",preparingProcess+".log"),"FINISHED_PENDING_CHECK\n");
    const final={...inProgress,state:"completed",processId:preparingProcess,result:{...old.result,process:proc,
      execution:{...old.result.execution,processId:preparingProcess}}};
    const copy=new DatabaseSync(path.join(workbench,dbFile));
    copy.prepare("UPDATE operations SET data=? WHERE id=?").run(JSON.stringify(final),preparingOp);copy.close();
    const end=row("action",preparing,"run_project_check",{state:"failed",backgroundCheck:true,impact:{operationId:preparingOp,process:proc}});
    fs.appendFileSync(file,JSON.stringify(end)+"\n");
  };
}

const inputs=process.env.MODOT_TEST_INPUTS || path.join(process.env.ProgramFiles,"Modot Pilot/resources/app.asar.unpacked");
const electron=new Driver({entry:__filename,exe:path.join(root,"desktop/node_modules/electron/dist/electron.exe"),
  out:path.join(out,"electron"),profile:path.join(out,"profile"),env:{HARNESS_DATA:data,HARNESS_PYTHON:path.join(inputs,"python/python.exe"),
    HARNESS_SANDBOX_PYTHON_ROOT:path.join(inputs,"python"),PYTHONPATH:path.join(inputs,"python/Lib/site-packages"),PYTHONDONTWRITEBYTECODE:"1"}});
const results=[];
function pass(name,details){results.push({name,...details}); console.log("PASS",name);}
const sel=id=>'.answer-citation[data-citation="'+id+'"]';
const js=script=>electron.evaluate(script);
async function position(id) {
  await wait(()=>js(`(()=>{const e=document.querySelector(${JSON.stringify(sel(id))});if(!e)return false;e.scrollIntoView({block:"center"});return e.getBoundingClientRect().height>0})()`),10000);
}
async function open(id,status) {
  await position(id);
  if(status) await wait(()=>js(`document.querySelector(${JSON.stringify(sel(id))})?.dataset.status===${JSON.stringify(status)}`),10000);
  await js(`document.querySelector(${JSON.stringify(sel(id))}).click()`);
  await wait(()=>js('!!document.querySelector(".citation-result,.citation-panel [role=alert]")'),10000);
  return js('({body:document.querySelector(".citation-panel").innerText,command:document.querySelector(".citation-command")?.textContent,log:document.querySelector(".citation-output")?.textContent})');
}
async function close(){await js('document.querySelector(".citation-panel header button").click()');}
const meta=id=>electron.request(base+"/evidence/"+id+"/citation");
async function run() {
  const originalEvents=path.join(original,"events.jsonl"), beforeHash=digest(originalEvents);
  prepare();
  await electron.start();
  startPreparation();
  await js(`localStorage.setItem("workbench-v2-conversation-selected",JSON.stringify(${JSON.stringify(thread)}));location.reload();true`);
  await wait(()=>js('!!document.querySelector("#agent-composer")'));
  await wait(async()=>{const r=await meta(refs.test);if(r.status===425)return false;assert.equal(r.status,200,JSON.stringify(r.body));return true;},20000);
  let detail=await open(refs.self,"timeout");
  assert.equal(detail.command,"$ node scripts/check.mjs"); assert.match(detail.log,/内联脚本语法/);
  assert.doesNotMatch(detail.log,/SAME_COMMAND_OTHER_RUN/);
  pass("原答复引用自检中途输出，显示超时并打开原命令与 45 个勾所在日志",{command:detail.command,checkedLines:(detail.log.match(/✓/g)||[]).length});
  assert.equal((detail.log.match(/✓/g)||[]).length,45);
  await close();
  detail=await open(refs.test,"timeout");
  assert.equal(detail.command,"$ node tests/run.mjs");assert.match(detail.body,/85 项通过、20 项失败/);
  assert.doesNotMatch(detail.log,/SAME_COMMAND_OTHER_RUN/);
  const pageOne=detail.log;
  await js('Array.from(document.querySelectorAll(".citation-panel nav button")).find(b=>b.textContent==="下一页").click()');
  await wait(()=>js('document.querySelector(".citation-output")?.textContent!=='+JSON.stringify(pageOne)+' && !!document.querySelector(".citation-output")'));
  pass("原测试的超时、85/20 与分页日志",{command:detail.command,passed:85,failed:20});await close();
  const poll=await meta(refs.poll), test=await meta(refs.test);
  assert.equal(poll.body.actionId,test.body.actionId);assert.equal(poll.body.runId,test.body.runId);
  detail=await open(refs.poll,"timeout");assert.equal(detail.command,"$ node tests/run.mjs");assert.match(detail.body,/85 项通过、20 项失败/);await close();
  pass("两种原始引用都定位到同一测试进程");
  detail=await open(refs.middle,"timeout");
  const bytes=fs.readFileSync(path.join(workbench,"processes/8e10cce4e14e409b9baef17c864ae919.log"));
  assert.ok(detail.log.startsWith(bytes.subarray(4204).toString("utf8").slice(0,100)));
  await close();pass("引用中段从原日志字节位置打开",{after:4204});
  for (const id of [refs.bridge,refs.panel]) {
    const original=await meta(id);assert.equal(original.status,200);assert.notEqual(original.body.actionId,id);
    await position(id);
    detail=await open(id,original.body.status);assert.ok(detail.command && detail.log);
    if(original.body.status==="completed")assert.equal(await js(`document.querySelector(${JSON.stringify(sel(id))}).innerText`),"");
    await close();
  }
  pass("原答复两个操作编号直接定位，正常引用只显示图标");
  detail=await open(refs.scan,"child_not_started");assert.match(detail.command,/python/i);assert.match(detail.log,/subprocess.run\(\["node"/);
  assert.match(detail.log,/FileNotFoundError/);await close();
  detail=await open(notStarted,"not_started");assert.match(detail.command,/missing-fixture-runtime/);assert.equal(detail.log,undefined);await close();
  detail=await open(refs.expired,"approval_expired");assert.equal(detail.log,undefined);await close();
  pass("已启动脚本内的 Node 启动失败，以及命令本身未能启动");
  detail=await open(decoy,"completed");assert.equal(detail.command,"$ node tests/run.mjs");assert.match(detail.log,/SAME_COMMAND_OTHER_RUN/);await close();
  const conflict=await meta(mismatch);assert.equal(conflict.status,409);assert.equal(conflict.body.code,"wrong_source");
  const duplicate=await meta(reused);assert.equal(duplicate.status,409);assert.equal(duplicate.body.code,"wrong_source");
  detail=await open(unknown);assert.ok(!detail.command&&!detail.log);await close();
  pass("同名同命令的其他运行、错误进程关联及缺失引用");
  await open(preparingPoll,"starting"); finishPreparation();
  await wait(()=>js('document.querySelector(".citation-result")?.dataset.status==="timeout" && document.querySelector(".citation-output")?.textContent.includes("FINISHED_PENDING_CHECK")'),12000);
  await close();
  await position(preparingPoll);
  await wait(()=>js(`document.querySelector(${JSON.stringify(sel(preparingPoll))})?.dataset.status==="timeout"`),10000);
  pass("同一引用从准备中变为最终超时，已打开的日志也随之更新");
  await js('console.info("citation-fixture:narrow")');
  await wait(()=>js("innerWidth===420"),5000);
  await js('document.querySelector(".sidebar-drawer-close")?.click()');
  await position(refs.test);
  const metrics=()=>js(`(()=>{const e=document.querySelector(${JSON.stringify(sel(refs.test))}).closest(".body");return {width:e.clientWidth,overflow:e.scrollWidth-e.clientWidth,pageOverflow:document.documentElement.scrollWidth-innerWidth}})()`);
  const before=await metrics();
  const point=await js(`(()=>{const b=document.querySelector(${JSON.stringify(sel(refs.test))}),r=b.getBoundingClientRect();
    const x=r.x+r.width/2,y=r.y+r.height/2;return {x,y,ready:b.contains(document.elementFromPoint(x,y))};})()`);
  assert.ok(point.ready,"citation must be reachable by pointer in a narrow window");
  for(const type of ["mousePressed","mouseReleased"])await electron.page.call("Input.dispatchMouseEvent",{type,x:point.x,y:point.y,button:"left",clickCount:1});
  await wait(()=>js('document.querySelector(".citation-command")?.textContent==="$ node tests/run.mjs" && document.querySelector(".citation-panel")?.innerText.includes("85 项通过、20 项失败")'),10000);
  const opened=await metrics();
  assert.equal(opened.width,before.width);assert.ok(opened.overflow<=1 && opened.pageOverflow<=1,JSON.stringify(opened));
  assert.ok(await js('document.querySelector(".citation-panel").getBoundingClientRect().width<=innerWidth'));
  assert.ok(await js(`(()=>{const p=document.querySelector(".citation-panel"),r=p.getBoundingClientRect();
    return getComputedStyle(p).backgroundColor!=="rgba(0, 0, 0, 0)" && [10,r.width/2,r.width-10].every(x=>p.contains(document.elementFromPoint(r.left+x,r.top+40)))
      && p.closest("dialog").matches(":modal");})()`),"sheet is transparent or covered by another layer");
  await js('console.info("citation-fixture:screenshot")');
  await wait(()=>fs.existsSync(path.join(out,"hidden-capture.json")) || fs.existsSync(path.join(out,"capture-error.txt")),15000);
  if(fs.existsSync(path.join(out,"capture-error.txt")))throw Error(fs.readFileSync(path.join(out,"capture-error.txt"),"utf8"));
  await electron.page.call("Input.dispatchKeyEvent",{type:"keyDown",key:"Escape",code:"Escape",windowsVirtualKeyCode:27});
  await electron.page.call("Input.dispatchKeyEvent",{type:"keyUp",key:"Escape",code:"Escape",windowsVirtualKeyCode:27});
  await wait(()=>js('!document.querySelector(".citation-panel")'));
  assert.equal(await js('document.activeElement?.dataset.citation'),refs.test);
  pass("420 像素窄窗打开详情时正文宽度和横向溢出",{before,opened});
  await js('console.info("citation-fixture:restore")');
  await open(refs.test,"timeout");
  const project=Object.keys(read(path.join(workbench,"registry.json")).projects)[0];
  const revoked=await electron.request("/api/v2/projects/"+project+"/resources/"+config.resource+"/permission",{permission:"none"});
  assert.equal(revoked.status,200);
  const denied=await meta(refs.self); assert.equal(denied.status,403);
  await wait(()=>js('!!document.querySelector(".citation-panel [role=alert]") && !document.querySelector(".citation-output,.citation-command")'),10000);
  await close();pass("撤权后已打开的命令和日志收回，中途引用也拒绝回读");
  await js('document.querySelectorAll("details.conversation-process,details.tool-batch,details.conversation-step-batch").forEach(d=>d.open=true)');
  const audit=await js('document.querySelectorAll(\'button[aria-label="审查这次调用"],button[aria-label="查看这一步的证据"]\').length');
  assert.ok(audit>0,"tool audit entry missing");
  await js('document.querySelector(\'button[aria-label="审查这次调用"]\').click()');
  await wait(()=>js('!!document.querySelector(".evidence-inspector .evidence-detail-card") && !document.querySelector(".citation-panel")'),10000);
  pass("会话工具审查打开原单次动作详情",{buttons:audit});
  const countRequests=file=>fs.readFileSync(file,"utf8").trimEnd().split(/\r?\n/).filter(line=>JSON.parse(line).act==="context_request").length;
  const added=countRequests(path.join(archive,"events.jsonl"))-countRequests(originalEvents);
  assert.equal(added,0);assert.equal(digest(originalEvents),beforeHash);
  pass("历史原件保持相同，查看引用没有新增模型请求",{newContextRequests:added,originalEventSHA256:beforeHash});
}
(async()=>{
  try {await run();save(path.join(out,"result.json"),{ok:true,thread,results});}
  catch(error){console.error(String(error.stack||error));save(path.join(out,"result.json"),{ok:false,thread,results,error:String(error.message)});
    process.exitCode=1;}
  finally {await electron.abort();console.log("REPORT",path.join(out,"result.json"));}
})();
