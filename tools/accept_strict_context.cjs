// Real hidden Electron, IPC, L0 and scoped edits; local scripted usage/HTTP only.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
module.exports=async({win,js,wait,request,out,passed,setFixture})=>{
 win.webContents.setBackgroundThrottling(false);
 const get=async route=>(await js(`window.workbench.request({path:${JSON.stringify(route)}})`)).body;
 const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const results=[];
 const reply=(res,delta,finish,usage)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta,finish_reason:finish}],usage:{prompt_tokens:usage,completion_tokens:20,total_tokens:usage+20}})+'\n\ndata: [DONE]\n\n');};
 for(const kind of ['estimate','usage','api']){
  const root=path.join(out,'strict-'+kind);fs.mkdirSync(root);
  const file=path.join(root,'delivery.py');fs.writeFileSync(file,'# USER_COMMENT\ndef fee():\n    return 8\n');
  fs.writeFileSync(path.join(root,'material.txt'),Array.from({length:7000},(_,i)=>`Evidence ${i} ${'read-only material '.repeat(9)}\n`).join(''));
  const project=await post('/api/v2/projects',{name:'实际上下文上限验收 · '+kind});
  const resource=await post(`/api/v2/projects/${project.id}/resources`,{path:root,kind:'code'});
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
  const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title:{estimate:'01 · 粗估超限不压缩',usage:'02 · 实际用量触达后压缩',api:'03 · API超限恢复且不重放编辑'}[kind]});
  const route='/api/v2/conversations/threads/'+thread.id,dir=path.join(out,'data/runs',thread.id);
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const config=await get(route+'/execution');
  const invalid=await request(route+'/execution',{expectedRevision:config.next.revision,contextLimit:100000});
  assert.notEqual(invalid.status,200,'manual sub-128K limit must be rejected');
  await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:kind==='estimate'?307200:131072});
  if(kind==='estimate'){
   await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
   await wait(`!!document.querySelector('[data-conversation-id="${thread.id}"] > button')`);
   await js(`document.querySelector('[data-conversation-id="${thread.id}"] > button').click()`);
   await wait("!!document.querySelector('#ctxbtn')");await js("document.querySelector('#ctxbtn').click()");
   await wait("document.querySelector('[aria-label=上下文上限]')?.getAttribute('aria-valuetext')==='307200 token'");
   await js("document.querySelector('[aria-label=上下文上限]').focus()");
   for(const type of ['keyDown','keyUp'])win.webContents.sendInputEvent({type,keyCode:'Left'});
   await wait(`window.workbench.request({path:${JSON.stringify(route+'/execution')}}).then(r=>r.body.next.contextLimit===131072)`);
   await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
   await wait("!!document.querySelector('#ctxbtn')");await js("document.querySelector('#ctxbtn').click()");
   await wait("document.querySelector('[aria-label=上下文上限]')?.getAttribute('aria-valuetext')==='131072 token'");
   await js("document.querySelector('[aria-label=上下文上限]').focus()");
   for(const type of ['keyDown','keyUp'])win.webContents.sendInputEvent({type,keyCode:'Right'});
   await wait(`window.workbench.request({path:${JSON.stringify(route+'/execution')}}).then(r=>r.body.next.contextLimit===307200)`);
   await js("document.querySelector('[aria-label=关闭上下文用量]').click()");
   passed.push('Real slider selects 131072, survives reload, and returns to unchanged 307200');
  }
  const cps=()=>fs.existsSync(path.join(dir,'context-checkpoints'))?fs.readdirSync(path.join(dir,'context-checkpoints')).filter(f=>f.startsWith('cp-')).map(f=>JSON.parse(fs.readFileSync(path.join(dir,'context-checkpoints',f),'utf8'))):[];
  let step=0,rejected=0,usageAtLimit=false;const faults=[],observed=[],lengths=[];
  const lastStep=kind==='estimate'?57:17;
  setFixture((body,res)=>{
   try{
    const n=step;lengths.push(JSON.stringify(body).length);
    observed.push({step:n,messages:body.messages.length,archives:cps().length});
    const latest=[...body.messages].reverse().find(m=>m.role==='tool');const value=latest?JSON.parse(latest.content):{};
    if(n>0)assert.equal(value.ok,true,JSON.stringify(value).slice(0,1200));
    if(kind==='api'&&n===12&&rejected<2){
     rejected++;res.writeHead(400,{'Content-Type':'application/json'});
     res.end(JSON.stringify({error:{code:'context_length_exceeded',context_window:50000,input_tokens:51000,message:'Context window exceeded'}}));return true;
    }
    if(kind==='estimate')assert.equal(cps().length,0,'coarse estimate must never remove context');
    if(kind==='usage'&&n===12){assert.equal(cps().length,0);usageAtLimit=true;}
    if(kind==='usage'&&n>12)assert.ok(cps().length>0,'actual reported usage at 131072 must trigger next-request compaction');
    if(kind==='api'&&n>=12)assert.ok(cps().some(c=>c.trigger.kind==='api_context_limit'));
    assert.match(JSON.stringify(body.messages),/KEEP_USER_COMMENT/);
    if(n>=3){assert.match(JSON.stringify(body.messages),/public alias overview/);assert.match(JSON.stringify(body.messages),/contractBasis/);}
    const usage=kind==='usage'&&n===12?131072:10000;
    const tool=(name,args)=>reply(res,{content:n===3?'PUBLIC_FIX_REASON：保留用户备注，仅将运费从8修到12，剩余检查不能被历史覆盖。':'',tool_calls:[{index:0,id:`strict-${kind}-${n}`,type:'function',function:{name,arguments:JSON.stringify(args)}}]},'tool_calls',usage);
    step++;
    if(n===0)tool('inspect_code',{resource_id:resource.id,relative_path:'delivery.py'});
    else if(n===1)tool('edit_project_file',{resource_id:resource.id,relative_path:'delivery.py',expected_revision:value.revision,old_text:'return 8',new_text:'return 12'});
    else if(n===2)tool('record_working_summary',{summary:'WORKING_SUMMARY_ROOT：只改运费，保留USER_COMMENT和未完成要求。',sources:['edit_project_file '+value.operationId],contracts:[{input:'public alias overview',expected:'summary.json',preserve:'USER_COMMENT',check:'delivery.py'}]});
    else if(n<lastStep)tool('inspect_code',{resource_id:resource.id,relative_path:'material.txt',line:1+(n-3)*100,line_count:120});
    else reply(res,{content:'上下文上限专项已结束，编辑只执行一次，用户备注和原始约束保留。'},'stop',usage);
   }catch(error){faults.push(error.stack);reply(res,{content:'专项断言失败，现场已保留。'},'stop',10);}
   return true;
  });
  try{
   await post(route+'/send',{text:'上下文专项：KEEP_USER_COMMENT，必须保留用户备注，只修改一次运费。长只读材料是传输测试，请不要替换原始用户要求。'});
   await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,150000);
   assert.deepEqual(faults,[]);const progress=await get(route+'/progress');assert.equal(progress.runtime.state,'completed',JSON.stringify(progress));
   assert.equal(step,lastStep+1);assert.match(fs.readFileSync(file,'utf8'),/USER_COMMENT[\s\S]*return 12/);
   const events=fs.readFileSync(path.join(dir,'events.jsonl'),'utf8').trim().split('\n').map(s=>JSON.parse(s));
   assert.ok(!events.some(e=>e.act==='say'&&String(e.text).includes('当前交付版本仍有未通过')),'final text must match native completion projection');
   assert.equal(events.filter(e=>e.act==='action'&&e.state==='running'&&e.tool==='edit_project_file').length,1);
   const saved=JSON.parse(fs.readFileSync(path.join(dir,'execution-runs',progress.runtime.run_id+'.json'),'utf8'));assert.equal(saved.config.contextLimit,kind==='estimate'?307200:131072);
   const snapshot=await get(route+'/context');
   if(kind==='estimate')assert.ok(snapshot.snapshot.capacity.estimatedTotal>=307200,'fixture must actually exceed coarse pressure');
   if(kind==='usage')assert.ok(usageAtLimit&&cps().some(c=>c.trigger.kind==='provider_usage'));
   if(kind==='api')assert.ok(rejected===2&&cps().length===2);
   results.push({kind,thread:thread.id,workspace:root,step,observed,lengths,compactions:cps().map(c=>({id:c.id,trigger:c.trigger})),capacity:snapshot.snapshot.capacity});
   passed.push('Strict context '+kind+': real tools, limits and preserved source passed');
  }finally{setFixture(null);}
 }
 fs.writeFileSync(path.join(out,'strict-context-cases.json'),JSON.stringify(results,null,2));
 await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
 const id=results[2].thread;await wait(`!!document.querySelector('[data-conversation-id="${id}"] > button')`);await js(`document.querySelector('[data-conversation-id="${id}"] > button').click()`);
 await wait("!!document.querySelector('#ctxbtn')");await js("document.querySelector('#ctxbtn').click()");
 await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
 fs.writeFileSync(path.join(out,'strict-context.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());assert.equal(win.isVisible(),false);
};
