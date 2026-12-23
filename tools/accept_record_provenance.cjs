// Controlled model responses; real Electron/IPC/backend/checks and durable restart.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture,restartBackend})=>{
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const all=[];let selected;
 for(const kind of ['new-note','legacy-note']){
  const root=path.join(out,kind);fs.mkdirSync(root);
  const file=path.join(root,'api.py');
  fs.writeFileSync(file,'# USER_NOTE\ndef target(name):\n    return {"catalog": "cards.json"}.get(name)\n\ndef add(a,b):\n    return a-b\n');
  fs.writeFileSync(path.join(root,'test_api.py'),'import unittest\nfrom api import target,add\nclass Checks(unittest.TestCase):\n    def test_mapping(self): self.assertEqual(target("catalog"),"cards.json")\n    def test_add(self): self.assertEqual(add(2,2),4)\n');
  fs.writeFileSync(path.join(root,'.gitignore'),'__pycache__/\n.harness-check/\n');
  for(const args of [['init','-b','agent/provenance'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
  const project=await post('/api/v2/projects',{name:'记录来源专项 · '+kind});
  const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
  const title=kind==='new-note'?'01 · 实现选择与真实失败':'02 · 旧记录、检查点与重启续接';
  const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title});selected=thread.id;
  const route='/api/v2/conversations/threads/'+thread.id;
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});
  let round=1,step=0,previous,revision,taskId;
  const wire=[],faults=[],receipts=[],completions=[];
  const mapping='from api import target\nassert target("catalog")=="cards.json"';
  const business='from api import add\nassert add(2,2)==4,"REAL_BUSINESS_FAILURE"';
  const observe=body=>body.messages.filter(m=>String(m.content).startsWith('[context-update:working-summary:')).at(-1);
  const record=()=>({summary:round===1?'I chose policy MUST_WARN_NEXT_RELEASE; mapping catalog -> cards.json was checked.':
    'User corrected my choice; warning is not required. catalog and quick map to cards.json; add now passed current checks.',
    sources:['api.py','action:'+receipts.at(-1)._harnessEvidence.actionId],
    ...(kind==='legacy-note'&&round===1?{contracts:[{input:'catalog',expected:'cards.json',preserve:'MUST_WARN_NEXT_RELEASE',check:'my own mapping self-test'}]}:{})});
  setFixture((body,res,tool)=>{
   try{
    if(previous)assert.deepEqual(body.messages.slice(0,previous.length),previous,'sent prefix is immutable');previous=structuredClone(body.messages);
    wire.push({round,step,body:structuredClone(body)});
    const schema=body.tools.find(t=>t.function.name==='record_working_summary').function;
    assert.deepEqual(Object.keys(schema.parameters.properties).sort(),['corrections','sources','summary']);
    assert.deepEqual(schema.parameters.required,['summary','sources']);
    assert.ok(!body.messages[0].content.includes('可记contracts'));
    for(const m of body.messages){
     if(m.role==='user'&&!String(m.content).startsWith('[model-context:workspace-instructions]'))assert.ok(!String(m.content).includes('MUST_WARN_NEXT_RELEASE'),'model policy is not user input');
    }
    const v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
    const send=(name,args)=>tool(res,name,args,`provenance-${kind}-${round}-${step}-${Date.now()}`);
    const check=script=>send('run_project_check',{resource_id:resource.id,script,purpose:'acceptance',timeout:30});
    if(round===1){switch(step++){
     case 0:send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
     case 1:assert.equal(v.ok,true);check(mapping);break;
     case 2:assert.equal(v.ok,true);receipts.push(v);send('record_working_summary',record());break;
     case 3:{assert.equal(v.ok,true);const note=observe(body);assert.equal(note.role,'assistant');const data=JSON.parse(note.content.split('\n').slice(2).join('\n'));assert.ok(!('contracts'in data));assert.match(data.summary,/MUST_WARN_NEXT_RELEASE/);send('read_task_requirements',{});break;}
     case 4:assert.ok(!v.text.includes('MUST_WARN_NEXT_RELEASE'));assert.match(v.text,/catalog/);check(business);break;
     default:assert.equal(v.ok,false);receipts.push(v);assert.match(JSON.stringify(v.diagnostics),/REAL_BUSINESS_FAILURE/);say(res,'映射通过，加法存在真实失败，尚未完成。警告策略是我的实现选择。');
    }}else if(round===2){switch(step++){
     case 0:assert.equal(observe(body).role,'assistant');send('read_task_requirements',{});break;
     case 1:assert.match(v.text,/取消.*弃用/);assert.ok(!v.text.includes('MUST_WARN_NEXT_RELEASE'));send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
     case 2:revision=v.revision;assert.match(v.text,/USER_NOTE/);send('edit_project_file',{resource_id:resource.id,relative_path:'api.py',expected_revision:revision,edits:[{old_text:'return a-b',new_text:'return a+b'},{old_text:'{"catalog": "cards.json"}',new_text:'{"catalog": "cards.json", "quick": "cards.json"}'}]});break;
     case 3:assert.equal(v.ok,true);check(business);break;
     case 4:assert.equal(v.ok,true);receipts.push(v);send('run_project_check',{resource_id:resource.id,argv:['python','-m','unittest','test_api','-v'],purpose:'acceptance',timeout:30});break;
     case 5:assert.equal(v.ok,true);assert.equal(v.diagnostics.counts.passed,2);receipts.push(v);check('from api import target\nassert target("quick")=="cards.json"\nassert target("catalog")=="cards.json"\nassert target("cards.json") is None');break;
     case 6:assert.equal(v.ok,true);receipts.push(v);send('record_working_summary',record());break;
     default:assert.equal(observe(body).role,'assistant');say(res,'按用户补充修复加法并增加 quick，catalog 与用户备注保留。警告不是用户要求；当前检查已通过。');
    }}else{switch(step++){
     case 0:{const own=body.messages.filter(m=>String(m.content).includes('[model-context:work-checkpoint]')||String(m.content).includes('[model-context:checkpoint-state:working-summary]'));assert.equal(own.length,2,'old checkpoint actually applied');assert.ok(own.every(m=>m.role==='assistant'));const note=own.find(m=>m.content.includes('[working-summary]'));const value=JSON.parse(note.content.split('[working-summary]\n')[1]);assert.ok(!('contracts'in value));assert.match(JSON.stringify(value),/catalog|cards.json/);send('read_task_requirements',{});break;}
     case 1:assert.match(v.text,/取消.*弃用/);assert.ok(!v.text.includes('MUST_WARN_NEXT_RELEASE'));check('from api import add,target\nassert add(2,2)==4\nassert target("catalog")==target("quick")=="cards.json"');break;
     default:assert.equal(v.ok,true);receipts.push(v);say(res,'旧检查点已正常续接；原要求和补充仍可读取，接口映射与修复有效。自己的旧观察不作为用户要求。');
    }}
   }catch(error){faults.push(error.stack);say(res,'专项断言失败，保留现场。');}
   return true;
  });
  try{
   for(round=1;round<=3;round++){
    if(round===3){
     const seed=execFileSync(process.env.HARNESS_PYTHON,['-B',path.resolve(__dirname,'../.scratch/l0-record-provenance-minimal/seed_legacy_checkpoint.py'),out,thread.id],{cwd:path.resolve(__dirname,'..'),env:process.env,windowsHide:true,encoding:'utf8'});
     fs.writeFileSync(path.join(out,kind+'-legacy-checkpoint.json'),seed);
     await restartBackend();await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
    }
    step=0;previous=null;
    const text=round===1?'保留 USER_NOTE。检查 catalog 到 cards.json 的公共映射，让 add(2,2) 为4。':round===2?
     '补充：继续同一个任务。取消你自行增加的弃用安排；新增 quick 映射到 cards.json，保留 catalog，并修复加法。':
     '补充：继续上轮。只核对原要求和最终文件，不增加新的兼容安排。';
    await post(route+'/send',{text});
    await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
    assert.deepEqual(faults,[]);const progress=await get(route+'/progress');assert.equal(progress.runtime.state,'completed');completions.push(progress.completion);
    const session=JSON.parse(fs.readFileSync(path.join(out,'data/runs',thread.id,'session.json'),'utf8'));
    if(round===1){
     assert.ok(Object.values(session.executorWork.checks).some(c=>c.status==='failed'),'real failure remains in checks');
     const events=fs.readFileSync(path.join(out,'data/runs',thread.id,'events.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
     assert.equal(events.findLast(e=>e.act==='executor_verification').status,'incomplete');
    }
    if(round===1)taskId=session.taskInput.id;else assert.equal(session.taskInput.id,taskId);
    assert.equal(session.taskInput.revision,round);assert.ok(!JSON.stringify(session.effectiveRequirements).includes('MUST_WARN_NEXT_RELEASE'));
   }
   assert.match(fs.readFileSync(file,'utf8'),/USER_NOTE/);assert.equal(win.isVisible(),false);
   all.push({kind,title,thread:thread.id,completions,receipts});passed.push(kind+': actual wire roles, requirements, real failure, old checkpoint and restart');
  }finally{setFixture(null);fs.writeFileSync(path.join(out,kind+'-wire.json'),JSON.stringify(wire,null,2));}
 }
 fs.writeFileSync(path.join(out,'record-provenance-cases.json'),JSON.stringify(all,null,2));
 await wait(`document.querySelector('[data-conversation-id="${selected}"] > button')?.disabled===false`);await js(`document.querySelector('[data-conversation-id="${selected}"] > button').click()`);
 await wait(`document.querySelector('[data-conversation-id="${selected}"] > button')?.getAttribute('aria-current')==='page'`);
 await wait(`Array.from(document.querySelectorAll('h1')).some(h=>h.textContent===${JSON.stringify('02 · 旧记录、检查点与重启续接')})`);
 await wait("document.querySelector('.conversation-timeline')?.innerText.includes('旧检查点')");
 await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
 fs.writeFileSync(path.join(out,'record-provenance.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());assert.equal(win.isVisible(),false);
};
