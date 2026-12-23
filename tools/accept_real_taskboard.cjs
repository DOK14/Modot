// Opt-in real-model UI walk on a copy of the earlier thousand-line project.
// This drives hidden WebContents, never the user's desktop input devices.
const {app,BrowserWindow,dialog}=require('electron');
const fs=require('node:fs'),path=require('node:path'),cp=require('node:child_process'),assert=require('node:assert/strict');
if(!process.env.HARNESS_TEST_ROOT||!process.env.HARNESS_MODELS||!process.env.HARNESS_TASKBOARD_SOURCE)throw Error('Explicit acceptance root, existing model profile and taskboard source required');
const resume=process.env.HARNESS_TASKBOARD_RESUME;
const auditOnly=process.env.HARNESS_TASKBOARD_AUDIT_ONLY==='1';
const out=resume?path.resolve(resume):path.join(process.env.HARNESS_TEST_ROOT,'taskboard-real-'+Date.now());
if(!out.startsWith(path.resolve(process.env.HARNESS_TEST_ROOT)+path.sep)||!path.basename(out).startsWith('taskboard-real-'))throw Error('Acceptance output must stay under the explicit root');
if(!resume)fs.mkdirSync(out);
const projectRoot=path.join(out,'taskboard');
if(!resume){fs.mkdirSync(projectRoot);for(const name of ['app','tests','README.md','USAGE.md','.gitignore'])fs.cpSync(path.join(process.env.HARNESS_TASKBOARD_SOURCE,name),path.join(projectRoot,name),{recursive:true,filter:p=>!p.includes('__pycache__')});}
if(!auditOnly&&fs.existsSync(path.join(out,'result.json')))fs.copyFileSync(path.join(out,'result.json'),path.join(out,'prior-result-'+Date.now()+'.json'),fs.constants.COPYFILE_EXCL);
for(const key of Object.keys(process.env))if(/^GIT_|^HARNESS_(?:API_KEY|BASE_URL|MODEL$|PLAN_|REVIEW_)/.test(key))delete process.env[key];
const gitConfig=path.join(out,'empty-gitconfig');fs.writeFileSync(gitConfig,'');
Object.assign(process.env,{GIT_CONFIG_GLOBAL:gitConfig,GIT_CONFIG_NOSYSTEM:'1',HARNESS_DATA:path.join(out,'data'),HARNESS_USER_DATA:path.join(out,'profile'),HARNESS_START_HIDDEN:'1',HARNESS_UI:'v2',HARNESS_PORT:process.env.HARNESS_TASKBOARD_PORT||'18898',HARNESS_CREDS:path.join(out,'no-credentials'),HARNESS_HOOKS:path.join(out,'no-hooks.json'),HARNESS_BASELINE_HITS:path.join(out,'baseline-hits.jsonl'),HARNESS_MAXTOK:'8192'});
if(!resume)for(const args of [['init','-b','main'],['config','user.name','Acceptance'],['config','user.email','acceptance@example.invalid'],['add','.'],['commit','-m','Earlier taskboard acceptance baseline']])cp.execFileSync(process.env.HARNESS_GIT,args,{cwd:projectRoot,windowsHide:true,stdio:'pipe'});
const passed=[],limitations=['Existing ~thousand-line project copied as baseline; this is an incremental real-model task, not another thousand new lines.','Hidden Electron DOM/WebContents driving is not subjective human acceptance.'];
let mainWindow,previewWindow,thread,finished=false;
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
function finish(error){if(finished)return;finished=true;const report={kind:auditOnly?'readonly-real-taskboard-history-audit':'real-model-taskboard-ui-walk',out,passed,limitations,error:error?.stack||null};fs.writeFileSync(path.join(out,auditOnly?'ui-audit-result.json':'result.json'),JSON.stringify(report,null,2));console.log(JSON.stringify(report));process.exitCode=error?1:0;app.quit();}
setTimeout(()=>finish(Error('Real taskboard acceptance exceeded 12 minutes')),720000).unref();
app.on('browser-window-created',(_,win)=>{
  console.log(JSON.stringify({state:'window-created',out}));
  win.show=()=>{};win.showInactive=()=>{};
  if(mainWindow){previewWindow=win;return;}mainWindow=win;
  win.webContents.once('did-finish-load',async()=>{
    console.log(JSON.stringify({state:'ui-loaded',out}));
    const js=s=>win.webContents.executeJavaScript(s);
    const wait=async(s,timeout=30000)=>{const end=Date.now()+timeout;while(Date.now()<end){if(await js(s))return;await sleep(150);}throw Error('Timed out: '+s);};
    const request=async(route,body)=>{const r=await js(`window.workbench.request(${JSON.stringify({path:route,...(body?{method:'POST',body,requestId:require('node:crypto').randomUUID()}:{})})})`);if(r.status!==200)throw Error('Rejected '+route+': '+JSON.stringify(r.body));return r.body;};
    const click=async text=>{const expr=`Array.from(document.querySelectorAll('button')).find(b=>b.textContent===${JSON.stringify(text)}&&!b.disabled)`;await wait(`!!(${expr})`);await js(`(${expr}).click()`);};
    const input=text=>js(`(()=>{const e=document.querySelector('#agent-composer');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(e,${JSON.stringify(text)});e.dispatchEvent(new Event('input',{bubbles:true}));})()`);
    const screenshot=async name=>{
      win.webContents.invalidate();await win.webContents.capturePage();
      await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
      await sleep(400);win.webContents.invalidate();
      fs.writeFileSync(path.join(out,name),(await win.webContents.capturePage()).toPNG());
    };
    try{
      await wait("!!document.querySelector('#agent-composer')");assert.equal(win.isVisible(),false);
      let resource;
      if(resume){const registry=JSON.parse(fs.readFileSync(path.join(out,'data/runs/workbench/registry.json'),'utf8'));const item=Object.values(registry.threads).find(t=>t.title==='真实看板：筛选批量完成');assert.ok(item);thread=item.id;resource=Object.values(registry.projects[item.projectId].resources)[0];}
      else{const item=await request('/api/v2/conversations/threads',{title:'真实看板：筛选批量完成'});thread=item.id;
        const project=await request('/api/v2/projects',{name:'千行任务看板走查'});
        resource=await request(`/api/v2/projects/${project.id}/resources`,{path:projectRoot,kind:'code'});
        await request(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
        await request(`/api/v2/conversations/threads/${thread}/scope`,{projectId:project.id,resourceIds:[resource.id]});
        await request(`/api/v2/conversations/threads/${thread}/execution`,{expectedRevision:1,crew:'l0',maxTurns:40,modelCalls:70,charter:'off'});}
      await new Promise(resolve=>{win.webContents.once('did-finish-load',resolve);win.webContents.reload();});
      await wait("!!document.querySelector('#agent-composer')");
      await wait("Array.from(document.querySelectorAll('.agent-sidebar button')).some(b=>b.textContent.startsWith('真实看板：筛选批量完成'))");
      await js("Array.from(document.querySelectorAll('.agent-sidebar button')).find(b=>b.textContent.startsWith('真实看板：筛选批量完成')).click()");
      await wait("document.querySelector('.agent-sidebar [aria-current=page]')?.textContent.startsWith('真实看板：筛选批量完成')");
      const goal=`在当前已有千行中文任务看板上增量实现“完成当前筛选结果”按钮，不重新从零实现。README 中旧的从零要求仅为历史需求，本轮以此消息为准。新增按钮必须使用精确文字“完成当前筛选结果”；点击后只把当前搜索/状态/优先级筛选中尚未完成的任务改为完成，不影响筛选外任务；没有可操作任务时禁用，并在页面明确显示成功或失败。保留原 CRUD、SQLite 持久化、CSV 导出和文本安全。通过已授权代码资料 ${resource.id} 读写和运行，不读取资料目录外文件或密钥，不安装依赖、不访问外网。你代劳先创建 agent/filtered-complete 独立分支，阅读现有代码，实现后端、前端和有意义的筛选隔离/空结果/持久化测试，实际运行 Python unittest。可用 Python 解释器为 ${process.env.HARNESS_PYTHON}。完成后必须用 start_application 启动真实看板（argv 使用绝对 Python、-m app.server、--port {port}、--db data/tasks.sqlite3；ready_path=/api/health，entry_path=/），不要把健康 JSON 当用户页面。说明检查退出码、真实代码改动和未验收事项，不代替用户接受。此处已有约千行项目，无需凑新行数。`;
      if(!auditOnly){await input(resume?`继续当前已完成的任务看板。容器已修复禁用 window.confirm 导致批量操作取消的问题，源码保持原版本。请不要重写代码或重跑已通过的测试，只检查当前资料 ${resource.id} 的版本，并用 start_application 重新启动真实预览，argv 使用 ${process.env.HARNESS_PYTHON} -m app.server --port {port} --db data/tasks.sqlite3；ready_path=/api/health，entry_path=/。说明已就绪及仍待用户验收。`:goal);await click('发送');
      await wait(`window.workbench.request({path:'/api/v2/conversations/threads/${thread}/progress'}).then(r=>r.body.runtime.active||r.body.runtime.state==='completed'||r.body.runtime.state==='failed')`,30000);
      passed.push('Real task sent through current conversation composer using existing model configuration');
      const began=Date.now();let wasActive=false,lastNote=0;
      while(Date.now()-began<540000){
        const progress=await request(`/api/v2/conversations/threads/${thread}/progress`);
        if(progress.runtime.active)wasActive=true;
        if(Date.now()-lastNote>20000){console.log(JSON.stringify({state:'real-agent-running',seconds:Math.floor((Date.now()-began)/1000),runtime:progress.runtime.state}));lastNote=Date.now();}
        if(wasActive&&!progress.runtime.active)break;
        await sleep(1200);
      }
      }
      const progress=await request(`/api/v2/conversations/threads/${thread}/progress`);
      fs.writeFileSync(path.join(out,'progress.json'),JSON.stringify(progress,null,2));
      assert.equal(progress.runtime.active,false,'Agent must reach a durable stop before independent acceptance');
      const operations=await request(`/api/v2/conversations/threads/${thread}/code-operations`);
      fs.writeFileSync(path.join(out,'operations.json'),JSON.stringify(operations,null,2));
      assert.ok(operations.operations.some(r=>r.operation==='check'&&r.result?.process?.exitCode===0),'At least one real check must pass');
      passed.push('Real Agent source operations and successful check receipts retained');
      if(!auditOnly){const independent=cp.spawnSync(process.env.HARNESS_PYTHON,['-W','error::ResourceWarning','-m','unittest','discover','-s','tests','-t','.','-v'],{cwd:projectRoot,windowsHide:true,encoding:'utf8',timeout:60000});
      fs.writeFileSync(path.join(out,'independent-tests.txt'),independent.stdout+independent.stderr);assert.equal(independent.status,0,'Independent project tests');
      passed.push('Independent Python project test invocation passed');
      }
      assert.equal(await js("!!document.querySelector('[aria-label=完整代码审查]')"),false);
      await wait("document.querySelectorAll('.inline-code-changes').length>0");
      await js("document.querySelector('.inline-code-file')?.scrollIntoView({block:'center'})");await sleep(600);
      await screenshot('real-inline-code.png');
      await click('查看代码改动');await wait("!!document.querySelector('[aria-label=完整代码审查]')");
      await js("(()=>{const s=document.querySelector('[aria-label=代码审查范围]');s.value='task';s.dispatchEvent(new Event('change',{bubbles:true}));})()");
      await wait("!document.querySelector('.code-review-drawer [role=status]')&&!!document.querySelector('[aria-label=完整代码审查] .source-code-table')");await sleep(600);
      await screenshot('real-code-review.png');
      await click('收起');passed.push('Real source changes visible inline and in explicitly opened code review; default closed');
      if(auditOnly){finish();return;}
      const applications=await request(`/api/v2/conversations/threads/${thread}/previews`);
      const preview=applications.previews.find(r=>r.state==='ready');assert.ok(preview,'Agent must start a real ready preview');
      assert.equal(new URL(preview.url).pathname,'/');assert.equal(new URL(preview.readyUrl).pathname,'/api/health');
      let acceptConfirmation=false,confirmationCount=0;
      dialog.showMessageBox=async(_parent,options)=>{assert.ok(options.message.includes('未完成的'),'Only expected page confirmation is simulated');confirmationCount++;return {response:acceptConfirmation?0:1,checkboxChecked:false};};
      await js(`window.workbench.openPreview({conversationId:${JSON.stringify(thread)},previewId:${JSON.stringify(preview.id)}})`);
      const deadline=Date.now()+20000;while((!previewWindow||previewWindow.webContents.isLoading())&&Date.now()<deadline)await sleep(100);
      assert.ok(previewWindow);const page=s=>previewWindow.webContents.executeJavaScript(s,true);
      assert.equal(await page('typeof window.workbench'),'undefined');
      assert.ok(await page("!!document.querySelector('#board')"),'Preview must show the board, not health JSON');
      const seed=await page(`(async()=>{const results=[];for(const title of ['WALK-selected-one','WALK-selected-two','outside-filter']){const r=await fetch('/api/tasks',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title,status:'todo',priority:'medium',description:'native UI acceptance',tags:[],due_date:''})});results.push({status:r.status,body:await r.json()});}location.reload();return results;})()`);
      assert.ok(seed.every(r=>r.status===201));
      await sleep(700);
      await page("(()=>{const e=document.querySelector('#search');e.value='WALK-selected';e.dispatchEvent(new Event('input',{bubbles:true}));})()");
      await sleep(700);
      const button="Array.from(document.querySelectorAll('button')).find(b=>b.textContent==='完成当前筛选结果')";
      assert.ok(await page(`!!(${button})&&!(${button}).disabled`),'New bulk action must be usable for selected results');
      await page(`(${button}).click()`);await sleep(400);
      assert.equal(confirmationCount,1,'Page confirmation must not be silently disabled');
      const cancelled=await page("fetch('/api/tasks').then(r=>r.json())");
      assert.ok(cancelled.tasks.filter(t=>t.title.startsWith('WALK-selected')).some(t=>t.status==='todo'),'Cancelling must preserve pending tasks');
      acceptConfirmation=true;await page(`(${button}).click()`);await sleep(800);
      const tasks=await page("fetch('/api/tasks').then(r=>r.json())");
      fs.writeFileSync(path.join(out,'page-task-results.json'),JSON.stringify(tasks,null,2));
      assert.ok(tasks.tasks.filter(t=>t.title.startsWith('WALK-selected')).every(t=>t.status==='done'));
      assert.equal(tasks.tasks.find(t=>t.title==='outside-filter').status,'todo');
      assert.equal(confirmationCount,2);
      passed.push('Actual page bulk action completes matching tasks and preserves task outside active search');
      const target=path.join(out,'walk-tasks.csv');dialog.showSaveDialog=async()=>({canceled:false,filePath:target});
      await page("document.querySelector('#btn-export').click()");
      const saveDeadline=Date.now()+15000;let receipt;
      while(Date.now()<saveDeadline){const rows=await request(`/api/v2/conversations/threads/${thread}/previews/${preview.id}/downloads`);receipt=rows.downloads.find(r=>r.state==='saved');if(receipt)break;await sleep(150);}
      assert.ok(receipt,'CSV must have actual saved receipt');const csv=fs.readFileSync(target,'utf8');assert.ok(csv.includes('WALK-selected'));assert.ok(!csv.includes('outside-filter'));
      passed.push('Filtered CSV saved through isolated download controller; exact file inspected');
      fs.writeFileSync(path.join(out,'real-taskboard-page.png'),(await previewWindow.webContents.capturePage()).toPNG());
      await request(`/api/v2/conversations/threads/${thread}/previews/${preview.id}/stop`,{});
      const branch=cp.execFileSync(process.env.HARNESS_GIT,['branch','--show-current'],{cwd:projectRoot,windowsHide:true,encoding:'utf8'}).trim();assert.equal(branch,'agent/filtered-complete');
      const changes=cp.execFileSync(process.env.HARNESS_GIT,['diff','--stat','main'],{cwd:projectRoot,windowsHide:true,encoding:'utf8'});fs.writeFileSync(path.join(out,'source-changes.txt'),changes);
      finish();
    }catch(error){if(thread){await request(`/api/v2/conversations/threads/${thread}/stop`,{}).catch(()=>{});const rows=await request(`/api/v2/conversations/threads/${thread}/previews`).catch(()=>({previews:[]}));for(const p of rows.previews)if(p.canStop)await request(`/api/v2/conversations/threads/${thread}/previews/${p.id}/stop`,{}).catch(()=>{});}finish(error);}
  });
});
require('../desktop/main.js');
