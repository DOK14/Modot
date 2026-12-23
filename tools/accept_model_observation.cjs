// Real hidden Electron -> IPC -> owned backend -> Provider and actual tools.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict'),zlib=require('node:zlib');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture,restartBackend})=>{
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const events=dir=>fs.readFileSync(path.join(dir,'events.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
 const rows=dir=>fs.readdirSync(path.join(dir,'model-responses')).filter(n=>n.endsWith('.json')&&!n.startsWith('quota-')).map(n=>JSON.parse(fs.readFileSync(path.join(dir,'model-responses',n),'utf8')));
 const finish=async route=>wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
 const root=path.join(out,'observation-project');fs.mkdirSync(root);
 fs.writeFileSync(path.join(root,'api.py'),'# KEEP_HUMAN_NOTE\ndef public_api(x):\n    return x\n');
 for(const args of [['init','-b','agent/response-observation'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const original=fs.readFileSync(path.join(root,'api.py'));
 const project=await post('/api/v2/projects',{name:'模型响应链路专项 · 仅观测'});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
 const create=async title=>{
  const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title});
  const route='/api/v2/conversations/threads/'+thread.id;
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});
  return {thread,route,dir:path.join(out,'data/runs',thread.id)};
 };
 const wire=[],faults=[],cases=[];let mode='paired',step=0,tag='on',release,background;
 let signal;const inFlight=new Promise(resolve=>{signal=resolve;});
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({id:'observation-response-'+tag+'-'+step,end_turn:false,choices:[{index:0,delta:{content:text,phase:'commentary'},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 setFixture((body,res,tool)=>{try{
  wire.push({mode,tag,step,body:structuredClone(body)});
  if(mode==='kill'){release=res;signal();return true;}
  if(mode==='recover'){say(res,'强退续接完成：原始响应未完成记录仍保留，不重放工具。');return true;}
  if(mode==='ask'){tool(res,'ask_human',{question:'专项问答：请选择验收分支。',options:['保留','继续']},'observation-ask');return true;}
  if(mode==='async'){
   const value=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
   if(step++===0)tool(res,'run_project_check',{resource_id:resource.id,script:'import time\ntime.sleep(1)\nraise AssertionError("OBS_ASYNC_FAILURE")',purpose:'exploration',timeout:30,yield_time_ms:0},'observation-async-start');
   else if(step===2){assert.equal(value.background,true);background=value;tool(res,'read_check_output',{resource_id:resource.id,process_id:value.processId,wait_ms:10000},'observation-async-read');}
   else{assert.equal(value.process.exitCode,1);assert.match(JSON.stringify(value),/OBS_ASYNC_FAILURE/);say(res,'异步检查的真实失败已保留；晚到回执仍属于启动检查的原始响应，不属于查询响应。');}
   return true;
  }
  switch(step++){
   case 0:tool(res,'read_project_resource',{resource_id:resource.id,path:'api.py',offset:0,limit:20},'observation-read');break;
   case 1:tool(res,'run_project_check',{resource_id:resource.id,script:'assert False, "OBS_REAL_FAILURE"',purpose:'exploration',timeout:30},'observation-check');break;
   case 2:tool(res,'observation_unknown_tool',{},'observation-unknown');break;
   default:say(res,'链路专项完成：已读源文件；真实检查失败仍可见，未知工具有记录。本次没有修改用户文件，也没有把失败认作验收通过。');
  }
 }catch(error){faults.push(error.stack);say(res,'专项夹具失败，保留现场。');}return true;});
 try{
  for(const enabled of ['on','off']){
   tag=enabled;step=0;
   if(enabled==='off'){process.env.HARNESS_MODEL_RESPONSE_LOG='0';await restartBackend();}
   const item=await create((enabled==='on'?'01':'02')+' · 响应、Reply、失败工具对账（日志'+enabled+'）');cases.push(item);
   await post(item.route+'/send',{text:'只读 api.py，执行一个用于展示真实失败的探索检查，再报告实际结果。保留 KEEP_HUMAN_NOTE，不修改文件。'});
   await finish(item.route);assert.deepEqual(faults,[]);
   const progress=await get(item.route+'/progress');assert.equal(progress.runtime.state,'completed');
   const trace=events(item.dir),records=rows(item.dir);assert.equal(records.length,4);
   assert.equal(trace.filter(e=>e.act==='tool_missing').length,1);
   assert.equal(trace.filter(e=>e.act==='action'&&e.tool==='run_project_check'&&e.state==='running').length,1);
   for(const r of records){
    assert.equal(r.state,'parsed');assert.ok(r.links.some(e=>e.branch==='run_end'));
    const request=JSON.parse(fs.readFileSync(path.join(item.dir,'context-requests',r.snapshot_id+'.json'),'utf8'));
    assert.equal(request.requestVersion,r.requestVersion);assert.equal(r.runId,trace.find(e=>e.seq===r.requestEventSeq).run_id);
    if(enabled==='on'){assert.equal(r.bodyCapture,'stored');const raw=JSON.parse(zlib.gunzipSync(fs.readFileSync(path.join(item.dir,r.bodyRef))));assert.ok(raw.frames.length);}
    else {assert.equal(r.bodyCapture,'disabled');assert.equal(r.bodyRef,undefined);}
   }
   const check=records.find(r=>r.reply.toolCalls.some(c=>c.id==='observation-check'));
   assert.ok(check.links.some(e=>e.act==='tool'&&e.call_id==='observation-check'));
   assert.ok(check.links.some(e=>e.act==='action'));
   assert.ok(records.find(r=>r.reply.toolCalls.some(c=>c.id==='observation-unknown')).links.some(e=>e.act==='tool_missing'));
   const last=records.find(r=>r.reply.toolCallCount===0);assert.equal(last.signals.end_turn.values[0].value,false);
   assert.equal(last.adapterFields.end_turn,'observed_only');
   item.states=trace.filter(e=>['say','tool','tool_missing','end'].includes(e.act)).map(e=>({act:e.act,tool:e.tool,ok:e.ok,status:e.status,text:e.text}));
  }
  assert.deepEqual(cases[0].states,cases[1].states,'body capture toggle cannot change tools/public output/stop state');
  const wires=wire.filter(r=>r.mode==='paired');assert.deepEqual(wires.find(r=>r.tag==='on').body.tools,wires.find(r=>r.tag==='off').body.tools);
  assert.ok(wires.every(r=>!JSON.stringify(r.body).includes('model-responses')&&!JSON.stringify(r.body).includes('bodyCapture')));
  passed.push('model observation: real read, failed check, unknown tool and final text; identical tools/public outcomes with body capture on/off, schemas unchanged');
  process.env.HARNESS_MODEL_RESPONSE_LOG='1';await restartBackend();mode='ask';
  const ask=await create('03 · 显式提问关联');cases.push(ask);await post(ask.route+'/send',{text:'请用显式提问工具让我选择一个验收分支。'});await finish(ask.route);
  assert.equal((await get(ask.route+'/progress')).runtime.state,'waiting_approval');
  assert.ok(events(ask.dir).some(e=>e.act==='end'&&e.status==='needs_human'));
  assert.ok(rows(ask.dir)[0].links.some(e=>e.branch==='human_question'));
  passed.push('model observation: ask_human reaches the existing waiting branch, linked to original Reply');
  mode='kill';const kill=await create('04 · 响应在途强退与续接');cases.push(kill);
  await post(kill.route+'/send',{text:'读取当前任务说明后只作文字回报，保留旧记录。'});
  await Promise.race([inFlight,new Promise((_,reject)=>setTimeout(()=>reject(Error('no in-flight response')),60000))]);
  const unfinished=rows(kill.dir);assert.equal(unfinished.length,1);assert.equal(unfinished[0].state,'recording');assert.equal(unfinished[0].complete,false);
  mode='recover';await restartBackend();release.destroy();
  await post(kill.route+'/send',{text:'继续原任务，只作文字回报，不重放工具。'});await finish(kill.route);
  const restored=rows(kill.dir);assert.equal(restored.length,2);
  assert.equal(restored.find(r=>r.snapshot_id===unfinished[0].snapshot_id).state,'recording');
  assert.equal(restored.filter(r=>r.state==='parsed').length,1);assert.notEqual(restored[0].snapshot_id,restored[1].snapshot_id);
  assert.equal((await get(kill.route+'/execution')).next.contextLimit,131072);
  assert.deepEqual(fs.readFileSync(path.join(root,'api.py')),original);assert.equal(win.isVisible(),false);
  passed.push('model observation: forced exit preserves unfinished/unknown response; resumed attempt gets a distinct snapshot, no replay and no user-file edit');
  mode='async';step=0;const asyncCase=await create('05 · 异步检查与晚到回执来源');cases.push(asyncCase);
  await post(asyncCase.route+'/send',{text:'启动一个异步探索检查，然后查询原进程的终态；如实回报失败，不修改文件。'});await finish(asyncCase.route);assert.deepEqual(faults,[]);
  const records=rows(asyncCase.dir),trace=events(asyncCase.dir);
  const origin=records.find(r=>r.reply.toolCalls.some(c=>c.id==='observation-async-start'));
  const query=records.find(r=>r.reply.toolCalls.some(c=>c.id==='observation-async-read'));
  const sourceAction=Object.keys(origin.actionCalls).find(a=>origin.actionCalls[a].includes('observation-async-start'));
  const late=trace.find(e=>e.act==='action'&&e.backgroundCheck&&e.action_id===sourceAction);
  assert.ok(late,'background publisher must retain the original action identity');
  assert.equal(late.run_id,origin.runId);assert.equal(late.operationId,background.operationId);
  assert.ok(!query.links.some(e=>e.action_id===sourceAction),'late completion cannot be assigned to the polling response');
  passed.push('model observation: real asynchronous process and separate publisher join to the original response by run/action ID; polling call and operationId remain distinct');
  fs.writeFileSync(path.join(out,'observation-cases.json'),JSON.stringify(cases.map(({thread,dir})=>({id:thread.id,title:thread.title,dir})),null,2));
 }finally{setFixture(null);fs.writeFileSync(path.join(out,'observation-wire.json'),JSON.stringify(wire,null,2));}
 await wait(`!!document.querySelector('[data-conversation-id="${cases[0].thread.id}"] > button')`);await js(`document.querySelector('[data-conversation-id="${cases[0].thread.id}"] > button').click()`);
 fs.writeFileSync(path.join(out,'observation-acceptance.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
};
