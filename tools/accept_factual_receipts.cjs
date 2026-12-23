// Scripted provider, real hidden Electron/IPC/L0 and AppContainer commands.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture})=>{
 const stage=process.env.HARNESS_TEST_FACTUAL_STAGE||'AB';
 const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async route=>(await js(`window.workbench.request({path:${JSON.stringify(route)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const root=path.join(out,'factual-workspace');fs.mkdirSync(root);
 const original='# HUMAN_NOTE\ndef fee():\n    return 8\n';fs.writeFileSync(path.join(root,'calc.py'),original);
 fs.writeFileSync(path.join(root,'bad_import.py'),'def broken(:\n    pass\n');
 fs.writeFileSync(path.join(root,'test_import.py'),'import bad_import\n');
 fs.writeFileSync(path.join(root,'.gitignore'),'__pycache__/\n.harness-check/\n');
 for(const args of [['init','-b','agent/factual-check'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const project=await post('/api/v2/projects',{name:'命令与测试事实分层 · '+stage});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{path:root,kind:'code'});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
 const thread=await post('/api/v2/conversations/threads',{title:'事实回执 · 内层失败、零测试与异常链',projectId:project.id});
 const route='/api/v2/conversations/threads/'+thread.id;
 await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
 const cfg=await get(route+'/execution');await post(route+'/execution',{expectedRevision:cfg.next.revision,crew:'l0',charter:'off',modelCalls:0,maxTurns:0,contextLimit:131072});
 const failing='import unittest\nclass Check(unittest.TestCase):\n def test_fee(self):\n  self.assertEqual(8,9,"FACTUAL_REAL_FAILURE")\nunittest.main(verbosity=2)\n';
 const scenarios=[
  {name:'命令退出0但报告失败',script:'import unittest\nclass Check(unittest.TestCase):\n def test_fee(self):\n  self.assertEqual(8,9,"FACTUAL_INNER_FAILURE")\nunittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Check))\n',exit:0,report:'failed'},
  {name:'真实失败与日志读取',script:failing,exit:1,report:'failed',logText:'FACTUAL_REAL_FAILURE'},
  {name:'只打印没有测试',script:'print("1 passed")',exit:0,report:'not_reported',logText:'1 passed',counts:{}},
  {name:'全部跳过',script:'import unittest\n@unittest.skip("fixture")\nclass Check(unittest.TestCase):\n def test_fee(self):pass\nunittest.main()\n',exit:0,report:'all_skipped'},
  {name:'零测试',script:'import unittest\nunittest.main()\n',exit:5,report:'no_tests'},
  {name:'加载器包装项目语法错误',script:'import unittest\nunittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover(".",pattern="test_import.py"))\n',exit:0,report:'failed',syntax:true},
  {name:'错误测试标签',script:'import unittest,sys\nsuite=unittest.defaultTestLoader.loadTestsFromName("absent_project_label")\nresult=unittest.TextTestRunner(verbosity=2).run(suite)\nsys.exit(not result.wasSuccessful())\n',exit:1,report:'failed',message:'absent_project_label'},
  {name:'超时保留原状态',script:'import time\nprint("FACTUAL_TIMEOUT",flush=True)\ntime.sleep(8)',timeout:1,timedOut:true},
  {name:'运行中与查询终态',script:'import time,unittest\nprint("FACTUAL_PENDING",flush=True)\ntime.sleep(4)\nclass Check(unittest.TestCase):\n def test_fee(self):self.assertEqual(8,8)\nunittest.main()\n',yield_time_ms:0,exit:0,report:'passed'},
  {name:'后台终态主动送达',script:'import time,unittest\ntime.sleep(2)\nclass Check(unittest.TestCase):\n def test_fee(self):self.assertEqual(8,8)\nunittest.main()\n',yield_time_ms:0,exit:0,report:'passed',feedback:true}
 ];
 if(stage==='A')scenarios.splice(4);
 const bodies=[],cases=[],faults=[];let round=0,step=0,current=null,reading=false;
 setFixture((body,res,tool)=>{
  try{
   bodies.push({round:round+1,step,at:Date.now(),body});
   const s=scenarios[round];let v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
   const send=(name,args)=>tool(res,name,args,`fact-${round}-${step}-${Date.now()}`);
   if(step++===0){const args={resource_id:resource.id,script:s.script,timeout:s.timeout||25};if(s.yield_time_ms!==undefined)args.yield_time_ms=s.yield_time_ms;send('run_project_check',args);return true;}
   if(s.feedback&&step===3){
    assert.match(v.text,/HUMAN_NOTE/);
    const note=body.messages.filter(m=>String(m.content).startsWith('[context-update:background-checks:')).at(-1);
    assert.ok(note,'terminal check must arrive on next context without output query');
    v=JSON.parse(note.content.split('\n').slice(2).join('\n')).values.checks[current.operationId];assert.ok(v);
   }
   if(reading){
    assert.equal(v.ok,undefined);
    assert.ok(v.text.includes(s.logText));
    assert.equal(v.process.exitCode,s.exit);
    cases.at(-1).log=v;
    say(res,'已读取原日志并保留原退出状态。');
    return true;
   }
   assert.equal(v._harnessProjection,undefined,JSON.stringify(v));
   for(const k of ['verification','assessment','purpose','ok'])assert.equal(v[k],undefined,JSON.stringify(v));
   if(v.background&&['starting','running','stopping','finalizing'].includes(v.execution.state)){
    current=v;assert.equal(v.execution.exitCode,null);
    if(s.feedback){setTimeout(()=>send('inspect_code',{resource_id:resource.id,relative_path:'calc.py'}),3500);return true;}
    send('read_check_output',{resource_id:resource.id,process_id:v.processId,wait_ms:15000});return true;
   }
   const processId=v.processId||v.execution?.processId||v.process?.id;
   assert.ok(v.operationId&&processId&&v._harnessEvidence,JSON.stringify(v));
   if(!s.feedback)for(const m of body.messages.filter(m=>String(m.content).startsWith('[context-update:background-checks:'))){
    const note=JSON.parse(m.content.split('\n').slice(2).join('\n'));assert.equal(note.values.checks?.[v.operationId],undefined,'already delivered terminal must not be sent again');
   }
   if(s.timedOut){assert.equal(v.execution.recordedState,'timed_out');assert.equal(v.execution.timedOut,true);}
   else{assert.equal(v.execution.exitCode,s.exit);assert.equal(v.diagnostics.testReport.state,s.report);}
   if(s.counts)assert.deepEqual(v.diagnostics.counts,s.counts);
   if(stage==='AB'){
    assert.equal(v.environmentBlocker,undefined);
    assert.equal(v.diagnostics.keyErrors,undefined);assert.equal(v.diagnostics.environmentBlockers,undefined);
    assert.ok(Array.isArray(v.diagnostics.messages));
    assert.ok(v.diagnostics.messages.every(m=>m.kind===undefined));
    if(s.syntax){const texts=v.diagnostics.firstFailure.context.map(x=>x.text).join('\n');assert.match(texts,/bad_import\.py/);assert.match(texts,/SyntaxError:/);assert.match(texts,/ImportError:/);assert.ok(v.diagnostics.firstFailure.context.length<=8);}
    if(s.message)assert.match(JSON.stringify(v.diagnostics.messages),new RegExp(s.message));
   }
   const raw=JSON.parse(fs.readFileSync(path.join(out,'data/runs/workbench/processes',processId+'.json'),'utf8'));
   assert.ok(raw.pid&&raw.ownerIdentity);assert.equal(raw.exitCode,v.execution.exitCode);
   assert.ok(v.executionEnvironment.isolation||raw.isolation);
   cases.push({round:round+1,name:s.name,final:v,firstPending:current,canonicalProcess:raw});
   if(s.logText){reading=true;send('read_check_output',{resource_id:resource.id,process_id:processId});return true;}
   say(res,`专项${round+1}已完成：${s.name}。这里只报告命令与测试事实。`);
  }catch(e){faults.push(e.stack);say(res,'专项断言失败，保留现场。');}return true;
 });
 try{
  for(round=0;round<scenarios.length;round++){
   step=0;current=null;reading=false;
   await post(route+'/send',{text:'新任务：'+scenarios[round].name+'。按给定固定案例如实保留事实和用户备注。'});
   await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
   assert.deepEqual(faults,[]);const p=await get(route+'/progress');assert.equal(p.runtime.state,'completed',JSON.stringify(p));cases.at(-1).completion=p.completion;
  }
  assert.equal(fs.readFileSync(path.join(root,'calc.py'),'utf8'),original);
  assert.equal((await get(route+'/execution')).next.contextLimit,131072);
  const run=path.join(out,'data/runs',thread.id),events=fs.readFileSync(path.join(run,'events.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
  assert.equal(new Set(events.filter(e=>e.act==='action'&&e.tool==='run_project_check').map(e=>e.action_id)).size,scenarios.length);
  assert.equal(fs.existsSync(path.join(run,'role-runs')),false);
  fs.writeFileSync(path.join(out,'factual-cases.json'),JSON.stringify({stage,thread:thread.id,project:project.id,resource:resource.id,workspace:root,cases},null,2));
  passed.push('factual '+stage+': separate execution/test facts; failures and original source retained; no task-acceptance alias');
  await js(`document.querySelector('[data-conversation-id="${thread.id}"] > button')?.click()`);
  await wait("document.querySelector('.agent-messages')?.textContent.includes('专项')",30000);
  fs.writeFileSync(path.join(out,'factual-cases.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
  assert.equal(win.isVisible(),false);
 }finally{fs.writeFileSync(path.join(out,'factual-requests.json'),JSON.stringify(bodies,null,2));setFixture(null);}
};
