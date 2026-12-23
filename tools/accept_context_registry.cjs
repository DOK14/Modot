// Structural migration only: controlled replies, real hidden Electron and old-format checkpoint resume.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
module.exports=async context=>{
 const {win,js,wait,request,out,passed,setFixture,restartBackend}=context;
 await require('./accept_context_refresh.cjs')(context);
 const load=p=>JSON.parse(fs.readFileSync(p,'utf8'));
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const old=load(path.join(out,'context-summary-case.json'));
 const dir=path.join(out,'data/runs',old.thread),route='/api/v2/conversations/threads/'+old.thread;
 const checkpointDir=path.join(dir,'context-checkpoints');
 const checkpointFiles=fs.readdirSync(checkpointDir).filter(n=>n.startsWith('cp-'));
 const retained=new Map(checkpointFiles.map(n=>[n,fs.readFileSync(path.join(checkpointDir,n))]));
 const checkpoint=checkpointFiles.map(n=>load(path.join(checkpointDir,n))).find(c=>c.workSummary?.text);
 assert.ok(checkpoint);assert.equal(checkpoint.version,1); // unchanged persisted legacy format
 const index=checkpoint.original.messages.findIndex(m=>m.role==='tool');assert.ok(index>=0);
 const prior=load(path.join(dir,'session.json')).run_id;
 let step=0;const wire=[],faults=[];
 setFixture((body,res,tool)=>{
  try{
   wire.push(structuredClone(body));
   assert.ok(body.messages.some(m=>String(m.content).startsWith('[model-context:work-checkpoint]')));
   assert.ok(body.messages.some(m=>String(m.content).includes('保留公共输入和 USER_NOTE，进行一轮长对话')));
   assert.ok(body.messages.some(m=>String(m.content).includes('续接旧检查点并回看原始动作')));
   const v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
   if(step===0){step++;tool(res,'use_tool_group',{group:'history'},'registry-history');}
   else if(step===1){step++;assert.equal(v.ok,true);tool(res,'read_context_history',{checkpoint_id:checkpoint.id,message_index:index},'registry-old-context');}
   else{
    assert.equal(v.ok,true,JSON.stringify(v));assert.ok(v.historicalEvidence);assert.ok(v.text);
    res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:'旧检查点续接与原始动作回取完成；只读核对，不重新执行历史工具。'},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');
   }
  }catch(e){faults.push(e.stack);res.writeHead(500);res.end('fixture assertion');}return true;
 });
 try{
  await post(route+'/send',{text:'补充：续接旧检查点并回看原始动作；只读核对，不重放历史工具。'});
  await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(prior)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
  assert.deepEqual(faults,[]);assert.equal(step,2);assert.equal((await get(route+'/progress')).runtime.state,'completed');
  for(const [file,bytes]of retained)assert.deepEqual(fs.readFileSync(path.join(checkpointDir,file)),bytes,'old checkpoint remains unchanged');
  const snapshots=fs.readdirSync(path.join(dir,'context-requests')).filter(n=>n.endsWith('.json')).map(n=>load(path.join(dir,'context-requests',n)));
  assert.ok(snapshots.some(q=>q.assembly?.contributors.includes('working-view')));
  assert.ok(wire.every(b=>!('context_assembly' in b)&&!('context_surface' in b)));
  await restartBackend();assert.equal((await get(route+'/execution')).next.contextLimit,131072);
  fs.writeFileSync(path.join(out,'registry-resume-wire.json'),JSON.stringify(wire,null,2));
  passed.push('legacy v1 checkpoints resume with historical tool retrieval; original checkpoint bytes unchanged; local registry metadata stays outside provider wire');
 }finally{setFixture(null);}
 const cases=load(path.join(out,'probe-interface-cases.json'));
 const selected=cases[0].thread;
 await wait(`!!document.querySelector('[data-conversation-id="${selected}"] > button')`);
 await js(`document.querySelector('[data-conversation-id="${selected}"] > button').click()`);
 await wait("document.querySelector('.conversation-timeline')?.innerText.includes('旧探针失败仍留档')");
 await js("document.querySelectorAll('.tool-activity-group:not([open]) > summary').forEach(s=>s.click())");
 await wait("!!document.querySelector('[aria-label=审查这次调用]')");
 await js("document.querySelector('[aria-label=审查这次调用]').click()");
 await wait("document.querySelector('.evidence-inspector')?.innerText.includes('单次调用审查')");
 await wait("!!document.querySelector('.evidence-inspector [data-action-id]')");
 const detail=await js("document.querySelector('.evidence-inspector').innerText");
 assert.ok(!detail.includes('证据不存在'));assert.ok(!detail.includes('证据无法读取'));
 await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
 fs.writeFileSync(path.join(out,'registry-review-dom.txt'),detail);
 fs.writeFileSync(path.join(out,'registry-review.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
 passed.push('historical call review opens its retained detail in the renderer after backend restart');
 assert.equal(win.isVisible(),false);
};
