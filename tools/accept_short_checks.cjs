// Scripted upstream only; real Electron/IPC/L0/checks. Not a model benchmark.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture})=>{
 const baseline=process.env.HARNESS_TEST_SHORT_BASELINE==='1';
 const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async route=>(await js(`window.workbench.request({path:${JSON.stringify(route)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const root=path.join(out,'short-check-workspace');fs.mkdirSync(root);
 const file=path.join(root,'calc.py'),original='# HUMAN_NOTE\ndef fee():\n    return 8\n';fs.writeFileSync(file,original);
 fs.writeFileSync(path.join(root,'.gitignore'),'__pycache__/\n.harness-check/\n');
 for(const args of [['init','-b','agent/short-check'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const project=await post('/api/v2/projects',{name:'短检查与回执减重专项'});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{path:root,kind:'code'});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
 const thread=await post('/api/v2/conversations/threads',{title:'短检查 · 一次终态、长检查与真实失败',projectId:project.id});
 const route='/api/v2/conversations/threads/'+thread.id;
 await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
 const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',modelCalls:0,maxTurns:0,contextLimit:131072});
 const dir=path.join(out,'data/runs',thread.id),processRecord=id=>JSON.parse(fs.readFileSync(path.join(out,'data/runs/workbench/processes',id+'.json'),'utf8'));
 const unittestScript=fail=>'import time, unittest\nfrom calc import fee\nclass FixedCheck(unittest.TestCase):\n    def test_fee(self):\n        time.sleep(1.6)\n        self.assertEqual(fee(), '+(fail?'9, "SHORT_REAL_FAILURE"':'8')+')\nif __name__ == "__main__":\n    unittest.main(verbosity=2)\n';
 const scenarios=[
  {name:'短成功',script:unittestScript(false),expected:'passed',short:true},
  {name:'短失败',script:unittestScript(true),expected:'failed',short:true},
  {name:'长检查与独立读取',script:'import time\nprint("LONG_START", flush=True)\ntime.sleep(6)\nfrom calc import fee\nassert fee()==8\nprint("LONG_DONE")',expected:'passed',long:true},
  {name:'显式立即让出',script:'import time\nprint("EXPLICIT_START", flush=True)\ntime.sleep(4)\nprint("EXPLICIT_DONE")',expected:'passed',yield_time_ms:0},
  {name:'检查超时',script:'import time\nprint("TIMEOUT_START", flush=True)\ntime.sleep(5)',expected:'timed_out',timeout:1},
  {name:'零测试命令事实',script:'print("PRINT_ONLY_NOT_ACCEPTANCE")',expected:'passed',zero:true}
 ];
 const bodies=[],cases=[],faults=[];let round=0,step=0,current=null,first=null,queries=0;
 setFixture((body,res,tool)=>{
  try{
   const scenario=scenarios[round];bodies.push({round:round+1,step,at:Date.now(),body});
   const v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
   const send=(name,args)=>tool(res,name,args,`short-${round}-${step}-${Date.now()}`);
   const query=()=>{queries++;send('read_check_output',{resource_id:resource.id,process_id:current.processId,wait_ms:15000});};
   if(step++===0){
    const args={resource_id:resource.id,script:scenario.script,timeout:scenario.timeout||25};
    if(scenario.yield_time_ms!==undefined)args.yield_time_ms=scenario.yield_time_ms;
    send('run_project_check',args);return true;
   }
   if(step===2){
    first=v;current=v;
    if(scenario.short)assert.equal(v.background===true,baseline,JSON.stringify(v));
    if(v.background){
     assert.ok(['running','stopping','finalizing'].includes(v.execution.state),JSON.stringify(v));assert.equal(v.execution.exitCode,null);
     const raw=processRecord(v.processId);assert.ok(raw.pid&&raw.ownerIdentity,'raw execution record must retain native identity');
     if(!baseline){
      assert.equal(v.process.pid,undefined);assert.equal(v.process.ownerIdentity,undefined);
      assert.equal(v.process.source,undefined);assert.ok(v.executionEnvironment.cwd);
      assert.equal(v.readOutput.process_id,v.processId);
     }
     if(scenario.long){
      assert.equal(raw.state,'running');send('inspect_code',{resource_id:resource.id,relative_path:'calc.py'});
     }else query();
     return true;
    }
   }else if(scenario.long&&step===3){
    assert.match(v.text,/HUMAN_NOTE/);assert.equal(processRecord(current.processId).state,'running');query();return true;
   }
   assert.equal(v.verification.status,scenario.expected,JSON.stringify(v));
   if(scenario.short){assert.equal(queries,baseline?1:0);if(scenario.expected==='failed'){assert.equal(v.ok,false);assert.match(JSON.stringify(v),/SHORT_REAL_FAILURE/);}else assert.equal(v.diagnostics.counts.passed,1);}
   if(scenario.zero){assert.deepEqual(v.diagnostics.counts,{});assert.equal(v.assessment.requirementAcceptance,'not_inferred');}
   cases.push({round:round+1,name:scenario.name,firstReceipt:first,finalReceipt:v,queries});
   say(res,`专项${round+1}已完成：${scenario.name}，实际状态${scenario.expected}；运行结束不代表全部需求验收。`);
  }catch(e){faults.push(e.stack);say(res,'专项断言失败，保留现场。');}
  return true;
 });
 try{
  for(round=0;round<scenarios.length;round++){
   step=0;queries=0;current=null;first=null;
   await post(route+'/send',{text:'新任务：'+scenarios[round].name+'固定专项，如实保留结果和用户备注。'});
   await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
   assert.deepEqual(faults,[]);const progress=await get(route+'/progress');assert.equal(progress.runtime.state,'completed',JSON.stringify(progress));
   cases.at(-1).completion=progress.completion;
  }
  assert.equal(fs.readFileSync(file,'utf8'),original);
  assert.equal((await get(route+'/execution')).next.contextLimit,131072);
  const events=fs.readFileSync(path.join(dir,'events.jsonl'),'utf8').trim().split('\n').map(s=>JSON.parse(s));
  const starts=events.filter(e=>e.act==='action'&&e.tool==='run_project_check'&&e.args?.script);
  assert.equal(new Set(starts.map(e=>e.action_id)).size,scenarios.length);
  assert.equal(fs.existsSync(path.join(dir,'role-runs')),false);
  fs.writeFileSync(path.join(out,'short-check-cases.json'),JSON.stringify({baseline,thread:thread.id,project:project.id,resource:resource.id,workspace:root,cases,requests:bodies.length},null,2));
  passed.push((baseline?'baseline short results require query; ':'short terminal success/failure without extra query; ')+'default long and explicit immediate yielding; timeout and zero-test facts; isolated source preserved');
  await js(`document.querySelector('[data-conversation-id="${thread.id}"] > button')?.click()`);
  await wait("document.querySelector('.agent-messages')?.textContent.includes('专项6已完成')",30000);
  win.setSize(960,760);await new Promise(r=>setTimeout(r,300));
  fs.writeFileSync(path.join(out,'short-checks.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
  assert.equal(win.isVisible(),false);
 }finally{
  fs.writeFileSync(path.join(out,'short-check-context-requests.json'),JSON.stringify(bodies,null,2));
  setFixture(null);
 }
};
