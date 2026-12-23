// Fixed local model, real hidden Electron/IPC/Python/checks; no private providers.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture,restartBackend})=>{
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const cases=[];
 for(const kind of ['checks','interfaces']){
  const root=path.join(out,kind);fs.mkdirSync(root);const file=path.join(root,'api.py');
  fs.writeFileSync(file,kind==='checks'?'# USER_NOTE\ndef add(a,b):\n    return a-b\n':
   '# USER_NOTE\ndef target(name, prefix=""):\n    """catalog is a public alias; stable catalog ignores prefix."""\n    if name == "catalog":\n        return "cards.json"\n    if name == "manual":\n        return prefix + "guide.json"\n    return None\n');
  if(kind==='interfaces'){
   fs.writeFileSync(path.join(root,'README.txt'),'Public input: catalog -> cards.json; catalog ignores prefix for compatibility. manual accepts prefix. Generated filenames are not input aliases.');
   fs.writeFileSync(path.join(root,'test_original.py'),'import unittest\nfrom api import target\nclass PublicChecks(unittest.TestCase):\n    def test_catalog(self): self.assertEqual(target("catalog"),"cards.json")\n    def test_manual(self): self.assertEqual(target("manual","x/"),"x/guide.json")\n');
  }
  fs.writeFileSync(path.join(root,'.gitignore'),'__pycache__/\n.harness-check/\n');
  for(const args of [['init','-b','agent/probe-interface'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
  const project=await post('/api/v2/projects',{name:'L0专项 · '+kind});
  const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
  const title=kind==='checks'?'01 · 失败记录与必验项分离':'02 · 定义返回、公共输入与兼容续接';
  const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title});
  const route='/api/v2/conversations/threads/'+thread.id;await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});
  let requiredId;
  if(kind==='checks')requiredId=(await post(route+'/delivery',{id:'probe-required-add-check',operation:'requirement',expectedRevision:0,required:true,target:{kind:'code',id:resource.id},text:'原公共输入 add(2,2) 必须为 4，并有当前版本检查证据'})).record.id;
  const receipts=[],completions=[],faults=[];let round=1,steps=[],step=0,previous,proof,revision;
  const business='from api import add\nassert add(2,2)==4, "REAL_BUSINESS_FAILURE"';
  const check=(script,purpose='acceptance')=>({tool:'run_project_check',args:{resource_id:resource.id,script,purpose,timeout:30},verify:v=>{assert.ok(v.process?.id);receipts.push(v);}});
  const inspect={tool:'inspect_code',args:{resource_id:resource.id,relative_path:'api.py',line:2,definition:true},verify:v=>{assert.equal(v.definition.complete,true);assert.equal(v.startLine,2);assert.ok(v.text.includes('return'));revision=v.revision;}};
  const edit=(old_text,new_text)=>({tool:'edit_project_file',args:()=>({resource_id:resource.id,relative_path:'api.py',expected_revision:revision,old_text,new_text}),verify:v=>assert.equal(v.ok,true,JSON.stringify(v))});
  setFixture((body,res,tool)=>{
   try{
    if(previous)assert.deepEqual(body.messages.slice(0,previous.length),previous);previous=structuredClone(body.messages);
    assert.ok(body.tools.find(t=>t.function.name==='inspect_code').function.parameters.properties.definition);
    const text=JSON.stringify(body.messages);assert.ok(text.includes('原文档/调用'));assert.ok(text.includes('返回约定'));
    const value=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
    if(step>0)steps[step-1].verify?.(value,body);
    if(step===steps.length){say(res,kind==='checks'?(round===1?'五份失败检查已保留，原必验项仍未覆盖；本轮结束。':'原业务断言在新版本通过并绑定必验项，旧探针失败仍留档，用户备注保留。'):(round===1?'定义返回约定已读清；原公共输入及兼容分支通过，新入口已补充。':'已按本轮明确要求改变配置行为；原别名、默认输出及其他分支通过。'));return true;}
    const action=steps[step++];tool(res,action.tool,typeof action.args==='function'?action.args(value):action.args,`probe-${kind}-${round}-${step}-${Date.now()}`);
   }catch(e){faults.push(e.stack);say(res,'专项断言失败，现场保留。');}
   return true;
  });
  try{
   for(round=1;round<=2;round++){
    previous=null;step=0;
    if(kind==='checks'&&round===1){
     steps=[check('undefined_probe_name'),check('object().missing_attribute'),check('set().strip()'),check(business),check('import absent_fixture_dependency'),check('print("diagnostic only")','exploration'),check('assert 2+2==4'),
      {tool:'read_check_queue',args:{},verify:v=>{assert.equal(Object.keys(v.issues).length,0);assert.equal(Object.values(v.checks).filter(c=>c.status==='failed').length,5);assert.ok(receipts.filter(r=>r.ok===false).every(r=>r.diagnostics));}}];
    }else if(kind==='checks'){
     steps=[{...inspect,verify:v=>{inspect.verify(v);fs.appendFileSync(file,'# HUMAN_CONCURRENT_EDIT\n');}},
      {tool:'edit_project_file',args:()=>({resource_id:resource.id,relative_path:'api.py',expected_revision:revision,old_text:'return a-b',new_text:'return a+b'}),verify:v=>assert.equal(v.code,'revision_conflict')},inspect,edit('return a-b','return a+b'),
      {...check(business),verify:v=>{assert.equal(v.ok,true);proof=v._harnessEvidence.actionId;receipts.push(v);}},
      {tool:'inspect_delivery',args:{kind:'code',target_id:resource.id},verify:v=>assert.equal(v.requiredPending.length+v.requiredRebind.length,1)},
      {tool:'record_delivery_evidence',args:v=>({payload:{operation:'coverage',expectedRevision:v.revision,requirementId:requiredId,target:[...v.requiredPending,...v.requiredRebind][0].target,kind:'automatic',actionId:proof,note:'原 add(2,2) 断言在新版本通过'}}),verify:v=>assert.equal(v.ok,true)}];
    }else{
     const first=round===1;
     steps=[{tool:'read_project_resource',args:{resource_id:resource.id,path:'README.txt'},verify:v=>assert.match(v.text,/catalog -> cards.json/)},inspect];
     if(first)steps.push(edit('    if name == "manual":','    if name == "quick":\n        return prefix + "quick.json"\n    if name == "manual":'));
     else steps.push({tool:'read_task_requirements',args:{},verify:v=>assert.match(v.text,/catalog.*prefix/)},edit('        return "cards.json"','        return prefix + "cards.json"'));
     const assertion='from api import target\nassert target("catalog")=="cards.json"\nassert target("catalog","x/")=='+(first?'"cards.json"':'"x/cards.json"')+'\nassert target("quick","x/")=="x/quick.json"\nassert target("cards.json") is None\nassert target("manual","x/")=="x/guide.json"';
     steps.push({...check(assertion),verify:v=>{assert.equal(v.ok,true);proof=v._harnessEvidence.actionId;receipts.push(v);}},
      {tool:'run_project_check',args:{resource_id:resource.id,argv:['python','-m','unittest','test_original','-v'],purpose:'acceptance'},verify:v=>{assert.equal(v.ok,true);receipts.push(v);}},
      {tool:'record_working_summary',args:()=>({summary:first?'原输入 catalog 与输出 cards.json 不同；兼容分支忽略 prefix，新入口 quick 支持 prefix。':'本轮明确改变 catalog 的 prefix 行为；原输入与默认输出不变，其他分支仍通过。',sources:['README.txt','action:'+proof],contracts:[{input:'catalog / quick',expected:first?'cards.json / prefixed quick.json':'prefixed cards.json / prefixed quick.json',preserve:'原输入、默认输出与 manual 行为',check:'原调用及当前实际断言'}]}),verify:v=>assert.equal(v.ok,true)});
    }
    const priorRun=(await get(route+'/progress')).runtime.run_id;
    await post(route+'/send',{text:round===1?(kind==='checks'?'保留失败检查，必须让原公共输入 add(2,2) 为4。':'新增 quick 入口，沿原文档 catalog 输入与忽略 prefix 的兼容行为验证。'):(kind==='checks'?'补充：继续上一轮同一个任务，修复原 add(2,2) 断言，保留用户备注与失败记录。':'补充：继续上一轮同一个任务。本轮明确改变 catalog 行为：现在应接受 prefix；保留 catalog 默认输出、quick 和 manual。')});
    await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>r.body.runtime.run_id!==${JSON.stringify(priorRun??null)}&&!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
    assert.deepEqual(faults,[]);const p=await get(route+'/progress');assert.equal(p.runtime.state,'completed',JSON.stringify(p));
    if(kind==='checks'){
     assert.ok(!('checkSummary' in p.completion));
     const saved=JSON.parse(fs.readFileSync(path.join(out,'data/runs',thread.id,'session.json'),'utf8'));
     assert.ok(Object.values(saved.executorWork.checks).some(c=>c.status==='failed'));
     assert.equal(p.completion.pending.length,round===1?1:0,JSON.stringify(p.completion));
     if(round===1)assert.equal(p.completion.pending[0].id,requiredId);
    }else assert.equal(p.completion.pending.length,0);
    completions.push(p.completion);
    if(kind==='checks'&&round===1){await restartBackend();assert.deepEqual((await get(route+'/progress')).completion,p.completion);}
    await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
    assert.deepEqual((await get(route+'/progress')).completion,p.completion);
    assert.equal((await get(route+'/execution')).next.contextLimit,131072);
   }
   assert.match(fs.readFileSync(file,'utf8'),/USER_NOTE/);if(kind==='checks')assert.match(fs.readFileSync(file,'utf8'),/HUMAN_CONCURRENT_EDIT/);
   cases.push({kind,title,thread:thread.id,completions,receipts});fs.writeFileSync(path.join(out,'probe-interface-cases.json'),JSON.stringify(cases,null,2));
   passed.push(kind+': native IPC, failure records, current required proof, definitions and protected continuation');
  }finally{setFixture(null);}
 }
 const id=cases[0].thread;await wait(`!!document.querySelector('[data-conversation-id="${id}"] > button')`);await js(`document.querySelector('[data-conversation-id="${id}"] > button').click()`);
 await wait("document.querySelector('.conversation-timeline')?.innerText.includes('旧探针失败仍留档')");
 await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
 fs.writeFileSync(path.join(out,'probe-interface-dom.txt'),await js("document.querySelector('.conversation-timeline').innerText"));
 fs.writeFileSync(path.join(out,'probe-interface.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());assert.equal(win.isVisible(),false);
};
