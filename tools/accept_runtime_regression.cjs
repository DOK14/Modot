const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

module.exports = async ({js, wait, request, passed, out, setFixture}) => {
  const threads = "/api/v2/conversations/threads";
  const get = route => js("window.workbench.request({path:"+JSON.stringify(route)+"})");
  const post = async (route, body) => {
    const result = await request(route, body);
    assert.equal(result.status, 200, JSON.stringify(result.body));
    return result.body;
  };
  const mode = async value => {
    const current = (await get("/api/v2/permissions")).body;
    await post("/api/v2/permissions",{mode:value,expectedRevision:current.revision,confirm:true});
  };
  const reply = (body, res, text) => {
    if (!body.stream) {
      res.writeHead(200,{"Content-Type":"application/json"});
      res.end(JSON.stringify({choices:[{message:{role:"assistant",content:text},finish_reason:"stop"}]}));
      return;
    }
    res.writeHead(200,{"Content-Type":"text/event-stream"});
    res.end("data: "+JSON.stringify({choices:[{delta:{content:text},finish_reason:"stop"}]})+"\n\ndata: [DONE]\n\n");
  };
  const scenario = process.env.HARNESS_TEST_RUNTIME_REGRESSION;
  if (scenario === "plugin-no-yaml" || scenario === "plugin") {
    const root=path.join(out,"local-plugin");
    fs.mkdirSync(path.join(root,".codex-plugin"),{recursive:true});
    fs.mkdirSync(path.join(root,"skills","local-skill"),{recursive:true});
    fs.writeFileSync(path.join(root,".codex-plugin","plugin.json"),JSON.stringify({name:"local-regression",version:"1.0.0"}));
    fs.writeFileSync(path.join(root,"skills","local-skill","SKILL.md"),"---\nname: local-skill\ndescription: Local regression\n---\nCheck notes.\n");
    const base="/api/v2/plugins";
    if (scenario === "plugin-no-yaml") {
      for (const action of ["preview","install"]) {
        const response=await request(base+"/"+action,{path:root,fingerprint:"not-installed"});
        assert.equal(response.status,503,JSON.stringify(response.body));
        assert.equal(response.body.code,"plugin_yaml_unavailable");
      }
      assert.deepEqual((await get(base)).body.plugins,[]);
      passed.push("plugin preview and install return a clear dependency error, with no installed plugin");
      return;
    }
    const preview=await post(base+"/preview",{path:root});
    const installed=await post(base+"/install",{path:root,fingerprint:preview.fingerprint});
    assert.equal(installed.skillsEnabled,false);
    assert.equal(installed.skills[0].name,"local-skill");
    const again=await post(base+"/install",{path:root,fingerprint:preview.fingerprint});
    assert.equal(again.id,installed.id);
    assert.equal((await get(base)).body.plugins.length,1);
    passed.push("local plugin previews and installs with its dependency, starts disabled and installs idempotently");
    return;
  }
  if (scenario === "hook") {
    const marker=path.join(out,"hook-events.jsonl");
    const script=path.join(out,"test-hook.py");
    fs.writeFileSync(script,
      "import json, sys\nfrom pathlib import Path\np = json.load(sys.stdin)\n"+
      "with Path("+JSON.stringify(marker)+").open('a', encoding='utf-8') as f:\n"+
      "    f.write(json.dumps({'event':p.get('event'), 'session':p.get('session')})+'\\n')\n");
    const cmd = [process.env.HARNESS_PYTHON,script].map(arg=>arg.includes(" ")?'"'+arg+'"':arg).join(" ");
    const hookEvents=["SessionStart","UserPromptSubmit","PostToolUse","Stop"];
    fs.writeFileSync(process.env.HARNESS_HOOKS,JSON.stringify({hooks:Object.fromEntries(hookEvents.map(event=>[event,[{command:cmd}]]))}));
    setFixture((body,res,tool)=>{
      const user=[...body.messages].reverse().find(message=>message.role==="user")?.content;
      if(typeof user!=="string"||!user.includes("HOOK_ISOLATION_REGRESSION"))return false;
      if(user.includes("normal")&&body.messages.at(-1)?.role!=="tool")tool(res,"list_plugins",{},"hook-source");
      else reply(body,res,"Hook isolation fixture finished.");
      return true;
    });
    const records=()=>fs.existsSync(marker)?fs.readFileSync(marker,"utf8").trim().split("\n").filter(Boolean).map(JSON.parse):[];
    const send = async (id, text) => {
      const route=threads+"/"+id;
      const old=(await get(route+"/progress")).body.runtime?.run_id;
      await post(route+"/send",{crew:"l0",text:"HOOK_ISOLATION_REGRESSION "+text});
      await wait("window.workbench.request({path:"+JSON.stringify(route+"/progress")+"}).then(r=>r.body.runtime?.run_id!=="+JSON.stringify(old??null)+"&&r.body.runtime?.state==='completed')",45000);
    };
    await mode("ask");
    const restricted=await post(threads,{title:"Hook 受限运行"});
    await send(restricted.id,"restricted");
    assert.deepEqual(records(),[]);
    await mode("full");
    const normal=await post(threads,{title:"Hook 普通对话"});
    await send(normal.id,"normal");
    const ordinaryEvents=records();
    assert.ok(ordinaryEvents.some(row=>row.event==="SessionStart"),JSON.stringify(ordinaryEvents));
    const parent=threads+"/"+normal.id;
    const source=(await get(parent+"/evidence")).body.actions.find(action=>action.tool==="list_plugins");
    assert.ok(source);
    const question=await post(parent+"/questions",{actionId:source.id});
    await send(question.id,"question first");
    await send(question.id,"question resume");
    assert.deepEqual(records(),ordinaryEvents);
    passed.push("restricted mode blocks external hooks; full-access ordinary chat runs a real hook, and both evidence-question turns suppress it");
    return;
  }
  assert.equal(scenario,"delegation");
  const repo=path.join(out,"code");
  fs.mkdirSync(repo);
  const source=path.join(repo,"value.txt");
  fs.writeFileSync(source,"ready\n");
  fs.writeFileSync(path.join(repo,"check.py"),"from pathlib import Path\nassert Path('value.txt').read_text().strip() == 'ready'\n");
  for (const args of [["init","-b","agent/runtime-regression"],["add","."],["-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-m","Baseline"]])
    execFileSync(process.env.HARNESS_GIT,args,{cwd:repo,windowsHide:true});
  const project=await post("/api/v2/projects",{name:"委托检查回归"});
  const resources="/api/v2/projects/"+project.id+"/resources";
  const resource=await post(resources,{path:repo,kind:"code"});
  await post(resources+"/"+resource.id+"/permission",{permission:"read",execute:true,confirm:true});
  const argv=[process.env.HARNESS_PYTHON,"check.py"];
  const run = async (permission, expected) => {
    await mode(permission);
    const goal="DELEGATION_RUNTIME_REGRESSION_"+permission;
    const thread=await post(threads,{title:goal,projectId:project.id});
    const base=threads+"/"+thread.id;
    await post(base+"/scope",{projectId:project.id,resourceIds:[resource.id]});
    await post(base+"/execution",{expectedRevision:1,crew:"l0",charter:"off",modelCalls:12,maxTurns:6});
    const job=await post(base+"/delegations",{spec:{goal,boundaries:"只运行锁定的本地检查",
      criteria:[{id:"check",text:"锁定命令真实退出零",kind:"code_check",resourceId:resource.id,argv}],maxRounds:1,modelCalls:12}});
    const route=base+"/delegations/"+job.id;
    await post(route+"/lock",{version:job.pendingVersion,expectedRevision:job.revision,confirm:true});
    let step=0;
    const receipts=[];
    setFixture((body,res,tool)=>{
      if(!JSON.stringify(body.messages).includes(goal))return false;
      const system=body.messages.find(message=>message.role==="system")?.content||"";
      assert.ok(!system.startsWith("你是「规划者」") && !system.startsWith("你是「复核者」"));
      const last=body.messages.at(-1);
      const value=last?.role==="tool"?JSON.parse(last.content):null;
      if(value)receipts.push(value);
      const current=step++;
      if(current===0)tool(res,"inspect_code",{resource_id:resource.id},"delegate-inspect");
      else if(current===1)tool(res,"run_project_check",{resource_id:resource.id,argv,
        expected_revision:value?.projectRevision,yield_time_ms:30000},"delegate-check");
      else if(current===2&&value?.ok)tool(res,"record_delegation_progress",{job_id:job.id,criterion_id:"check",
        disposition:"claimed_done",note:"锁定命令退出零",proof:{actionId:value._harnessEvidence.actionId}},"delegate-proof");
      else reply(body,res,"已执行并核对可用的检查记录。");
      return true;
    });
    await post(route+"/start",{confirm:true});
    await wait("window.workbench.request({path:"+JSON.stringify(route)+"}).then(r=>['completed','blocked','paused','budget_stopped','unknown'].includes(r.body.state))",75000);
    const view=(await get(route)).body;
    const history=(await get(base+"/code-operations")).body.operations.find(op=>op.operation==="check");
    assert.ok(history,JSON.stringify({view,receipts}));
    if(expected==="sandbox_runtime"){
      assert.equal(history.result.code,expected,JSON.stringify(history.result));
      assert.equal(history.state,"failed",JSON.stringify(history.result));
      assert.equal(history.result.process,undefined);
      assert.equal(view.evaluation.allChecksMet,false);
    } else {
      assert.equal(history.result.process.exitCode,0);
      assert.equal(view.state,"completed",JSON.stringify(view.evaluation));
      assert.equal(view.evaluation.criteria[0].result,"passed");
      fs.writeFileSync(source,"changed\n");
      assert.equal((await get(route)).body.evaluation.criteria[0].result,"stale");
    }
  };
  if (process.platform==="win32" && ![
    path.join(__dirname,"..","desktop","python","python.exe"),
    path.join(__dirname,"..","..","python","python.exe"),
  ].some(file=>fs.existsSync(file))) {
    await run("ask","sandbox_runtime");
    passed.push("delegation reports missing isolated runtime as a confirmed pre-launch failure");
  }
  await run("full","passed");
  passed.push("delegation binds a successful real check to the locked command and marks it stale after edits");
};
