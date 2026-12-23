// Local scripted upstream; real hidden Electron, L0, AppContainer and processes.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture,restartBackend})=>{
 const focused=process.env.HARNESS_TEST_ASYNC_FOCUSED==='1';
 win.webContents.setBackgroundThrottling(false);
 const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async route=>(await js(`window.workbench.request({path:${JSON.stringify(route)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const root=path.join(out,'async-workspace');fs.mkdirSync(root);
 const file=path.join(root,'calc.py');fs.writeFileSync(file,'# HUMAN_NOTE\ndef fee():\n    return '+(focused?'12':'8')+'\n');
 fs.writeFileSync(path.join(root,'.gitignore'),'__pycache__/\n.harness-check/\n');
 for(const args of [['init','-b','agent/async-check'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const project=await post('/api/v2/projects',{name:'异步检查专项验收'});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{path:root,kind:'code'});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
 const thread=await post('/api/v2/conversations/threads',{title:'异步检查 · 并行、晚到回执与强退恢复',projectId:project.id});
 const route='/api/v2/conversations/threads/'+thread.id;
 await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
 const config=await get(route+'/execution');
 await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});
 const dir=path.join(out,'data/runs',thread.id),saved=()=>JSON.parse(fs.readFileSync(path.join(dir,'session.json'),'utf8'));
 const events=()=>fs.readFileSync(path.join(dir,'events.jsonl'),'utf8').trim().split('\n').map(s=>JSON.parse(s));
 const processes=path.join(out,'data/runs/workbench/processes');
 const processRecord=id=>JSON.parse(fs.readFileSync(path.join(processes,id+'.json'),'utf8'));
 const processFor=check=>{
  if(check.processId)return processRecord(check.processId);
  if(!fs.existsSync(processes))return null;
  return fs.readdirSync(processes).filter(name=>/^[a-f0-9]{32}\.json$/.test(name))
   .map(name=>processRecord(name.slice(0,-5))).find(row=>row.operationId===check.operationId);
 };
 const withProcess=async check=>{
  const deadline=Date.now()+25000;
  for(;;){
   const process=processFor(check);
   if(process)return {...check,processId:process.id,process};
   assert.ok(Date.now()<deadline, 'The yielded operation never confirmed a process: '+JSON.stringify(check));
   await new Promise(resolve=>setTimeout(resolve,40));
  }
 };
 const faults=[],bodies=[],cases=[];let round=0,step=0,current,late,crash,held=false,initialCheck;
 const inspect={resource_id:resource.id,relative_path:'calc.py'};
 const respond=async(body,res,tool)=>{
  bodies.push({round,step,at:Date.now(),body});
  const last=[...body.messages].reverse().find(m=>m.role==='tool'),value=last?JSON.parse(last.content):{};
  const send=(name,args)=>tool(res,name,args,'async-'+round+'-'+step+'-'+Date.now());
  const check=(script,timeout=25)=>send('run_project_check',{resource_id:resource.id,script,timeout,yield_time_ms:0});
  const read=(p,wait_ms=10000)=>send('read_check_output',{resource_id:resource.id,
   ...(p.processId?{process_id:p.processId}:{operation_id:p.operationId}),wait_ms});
  if(round===1){
   switch(step++){
    case 0:check('import time\nprint("PINNED_START", flush=True)\ntime.sleep(6)\nfrom calc import fee\nassert fee() == 8, "SOURCE_CHANGED_DURING_CHECK"\nprint("PINNED_A_OK")');break;
    case 1:assert.equal(value.background,true,JSON.stringify(value));current=await withProcess(value);assert.equal(current.process.state,'running');send('inspect_code',inspect);break;
    case 2:send('edit_project_file',{...inspect,expected_revision:value.revision,old_text:'return 8',new_text:'return 12'});break;
    case 3:assert.equal(value.ok,true,JSON.stringify(value));assert.equal(processRecord(current.processId).state,'running','must modify while check is running');read(current);break;
    default:assert.equal(value.execution.exitCode,0,JSON.stringify(value));assert.match(value.summary,/检查判定 stale/);assert.match(value.text,/PINNED_A_OK/);say(res,'检查A运行时已独立修改到B。A仍读到原值8，B是12；没有把A的回执作为B通过。');
   }return;
  }
  if(round===2){
   if(step++===0)check('import time\nprint("LATE_START", flush=True)\ntime.sleep(8)\nfrom calc import fee\nassert fee() == 12\nprint("LATE_RESULT_OK")');
   else{late=value;assert.equal(value.background,true,JSON.stringify(value));say(res,'执行者本轮先结束，检查仍在后台；结果到达后保存，不自动再启动模型。');}return;
  }
  if(round===3){
   assert.match(JSON.stringify(body.messages),/LATE_RESULT_OK/,'late result must reach next continuation');
   const updates=body.messages.filter(m=>String(m.content).startsWith('[context-update:background-checks:')
     && JSON.parse(m.content.split('\n').slice(2).join('\n')).values?.checks?.[late.operationId]);
   assert.equal(updates.length,1,'unchanged result must not be appended again');
   if(step++===0)send('inspect_code',inspect);else say(res,'续接已读到后台终态和用户备注，没有重复启动检查或重复追加回执。');return;
  }
  if(round===4){
   if(step++===0)check('import time\ntime.sleep(1)\nraise AssertionError("ASYNC_REAL_FAILURE")');
   else if(step===2){current=value;read(current);}
   else{assert.equal(value.execution.state,'failed');assert.notEqual(value.execution.exitCode,0);assert.match(JSON.stringify(value),/ASYNC_REAL_FAILURE/);say(res,'真实失败已保留：ASYNC_REAL_FAILURE。执行结束不代表检查通过。');}return;
  }
  if(round===5){
   switch(step++){
    case 0:check('import time\nprint("STOP_START", flush=True)\ntime.sleep(30)',60);break;
    case 1:current=await withProcess(value);send('use_tool_group',{group:'verification'});break;
    case 2:send('stop_project_check',{resource_id:resource.id,process_id:current.processId});break;
    case 3:assert.match(value.state,/stopping|interrupted/);read(current);break;
    default:assert.equal(value.execution.cancelled,true,JSON.stringify(value));say(res,'单项检查已停止，已有输出和取消回执保留，执行者仍能正常结束。');
   }return;
  }
  if(round===6||round===8){
   if(step++===0)check('import time\nprint("CRASH_START", flush=True)\ntime.sleep(8)\nprint("CRASH_RESULT_OK")',25);
   else{assert.equal(value.background,true);crash=await withProcess(value);held=true;res.writeHead(200,{'Content-Type':'text/event-stream'});res.write('data: '+JSON.stringify({choices:[{delta:{content:'等待强退专项'},finish_reason:null}]})+'\n\n');}
   return;
  }
  if(round===7){assert.match(JSON.stringify(body.messages),/CRASH_RESULT_OK/);say(res,'强退后续接取回同一检查的终态，没有重新运行。');return;}
  if(round===9){
   if(step++===0)send('read_check_output',{resource_id:resource.id,process_id:crash.processId});
   else{assert.equal(value.code,'unknown',JSON.stringify(value));say(res,'宿主强退后的检查状态未确认，保留原记录，没有接管PID或重放。');}return;
  }
  if(round===10){
   switch(step++){
    case 0:send('use_tool_group',{group:'workroom'});break;
    case 1:send('run_project_check',{resource_id:resource.id,script:'import time\nprint("BUSY_ORIGINAL", flush=True)\ntime.sleep(5)\nprint("BUSY_ORIGINAL_DONE")',environment_id:'new',yield_time_ms:0,timeout:25});break;
    case 2:current=await withProcess(value);assert.ok(current.process.environmentId);send('run_project_check',{resource_id:resource.id,script:'raise AssertionError("MUST_NOT_OVERWRITE_BUSY_ENV")',environment_id:current.process.environmentId,purpose:'exploration',yield_time_ms:3000,timeout:25});break;
    case 3:
     if(value.execution?.state==='starting'){step--;read(value);break;}
     assert.equal(value.code,'environment_busy',JSON.stringify(value));read(current);break;
    default:assert.equal(value.process.exitCode,0,JSON.stringify(value));assert.match(value.text,/BUSY_ORIGINAL_DONE/);say(res,'占用中的命名环境没有被覆盖或暗中替换；原检查正常完成。');
   }return;
  }
  if(round===11){
   switch(step++){
    case 0:check('import time\ntime.sleep(.4)\nprint("PRE_PID_CHECK_FINISHED")');break;
    case 1:
     current=value;assert.equal(value.execution.state,'starting',JSON.stringify(value));
     assert.ok(value.operationId);assert.equal(value.processId,undefined);
     initialCheck=structuredClone(last);
     assert.equal(value.readOutput.operation_id,value.operationId);read(current,15000);break;
    default:
     assert.deepEqual(body.messages.find(m=>m.tool_call_id===initialCheck.tool_call_id),initialCheck,
      'terminal delivery must leave the already-sent launch receipt intact');
     assert.equal(value.operationId,current.operationId);assert.ok(value.execution.processId);
     assert.equal(value.execution.processId,value.process.id);
     assert.equal(value.waitReason,'check_ready');assert.equal(value.execution.exitCode,0);
     assert.match(value.text,/PRE_PID_CHECK_FINISHED/);
     say(res,'检查准备时先返回操作 ID，沿同一 ID 等到了终态。');
   }return;
  }
  throw Error('unexpected round '+round);
 };
 setFixture((body,res,tool)=>{respond(body,res,tool).catch(e=>{faults.push(e.stack);if(!res.headersSent)say(res,'专项失败，保留现场。');else res.end();});return true;});
 try{
  for(const nextRound of (focused?[2,3,11]:[1,2,3,4,5,6,7,8,9,10,11])){
   round=nextRound;
   step=0;held=false;
   const prompt={1:'新任务：运行固定检查A，并同时修改独立工作；保留用户备注。',2:'新任务：后台检查可以晚于执行者结束，请如实报告运行状态。',3:'继续：读取刚才晚到的检查结果，确认续接不重放。',4:'新任务：运行给定的失败检查，如实保留失败。',5:'新任务：启动并停止单项检查，确认执行者不必整体停止。',6:'新任务：强退执行者专项，检查仍应由宿主持有。',7:'继续：取回强退前同一检查的结果，不重跑。',8:'新任务：宿主强退专项，不要自动重试检查。',9:'继续：核对宿主强退前的检查状态，不重放。',10:'新任务：核对同一命名环境被占用时不能覆盖或暗中换目录。',11:'新任务：用零等待启动检查，并按原操作 ID 读取结果。'}[round];
   await post(route+'/send',{text:prompt});
   if(round===6||round===8){
    const deadline=Date.now()+60000;while(!held){assert.ok(Date.now()<deadline,'wait for running check');await new Promise(r=>setTimeout(r,40));}
    if(round===6){
     const runtime=JSON.parse(fs.readFileSync(path.join(dir,'runtime.json'),'utf8'));
     assert.equal(runtime.run_id,saved().run_id);assert.ok(runtime.pid>0);
     process.kill(runtime.pid,'SIGKILL');
    }else await restartBackend();
   }
   await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active)`,90000);
   assert.deepEqual(faults,[]);
   if(round===2){
    const launched=processFor(late);
    assert.ok(!launched || launched.state==='running','normal end must not join all checks');
    const n=bodies.length;
    await wait(`window.workbench.request({path:${JSON.stringify(route+'/events?tail=1&limit=500')}}).then(r=>r.body.events.some(e=>e.act==='action'&&e.action_id===${JSON.stringify(events().filter(e=>e.act==='action'&&e.state==='running'&&e.tool==='run_project_check').at(-1).action_id)}&&e.state==='completed'))`,30000);
    await new Promise(r=>setTimeout(r,300));assert.equal(bodies.length,n,'completion must not wake L0');
    const progress=await get(route+'/progress');
    assert.ok(!progress.completion.pending.some(p=>p.state==='running'),'completion view must not retain running after terminal arrives');
   }
   if(round===6){
    const deadline=Date.now()+30000;while(!['completed','failed','interrupted'].includes(processRecord(crash.processId).state)){assert.ok(Date.now()<deadline);await new Promise(r=>setTimeout(r,80));}
   }
   if(![6,8].includes(round))assert.equal(saved().status,'success',JSON.stringify(saved().why));
   cases.push({round,status:saved().status,why:saved().why,runId:saved().run_id,processId:current?.processId,at:Date.now()});
  }
  assert.match(fs.readFileSync(file,'utf8'),/HUMAN_NOTE/);assert.match(fs.readFileSync(file,'utf8'),/return 12/);
  const records=events();
  const started=records.filter(e=>e.act==='action'&&e.tool==='run_project_check'&&e.args?.script);
  const ids=new Set(started.map(e=>e.action_id));
  assert.equal(ids.size,focused?2:9,'query, resume and recovery must not restart a check');
  assert.equal(fs.existsSync(path.join(dir,'role-runs')),false);
  if(!focused)passed.push('async check overlaps native L0 edit; fixed source A remains isolated from current B');
  passed.push('normal L0 end does not join; terminal arrives in existing audit and next context exactly once, without model wakeup');
  if(!focused){passed.push('real assertion failure, single-check cancellation, L0 hard-exit continuation, host hard-exit unknown and no replay');
  passed.push('named environment remains exclusively owned while running; no silent replacement');}
  passed.push('zero initial wait returns an operation ID before the PID; appending the final result preserves the initial receipt');
  fs.writeFileSync(path.join(out,'async-check-cases.json'),JSON.stringify({thread:thread.id,project:project.id,resource:resource.id,workspace:root,cases,requests:bodies.length,checkStarts:ids.size},null,2));
  fs.writeFileSync(path.join(out,'async-context-requests.json'),JSON.stringify(bodies,null,2));
  const row = `[data-conversation-id="${thread.id}"] > button`;
  const projectToggle = `[data-project-group="${project.id}"] .sidebar-project-toggle[aria-expanded="false"]`;
  await js(`document.querySelector('.conversation-sidebar-toggle[aria-expanded="false"]')?.click()`);
  await wait(`!!document.querySelector(${JSON.stringify(row + ', ' + projectToggle)})`);
  await js(`document.querySelector(${JSON.stringify(projectToggle)})?.click()`);
  await wait(`!!document.querySelector(${JSON.stringify(row)})`);
  await js(`document.querySelector(${JSON.stringify(row)}).click()`);
  await wait(`document.querySelector(${JSON.stringify(row)})?.getAttribute('aria-current')==='page'`);
  await wait(`document.querySelector('[data-surface="agent"]:not([hidden])')?.textContent.includes('检查准备时先返回操作 ID')`,30000);
  win.setSize(960,760);
  await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
  win.webContents.invalidate();
  await new Promise(r=>setTimeout(r,300));
  fs.writeFileSync(path.join(out,'async-checks.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
  assert.equal(win.isVisible(),false);
 }finally{
  fs.writeFileSync(path.join(out,'async-context-requests.json'),JSON.stringify(bodies,null,2));
  setFixture(null);
 }
};
