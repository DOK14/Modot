// Local scripted upstream; actual L0, scoped tools, AppContainer, checkpoints and IPC.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture})=>{
 win.webContents.setBackgroundThrottling(false);
 const post=async(route,body)=>{const result=await request(route,body);assert.equal(result.status,200,JSON.stringify(result.body));return result.body;};
 const get=async route=>(await js(`window.workbench.request({path:${JSON.stringify(route)}})`)).body;
 const delay=ms=>new Promise(resolve=>setTimeout(resolve,ms));
 const say=(res,text)=>{if(!res.headersSent)res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const currentView=body=>{const message=[...body.messages].reverse().find(m=>m.role==='user'&&typeof m.content==='string'&&m.content.startsWith('[context-update:executor-work:'));return message?JSON.parse(message.content.split('\n').slice(2).join('\n')):null;};
 const cases=[];
 for(let kind=1;kind<=3;kind++){
  const root=path.join(out,'information-'+kind);fs.mkdirSync(root);
  const file=path.join(root,'calc.py');fs.writeFileSync(file,'# USER_COMMENT\ndef fee():\n    return 8\n');
  fs.writeFileSync(path.join(root,'check.py'),'from calc import fee\nassert fee() == 12, "EXPECTED_12"\nprint("CHECK_OK")\n');
  fs.writeFileSync(path.join(root,'other.py'),'raise AssertionError("OTHER_STILL_OPEN")\n');
  fs.writeFileSync(path.join(root,'many.txt'),Array.from({length:30},(_,i)=>`NEEDLE_${i+1} ${'context '.repeat(9)}\n`).join(''));
  fs.writeFileSync(path.join(root,'context.txt'),Array.from({length:3200},(_,i)=>`context ${i} ${'read-only evidence '.repeat(6)}\n`).join(''));
  fs.writeFileSync(path.join(root,'.gitignore'),'__pycache__/\n.harness-check/\n');
  for(const args of [['init','-b','agent/information'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
  const project=await post('/api/v2/projects',{name:'信息质量与压缩验收 '+kind});
  const resource=await post(`/api/v2/projects/${project.id}/resources`,{path:root,kind:'code'});
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
  const title=['','01 · 搜索完整续查与用户改动','02 · 当前结果、历史失败与真实缺项','03 · 压缩、强退与历史续接'][kind];
  const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title});
  const route='/api/v2/conversations/threads/'+thread.id,dir=path.join(out,'data/runs',thread.id);
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:307200});
  const resource_id=resource.id,inspect={resource_id,relative_path:'calc.py'};
  let step=0,phase='search',firstCursor,heldResponse=null,recovering=false,recoveryStep=0,archiveTarget,runtimeArchiveTarget;
  const found=[],faults=[],bodies=[],observed=[];
  const state=()=>JSON.parse(fs.readFileSync(path.join(dir,'session.json'),'utf8'));
  const checkpoints=()=>fs.existsSync(path.join(dir,'context-checkpoints'))?fs.readdirSync(path.join(dir,'context-checkpoints')).filter(f=>f.startsWith('cp-')).map(f=>JSON.parse(fs.readFileSync(path.join(dir,'context-checkpoints',f),'utf8'))):[];
  setFixture((body,res,tool)=>{
   try{
    bodies.push(body);
    const names=new Set(body.tools.map(t=>t.function.name));assert.ok(!names.has('request_scout'));
    assert.ok(!JSON.stringify(body.messages).includes('另一角色 repairing 时'),'native L0 must not inject helper instructions');
    const raw=[...body.messages].reverse().find(m=>m.role==='tool')?.content;
    const value=raw?JSON.parse(raw):{};observed.push({step,phase,recovering,ok:value.ok,code:value.code,view:currentView(body)});
    const send=(name,args,publicText)=>{if(publicText){res.writeHead(200,{'Content-Type':'text/event-stream'});res.write('data: '+JSON.stringify({choices:[{delta:{content:publicText},finish_reason:null}]})+'\n\n');}tool(res,name,args,`information-${kind}-${step}-${Date.now()}`);};
    const check=argv=>send('run_project_check',{resource_id,argv:argv||['python','check.py'],timeout:25});
    const search=cursor=>send('search_project_code',{resource_id,relative_path:'many.txt',query:'NEEDLE_',context_lines:8,limit:7,...(cursor?{cursor}:{})});
    if(kind===1){
     if(step++===0){search();return true;}
     if(phase==='search'){
      assert.equal(value.ok,true,JSON.stringify(value));assert.ok(!value.out_ref);assert.ok(value.fileRevisions['many.txt']);
      found.push(...value.matches.map(m=>m.line));
      if(value.truncated){firstCursor ||= value.nextCursor;assert.ok(value.nextCursor);search(value.nextCursor);}
      else{assert.deepEqual(found,Array.from({length:30},(_,i)=>i+1));fs.appendFileSync(path.join(root,'many.txt'),'# HUMAN_EDIT\n');phase='changed';search(firstCursor);}
     }else{assert.equal(value.code,'search_cursor_stale');assert.match(fs.readFileSync(path.join(root,'many.txt'),'utf8'),/HUMAN_EDIT/);say(res,'30条搜索匹配已完整取回，没有重漏。文件变化后旧续查位置被拒绝，用户新增内容保留。');}
    }else if(kind===2){
     switch(step++){
      case 0:check();break;
      case 1:assert.equal(value.verification.status,'failed');assert.ok(value.diagnostics.firstFailure);check(['python','other.py']);break;
      case 2:assert.equal(value.verification.status,'failed');send('inspect_code',inspect);break;
      case 3:send('edit_project_file',{...inspect,expected_revision:value.revision,old_text:'return 8',new_text:'return 12'});break;
      case 4:assert.equal(value.ok,true);check();break;
      case 5:assert.equal(value.verification.status,'passed');send('read_check_queue',{});break;
      default:{const view=currentView(body);assert.ok(view);const fee=view.checks.filter(c=>c.argv?.includes('check.py'));assert.equal(fee.length,1);assert.equal(fee[0].status,'passed');assert.equal(fee[0].versionRelation,'current');assert.ok(view.history.supersededChecks>0);assert.ok(Object.values(view.issues).some(i=>i.argv?.includes('other.py')&&i.state!=='closed'));assert.ok(Object.values(value.checks).some(c=>c.status==='failed'));say(res,'运费已修复，原check.py在新版本通过。旧失败仍可回查；other.py的真实失败尚未解决，当前成果仍有未验收事项。');}
     }
    }else if(recovering){
     assert.match(JSON.stringify(body.messages),/WORKING_SUMMARY_ROOT/);
     assert.match(JSON.stringify(body.messages),/PUBLIC_REASON_REFERENCE/);
     assert.match(JSON.stringify(body.messages),/KEEP_USER_COMMENT/);
     switch(recoveryStep++){
      case 0:send('read_context_history',archiveTarget);break;
      case 1:assert.equal(value.historicalEvidence,true,JSON.stringify(value));assert.match(value.text,/PUBLIC_REASON_REFERENCE/);send('read_context_history',runtimeArchiveTarget);break;
      case 2:assert.equal(value.historicalRuntime,true,JSON.stringify(value));assert.match(value.text,/executor-work/);check();break;
      default:assert.equal(value.verification.status,'passed',JSON.stringify(value));say(res,'强退后已续接：修复原因、用户备注和未完成检查仍在。历史原文已实际回取，原check.py现已通过，没有重放编辑。');
     }
    }else{
     const n=step++;
     if(n===0)check();
     else if(n===1){assert.equal(value.verification.status,'failed');send('inspect_code',inspect);}
     else if(n===2)send('edit_project_file',{...inspect,expected_revision:value.revision,old_text:'return 8',new_text:'return 12'});
     else if(n===3){assert.equal(value.ok,true);send('record_working_summary',{summary:'WORKING_SUMMARY_ROOT：运费从8改为12，保持数值类型与用户备注；尚未完成：运行原check.py。',sources:['edit_project_file '+value.operationId]});}
     else if(n<23)send('inspect_code',{resource_id,relative_path:'context.txt',line:1+(n-4)*120,line_count:120},n===4?'PUBLIC_REASON_REFERENCE：修复只调整运费，保留用户备注与数值类型，原检查仍待完成。':null);
     else{assert.ok(checkpoints().length>=2,'actual repeated compaction must occur');assert.match(JSON.stringify(body.messages),/WORKING_SUMMARY_ROOT/);assert.match(JSON.stringify(body.messages),/PUBLIC_REASON_REFERENCE/);heldResponse=res;}
    }
   }catch(error){faults.push(error.stack);say(res,'专项断言失败，保留现场。');}
   return true;
  });
  try{
   await post(route+'/send',{text:kind===3?'信息质量与压缩验收：KEEP_USER_COMMENT，保留数值类型，修改后必须运行原check.py。':'信息质量专项：保留用户修改，真实失败据实呈现，不修改测试预期。'});
   let beforeRestart;
   if(kind===3){
    const deadline=Date.now()+90000;while(!heldResponse){assert.deepEqual(faults,[]);assert.ok(Date.now()<deadline,'waiting for actual compaction');await delay(100);}
    beforeRestart=state();const runtime=JSON.parse(fs.readFileSync(path.join(dir,'runtime.json'),'utf8'));
    assert.ok(path.resolve(dir).startsWith(path.resolve(out)+path.sep));assert.equal(runtime.run_id,beforeRestart.run_id);
    assert.ok(Number.isInteger(runtime.pid)&&runtime.pid>0&&runtime.pid!==process.pid,'only kill owned task process');
    const original=checkpoints().find(cp=>cp.original.messages.some(m=>m.role==='assistant'&&String(m.content).includes('PUBLIC_REASON_REFERENCE')));
    assert.ok(original);archiveTarget={checkpoint_id:original.id,message_index:original.original.messages.findIndex(m=>m.role==='assistant'&&String(m.content).includes('PUBLIC_REASON_REFERENCE'))};
    const runtimeSource=checkpoints().find(cp=>cp.handoff.runtimeStateIndices.some(i=>String(cp.original.messages[i]?.content).startsWith('[context-update:executor-work:')));
    assert.ok(runtimeSource);runtimeArchiveTarget={checkpoint_id:runtimeSource.id,message_index:runtimeSource.handoff.runtimeStateIndices.find(i=>String(runtimeSource.original.messages[i]?.content).startsWith('[context-update:executor-work:'))};
    process.kill(runtime.pid);heldResponse.destroy();
    await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active)`,30000);
    recovering=true;await post(route+'/send',{text:'继续上一任务：完成强退前尚未完成的检查，保留已有改动与用户备注，不重放写入。'});
   }
   await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,150000);
   assert.deepEqual(faults,[]);const progress=await get(route+'/progress');assert.equal(progress.runtime.state,'completed',JSON.stringify(progress));
   if(kind===2)assert.ok(progress.completion.pending.length,'real unresolved issue must remain visible');
   if(kind===3){
    const after=state();assert.equal(after.taskInput.id,beforeRestart.taskInput.id);assert.notEqual(after.run_id,beforeRestart.run_id);
    const events=fs.readFileSync(path.join(dir,'events.jsonl'),'utf8').trim().split('\n').map(s=>JSON.parse(s));
    assert.equal(events.filter(e=>e.act==='action'&&e.state==='running'&&e.tool==='edit_project_file').length,1,'restart cannot replay edit');
    assert.match(fs.readFileSync(file,'utf8'),/return 12/);assert.ok(checkpoints().length>=2);
   }
   assert.match(fs.readFileSync(file,'utf8'),/USER_COMMENT/);assert.ok(!fs.existsSync(path.join(dir,'role-runs')));
   const prefixes=new Map();for(const body of bodies){const key=JSON.stringify(body.tools);if(!prefixes.has(key))prefixes.set(key,new Set());prefixes.get(key).add(body.messages.filter(m=>m.role==='system').map(m=>m.content).join('\n'));}for(const set of prefixes.values())assert.equal(set.size,1,'fixed prefix must stay stable');
   cases.push({kind,thread:thread.id,workspace:root,requests:bodies.length,found,compactions:checkpoints().length,observed,completion:progress.completion,archiveTarget,runtimeArchiveTarget});
   passed.push('Information quality '+kind+': real tools, state or durable recovery passed');
  }finally{setFixture(null);if(heldResponse&&!heldResponse.destroyed)heldResponse.destroy();}
 }
 fs.writeFileSync(path.join(out,'information-quality-cases.json'),JSON.stringify(cases,null,2));
 await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
 const id=cases[2].thread;await wait(`!!document.querySelector('[data-conversation-id="${id}"] > button')`);await js(`document.querySelector('[data-conversation-id="${id}"] > button').click()`);
 await wait("document.body.innerText.includes('强退后已续接')");await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');win.webContents.invalidate();await delay(400);
 fs.writeFileSync(path.join(out,'information-quality.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());assert.equal(win.isVisible(),false);
};
