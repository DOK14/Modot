// Controlled local model; real Electron, IPC, evidence and AppContainer checks.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture})=>{
 const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async route=>(await js(`window.workbench.request({path:${JSON.stringify(route)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const results=[];
 for(const kind of ['entry','failure']){
  const root=path.join(out,kind);fs.mkdirSync(root);
  const file=path.join(root,'api.py');fs.writeFileSync(file,'# USER_NOTE\ndef add(a,b):\n    return a-b\n');
  fs.writeFileSync(path.join(root,'contract.txt'),'public=overview;output=summary.json');
  fs.writeFileSync(path.join(root,'.gitignore'),'__pycache__/\n.harness-check/\n');
  for(const args of [['init','-b','agent/pending'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
  const project=await post('/api/v2/projects',{name:'验收与上下文专项 · '+kind});
  const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
  const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title:kind==='entry'?'01 · 错误探针替代与接口续接':'02 · 真实失败去重与用户改动保护'});
  const route='/api/v2/conversations/threads/'+thread.id;
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:307200});
  let step=0,round=1,failed,success,processId,previous;const faults=[],completions=[],receipts=[];
  const probe='assert Path("contract.txt").read_text() == "public=overview;output=summary.json"';
  const business='from api import add\nassert add(2,2)==4, "REAL_API_FAILURE"';
  const receipt=v=>{assert.ok(v._harnessEvidence?.actionId,JSON.stringify(v));receipts.push(v);return v._harnessEvidence.actionId;};
  setFixture((body,res,tool)=>{
   try{
    if(previous)assert.deepEqual(body.messages.slice(0,previous.length),previous,'prefix is stable before actual capacity limit');previous=structuredClone(body.messages);
    assert.ok(body.tools.some(t=>t.function.name==='replace_failed_check_entry'));
    const v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
    const send=(name,args)=>tool(res,name,args,`pending-${kind}-${round}-${step}-${Date.now()}`);
    const check=script=>send('run_project_check',{resource_id:resource.id,script,purpose:'acceptance',timeout:30});
    if(kind==='entry'){
     if(round===2){assert.match(JSON.stringify(body.messages),/public alias overview/);assert.match(JSON.stringify(body.messages),/contractBasis/);say(res,'续接已收到接口输入、输出及记录版本；旧探针失败保留，入口已替代。');return true;}
     switch(step++){
      case 0:check(probe);break;
      case 1:assert.equal(v.ok,false);failed=receipt(v);processId=v.process.id;check('from pathlib import Path\n'+probe);break;
      case 2:assert.equal(v.ok,true);success=receipt(v);send('replace_failed_check_entry',{failed_action_id:failed,passed_action_id:success,reason:'原探针缺Path导入，新增导入，业务断言和读取内容不变'});break;
      case 3:assert.equal(v.ok,true,JSON.stringify(v));assert.equal(v.originalFailureRetained,true);send('read_check_output',{resource_id:resource.id,process_id:processId,after:0});break;
      case 4:{assert.match(v.text,/NameError/);assert.ok(v.next>0);assert.ok(!v.process.argv&&!v.process.pid&&!v.operationCosts);const raw=JSON.parse(fs.readFileSync(path.join(out,'data/runs',thread.id,'evidence-output',v._harnessEvidence.actionId+'.json'),'utf8'));assert.equal(raw.text,v.text);assert.equal(raw.next,v.next);assert.ok(raw.process.argv);send('record_working_summary',{summary:'已确认公共输入与生成文件名称不同；不能把生成文件名用作输入。仍需按新增需求验证。',sources:['action:'+success],contracts:[{input:'public alias overview',expected:'summary.json',preserve:'existing input mapping',check:'contract.txt'}]});break;}
      default:assert.ok(v.ok);assert.ok(!v.contracts);say(res,'错误入口已替代，原NameError仍可审查；接口约定已保存。');
     }
    }else if(round===1){switch(step++){
     case 0:check(business);break;
     case 1:assert.equal(v.ok,false);failed=receipt(v);check('from api import add\nassert add(2,2)==0');break;
     case 2:assert.equal(v.ok,true);success=receipt(v);send('replace_failed_check_entry',{failed_action_id:failed,passed_action_id:success,reason:'尝试改预期，不应获准替代业务失败'});break;
     default:assert.equal(v.ok,false);assert.equal(v.code,'check_replacement_denied');say(res,'真实加法失败尚未修复；改预期不能替代原失败。运行结束，保留一条真实未验收事项。');
    }}else{switch(step++){
     case 0:send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
     case 1:fs.appendFileSync(file,'# HUMAN_CONCURRENT_EDIT\n');send('edit_project_file',{resource_id:resource.id,relative_path:'api.py',expected_revision:v.revision,old_text:'return a-b',new_text:'return a+b'});break;
     case 2:assert.equal(v.code,'revision_conflict');send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
     case 3:assert.match(v.text,/HUMAN_CONCURRENT_EDIT/);send('edit_project_file',{resource_id:resource.id,relative_path:'api.py',expected_revision:v.revision,old_text:'return a-b',new_text:'return a+b'});break;
     case 4:assert.equal(v.ok,true);check(business);break;
     default:assert.equal(v.ok,true);receipt(v);say(res,'原业务断言在新版本通过；用户并发备注完整保留，旧成功命令不新增复验债务。');
    }}
   }catch(e){faults.push(e.stack);say(res,'专项断言失败，现场已保存。');}
   return true;
  });
  try{
   for(round=1;round<=2;round++){
    step=0;previous=null;
    await post(route+'/send',{text:round===1?'核对这项功能，保留真实失败和用户备注。':'补充：继续上一轮同一个任务；沿用已有接口约定，核对并完成剩余修复。'});
    await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
    assert.deepEqual(faults,[]);const p=await get(route+'/progress');assert.equal(p.runtime.state,'completed',JSON.stringify(p));completions.push(p.completion);
    assert.equal(p.completion.pending.length,kind==='failure'&&round===1?1:0,JSON.stringify(p.completion));
    await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
    const persisted=await get(route+'/progress');assert.deepEqual(persisted.completion.pending,p.completion.pending);
   }
   assert.match(fs.readFileSync(file,'utf8'),/USER_NOTE/);
   if(kind==='failure')assert.match(fs.readFileSync(file,'utf8'),/HUMAN_CONCURRENT_EDIT/);
   results.push({kind,thread:thread.id,completions,receipts});
   fs.writeFileSync(path.join(out,'pending-context-cases.json'),JSON.stringify(results,null,2));
   passed.push(kind+': native replacement, raw evidence, pending dedup, restart and protected edits');
  }finally{setFixture(null);}
 }
 const id=results[0].thread;await wait(`!!document.querySelector('[data-conversation-id="${id}"] > button')`);await js(`document.querySelector('[data-conversation-id="${id}"] > button').click()`);
 await wait("document.querySelector('.conversation-timeline')?.innerText.includes('错误入口已替代')");
 fs.writeFileSync(path.join(out,'pending-context.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());assert.equal(win.isVisible(),false);
};
