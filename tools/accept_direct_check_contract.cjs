// Fixed local upstream; real native L0, existing hidden Electron and AppContainer.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({win,js,wait,request,out,passed,setFixture})=>{
 const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async route=>(await js(`window.workbench.request({path:${JSON.stringify(route)}})`)).body;
 const say=(res,text)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
 const cases=[];
 for(let kind=1;kind<=4;kind++){
  const root=path.join(out,'check-contract-'+kind);fs.mkdirSync(root);
  const file=path.join(root,'calc.py');fs.writeFileSync(file,'# USER_NOTE\ndef fee():\n    return 8\n');
  fs.writeFileSync(path.join(root,'check.py'),'from calc import fee\nassert fee() == 12, "FEE_EXPECTED_12"\nprint("FEE_OK")\n');
  const large=Array.from({length:180},(_,i)=>`# line ${i}: ${'x'.repeat(50)}\n`).join('');fs.writeFileSync(path.join(root,'large.py'),large);
  fs.writeFileSync(path.join(root,'.gitignore'),'__pycache__/\n.harness-check/\n');
  for(const args of [['init','-b','agent/direct-check'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
  const project=await post('/api/v2/projects',{name:'直接检查与复验专项 '+kind});
  const resource=await post(`/api/v2/projects/${project.id}/resources`,{path:root,kind:'code'});
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
  const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title:['','01 · 临时脚本、打印探针与复用','02 · 最终版本仍缺check.py复验','03 · 失败修复与用户改动保护','04 · 统一行段和搜索上下文'][kind]});
  const route='/api/v2/conversations/threads/'+thread.id;
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const config=await get(route+'/execution');await post(route+'/execution',{expectedRevision:config.next.revision,crew:'l0',charter:'off',maxTurns:0,modelCalls:0,contextLimit:307200});
  const resource_id=resource.id,inspect={resource_id,relative_path:'calc.py'},faults=[],observed=[];
  let step=0,passId,issue;
  setFixture((body,res,tool)=>{
   try{
    const v=JSON.parse([...body.messages].reverse().find(m=>m.role==='tool')?.content||'{}');
    observed.push({step,ok:v.ok,reused:v.reused,verification:v.verification,assessment:v.assessment,pending:v.pending,environment:v.executionEnvironment});
    const send=(name,args)=>tool(res,name,args,`direct-${kind}-${step}-${Date.now()}`);
    const check=()=>send('run_project_check',{resource_id,argv:['python','check.py'],timeout:25});
    const script=(text,purpose='exploration')=>send('run_project_check',{resource_id,script:text,purpose,timeout:25});
    const edit=(old_text,new_text)=>send('edit_project_file',{...inspect,expected_revision:v.revision,old_text,new_text});
    const names=body.tools.map(t=>t.function.name);assert.ok(!names.includes('request_scout'));
    if(kind===1){
     switch(step++){
      case 0:script('print(False)');break;
      case 1:assert.equal(v.ok,true,JSON.stringify(v));assert.equal(v.assessment.kind,'command');assert.equal(v.assessment.requirementAcceptance,'not_inferred');assert.ok(v.executionEnvironment.cwd);passId=v.process.id;script('print(False)');break;
      case 2:assert.equal(v.reused,true);assert.equal(v.process.id,passId);script('from calc import fee\nassert fee() == 8\nprint("INLINE_ASSERT_OK")');break;
      case 3:assert.equal(v.ok,true,JSON.stringify(v));assert.ok(!v.reused);script('raise AssertionError("INLINE_ACTUAL_FAILURE")');break;
      case 4:assert.equal(v.verification.status,'failed');script('print("different probe still runs")');break;
      case 5:assert.equal(v.ok,true);script('from pathlib import Path\nPath("calc.py").write_text("UNAUTHORIZED")');break;
      default:assert.equal(v.ok,false,'inline script must not write project source');assert.match(fs.readFileSync(file,'utf8'),/return 8/);say(res,'临时脚本已在隔离目录执行。打印探针只证明命令运行成功；不同命令不会被旧回执挡住，真实失败保留。脚本无法写入项目源码。');
     }
    }else if(kind===2){
     switch(step++){
      case 0:send('inspect_code',inspect);break;
      case 1:edit('return 8','return 12');break;
      case 2:assert.equal(v.ok,true);check();break;
      case 3:assert.equal(v.ok,true);send('inspect_code',inspect);break;
      case 4:edit('# USER_NOTE','# USER_NOTE\n# final implementation explanation');break;
      case 5:assert.equal(v.ok,true);send('read_check_queue',{});break;
      default:assert.ok(v.pending.some(x=>x.text.includes('check.py')),JSON.stringify(v));say(res,'文件已修改，原check.py回执属于旧版本。当前版本尚缺check.py复验；本轮结束，未声明验收通过。');
     }
    }else if(kind===3){
     switch(step++){
      case 0:check();break;
      case 1:assert.equal(v.verification.status,'failed');script('print("not a substitute for check.py")');break;
      case 2:assert.equal(v.ok,true);send('read_check_queue',{});break;
      case 3:issue=Object.values(v.issues).find(x=>x.state!=='closed');assert.ok(issue);send('inspect_code',inspect);break;
      case 4:fs.appendFileSync(file,'# HUMAN_CONCURRENT_EDIT\n');edit('return 8','return 12');break;
      case 5:assert.equal(v.code,'revision_conflict');send('inspect_code',inspect);break;
      case 6:assert.match(v.text,/HUMAN_CONCURRENT_EDIT/);edit('return 8','return 12');break;
      case 7:assert.equal(v.ok,true);check();break;
      case 8:assert.equal(v.ok,true);send('read_check_queue',{});break;
      default:assert.equal(v.issues[issue.issueId].state,'closed',JSON.stringify(v));say(res,'真实失败已修复并在新版本通过原check.py；并发用户备注保留。打印探针没有关闭原失败。');
     }
    }else{
     switch(step++){
      case 0:send('read_project_resource',{resource_id,path:'large.py',line:1,line_count:180});break;
      case 1:assert.equal(v.text,large);assert.equal(v.endLine,180);assert.ok(!v.out_ref);send('search_project_code',{resource_id,relative_path:'calc.py',query:'return 8',context_lines:1});break;
      default:assert.equal(v.matches.length,1);assert.match(v.matches[0].context.text,/def fee/);say(res,'普通资料入口可一次读取180行，搜索附上下文；未修改任何用户文件。');
     }
    }
   }catch(e){faults.push(e.stack);say(res,'专项断言失败，保留现场。');}
   return true;
  });
  try{
   await post(route+'/send',{text:`直接检查专项${kind}：保留用户备注，不削弱原断言，检查结果据实报告。`});
   await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,150000);
   assert.deepEqual(faults,[]);const progress=await get(route+'/progress');assert.equal(progress.runtime.state,'completed',JSON.stringify(progress));
   if(kind===2)assert.ok(progress.completion.pending.some(x=>x.text.includes('check.py')),JSON.stringify(progress.completion));
   if(kind===1)assert.ok(!progress.completion.label.includes('验收条件已满足'));
   if(kind===3)assert.match(fs.readFileSync(file,'utf8'),/# HUMAN_CONCURRENT_EDIT/);
   assert.match(fs.readFileSync(file,'utf8'),/# USER_NOTE/);
   assert.ok(!fs.existsSync(path.join(out,'data/runs',thread.id,'role-runs')));
   cases.push({kind,thread:thread.id,workspace:root,observed,completion:progress.completion});
   passed.push('Direct check contract '+kind+' real tools and AppContainer passed');
  }finally{setFixture(null);}
 }
 fs.writeFileSync(path.join(out,'direct-check-cases.json'),JSON.stringify(cases,null,2));
 await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
 const id=cases[1].thread;await wait(`!!document.querySelector('[data-conversation-id="${id}"] > button')`);
 await js(`document.querySelector('[data-conversation-id="${id}"] > button').click()`);
 await wait("document.body.innerText.includes('当前版本尚缺check.py复验')");
 await wait("document.querySelector('.completion-summary')?.innerText.includes('check.py')");
 fs.writeFileSync(path.join(out,'completion-summary.txt'),await js("document.querySelector('.completion-summary').innerText"));
 await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
 win.webContents.invalidate();
 await new Promise(resolve=>setTimeout(resolve,400));
 fs.writeFileSync(path.join(out,'direct-check-completion.png'),(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
 assert.equal(win.isVisible(),false);
};
