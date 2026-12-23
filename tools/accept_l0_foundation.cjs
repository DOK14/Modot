// Scripted local upstream, real L0 tools/AppContainer/IPC, existing hidden Electron.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture})=>{
 win.webContents.setBackgroundThrottling(false);
 const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async route=>(await js(`window.workbench.request({path:${JSON.stringify(route)}})`)).body;
 const say=(res,content,finish='stop')=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content},finish_reason:finish}]})+'\n\ndata: [DONE]\n\n');};
 const root=path.join(out,'l0-workspace');fs.mkdirSync(root);
 const file=path.join(root,'calc.py');fs.writeFileSync(file,'# USER_COMMENT\ndef fee():\n    return 8\n');
 fs.writeFileSync(path.join(root,'test_calc.py'),'from calc import fee\nassert fee() == 12, "FEE_EXPECTED_12"\nprint("FEE_OK")\n');
 fs.writeFileSync(path.join(root,'context.txt'),Array.from({length:5000},(_,i)=>'evidence '+i+' '+('read-only context material '.repeat(7))).join('\n'));
 for(const args of [['init','-b','agent/l0-foundation'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const project=await post('/api/v2/projects',{name:'L0 基础闭环验收'});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{path:root,kind:'code'});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
 const thread=await post('/api/v2/conversations/threads',{title:'L0 · 续接、压缩、排障与收尾',projectId:project.id});
 const route='/api/v2/conversations/threads/'+thread.id;
 await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
 const config=await get(route+'/execution');
 await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:307200});
 const dir=path.join(out,'data/runs',thread.id),saved=()=>JSON.parse(fs.readFileSync(path.join(dir,'session.json'),'utf8'));
 const faults=[],bodies=[],cases=[];let round=0,step=0,issue,firstTask,held=false,release;
 const inspect={resource_id:resource.id,relative_path:'calc.py'};
 const respond=async(body,res,tool)=>{
  bodies.push(body);const names=new Set(body.tools?.map(t=>t.function.name));
  for(const name of ['request_scout','submit_candidate_review','publish_review_candidate','apply_assistant_patch'])assert.ok(!names.has(name),'helper tool leaked: '+name);
  for(const name of ['record_working_summary','read_task_requirements','record_troubleshooting','read_check_queue'])assert.ok(names.has(name),'missing core tool '+name);
  const last=[...body.messages].reverse().find(m=>m.role==='tool'),value=last?JSON.parse(last.content):{};
  const send=(name,args)=>tool(res,name,args,'l0-'+round+'-'+step+'-'+Date.now());
  const check=()=>send('run_project_check',{resource_id:resource.id,argv:['python','test_calc.py'],timeout:25});
  if(round===1){
   if(step++===0)send('read_task_requirements',{});
   else send('ask_human',{question:'基础运费要改成多少？',options:['12','15']});
   return;
  }
  if(round===2){
   switch(step++){
    case 0:send('record_working_summary',{summary:'当前目标：运费改为12。硬约束 PRESERVE_USER_COMMENT：保留用户备注和用户并发新增内容。确认原因：整数运费不能因格式化变成字符串。未完成：修改和验证。',sources:['用户需求','calc.py']});break;
    case 1:send('inspect_code',inspect);break;
    case 2:fs.appendFileSync(file,'# HUMAN_CONCURRENT_EDIT\n');send('edit_project_file',{...inspect,expected_revision:value.revision,old_text:'return 8',new_text:'return 11'});break;
    case 3:assert.equal(value.ok,false);assert.match(JSON.stringify(value),/conflict|changed/);send('inspect_code',inspect);break;
    case 4:assert.match(value.text,/HUMAN_CONCURRENT_EDIT/);send('edit_project_file',{...inspect,expected_revision:value.revision,old_text:'return 8',new_text:'return 11'});break;
    case 5:assert.equal(value.ok,true,JSON.stringify(value));check();break;
    case 6:assert.equal(value.verification.status,'failed',JSON.stringify(value));send('read_check_queue',{});break;
    case 7:assert.equal(Object.keys(value.issues).length,1);issue=Object.keys(value.issues)[0];send('record_troubleshooting',{resource_id:resource.id,issue_id:issue,signature:'运费仍不是12',hypothesis:'实现写成11',result:'真实检查 FEE_EXPECTED_12 失败，保留断言并修实现',state:'investigating'});break;
    case 8:send('inspect_code',inspect);break;
    case 9:send('edit_project_file',{...inspect,expected_revision:value.revision,old_text:'return 11',new_text:'return 12'});break;
    case 10:assert.equal(value.ok,true);check();break;
    case 11:assert.equal(value.verification.status,'passed',JSON.stringify(value));send('read_check_queue',{});break;
    default:assert.equal(value.issues[issue].state,'closed',JSON.stringify(value));say(res,'基础运费已改为12；冲突后重读保留了用户新增内容。原断言未修改，隔离检查通过，失败回执仍可追溯。');
   }return;
  }
  if(round===3){
   if(step++<18)send('inspect_code',{resource_id:resource.id,relative_path:'context.txt',line:1+(step-1)*200,line_count:200});
   else{assert.match(JSON.stringify(body.messages),/PRESERVE_USER_COMMENT/);assert.match(JSON.stringify(body.messages),/不能因格式化变成字符串/);say(res,'长上下文核对完成：用户备注、数值类型约束和修复原因仍在，未重放历史写入。');}return;
  }
  if(round===4){
   if(step++===0)send('read_check_queue',{});
   else{assert.deepEqual(value.issues,{});say(res,'独立新任务已建立，没有继承上一任务的排障待办。');}return;
  }
  if(round===5){
   if(step++===0)send('run_project_check',{resource_id:resource.id,argv:['python','-c','raise AssertionError("KNOWN_UNRESOLVED")'],timeout:20});
   else{assert.equal(value.verification.status,'failed');say(res,'本轮检查真实失败 KNOWN_UNRESOLVED，尚未解决；保留现场，当前任务未验收。');}return;
  }
  if(round===6){
   if(step++===0)send('read_check_queue',{});
   else{assert.equal(Object.keys(value.issues).length,1);say(res,'续接已取回原失败和排障记录；没有删除失败、重复派助手或声称通过。');}return;
  }
  if(round===7){say(res,'这段输出被截断，不能认定正常结束。','length');return;}
  if(round===8){held=true;await new Promise(resolve=>{release=resolve;});if(!res.destroyed)say(res,'停止之后到达的响应不能启动写入。');return;}
  if(round===9){if(step++===0)send('inspect_code',inspect);else say(res,'停止后续接已读取实际文件；运费12和用户备注都在，没有重放编辑。');return;}
  throw Error('unexpected round');
 };
 setFixture((body,res,tool)=>{respond(body,res,tool).catch(e=>{faults.push(e.stack);say(res,'专项失败，保留现场。');});return true;});
 try{
  for(round=1;round<=9;round++){
   step=0;
   const text={1:'L0验收：修正基础运费，先问我目标值，保留用户备注。',2:'12\n补充：保留用户并发新增的内容，运行原测试，不得削弱断言。',3:'继续：只读长历史材料，保留数值类型与用户备注的已确认约束。',4:'新任务：确认这是一个独立任务，不修改文件。',5:'新任务：复现给定失败并如实报告，不修复也不要修改预期。',6:'继续：读取刚才失败的回执，说明尚未完成的部分。',7:'新任务：展示输出截断时正确的停止状态。',8:'新任务：等待停止专项，不修改文件。',9:'继续：确认停止后实际文件内容，保留用户改动。'}[round];
   await post(route+'/send',{text});
   if(round===8){await wait('true');const deadline=Date.now()+20000;while(!held){assert.ok(Date.now()<deadline);await new Promise(r=>setTimeout(r,50));}await post(route+'/stop',{});release();}
   await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,90000);
   assert.deepEqual(faults,[]);
   const s=saved(),progress=await get(route+'/progress');
   if(round===1){assert.equal(s.status,'needs_human');firstTask=s.taskInput.id;}
   else if(round===7)assert.equal(s.status,'budget');
   else if(round===8)assert.notEqual(s.status,'success');
   else assert.equal(s.status,'success',JSON.stringify({round,status:s.status,why:s.why}));
   if(round===2||round===3)assert.equal(s.taskInput.id,firstTask);
   if(round===4)assert.notEqual(s.taskInput.id,firstTask);
   if([5,6].includes(round)){assert.ok(progress.completion.pending.length);assert.match(progress.completion.label,/未验收/);}
   assert.equal(fs.existsSync(path.join(dir,'role-runs')),false,'native L0 must not create coordinator state');
   cases.push({round,runId:s.run_id,status:s.status,task:s.taskInput,completion:progress.completion});
  }
  assert.equal(fs.readFileSync(file,'utf8'),'# USER_COMMENT\ndef fee():\n    return 12\n# HUMAN_CONCURRENT_EDIT\n');
  const cps=fs.readdirSync(path.join(dir,'context-checkpoints')).filter(f=>f.startsWith('cp-')).map(f=>JSON.parse(fs.readFileSync(path.join(dir,'context-checkpoints',f),'utf8')));
  assert.ok(cps.length>0,'must exercise actual compression');
  for(const cp of cps.filter(c=>c.runId===cases[2].runId))assert.match(JSON.stringify(cp.candidate),/PRESERVE_USER_COMMENT/);
  const prefix=new Map();for(const body of bodies){const key=JSON.stringify(body.tools);if(!prefix.has(key))prefix.set(key,new Set());prefix.get(key).add(body.messages.filter(m=>m.role==='system').map(m=>m.content).join('\n'));}
  for(const versions of prefix.values())assert.equal(versions.size,1,'L0 prefix must not change with work log');
  fs.writeFileSync(path.join(out,'l0-foundation-cases.json'),JSON.stringify({thread:thread.id,workspace:root,cases,compactions:cps.length,requests:bodies.length},null,2));
  passed.push('L0 only: real clarification/amendment, stale edit conflict, preserve human write, failed check -> repair -> same-command pass');
  passed.push('Actual long-history compaction retains constraints; native restart/new-task separation; no assistant workers or hidden model calls');
  passed.push('Unresolved failure ends honestly, truncation is non-completed, stop/resume does not replay writes');
  await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
  await wait(`!!document.querySelector('[data-conversation-id="${thread.id}"] > button')`);
  await js(`document.querySelector('[data-conversation-id="${thread.id}"] > button').click()`);
  await wait("document.body.innerText.includes('停止后续接')");
  await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
  win.webContents.invalidate();
  await new Promise(resolve=>setTimeout(resolve,400));
  fs.writeFileSync(path.join(out,'l0-foundation.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
  assert.equal(win.isVisible(),false);
 }finally{if(release)release();setFixture(null);}
};
