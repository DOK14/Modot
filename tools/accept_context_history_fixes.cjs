// Actual hidden Electron -> IPC -> Python -> isolated tools; controlled local replies.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict'),crypto=require('node:crypto');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture,restartBackend})=>{
 const load=p=>JSON.parse(fs.readFileSync(p,'utf8'));
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const wire=[],faults=[],cases=[];
 const summary='## Primary Request and Intent\n- User requested read-only source pages and an objective failure report; preserve KEEP_USER_NOTE.\n## Key Technical Concepts\n- Python; public API and exact page boundaries.\n## Files and Code\n- source.py contains MID_EQ_REPR_SENTINEL and public_api(x). No source edit has been made.\n## Errors and Fixes\n- REAL_HISTORY_FIX_FAILURE was observed in an isolated check. It remains an observed failure; no passing repair exists.\n## Pending Jobs\n- Report the requested facts; no invented acceptance requirement.\n## Current Work\n- Executor was reading source pages.\n## Next Step\n- Executor proposed a factual report, not acceptance.\n## Critical Context\n- Preserve user edits, input alpha and exact source cursors. A self-check result is not a user instruction.';
 const isSummary=b=>b.messages.at(-1)?.content?.startsWith('You are now acting as a compaction engine');
 const wrap=fn=>(body,res,tool)=>{wire.push(structuredClone(body));try{fn(body,res,tool);}catch(e){faults.push(e.stack);say(res,'专项断言失败，现场保留。');}return true;};
 const small=await post('/api/v2/conversations/threads',{title:'01 · 小窗口有效输入验收'});
 async function configure(id){const route='/api/v2/conversations/threads/'+id;const c=await get(route+'/execution');await post(route+'/execution',{expectedRevision:c.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});return route;}
 async function run(route,text){const prior=(await get(route+'/progress')).runtime?.run_id;await post(route+'/send',{text});await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(prior)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,180000);assert.deepEqual(faults,[]);return (await get(route+'/progress')).runtime.state;}
 let route=await configure(small.id);
 setFixture(wrap((body,res)=>{assert.equal(body.max_tokens,1024);say(res,'小窗口下的短请求已正常处理。');}));
 assert.equal(await run(route,'只回复一条短句。'), 'completed');assert.equal(wire.length,1);
 cases.push({thread:small.id,title:small.title});passed.push('32K API window: valid small input reaches the local provider once, 1024 output preserved, no compaction');
 fs.writeFileSync(process.env.MODOT_HISTORY_FIX_CONTROL,JSON.stringify({window:1048576}));
 const root=path.join(out,'history-fix-project');fs.mkdirSync(root);
 const line=i=>`# LINE_${String(i).padStart(5,'0')} MID_EQ_REPR_SENTINEL_${Math.floor(i/600)} `+'precise-source-'.repeat(3)+'\n';
 fs.writeFileSync(path.join(root,'source.py'),Array.from({length:9000},(_,i)=>line(i)).join(''));
 fs.writeFileSync(path.join(root,'AGENTS.md'),'Keep KEEP_USER_NOTE. Read-only source inspection and objective failure receipts; never infer acceptance.');
 for(const args of [['init','-b','agent/context-history-fixes'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const project=await post('/api/v2/projects',{name:'上下文修复 · 分页、失败与恢复'});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
 const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title:'02 · 完整分页、超限恢复与写盘失败续接'});
 route=await configure(thread.id);await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
 const dir=path.join(out,'data/runs',thread.id),cpdir=path.join(dir,'context-checkpoints'),summaryFile=path.join(dir,'context-work-summary.json');
 const events=()=>fs.readFileSync(path.join(dir,'events.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
 let stage=0,reads=0,rejectedSummary=null,summarySuccesses=0,failedId,runId,pagesVerified=0;
 function checkPages(body){
  const calls=new Map();for(const m of body.messages){for(const c of m.tool_calls||[])calls.set(c.id,c.function.name);
   if(m.role!=='tool'||calls.get(m.tool_call_id)!=='inspect_code')continue;
   const v=JSON.parse(m.content);if(v.path!=='source.py'||!v.ok)continue;
   assert.equal(v.modelExcerpt,undefined);assert.ok(!v.text.includes('tool result middle pruned'));
   assert.ok(Number.isInteger(v.startLine)&&Number.isInteger(v.endLine));
   const expected=Array.from({length:v.endLine-v.startLine+1},(_,i)=>line(v.startLine-1+i)).join('');
   assert.equal(v.text,expected);assert.ok(v.text.includes('MID_EQ_REPR_SENTINEL'));pagesVerified++;
  }
 }
 function summarize(body,res){
  checkPages(body);
  if(!rejectedSummary){rejectedSummary=structuredClone(body);res.writeHead(400,{'Content-Type':'application/json'});res.end(JSON.stringify({error:{code:'context_length_exceeded',context_window:131072,input_tokens:140000}}));return;}
  if(summarySuccesses===0)assert.ok(body.messages.length<rejectedSummary.messages.length,'overflow recovery must actually reduce prefix');
  summarySuccesses++;res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify({choices:[{message:{content:summary},finish_reason:'stop'}],usage:{prompt_tokens:Math.ceil(JSON.stringify(body).length/4),completion_tokens:220}}));
 }
 setFixture(wrap((body,res,tool)=>{
  checkPages(body);if(isSummary(body)){summarize(body,res);return;}
  const last=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
  if(stage===0){stage++;tool(res,'use_tool_group',{group:'verification'},'fix-verify-group');}
  else if(stage===1){stage++;tool(res,'run_project_check',{resource_id:resource.id,script:'assert False, "REAL_HISTORY_FIX_FAILURE"',purpose:'exploration',timeout:30},'fix-real-failure');}
  else if(stage===2){assert.equal(last.ok,false);assert.equal(last.verification.status,'failed');assert.ok(last.diagnostics);failedId=last._harnessEvidence.actionId;runId=last._harnessEvidence.runId;stage++;tool(res,'inspect_code',{resource_id:resource.id,relative_path:'source.py',line:1,line_count:600},'fix-page-0');reads++;}
  else if(reads<14){tool(res,'inspect_code',{resource_id:resource.id,relative_path:'source.py',line:reads*600+1,line_count:600},'fix-page-'+reads);reads++;}
  else{assert.ok(summarySuccesses>0);assert.ok(JSON.stringify(body).includes('REAL_HISTORY_FIX_FAILURE'));say(res,'完整源码分页、真实失败和摘要超限恢复均已核对；没有宣布验收通过。');}
 }));
 assert.equal(await run(route,'ORIGINAL_HISTORY_FIX_REQUEST: 只读完整源码分页并报告真实失败，保留输入 alpha 与 KEEP_USER_NOTE。不要编辑，不要把自测当验收。'),'completed');
 assert.ok(pagesVerified>0);assert.ok(summarySuccesses>0);assert.ok(events().some(e=>e.act==='context_summary_recovery'));
 const committed=load(summaryFile);assert.ok(committed.checkpointId);assert.equal(committed.candidateVersion,load(path.join(cpdir,'cp-'+committed.checkpointId+'.json')).candidateVersion);
 assert.equal(fs.readdirSync(cpdir).filter(n=>n.startsWith('p-')&&n.endsWith('-latest.json')).length,0);
 const failure=load(path.join(dir,'evidence-output',failedId+'.json'));assert.equal(failure.ok,false);
 passed.push('paged source is byte-exact in actual provider inputs; summary HTTP 400 reduces prefix; failure diagnostics and immutable checkpoint survive');
 const savedSummary=fs.readFileSync(summaryFile),retained=new Map(fs.readdirSync(cpdir).filter(n=>n.startsWith('cp-')).map(n=>[n,fs.readFileSync(path.join(cpdir,n))]));
 // A real Windows read-only destination makes os.replace fail at publication.
 assert.ok(path.resolve(summaryFile).startsWith(path.resolve(out)+path.sep));fs.chmodSync(summaryFile,0o444);
 let extra=0;
 setFixture(wrap((body,res,tool)=>{checkPages(body);if(isSummary(body)){summarize(body,res);return;}
  if(extra<24){tool(res,'inspect_code',{resource_id:resource.id,relative_path:'source.py',line:(extra%14)*600+1,line_count:600},'disk-page-'+extra);extra++;}
  else say(res,'未触发预期写盘边界。');
 }));
 let stopped;try{stopped=await run(route,'补充：DISK_FAILURE_BOUNDARY，只读继续分页，仍保留真实失败，不做代码修改。');}finally{fs.chmodSync(summaryFile,0o666);}
 assert.notEqual(stopped,'completed');assert.ok(events().some(e=>e.act==='context_blocked'));
 assert.deepEqual(fs.readFileSync(summaryFile),savedSummary);
 assert.equal(fs.readdirSync(cpdir).filter(n=>n.startsWith('p-')&&n.endsWith('-latest.json')).length,0);
 passed.push('real failed atomic replacement preserves the previous sole commit; no second pointer or model continuation after publish failure');
 await restartBackend();
 setFixture(wrap((body,res)=>{checkPages(body);if(isSummary(body)){summarize(body,res);return;}
  assert.ok(JSON.stringify(body).includes('REAL_HISTORY_FIX_FAILURE'));assert.ok(JSON.stringify(body).includes('RECOVER_CURRENT_CORRECTION'));
  say(res,'写盘恢复后已沿用原历史与真实失败，没有重放检查；RECOVER_CURRENT_CORRECTION 已保留。');
 }));
 assert.equal(await run(route,'补充：RECOVER_CURRENT_CORRECTION，恢复只读汇报，保留原失败；不要重跑或编辑。'),'completed');
 for(const [n,b]of retained)assert.deepEqual(fs.readFileSync(path.join(cpdir,n)),b);
 assert.equal(events().filter(e=>e.act==='action'&&e.tool==='run_project_check'&&e.state==='running').length,1);
 assert.equal((await get(route+'/execution')).next.contextLimit,131072);
 assert.equal(load(path.join(dir,'evidence-output',failedId+'.json')).verification.status,'failed');
 passed.push('backend restart resumes after publication failure; current correction retained; original failed check executes exactly once; context setting remains 131072');
 setFixture(null);
 cases.push({thread:thread.id,title:thread.title,failedId,runId});
 fs.writeFileSync(path.join(out,'history-fixes-wire.json'),JSON.stringify(wire,null,2));
 fs.writeFileSync(path.join(out,'history-fixes-cases.json'),JSON.stringify({cases,pagesVerified,reads,extra,summarySuccesses,rejectedSummaryMessages:rejectedSummary.messages.length,visible:win.isVisible()},null,2));
 await wait(`!!document.querySelector('[data-conversation-id="${thread.id}"] > button')`);await js(`document.querySelector('[data-conversation-id="${thread.id}"] > button').click()`);
 await wait("document.querySelector('.conversation-timeline')?.innerText.includes('RECOVER_CURRENT_CORRECTION')");
 // Open the retained round through the ordinary audit UI, independent of the
 // main feed's current history page after the two later continuation requests.
 await require('./open_timeline_evidence.cjs')(js,wait);
 await wait(`!!document.querySelector('.evidence-inspector select[aria-label="审查轮次"] option[value="${runId}"]')`);
 await js(`(()=>{const e=document.querySelector('.evidence-inspector select[aria-label="审查轮次"]');e.value=${JSON.stringify(runId)};e.dispatchEvent(new Event('change',{bubbles:true}));})()`);
 const target="document.querySelector('.evidence-inspector li .evidence-status[data-state=failed]')?.closest('li')?.querySelector('button')";
 await wait('!!('+target+')');await js('('+target+').click()');await wait(`!!document.querySelector('.evidence-inspector [data-action-id="${failedId}"]')`);
 await wait("document.querySelector('.evidence-inspector')?.innerText.includes('失败')");
 fs.writeFileSync(path.join(out,'history-fixes-review-dom.txt'),await js("document.querySelector('.evidence-inspector').innerText"));
 fs.writeFileSync(path.join(out,'history-fixes-review.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());assert.equal(win.isVisible(),false);
 passed.push('original failed action opens correctly in single-call review after backend restart');
 fs.writeFileSync(path.join(out,'history-fixes-wire.json'),JSON.stringify(wire,null,2));
 fs.writeFileSync(path.join(out,'history-fixes-cases.json'),JSON.stringify({cases,pagesVerified,reads,extra,summarySuccesses,rejectedSummaryMessages:rejectedSummary.messages.length,visible:win.isVisible()},null,2));
};
