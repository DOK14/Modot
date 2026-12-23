const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture,restartBackend})=>{
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const root=path.join(out,'recovery');fs.mkdirSync(root);fs.writeFileSync(path.join(root,'note.txt'),'USER_NOTE');
 for(const a of [['init','-b','agent/workroom'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,a,{cwd:root,windowsHide:true});
 const p=await post('/api/v2/projects',{name:'工作间 · 在途强退'});
 const r=await post(`/api/v2/projects/${p.id}/resources`,{kind:'code',path:root});
 await post(`/api/v2/projects/${p.id}/resources/${r.id}/permission`,{permission:'read',execute:true,confirm:true});
 const t=await post('/api/v2/conversations/threads',{projectId:p.id,title:'04 · 工具在途强退与场景恢复'}),route='/api/v2/conversations/threads/'+t.id;
 await post(route+'/scope',{projectId:p.id,resourceIds:[r.id]});const c=await get(route+'/execution');
 await post(route+'/execution',{expectedRevision:c.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});
 let step=0,scene,faults=[];
 const definition={name:'inflight',script:'from modot_testkit import case\nimport time\nfolder,new=case.prepared("marker")\n(folder/"started").write_text("running")\ntime.sleep(45)\nassert True'};
 setFixture((body,res,tool)=>{try{const v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');switch(step++){
 case 0:tool(res,'use_tool_group',{group:'workroom'},'recovery-group');break;
 case 1:tool(res,'test_workroom',{resource_id:r.id,operation:'save',definition},'recovery-save');break;
 case 2:assert.equal(v.ok,true);scene={id:v.id,version:v.version};tool(res,'run_project_check',{resource_id:r.id,scenario:scene,environment_id:'new',timeout:100},'recovery-inflight');break;
 default:say(res,'旧检查意外完成');}}catch(e){faults.push(e.stack);say(res,'固定场景失败');}return true;});
 await post(route+'/send',{text:'运行准备标记场景，保留用户文件。'});
 const leases=path.join(out,'data/runs/workbench/verification-leases');let lease;
 for(let i=0;i<120;i++){
  if(fs.existsSync(leases))for(const name of fs.readdirSync(leases).filter(n=>n.endsWith('.json'))){const row=JSON.parse(fs.readFileSync(path.join(leases,name),'utf8'));if(fs.existsSync(path.join(row.base,'environment/marker/started')))lease=row;}
  if(lease)break;await new Promise(resolve=>setTimeout(resolve,250));
 }
 assert.ok(lease,'actual tool body must start before force exit');assert.deepEqual(faults,[]);
 const processDir=path.join(out,'data/runs/workbench/processes');
 const checks=()=>fs.readdirSync(processDir).filter(n=>n.endsWith('.json')).map(n=>JSON.parse(fs.readFileSync(path.join(processDir,n),'utf8'))).filter(x=>x.conversationId===t.id);
 const original=checks();assert.equal(original.length,1);assert.ok(['running','starting'].includes(original[0].state));
 await restartBackend();await wait(`window.workbench.request({path:${JSON.stringify(route+'/test-workroom')}}).then(r=>r.status===200).catch(()=>false)`,30000);
 const observed=await get('/api/v2/processes/'+original[0].id);
 assert.ok(['interrupted','unknown','failed'].includes(observed.process.state),JSON.stringify(observed));
 const saved=await post(route+'/test-workroom',{operation:'read',scenario_id:scene.id,version:scene.version});assert.equal(saved.definition.script,definition.script);
 await new Promise(resolve=>setTimeout(resolve,1200));assert.equal(checks().length,1,'restart must not replay the interrupted tool');
 const current=await post(route+'/test-workroom',{operation:'save',scenario_id:scene.id,expected_version:scene.version,definition:{name:'resumed',script:'assert 3+4==7'}});
 let next=0,receipt,environment;faults=[];
 setFixture((body,res,tool)=>{
  try{
   const v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
   const manage=(operation,id)=>tool(res,'review_test_environment',
    {resource_id:r.id,operation,...(id?{environment_id:id}:{})},'recovery-environment-'+next);
   switch(next++){
    case 0:
     tool(res,'run_project_check',{resource_id:r.id,scenario:{id:current.id,version:current.version},environment_id:'new'},'recovery-new-check');
     break;
    case 1: {
     assert.equal(v.execution?.executed,true,JSON.stringify(v));
     assert.equal(v.execution.exitCode,0,JSON.stringify(v));
     assert.equal(v.workroom?.status,'passed',JSON.stringify(v));
     receipt=v;
     const id=v.process.environmentId;
     assert.ok(id);
     const journal=fs.readdirSync(leases).filter(name=>name.endsWith('.json')).map(name=>path.join(leases,name))
       .find(file=>JSON.parse(fs.readFileSync(file,'utf8')).environmentId===id);
     assert.ok(journal,'the host recorded the prepared environment');
     const {base}=JSON.parse(fs.readFileSync(journal,'utf8'));
     assert.ok(fs.existsSync(base));
     environment={id,journal,base};
     manage('list');
     break;
    }
    case 2:
     assert.ok(v.environments?.some(row=>row.environmentId===environment.id&&!row.busy),JSON.stringify(v));
     environment.before=v;
     manage('release',environment.id);
     break;
    case 3:
     assert.equal(v.released,environment.id,JSON.stringify(v));
     assert.ok(!fs.existsSync(environment.journal)&&!fs.existsSync(environment.base),'released lease and directory must be removed');
     environment.release=v;
     manage('list');
     break;
    case 4:
     assert.ok(Array.isArray(v.environments)&&!v.environments.some(row=>row.environmentId===environment.id),JSON.stringify(v));
     environment.after=v;
     say(res,'工具在途强退后场景保留，旧调用未自动重放，已检查新版本并释放准备环境。');
     break;
   }
  }catch(e){faults.push(e.stack);say(res,'恢复专项失败');}
  return true;
 });
 const before=(await get(route+'/progress')).runtime.run_id;
 await post(route+'/send',{text:'补充：继续上一轮同一个任务，使用保存的新场景独立检查，不重放旧调用。'});
 await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(before??null)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
 assert.deepEqual(faults,[]);assert.equal(checks().length,2);assert.equal(receipt.workroom.scenario.version,current.version);
 assert.ok(environment?.after);
 assert.equal(fs.readFileSync(path.join(root,'note.txt'),'utf8'),'USER_NOTE');setFixture(null);
 fs.writeFileSync(path.join(out,'workroom-recovery.json'),JSON.stringify({thread:t.id,oldScene:scene,newScene:current,originalProcess:original[0].id,observed,processes:checks(),receipt,environment},null,2));
 passed.push('inflight hard exit: durable scene, no automatic replay, explicit new check');
 passed.push('host lists and releases the actual lease, removes its directory, and preserves the completed check');
 assert.equal(win.isVisible(),false);
};
