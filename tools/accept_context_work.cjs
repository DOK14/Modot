// Fixed local responses, real Electron IPC, native L0 and AppContainer checks.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
function states(body){
 let state=null,updates=[];
 for(const m of body.messages){
  if(m.role!=='user'||!String(m.content).startsWith('[context-update:executor-work:'))continue;
  const p=JSON.parse(m.content.split('\n').slice(2).join('\n'));updates.push(p);
  if(p.mode==='snapshot')state=structuredClone(p.values);
  else if(p.mode==='delta'&&state){for(const [k,v] of Object.entries(p.values)){if(v&&typeof v==='object'&&!Array.isArray(v))Object.assign(state[k]??={},v);else state[k]=v;}for(const [k,ids] of Object.entries(p.removed||{}))for(const id of ids)delete state[k][id];}
 }
 return {state,updates};
}
module.exports=async({win,js,wait,request,out,passed,setFixture})=>{
 const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async route=>(await js(`window.workbench.request({path:${JSON.stringify(route)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const cases=[];
 for(const kind of [1,2,3]){
  const root=path.join(out,'context-work-'+kind);fs.mkdirSync(root);
  if(kind===3){assert.ok(fs.existsSync(process.env.HARNESS_TEST_DJANGO_SOURCE));fs.cpSync(process.env.HARNESS_TEST_DJANGO_SOURCE,root,{recursive:true,filter:p=>!['.git','__pycache__'].includes(path.basename(p))});}
  else fs.writeFileSync(path.join(root,'api.py'),'# USER_NOTE\ndef add(a,b):\n    return a-b\n');
  for(const args of [['init','-b','agent/context-work'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
  const title=['','01 · 当前失败、用户改动与复验','02 · 探针身份和长上下文增量','03 · Django 串行检查入口'][kind];
  const project=await post('/api/v2/projects',{name:title});
  const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
  const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title});
  const route='/api/v2/conversations/threads/'+thread.id;
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const config=await get(route+'/execution');
  await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:307200});
  let round=0,step=0,previous=null,volumeSummary=null;const faults=[],checks=[],bodies=[],runIds=[];
  const probe='from api import add\nassert add(3,1)==4\nprint("ADD_OK")';
  setFixture((body,res,tool)=>{
   try{
    bodies.push(body);
    if(previous)assert.deepEqual(body.messages.slice(0,previous.length),previous,'wire prefix must remain append-only');
    previous=structuredClone(body.messages);
    const last=[...body.messages].reverse().find(m=>m.role==='tool');const v=last?JSON.parse(last.content):{};
    const {state,updates}=states(body);
    const send=(name,args)=>tool(res,name,args,`context-${kind}-${round}-${step}-${Date.now()}`);
    const check=args=>send('run_project_check',{resource_id:resource.id,timeout:90,...args});
    const remember=()=>{assert.ok(v.process?.id,JSON.stringify(v));checks.push(v);};
    const verifyCurrent=()=>{assert.equal(state.versions[resource.id],v.verification.revision,JSON.stringify(state));assert.ok(Object.values(state.checks).some(c=>c.revision===v.verification.revision&&c.status===v.verification.status));};
    if(kind===1){switch(step++){
     case 0:send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
     case 1:check({script:probe,scope_reason:'原始加法接口：3+1应为4'});break;
     case 2:remember();assert.equal(v.ok,false);verifyCurrent();assert.equal(Object.keys(state.pending).length,0);send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
     case 3:fs.appendFileSync(path.join(root,'api.py'),'# HUMAN_EDIT\n');send('edit_project_file',{resource_id:resource.id,relative_path:'api.py',expected_revision:v.revision,old_text:'return a-b',new_text:'return a+b'});break;
     case 4:assert.equal(v.code,'revision_conflict');send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
     case 5:send('edit_project_file',{resource_id:resource.id,relative_path:'api.py',expected_revision:v.revision,old_text:'return a-b',new_text:'return a+b'});break;
     case 6:check({script:probe,scope_reason:'原始加法接口：3+1应为4'});break;
     case 7:remember();assert.equal(v.ok,true);verifyCurrent();assert.equal(Object.keys(state.issues).length,0);check({script:probe,scope_reason:'同版本复用原加法回执'});break;
     default:remember();assert.equal(v.ok,true);assert.equal(v.process.id,checks[1].process.id,'same-version repeat must reuse actual receipt');say(res,'当前失败已保留并正确标识；修复后原探针通过，同版本复用回执，用户并发备注未覆盖。');
    }}else if(kind===2){
     if(step>0){remember();assert.equal(v.ok,true);verifyCurrent();assert.ok(v.checkLabel.includes('limit'));
      if(updates.length>1)assert.equal(updates.at(-1).mode,'delta');}
     if(step++<(round===1?12:1)){const limit=round===1?step:99;check({script:`limit = ${limit}\nassert limit > 0\nprint("BOUNDARY_${limit}")`});}
     else say(res,'探针按真实断言和脚本身份区分；只追加变化，历史前缀稳定，续接后的当前版本仍正确。');
    }else{switch(step++){
     case 0:{const def=body.tools.find(t=>t.function.name==='run_project_check');assert.match(def.function.description,/--parallel 1/);check({argv:['python','tests/runtests.py','constraints','--verbosity','2']});break;}
     case 1:remember();assert.equal(v.ok,false);verifyCurrent();assert.equal(Object.keys(state.pending).length,0);assert.ok(v.diagnostics.retryHint);check({argv:v.diagnostics.retryHint.argv});break;
     case 2:remember();assert.equal(v.ok,true,JSON.stringify(v));verifyCurrent();assert.equal(v.diagnostics.counts.passed,69);assert.equal(v.diagnostics.counts.skipped,4);assert.equal(v.process.timingsMs.sourceMode,'protected');check({argv:['python','tests/runtests.py','constraints','--verbosity','2','--parallel','1']});break;
     default:remember();assert.equal(v.ok,true);assert.equal(v.process.id,checks[1].process.id);say(res,'Django原入口显式--parallel 1后，运行73项（69通过、4跳过）；只读AppContainer和同版本回执复用正常，未自建运行器。');
    }}
   }catch(error){faults.push(error.stack);say(res,'专项失败，现场保留。');}
   return true;
  });
  try{
   for(round=1;round<=(kind===2?2:1);round++){
    step=0;previous=null;
    await post(route+'/send',{text:round===1?title+'：按原接口检查，保留原用户内容，失败如实保留。':'继续上一任务：沿用检查身份和版本，核对一个新边界。'});
    await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,240000);
    assert.deepEqual(faults,[]);const p=await get(route+'/progress');assert.equal(p.runtime.state,'completed',JSON.stringify(p));
    const saved=JSON.parse(fs.readFileSync(path.join(out,'data/runs',thread.id,'session.json'),'utf8'));runIds.push(saved.run_id);
   }
   if(kind===1)assert.match(fs.readFileSync(path.join(root,'api.py'),'utf8'),/HUMAN_EDIT/);
   if(kind===2){
    const snapshots=[];
    for(const b of bodies){
     const s=states(b),messages=b.messages.filter(m=>String(m.content).startsWith('[context-update:executor-work:'));
     if(s.state)snapshots.push({delta:JSON.stringify(messages).length,
      full:s.updates.reduce((n,_v,i)=>n+JSON.stringify(states({messages:messages.slice(0,i+1)}).state).length,0)});
    }
    assert.ok(snapshots.at(-1).delta<snapshots.at(-1).full*.7,JSON.stringify(snapshots.at(-1)));
    volumeSummary=snapshots.at(-1);
   }
   const processIds=[...new Set(checks.map(c=>c.process.id))];
   if(kind!==2)assert.equal(processIds.length,2);
   const events=fs.readFileSync(path.join(out,'data/runs',thread.id,'events.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
   assert.equal(events.filter(e=>e.act==='context_compaction').length,0);assert.ok(!fs.existsSync(path.join(out,'data/runs',thread.id,'role-runs')));
   cases.push({kind,thread:thread.id,workspace:root,runIds,requests:bodies.length,processIds,checks,volumeSummary,
    stateBytes:bodies.map(b=>b.messages.filter(m=>String(m.content).startsWith('[context-update:executor-work:')).reduce((n,m)=>n+m.content.length,0))});
   passed.push('Context work '+kind+': actual IPC, current failures, deltas and protected checks');
  }finally{setFixture(null);}
 }
 fs.writeFileSync(path.join(out,'context-work-cases.json'),JSON.stringify(cases,null,2));
 await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
 const id=cases[2].thread;await wait(`!!document.querySelector('[data-conversation-id="${id}"] > button')`);
 await js(`document.querySelector('[data-conversation-id="${id}"] > button').click()`);
 await wait("document.body.innerText.includes('73')");
 fs.writeFileSync(path.join(out,'context-work.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
 assert.equal(win.isVisible(),false);
};
