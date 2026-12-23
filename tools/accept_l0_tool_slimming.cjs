// Fixed local responses; real Electron IPC, code/evidence services and AppContainer checks.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const crypto=require('node:crypto');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture})=>{
 const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async route=>(await js(`window.workbench.request({path:${JSON.stringify(route)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const cases=[];
 for(let kind=1;kind<=3;kind++){
  const root=path.join(out,'slimming-'+kind);fs.mkdirSync(root);
  const calc=path.join(root,'calc.py'),initial='# USER_NOTE\ndef fee():\n    return '+(kind===1?'8':'12')+'\n';
  fs.writeFileSync(calc,initial);fs.writeFileSync(path.join(root,'check.py'),'from calc import fee\nassert fee() == 12\nprint("SLIMMING_CHECK_OK")\n');
  fs.writeFileSync(path.join(root,'.gitignore'),'__pycache__/\n.harness-check/\n');
  const long=Array.from({length:180},(_,i)=>`line_${String(i).padStart(3,'0')} = '${'x'.repeat(50)}'\r\n`).join('');
  const oversized=Array.from({length:200},()=>`# ${'y'.repeat(220)}\n`).join('');
  fs.writeFileSync(path.join(root,'large.py'),long);fs.writeFileSync(path.join(root,'oversized.py'),oversized);
  for(const args of [['init','-b','agent/slimming'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
  const project=await post('/api/v2/projects',{name:'L0 工具瘦身专项 '+kind});
  const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
  const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title:['','01 · 版本参数与用户改动保护','02 · 必验项与证据登记','03 · 读码分页与参数提示'][kind]});
  const route='/api/v2/conversations/threads/'+thread.id;
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const cfg=await get(route+'/execution');await post(route+'/execution',{expectedRevision:cfg.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:307200});
  let requirement;
  if(kind===2){const r=await post(route+'/delivery',{id:crypto.randomUUID(),operation:'requirement',expectedRevision:0,text:'保留用户备注，fee()返回12且原检查通过',required:true,target:{kind:'code',id:resource.id}});requirement=r.record.id;}
  const faults=[],observed=[],prefixes=new Set();let step=0,fileRevision,projectRevision,target,ledgerRevision,action,joined='',paging=false,toolSurface;
  const resource_id=resource.id,inspect={resource_id,relative_path:'calc.py'};
  setFixture((body,res,tool)=>{
   const last=[...body.messages].reverse().find(m=>m.role==='tool'),v=last?JSON.parse(last.content):{};
   const send=(name,args)=>tool(res,name,args,`slimming-${kind}-${step}-${Date.now()}`);
   const check=extra=>send('run_project_check',{resource_id,argv:['python','check.py'],timeout:25,...extra});
   try{
    const names=body.tools.map(t=>t.function.name),system=body.messages.filter(m=>m.role==='system').map(m=>m.content).join('\n');
    prefixes.add(JSON.stringify(body.tools));
    toolSurface=toolSurface||{count:names.length,definitionBytes:Buffer.byteLength(JSON.stringify(body.tools),'utf8'),names};
    assert.ok(!names.includes('install_catalog_plugin'));assert.ok(!names.includes('request_scout'));
    for(const name of ['edit_project_file','run_project_check','record_delivery_evidence','create_subtask','read_context_history'])assert.ok(names.includes(name),name);
    if(kind===2)assert.match(system,/已有明确必验项/);else assert.match(system,/不必创建要求或手工登记覆盖/);
    if(last)observed.push({step:step-1,ok:v.ok,code:v.code,actionId:v._harnessEvidence?.actionId,verification:v.verification,costs:v.operationCosts});
    if(kind===1){switch(step++){
     case 0:send('inspect_code',inspect);break;
     case 1:fileRevision=v.revision;fs.appendFileSync(calc,'# HUMAN_CONCURRENT\n');send('edit_project_file',{...inspect,expected_revision:fileRevision,old_text:'return 8',new_text:'return 12'});break;
     case 2:assert.equal(v.code,'revision_conflict');assert.match(fs.readFileSync(calc,'utf8'),/return 8/);send('inspect_code',inspect);break;
     case 3:assert.match(v.text,/HUMAN_CONCURRENT/);send('edit_project_file',{...inspect,expected_revision:v.revision,old_text:'return 8',new_text:'return 12'});break;
     case 4:assert.equal(v.ok,true);assert.equal(v.projectRevision,null);check({expected_revision:v.revision});break;
     case 5:assert.equal(v.code,'revision_conflict');assert.ok(v.expectedProjectRevision);check();break;
     case 6:assert.equal(v.verification?.status,'passed',JSON.stringify(v));projectRevision=v.verification.revision;fs.appendFileSync(calc,'# HUMAN_AFTER_CHECK\n');check({expected_revision:projectRevision});break;
     case 7:assert.equal(v.code,'revision_conflict');assert.equal(v.expectedProjectRevision,projectRevision);assert.doesNotMatch(v.error,/不能用单文件/);check();break;
     default:assert.equal(v.verification?.status,'passed',JSON.stringify(v));say(res,'已修正运费并实际检查通过；两次用户新增内容均保留。文件与项目旧版本均被准确拒绝，普通检查无需搬运版本参数。');
    }}else if(kind===2){switch(step++){
     case 0:send('inspect_delivery',{kind:'code',target_id:resource_id});break;
     case 1:assert.equal(v.requiredPending[0].id,requirement);target=v.target;ledgerRevision=v.revision;send('record_delivery_evidence',{payload:{operation:'coverage',expectedRevision:ledgerRevision,kind:'automatic',target,actionId:'a'.repeat(32),note:'缺少要求编号'}});break;
     case 2:assert.equal(v.code,'requirement_required');send('record_delivery_evidence',{payload:{operation:'finding',expectedRevision:ledgerRevision,text:'缺少目标版本的固定案例',target:{kind:'code',id:resource_id}}});break;
     case 3:assert.equal(v.code,'target_revision_required');check();break;
     case 4:assert.equal(v.verification?.status,'passed',JSON.stringify(v));action=v._harnessEvidence.actionId;send('inspect_delivery',{kind:'code',target_id:resource_id});break;
     case 5:target=v.target;ledgerRevision=v.revision;send('record_delivery_evidence',{payload:{operation:'coverage',expectedRevision:ledgerRevision,requirementId:requirement,kind:'automatic',target,actionId:action,note:'实际运行check.py，只覆盖运费及备注保留'}});break;
     case 6:assert.equal(v.ok,true,JSON.stringify(v));ledgerRevision=v.revision;send('inspect_delivery',{kind:'code',target_id:resource_id});break;
     case 7:assert.deepEqual(v.requiredPending,[]);fs.appendFileSync(calc,'# USER_AFTER_PROOF\n');send('inspect_delivery',{kind:'code',target_id:resource_id});break;
     case 8:assert.equal(v.requiredRebind[0].id,requirement);send('record_delivery_evidence',{payload:{operation:'coverage',expectedRevision:ledgerRevision,requirementId:requirement,kind:'automatic',target,actionId:action,note:'旧版本不得冒充当前版本'}});break;
     case 9:assert.equal(v.code,'target_changed');check();break;
     case 10:assert.equal(v.verification?.status,'passed',JSON.stringify(v));action=v._harnessEvidence.actionId;send('inspect_delivery',{kind:'code',target_id:resource_id});break;
     case 11:send('record_delivery_evidence',{payload:{operation:'coverage',expectedRevision:v.revision,requirementId:requirement,kind:'automatic',target:v.target,actionId:action,note:'用户新增后在新版本重跑原检查，沿用原必验项'}});break;
     case 12:assert.equal(v.ok,true,JSON.stringify(v));send('inspect_delivery',{kind:'code',target_id:resource_id});break;
     default:assert.deepEqual(v.requiredRebind,[]);assert.deepEqual(v.requiredPending,[]);assert.equal(v.requirements[0].id,requirement);assert.ok(v.requirements[0].coverage.some(c=>c.status==='passed'));say(res,'原必验项保留。缺字段得到准确提示；旧版本证据被拒绝，用户修改后已在新版本重跑并绑定原要求。旧证据仍可审查。');
    }}else{
     if(paging){joined+=v.text;if(v.nextOffset!==null){send('inspect_code',{resource_id,relative_path:'oversized.py',offset:v.nextOffset});return true;}assert.equal(joined,oversized);paging=false;say(res,'180行代码一次读取完整。超长内容明确标记截断并无损续读；搜索错误准确指出limit与路径字段。此只读案例未运行检查，不声称验收通过。');return true;}
     switch(step++){
      case 0:send('inspect_code',{resource_id,relative_path:'large.py',line:1,line_count:180});break;
      case 1:assert.equal(v.text,long);assert.equal(v.endLine,180);assert.equal(v.truncated,false);assert.equal(v.nextOffset,null);fileRevision=v.revision;send('read_project_resource',{resource_id,path:'large.py'});break;
      case 2:assert.equal(v.revision,fileRevision);assert.equal(v.text,long.slice(0,4000));assert.equal(v.startLine,1);send('search_project_code',{resource_id,query:'line_179',limit:40});break;
      case 3:assert.equal(v.code,'invalid_arguments');assert.match(v.error,/limit=40/);send('search_project_code',{resource_id,query:'line_179',resource_path:'large.py'});break;
      case 4:assert.match(v.error,/resource_path/);assert.match(v.error,/relative_path/);send('search_project_code',{resource_id,query:'line_179',relative_path:'large.py'});break;
      case 5:assert.equal(v.matches[0].line,180);send('inspect_code',{resource_id,relative_path:'oversized.py',line:1,line_count:200});break;
      default:assert.equal(v.truncated,true);assert.equal(v.text.length,16000);joined=v.text;paging=true;send('inspect_code',{resource_id,relative_path:'oversized.py',offset:v.nextOffset});
     }
    }
   }catch(e){faults.push(e.stack);say(res,'专项失败，保留实际回执。');}
   return true;
  });
  try{
   await post(route+'/send',{text:'L0_SLIMMING_'+kind+' '+['','修正运费并运行原检查，保留用户并发新增内容。','核对已有必验项，在用户修改后沿用原要求复验；不要删除旧证据。','只读核对代码行段和超长分页，展示可修正的参数错误，不修改文件。'][kind]});
   await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['running','starting'].includes(r.body.runtime.state))`,150000);
   assert.deepEqual(faults,[]);assert.equal(prefixes.size,1,'run tool surface must be fixed');
   const progress=await get(route+'/progress');assert.equal(progress.runtime.state,'completed',JSON.stringify(progress));
   const directory=path.join(out,'data/runs',thread.id);assert.equal(fs.existsSync(path.join(directory,'role-runs')),false);
   const delivery=await get(route+'/delivery');if(kind===1)assert.equal(delivery.totalRequirements,0);
   if(kind===2){
    const ledger=JSON.parse(fs.readFileSync(path.join(out,'data/runs/workbench/delivery-reviews',thread.id+'.json'),'utf8'));
    assert.equal(ledger.coverage.length,2,'both versions must remain in the retained ledger');
    assert.notEqual(ledger.coverage[0].target.revision,ledger.coverage[1].target.revision);
    for(const proof of ledger.coverage)assert.ok(fs.existsSync(path.join(directory,'evidence-output',proof.actionId+'.json')));
   }
   assert.match(fs.readFileSync(calc,'utf8'),/# USER_NOTE/);
   if(kind===1){assert.match(fs.readFileSync(calc,'utf8'),/# HUMAN_CONCURRENT/);assert.match(fs.readFileSync(calc,'utf8'),/# HUMAN_AFTER_CHECK/);}
   cases.push({kind,thread:thread.id,workspace:root,requirement,toolSurface,observed,completion:progress.completion});
   passed.push(['','Current-version checks, explicit stale versions, concurrent human edits protected, no mandatory ledger','Actual check evidence binds original requirement; stale target rejected; new-version recheck closes','Complete line range and bounded lossless pagination; exact invalid parameter feedback'][kind]);
  }finally{setFixture(null);}
 }
 fs.writeFileSync(path.join(out,'l0-slimming-cases.json'),JSON.stringify(cases,null,2));
 await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
 const id=cases[1].thread;await wait(`!!document.querySelector('[data-conversation-id="${id}"] > button')`);
 await js(`document.querySelector('[data-conversation-id="${id}"] > button').click()`);
 await wait("document.body.innerText.includes('原必验项保留')");
 assert.equal(win.isVisible(),false);
};
