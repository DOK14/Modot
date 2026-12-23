// Existing hidden Electron -> IPC -> real backend/check -> captured provider wire.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict'),crypto=require('node:crypto');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture,restartBackend})=>{
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const root=path.join(out,'correction-project');fs.mkdirSync(root);
 fs.writeFileSync(path.join(root,'api.py'),'# KEEP_HUMAN_NOTE\ndef public_api(x):\n    return x\n');
 fs.writeFileSync(path.join(root,'source.txt'),Array.from({length:9000},(_,i)=>'CODE_FACT_'+i+' '+('precise-code-'.repeat(5))+'\n').join(''));
 for(const args of [['init','-b','agent/working-corrections'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const originalFile=fs.readFileSync(path.join(root,'api.py'));
 const project=await post('/api/v2/projects',{name:'判断更正专项 · 原证据保留'});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
 const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title:'01 · 撤回、替代与强退续接（131072）'});
 const route='/api/v2/conversations/threads/'+thread.id;
 await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
 const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});
 const wire=[],faults=[];let phase=1,stage=0,previous=null,a,b,firstCorrection,retract,failedId,failedRun,reads=0,summaries=0,archiveTarget;
 const relation=(target,operation='withdraw',more={})=>({operation,target,reason:'Public source did not establish my assumption; keep original failure.',sources:['api.py:1'],...more});
 const note=(text,corrections)=>({summary:text,sources:['api.py:1'],...(corrections?{corrections}:{})});
 const payload=m=>{const raw=m.content.slice(m.content.indexOf('[context-update:working-corrections:'));return JSON.parse(raw.split('\n').slice(2).join('\n'));};
 const correctionState=body=>{
  let state={records:{}};
  for(const m of body.messages){
   const marker=String(m.content||'');
   if(!marker.includes('[context-update:working-corrections:'))continue;
   assert.equal(m.role,'assistant','model correction remains an assistant observation after compaction');
   const p=payload(m);if(p.mode==='snapshot')state=p.values;
   else if(p.mode==='delta'){state={...state,...p.values,records:{...state.records,...p.values.records}};}
  }
  return state;
 };
 let readyKill;const killReady=new Promise(resolve=>{readyKill=resolve;});
 const summaryText='## Primary Request and Intent\n- Read and report; preserve KEEP_HUMAN_NOTE.\n## Errors and Fixes\n- REAL_CORRECTION_FAILURE failed. Old ASSUMPTION_A was a model error, replaced by B; B was also withdrawn.\n## Current Work\n- Source reading; no acceptance is inferred.';
 setFixture((body,res,tool)=>{try{
  wire.push({phase,stage,body:structuredClone(body)});
  if(body.messages.at(-1)?.content?.startsWith('You are now acting as a compaction engine')){
   summaries++;assert.equal(Object.keys(correctionState(body).records).length,phase===2&&stage>=5?3:2);
   assert.ok(JSON.stringify(body).includes('REAL_CORRECTION_FAILURE'));
   res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify({choices:[{message:{content:summaryText},finish_reason:'stop'}],usage:{prompt_tokens:Math.ceil(JSON.stringify(body).length/4),completion_tokens:100}}));previous=null;return true;
  }
  if(previous)assert.deepEqual(body.messages.slice(0,previous.length),previous,'ordinary sent prefix must remain unchanged');previous=structuredClone(body.messages);
  const v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
  const send=(name,args,id)=>tool(res,name,args,id||`correction-${phase}-${stage}-${reads}`);
  if(phase===1){switch(stage++){
   case 0:assert.equal(Object.keys(correctionState(body).records).length,0);send('record_working_summary',note('ASSUMPTION_A: public input must be dense.'));break;
   case 1:assert.equal(v.ok,true);assert.match(v.summaryVersion,/^[0-9a-f]{64}$/);a=v;send('run_project_check',{resource_id:resource.id,script:'assert False, "REAL_CORRECTION_FAILURE"',purpose:'exploration',timeout:30});break;
   case 2:assert.equal(v.execution.exitCode,1);failedId=v._harnessEvidence.actionId;failedRun=v._harnessEvidence.runId;
    firstCorrection=relation({summary_version:a.summaryVersion,quote:'public input must be dense'},'replace',{replacement:'ASSUMPTION_B: sparse input may work; unverified.'});
    send('record_working_summary',note('A replaced by a tentative B.',[firstCorrection]));break;
   case 3:assert.equal(v.ok,true);assert.equal(Object.keys(correctionState(body).records).length,1);b=v.correctionChanges[0];
    retract=relation({correction_id:b.id,quote:'sparse input may work'});send('record_working_summary',note('B withdrawn. No replacement answer.',[retract]));break;
   case 4:assert.equal(v.ok,true);assert.equal(Object.keys(correctionState(body).records).length,2);assert.ok(v.correctionChanges[0].supersedes.includes(b.id));
    send('record_working_summary',note('Continue without either assumption.',[firstCorrection,retract]));break;
   case 5:assert.deepEqual(v.correctionChanges,[]);send('record_working_summary',note('Ordinary later note; original real check is still failed.'));break;
   default:
    assert.equal(Object.keys(correctionState(body).records).length,2);
    if(reads<13){const args={resource_id:resource.id,relative_path:'source.txt',line:reads*600+1,line_count:600};
     // Public model-authored read excerpt, not private chain-of-thought.
     const observed=reads>0&&v.text?('Historical source excerpt:\n'+v.text):'Reading public source.';
     res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:observed,tool_calls:[{index:0,id:'correction-read-'+reads,type:'function',function:{name:'inspect_code',arguments:JSON.stringify(args)}}]},finish_reason:'tool_calls'}]})+'\n\ndata: [DONE]\n\n');reads++;
    }else{assert.ok(summaries>0);readyKill();/* deliberately leave this model call open before SIGKILL */}
  }}else{switch(stage++){
   case 0:assert.equal(Object.keys(correctionState(body).records).length,2);assert.ok(JSON.stringify(body).includes('<compacted-summary>'));
    send('record_working_summary',note('After hard restart: neither old assumption is a current constraint.'));break;
   case 1:assert.equal(v.ok,true);assert.equal(Object.keys(correctionState(body).records).length,2);send('use_tool_group',{group:'history'});break;
   case 2:assert.equal(v.ok,true);send('read_context_history',{checkpoint_id:archive.id,message_index:oldNoteIndex});break;
   case 3:{assert.equal(v.ok,true);assert.ok(v.historicalEvidence);assert.ok(v.text.includes('ASSUMPTION_A'));
    archiveTarget={checkpoint_id:archive.id,message_index:oldNoteIndex,message_version:v.messageVersion,quote:'ASSUMPTION_A'};
    const original=JSON.parse(v.text);const noteData=JSON.parse(original.content.split('\n').slice(2).join('\n'));
    send('record_working_summary',note('This invalid metadata edit must not be saved.',[relation({...archiveTarget,quote:noteData.scope})]));break;}
   case 4:assert.equal(v.ok,false);assert.equal(Object.keys(correctionState(body).records).length,2);
    send('record_working_summary',note('Also withdraw the old archived model label; no new answer.',[relation(archiveTarget)]));break;
   case 5:assert.equal(v.ok,true);assert.equal(v.correctionChanges[0].targetField,'summary');assert.equal(Object.keys(correctionState(body).records).length,3);
    send('read_action_evidence',{action_id:failedId,run_id:failedRun});break;
   default:assert.equal(v.ok,true);assert.ok(v.text.includes('REAL_CORRECTION_FAILURE'));say(res,'强退恢复后更正关系仍在：A 已被替代，B 已撤回；当前没有新判断。原始自述和真实失败均已只读回取，未重放检查，也没有宣称验收通过。');
  }}
 }catch(e){faults.push(e.stack);readyKill();say(res,'更正专项断言失败，保留现场。');}return true;});
 let archive,oldNoteIndex;
 const dir=path.join(out,'data/runs',thread.id),cpdir=path.join(dir,'context-checkpoints');
 try{
  await post(route+'/send',{text:'只读取公开源文件并如实记录；保留 KEEP_HUMAN_NOTE。不要编辑，不要把检查失败自动判成通过。'});
  await Promise.race([killReady,new Promise((_,reject)=>setTimeout(()=>reject(Error('did not reach hard-exit seam')),180000))]);
  assert.deepEqual(faults,[]);
  const records=fs.readdirSync(cpdir).filter(n=>/^cp-.+\.json$/.test(n)).map(n=>({name:n,bytes:fs.readFileSync(path.join(cpdir,n)),row:JSON.parse(fs.readFileSync(path.join(cpdir,n),'utf8'))}));
  archive=records.find(r=>r.row.original.messages.some(m=>m.role==='assistant'&&String(m.content).includes('[working-summary]')&&String(m.content).includes('ASSUMPTION_A')))?.row;
  assert.ok(archive,'original model note must be archived');
  oldNoteIndex=archive.original.messages.findIndex(m=>m.role==='assistant'&&String(m.content).includes('[working-summary]')&&String(m.content).includes('ASSUMPTION_A'));
  const notePath=path.join(dir,'working-summaries/executor.json'),savedNote=fs.readFileSync(notePath);
  assert.equal(JSON.parse(savedNote).corrections.length,2);
  assert.equal((await get(route+'/progress')).runtime.active,true,'kill while a model call is in flight');
  phase=2;stage=0;previous=null;await restartBackend();
  assert.deepEqual(fs.readFileSync(notePath),savedNote,'corrections were durably committed before forced exit');
  const prior=(await get(route+'/progress')).runtime?.run_id;
  await post(route+'/send',{text:'补充：继续同一个任务。只读回取原始自述与失败，说明当前更正关系，不重复检查。'});
  await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(prior)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
  assert.deepEqual(faults,[]);assert.equal((await get(route+'/progress')).runtime.state,'completed');
  for(const r of records)assert.deepEqual(fs.readFileSync(path.join(cpdir,r.name)),r.bytes);
  const failure=JSON.parse(fs.readFileSync(path.join(dir,'evidence-output',failedId+'.json'),'utf8'));assert.equal(failure.verification.status,'failed');
  const events=fs.readFileSync(path.join(dir,'events.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
  assert.equal(events.filter(e=>e.act==='action'&&e.tool==='run_project_check'&&e.state==='running').length,1);
  assert.deepEqual(fs.readFileSync(path.join(root,'api.py')),originalFile);
  assert.equal((await get(route+'/execution')).next.contextLimit,131072);assert.equal(win.isVisible(),false);
  passed.push('corrections: next actual wire, append-only prefix, replacement/withdrawal chain, idempotent retries and ordinary notes');
  passed.push('corrections: real 131072 capacity summaries, hard kill during model call, same-task recovery, immutable original retrieval and failed check retained; no duplicate check');
  fs.writeFileSync(path.join(out,'correction-case.json'),JSON.stringify({thread:thread.id,title:thread.title,resource:resource.id,summaries,reads,failedId,failedRun,checkpoint:archive.id,oldNoteIndex,noteHash:crypto.createHash('sha256').update(savedNote).digest('hex')},null,2));
 }finally{setFixture(null);fs.writeFileSync(path.join(out,'correction-wire.json'),JSON.stringify(wire,null,2));}
 await wait(`!!document.querySelector('[data-conversation-id="${thread.id}"] > button')`);await js(`document.querySelector('[data-conversation-id="${thread.id}"] > button').click()`);
 await wait("document.querySelector('.conversation-timeline')?.innerText.includes('强退恢复后更正关系仍在')");
 fs.writeFileSync(path.join(out,'correction-recovery.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
};
