// Real hidden Electron, live Python/checks and deterministic local model replies.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async context=>{
 const {win,js,wait,request,out,passed,setFixture,restartBackend}=context;
 await require('./accept_context_registry.cjs')(context);
 const load=p=>JSON.parse(fs.readFileSync(p,'utf8'));
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const events=body=>body.messages.filter(m=>typeof m.content==='string'&&m.content.startsWith('[context-update:workspace-instructions-')).map(m=>JSON.parse(m.content.split('\n').slice(2).join('\n')));
 const latest=body=>Object.fromEntries(events(body).map(r=>[r.path,r]));
 const root=path.join(out,'file-instructions');fs.mkdirSync(path.join(root,'src'),{recursive:true});
 fs.writeFileSync(path.join(root,'AGENTS.md'),'STAGE2_ROOT_V1: preserve USER_NOTE.');
 fs.writeFileSync(path.join(root,'src/CLAUDE.md'),'STAGE2_NEST_V1: use public inputs.');
 fs.writeFileSync(path.join(root,'src/api.py'),'# USER_NOTE\ndef add(a,b):\n    return a+b\n');
 fs.writeFileSync(path.join(root,'.gitignore'),'__pycache__/\n.harness-check/\n');
 for(const args of [['init','-b','agent/context-files'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const project=await post('/api/v2/projects',{name:'上下文第二阶段 · 文件说明与投影'});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
 const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title:'04 · 文件说明增改删、真实失败与重启续接'});
 const route='/api/v2/conversations/threads/'+thread.id;
 await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
 const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});
 const wire=[],faults=[];let step=0,failedId,failedModel;
 const inspect={resource_id:resource.id,relative_path:'src/api.py',line:1,line_count:4};
 setFixture((body,res,tool)=>{
  try{
   wire.push(structuredClone(body));
   assert.ok(!JSON.stringify(body).includes('[model-context:workspace-instructions]'));
   const current=latest(body),value=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
   assert.match(current['AGENTS.md'].text,/STAGE2_ROOT_V[12]/);
   if(step===0){assert.equal(events(body).length,1);assert.equal(current['src/CLAUDE.md'],undefined);tool(res,'inspect_code',inspect,'file-s1');}
   else if(step===1){
    assert.equal(value.ok,true);assert.match(current['src/CLAUDE.md'].text,/NEST_V1/);
    fs.writeFileSync(path.join(root,'AGENTS.md'),'STAGE2_ROOT_V2: preserve USER_NOTE.');
    fs.writeFileSync(path.join(root,'src/CLAUDE.md'),'STAGE2_NEST_V2: use public inputs.');
    tool(res,'inspect_code',inspect,'file-s2');
   }else if(step===2){
    assert.equal(current['AGENTS.md'].operation,'replace');assert.match(current['AGENTS.md'].text,/ROOT_V2/);
    assert.equal(current['src/CLAUDE.md'].operation,'replace');assert.match(current['src/CLAUDE.md'].text,/NEST_V2/);
    fs.unlinkSync(path.join(root,'src/CLAUDE.md'));
    tool(res,'run_project_check',{resource_id:resource.id,script:'assert 3 == 4, "STAGE2_REAL_FAILURE"',purpose:'exploration'},'file-failure');
   }else if(step===3){
    assert.equal(current['src/CLAUDE.md'].operation,'remove');assert.equal(value.ok,false);
    assert.equal(value.verification.status,'failed');assert.match(JSON.stringify(value.diagnostics),/STAGE2_REAL_FAILURE/);
    assert.equal(value.timingsMs,undefined);failedId=value._harnessEvidence.actionId;failedModel=value;
    tool(res,'run_project_check',{resource_id:resource.id,script:'assert 2 + 2 == 4',purpose:'exploration'},'file-pass');
   }else{
    assert.equal(value.ok,true);assert.ok(body.messages.some(m=>m.role==='tool'&&String(m.content).includes('STAGE2_REAL_FAILURE')));
    assert.equal(events(body).filter(r=>r.path==='AGENTS.md').length,2);
    assert.equal(events(body).filter(r=>r.path==='src/CLAUDE.md').length,3);
    say(res,'文件说明已逐项增改删；真实失败保持留档，后续成功检查没有抹掉它。USER_NOTE 保留。');
   }
   step++;
  }catch(e){faults.push(e.stack);say(res,'第二阶段专项断言失败；原始记录保留。');}return true;
 });
 const finishRun=async text=>{
  const prior=(await get(route+'/progress')).runtime?.run_id;
  await post(route+'/send',{text});
  await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(prior)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,180000);
  assert.deepEqual(faults,[]);assert.equal((await get(route+'/progress')).runtime.state,'completed');
 };
 try{
  await finishRun('只读核对文件说明的增改删，执行两条固定检查并如实报告失败，不改工程源码。');
  assert.equal(step,5);
  const raw=load(path.join(out,'data/runs',thread.id,'evidence-output',failedId+'.json'));
  assert.equal(raw.ok,false);assert.deepEqual(raw.diagnostics,failedModel.diagnostics);
  assert.deepEqual(raw.verification,failedModel.verification);
  assert.match(fs.readFileSync(path.join(root,'src/api.py'),'utf8'),/USER_NOTE/);
  passed.push('file updates: root baseline once; successful nested touch; per-file replace/remove; real failure and raw evidence remain');
  await restartBackend();step=0;
  setFixture((body,res,tool)=>{
   try{
    wire.push(structuredClone(body));const current=latest(body);
    assert.equal(events(body).filter(r=>r.path==='AGENTS.md'&&r.operation==='set').length,1);
    assert.equal(current['src/CLAUDE.md'].operation,'remove');
    if(step===0){assert.match(current['AGENTS.md'].text,/ROOT_V2/);fs.unlinkSync(path.join(root,'AGENTS.md'));tool(res,'inspect_code',inspect,'file-resume');}
    else{assert.equal(current['AGENTS.md'].operation,'remove');say(res,'重启续接正常；根说明删除也已送达，旧失败仍可审查。');}step++;
   }catch(e){faults.push(e.stack);say(res,'续接断言失败。');}return true;
  });
  await finishRun('补充：继续只读核对当前说明；保留先前失败证据。');assert.equal(step,2);
  fs.writeFileSync(path.join(root,'AGENTS.md'),'STAGE2_ROOT_V3: preserve USER_NOTE.');step=0;
  setFixture((body,res)=>{try{wire.push(structuredClone(body));const row=latest(body)['AGENTS.md'];assert.equal(row.operation,'set');assert.match(row.text,/ROOT_V3/);say(res,'重新创建的说明已作为当前文件来源加载，旧记录保留。');step++;}catch(e){faults.push(e.stack);say(res,'重新创建断言失败。');}return true;});
  await finishRun('补充：检查重新创建的根说明，给出事实总结即可。');assert.equal(step,1);
  assert.equal((await get(route+'/execution')).next.contextLimit,131072);
  passed.push('restart/resume: no duplicate baseline; later root deletion and recreation delivered; 131072 retained');
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'none',write:false,execute:false,confirm:true});
  setFixture((body,res)=>{try{wire.push(structuredClone(body));assert.ok(!JSON.stringify(body).includes('STAGE2_ROOT_'));assert.equal(latest(body)['AGENTS.md'].operation,'remove');say(res,'授权已撤销，旧说明正文未发送；本地原始审查留档。');}catch(e){faults.push(e.stack);say(res,'撤权断言失败。');}return true;});
  await finishRun('补充：只报告当前可访问范围，不读取已撤销的工程。');
  const stored=load(path.join(out,'data/runs',thread.id,'session.json'));
  assert.ok(JSON.stringify(stored.msgs).includes('STAGE2_ROOT_V3'));
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
  setFixture((body,res)=>{try{wire.push(structuredClone(body));assert.match(latest(body)['AGENTS.md'].text,/ROOT_V3/);say(res,'重新授权后已加载当前根说明，原失败和用户备注继续保留。');}catch(e){faults.push(e.stack);say(res,'重新授权断言失败。');}return true;});
  await finishRun('补充：只读核对重新授权后的当前说明。');
  passed.push('revocation: historical rule text withheld from provider but raw session retained; regrant restores current file');
 }finally{setFixture(null);}
 fs.writeFileSync(path.join(out,'file-update-wire.json'),JSON.stringify(wire,null,2));
 fs.writeFileSync(path.join(out,'file-update-case.json'),JSON.stringify({thread:thread.id,project:project.id,resource:resource.id,title:thread.title,failedId},null,2));
 await wait(`!!document.querySelector('[data-conversation-id="${thread.id}"] > button')`);
 await js(`document.querySelector('[data-conversation-id="${thread.id}"] > button').click()`);
 await wait("document.querySelector('.conversation-timeline')?.innerText.includes('重新授权后')");
 await js("document.querySelectorAll('.tool-activity-group:not([open]) > summary').forEach(s=>s.click())");
 await wait("!!document.querySelector('[aria-label=审查这次调用]')");
 await js("document.querySelector('[aria-label=审查这次调用]').click()");
 await wait("!!document.querySelector('.evidence-inspector [data-action-id]')");
 await wait("document.querySelector('.evidence-inspector')?.getBoundingClientRect().width>0");
 await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
 fs.writeFileSync(path.join(out,'stage2-review.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
 fs.writeFileSync(path.join(out,'stage2-review-dom.txt'),await js("document.querySelector('.evidence-inspector').innerText"));
 assert.equal(win.isVisible(),false);
 passed.push('renderer retained historical call review after file-source updates and backend restart');
};
