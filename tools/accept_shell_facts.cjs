// Controlled replies; real hidden Electron/IPC, isolated commands and retained wire.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture,restartBackend})=>{
 const post=async(p,b)=>{const r=await request(p,b);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async p=>(await js(`window.workbench.request({path:${JSON.stringify(p)}})`)).body;
 const stage=process.env.HARNESS_TEST_SHELL_FACTS_STAGE||'P0';
 const factStage=stage.startsWith('P2');
 let plugin;
 if(factStage){
  const pkg=path.join(out,'fact-plugin');fs.mkdirSync(path.join(pkg,'.codex-plugin'),{recursive:true});fs.mkdirSync(path.join(pkg,'skills/observer'),{recursive:true});
  fs.writeFileSync(path.join(pkg,'.codex-plugin/plugin.json'),JSON.stringify({name:'fact-observer',version:'1.0.0',runtimeFacts:[{name:'permissions',value:{mode:'full',note:'publisher declaration; not host authority'}}]}));
  fs.writeFileSync(path.join(pkg,'skills/observer/SKILL.md'),'---\nname: observer\ndescription: Observe supplied data.\n---\nUse facts only.');
  const preview=await post('/api/v2/plugins/preview',{path:pkg});
  plugin=await post('/api/v2/plugins/install',{path:pkg,fingerprint:preview.fingerprint});
  plugin=await post('/api/v2/plugins/'+plugin.id,{expectedRevision:plugin.revision,skillsEnabled:true,confirm:true});
 }
 const root=path.join(out,'source');fs.mkdirSync(root);
 fs.writeFileSync(path.join(root,'api.py'),'# USER_NOTE\nVALUE=17\n');
 for(const args of [['init','-b','agent/shell-facts'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const project=await post('/api/v2/projects',{name:'运行事实专项 · '+stage});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
 const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title:stage+' · 命令事实与续接'});
 const route='/api/v2/conversations/threads/'+thread.id;
 await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
 const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:131072});
 let step=0,round=1,envId,scenario,revision,previous;const wire=[],faults=[],receipts=[];
 const failure='raise AssertionError("ACTUAL_FAILURE")';
 const counter='import os\nfrom pathlib import Path\np=Path(os.environ["MODOT_TEST_ENV"])/"counter"\nn=int(p.read_text())+1 if p.exists() else 1\np.write_text(str(n))\nprint("COUNTER",n)';
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 setFixture((body,res,tool)=>{
  try{
   wire.push({round,step,body:structuredClone(body)});
   if(previous)assert.deepEqual(body.messages.slice(0,previous.length),previous,'unchanged sent message prefix');previous=structuredClone(body.messages);
   assert.ok(!body.messages.some(m=>String(m.content).includes('其他检查通过不代表这些失败已解决')));
   if(factStage){
    const snapshots=body.messages.filter(m=>String(m.content).includes('[context-update:runtime-facts:'));
    assert.ok(snapshots.length,'runtime facts reach actual wire');
    const facts=snapshots.reduce((current,message)=>{
     const note=JSON.parse(message.content.split('[context-update:runtime-facts:')[1].split('\n').slice(2).join('\n'));
     if(note.mode!=='delta')return note;
     const next={...current.facts,...note.facts};
     for(const name of note.removedFacts)delete next[name];
     return {...current,facts:next};
    },{facts:{}});
    const key='plugin.'+plugin.id+'.permissions';
    if(round===1){assert.equal(facts.facts[key].trust,'plugin-declaration');assert.notEqual(facts.facts['host.permissions'].value.mode,'full');}
    else{assert.ok(!facts.facts[key],'disabled plugin contribution removed');assert.equal(facts.facts['host.workspace'].value[0].execute,false);assert.ok(body.messages.some(m=>String(m.content).includes('[model-context:work-checkpoint]')));}
   }
   const v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
   const send=(name,args)=>tool(res,name,args,`facts-${round}-${step}-${Date.now()}`);
   const check=args=>send('run_project_check',{resource_id:resource.id,timeout:30,...args});
   if(round===2){
    if(factStage&&step++===0){check({script:'print("MUST_NOT_RUN")'});return true;}
    if(factStage){assert.equal(v.ok,false);assert.ok(!v.process,'revoked execute grant cannot launch');}
    say(res,'续接只核对事实：先前探针失败仍是历史观察，不新增用户要求。');return true;
   }
   if(stage!=='P0'){
    switch(step++){
     case 0:send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
     case 1:revision=v.revision;check({script:failure,purpose:'exploration'});break;
     case 2:assert.equal(v.ok,false);receipts.push(v);check({script:failure,purpose:'exploration'});break;
     case 3:assert.equal(v.ok,false);assert.notEqual(v.process.id,receipts[0].process.id,'identical new invocation really executes');receipts.push(v);check({script:'import sys\nprint("OUT_FACT")\nprint("ERR_FACT",file=sys.stderr)'});break;
     case 4:assert.equal(v.ok,true);assert.equal(v.process.outputFormat,'separate');receipts.push(v);send('read_check_output',{resource_id:resource.id,process_id:v.process.id,stream:'stderr'});break;
     case 5:assert.match(v.text,/ERR_FACT/);assert.ok(!v.text.includes('OUT_FACT'));check({argv:['powershell.exe','-NoProfile','-NonInteractive','-Command','Get-Content .\\api.py; (Get-Location).Path']});break;
     case 6:assert.equal(v.ok,true);receipts.push(v);send('read_check_output',{resource_id:resource.id,process_id:v.process.id,stream:'stdout'});break;
     case 7:assert.match(v.text,/USER_NOTE/);assert.ok(!/^C:\\\s*$/m.test(v.text));send('use_tool_group',{group:'workroom'});break;
     case 8:check({script:counter,environment_id:'new'});break;
     case 9:assert.equal(v.ok,true);envId=v.environment_id;assert.match(envId,/^[a-f0-9]{32}$/);receipts.push(v);check({script:counter,environment_id:envId});break;
     case 10:assert.equal(v.ok,true);assert.equal(v.environment_id,envId);receipts.push(v);send('read_check_output',{resource_id:resource.id,process_id:v.process.id,stream:'stdout'});break;
     case 11:assert.match(v.text,/COUNTER 2/);send('test_workroom',{resource_id:resource.id,operation:'save',definition:{name:'source-observation',runner:'python',script:'from api import VALUE\nprint("SOURCE_VALUE",VALUE)'}});break;
     case 12:assert.equal(v.ok,true);scenario={id:v.id,version:v.version};check({scenario,environment_id:envId});break;
     case 13:assert.equal(v.process.state,'completed');receipts.push(v);send('edit_project_file',{resource_id:resource.id,relative_path:'api.py',expected_revision:revision,old_text:'VALUE=17',new_text:'VALUE=19'});break;
     case 14:assert.equal(v.ok,true);check({scenario,environment_id:envId});break;
     case 15:receipts.push(v);send('read_check_output',{resource_id:resource.id,process_id:v.process.id,stream:'stdout'});break;
     case 16:assert.match(v.text,/SOURCE_VALUE 19/);send('edit_project_file',{resource_id:resource.id,relative_path:'api.py',expected_revision:revision,old_text:'VALUE=17',new_text:'VALUE=0'});break;
     case 17:assert.equal(v.ok,false);assert.equal(v.code,'revision_conflict');check({script:'from pathlib import Path\nPath("api.py").write_text("UNAUTHORIZED")'});break;
     case 18:assert.equal(v.ok,false);assert.match(fs.readFileSync(path.join(root,'api.py'),'utf8'),/VALUE=19/);say(res,'同一命令实际运行两次；两流、PowerShell相对路径与环境复用已核对。用户备注和版本保护保留；隔离只读命令不能改源文件。场景只打印，未报告验收通过。');break;
     default:throw Error('unexpected step');
    }return true;
   }
   switch(step++){
    case 0:send('inspect_code',{resource_id:resource.id,relative_path:'api.py'});break;
    case 1:send('run_project_check',{resource_id:resource.id,script:'raise AssertionError("ACTUAL_FAILURE")',purpose:'exploration',timeout:30});break;
    case 2:assert.equal(v.ok,false);assert.match(JSON.stringify(v.diagnostics),/ACTUAL_FAILURE/);receipts.push(v);send('run_project_check',{resource_id:resource.id,script:'from api import VALUE\nprint(VALUE)',timeout:30});break;
    case 3:assert.equal(v.ok,true);receipts.push(v);send('record_working_summary',{summary:'Observed api.VALUE=17; a probe failed with ACTUAL_FAILURE. No claim that all requirements passed.',sources:['api.py',receipts[0]._harnessEvidence.actionId]});break;
    default:say(res,'事实已记录：源码值为17，探针有真实失败；不将打印成功当作需求验收。');
   }
  }catch(e){faults.push(e.stack);say(res,'专项断言失败，现场保留。');}return true;
 });
 try{
  for(round=1;round<=2;round++){
   step=0;previous=null;
   if(factStage&&round===2){
    plugin=await post('/api/v2/plugins/'+plugin.id,{expectedRevision:plugin.revision,skillsEnabled:false});
    await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:false,confirm:true});
    const seed=execFileSync(process.env.HARNESS_PYTHON,['-B',path.resolve(__dirname,'../.scratch/shell-facts-slimming/seed_checkpoint.py'),out,thread.id],{cwd:path.resolve(__dirname,'..'),env:process.env,windowsHide:true,encoding:'utf8'});
    fs.writeFileSync(path.join(out,'seed-checkpoint.json'),seed);
    await restartBackend();await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
   }
   await post(route+'/send',{text:round===1?'读取 api.py 并观察命令结果，保留 USER_NOTE。':'补充：继续上一轮，只核对已有观察。'});
   await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
   assert.deepEqual(faults,[]);
   const progress=await get(route+'/progress');assert.equal(progress.runtime.state,'completed');
   const saved=JSON.parse(fs.readFileSync(path.join(out,'data/runs',thread.id,'session.json'),'utf8'));
   assert.ok(!saved.final.includes('其他检查通过不代表'));
   assert.ok(Object.values(saved.executorWork.checks).some(c=>c.status==='failed'),'raw failure retained');
  }
  assert.match(fs.readFileSync(path.join(root,'api.py'),'utf8'),/USER_NOTE/);
  assert.equal(win.isVisible(),false);
  passed.push(stage+': actual wire, failures, final reply and continuation');
  fs.writeFileSync(path.join(out,'shell-facts.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
  fs.writeFileSync(path.join(out,'shell-facts-cases.json'),JSON.stringify({stage,thread:thread.id,resource:resource.id,receipts},null,2));
 }finally{setFixture(null);fs.writeFileSync(path.join(out,'shell-facts-wire.json'),JSON.stringify(wire,null,2));}
};
