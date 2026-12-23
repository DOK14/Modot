// Fixed local responses, real hidden Electron/IPC/AppContainer. No paid model.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture,restartBackend})=>{
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const root=path.join(out,'fixture');fs.mkdirSync(root);
 const file=path.join(root,'api.py');fs.writeFileSync(file,'# USER_NOTE\ndef add(a,b):\n    return a-b\n');
 fs.writeFileSync(path.join(root,'.gitignore'),'__pycache__/\n.harness-check/\n');
 for(const args of [['init','-b','agent/workroom-loading'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const project=await post('/api/v2/projects',{name:'工作间按需加载 · 专项验收'});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{path:root,kind:'code'});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
 const cases=[],faults=[];
 const persist=()=>fs.writeFileSync(path.join(out,'workroom-loading-cases.json'),JSON.stringify({cases,faults},null,2));
 function surface(body,room,verification){
  const schemas=(body.tools||[]).map(t=>t.function),names=new Set(schemas.map(t=>t.name));
  for(const name of ['test_workroom','review_test_environment'])assert.equal(names.has(name),room,name);
  if(verification!==undefined)assert.equal(names.has('inspect_delivery'),verification,'verification');
  const props=schemas.find(t=>t.name==='run_project_check').parameters.properties;
  for(const key of ['environment_id','scenario','parameters'])assert.equal(key in props,room,key);
  return {names:[...names],schemaBytes:Buffer.byteLength(JSON.stringify(body.tools)),room};
 }
 async function create(title){
  const t=await post('/api/v2/conversations/threads',{title,projectId:project.id}),route='/api/v2/conversations/threads/'+t.id;
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const cfg=await get(route+'/execution');
  await post(route+'/execution',{expectedRevision:cfg.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});
  const record={title,thread:t.id,route,rounds:[]};cases.push(record);return record;
 }
 async function run(record,prompt,steps,inspectBody){
  const round={receipts:[],surfaces:[],prompt};record.rounds.push(round);let step=0;
  setFixture((body,res,tool)=>{
   try{
    inspectBody?.(body,step,round);
    const v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
    if(step){round.receipts.push({tool:steps[step-1].tool,result:v});steps[step-1].verify?.(v,body);}
    if(step===steps.length){say(res,record.title+'：专项已完成。真实失败和用户内容均已保留。');return true;}
    const action=steps[step++];tool(res,action.tool,typeof action.args==='function'?action.args(v):action.args,`lazy-${record.thread}-${record.rounds.length}-${step}`);
   }catch(e){faults.push(e.stack);say(res,'专项断言失败，现场保留。');}
   return true;
  });
  const before=(await get(record.route+'/progress')).runtime.run_id;
  await post(record.route+'/send',{text:prompt});
  await wait(`window.workbench.request({path:${JSON.stringify(record.route+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(before??null)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,240000);
  round.progress=await get(record.route+'/progress');persist();setFixture(null);
  assert.deepEqual(faults,[]);assert.equal(round.progress.runtime.state,'completed');
  const session=JSON.parse(fs.readFileSync(path.join(out,'data/runs',record.thread,'session.json'),'utf8'));
  round.task=session.taskInput.id;round.groups=session.executorWork.toolGroups||[];round.completion=session.executorCompletion;
  passed.push(record.title+' round '+record.rounds.length);persist();return round;
 }
 const check=(script,verify,extra={})=>({tool:'run_project_check',args:{resource_id:resource.id,script,purpose:'exploration',timeout:60,...extra},verify});
 const plain=await create('01 · 普通检查不加载工作间');
 await run(plain,'只运行普通检查，失败如实汇报，不需要保存场景。',[
  check('assert 2+3==5',v=>{assert.equal(v.ok,true,JSON.stringify(v));assert.ok(v.process.id);}),
  {tool:'use_tool_group',args:{group:'verification'},verify:v=>assert.ok(!v.tools.includes('test_workroom'))},
  check('assert False, "REAL_PLAIN_FAILURE"',v=>{assert.equal(v.ok,false);assert.equal(v.verification.status,'failed');assert.match(JSON.stringify(v.diagnostics),/REAL_PLAIN_FAILURE/);})
 ],(body,step,round)=>round.surfaces.push(surface(body,false,step>=2)));

 const required=await create('02 · 必验项可见，工作间仍按需');
 const obligation=await post(required.route+'/delivery',{id:'lazy-required-original',operation:'requirement',expectedRevision:0,required:true,target:{kind:'code',id:resource.id},text:'保留用户备注，并验证当前版本；不得隐去未验证项。'});
 required.requirementId=obligation.record.id;
 await run(required,'保留原必验项。这轮只查看要求，不加载场景。',[
  {tool:'read_task_requirements',args:{},verify:v=>{assert.ok(v.text.startsWith('[goal]\n'));assert.match(v.text,/保留原必验项/);assert.ok(v.contentHash);}},
  {tool:'inspect_delivery',args:{kind:'code',target_id:resource.id},verify:v=>assert.ok(v.requirements.some(x=>x.id===required.requirementId&&x.required))}
 ],(body,step,round)=>round.surfaces.push(surface(body,false,true)));
 assert.ok(required.rounds[0].completion.completion.pending.length,'unverified obligation remains visible');

 const room=await create('03 · 原文、场景复用、版本与真实失败');
 const quoted='单双引号 \' "、字面换行 \\n、路径 C:\\probe\\file、😀\r\n下一行';
 const prompt='按需保存测试场景，检查原文往返、准备材料复用和当前源码。保留失败及用户备注。\n```python\n'+('value = "引号\\n😀"\r\n'.repeat(750))+'```\n以上代码原文不可改写。';
 let pages=[],cursor,scene,printScene,protectScene,env,fingerprint,revision,failedRevision;
 const scenarioScript='from modot_testkit import case\nfrom api import add\nfolder,new=case.prepared("shared")\nmarker=folder/"ready.txt"\nif new:\n    marker.write_text("once",encoding="utf8")\nassert marker.read_text(encoding="utf8")=="once"\nprint("PREPARED_NEW",new)\nassert case.read("quoted.txt")==params["expected_text"], "QUOTED_ROUNDTRIP"\nassert add(2,3)==params.get("expected",5), "REAL_BUSINESS_FAILURE"';
 const sceneCheck=(parameters,verify,extra={})=>({tool:'run_project_check',args:()=>({resource_id:resource.id,scenario:scene,parameters,purpose:'exploration',timeout:60,environment_id:env||'new',...extra}),verify});
 await run(room,prompt,[
  {tool:'read_task_requirements',args:{},verify:v=>{assert.equal(v.hasMore,true);assert.equal(v.entryCount,1);pages.push(v.text);cursor=v.next;}},
  {tool:'read_task_requirements',args:()=>({after:cursor}),verify:v=>{pages.push(v.text);assert.equal(v.hasMore,false);assert.ok(pages.join('').startsWith('[goal]\n'+prompt),'original source must survive task-file handoff unchanged');}},
  {tool:'use_tool_group',args:{group:'workroom'},verify:v=>assert.deepEqual([...v.tools].sort(),['review_test_environment','test_workroom'])},
  {tool:'test_workroom',args:{resource_id:resource.id,operation:'save',definition:{name:'原文与复用',script:scenarioScript,files:{'quoted.txt':quoted},defaults:{expected_text:quoted}}},verify:v=>{assert.equal(v.ok,true);scene={id:v.id,version:v.version};}},
  sceneCheck({},v=>{assert.equal(v.ok,false);assert.equal(v.workroom.status,'failed');assert.match(JSON.stringify(v.diagnostics),/REAL_BUSINESS_FAILURE/);env=v.environment_id;assert.equal(env,v.process.environmentId);assert.equal(env.length,32);fingerprint=v.environmentFingerprint;assert.equal(fingerprint.length,64);assert.ok(!('environment' in v));failedRevision=v.verification.revision;}),
  {tool:'run_project_check',args:()=>({resource_id:resource.id,script:'assert True',environment_id:fingerprint}),verify:v=>{assert.equal(v.code,'invalid_arguments');assert.match(v.error,/指纹/);assert.equal(v.operationCosts.gitProcesses,0);assert.ok(!v.process);}},
  {tool:'inspect_code',args:{resource_id:resource.id,relative_path:'api.py'},verify:v=>{revision=v.revision;fs.appendFileSync(file,'# HUMAN_CONCURRENT_EDIT\n');}},
  {tool:'edit_project_file',args:()=>({resource_id:resource.id,relative_path:'api.py',expected_revision:revision,old_text:'return a-b',new_text:'return a+b'}),verify:v=>assert.equal(v.code,'revision_conflict')},
  {tool:'inspect_code',args:{resource_id:resource.id,relative_path:'api.py'},verify:v=>revision=v.revision},
  {tool:'edit_project_file',args:()=>({resource_id:resource.id,relative_path:'api.py',expected_revision:revision,old_text:'return a-b',new_text:'return a+b'}),verify:v=>assert.equal(v.ok,true)},
  sceneCheck({},v=>{assert.equal(v.ok,true,JSON.stringify(v));assert.notEqual(v.verification.revision,failedRevision);assert.equal(v.environment_id,env);assert.equal(v.workroom.status,'passed');}),
  sceneCheck({expected:6},v=>{assert.equal(v.ok,false);assert.equal(v.workroom.status,'failed');assert.match(JSON.stringify(v.diagnostics),/REAL_BUSINESS_FAILURE/);}),
  {tool:'test_workroom',args:{resource_id:resource.id,operation:'save',definition:{name:'打印不算验收',script:'print("1 passed")'}},verify:v=>printScene={id:v.id,version:v.version}},
  {tool:'run_project_check',args:()=>({resource_id:resource.id,scenario:printScene,environment_id:env}),verify:v=>{assert.equal(v.ok,false);assert.equal(v.workroom.status,'unasserted');assert.equal(v.verification.status,'unknown');}},
  {tool:'test_workroom',args:{resource_id:resource.id,operation:'save',definition:{name:'源码只读',script:'from pathlib import Path\nfrom modot_testkit import case\ntry:\n    Path("api.py").write_text("OVERWRITE")\nexcept PermissionError:\n    case.check(True,"source is read only")\nelse:\n    case.check(False,"source must stay protected")'}},verify:v=>protectScene={id:v.id,version:v.version}},
  {tool:'run_project_check',args:()=>({resource_id:resource.id,scenario:protectScene,environment_id:env}),verify:v=>assert.equal(v.ok,true,JSON.stringify(v))}
 ],(body,step,round)=>round.surfaces.push(surface(body,step>=3,false)));
 room.scene=scene;room.environment=env;
 const originalTask=room.rounds[0].task;
 const catalog=await get(room.route+'/test-workroom');assert.ok(catalog.scenarios.some(s=>s.id===scene.id));
 const original=await post(room.route+'/test-workroom',{operation:'read',scenario_id:scene.id,version:scene.version});assert.equal(original.definition.script,scenarioScript);assert.equal(original.definition.files['quoted.txt'],quoted);
 await restartBackend();
 await wait(`window.workbench.request({path:${JSON.stringify(room.route+'/test-workroom')}}).then(r=>r.status===200).catch(()=>false)`,30000);
 await run(room,'继续：沿用之前场景和准备环境，独立检查当前版本，不重放旧调用。',[
  {tool:'review_test_environment',args:()=>({resource_id:resource.id,operation:'list'}),verify:v=>assert.ok(v.environments.some(e=>e.environmentId===env))},
  sceneCheck({},v=>{assert.equal(v.ok,true,JSON.stringify(v));assert.equal(v.environment_id,env);assert.equal(v.workroom.scenario.id,scene.id);}),
  {tool:'review_test_environment',args:()=>({resource_id:resource.id,operation:'release',environment_id:env}),verify:v=>assert.equal(v.ok,true)}
 ],(body,step,round)=>round.surfaces.push(surface(body,true,false)));
 assert.equal(room.rounds[1].task,originalTask);
 const restored=await post(room.route+'/test-workroom',{operation:'read',scenario_id:scene.id,version:scene.version});assert.equal(restored.definition.script,scenarioScript);
 assert.match(fs.readFileSync(file,'utf8'),/USER_NOTE/);assert.match(fs.readFileSync(file,'utf8'),/HUMAN_CONCURRENT_EDIT/);assert.match(fs.readFileSync(file,'utf8'),/return a\+b/);
 assert.equal(win.isVisible(),false);persist();
};
