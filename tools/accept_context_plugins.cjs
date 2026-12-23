// Actual hidden Electron -> IPC -> Python -> local HTTP provider. No external LLM.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture,restartBackend})=>{
 const wire=[],errors=[],cases=[];
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 let label='';
 const fixture=fn=>(body,res,tool)=>{wire.push({label,body:structuredClone(body)});try{fn(body,res,tool);}catch(e){errors.push(e.stack);say(res,'专项断言失败，现场保留。');}return true;};
 const load=p=>JSON.parse(fs.readFileSync(p,'utf8'));
 async function configure(t){const r='/api/v2/conversations/threads/'+t.id;const c=await get(r+'/execution');await post(r+'/execution',{expectedRevision:c.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});return r;}
 async function run(r,text){const prior=(await get(r+'/progress')).runtime?.run_id;await post(r+'/send',{text});await wait(`window.workbench.request({path:${JSON.stringify(r+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(prior)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);assert.deepEqual(errors,[]);return (await get(r+'/progress')).runtime.state;}
 const latest=b=>JSON.parse([...b.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
 const snapshots=b=>b.messages.filter(m=>m.content?.startsWith('[context-update:runtime-facts:')).map(m=>JSON.parse(m.content.split('\n').slice(2).join('\n')));
 const currentFacts=b=>snapshots(b).reduce((current,note)=>{
  const next=note.mode==='delta'?{...current,...note.facts}:note.facts;
  for(const name of note.removedFacts||[])delete next[name];
  return next;
 },{});
 const contextFact=(b,pid)=>currentFacts(b)['plugin.'+pid+'.context.notes'];
 const count=b=>snapshots(b).length;
 const source=path.resolve(__dirname,'../examples/context-notes');
 const preview=await post('/api/v2/plugins/preview',{path:source});
 const installed=await post('/api/v2/plugins/install',{path:source,fingerprint:preview.fingerprint});
 assert.equal(installed.contextEnabled,false);assert.equal(installed.contextStores[0].name,'notes');
 const pid=installed.id,read='ctx_'+pid+'_notes_read',write='ctx_'+pid+'_notes_write';
 const t=await post('/api/v2/conversations/threads',{title:'01 · 插件便签、版本冲突与续接恢复'});cases.push(t);
 const route=await configure(t);label='disabled';
 setFixture(fixture((b,res)=>{assert.equal(contextFact(b,pid),undefined);assert.ok(!JSON.stringify(b.tools).includes('ctx_'+pid));say(res,'插件尚未启用，不提供便签或工具。');}));
 assert.equal(await run(route,'只报告当前数据，不修改任何项目文件。'),'completed');
 passed.push('installed-but-disabled context plugin contributes no provider or tool');
 // Use the actual extension page and its ordinary component toggle.
 await js("document.querySelector('.surface-navigation [aria-label=插件管理]').click()");
 await wait(`!!document.querySelector('[data-plugin-id="${pid}"]')`);
 await js(`document.querySelector('button[data-plugin-id="${pid}"]').click()`);
 const toggle='input[aria-label="启用上下文状态 session-notes"]';
 await wait(`!!document.querySelector(${JSON.stringify(toggle)})`);
 await js(`document.querySelector(${JSON.stringify(toggle)}).click()`);
 await wait(`window.workbench.request({path:'/api/v2/plugins'}).then(r=>r.body.plugins.some(p=>p.id==='${pid}'&&p.contextEnabled))`);
 await js("document.querySelector('dialog[open] header button').click()");
 passed.push('existing extension UI exposes and enables the data-only context component');
 const userFile=path.join(out,'user-project');fs.mkdirSync(userFile);
 fs.writeFileSync(path.join(userFile,'shared.py'),'USER_DIRTY_CONTENT = 42\n');
 for(const args of [['init','-b','agent/context-plugin'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:userFile,windowsHide:true});
 fs.appendFileSync(path.join(userFile,'shared.py'),'# KEEP_UNCOMMITTED_USER_EDIT\n');
 const dirty=fs.readFileSync(path.join(userFile,'shared.py'));
 const project=await post('/api/v2/projects',{name:'上下文插件隔离验收'});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:userFile});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:false,execute:true,confirm:true});
 await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
 const value={observations:['真实失败需要如实报告'],implementationChoice:'保留两个不同入口，不是用户要求',selfCheck:'尚未验证'};
 let stage=0,firstCount;
 label='enabled';
 setFixture(fixture((b,res,tool)=>{
  const fact=contextFact(b,pid);assert.ok(fact);assert.equal(fact.trust,'plugin-data');
  assert.equal(currentFacts(b)['host.permissions'].value.automaticWriteback,false);
  if(stage===0){firstCount=count(b);assert.equal(fact.value.revision,0);stage++;tool(res,'use_tool_group',{group:'plugins'},'ctx-group');}
  else if(stage===1){assert.equal(count(b),firstCount);assert.ok(b.tools.some(t=>t.function.name===write));stage++;tool(res,write,{value,expected_revision:0},'ctx-write');}
  else if(stage===2){assert.equal(latest(b).revision,1);assert.deepEqual(fact.value.value,value);assert.equal(count(b),firstCount+1);const update=snapshots(b).at(-1);assert.equal(update.mode,'delta');assert.deepEqual(Object.keys(update.facts),['plugin.'+pid+'.context.notes']);stage++;tool(res,read,{},'ctx-read');}
  else if(stage===3){assert.deepEqual(latest(b).value,value);assert.equal(count(b),firstCount+1);stage++;tool(res,write,{value:{observations:['STALE_OVERWRITE']},expected_revision:0},'ctx-stale');}
  else if(stage===4){assert.equal(latest(b).ok,false);assert.ok(JSON.stringify(latest(b)).includes('context_conflict'));assert.deepEqual(fact.value.value,value);stage++;tool(res,'run_project_check',{resource_id:resource.id,script:'from pathlib import Path\np=Path("shared.py")\np.write_text("MUST_NOT_REACH_USER_SOURCE")',purpose:'exploration',timeout:30},'ctx-isolation');}
  else{assert.equal(latest(b).execution.executed,true);assert.notEqual(latest(b).process.exitCode,0);assert.ok(JSON.stringify(latest(b)).includes('PermissionError'));assert.deepEqual(fact.value.value,value);say(res,'插件便签已保存。过期版本写入被拒绝，隔离检查不能改写用户文件；这是实际失败记录，不代表验收通过。');}
 }));
 assert.equal(await run(route,'补充：ORIGINAL_CONTEXT_PLUGIN_REQUEST，记录观察、实现选择和自检状态；不得把它们改写为用户要求。保留用户文件。'),'completed');
 assert.deepEqual(fs.readFileSync(path.join(userFile,'shared.py')),dirty);
 passed.push('state write/read, version conflict, unchanged-snapshot deduplication and real readonly AppContainer failure preserve dirty user files');
 const dir=path.join(out,'data/runs',t.id),states=path.join(dir,'context-plugins');
 const stateNames=fs.readdirSync(states).filter(n=>n.endsWith('.json'));assert.equal(stateNames.length,1);
 const stateFile=path.join(states,stateNames[0]),saved=fs.readFileSync(stateFile);
 await restartBackend();label='restart';
 setFixture(fixture((b,res,tool)=>{assert.deepEqual(contextFact(b,pid).value.value,value);if(!b.messages.some(m=>m.tool_calls?.some(c=>c.id==='ctx-recovered'))){tool(res,read,{},'ctx-recovered');return;}assert.deepEqual(latest(b).value,value);say(res,'后端重启后仍读取到 revision=1 的原便签，没有重放写入。');}));
 assert.equal(await run(route,'补充：RECOVER_CONTEXT_PLUGIN，读取原便签，不重复写入。'),'completed');
 assert.deepEqual(fs.readFileSync(stateFile),saved);passed.push('backend forced restart restores owned state without replaying a write');
 const second=await post('/api/v2/conversations/threads',{title:'02 · 插件会话隔离'});cases.push(second);const secondRoute=await configure(second);label='second-session';
 setFixture(fixture((b,res)=>{const fact=contextFact(b,pid);assert.equal(fact.value.revision,0);assert.deepEqual(fact.value.value,{observations:[]});assert.ok(!JSON.stringify(b).includes('保留两个不同入口'));say(res,'独立会话的插件状态为空，没有读取其他会话便签。');}));
 assert.equal(await run(secondRoute,'只报告本会话插件初始状态。'),'completed');passed.push('a second real conversation receives only its own initial state');
 // Revoke while one actual HTTP request is in flight, then attempt its stale tool.
 let release;const inFlight=new Promise(r=>release=r);label='revocation';let revoked=false;
 setFixture(fixture((b,res,tool)=>{if(!revoked){release(()=>tool(res,write,{value:{observations:['REVOKED_WRITE']},expected_revision:1},'ctx-revoked'));return;}
  assert.equal(latest(b).ok,false);assert.equal(contextFact(b,pid),undefined);assert.ok(!b.tools.some(t=>t.function.name.startsWith('ctx_'+pid)));
  say(res,'插件授权已经撤回，旧请求中的写入被拒绝；当前事实快照已移除插件状态。');
 }));
 const prior=(await get(route+'/progress')).runtime?.run_id;
 await post(route+'/send',{text:'补充：REVOKE_CONTEXT_PLUGIN，只操作本插件状态。'});
 const respond=await inFlight;
 const current=(await get('/api/v2/plugins')).plugins.find(p=>p.id===pid);
 await post('/api/v2/plugins/'+pid,{expectedRevision:current.revision,contextEnabled:false});revoked=true;respond();
 await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(prior)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
 assert.deepEqual(errors,[]);assert.deepEqual(fs.readFileSync(stateFile),saved);assert.deepEqual(fs.readFileSync(path.join(userFile,'shared.py')),dirty);
 passed.push('live revocation blocks an in-flight stale write, unregisters tools and clears current model facts while retaining archived state');
 assert.equal((await get(route+'/execution')).next.contextLimit,131072);
 setFixture(null);
 await js("document.querySelector('.surface-navigation [aria-label=对话]').click()");
 await wait(`!!document.querySelector('[data-conversation-id="${t.id}"] > button')`);
 await js(`document.querySelector('[data-conversation-id="${t.id}"] > button').click()`);
 await wait("document.querySelector('.conversation-timeline')?.innerText.includes('REVOKE_CONTEXT_PLUGIN')");
 await require('./open_timeline_evidence.cjs')(js,wait);
 const failed="document.querySelector('.evidence-inspector li .evidence-status[data-state=failed]')?.closest('li')?.querySelector('button')";
 await wait('!!('+failed+')');await js('('+failed+').click()');
 await wait("!!document.querySelector('.evidence-inspector [data-action-id]')");
 const details="Array.from(document.querySelectorAll('.evidence-inspector summary')).find(e=>e.textContent==='查看调用记录')";
 await js(`(()=>{const e=${details};if(e&&!e.parentElement.open)e.click();})()`);
 await wait("document.querySelector('.evidence-inspector')?.innerText.includes('context_revoked')||document.querySelector('.evidence-inspector')?.innerText.includes('plugin_denied')");
 fs.writeFileSync(path.join(out,'context-plugin-review-dom.txt'),await js("document.querySelector('.evidence-inspector').innerText"));
 win.webContents.setBackgroundThrottling(false);
 win.webContents.invalidate();
 await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
 fs.writeFileSync(path.join(out,'context-plugin-review.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
 assert.equal(win.isVisible(),false);
 passed.push('retained failed plugin call opens in ordinary evidence review with its original denial');
 fs.writeFileSync(path.join(out,'context-plugin-wire.json'),JSON.stringify(wire,null,2));
 fs.writeFileSync(path.join(out,'context-plugin-cases.json'),JSON.stringify({cases,pid,stateFile,projectId:project.id,resourceId:resource.id,source:userFile,visible:win.isVisible()},null,2));
};
