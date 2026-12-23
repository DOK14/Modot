// Real packaged UI, isolated profile and local SSE. No desktop input or paid model.
const fs=require('node:fs'),path=require('node:path'),http=require('node:http'),assert=require('node:assert/strict');
const {Driver,wait}=require('./electron_cdp.cjs');
const exe=process.env.HARNESS_PACKAGED_EXE,root=process.env.HARNESS_TEST_ROOT;
if(!exe||!root)throw Error('Packaged exe and test root required');
const out=path.join(root,'sidebar-role-package-'+Date.now()),result={passed:[],realModelCalls:0,desktopInputUsed:false};
let d,calls=0;
const fixture=http.createServer((req,res)=>{let raw='';req.on('data',b=>raw+=b);req.on('end',()=>{
  if(req.method!=='POST'||!req.url.endsWith('/chat/completions')){res.writeHead(404);res.end();return;}
  JSON.parse(raw);calls++;res.writeHead(200,{'Content-Type':'text/event-stream'});
  res.write('data: '+JSON.stringify({choices:[{delta:{content:'PACKAGED_HEARTBEAT_REPLY'},finish_reason:null}]})+'\n\n');
  const timer=setTimeout(()=>res.end('data: '+JSON.stringify({choices:[{delta:{},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n'),6000);
  res.on('close',()=>clearTimeout(timer));
});});
async function request(route,body){const r=await d.request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;}
const row=id=>`document.querySelector('[data-conversation-id="${id}"]')`;
async function select(id){await wait(()=>d.evaluate(`!!(${row(id)})`));await d.evaluate(`${row(id)}.querySelector(':scope > button').click()`);}
async function action(id,text){await wait(()=>d.evaluate(`!!(${row(id)})&&${row(id)}.getClientRects().length>0`));await d.evaluate(`${row(id)}.querySelector('summary').click()`);await wait(()=>d.evaluate(`(()=>{const e=Array.from(${row(id)}.querySelectorAll('.conversation-menu button')).find(b=>b.textContent===${JSON.stringify(text)});if(!e||e.disabled)return false;e.click();return true;})()`));}
async function organization(id){return (await request('/api/v2/conversations/threads')).threads.find(t=>t.id===id);}
async function field(selector,value){await d.evaluate(`(()=>{const e=document.querySelector(${JSON.stringify(selector)});Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,${JSON.stringify(value)});e.dispatchEvent(new Event('input',{bubbles:true}));})()`);}
async function listMode(text){await d.evaluate("document.querySelector('.sidebar-list-menu').open=true");await d.click(text);}
(async()=>{try{
 await new Promise(resolve=>fixture.listen(0,'127.0.0.1',resolve));
 d=await new Driver({exe,out,env:{HARNESS_UI:'legacy',HARNESS_BASE_URL:'http://127.0.0.1:'+fixture.address().port+'/v1',HARNESS_API_KEY:'local-fixture',HARNESS_MODEL:'fixture'}}).start();
 assert.equal(await d.evaluate("typeof window.workbench.legacy"),'undefined');
 assert.equal(await d.evaluate("!!document.querySelector('#proj,.application-titlebar .application-brand')"),false);
 assert.equal(await d.evaluate("!!document.querySelector('[aria-label=搜索对话]')"),false);
 assert.equal(await d.evaluate("Array.from(document.querySelectorAll('.application-titlebar button')).some(b=>b.textContent==='权限')"),false);
 await d.click('创建会话');await wait(()=>d.evaluate("!!document.querySelector('.composer-toolbar #cgatesel')"));
 assert.equal(await d.evaluate("document.querySelector('.composer-toolbar #cgatesel').tagName"),'BUTTON');
 assert.ok(await d.evaluate("document.querySelector('#cgatesel').getBoundingClientRect().top>=document.querySelector('#agent-composer').getBoundingClientRect().bottom-1"));
 await d.click('权限');await d.click('权限与批准记录');await wait(()=>d.evaluate("document.querySelector('#settings-permissions')?.hidden===false"));await d.click('关闭');
 assert.deepEqual(await d.evaluate("Array.from(document.querySelectorAll('.conversation-group h2')).map(e=>e.textContent)"),['置顶','项目','最近']);
 assert.equal(await d.evaluate("document.querySelectorAll('.role-heartbeat[data-state=idle]').length"),3);
 const initialTargets=await(await fetch('http://127.0.0.1:'+d.cdpPort+'/json')).json();
 assert.equal(initialTargets.filter(t=>t.type==='page').length,1);
 result.passed.push('legacy startup override no longer selects old chat; no legacy API or project dropdown, one main page, three persistent empty sections and three idle roles');
 const p=await request('/api/v2/projects',{name:'发行侧栏项目'});
 const a=await request('/api/v2/conversations/threads',{title:'固定A',projectId:p.id}),b=await request('/api/v2/conversations/threads',{title:'固定B',projectId:p.id});
 await request('/api/v2/conversations/threads',{title:'普通聊天'});
 await select(a.id);await d.type('KEEP_PINNED_DRAFT');await action(a.id,'置顶');
 await wait(async()=>!!(await organization(a.id)).pinned);
 await wait(()=>d.evaluate(`${row(a.id)}.closest('.conversation-group').querySelector('h2').textContent==='置顶'`));
 await action(a.id,'重命名');await field(`[data-conversation-id="${a.id}"] .conversation-rename input`,'已改名A');
 await d.evaluate(`${row(a.id)}.querySelector('.conversation-rename button').click()`);
 await wait(async()=>(await organization(a.id)).title==='已改名A');assert.equal((await organization(b.id)).title,'固定B');
 await wait(()=>d.evaluate(`!${row(a.id)}.querySelector('.conversation-rename')`));
 await d.click('搜索会话');await field('[aria-label=搜索对话]','固定B');
 await wait(()=>d.evaluate(`!(${row(a.id)})&&!!(${row(b.id)})`));await d.click('关闭搜索');
 await wait(()=>d.evaluate("!document.querySelector('[aria-label=搜索对话]')"));
 assert.equal(await d.evaluate("document.activeElement.getAttribute('aria-label')"),'搜索会话');
 await action(a.id,'归档');await wait(async()=>!!(await organization(a.id)).archived);await listMode('显示归档');
 await action(a.id,'恢复对话');await wait(async()=>!(await organization(a.id)).archived);await listMode('返回对话');
 await select(b.id);await select(a.id);await wait(()=>d.evaluate("document.querySelector('#agent-composer').value==='KEEP_PINNED_DRAFT'"));
 assert.equal(await d.evaluate(`getComputedStyle(${row(a.id)}.querySelector(':scope > button')).borderTopWidth`),'0px');
 result.themeStyles=await d.evaluate(`(()=>{const root=document.querySelector('.legacy-conversation'),oldClass=root.className,oldTheme=root.dataset.theme;const rows=['light','dark','contrast'].map(theme=>{root.className=oldClass.replace(/theme-(light|dark|contrast)/g,'theme-'+theme);root.dataset.theme=theme;const s=getComputedStyle(${row(a.id)}.querySelector(':scope > button'));return {theme,color:s.color,background:s.backgroundColor,border:s.borderTopWidth}});root.className=oldClass;root.dataset.theme=oldTheme;return rows})()`);
 assert.ok(result.themeStyles.every(s=>s.color!==s.background&&s.border==='0px'));
 result.passed.push('actual pin reorders target row; rename leaves peer unchanged; icon search, focus return, archive/restore, project grouping and draft retention work without visible row borders');
 await d.evaluate(`document.querySelector('[data-project-group='+CSS.escape(${JSON.stringify(p.id)})+'] .sidebar-project-menu').open=true`);
 await d.click('在项目 '+p.name+' 新建聊天');await d.type('PACKAGED_PROJECT_CHAT');
 await wait(()=>d.evaluate(`document.querySelector('.new-conversation-setup select')?.value===${JSON.stringify(p.id)}`));
 await wait(()=>d.evaluate(`JSON.parse(localStorage.getItem('workbench-v2-conversation-drafts')||'{}')[${JSON.stringify('project-draft:'+p.id)}]==='PACKAGED_PROJECT_CHAT'`));
 await d.page.call('Page.reload');
 await wait(()=>d.evaluate("document.querySelector('#agent-composer')?.value==='PACKAGED_PROJECT_CHAT'"));
 await d.click('创建会话');
 await wait(()=>d.evaluate(`document.querySelector('.conversation-project-label')?.textContent===${JSON.stringify(p.name)}`));
 await d.click('发送');
 await wait(()=>d.evaluate("document.querySelector('.role-heartbeat[data-role=executor]')?.dataset.state==='running'"));
 const projectChat=(await request('/api/v2/conversations/threads')).threads.find(t=>t.title==='PACKAGED_PROJECT_CHAT');assert.equal(projectChat.projectId,p.id);
 const beats=await d.evaluate("(()=>{const e=document.querySelector('.role-heartbeats'),c=document.querySelector('#agent-composer');return {roles:e.children.length,bottom:e.getBoundingClientRect().bottom,top:c.getBoundingClientRect().top}})()");
 assert.equal(beats.roles,3);assert.ok(beats.bottom<=beats.top);
 await select(b.id);await wait(()=>d.evaluate("document.querySelectorAll('.role-heartbeat[data-state=running]').length===0"));
 await select(projectChat.id);await wait(async()=>!(await organization(projectChat.id)).runtime.active);
 await wait(()=>d.evaluate("document.querySelector('.role-heartbeat[data-role=executor]').dataset.state==='completed'"));
 await d.click('新聊天');await d.type('PACKAGED_GENERAL_CHAT');await d.click('创建会话');await d.click('发送');
 await wait(()=>d.evaluate("document.querySelector('.role-heartbeat[data-role=executor]')?.dataset.state==='running'"));
 const general=(await request('/api/v2/conversations/threads')).threads.find(t=>t.title==='PACKAGED_GENERAL_CHAT');assert.ok(general&&!general.projectId);
 await d.click('请求停止');await wait(()=>d.evaluate("document.querySelectorAll('.role-heartbeat[data-state=running]').length===0"));
 result.passed.push('real project and general sends bind correct scope; executor heartbeat runs then ends/stops, peer switch clears active light, all three indicators stay above input');
 await d.click('工程工具');assert.equal(await d.evaluate("Array.from(document.querySelectorAll('[data-surface=workbench] button')).some(b=>b.textContent.trim()==='旧界面')"),false);
 await d.evaluate("document.querySelector('.surface-navigation [aria-label=对话]').click()");await wait(()=>d.evaluate("!document.querySelector('[data-surface=agent]').hidden"));result.passed.push('optional engineering tools remain accessible with no old-chat navigation button');
 result.ok=true;
}catch(e){result.ok=false;result.error=e.stack;process.exitCode=1;}finally{await d?.abort();fixture.close();result.fixtureCalls=calls;fs.mkdirSync(out,{recursive:true});fs.writeFileSync(path.join(out,'result.json'),JSON.stringify(result,null,2));console.log(JSON.stringify({out,...result}));}})();
