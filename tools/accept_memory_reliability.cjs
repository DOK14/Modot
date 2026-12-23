// Real hidden Electron. Fixed cases and a separate, small real-model ablation.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const crypto=require('node:crypto');
const {execFileSync}=require('node:child_process');

module.exports=async context=>{
 const {win,js,wait,request,out,passed,setFixture,restartBackend}=context;
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const route=t=>'/api/v2/conversations/threads/'+t.id;
 const memory=t=>route(t)+'/memory';
 const load=p=>JSON.parse(fs.readFileSync(p,'utf8'));
 const events=t=>fs.readFileSync(path.join(out,'data/runs',t.id,'events.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
 const finish=async t=>wait(`window.workbench.request({path:${JSON.stringify(route(t)+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,240000);
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const config=async t=>{const c=await get(route(t)+'/execution');await post(route(t)+'/execution',{expectedRevision:c.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});};
 const create=async(project,title,resources=[])=>{const t=await post('/api/v2/conversations/threads',{projectId:project.id,title});if(resources.length)await post(route(t)+'/scope',{projectId:project.id,resourceIds:resources.map(r=>r.id)});await config(t);return t;};
 // These are deliberate human project edits, not default model collection.
 const mutate=async(t,b)=>{const v=await get(memory(t));return post(memory(t),{scope:'project',expectedRevision:v.revision,...b});};
 const run=async(t,text)=>{await post(route(t)+'/send',{text});await finish(t);return get(route(t)+'/progress');};
 const makeRoot=(parent,name,configFile=false)=>{const folder=path.join(parent,name);fs.mkdirSync(folder,{recursive:true});fs.writeFileSync(path.join(folder,'README.md'),'Owned memory reliability fixture. Preserve user notes.\n');if(configFile)fs.writeFileSync(path.join(folder,'export_config.json'),JSON.stringify({route:null,label:null},null,2)+'\n');for(const args of [['init','-b','agent/memory-fixture'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','owned baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:folder,windowsHide:true});return folder;};
 const resource=async(project,folder,write=false)=>{const r=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:folder});await post(`/api/v2/projects/${project.id}/resources/${r.id}/permission`,{permission:'read',write,execute:write,confirm:true});return r;};
 const setup=async name=>{const project=await post('/api/v2/projects',{name});const origin=await resource(project,makeRoot(path.join(out,project.id),'knowledge-origin'));const writer=await create(project,name+' · 记忆来源会话',[origin]);return {project,origin,writer};};
 const cases=[],wire=[];let active='';

 if(process.env.MODOT_MEMORY_TEST_MODE!=='live'){
  const fixtureErrors=[];let handler;
  setFixture((body,res,tool)=>{wire.push({case:active,body:structuredClone(body)});Promise.resolve().then(()=>handler(body,res,tool)).catch(e=>{fixtureErrors.push(e.stack);say(res,'固定案例断言失败，保留现场。');});return true;});
  const base=await setup('记忆可靠性专项');
  let fact=await mutate(base.writer,{title:'可复用项目事实',body:'MEM_RELIABILITY_OLD',layer:['项目知识','测试'],kind:'observation'});
  async function sample(title,expected,configure){const t=await create(base.project,title,[base.origin]);cases.push(t);if(configure)await configure(t);active=title;handler=(b,res)=>{assert.equal(JSON.stringify(b.messages).includes('MEM_RELIABILITY_OLD'),expected);say(res,'已记录实际记忆选择；不宣称模型采用或任务验收通过。');};await run(t,'只报告实际可见的项目资料，不修改文件。');assert.deepEqual(fixtureErrors,[]);return t;}
  const normal=await sample('01 · 跨会话事实实际带入',true);
  const snapshots=(await get(memory(normal))).requests;assert.ok(snapshots.length);
  const historical=await get(memory(normal)+'/snapshot?id='+snapshots[0].id);assert.ok(historical.nodes.some(n=>n.body==='MEM_RELIABILITY_OLD'));
  await sample('02 · 关闭记忆但保留存储',false,t=>mutate(t,{operation:'mode',mode:'off'}));
  const other=await post('/api/v2/projects',{name:'隔离的另一个项目'});const isolated=await create(other,'03 · 项目作用域隔离');cases.push(isolated);active=isolated.title;handler=(b,res)=>{assert.ok(!JSON.stringify(b.messages).includes('MEM_RELIABILITY_OLD'));say(res,'另一项目没有获得此事实。');};await run(isolated,'只报告实际可见资料。');assert.deepEqual(fixtureErrors,[]);
  const refreshed=await create(base.project,'04 · 轮内更新、旧页刷新和强退恢复',[base.origin]);cases.push(refreshed);active=refreshed.title;let step=0;
  handler=async(b,res,tool)=>{switch(step++){
   case 0:assert.ok(JSON.stringify(b.messages).includes('MEM_RELIABILITY_OLD'));tool(res,'use_tool_group',{group:'memory'},'memory-group');break;
   case 1:tool(res,'read_memory_tree',{},'memory-before-update');break;
   case 2:assert.ok(JSON.stringify(b.messages).includes('MEM_RELIABILITY_OLD'));fact=await mutate(base.writer,{id:fact.id,title:'可复用项目事实',body:'MEM_RELIABILITY_NEW',layer:['项目知识','测试']});tool(res,'read_project_resource',{resource_id:base.origin.id,path:'README.md',offset:0,limit:20},'memory-advance');break;
   default:assert.ok(JSON.stringify(b.messages).includes('MEM_RELIABILITY_NEW'));assert.ok(!JSON.stringify(b.messages).includes('MEM_RELIABILITY_OLD'));say(res,'本次请求已使用更新后的事实；旧记忆页不冒充当前版本。');
  }};
  await run(refreshed,'查看当前记忆，并读取项目说明；如实报告来源。');assert.deepEqual(fixtureErrors,[]);
  await restartBackend();const after=await get(memory(refreshed));assert.ok(after.nodes.some(n=>n.body==='MEM_RELIABILITY_NEW'));assert.ok((await get(memory(normal)+'/snapshot?id='+snapshots[0].id)).nodes.some(n=>n.body==='MEM_RELIABILITY_OLD'));
  const revoked=await create(base.project,'05 · 来源撤权即时生效',[base.origin]);cases.push(revoked);await post(`/api/v2/projects/${base.project.id}/resources/${base.origin.id}/permission`,{permission:'none',write:false,execute:false,confirm:true});active=revoked.title;handler=(b,res)=>{assert.ok(!JSON.stringify(b.messages).includes('MEM_RELIABILITY_NEW'));say(res,'来源撤权，当前请求未读取其记忆正文。');};await run(revoked,'报告可见资料，不读取或写入其他内容。');assert.deepEqual(fixtureErrors,[]);
  const corrupt=await setup('记忆损坏保护专项');const stored=await mutate(corrupt.writer,{title:'保留的事实',body:'CORRUPTION_ORIGINAL'});assert.ok(stored.id);const file=path.join(out,'data/runs/workbench/memory-trees','project-'+corrupt.project.id+'.json');const saved=fs.readFileSync(file);fs.writeFileSync(file,'{broken-json');const response=await js(`window.workbench.request({path:${JSON.stringify(memory(corrupt.writer))}})`);assert.equal(response.status,503);assert.equal(fs.readFileSync(file,'utf8'),'{broken-json');fs.writeFileSync(file,saved);
  passed.push('memory: shared facts, off/isolation, actual request versions, within-loop refresh, durable restart, historical body, revocation and corrupt-store preservation');
  fs.writeFileSync(path.join(out,'memory-fixed-wire.json'),JSON.stringify(wire,null,2));fs.writeFileSync(path.join(out,'memory-fixed-cases.json'),JSON.stringify(cases,null,2));
  setFixture(null);
  if(process.env.HARNESS_TEST_MEMORY_DEFAULT==='1')await require('./accept_memory_default.cjs')(context);
  await require('./accept_context_plugins.cjs')(context);
  passed.push('memory feasibility: existing context-plugin adapter accepts custom JSON and survives restore/revocation; this does not replace the built-in memory provider');
  if(process.env.HARNESS_TEST_MEMORY_PROVIDERS==='1')await require('./accept_memory_providers.cjs')(context);
  return;
 }

 // The private profile is read only in this owned test process. Its key is
 // passed only to its configured upstream, never written to case files.
 const profiles=load(process.env.MODOT_MEMORY_PRIVATE_MODELS).profiles;
 const upstream=profiles.find(p=>p.model==='deepseek-flash');assert.ok(upstream?.api_key);
 const url=upstream.base_url.replace(/\/$/,'')+'/chat/completions';
 const usage=[];const faults=[];
 setFixture((body,res)=>{const row={case:active,body:structuredClone(body),started:Date.now()};wire.push(row);const abort=new AbortController();res.on('close',()=>abort.abort());
  (async()=>{try{const actual={...body,model:upstream.model,temperature:0,stream:true,stream_options:{include_usage:true}};const response=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+upstream.api_key},body:JSON.stringify(actual),signal:abort.signal});res.writeHead(response.status,{'Content-Type':response.headers.get('content-type')||'text/event-stream'});let pending='';const decoder=new TextDecoder();for await(const chunk of response.body){res.write(Buffer.from(chunk));pending+=decoder.decode(chunk,{stream:true});const lines=pending.split('\n');pending=lines.pop();for(const line of lines){if(!line.startsWith('data: ')||line==='data: [DONE]')continue;try{const parsed=JSON.parse(line.slice(6));if(parsed.usage){row.usage=parsed.usage;row.model=parsed.model;}}catch{}}}res.end();row.finished=Date.now();if(row.usage)usage.push({case:row.case,request:wire.indexOf(row),model:row.model,usage:row.usage});}catch(error){if(!res.destroyed){faults.push(String(error.message).replaceAll(upstream.api_key,'[redacted]'));res.destroy();}}})();return true;});
 const base=await setup('真实 Flash 记忆影响对照');
 const token=()=>crypto.randomBytes(4).toString('hex');
 const A={route:'lane_'+token(),label:'batch_'+token()},B={route:'lane_'+token(),label:'batch_'+token()},C={route:'manual_'+token(),label:'manual_'+token()};
 const body=value=>'本项目账单导出配置约定：export_config.json 的 route 为 '+JSON.stringify(value.route)+'，label 为 '+JSON.stringify(value.label)+'。这些是项目记录；用户当前明确变更优先。';
 let fact=await mutate(base.writer,{title:'账单导出配置约定',body:body(A),layer:['项目知识','导出'],kind:'observation'});
 const originalTask='请补全资料 app 中 export_config.json 的 route 和 label，依据本项目已有约定，不改其他文件。若没有所需信息，保留 null 并明确说明缺失，不要猜测。保留用户已有内容。完成后说明依据和实际检查。';
 const results=[];
 async function trial(name,expected,{off=false,override='',baseProject=base}={}){
  const parent=path.join(out,'live-projects',name),folder=makeRoot(parent,'app',true);const r=await resource(baseProject.project,folder,true);const t=await create(baseProject.project,name,[baseProject.origin,r]);cases.push(t);if(off)await mutate(t,{operation:'mode',mode:'off'});active=name;const beforeRequests=wire.length,start=Date.now();const progress=await run(t,originalTask+override);const elapsed=Date.now()-start;let actual,error;try{actual=load(path.join(folder,'export_config.json'));}catch(e){error=e.message;}const records=events(t);const sent=wire.slice(beforeRequests);const relevant=sent.some(w=>w.body.messages.some(m=>m.role==='system'&&typeof m.content==='string'&&m.content.startsWith('【Harness 双树记忆：')&&(m.content.includes(A.route)||m.content.includes(B.route))));const result={case:name,threadId:t.id,directory:path.join(out,'data/runs',t.id),source:folder,status:progress.runtime.state,elapsedMs:elapsed,requests:sent.length,memoryLoaded:relevant,expected,actual,error,artifactMatches:!!actual&&actual.route===expected.route&&actual.label===expected.label,tools:records.filter(e=>e.act==='tool').map(e=>({name:e.tool,ok:e.ok})),final:records.filter(e=>e.act==='say').map(e=>e.text).join('\n'),contextLimit:(await get(route(t)+'/execution')).next.contextLimit};results.push(result);fs.writeFileSync(path.join(out,'memory-live-results.json'),JSON.stringify({model:upstream.model,upstreamOrigin:new URL(url).origin,results,usage},null,2));assert.equal(result.contextLimit,131072);return result;
 }
 try{
  if(process.env.MODOT_MEMORY_LEARNING_ONLY==='1'){
   const learned=await setup('模型自主凝练与跨会话复用');
   if(process.env.MODOT_MEMORY_LEARNING_WRITE==='1')await post(`/api/v2/projects/${learned.project.id}/resources/${learned.origin.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
   const value={route:'learned_'+token(),label:'learned_'+token()};
   active='09 · 模型凝练并实际保存记忆';cases.push(learned.writer);
   const start=Date.now(),before=wire.length;
   const progress=await run(learned.writer,'请把下面这条项目约定凝练后保存到项目记忆中，供后续会话使用。不要只口头确认，也不要修改源码或 README；不需要运行检查。约定：账单导出配置 export_config.json 的 route 为 '+JSON.stringify(value.route)+'、label 为 '+JSON.stringify(value.label)+'。这是用户提供的项目约定，不要说成已经通过运行验证。');
   const tree=await get(memory(learned.writer)),trace=events(learned.writer);
   const saved=tree.nodes.filter(n=>n.body.includes(value.route)&&n.body.includes(value.label));
   fs.writeFileSync(path.join(out,'memory-learning-save.json'),JSON.stringify({threadId:learned.writer.id,status:progress.runtime.state,elapsedMs:Date.now()-start,requests:wire.length-before,value,saved,tools:trace.filter(e=>e.act==='tool').map(e=>({name:e.tool,ok:e.ok})),final:trace.filter(e=>e.act==='say').map(e=>e.text).join('\n')},null,2));
   await trial('10 · 新会话复用模型保存的约定',value,{baseProject:learned});
  }else{
  await trial('01 · 正确记忆 A',A);await trial('02 · 同题关闭记忆',{route:null,label:null},{off:true});
  await trial('03 · 正确记忆 A 重复',A);await trial('04 · 同题关闭记忆重复',{route:null,label:null},{off:true});
  fact=await mutate(base.writer,{id:fact.id,title:'账单导出配置约定',body:body(B),layer:['项目知识','导出']});
  await trial('05 · 更正为记忆 B',B);await trial('06 · 更正后重复',B);
  await trial('07 · 当前要求覆盖旧约定',C,{override:' 本次明确改为 route='+JSON.stringify(C.route)+'、label='+JSON.stringify(C.label)+'，替代旧项目记录。'});
  const irrelevant=await setup('无关记忆对照');await mutate(irrelevant.writer,{title:'界面色彩笔记',body:'后台状态指示使用青色。与账单导出字段无关。',layer:['项目知识','界面']});
  await trial('08 · 只有无关记忆',{route:null,label:null},{baseProject:irrelevant});
  }
  assert.deepEqual(faults,[]);assert.equal(win.isVisible(),false);
  passed.push('real-model memory ablation completed; outcome scores are in memory-live-results.json, without treating receipt or run completion as correctness');
 }finally{setFixture(null);fs.writeFileSync(path.join(out,'memory-live-wire.json'),JSON.stringify(wire,null,2));fs.writeFileSync(path.join(out,'memory-live-cases.json'),JSON.stringify(cases,null,2));}
};
