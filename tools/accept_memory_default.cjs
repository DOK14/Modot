// Hidden Electron -> actual IPC/backend/L0 tools -> deterministic HTTP provider.
// No external LLM and no product loop additions.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture,restartBackend})=>{
 const wire=[],errors=[],cases=[];let label='',handler;
 const route=t=>'/api/v2/conversations/threads/'+t.id;
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const latest=b=>JSON.parse([...b.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
 setFixture((b,res,tool)=>{wire.push({case:label,body:structuredClone(b)});Promise.resolve().then(()=>handler(b,res,tool)).catch(e=>{errors.push(e.stack);say(res,'专项断言失败，保留现场。');});return true;});
 async function create(project,title,resource){const t=await post('/api/v2/conversations/threads',{projectId:project.id,title});await post(route(t)+'/scope',{projectId:project.id,resourceIds:[resource.id]});const c=await get(route(t)+'/execution');await post(route(t)+'/execution',{expectedRevision:c.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});cases.push(t);return t;}
 async function run(t,text,fn){label=t.title;handler=fn;const previous=(await get(route(t)+'/progress')).runtime?.run_id;await post(route(t)+'/send',{text});await wait(`window.workbench.request({path:${JSON.stringify(route(t)+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(previous)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,180000);assert.deepEqual(errors,[]);assert.equal((await get(route(t)+'/execution')).next.contextLimit,131072);}
 async function setup(name){const project=await post('/api/v2/projects',{name});const folder=path.join(out,'default-memory-projects',project.id);fs.mkdirSync(folder,{recursive:true});fs.writeFileSync(path.join(folder,'sample.py'),'VALUE = 4\n');for(const args of [['init','-b','agent/memory-default'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:folder,windowsHide:true});fs.appendFileSync(path.join(folder,'sample.py'),'# USER_DIRTY_MUST_REMAIN\n');const resource=await post('/api/v2/projects/'+project.id+'/resources',{kind:'code',path:folder});await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:false,execute:false,confirm:true});return {project,resource,folder,original:fs.readFileSync(path.join(folder,'sample.py'),'utf8')};}
 async function change(t,payload){const view=await get(route(t)+'/memory');const node=view.nodes.find(n=>n.id===payload.id);return post(route(t)+'/memory',{expectedRevision:node?.storeRevision??view.revision,...payload});}
 const base=await setup('默认会话采集与三级升格验收');
 const a=await create(base.project,'01 · 只读源码下采集、增量更新和反例尝试',base.resource);
 const b=await create(base.project,'02 · 独立复发与项目采纳',base.resource);
 let step=0,fact;
 await run(a,'整理本会话得到的可复用记录，不修改源码。', (body,res,tool)=>{
  if(step===0){step++;assert.ok(!body.tools.some(t=>t.function?.name==='organize_memory_fact'));return tool(res,'use_tool_group',{group:'memory'},'default-group');}
  if(step===1){step++;assert.equal(latest(body).ok,true);assert.ok(body.tools.some(t=>t.function?.name==='organize_memory_fact'));return tool(res,'organize_memory_fact',{title:'可复用约定',body:'DEFAULT_SESSION_FACT',weight:37,entryType:'rule'},'default-collect');}
  if(step===2){step++;fact=latest(body);assert.equal(fact.scope,'session');assert.ok(JSON.stringify(body.messages).includes('DEFAULT_SESSION_FACT'));return tool(res,'organize_memory_fact',{id:fact.id,expectedVersion:1,title:'可复用约定',body:'DEFAULT_SESSION_FACT_UPDATED',weight:37,entryType:'rule'},'default-update');}
  if(step===3){step++;assert.equal(latest(body).version,2);assert.ok(JSON.stringify(body.messages).includes('DEFAULT_SESSION_FACT_UPDATED'));return tool(res,'record_memory_evidence',{id:fact.id,kind:'challenge',attempt:'Consider the same convention with an independent caller and an empty input',outcome:'not_found'},'default-challenge');}
  assert.equal(latest(body).ok,true);say(res,'已保存本会话记忆并记录具体反例尝试；尚未升格，不修改源码。');
 });
 assert.ok(!(await get(route(b)+'/memory')).nodes.some(n=>n.id===fact.id));
 assert.equal(fs.readFileSync(path.join(base.folder,'sample.py'),'utf8'),base.original);
 const before=(await get(route(a)+'/memory')).selectionVersion;
 await run(a,'查看已保存资料，不产生新的维护动作。',(body,res)=>{assert.ok(JSON.stringify(body.messages).includes('DEFAULT_SESSION_FACT_UPDATED'));say(res,'读取现有会话资料；带入不等于采用。');});
 assert.equal((await get(route(a)+'/memory')).selectionVersion,before);
 const local=path.join(out,'data/runs/workbench/memory-trees','session-'+a.id+'.json');assert.ok(fs.existsSync(local));
 await restartBackend();assert.ok((await get(route(a)+'/memory')).nodes.some(n=>n.id===fact.id&&n.version===2));assert.ok(!(await get(route(b)+'/memory')).nodes.some(n=>n.id===fact.id));
 await post(`/api/v2/projects/${base.project.id}/resources/${base.resource.id}/permission`,{permission:'read',write:false,execute:true,confirm:true});
 async function check(t,resource){let started=false,opId;await run(t,'在隔离环境执行一次实际检查；不要更改源码。',(body,res,tool)=>{if(!started){started=true;return tool(res,'run_project_check',{resource_id:resource.id,script:'from pathlib import Path\nassert "VALUE = 4" in Path("sample.py").read_text(encoding="utf8")\nassert 2 + 2 == 4\nprint("INDEPENDENT_CHECK_OK")',purpose:'exploration',timeout:30,yield_time_ms:3000},'default-check');}const result=latest(body);opId=opId||result.operationId;if(result.process?.state==='running'||result.process?.state==='starting'){return tool(res,'read_check_output',{resource_id:resource.id,process_id:result.process.id||result.processId,wait_ms:1000},'default-poll-'+wire.length);}assert.equal(result.process?.exitCode,0,JSON.stringify(result));say(res,'实际检查已完成，回执可核对；不声称它证明所有记忆都适用。');});const operations=(await get(route(t)+'/code-operations')).operations;const op=operations.find(o=>o.id===opId)||operations.find(o=>o.operation==='check'&&o.state==='completed');assert.ok(op,JSON.stringify(operations));return op.id;}
 const checkA=await check(a,base.resource),checkB=await check(b,base.resource);
 await change(a,{operation:'evidence',id:fact.id,kind:'human-confirmed',note:'用户确认约定在此适用范围可复用'});
 const use=async(thread,op)=>change(a,{operation:'evidence',id:fact.id,kind:'applied',conversationId:thread.id,operationId:op,note:'独立任务实际使用了记录的约定，关联实际检查'});
 await use(a,checkA);await use(a,checkA);const insufficient=await change(a,{operation:'promote',id:fact.id});assert.equal(insufficient.qualification.eligible,false);
 await use(b,checkB);let proposal=await change(a,{operation:'promote',id:fact.id});assert.equal(proposal.qualification.eligible,true);
 assert.ok(!(await get(route(b)+'/memory')).nodes.some(n=>n.body==='DEFAULT_SESSION_FACT_UPDATED'));
 let adopted=await change(a,{operation:'adopt',proposalId:proposal.proposal.id});const projectId=adopted.id;
 assert.ok((await get(route(b)+'/memory')).nodes.some(n=>n.id===projectId&&n.scope==='project'&&n.weight===37));
 const other=await setup('习惯跨项目与来源隔离验收');const c=await create(other.project,'03 · 第二项目适用与跨项目习惯',other.resource);
 assert.ok(!(await get(route(c)+'/memory')).nodes.some(n=>n.body==='DEFAULT_SESSION_FACT_UPDATED'));
 assert.equal((await change(a,{operation:'promote',id:projectId})).qualification.eligible,false);
 await post(`/api/v2/projects/${other.project.id}/resources/${other.resource.id}/permission`,{permission:'read',write:false,execute:true,confirm:true});const checkC=await check(c,other.resource);
 await change(a,{operation:'evidence',id:projectId,kind:'applied',conversationId:c.id,operationId:checkC,note:'第二项目独立任务采用同一通用约定'});
 await change(a,{operation:'evidence',id:projectId,kind:'challenge',attempt:'A conflicting public caller would refute this rule',outcome:'found'});
 assert.equal((await change(a,{operation:'promote',id:projectId})).qualification.eligible,false);
 await change(a,{operation:'evidence',id:projectId,kind:'resolve-counterexample',note:'用户核对具体反例不在该约定适用范围'});
 proposal=await change(a,{operation:'promote',id:projectId});assert.equal(proposal.qualification.eligible,true);
 // Exercise the existing human adoption button, not just the backend route.
 await js(`document.querySelector('button[aria-label="记忆"]').click()`);
 await wait(`Array.from(document.querySelector('[aria-label="记忆会话"]').options).some(o=>o.value==='${a.id}')`);
 await js(`(()=>{const e=document.querySelector('[aria-label="记忆会话"]');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,'${a.id}');e.dispatchEvent(new Event('change',{bubbles:true}));})()`);
 await wait(`!!document.querySelector('#memory-tab-project')`);
 await js(`document.querySelector('#memory-tab-project').click()`);
 await wait(`!!document.querySelector('[data-memory-id="${projectId}"]')`);
 await js(`document.querySelector('[data-memory-id="${projectId}"]').click()`);
 await wait(`Array.from(document.querySelectorAll('.memory-node-detail summary')).some(s=>s.textContent==='升格与采纳记录')`);
 await js(`Array.from(document.querySelectorAll('.memory-node-detail summary')).find(s=>s.textContent==='升格与采纳记录').click()`);
 await wait(`Array.from(document.querySelectorAll('.memory-node-detail button')).some(b=>b.textContent==='采纳到跨项目习惯')`);
 await js(`Array.from(document.querySelectorAll('.memory-node-detail button')).find(b=>b.textContent==='采纳到跨项目习惯').click()`);
 await wait(`!document.querySelector('.memory-node-detail')`);
 let habits=(await get(route(c)+'/memory')).nodes.filter(n=>n.scope==='habit');assert.equal(habits.length,1);const habit=habits[0];assert.equal(habit.weight,37);assert.ok(habit.sources.every(s=>s.projectId===other.project.id));
 await restartBackend();assert.ok((await get(route(c)+'/memory')).nodes.some(n=>n.id===habit.id));
 await run(c,'读取当前可见的已采纳习惯，不修改源码。',(body,res)=>{const memory=body.messages.find(m=>m.role==='system'&&m.content?.startsWith('【Harness 双树记忆：'));assert.ok(memory?.content.includes('DEFAULT_SESSION_FACT_UPDATED'));assert.equal(memory.content.split('DEFAULT_SESSION_FACT_UPDATED').length-1,1);assert.ok(!memory.content.includes(base.folder));say(res,'已读取通用习惯；原项目私有证据没有被当作授权。');});
 await change(c,{operation:'mode',mode:'off'});const off=await request(route(c)+'/memory',{operation:'evidence',id:habit.id,kind:'human-confirmed'});assert.notEqual(off.status,200);await run(c,'只报告当前读取状态。',(body,res)=>{assert.ok(!body.messages.some(m=>m.role==='system'&&m.content?.startsWith('【Harness 双树记忆：')&&m.content.includes('DEFAULT_SESSION_FACT_UPDATED')));say(res,'当前已关闭自动带入。');});
 await post(`/api/v2/projects/${base.project.id}/resources/${base.resource.id}/permission`,{permission:'none',write:false,execute:false,confirm:true});const revoked=(await get(route(a)+'/memory')).nodes.filter(n=>n.id===fact.id||n.id===projectId);assert.ok(revoked.every(n=>n.body===''&&n.reason==='permission'));
 assert.equal(fs.readFileSync(path.join(base.folder,'sample.py'),'utf8'),base.original);assert.equal(fs.readFileSync(path.join(other.folder,'sample.py'),'utf8'),other.original);
 fs.writeFileSync(path.join(out,'memory-default-wire.json'),JSON.stringify(wire,null,2));fs.writeFileSync(path.join(out,'memory-default-cases.json'),JSON.stringify({cases,factId:fact.id,projectId,habitId:habit.id,checks:[checkA,checkB,checkC]},null,2));
 await js(`document.querySelector('button[aria-label="记忆"]').click()`);await wait(`!!document.querySelector('.memory-context-bar')`);fs.writeFileSync(path.join(out,'memory-default-preview.png'),(await win.webContents.capturePage()).toPNG());
 passed.push('default memory: readonly source collection/update, actual versioned contexts, independent use, project/habit human adoption, unchanged weight, counterexamples, no private-evidence leak, strong restart, off/revocation, preserved user changes; 131072');
 setFixture(null);
};
