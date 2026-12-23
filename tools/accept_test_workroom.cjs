// Fixed local provider, real existing hidden Electron -> IPC -> isolated checks.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture,restartBackend})=>{
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const assertScenario=(receipt,status,exitCode=0)=>{
  assert.equal(receipt.execution?.executed,true,JSON.stringify(receipt));
  assert.equal(receipt.execution.exitCode,exitCode,JSON.stringify(receipt));
  assert.equal(receipt.workroom?.status,status,JSON.stringify(receipt));
 };
 const evidence=[],faults=[];let receipts=[],env,scene,revision;
 const keep=v=>{
  if(v.process?.id){const raw=JSON.parse(fs.readFileSync(path.join(out,'data/runs/workbench/processes',v.process.id+'.json'),'utf8'));v.measured=raw.timingsMs;}
  receipts.push(v);env=v.process?.environmentId||env;return v;
 };
 const benchmark=path.join(require('node:os').homedir(),'AppData','Local','harness-public-benchmark','expanded-paired-v1');
 function framework(kind){
  // New disposable fixture only; upstream archive/old cases remain untouched.
  const source=path.join(benchmark,'source',kind==='django'?'django__django-16560':'sphinx-doc__sphinx-10673');
  const target=path.join(out,kind+'-fixture');fs.mkdirSync(target);
  const copy=(from,to)=>fs.cpSync(from,to,{recursive:true,filter:p=>!p.includes('__pycache__')&&!p.endsWith('.pyc')});
  copy(path.join(source,kind),path.join(target,kind));
  if(kind==='django'){
   fs.mkdirSync(path.join(target,'tests'));
   for(const name of [...fs.readdirSync(path.join(source,'tests')).filter(n=>n.endsWith('.py')),'utils_tests'])copy(path.join(source,'tests',name),path.join(target,'tests',name));
  }
  for(const args of [['init','-b','agent/workroom'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','framework fixture']])execFileSync(process.env.HARNESS_GIT,args,{cwd:target,windowsHide:true});
  return target;
 }
 async function run(kind,title,root,makeSteps){
  const project=await post('/api/v2/projects',{name:'轻量工作间 · '+kind});
  const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:kind==='core',execute:true,confirm:true});
  const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title});
  const route='/api/v2/conversations/threads/'+thread.id;
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});
  let steps=makeSteps(resource),step=0;receipts=[];env=null;scene=null;
  setFixture((body,res,tool)=>{
   try{
    const value=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
    if(step)steps[step-1].verify?.(value,body);
    if(step===steps.length){say(res,title+'：固定专项完成，场景与原始失败均留档。');return true;}
    const action=steps[step++];tool(res,action.tool,typeof action.args==='function'?action.args(value):action.args,`room-${kind}-${step}-${Date.now()}`);
   }catch(e){faults.push(e.stack);say(res,'工作间专项断言失败，现场保留。');}
   return true;
  });
  const previousRun=(await get(route+'/progress')).runtime.run_id;
  await post(route+'/send',{text:title+'。执行固定场景，保留真实失败与用户内容；不扩大检查范围。'});
  await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(previousRun??null)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,240000);
  assert.deepEqual(faults,[]);assert.equal((await get(route+'/progress')).runtime.state,'completed');
  const catalog=await get(route+'/test-workroom');assert.ok(catalog.scenarios.some(s=>s.id===scene?.id));
  const human=await post(route+'/test-workroom',{operation:'read',scenario_id:scene.id,version:scene.version});assert.equal(human.version,scene.version);
  evidence.push({kind,thread:thread.id,title,scene,receipts,catalog:catalog.scenarios});
  fs.writeFileSync(path.join(out,'workroom-cases.json'),JSON.stringify(evidence,null,2));
  setFixture(null);passed.push(kind+': scenes/environment/current-version/failure evidence');
  return {route,resource,thread};
 }
 const root=path.join(out,'core');fs.mkdirSync(root);fs.writeFileSync(path.join(root,'api.py'),'# USER_NOTE\ndef add(a,b):\n    return a-b\n');
 for(const args of [['init','-b','agent/workroom'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const current=await run('core','01 · 工作间复用、改源码与真实失败',root,r=>{
  const manage=(operation,args={},verify)=>({tool:'test_workroom',args:{resource_id:r.id,operation,...args},verify});
  const check=(parameters={},verify,more={})=>({tool:'run_project_check',args:()=>({resource_id:r.id,scenario:scene,parameters,purpose:'acceptance',environment_id:env||'new',...more}),verify:v=>{keep(v);verify?.(v);}});
  const script='from modot_testkit import case\nfrom api import add\nfolder,new=case.prepared("fixture")\nif new:\n    (folder/"prepared").write_text("once")\nassert (folder/"prepared").read_text()=="once"\nprint("PREPARED_NEW",new)\nassert add(2,3)==params.get("expected",5), "REAL_BUSINESS_FAILURE"';
  return [
   {tool:'use_tool_group',args:{group:'workroom'},verify:v=>assert.ok(v.tools.includes('test_workroom'))},
   manage('list',{},v=>assert.equal(v.scenarios.length,4)),
   manage('save',{definition:{name:'addition',script}},v=>{assert.equal(v.ok,true,JSON.stringify(v));scene={id:v.id,version:v.version};}),
   check({},v=>{assertScenario(v,'failed',1);assert.match(v.diagnostics.firstFailure.text,/REAL_BUSINESS_FAILURE/);assert.ok(env);}),
   {tool:'inspect_code',args:{resource_id:r.id,relative_path:'api.py'},verify:v=>{revision=v.revision;fs.appendFileSync(path.join(root,'api.py'),'# HUMAN_CONCURRENT_EDIT\n');}},
   {tool:'edit_project_file',args:()=>({resource_id:r.id,relative_path:'api.py',expected_revision:revision,old_text:'return a-b',new_text:'return a+b'}),verify:v=>assert.equal(v.code,'revision_conflict')},
   {tool:'inspect_code',args:{resource_id:r.id,relative_path:'api.py'},verify:v=>revision=v.revision},
   {tool:'edit_project_file',args:()=>({resource_id:r.id,relative_path:'api.py',expected_revision:revision,old_text:'return a-b',new_text:'return a+b'}),verify:v=>assert.equal(v.ok,true,JSON.stringify(v))},
   check({},v=>{assertScenario(v,'passed');assert.ok(v.execution.sourceRevision);assert.notEqual(v.execution.sourceRevision,receipts[0].execution.sourceRevision);assert.equal(v.measured.workspaceReused,true);}),
   check({expected:6},v=>{assertScenario(v,'failed',1);assert.notEqual(v.process.id,receipts[1].process.id);}),
   manage('read',{},()=>{}), // replaced below with actual reference
  ].map(a=>a.tool==='test_workroom'&&a.args.operation==='read'?{...a,args:()=>({resource_id:r.id,operation:'read',scenario_id:scene.id,version:scene.version})}:a);
 });
 await restartBackend();
 await wait(`window.workbench.request({path:${JSON.stringify(current.route+'/test-workroom')}}).then(r=>r.status===200).catch(()=>false)`,30000);
 assert.ok((await get(current.route+'/test-workroom')).scenarios.some(s=>s.id===scene.id));
 const oldScene=scene;
 const saveHuman=await post(current.route+'/test-workroom',{operation:'save',scenario_id:scene.id,expected_version:scene.version,definition:{name:'addition extended',script:'assert params.get("n",4)==4'}});
 assert.notEqual(saveHuman.version,scene.version);
 const stale=await request(current.route+'/test-workroom',{operation:'save',scenario_id:oldScene.id,expected_version:oldScene.version,definition:{name:'stale',script:'pass'}});assert.equal(stale.status,409);
 assert.match(fs.readFileSync(path.join(root,'api.py'),'utf8'),/HUMAN_CONCURRENT_EDIT/);
 // Resume the same task after hard backend exit, then explicitly release/rebuild.
 let follow=0;const moreFaults=[];const resumed=[];let resumedEnvironment,releaseReceipt,printReceipt;receipts=[];
 const nextScene={id:saveHuman.id,version:saveHuman.version};
 const followSteps=[
  {tool:'run_project_check',args:()=>({resource_id:current.resource.id,scenario:nextScene,environment_id:'new'}),verify:v=>{
   assertScenario(v,'passed');
   resumed.push(keep(v));
   resumedEnvironment=v.process.environmentId;
   assert.ok(resumedEnvironment,'a newly prepared environment must return its ID');
   assert.equal(v.workroom.scenario.version,nextScene.version);
  }},
  {tool:'review_test_environment',args:()=>({resource_id:current.resource.id,operation:'release',environment_id:resumedEnvironment}),verify:v=>{releaseReceipt=v;}},
  {tool:'run_project_check',args:()=>({resource_id:current.resource.id,scenario:nextScene,parameters:{n:4,iteration:2},environment_id:'new'}),verify:v=>{assertScenario(v,'passed');resumed.push(keep(v));assert.notEqual(v.process.environmentId,resumedEnvironment);assert.equal(v.measured.workspaceReused,false);}},
  {tool:'test_workroom',args:{resource_id:current.resource.id,operation:'save',definition:{name:'print is not acceptance',script:'print("1 passed")'}},verify:v=>scene={id:v.id,version:v.version}},
  {tool:'run_project_check',args:()=>({resource_id:current.resource.id,scenario:scene}),verify:v=>{
   assertScenario(v,'unasserted');
   assert.equal(v.execution.recordedState,'unknown');
   assert.equal(v.verification,undefined);
   printReceipt=keep(v);
   resumed.push(printReceipt);
  }},
  {tool:'test_workroom',args:{resource_id:current.resource.id,operation:'save',definition:{name:'source remains protected',script:'from pathlib import Path\nfrom modot_testkit import case\ntry:\n    Path("api.py").write_text("OVERWRITE")\nexcept PermissionError:\n    case.check(True,"source read only")\nelse:\n    case.check(False,"source must remain read only")'}},verify:v=>scene={id:v.id,version:v.version}},
  {tool:'run_project_check',args:()=>({resource_id:current.resource.id,scenario:scene}),verify:v=>{assertScenario(v,'passed');resumed.push(keep(v));assert.match(fs.readFileSync(path.join(root,'api.py'),'utf8'),/HUMAN_CONCURRENT_EDIT/);}}
 ];
 setFixture((body,res,tool)=>{try{const v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');if(follow)followSteps[follow-1].verify?.(v);if(follow===followSteps.length){say(res,'强退后的场景、环境操作和当前版本检查均已记录。');return true;}const a=followSteps[follow++];tool(res,a.tool,a.args(),`room-resume-${follow}`);}catch(e){moreFaults.push(e.stack);say(res,'续接专项失败，现场保留。');}return true;});
 // Normalize object and function arguments without changing execution behavior.
 for(const a of followSteps)if(typeof a.args!=='function'){const data=a.args;a.args=()=>data;}
 const beforeResume=(await get(current.route+'/progress')).runtime.run_id;
 await post(current.route+'/send',{text:'补充：继续上一轮同一个任务，验证保留场景、释放后重建和仅打印的结果身份。'});
 await wait(`window.workbench.request({path:${JSON.stringify(current.route+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(beforeResume??null)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
 assert.deepEqual(moreFaults,[]);setFixture(null);
 evidence.push({kind:'resume-release-print',receipts:resumed,release:{environmentId:resumedEnvironment,receipt:releaseReceipt}});
 fs.writeFileSync(path.join(out,'workroom-cases.json'),JSON.stringify(evidence,null,2));
 passed.push('hard exit, explicit new environment, current scenario and read-only source');
 await run('django','02 · Django配方与环境复用',framework('django'),r=>[
  {tool:'use_tool_group',args:{group:'workroom'}},
  {tool:'test_workroom',args:{resource_id:r.id,operation:'list'},verify:v=>{const x=v.scenarios.find(x=>x.id==='builtin:django');scene={id:x.id,version:x.version};}},
  {tool:'test_workroom',args:()=>({resource_id:r.id,operation:'read',scenario_id:scene.id,version:scene.version}),verify:v=>{scene=null;}},
  {tool:'test_workroom',args:{resource_id:r.id,operation:'save',definition:{name:'Django existing utility tests',script:'from modot_testkit import case\ncase.command(["python","tests/runtests.py","utils_tests.test_dateparse","--parallel","1"])'}},verify:v=>scene={id:v.id,version:v.version}},
  ...[1,2].map(n=>({tool:'run_project_check',args:()=>({resource_id:r.id,scenario:scene,parameters:{iteration:n},environment_id:env||'new',timeout:100}),verify:v=>{
   keep(v);
   assertScenario(v,'unasserted');
   assert.equal(v.workroom.commands,1);
   assert.equal(v.diagnostics.testReport.state,'passed');
   assert.ok(v.diagnostics.counts.passed>0);
   if(n===2)assert.equal(v.measured.workspaceReused,true);
  }}))
 ]);
 await run('sphinx','03 · Sphinx普通文档、告警与场景扩展',framework('sphinx'),r=>[
  {tool:'use_tool_group',args:{group:'workroom'}},
  {tool:'test_workroom',args:{resource_id:r.id,operation:'save',definition:{name:'Sphinx normal documents',script:'from modot_testkit import case\nout=case.sphinx({"index.rst":"Demo\\n====\\n\\n.. toctree::\\n\\n   next\\n   missing-page\\n", "next.rst":"Next\\n====\\n"})\nassert "next.html" in case.links(out/"index.html")\nassert params.get("expected","next.html") in case.links(out/"index.html")'}},verify:v=>scene={id:v.id,version:v.version}},
  ...['next.html','absent.html'].map((expected,n)=>({tool:'run_project_check',args:()=>({resource_id:r.id,scenario:scene,parameters:{expected},environment_id:env||'new',timeout:100}),verify:v=>{keep(v);assertScenario(v,n===0?'passed':'failed',n===0?0:1);if(n===1)assert.equal(v.measured.workspaceReused,true);}}))
 ]);
 await wait(`!!document.querySelector('[data-conversation-id="${current.thread.id}"] > button')`);
 await js(`document.querySelector('[data-conversation-id="${current.thread.id}"] > button').click()`);
 await js('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))');
 fs.writeFileSync(path.join(out,'workroom.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
 assert.equal(win.isVisible(),false);
 // Neither failed assertion should prevent running the independent scenarios above.
 const failures=[];
 if(releaseReceipt?.ok===true&&releaseReceipt.released===resumedEnvironment){
  passed.push('the current task can explicitly release its check environment');
 }else{
  failures.push('release the environment created in this turn: '+JSON.stringify(releaseReceipt));
 }
 if(printReceipt?.diagnostics.testReport.state==='not_reported'){
  passed.push('printing a test-like line does not produce a passing test report');
 }else{
  failures.push('print-only check reported tests: '+JSON.stringify(printReceipt?.diagnostics.testReport));
 }
 assert.deepEqual(failures,[]);
};
