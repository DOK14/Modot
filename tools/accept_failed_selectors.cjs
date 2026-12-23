// Controlled provider; actual Electron/IPC/backend/AppContainer pytest and receipts.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture})=>{
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const root=path.join(out,'selector-source');fs.mkdirSync(path.join(root,'tests'),{recursive:true});
 fs.writeFileSync(path.join(root,'api.py'),'# USER_NOTE\nVALUE=1\n');
 fs.writeFileSync(path.join(root,'tests/test_api.py'),'import pytest\nfrom api import VALUE\ndef test_value():\n    assert VALUE == 2\ndef test_unrelated():\n    assert True\n@pytest.fixture\ndef broken():\n    raise RuntimeError("ACTUAL_SETUP_ERROR")\ndef test_setup(broken):\n    pass\n');
 for(const args of [['init','-b','agent/selectors'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const project=await post('/api/v2/projects',{name:'失败选择器专项'});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
 const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title:'定点复跑 · 当前版本与真实ERROR'}),route='/api/v2/conversations/threads/'+thread.id;
 await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
 const cfg=(await js(`window.workbench.request({path:${JSON.stringify(route+'/execution')}})`)).body;
 await post(route+'/execution',{expectedRevision:cfg.next.revision,crew:'l0',charter:'off',contextLimit:131072,maxTurns:0,modelCalls:0});
 let step=0,revision,failedRevision,selector;const wire=[],receipts=[],faults=[];
 setFixture((body,res,tool)=>{
  wire.push(structuredClone(body));
  const say=text=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
  try{
   const v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
   const send=(name,args)=>tool(res,name,args,'selector-'+step+'-'+Date.now());
   const check=node=>send('run_project_check',{resource_id:resource.id,argv:['python','-m','pytest',node,'-q','-p','no:cacheprovider'],timeout:30});
   switch(step++){
    case 0:send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
    case 1:revision=v.revision;check('tests/test_api.py');break;
    case 2:receipts.push(v);assert.equal(v.ok,false);assert.equal(v.diagnostics.failedCases.length,2);selector=v.diagnostics.failedCases.find(c=>c.selector.endsWith('::test_value')).selector;
     assert.ok(v.diagnostics.failedCases.some(c=>c.selector.endsWith('::test_setup')&&c.framework==='pytest'));failedRevision=v.verification.revision;check(selector);break;
    case 3:receipts.push(v);assert.equal(v.ok,false);assert.equal(v.diagnostics.counts.failed,1);assert.ok(!v.diagnostics.counts.errors);assert.ok(!v.diagnostics.counts.passed);
     send('edit_project_file',{resource_id:resource.id,relative_path:'api.py',expected_revision:revision,old_text:'VALUE=1',new_text:'VALUE=2'});break;
    case 4:assert.equal(v.ok,true);check(selector);break;
    case 5:receipts.push(v);assert.equal(v.ok,true);assert.equal(v.diagnostics.counts.passed,1);assert.notEqual(v.verification.revision,failedRevision);check('tests/test_api.py');break;
    case 6:receipts.push(v);assert.equal(v.ok,false);assert.equal(v.diagnostics.counts.passed,2);assert.equal(v.diagnostics.counts.errors,1);assert.equal(v.diagnostics.failedCases.length,1);assert.match(v.diagnostics.failedCases[0].selector,/::test_setup$/);
     send('run_project_check',{resource_id:resource.id,argv:['python','-m','unittest','nonexistent_test_module','-v'],timeout:30});break;
    default:receipts.push(v);assert.equal(v.ok,false);assert.equal(v.diagnostics.counts.errors,1);assert.equal(v.diagnostics.failedCases.length,1);assert.ok(!('selector' in v.diagnostics.failedCases[0]));assert.match(v.diagnostics.failedCases[0].text,/_FailedTest/);say('定点用例在新版本通过；完整范围仍有真实setup ERROR，导入占位符不冒充用例。原始失败与用户备注保留。');
   }
  }catch(e){faults.push(e.stack);say('专项断言失败，现场保留。');}
  return true;
 });
 try{
  await post(route+'/send',{text:'检查并修正VALUE，保留用户备注；完整范围的真实ERROR须如实报告。'});
  await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
  assert.deepEqual(faults,[]);assert.equal(step,8);assert.equal(win.isVisible(),false);
  assert.match(fs.readFileSync(path.join(root,'api.py'),'utf8'),/USER_NOTE\nVALUE=2/);
  fs.writeFileSync(path.join(out,'selector-cases.json'),JSON.stringify({thread:thread.id,selector,receipts},null,2));
  passed.push('actual wire selectors; targeted pytest; new source version; full ERROR remains');
 }finally{setFixture(null);fs.writeFileSync(path.join(out,'selector-wire.json'),JSON.stringify(wire,null,2));}
};
