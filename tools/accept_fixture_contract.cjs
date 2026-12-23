// Controlled responses, real hidden Electron/IPC/Python/AppContainer and isolated data.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture})=>{
 const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async route=>(await js(`window.workbench.request({path:${JSON.stringify(route)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const results=[];
 for(const kind of ['errors','observations']){
  const root=path.join(out,kind);fs.mkdirSync(root);const file=path.join(root,'api.py');
  fs.writeFileSync(file,kind==='errors'?'# USER_NOTE\ndef add(a,b):\n    return a-b\n':'# USER_NOTE\ndef target(name):\n    return {"overview": "summary.html"}.get(name)\n');
  if(kind==='errors')fs.writeFileSync(path.join(root,'test_checks.py'),'import unittest\nfrom api import add\nclass ApiChecks(unittest.TestCase):\n    def test_fixture_error(self):\n        raise TypeError("FIXTURE_SIGNATURE_ERROR")\n    def test_business_failure(self):\n        self.assertEqual(add(2,2),4,"REAL_BUSINESS_FAILURE")\n');
  fs.writeFileSync(path.join(root,'.gitignore'),'__pycache__/\n.harness-check/\n');
  for(const args of [['init','-b','agent/fixture-contract'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
  const title=kind==='errors'?'01 · ERROR定位与真实失败':'02 · 旧观察与本轮新增要求';
  const project=await post('/api/v2/projects',{name:'L0瘦身专项 · '+title});
  const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
  const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title});const route='/api/v2/conversations/threads/'+thread.id;
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});
  let round=1,step=0,previous=null,failed,processId,taskId;const faults=[],receipts=[],completions=[],observations=[];
  const full=['python','-m','unittest','test_checks','-v'];
  const aliasProbe='from api import target\nassert target("overview")=="summary.html"\nassert target("summary.html") is None';
  const summaries=body=>body.messages.filter(m=>String(m.content).startsWith('[context-update:working-summary:')).map(m=>JSON.parse(m.content.split('\n').slice(2).join('\n')));
  const keep=v=>{receipts.push(v);return v._harnessEvidence.actionId;};
  setFixture((body,res,tool)=>{
   try{
    if(previous)assert.deepEqual(body.messages.slice(0,previous.length),previous,'sent history must not be rewritten');previous=structuredClone(body.messages);
    const instruction=body.messages[0].content;assert.ok(!instruction.includes('交付前逆向验证一遍')&&!instruction.includes('干活前先对一遍'));assert.match(instruction,/fixture/);assert.match(instruction,/未验证范围/);
    assert.match(body.tools.find(t=>t.function.name==='replace_failed_check_entry').function.description,/自定义Python只支持补缺失导入/);
    const v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
    const send=(name,args)=>tool(res,name,args,`fixture-${kind}-${round}-${step}-${Date.now()}`);
    const check=args=>send('run_project_check',{resource_id:resource.id,timeout:30,purpose:'acceptance',...args});
    if(kind==='errors'){
     if(round===1){switch(step++){
      case 0:check({argv:full});break;
      case 1:assert.equal(v.ok,false);failed=keep(v);processId=v.process.id;
       assert.equal(v.diagnostics.failedCases.length,2);assert.ok(v.diagnostics.failedCases.some(c=>c.text.startsWith('ERROR: test_fixture_error')));assert.ok(v.diagnostics.failedCases.some(c=>c.text.startsWith('FAIL: test_business_failure')));
       assert.equal(v.diagnostics.counts.errors,1);assert.equal(v.diagnostics.counts.failed,1);send('read_check_output',{resource_id:resource.id,process_id:processId,after:0});break;
      default:assert.match(v.text,/FIXTURE_SIGNATURE_ERROR/);assert.match(v.text,/REAL_BUSINESS_FAILURE/);say(res,'发现两个问题：夹具签名错误和真实加法失败。原始日志可读，失败保留，未通过验收。');
     }}else{switch(step++){
      case 0:send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
      case 1:fs.appendFileSync(file,'# HUMAN_CONCURRENT_EDIT\n');send('edit_project_file',{resource_id:resource.id,relative_path:'api.py',expected_revision:v.revision,old_text:'return a-b',new_text:'return a+b'});break;
      case 2:assert.equal(v.code,'revision_conflict');send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
      case 3:assert.match(v.text,/HUMAN_CONCURRENT_EDIT/);send('edit_project_file',{resource_id:resource.id,relative_path:'api.py',expected_revision:v.revision,old_text:'return a-b',new_text:'return a+b'});break;
      case 4:assert.equal(v.ok,true);check({argv:full});break;
      case 5:assert.equal(v.ok,false);failed=keep(v);assert.equal(v.diagnostics.failedCases.length,1);assert.match(v.diagnostics.failedCases[0].text,/ERROR: test_fixture_error/);assert.equal(v.diagnostics.counts.passed,1);check({argv:['python','-m','unittest','test_checks.ApiChecks.test_business_failure','-v']});break;
      case 6:assert.equal(v.ok,true);send('replace_failed_check_entry',{failed_action_id:failed,passed_action_id:keep(v),reason:'定点通过不得掩盖完整范围仍有夹具错误'});break;
      default:assert.equal(v.code,'check_replacement_denied');say(res,'加法定点检查已通过，用户并发备注保留；完整检查仍有夹具ERROR，不能用子集通过消除。');
     }}
    }else if(round===1){switch(step++){
     case 0:check({script:aliasProbe});break;
     case 1:assert.equal(v.ok,true);keep(v);send('record_working_summary',{summary:'源码与本轮检查支持overview到summary.html；输出文件名不是公共输入。',sources:['api.py:3'],contracts:[{input:'overview',expected:'summary.html',preserve:'output filename is not an input',check:'api.py:3'}]});break;
     default:{const note=summaries(body).at(-1);assert.equal(note.contractBasis.demandRevision,1);assert.match(note.contractContext,/不代表当前版本验收/);observations.push(note);say(res,'首轮观察已保存：overview映射到summary.html，记录本身不等于后续新需求已验证。');}
    }}else{
     const note=summaries(body).at(-1);
     if(step===0){assert.equal(note.contractBasis.demandRevision,1);assert.match(note.contractContext,/第1轮/);assert.match(note.contractContext,/第2轮/);assert.match(note.contractContext,/未覆盖本轮新增要求/);assert.ok(body.messages.some(m=>String(m.content).includes('新增quickview')));observations.push(note);}
     switch(step++){
      case 0:send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
      case 1:send('edit_project_file',{resource_id:resource.id,relative_path:'api.py',expected_revision:v.revision,old_text:'{"overview": "summary.html"}',new_text:'{"overview": "summary.html", "quickview": "summary.html"}'});break;
      case 2:assert.equal(v.ok,true);check({script:aliasProbe+'\nassert target("quickview")=="summary.html"'});break;
      case 3:assert.equal(v.ok,true);keep(v);send('record_working_summary',{summary:'旧输入继续可用；新增quickview经本轮实际检查支持，输出文件名仍不作为输入。',sources:['api.py:3'],contracts:[{input:'overview or quickview',expected:'summary.html',preserve:'output filename is not an input',check:'api.py:3'}]});break;
      default:assert.equal(note.contractBasis.demandRevision,2);assert.ok(!note.contractContext.includes('旧观察'));assert.match(note.contractContext,/不代表当前版本验收/);observations.push(note);say(res,'本轮新增quickview及旧overview均已实际检查；新观察记录在需求第2轮，旧记录和原证据保留。');
     }
    }
   }catch(error){faults.push(error.stack);say(res,'固定专项断言失败，现场保留。');}
   return true;
  });
  try{
   for(round=1;round<=2;round++){
    step=0;previous=null;await post(route+'/send',{text:round===1?title+'：按原接口检查，保留真实失败与用户备注。':kind==='errors'?'补充：继续上一轮同一个任务，修复加法并保留完整检查的真实结果。':'补充：继续上一轮同一个任务，新增quickview输入映射到摘要页，保留overview；输出文件名仍不是输入。'});
    await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
    assert.deepEqual(faults,[]);const progress=await get(route+'/progress');assert.equal(progress.runtime.state,'completed');assert.equal(progress.completion.pending.length,kind==='errors'?1:0,JSON.stringify(progress.completion));completions.push(progress.completion);
    const state=JSON.parse(fs.readFileSync(path.join(out,'data/runs',thread.id,'session.json'),'utf8'));
    if(round===1)taskId=state.taskInput.id;else assert.equal(state.taskInput.id,taskId);
    assert.equal(state.taskInput.revision,round,'test must actually amend the same task');
    assert.equal((await get(route+'/execution')).next.contextLimit,131072);
    await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});assert.deepEqual((await get(route+'/progress')).completion.pending,progress.completion.pending);
   }
   assert.match(fs.readFileSync(file,'utf8'),/USER_NOTE/);if(kind==='errors')assert.match(fs.readFileSync(file,'utf8'),/HUMAN_CONCURRENT_EDIT/);
   const notePath=path.join(out,'data/runs',thread.id,'working-summaries/executor.json');if(fs.existsSync(notePath))assert.ok(!JSON.parse(fs.readFileSync(notePath,'utf8')).contractContext,'view label must not rewrite stored facts');
   results.push({kind,title,thread:thread.id,completions,receipts,observations});fs.writeFileSync(path.join(out,'fixture-contract-cases.json'),JSON.stringify(results,null,2));passed.push(kind+': ERROR identity, native runtime, prior observations, true failure and protected writes');
  }finally{setFixture(null);}
 }
 const id=results[0].thread;await wait(`!!document.querySelector('[data-conversation-id="${id}"] > button')`);await js(`document.querySelector('[data-conversation-id="${id}"] > button').click()`);await wait("document.querySelector('.conversation-timeline')?.innerText.includes('加法定点检查已通过')");
 await js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
 fs.writeFileSync(path.join(out,'fixture-contract-dom.txt'),await js("document.querySelector('.conversation-timeline').innerText"));
 fs.writeFileSync(path.join(out,'fixture-contract.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());assert.equal(win.isVisible(),false);
};
