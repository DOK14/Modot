// Actual hidden WebContents, editor, process and disk. No OS input or model call.
const fs=require('node:fs'),path=require('node:path'),cp=require('node:child_process'),assert=require('node:assert/strict');
const {dialog}=require('electron');
module.exports=async function({win,js,wait,input,request,passed,out,first,calls}){
  const baseline=calls(),project=path.join(out,'handoff-project');fs.mkdirSync(project);
  const git=args=>cp.execFileSync(process.env.HARNESS_GIT,['-C',project,...args],{windowsHide:true,encoding:'utf8'});
  git(['init','-b','agent/handoff']);fs.writeFileSync(path.join(project,'example.py'),'VALUE = 1\n');git(['add','--','example.py']);
  git(['-c','user.name=Acceptance','-c','user.email=acceptance@localhost','-c','core.hooksPath='+path.join(out,'no-hooks'),'commit','-m','Owned fixture baseline']);
  fs.writeFileSync(path.join(project,'example.py'),'VALUE = 2\n');
  const surface=async name=>{await js(`document.querySelector('.surface-navigation [aria-label="${name}"]').click()`);await wait(`!!document.querySelector('[data-surface=${name==='对话'?'agent':'workbench'}]:not([hidden])')`);};
  const scopedClick=async(scope,text)=>{const expr=`Array.from(document.querySelectorAll(${JSON.stringify(scope+' button')})).find(b=>b.textContent===${JSON.stringify(text)}&&!b.disabled)`;await wait(`!!(${expr})`);await js(`(${expr}).click()`);};
  const field=async(selector,value)=>js(`(()=>{const e=document.querySelector(${JSON.stringify(selector)});Object.getOwnPropertyDescriptor(${selector.includes('select')?'HTMLSelectElement':'HTMLInputElement'}.prototype,'value').set.call(e,${JSON.stringify(value)});e.dispatchEvent(new Event('${selector.includes('select')?'change':'input'}',{bubbles:true}));})()`);
  const openHandoff=async label=>{await js("document.querySelector('.tool-handoff-menu').open=true");await scopedClick('.tool-handoff-menu',label);await wait("!!document.querySelector('[aria-label=\"交给 Agent\"]')");};
  const apply=async()=>{await scopedClick('[aria-label="交给 Agent"]','加入 Agent 草稿');await wait("!!document.querySelector('[data-surface=agent]:not([hidden])')");};
  const scopeBefore=(await js(`window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/scope'})`)).body;
  await surface('工程工具');
  const chooser=dialog.showOpenDialog;dialog.showOpenDialog=async()=>({canceled:false,filePaths:[project]});
  try{await scopedClick('[data-surface=workbench]','打开项目');await wait("Array.from(document.querySelectorAll('.file-row')).some(b=>b.textContent.includes('example.py'))");}finally{dialog.showOpenDialog=chooser;}
  const workspace=(await js("window.workbench.request({path:'/api/v2/bootstrap'})")).body.workspaces.find(w=>w.path===project);
  assert.ok(workspace);
  await js("Array.from(document.querySelectorAll('.file-row')).find(b=>b.textContent.includes('example.py')).click()");
  await wait("document.querySelector('.cm-content')?.textContent.includes('VALUE = 2')");
  await js("document.querySelector('.cm-content').focus()");await win.webContents.insertText('# UNSAVED_TOOL_HANDOFF\n');
  await wait("document.querySelector('.cm-content').textContent.includes('UNSAVED_TOOL_HANDOFF')");
  const terminal=(await request(`/api/v2/workspaces/${workspace.id}/terminals`,{confirm:true,argv:[process.env.HARNESS_PYTHON,'-u','-c',"import time;print('HANDOFF_LIVE',flush=True);time.sleep(180)"]}));
  assert.equal(terminal.status,200);const tid=terminal.body.id;
  try{
    await wait(`Array.from(document.querySelector('[aria-label="选择运行"]').options).some(o=>o.value===${JSON.stringify(tid)})`);
    await field('select[aria-label="选择运行"]',tid);await wait("document.querySelector('.terminal-host')?.textContent.includes('HANDOFF_LIVE')");
    await openHandoff('当前文件');assert.ok(await js("document.querySelector('[aria-label=\"交给 Agent\"]').textContent.includes('\\\"unsaved\\\": true')"));
    await scopedClick('[aria-label="交给 Agent"]','取消交接');await surface('对话');
    assert.equal(await js("document.querySelector('#agent-composer').value"),'保留当前草稿');
    // A mounted but hidden workbench must never save a file on chat shortcuts.
    await js("window.dispatchEvent(new KeyboardEvent('keydown',{key:'s',ctrlKey:true,bubbles:true,cancelable:true}))");
    await new Promise(r=>setTimeout(r,350));assert.equal(fs.readFileSync(path.join(project,'example.py'),'utf8'),'VALUE = 2\n');
    await surface('工程工具');await openHandoff('当前文件');await apply();
    await wait("document.querySelector('#agent-composer').value.includes('UNSAVED_TOOL_HANDOFF')");
    const draft=await js("document.querySelector('#agent-composer').value");assert.ok(draft.startsWith('保留当前草稿\n\n'));assert.ok(draft.includes('savedRevision'));assert.ok(draft.includes('静态参考'));
    assert.equal((await js(`window.workbench.request({path:'/api/v2/processes/${tid}/output'})`)).body.process.state,'running');
    assert.deepEqual((await js(`window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/scope'})`)).body,scopeBefore);
    passed.push('actual unsaved editor and owned live terminal survive switching; file handoff appends a human static reference without disk writes, directory grants, model calls or hidden-workbench shortcuts');
    // One shared settings instance immediately changes both preserved surfaces.
    await js("document.querySelector('.application-settings-trigger').click()");await wait("!!document.querySelector('[aria-label=\"应用设置\"]')");
    await js("document.querySelector('#tab-models').click()");
    assert.equal(await js("document.querySelectorAll('.settings-dialog').length"),1);await scopedClick('.settings-dialog','外观');
    await field('.settings-dialog input[aria-label=字号]','17');await field('.settings-dialog select[aria-label=主题]','dark');
    await scopedClick('.settings-dialog','返回');await surface('工程工具');
    assert.equal(await js("document.querySelector('.workbench').dataset.theme"),'dark');
    assert.equal(await js("getComputedStyle(document.querySelector('.workbench')).fontSize"),'17px');
    await scopedClick('[data-surface=workbench]','设置');await wait("!!document.querySelector('.settings-dialog')");await scopedClick('.settings-dialog','外观');
    assert.equal(await js("document.querySelector('.settings-dialog input[aria-label=字号]').value"),'17');
    await field('.settings-dialog input[aria-label=字号]','14');await field('.settings-dialog select[aria-label=主题]','light');await scopedClick('.settings-dialog','返回');
    passed.push('single application settings dialog synchronizes theme/font through chat and preserved tools without resetting their drafts or editor');
    await request(`/api/v2/processes/${tid}/stop`,{});
    await wait(`window.workbench.request({path:'/api/v2/processes/${tid}/output'}).then(r=>!['running','starting','stopping'].includes(r.body.process.state))`);
    // Actual failing subprocess, fresh metadata, real output; no success inferred.
    const checked=await request(`/api/v2/workspaces/${workspace.id}/checks`,{argv:[process.env.HARNESS_PYTHON,'-c',"print('HANDOFF_CHECK_FAILED');raise SystemExit(3)"]});assert.equal(checked.status,200);
    const cid=checked.body.id;await wait(`window.workbench.request({path:'/api/v2/processes/${cid}/output'}).then(r=>r.body.process.exitCode===3)`);
    await wait(`Array.from(document.querySelector('[aria-label="选择运行"]').options).some(o=>o.value===${JSON.stringify(cid)})`);await field('select[aria-label="选择运行"]',cid);
    await openHandoff('当前运行结果');await apply();await wait("document.querySelector('#agent-composer').value.includes('HANDOFF_CHECK_FAILED')");
    assert.ok(await js("document.querySelector('#agent-composer').value.includes('\\\"exitCode\\\": 3')"));
    await surface('工程工具');await js("Array.from(document.querySelectorAll('.nav-tabs button')).find(b=>b.textContent.startsWith('变更')).click()");
    await wait("!Array.from(document.querySelectorAll('.tool-handoff-menu button')).find(b=>b.textContent==='当前差异').disabled");
    await openHandoff('当前差异');await field('select[aria-label="交接草稿目标"]','new');await apply();
    await wait("document.querySelector('#agent-composer').value.includes('+VALUE = 2')");
    assert.ok(await js("document.querySelector('#agent-composer').value.includes('\\\"layer\\\": \\\"working\\\"')"));
    const scopeAfter=(await js(`window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/scope'})`)).body;assert.deepEqual(scopeAfter,scopeBefore);
    await js(`document.querySelector('[data-conversation-id="${first.id}"] > button').click()`);await wait("document.querySelector('#agent-composer').value.includes('HANDOFF_CHECK_FAILED')");
    assert.equal(calls(),baseline);assert.equal(fs.readFileSync(path.join(project,'example.py'),'utf8'),'VALUE = 2\n');
    passed.push('actual failing process transfers exit code 3 and retained output; actual working-layer diff goes to independent unsent draft while original draft and permissions remain intact');
    await input('保留当前草稿');
  }finally{await request(`/api/v2/processes/${tid}/stop`,{});}
};
