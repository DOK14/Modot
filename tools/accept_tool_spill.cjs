// Existing hidden Electron + real native tools. No public model or packaging.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict'),crypto=require('node:crypto');
const {execFileSync}=require('node:child_process');
module.exports=async context=>{
 const {win,js,wait,request,out,passed,setFixture,restartBackend}=context;
 if(process.env.HARNESS_TEST_TOOL_SPILL_ONLY!=='1')await require('./accept_context_projection.cjs')(context);
 const load=p=>JSON.parse(fs.readFileSync(p,'utf8'));
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const root=path.join(out,'spill-project');fs.mkdirSync(root);
 const source='# USER_NOTE\n'+Array.from({length:900},(_,i)=>'# '+('"\\'.repeat(20))+' SOURCE_'+i+'\n').join('');
 fs.writeFileSync(path.join(root,'large.py'),source);fs.writeFileSync(path.join(root,'api.py'),'# USER_NOTE\ndef add(a,b): return a+b\n');
 fs.writeFileSync(path.join(root,'.gitignore'),'__pycache__/\n.harness-check/\n');
 for(const args of [['init','-b','agent/tool-spill'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const project=await post('/api/v2/projects',{name:'大结果 · 全文与源码分页'});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
 async function create(title){
  const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title});const route='/api/v2/conversations/threads/'+thread.id;
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});
  return {thread,route};
 }
 const large=await create('05 · 长失败头尾、全文回取与重启续接');
 const cases=[large];let step=0,scene,ref,failedId,full='',firstPage,pages=0;
 const wire=[],faults=[];
 const script='assert False, "HEAD_STAGE3\\n" + ("retained-payload-" * 5000) + "\\nTAIL_STAGE3_REAL_FAILURE"';
 setFixture((body,res,tool)=>{
  try{
   wire.push(structuredClone(body));const value=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
   if(step===0){step++;tool(res,'use_tool_group',{group:'workroom'},'spill-workroom');}
   else if(step===1){step++;tool(res,'test_workroom',{resource_id:resource.id,operation:'save',definition:{name:'long-failure',script}},'spill-save');}
   else if(step===2){step++;assert.equal(value.ok,true);scene={id:value.id,version:value.version};tool(res,'run_project_check',{resource_id:resource.id,scenario:scene,purpose:'exploration'},'spill-check');}
   else if(step===3){
    step++;assert.equal(value.ok,false);assert.equal(value.verification.status,'failed');assert.equal(value.spill.format,'model-json-v1');
    assert.match(value.head,/HEAD_STAGE3/);assert.match(value.tail,/TAIL_STAGE3_REAL_FAILURE/);assert.ok(value.spill.omittedBytes>0);
    assert.equal(value.out_ref,undefined);assert.ok(!JSON.stringify(value.spill).includes('read_file'));
    ref=value.spill;failedId=value._harnessEvidence.actionId;assert.equal(ref.read.arguments.action_id,failedId);
    tool(res,'use_tool_group',{group:'history'},'spill-history');
   }else if(step===4){step++;assert.ok(body.tools.find(t=>t.function.name==='read_action_evidence').function.parameters.properties.view.enum.includes('formatted'));tool(res,'read_action_evidence',ref.read.arguments,'spill-read-first');}
   else if(step===5){
    assert.equal(value.ok,true);assert.equal(value.format,'model-json-v1');assert.equal(value.hash,ref.hash);assert.equal(value.complete,true);
    assert.equal(value.spill,undefined,'explicit formatted page is not spilled again');assert.equal(value.out_ref,undefined);
    full+=value.text;pages++;firstPage??=value.text;
    if(value.hasMore){tool(res,'read_action_evidence',{...ref.read.arguments,after:value.next,evidence_revision:value.evidenceRevision},'spill-read-'+pages);}
    else{
     const saved=fs.readFileSync(path.join(out,'data/runs',large.thread.id,'model-output',failedId+'.txt'),'utf8');
     assert.equal(full,saved);assert.equal(crypto.createHash('sha256').update(full).digest('hex'),ref.hash);
     const formatted=JSON.parse(full),raw=load(path.join(out,'data/runs',large.thread.id,'evidence-output',failedId+'.json'));
     assert.equal(formatted.verification.status,'failed');assert.match(formatted.workroom.error,/TAIL_STAGE3_REAL_FAILURE/);
     assert.equal(formatted.timingsMs,undefined);assert.ok(raw.timingsMs);assert.equal(raw.verification.status,'failed');
     step++;tool(res,'read_action_evidence',{...ref.read.arguments,view:'raw'},'spill-read-raw');
    }
   }else{assert.equal(value.ok,true);assert.equal(value.format,undefined);assert.notEqual(value.text,firstPage);say(res,'长失败已保留状态、头尾和全文引用；当时格式化全文已逐页完整回取，原始回执单独留档。');step++;}
  }catch(e){faults.push(e.stack);say(res,'大结果专项断言失败，现场保留。');}return true;
 });
 async function run(c,text){
  const old=(await get(c.route+'/progress')).runtime?.run_id;
  await post(c.route+'/send',{text});
  await wait(`window.workbench.request({path:${JSON.stringify(c.route+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(old)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,180000);
  assert.deepEqual(faults,[]);assert.equal((await get(c.route+'/progress')).runtime.state,'completed');
 }
 try{
  await run(large,'用隔离场景产生一份长失败回执，只读回取当时完整正文并如实报告；不要修工程，也不要把探针失败当成验收通过。');
  assert.equal(step,7);assert.ok(pages>=2);
  const file=path.join(out,'data/runs',large.thread.id,'model-output',failedId+'.txt'),bytes=fs.readFileSync(file);
  await restartBackend();step=0;
  setFixture((body,res,tool)=>{try{wire.push(structuredClone(body));const value=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');if(step++===0){assert.ok(body.messages.some(m=>m.role==='tool'&&String(m.content).includes(ref.hash)));tool(res,'read_action_evidence',ref.read.arguments,'spill-resume');}else{assert.equal(value.hash,ref.hash);assert.equal(value.text,firstPage);say(res,'重启续接后原全文引用仍有效；读取历史没有重放失败检查。');}}catch(e){faults.push(e.stack);say(res,'大结果续接断言失败。');}return true;});
  await run(large,'补充：只读核对上轮的格式化全文引用，不要重新执行检查。');assert.equal(step,2);
  assert.deepEqual(fs.readFileSync(file),bytes);
  const events=fs.readFileSync(path.join(out,'data/runs',large.thread.id,'events.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
  assert.equal(events.filter(e=>e.act==='action'&&e.tool==='run_project_check'&&e.state==='running').length,1);
  passed.push('spill: real long assertion failure; status/head/tail retained; all formatted pages equal immutable saved text; raw view remains distinct');
  passed.push('spill resume: original reference/hash works after backend restart; no rerender, write or check replay');
 }finally{setFixture(null);}
 const code=await create('06 · 显式源码页完整保留');cases.push(code);step=0;
 setFixture((body,res,tool)=>{try{wire.push(structuredClone(body));const value=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');if(step++===0)tool(res,'inspect_code',{resource_id:resource.id,relative_path:'large.py',line:1,line_count:2000},'spill-source');else{assert.equal(value.ok,true);assert.equal(value.text,source);assert.equal(value.spill,undefined);assert.equal(value.out_ref,undefined);assert.ok(JSON.stringify(value).length>50000);say(res,'显式源码页完整保留，包含引号与反斜线；没有被第二次截断或外存。');}}catch(e){faults.push(e.stack);say(res,'源码分页断言失败。');}return true;});
 try{await run(code,'只读查看 large.py 的完整允许页，保留精确源码，不运行也不修改。');assert.equal(step,2);passed.push('source page: requested <50KiB text stays complete even when JSON escaping exceeds inline token budget');}finally{setFixture(null);}
 fs.writeFileSync(path.join(out,'spill-wire.json'),JSON.stringify(wire,null,2));
 fs.writeFileSync(path.join(out,'spill-cases.json'),JSON.stringify({cases,failedId,ref,pages,hash:ref.hash},null,2));
 await wait(`!!document.querySelector('[data-conversation-id="${large.thread.id}"] > button')`);
 await js(`document.querySelector('[data-conversation-id="${large.thread.id}"] > button').click()`);
 await wait("document.querySelector('.conversation-timeline')?.innerText.includes('没有重放')");
 await js("document.querySelectorAll('.tool-activity-group:not([open]) > summary').forEach(s=>s.click())");
 await wait("!!document.querySelector('[aria-label=审查这次调用]')");await js("document.querySelector('[aria-label=审查这次调用]').click()");
 await wait("!!document.querySelector('.evidence-inspector [data-action-id]')");
 await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
 fs.writeFileSync(path.join(out,'spill-review.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
 fs.writeFileSync(path.join(out,'spill-review-dom.txt'),await js("document.querySelector('.evidence-inspector').innerText"));
 assert.equal(win.isVisible(),false);
 passed.push('spill renderer: old and new historical call review remains usable');
};
