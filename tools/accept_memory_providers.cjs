// Real hidden Electron, IPC, native L0 and immutable plugin installation.
// All model responses are deterministic local fixtures; no external model calls.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture,restartBackend})=>{
 const wire=[],errors=[],cases=[];let handler,label='';
 const route=t=>'/api/v2/conversations/threads/'+t.id;
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const settings=()=>get('/api/v2/plugins/memory');
 const select=async id=>{const s=await settings();return post('/api/v2/plugins/memory',{expectedRevision:s.revision,providerId:id,confirm:true});};
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const latest=b=>JSON.parse([...b.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
 const memory=b=>b.messages.filter(m=>m.role==='system'&&m.content?.startsWith('【Harness 双树记忆：')).map(m=>m.content).join('\n');
 setFixture((b,res,tool)=>{wire.push({case:label,body:structuredClone(b)});fs.writeFileSync(path.join(out,'memory-provider-wire.json'),JSON.stringify(wire,null,2));Promise.resolve().then(()=>handler(b,res,tool)).catch(e=>{errors.push(e.stack);say(res,'专项断言失败，现场保留。');});return true;});
 async function configure(t){const c=await get(route(t)+'/execution');await post(route(t)+'/execution',{expectedRevision:c.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});}
 async function run(t,text,fn){label=text;handler=fn;const previous=(await get(route(t)+'/progress')).runtime.run_id;await post(route(t)+'/send',{text});await wait(`window.workbench.request({path:${JSON.stringify(route(t)+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(previous)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,150000);assert.deepEqual(errors,[]);const p=await get(route(t)+'/progress');assert.equal(p.runtime.state,'completed');assert.equal((await get(route(t)+'/execution')).next.contextLimit,131072);}
 async function screenshot(name){await js(`new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))`);await new Promise(resolve=>setTimeout(resolve,300));fs.writeFileSync(path.join(out,name),(await win.webContents.capturePage()).toPNG());}
 async function memoryPage(t){await js(`document.querySelector('button[aria-label="记忆"]').click()`);await wait(`Array.from(document.querySelector('[aria-label="记忆会话"]').options).some(o=>o.value==='${t.id}')`);await js(`(()=>{const e=document.querySelector('[aria-label="记忆会话"]');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,'${t.id}');e.dispatchEvent(new Event('change',{bubbles:true}));})()`);await wait(`!!document.querySelector('[aria-label="记忆请求记录"]')`);await js(`(()=>{const e=document.querySelector('[aria-label="记忆请求记录"]');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,'');e.dispatchEvent(new Event('change',{bubbles:true}));document.querySelector('#memory-tab-session').click();})()`);}
 async function manager(){await js(`Array.from(document.querySelectorAll('.memory-provider-summary button')).find(b=>b.textContent==='管理记忆扩展').click()`);await wait(`!!document.querySelector('[data-memory-extensions] select')&&!document.querySelector('[data-surface="extensions"]').hidden`);}
 async function uiSelect(id){const current=await settings();await wait(`(()=>{const e=document.querySelector('[aria-label="当前记忆实现"]');return e&&!e.disabled&&e.value===${JSON.stringify(current.providerId||'')}&&Array.from(e.options).some(o=>o.value===${JSON.stringify(id||'')});})()`,20000);await js(`(()=>{const e=document.querySelector('[aria-label="当前记忆实现"]');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,${JSON.stringify(id||'')});e.dispatchEvent(new Event('change',{bubbles:true}));})()`);await wait(`window.workbench.request({path:'/api/v2/plugins/memory'}).then(r=>r.body.providerId===${JSON.stringify(id)})`);await wait(`!!document.querySelector('[data-memory-extensions] [role="status"]')`);assert.equal(await js(`!!document.querySelector('[data-memory-extensions] [role="alert"]')`),false);}
 const p=await post('/api/v2/projects',{name:'记忆实现替换与无落点验收'});
 const folder=path.join(out,'provider-project');fs.mkdirSync(folder);fs.writeFileSync(path.join(folder,'source.py'),'VALUE = 1\n');for(const args of [['init','-b','agent/memory-provider'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:folder,windowsHide:true});fs.appendFileSync(path.join(folder,'source.py'),'# USER_DIRTY_KEEP\n');const original=fs.readFileSync(path.join(folder,'source.py'),'utf8');
 const r=await post('/api/v2/projects/'+p.id+'/resources',{kind:'code',path:folder});await post(`/api/v2/projects/${p.id}/resources/${r.id}/permission`,{permission:'read',write:false,execute:false,confirm:true});
 const t=await post('/api/v2/conversations/threads',{projectId:p.id,title:'01 · 默认树、便签替换、恢复与在途撤销'});cases.push(t);await post(route(t)+'/scope',{projectId:p.id,resourceIds:[r.id]});await configure(t);
 const v=await get(route(t)+'/memory');const fact=await post(route(t)+'/memory',{expectedRevision:v.scopeRevisions.session||0,scope:'session',title:'默认树保留项',body:'P2_DEFAULT_CAPTURE'});
 await run(t,'查看默认树的会话资料。',(b,res)=>{assert.ok(memory(b).includes('P2_DEFAULT_CAPTURE'));say(res,'默认会话资料已进入实际请求，不修改源码。');});
 const captures=()=>fs.readdirSync(path.join(out,'data/runs',t.id,'context-requests')).filter(n=>n.endsWith('.json')).map(n=>JSON.parse(fs.readFileSync(path.join(out,'data/runs',t.id,'context-requests',n),'utf8')));
 const builtinSnapshot=captures().find(c=>c.memory?.nodes.some(n=>n.id===fact.id));assert.ok(builtinSnapshot);
 const defaultFile=path.join(out,'data/runs/workbench/memory-trees','session-'+t.id+'.json');const defaultBytes=fs.readFileSync(defaultFile);
 const source=path.resolve(__dirname,'../examples/memory-notes');const preview=await post('/api/v2/plugins/preview',{path:source});const pkg=await post('/api/v2/plugins/install',{path:source,fingerprint:preview.fingerprint});assert.equal(pkg.memoryEnabled,false);
 await memoryPage(t);await manager();await uiSelect(pkg.id);assert.equal((await settings()).providerId,pkg.id);
 let step=0,note;
 await run(t,'把本次会话观察保存到当前记忆实现，然后增量更新。',(b,res,tool)=>{
  assert.ok(!memory(b).includes('P2_DEFAULT_CAPTURE'));
  if(step===0){step++;return tool(res,'use_tool_group',{group:'memory'},'p2-group');}
  if(step===1){step++;assert.ok(!b.tools.some(t=>t.function?.name==='propose_learned_habit'));return tool(res,'remember',{text:'P2_PLUGIN_NOTE_V1'},'p2-save');}
  if(step===2){step++;note=latest(b);assert.equal(note.memoryProvider.id,pkg.id);assert.equal(note.memoryWrite.status,'saved');assert.ok(memory(b).includes('P2_PLUGIN_NOTE_V1'));return tool(res,'organize_memory_fact',{id:note.id,expectedVersion:1,title:'会话便签',body:'P2_PLUGIN_NOTE_V2'},'p2-update');}
  assert.equal(latest(b).version,2);assert.ok(memory(b).includes('P2_PLUGIN_NOTE_V2'));say(res,'便签已更新，只属于本会话；没有调用默认树或项目升格。');
 });
 assert.deepEqual(fs.readFileSync(defaultFile),defaultBytes);
 await memoryPage(t);await wait(`document.querySelector('[data-memory-id="${note.id}"] strong')?.textContent==='会话便签'`);await js(`new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))`);assert.equal(await js(`document.querySelectorAll('.memory-single-tree').length`),1);assert.equal(await js(`document.querySelectorAll('[aria-label="记忆作用域"] [role="tab"]').length`),1);await js(`document.querySelector('[data-memory-id="${note.id}"]').click()`);await wait(`document.querySelector('.memory-node-detail pre')?.textContent.includes('P2_PLUGIN_NOTE_V2')`);assert.ok(!(await js(`document.querySelector('.memory-node-detail').textContent`)).includes('检查项目升格资格'));
 await screenshot('memory-plugin-content.png');
 const notesSnapshot=captures().filter(c=>c.memory?.provider?.identity.id===pkg.id&&c.memory?.nodes.some(n=>n.id===note.id&&n.version===2)).at(-1);assert.ok(notesSnapshot);
 const events=()=>fs.readFileSync(path.join(out,'data/runs',t.id,'events.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
 const writes=()=>events().filter(e=>e.act==='context_plugin_write'&&e.pluginId===pkg.id).length;const writeCount=writes();
 let pending,phase=0;label='便签写入后强退恢复';handler=(b,res,tool)=>{if(phase===0){phase++;return tool(res,'use_tool_group',{group:'memory'},'recovery-group');}if(phase===1){phase++;return tool(res,'read_memory_tree',{id:note.id},'recovery-read');}pending=res;};
 await post(route(t)+'/send',{text:'准备验证恢复：读取已保存便签，不重复写入。'});
 for(let i=0;!pending&&i<160;i++)await new Promise(resolve=>setTimeout(resolve,100));assert.ok(pending);
 // Kill only the worker verified against this owned case's runtime record.
 const progress=await get(route(t)+'/progress');const runtime=JSON.parse(fs.readFileSync(path.join(out,'data/runs',t.id,'runtime.json'),'utf8'));assert.equal(runtime.pid,progress.runtime.pid);assert.equal(runtime.run_id,progress.runtime.run_id);assert.ok(runtime.pid>0);process.kill(runtime.pid,'SIGKILL');if(!pending.destroyed)pending.end();await restartBackend();
 assert.equal((await settings()).providerId,pkg.id);assert.ok((await get(route(t)+'/memory')).nodes.some(n=>n.id===note.id&&n.version===2));
 await run(t,'继续刚才任务，读取现存便签，不重放写入。',(b,res)=>{assert.ok(memory(b).includes('P2_PLUGIN_NOTE_V2'));say(res,'已沿用保存的 v2，没有重复写入。');});assert.equal(writes(),writeCount);
 let revoked=false;
 await run(t,'验证在途撤销：收到结果时若记忆已停用，如实报告后完成当前任务。',async(b,res,tool)=>{
  if(!revoked){revoked=true;await select(null);return tool(res,'remember',{text:'MUST_NOT_SAVE_AFTER_DISABLE'},'late-memory-write');}
  assert.equal(latest(b).code,'memory_unavailable');assert.equal(latest(b).memoryWrite.status,'not_saved');assert.ok(!memory(b));assert.ok(!b.tools.some(t=>t.function?.name==='remember'));say(res,'记忆未保存，普通任务已正常结束，没有转存到其他实现。');
 });
 assert.equal(writes(),writeCount);assert.equal((await get(route(t)+'/memory')).nodes.length,0);
 await memoryPage(t);await manager();await uiSelect('builtin-memory-tree');await run(t,'明确选择默认树后查看原来的资料。',(b,res)=>{assert.ok(memory(b).includes('P2_DEFAULT_CAPTURE'));assert.ok(!memory(b).includes('P2_PLUGIN_NOTE_V2'));say(res,'原默认树仍在，不迁移或混入便签。');});
 await memoryPage(t);await manager();await js(`Array.from(document.querySelectorAll('[data-memory-extensions] button')).find(b=>b.textContent==='卸载默认记忆树').click()`);await wait(`window.workbench.request({path:'/api/v2/plugins/memory'}).then(r=>!r.body.builtinInstalled&&r.body.providerId===null)`);
 await wait(`!!document.querySelector('[data-memory-extensions] [role="status"]')&&!document.querySelector('[data-memory-extensions] button').disabled`);await js(`document.querySelector('[data-plugin-id="${pkg.id}"]').click()`);await wait(`!!document.querySelector('.extension-details[open]')`);await js(`Array.from(document.querySelectorAll('.extension-details button')).find(b=>b.textContent===${JSON.stringify('卸载 '+pkg.name)}).click()`);await wait(`!document.querySelector('[data-plugin-id="${pkg.id}"]')&&!document.querySelector('.extension-details[open]')`);await restartBackend();assert.equal((await settings()).builtinInstalled,false);assert.equal((await settings()).providerId,null);
 await run(t,'没有记忆实现时也正常完成这个普通任务，只回答已完成。',(b,res)=>{assert.ok(!memory(b));assert.ok(!b.tools.some(t=>t.function?.name==='remember'));say(res,'普通任务已完成。');});
 const oldDefault=await get(route(t)+'/memory/snapshot?id='+builtinSnapshot.id);assert.ok(oldDefault.nodes.some(n=>n.id===fact.id&&n.body==='P2_DEFAULT_CAPTURE'));
 const oldNotes=await get(route(t)+'/memory/snapshot?id='+notesSnapshot.id);assert.ok(oldNotes.nodes.some(n=>n.id===note.id&&n.body==='P2_PLUGIN_NOTE_V2'));
 await memoryPage(t);await js(`(()=>{const e=document.querySelector('[aria-label="记忆请求记录"]');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,${JSON.stringify(notesSnapshot.id)});e.dispatchEvent(new Event('change',{bubbles:true}));})()`);
 await wait(`!!document.querySelector('.memory-single-tree [data-memory-id="${note.id}"]')`);
 assert.equal(await js(`document.querySelectorAll('[aria-label="记忆作用域"] [role="tab"]').length`),1);
 await js(`document.querySelector('[data-memory-id="${note.id}"]').click()`);await wait(`!!document.querySelector('.memory-node-detail')`);
 assert.equal(await js(`document.querySelectorAll('.memory-node-detail :is(input,textarea,select)').length`),0);
 await memoryPage(t);await wait(`Array.from(document.querySelector('[aria-label="记忆请求记录"]').options).some(o=>o.value===${JSON.stringify(builtinSnapshot.id)})`);await js(`(()=>{const e=document.querySelector('[aria-label="记忆请求记录"]');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,${JSON.stringify(builtinSnapshot.id)});e.dispatchEvent(new Event('change',{bubbles:true}));})()`);await wait(`!!document.querySelector('[data-memory-id="${fact.id}"]')`);await js(`document.querySelector('[data-memory-id="${fact.id}"]').click()`);await wait(`document.querySelector('.memory-node-detail pre')?.textContent.includes('P2_DEFAULT_CAPTURE')`);await screenshot('memory-uninstalled-history.png');
 await js(`document.querySelector('.memory-node-detail button').click()`);await manager();const bounds=win.getBounds();win.setBounds({width:760,height:850});await new Promise(resolve=>setTimeout(resolve,300));await screenshot('memory-extensions-narrow.png');const overflow=await js(`(()=>{const e=document.querySelector('[data-memory-extensions]');return e.scrollWidth>e.clientWidth+2})()`);assert.equal(overflow,false);win.setBounds(bounds);
 assert.equal(fs.readFileSync(path.join(folder,'source.py'),'utf8'),original);assert.ok(fs.existsSync(defaultFile));
 fs.writeFileSync(path.join(out,'memory-provider-cases.json'),JSON.stringify({cases,pluginId:pkg.id,defaultFactId:fact.id,noteId:note.id,builtinSnapshot:builtinSnapshot.id,notesSnapshot:notesSnapshot.id,writes:writeCount,source:folder},null,2));
 passed.push('memory P2: same provider seam, real notes install/select/tools, readonly source writes, session persistence, killed worker + backend recovery without replay, in-flight revocation, no sink normal completion, no fallback/reinstall, retained original snapshots, compact entry + capability UI + narrow window; 131072');
 setFixture(null);
};
