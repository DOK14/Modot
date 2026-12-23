// Controlled local model responses; actual hidden Electron, task processes and sandbox checks.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture})=>{
 const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async route=>(await js(`window.workbench.request({path:${JSON.stringify(route)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const cases=[];
 for(const kind of [1,2]){
  const root=path.join(out,'check-preparation-'+kind);fs.mkdirSync(root);
  const code=kind===1?'# USER_NOTE\ndef add(a,b):\n    return a-b\n':
   '# USER_NOTE\nALIASES = {"overview": "summary"}\ndef page_link(name, strict=False):\n    if strict and name != "summary":\n        raise KeyError(name)\n    return name + ".html"\n';
  fs.writeFileSync(path.join(root,'api.py'),code);
  fs.writeFileSync(path.join(root,'check.py'),kind===1?'from api import add\nassert add(3,1)==4\nprint("FIXED_CHECK_OK")\n':
   'import unittest\nfrom api import page_link\nclass PublicEntry(unittest.TestCase):\n def test_alias(self): self.assertEqual(page_link("overview",strict=True),"summary.html")\n def test_legacy(self): self.assertEqual(page_link("ordinary"),"ordinary.html")\n def test_known(self): self.assertEqual(page_link("summary",strict=True),"summary.html")\n def test_missing(self):\n  with self.assertRaises(KeyError): page_link("missing",strict=True)\nunittest.main()\n');
  for(const args of [['init','-b','agent/preparation'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
  const project=await post('/api/v2/projects',{name:kind===1?'检查性能专项':'接口约定专项'});
  const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
  const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title:kind===1?'01 · Git、跨轮与准备目录':'02 · 公共输入、兼容行为与复验'});
  const route='/api/v2/conversations/threads/'+thread.id;
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const config=await get(route+'/execution');
  await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:307200});
  let round=0,step=0,envId;const faults=[],checks=[],runs=[],bodies=[];
  const inspect={resource_id:resource.id,relative_path:'api.py'};
  setFixture((body,res,tool)=>{
   try{
    bodies.push(body);const names=new Set(body.tools?.map(t=>t.function.name));assert.ok(names.has('review_test_environment'));
    for(const n of ['submit_candidate_review','request_scout'])assert.ok(!names.has(n));
    const last=[...body.messages].reverse().find(m=>m.role==='tool');const v=last?JSON.parse(last.content):{};
    const send=(name,args)=>tool(res,name,args,`preparation-${kind}-${round}-${step}-${Date.now()}`);
    const check=args=>send('run_project_check',{resource_id:resource.id,timeout:30,...args});
    const remember=()=>{assert.equal(v.verification?.status,'passed',JSON.stringify(v));checks.push(v);};
    if(kind===1){
     if(round===1){switch(step++){
      case 0:send('inspect_code',inspect);break;
      case 1:fs.appendFileSync(path.join(root,'api.py'),'# HUMAN_EDIT\n');send('edit_project_file',{...inspect,expected_revision:v.revision,old_text:'return a-b',new_text:'return a+b'});break;
      case 2:assert.equal(v.code,'revision_conflict');send('inspect_code',inspect);break;
      case 3:assert.match(v.text,/HUMAN_EDIT/);send('edit_project_file',{...inspect,expected_revision:v.revision,old_text:'return a-b',new_text:'return a+b'});break;
      case 4:assert.equal(v.ok,true);check({argv:['python','check.py']});break;
      default:remember();say(res,'局部修改完成，用户并发备注保留；原检查在隔离环境通过。');
     }}else if(round===2){
      if(step++===0)check({script:'from api import add\nassert add(2,2)==4\nprint("CROSS_TURN_OK")'});
      else{remember();assert.equal(v.process.timingsMs.workspaceReused,true,JSON.stringify(v.process.timingsMs));assert.equal(v.process.timingsMs.runtimeReused,true);assert.equal(v.process.timingsMs.sourceDirectReused,true);say(res,'同任务续接已直接复用运行时和受保护源码；新命令实际执行，没有重复复制。');}
     }else if(round===3){switch(step++){
      case 0:check({environment_id:'new',script:'import os\nfrom pathlib import Path\nPath(os.environ["MODOT_TEST_ENV"],"ready.txt").write_text("READY")\nprint("ENV_PREPARED")'});break;
      case 1:remember();envId=v.process.environmentId;assert.ok(envId);send('review_test_environment',{resource_id:resource.id});break;
      default:assert.ok(v.environments.some(e=>e.environmentId===envId));say(res,'准备材料已保留到独立目录。是否复用由调用者决定；目录存在不代表测试通过。');
     }}else{
      if(step++===0)check({environment_id:envId,script:'import os\nfrom pathlib import Path\nassert Path(os.environ["MODOT_TEST_ENV"],"ready.txt").read_text()=="READY"\nfrom api import add\nassert add(8,2)==10\nprint("ENV_REUSED")'});
      else{remember();assert.equal(v.process.environmentId,envId);assert.equal(v.process.timingsMs.runtimeReused,true);say(res,'跨轮准备材料复用成功，当前源码上的新断言也实际通过；未回写用户工程。');}
     }
    }else if(round===1){switch(step++){
     case 0:send('inspect_code',inspect);break;
     case 1:assert.match(v.text,/overview.*summary/);send('record_working_summary',{summary:'已确认原公共输入与输出名不同；只修公开别名的严格入口，保留普通输入和严格缺失错误。',sources:['api.py:2','check.py'],contracts:[{input:'overview',expected:'summary.html',preserve:'ordinary -> ordinary.html；strict missing -> KeyError',check:'python check.py'}]});break;
     case 2:assert.ok(body.messages.some(m=>String(m.content).includes('"contracts"')),'concrete contract must reach model input');send('inspect_code',inspect);break;
     case 3:send('edit_project_file',{...inspect,expected_revision:v.revision,old_text:'    if strict and name != "summary":',new_text:'    if name in ALIASES:\n        return ALIASES[name] + ".html"\n    if strict and name != "summary":'});break;
     case 4:assert.equal(v.ok,true);check({argv:['python','check.py']});break;
     default:remember();say(res,'公共输入 overview 已映射到 summary.html；原普通输入和缺失错误行为均通过原测试。');
    }}else{switch(step++){
     case 0:assert.match(JSON.stringify(body.messages),/summary.html/);send('record_working_summary',{summary:'继续核对旧接口与默认行为，不能用输出名替换公共输入。',sources:['api.py:2']});break;
     case 1:assert.equal(v.contracts[0].input,'overview');assert.match(JSON.stringify(body.messages),/strict missing/);check({argv:['python','check.py'],scope_reason:'续接后实际复验公共别名及原兼容分支'});break;
     default:remember();say(res,'续接后的具体约定和原来源仍保留；原4项测试在当前版本再次通过。');
    }}
   }catch(e){faults.push(e.stack);say(res,'专项失败，现场保留。');}
   return true;
  });
  try{
   for(round=1;round<=(kind===1?4:2);round++){
    step=0;await post(route+'/send',{text:round===1?(kind===1?'修好加法并保留用户备注，运行原check.py。':'严格入口也支持公开别名overview并得到summary.html，保留其他原接口行为；测试预期不能改。'):'继续上一任务：'+(kind===1?'核对当前版本并复用准备材料。':'核对已有接口约定，保留原兼容分支后实际复验。')});
    await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,120000);
    assert.deepEqual(faults,[]);const progress=await get(route+'/progress');assert.equal(progress.runtime.state,'completed',JSON.stringify(progress));
    const saved=JSON.parse(fs.readFileSync(path.join(out,'data/runs',thread.id,'session.json'),'utf8'));
    if(runs.length)assert.equal(saved.taskInput.id,runs[0].taskId,'continuation must keep logical task');
    runs.push({round,runId:saved.run_id,taskId:saved.taskInput.id});
   }
   assert.match(fs.readFileSync(path.join(root,'api.py'),'utf8'),/USER_NOTE/);
   if(kind===1)assert.match(fs.readFileSync(path.join(root,'api.py'),'utf8'),/HUMAN_EDIT/);
   assert.ok(!fs.existsSync(path.join(out,'data/runs',thread.id,'role-runs')));
   cases.push({kind,thread:thread.id,workspace:root,runs,checks,requests:bodies.length});
   passed.push('Check preparation '+kind+': actual IPC, sandbox checks and task continuation');
  }finally{setFixture(null);}
 }
 fs.writeFileSync(path.join(out,'check-preparation-cases.json'),JSON.stringify(cases,null,2));
 await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
 const id=cases[1].thread;await wait(`!!document.querySelector('[data-conversation-id="${id}"] > button')`);
 await js(`document.querySelector('[data-conversation-id="${id}"] > button').click()`);
 await wait("document.body.innerText.includes('summary.html')");
 fs.writeFileSync(path.join(out,'check-preparation.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
 assert.equal(win.isVisible(),false);
};
