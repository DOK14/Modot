// Controlled local responses; real hidden Electron, native L0 and protected tools.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
function work(body){let state=null;for(const m of body.messages){if(m.role!=='user'||!String(m.content).startsWith('[context-update:executor-work:'))continue;const p=JSON.parse(m.content.split('\n').slice(2).join('\n'));if(p.mode==='snapshot')state=structuredClone(p.values);else if(state){for(const[k,v]of Object.entries(p.values)){if(v&&typeof v==='object'&&!Array.isArray(v))Object.assign(state[k]??={},v);else state[k]=v;}for(const[k,ids]of Object.entries(p.removed||{}))for(const id of ids)delete state[k][id];}}return state;}
module.exports=async({win,js,wait,request,out,passed,setFixture})=>{
 const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async route=>(await js(`window.workbench.request({path:${JSON.stringify(route)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const cases=[];
 for(let kind=1;kind<=5;kind++){
  const root=path.join(out,'exploration-'+kind);fs.mkdirSync(root);
  const file=path.join(root,'api.py');fs.writeFileSync(file,'# USER_NOTE\ndef add(a,b):\n    return a-b\n');
  fs.writeFileSync(path.join(root,'.gitignore'),'__pycache__/\n.harness-check/\n');
  for(const args of [['init','-b','agent/exploration'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
  const title=['','01 · 探索受阻、读日志与跨轮续接','02 · 验收失败不会被探索成功覆盖','03 · 必验项不会被探索标签豁免','04 · 真实失败修复与用户改动保护','05 · 打印未通过与隔离防回写'][kind];
  const project=await post('/api/v2/projects',{name:title});
  const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
  const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title}),route='/api/v2/conversations/threads/'+thread.id;
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:307200});
  if(kind===3)await post(route+'/delivery',{id:'slimming-required',operation:'requirement',expectedRevision:0,
   required:true,text:'必须保留原加法接口并取得当前版本的实际通过证据',target:{kind:'code',id:resource.id}});
  let step=0,round=1,previous=null,processId=null;const faults=[],bodies=[],receipts=[],completions=[];
  const verifyReceipt=v=>{assert.ok(v.process?.id,JSON.stringify(v));assert.ok(v.readOutput);assert.equal(v.readOutput.process_id,v.process.id);assert.ok(!v.timingsMs);assert.ok(!v.operationCosts);assert.ok(!v.process.pid);assert.ok(v.executionEnvironment.writableDirectories);
   const aid=v._harnessEvidence.actionId,raw=JSON.parse(fs.readFileSync(path.join(out,'data/runs',thread.id,'evidence-output',aid+'.json'),'utf8'));
   assert.ok(raw.timingsMs);assert.ok(raw.process.timingsMs);assert.deepEqual(v.verification,raw.verification);assert.deepEqual(v.diagnostics,raw.diagnostics);
   receipts.push({actionId:aid,processId:v.process.id,ok:v.ok,purpose:v.purpose,verification:v.verification,
    modelChars:JSON.stringify(v).length,rawChars:JSON.stringify(raw).length,diagnostics:v.diagnostics});return raw;};
  const probe='from api import add\nassert add(2,2)==4, "ACTUAL_API_FAILURE"';
  const flip='from pathlib import Path\nimport os\nf=Path(os.environ["MODOT_TEST_ENV"])/"same_probe_marker"\nif not f.exists():\n    f.write_text("seen")\n    raise AssertionError("ORIGINAL_ACCEPTANCE_FAILURE")\nprint("TEMP_STATE_NOW_EXISTS")';
  setFixture((body,res,tool)=>{
   try{
    bodies.push(body);if(previous)assert.deepEqual(body.messages.slice(0,previous.length),previous,'sent prefix stays append-only');previous=structuredClone(body.messages);
    const v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}'),s=work(body);
    const send=(name,args)=>tool(res,name,args,`exploration-${kind}-${round}-${step}-${Date.now()}`);
    const check=(script,purpose='exploration')=>send('run_project_check',{resource_id:resource.id,script,purpose,timeout:30});
    if(kind===1){
     if(round===2){
      assert.ok(body.messages.some(m=>String(m.content).includes('[working-summary]')&&String(m.content).includes('SLIMMING_ROUTE_BLOCKED')));
      if(step++===0){check('assert 2+2==4');}
      else{verifyReceipt(v);assert.equal(v.ok,true);assert.equal(Object.keys(s.issues).length,0);say(res,'第二轮沿用工作摘要；只核对新边界，原探索失败仍保留，没有重复创建环境或继续修探针。');}
     }else switch(step++){
      case 0:assert.match(body.messages[0].content,/可以结束该验证路线/);check('raise ModuleNotFoundError("slimming_fixture_dependency_missing")');break;
      case 1:{verifyReceipt(v);assert.equal(v.ok,false);assert.equal(Object.keys(s.issues).length,0);assert.equal(Object.keys(s.pending).length,0);processId=v.process.id;const {tool:name,...args}=v.readOutput;send(name,{...args,query:'slimming_fixture_dependency_missing'});break;}
      case 2:assert.equal(v.ok,true,JSON.stringify(v));assert.ok(v.matches.some(x=>x.text.includes('slimming_fixture_dependency_missing')));send('record_working_summary',{summary:'SLIMMING_ROUTE_BLOCKED：依赖缺失，这条验证路线受阻；未验证范围保留。已读取原日志，无需重复探针或新建环境。',sources:['action:'+receipts[0].actionId],contracts:[{input:'原加法接口',expected:'当前未验证，不得声称通过'}]});break;
      default:assert.equal(v.ok,true);assert.ok(!v.summary&&!v.contracts);assert.ok(body.messages.some(m=>String(m.content).includes('[working-summary]')&&String(m.content).includes('SLIMMING_ROUTE_BLOCKED')));say(res,'探查依赖不可用，已定点读取原日志。结束这条验证路线，保留未验证范围；本轮已结束，没有把探索失败变成交付待办。');
     }
    }else if(kind===2){switch(step++){
     case 0:send('run_project_check',{resource_id:resource.id,script:flip,purpose:'acceptance',timeout:30,environment_id:'new'});break;
     case 1:verifyReceipt(v);assert.equal(v.ok,false);assert.ok(v.process.environmentId);send('run_project_check',{resource_id:resource.id,script:flip,purpose:'exploration',timeout:30,environment_id:v.process.environmentId});break;
     default:verifyReceipt(v);assert.equal(v.ok,true);assert.ok(Object.values(s.issues).some(x=>x.purpose==='acceptance'&&x.state!=='closed'));say(res,'原验收断言失败仍未解决；同版本探索执行成功不能替代它。本轮结束，未声明验收通过。');
    }}else if(kind===3){
     if(step++===0)check('raise ModuleNotFoundError("required_test_unavailable")');
     else{verifyReceipt(v);assert.equal(v.ok,false);say(res,'用户必验项尚无有效通过证据。探查用途不会豁免必验要求，本轮结束并保留缺项。');}
    }else if(kind===4){switch(step++){
     case 0:check(probe,'acceptance');break;
     case 1:verifyReceipt(v);assert.equal(v.ok,false);send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
     case 2:fs.appendFileSync(file,'# HUMAN_CONCURRENT_EDIT\n');send('edit_project_file',{resource_id:resource.id,relative_path:'api.py',expected_revision:v.revision,old_text:'return a-b',new_text:'return a+b'});break;
     case 3:assert.equal(v.code,'revision_conflict');send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
     case 4:assert.match(v.text,/HUMAN_CONCURRENT_EDIT/);send('edit_project_file',{resource_id:resource.id,relative_path:'api.py',expected_revision:v.revision,old_text:'return a-b',new_text:'return a+b'});break;
     case 5:assert.equal(v.ok,true);check(probe,'acceptance');break;
     default:verifyReceipt(v);assert.equal(v.ok,true);assert.equal(Object.keys(s.issues).length,0);say(res,'原业务断言失败已保留，重读后局部修复并复验通过；用户并发修改保留。');
    }}else{switch(step++){
     case 0:check('print("STEP FAILED: no functional assertion was checked")');break;
     case 1:verifyReceipt(v);assert.equal(v.ok,true);assert.equal(v.diagnostics.testReport.requirementAcceptance,'not_inferred');assert.equal(v.diagnostics.testReport.state,'not_reported');assert.match(JSON.stringify(v.diagnostics),/STEP FAILED/);check('from pathlib import Path\nPath("api.py").write_text("UNAUTHORIZED")');break;
     default:verifyReceipt(v);assert.equal(v.ok,false);assert.match(fs.readFileSync(file,'utf8'),/return a-b/);assert.equal(Object.keys(s.issues).length,0);say(res,'打印退出0不代表功能通过；探针向源码写入被隔离拦截，用户文件保持完整。原失败可查，本轮结束。');
    }}
   }catch(error){faults.push(error.stack);say(res,'专项断言失败，现场保留。');}
   return true;
  });
  try{
   for(round=1;round<=(kind===1?2:1);round++){
    step=0;
    await post(route+'/send',{text:round===1?title+'：按实际回执报告结果，保留用户内容。':'继续上一轮同一个任务：沿用受阻路线和原摘要，只检查新边界。'});
    await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,180000);
    assert.deepEqual(faults,[]);const p=await get(route+'/progress');assert.equal(p.runtime.state,'completed',JSON.stringify(p));completions.push(p.completion);
    if(kind===1||kind===4||kind===5)assert.equal(p.completion.pending.length,0,JSON.stringify(p.completion));
    else assert.ok(p.completion.pending.length>0,JSON.stringify(p.completion));
    if(kind===1||kind===5)assert.ok(!p.completion.label.includes('验收条件满足'));
    if(kind===3)assert.ok(p.completion.pending.some(x=>x.kind==='requirement'));
   }
   if(kind===4)assert.match(fs.readFileSync(file,'utf8'),/HUMAN_CONCURRENT_EDIT/);
   assert.match(fs.readFileSync(file,'utf8'),/USER_NOTE/);
   const events=fs.readFileSync(path.join(out,'data/runs',thread.id,'events.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
   assert.equal(events.filter(e=>e.act==='context_compaction').length,0);
   assert.equal(events.filter(e=>e.act==='execution_continuation'||e.act==='delivery_gaps').length,0);
   assert.equal(events.filter(e=>e.act==='action'&&e.state==='running'&&e.tool==='create_subtask').length,0);
   cases.push({kind,thread:thread.id,workspace:root,requests:bodies.length,completions,receipts});
   fs.writeFileSync(path.join(out,'exploration-slimming-cases.json'),JSON.stringify(cases,null,2));
   passed.push('L0 exploration '+kind+': actual IPC, protected tools, raw evidence and compact model receipts');
  }finally{setFixture(null);}
 }
 await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
 const id=cases[2].thread;await wait(`!!document.querySelector('[data-conversation-id="${id}"] > button')`);
 await js(`document.querySelector('[data-conversation-id="${id}"] > button').click()`);
 await wait("document.querySelector('.completion-summary')?.innerText.includes('必须保留原加法接口')");
 await wait("document.querySelector('.conversation-timeline')?.innerText.includes('用户必验项尚无有效通过证据')");
 fs.writeFileSync(path.join(out,'required-pending.txt'),await js("document.querySelector('.completion-summary').innerText"));
 await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
 fs.writeFileSync(path.join(out,'exploration-slimming.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
 assert.equal(win.isVisible(),false);
};
