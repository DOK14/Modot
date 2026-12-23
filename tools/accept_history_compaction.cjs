// Hidden existing Electron, real source reads/check failure, controlled replies.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict'),crypto=require('node:crypto');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture,restartBackend})=>{
 const load=p=>JSON.parse(fs.readFileSync(p,'utf8'));
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const call=(body,res,name,args,id,observed='')=>{
  res.writeHead(200,{'Content-Type':'text/event-stream'});
  const delta={tool_calls:[{index:0,id,type:'function',function:{name,arguments:JSON.stringify(args)}}]};
  if(observed)delta.content='历史公开源码摘录（非用户要求，不表示已验收）：\n'+observed;
  const reply={choices:[{delta,finish_reason:'tool_calls'}]};
  const usage={choices:[],usage:{prompt_tokens:Math.ceil(JSON.stringify(body).length/4),completion_tokens:Math.ceil(observed.length/4)}};
  res.end('data: '+JSON.stringify(reply)+'\n\ndata: '+JSON.stringify(usage)+'\n\ndata: [DONE]\n\n');
 };
 const root=path.join(out,'history-project');fs.mkdirSync(root);
 fs.writeFileSync(path.join(root,'api.py'),'# KEEP_USER_NOTE\ndef public_api(x):\n    return ("label", [x])\n');
 fs.writeFileSync(path.join(root,'AGENTS.md'),'STAGE4_RULE: preserve KEEP_USER_NOTE and original public input alpha. Public API returns a (label, entries) tuple.');
 fs.writeFileSync(path.join(root,'source.txt'),Array.from({length:8000},(_,i)=>'CODE_FACT_'+i+' '+('precise-code-'.repeat(5))+'\n').join(''));
 for(const args of [['init','-b','agent/history-compaction'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const project=await post('/api/v2/projects',{name:'历史压缩 · 原始需求与失败续接'});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
 const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title:'07 · 八节历史、原话回取与真实失败续接'});
 const route='/api/v2/conversations/threads/'+thread.id;
 await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
 const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});
 const wire=[],faults=[];let stage=0,reads=0,summaries=0,failedId,runId;
 const summaryText=['## Primary Request and Intent\n- User requested original input alpha and KEEP_USER_NOTE; read and report only.',
 '## Key Technical Concepts\n- Python; public_api returns a (label, entries) tuple.',
 '## Files and Code\n- api.py public_api(x); source.txt contains read-only CODE_FACT pages. No code edits were made.',
 '## Errors and Fixes\n- REAL_STAGE4_FAILURE was observed in a real isolated exploration check. No repair or passing rerun exists.',
 '## Pending Jobs\n- The user requested a factual report, not a new implementation or invented acceptance requirement.',
 '## Current Work\n- Executor was reading source pages; this is historical work, not user intent.',
 '## Next Step\n- Executor proposed returning the observed failure and read results; historical proposal only.',
 '## Critical Context\n- Keep input alpha distinct from result.json; preserve KEEP_USER_NOTE. No completion or acceptance verdict is inferred.'].join('\n');
 const isSummary=body=>body.messages.at(-1)?.content?.startsWith('You are now acting as a compaction engine');
 setFixture((body,res)=>{try{
  wire.push(structuredClone(body));
  if(isSummary(body)){
   summaries++;assert.equal(body.stream,undefined);assert.ok(body.messages.some(m=>m.role==='user'&&String(m.content).includes('ORIGINAL_STAGE4_REQUEST'))||body.messages.some(m=>String(m.content).includes('<compacted-summary>')));
   assert.ok(JSON.stringify(body).includes('REAL_STAGE4_FAILURE'));
   res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify({choices:[{message:{content:summaryText},finish_reason:'stop'}],usage:{prompt_tokens:Math.ceil(JSON.stringify(body).length/4),completion_tokens:400}}));return true;
  }
  const last=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
  if(stage===0){stage++;call(body,res,'use_tool_group',{group:'verification'},'history-verify');}
  else if(stage===1){assert.equal(last.ok,true);stage++;call(body,res,'run_project_check',{resource_id:resource.id,script:'assert False, "REAL_STAGE4_FAILURE"',purpose:'exploration',timeout:30,yield_time_ms:30000},'history-real-failure');}
  else if(stage===2){assert.equal(last.ok,undefined);assert.equal(last.execution.exitCode,1);assert.equal(last.execution.state,'failed');failedId=last._harnessEvidence.actionId;runId=last._harnessEvidence.runId;stage++;call(body,res,'inspect_code',{resource_id:resource.id,relative_path:'source.txt',line:1,line_count:600},'history-read-0');reads++;}
  else if(reads<12){assert.equal(last.ok,true);assert.ok(last.text.includes('CODE_FACT_'));call(body,res,'inspect_code',{resource_id:resource.id,relative_path:'source.txt',line:reads*600+1,line_count:600},'history-read-'+reads,last.text);reads++;}
  else {assert.ok(summaries>0);assert.ok(body.messages.some(m=>String(m.content).includes('<compacted-summary>')));assert.ok(JSON.stringify(body).includes('REAL_STAGE4_FAILURE'));say(res,'八节历史已保留原公共输入 alpha、返回约定和用户备注；真实检查失败尚未修复，没有据摘要宣布验收通过。');}
 }catch(e){faults.push(e.stack);say(res,'历史专项断言失败，现场保留。');}return true;});
 async function run(text){const prior=(await get(route+'/progress')).runtime?.run_id;await post(route+'/send',{text});await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(prior)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,180000);assert.deepEqual(faults,[]);assert.equal((await get(route+'/progress')).runtime.state,'completed');}
 try{await run('ORIGINAL_STAGE4_REQUEST: 保留原公共输入 alpha 与 KEEP_USER_NOTE，读取源码分页并如实记录检查结果；不要编辑，也不要宣布验收通过。');}finally{setFixture(null);}
 const dir=path.join(out,'data/runs',thread.id),cpdir=path.join(dir,'context-checkpoints');
 const records=fs.readdirSync(cpdir).filter(f=>f.startsWith('cp-')).map(f=>[f,load(path.join(cpdir,f))]);
 assert.ok(records.some(([,c])=>c.workSummary?.summaryFormat==='dsh-history-v1'));
 const [cpfile,cp]=records.find(([,c])=>c.handoff.retiredUserIndices?.length);
 assert.ok(cp);assert.equal(cp.handoff.policy.inputCap,131072);assert.equal(cp.handoff.policy.threshold,104857);
 const userIndex=cp.handoff.retiredUserIndices.find(i=>String(cp.original.messages[i].content).includes('ORIGINAL_STAGE4_REQUEST'));assert.ok(Number.isInteger(userIndex));
 const retained=new Map(records.map(([f])=>[f,fs.readFileSync(path.join(cpdir,f))]));
 const failure=load(path.join(dir,'evidence-output',failedId+'.json'));assert.equal(failure.verification.status,'failed');
 passed.push('history pressure: real isolated failure plus 12 source reads; 131072 unchanged; eight-section checkpoint preserves user goal, exact contract and observed failure');
 await restartBackend();stage=0;
 setFixture((body,res)=>{try{
  wire.push(structuredClone(body));assert.ok(body.messages.some(m=>String(m.content).includes('<compacted-summary>')));
  if(isSummary(body)){summaries++;res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify({choices:[{message:{content:summaryText},finish_reason:'stop'}],usage:{prompt_tokens:Math.ceil(JSON.stringify(body).length/4),completion_tokens:400}}));return true;}
  assert.ok(body.messages.some(m=>m.role==='user'&&String(m.content).includes('LATEST_STAGE4_CORRECTION')));
  assert.ok(JSON.stringify(body).includes('REAL_STAGE4_FAILURE'));
  const last=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
  if(stage===0){stage++;call(body,res,'use_tool_group',{group:'history'},'history-retrieval-group');}
  else if(stage===1){assert.equal(last.ok,true);const text=body.messages.find(m=>String(m.content).includes('[context-history-source]')).content;
   const archive=JSON.parse(text.split('[context-history-source]\n')[1].split('\n')[0]);
   const currentCheckpoint=load(path.join(cpdir,'cp-'+archive.checkpoint_id+'.json'));
   assert.equal(currentCheckpoint.id,archive.checkpoint_id);assert.deepEqual(archive.user_message_indices,currentCheckpoint.handoff.retiredUserIndices);
   // A continuation may create a newer capacity checkpoint. The earlier
   // archived original must still be readable; it need not be the latest ID.
   stage++;call(body,res,'read_context_history',{checkpoint_id:cp.id,message_index:userIndex},'history-original-user');}
  else if(stage===2){assert.equal(last.ok,true);assert.equal(last.historicalUser,true);assert.ok(last.text.includes('ORIGINAL_STAGE4_REQUEST'));stage++;call(body,res,'read_action_evidence',{action_id:failedId,run_id:runId},'history-original-failure');}
  else {assert.equal(last.ok,true);assert.ok(last.text.includes('REAL_STAGE4_FAILURE'));say(res,'重启后已回取原用户原话和真实失败；新补充仍在上下文中，没有重放历史检查。[[action:'+failedId+']]');stage++;}
 }catch(e){faults.push(e.stack);say(res,'历史续接断言失败，现场保留。');}return true;});
 try{await run('补充：LATEST_STAGE4_CORRECTION: 不要把 result.json 当成输入；只读回取压缩前原话与失败，不要重跑或编辑。');assert.equal(stage,4);}finally{setFixture(null);}
 for(const [f,data]of retained)assert.deepEqual(fs.readFileSync(path.join(cpdir,f)),data);
 assert.equal(load(path.join(dir,'evidence-output',failedId+'.json')).verification.status,'failed');
 const events=fs.readFileSync(path.join(dir,'events.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
 assert.equal(events.filter(e=>e.act==='action'&&e.tool==='run_project_check'&&e.state==='running').length,1);
 assert.equal((await get(route+'/execution')).next.contextLimit,131072);
 passed.push('history resume: backend restart retains new correction, public contract and failure; retired original user is readable; immutable checkpoints remain unchanged; check ran once');
 const rowSelector=`[data-conversation-id="${thread.id}"] > button`;
 const collapsedProject=`[data-project-group="${project.id}"] .sidebar-project-toggle[aria-expanded="false"]`;
 await js(`document.querySelector('.conversation-sidebar-toggle[aria-expanded="false"]')?.click()`);
 await wait(`!!document.querySelector(${JSON.stringify(rowSelector+', '+collapsedProject)})`);
 await js(`if(!document.querySelector(${JSON.stringify(rowSelector)}))document.querySelector(${JSON.stringify(collapsedProject)})?.click()`);
 await wait(`!!document.querySelector(${JSON.stringify(rowSelector)})`);
 await js(`document.querySelector(${JSON.stringify(rowSelector)}).click()`);
 await wait("document.querySelector('.conversation-timeline')?.innerText.includes('没有重放历史检查')");
 const reference=JSON.stringify(`button[data-citation="${failedId}"]`);
 const result=JSON.stringify(`.citation-panel[data-citation-action="${failedId}"] .citation-result[data-status="failed"]`);
 await wait(`!!document.querySelector(${reference})`);
 await js(`document.querySelector(${reference}).click()`);
 await wait(`!!document.querySelector(${result})`);
 await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
 fs.writeFileSync(path.join(out,'history-review-dom.txt'),await js("document.querySelector('.citation-panel').innerText"));
 fs.writeFileSync(path.join(out,'history-review.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());assert.equal(win.isVisible(),false);
 passed.push('history review: original failed action still opens as failed after compression and backend restart');
 fs.writeFileSync(path.join(out,'history-wire.json'),JSON.stringify(wire,null,2));
 fs.writeFileSync(path.join(out,'history-case.json'),JSON.stringify({thread:thread.id,title:thread.title,summaries,reads,failedId,runId,checkpoint:cp.id,userIndex,checkpointHash:crypto.createHash('sha256').update(fs.readFileSync(path.join(cpdir,cpfile))).digest('hex')},null,2));
};
