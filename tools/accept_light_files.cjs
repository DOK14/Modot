// Deterministic provider replies, real file operations / AppContainer / renderer.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
const {createHash}=require('node:crypto');
module.exports=async({win,js,wait,request,out,passed,setFixture})=>{
  const get=async route=>(await js(`window.workbench.request({path:${JSON.stringify(route)}})`)).body;
  const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
  const reply=(res,content)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
  const hash=text=>createHash('sha256').update(text).digest('hex');
  const cases=[];
  for(const kind of ['plain','git']){
    const root=path.join(out,'light-files-'+kind);fs.mkdirSync(root);
    const original='# user comment\r\ndef add(a,b):\r\n    return a-b\r\n';
    fs.writeFileSync(path.join(root,'calc.py'),original);
    fs.writeFileSync(path.join(root,'check.py'),'from calc import add\nassert add(2,3)==5\nassert add(-2,3)==1\nprint("LIGHT_FILES_CHECK_OK")\n');
    if(kind==='git')for(const args of [['init','-b','agent/light-files'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','initial']])
      execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
    const project=await post('/api/v2/projects',{name:'文件瘦身验收 · '+kind});
    const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
    await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
    const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title:kind==='git'?'Git 工程 · 轻量读写与撤销':'普通目录 · 新建、编辑与冲突保护'});
    const route='/api/v2/conversations/threads/'+thread.id;
    await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
    const cfg=await get(route+'/execution');
    await post(route+'/execution',{expectedRevision:cfg.next.revision,crew:'l0',charter:'off',maxTurns:24,modelCalls:64});
    let step=0,revision;const costs=[],failures=[];
    const resource_id=resource.id,local={resource_id,relative_path:'calc.py'};
    setFixture((body,res,tool)=>{
      if(!JSON.stringify(body.messages).includes('LIGHT_FILES_'+kind))return false;
      const last=[...body.messages].reverse().find(m=>m.role==='tool');const result=last?JSON.parse(last.content):{};
      const send=(name,args)=>tool(res,name,args,`light-${kind}-${step}`);
      try{
        if(last)costs.push({call:last.tool_call_id,cost:result.operationCosts});
        switch(step++){
          case 0:send('inspect_code',local);break;
          case 1:
            assert.equal(result.revision,hash(original));assert.equal(result.operationCosts?.gitProcesses,0);
            send('edit_project_file',{...local,expected_revision:result.revision,old_text:'return a-b',new_text:'return a+b'});break;
          case 2:
            assert.equal(result.ok,true,JSON.stringify(result));assert.equal(result.projectRevision,null);
            assert.match(result.fileChangeRevision,/^pending:/);
            send('edit_project_file',{...local,expected_revision:hash(original),old_text:'return a-b',new_text:'return 0'});break;
          case 3:
            assert.equal(result.code,'revision_conflict');assert.equal(result.operationCosts.gitProcesses,0);
            send('write_project_file',{resource_id,relative_path:'new.py',create:true,text:'# new file\n'});break;
          case 4:
            assert.equal(result.ok,true,JSON.stringify(result));assert.equal(result.operationCosts.gitProcesses,0);
            send('inspect_code',local);break;
          case 5:
            assert.equal(result.operationCosts.gitProcesses,0);
            send('edit_project_file',{...local,expected_revision:result.revision,old_text:'# user comment',new_text:'# user comment\n# reviewed'});break;
          case 6:
            assert.equal(result.ok,true,JSON.stringify(result));assert.equal(result.operationCosts.gitProcesses,0);
            if(kind==='plain'){reply(res,'普通目录已经编辑、新建并验证了旧版本冲突保护。');break;}
            send('undo_own_project_write',{resource_id,source_operation_id:result.operationId});break;
          case 7:
            assert.equal(result.ok,true,JSON.stringify(result));assert.equal(result.authorizationMode,'own_write');
            send('run_project_check',{resource_id,argv:['python','check.py'],timeout:25});break;
          case 8:
            assert.equal(result.verification?.status,'passed',JSON.stringify(result));revision=result.verification.revision;
            reply(res,'已完成定点修改，注释与 CRLF 保留，当前版本检查通过。');break;
          default:throw Error('Unexpected executor step '+step);
        }
      }catch(error){failures.push(error.stack);reply(res,'验收失败，保留真实回执');}
      return true;
    });
    await post(route+'/send',{text:'LIGHT_FILES_'+kind+' 将减法修成加法，保留用户注释和 CRLF；新建 new.py。'+(kind==='git'?'完成实际检查。':'只完成文件编辑，不需要执行命令。')});
    await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['running','starting'].includes(r.body.runtime.state))`,150000);
    assert.deepEqual(failures,[]);
    const progress=await get(route+'/progress');
    if(kind==='git')assert.equal(progress.runtime.state,'completed',JSON.stringify(progress));
    else assert.equal(progress.checksMissing,true,'file-only example must not invent a passing check');
    const changes=await get(route+'/changes');assert.ok(changes.changes.length>=3);
    const observed=changes.changes.filter(c=>c.state==='observed');
    for(const change of observed){const detail=await get(route+'/changes/'+change.id);assert.ok(detail.files.every(f=>f.attribution==='verified_file_write'));}
    const expected=kind==='git'?original.replace('return a-b','return a+b'):original.replace('return a-b','return a+b').replace('# user comment','# user comment\r\n# reviewed');
    assert.equal(fs.readFileSync(path.join(root,'calc.py'),'utf8'),expected);
    assert.equal(fs.existsSync(path.join(root,'.git')),kind==='git');
    const blob=path.join(out,'data/runs/workbench/change-objects',hash(original).slice(0,2),hash(original).slice(2));
    assert.equal(fs.readFileSync(blob,'utf8'),original,'initial bytes must remain immutable');
    if(kind==='git'){
      assert.ok(revision,'the check receipt must identify the tested revision');
      const status=execFileSync(process.env.HARNESS_GIT,['status','--porcelain'],{cwd:root,windowsHide:true}).toString();
      assert.match(status,/calc.py/);assert.match(status,/new.py/);
      assert.equal(execFileSync(process.env.HARNESS_GIT,['diff','--cached','--numstat'],{cwd:root,windowsHide:true}).toString(),'');
    }
    // Leave an actual rendered reviewable conversation in the isolated profile.
    win.webContents.reload();await wait("!!document.querySelector('#agent-composer')");
    const selector=`[data-conversation-id="${thread.id}"] > button`;
    await wait(`!!document.querySelector(${JSON.stringify(selector)})`);
    await js(`document.querySelector(${JSON.stringify(selector)}).click()`);
    await wait(`document.querySelector('.agent-messages')?.textContent.includes(${JSON.stringify('LIGHT_FILES_'+kind)})`);
    await js("document.querySelectorAll('.tool-step-batch:not([open]) > summary').forEach(s=>s.click())");
    const editCard="Array.from(document.querySelectorAll('.conversation-item.activity')).find(e=>e.querySelector('.tool-call-title')?.textContent.includes('修改 calc.py'))";
    await wait(`!!(${editCard})?.querySelector('[aria-label="审查这次调用"]')`);
    await js(`(${editCard}).querySelector('[aria-label="审查这次调用"]').click()`);
    await wait("!!document.querySelector('.action-file-source') && !!document.querySelector('[aria-label=\"查看保留差异 calc.py\"]')");
    await wait("document.querySelectorAll('.action-file-lines [marker-end]').length===1");
    await js("document.querySelector('[aria-label=\"查看保留差异 calc.py\"]').click()");
    await wait("!!document.querySelector('.code-review-drawer:not([hidden])') && document.querySelector('.code-review-drawer').textContent.includes('return a+b')");
    assert.equal(await js("!!document.querySelector('.code-review-drawer [role=alert],.evidence-inspector [role=alert]')"),false);
    win.webContents.invalidate();await win.webContents.capturePage();
    await js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
    await win.webContents.capturePage().then(img=>fs.writeFileSync(path.join(out,'light-files-'+kind+'.png'),img.toPNG()));
    cases.push({kind,thread:thread.id,project:project.id,resource:resource_id,costs,revision,changes:observed.map(c=>c.id)});
    passed.push(kind==='git'?'Real Git edit/restore, current-version self-check; archived bytes and index preserved':'Plain directory edits, create, stale revision conflict, zero-Git steady operations and rendered history');
    setFixture(null);
  }
  fs.writeFileSync(path.join(out,'light-files-cases.json'),JSON.stringify(cases,null,2));
};
