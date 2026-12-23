const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

function fixture() {
  const rows = [];
  function add(run, act, other = {}) {
    const seq = rows.length + 1;
    rows.push({seq, at: 1690000000 + seq, run_id: run, act, ...other});
  }
  for (let n = 0; n < 9; n++) {
    const run = (n+1).toString(16).padStart(32, '0');
    add(run, 'execution_config', {config:{crew:'l0',purpose:'execute'}});
    add(run, 'user', {role:'user', text:'scroll-user-'+(rows.length+1)});
    for (let i = 0; i < (n === 4 ? 310 : 38); i++) {
      const common = {role:'executor',turn:i};
      add(run,'agent_thought_chunk',{...common,text:'Reviewing the parser.'});
      add(run,'say',{...common,text:'Checking compiler output.',toolPrelude:true});
      const call={...common,action_id:run+'-'+i,tool:'run_project_shell',summary:'运行终端命令'};
      add(run,'action',{...call,state:'running'});
      add(run,'tool',{...call,state:i%5===0?'failed':'completed',ok:i%5!==0});
    }
    add(run,'say',{role:'executor',text:'scroll-reply-'+(rows.length+1)});
    add(run,'end',{status:'success'});
  }
  return rows;
}
module.exports = async function ({js,win,wait,request,out,passed,holdScope}) {
  win.webContents.setBackgroundThrottling(false);
  const trace = process.env.HARNESS_SCROLL_REPLAY;
  const rows = trace ? fs.readFileSync(trace,'utf8').trimEnd().split('\n').map(line=>JSON.parse(line)) : fixture();
  const users=rows.filter(r=>r.act==='user'), first=users[0].text;
  const last=rows.findLast(r=>r.act==='say' && !r.toolPrelude && r.roleSummary!==false).text;
  const {body:chat,status}=await request('/api/v2/conversations/threads',{title:'编译器运行历史'});
  assert.equal(status,200);
  const log=path.join(process.env.HARNESS_DATA,'runs',chat.id,'events.jsonl');
  fs.appendFileSync(log,rows.map(r=>JSON.stringify(r)).join('\n')+'\n');
  const select='[data-conversation-id="'+chat.id+'"] > button';
  await wait('!!document.querySelector('+JSON.stringify(select)+')');
  await js('document.querySelector('+JSON.stringify(select)+').click()');
  const contains = text => '[...document.querySelectorAll(".agent-messages .msg .body")].some(e=>e.innerText.trim()==='+JSON.stringify(text)+')';
  await wait(contains(last));
  const wheel = (up) => js(`(()=>{
    const f=document.querySelector('.agent-messages');
    f.dispatchEvent(new WheelEvent('wheel',{deltaY:${up?-360:360},bubbles:true}));
    f.scrollTop=${up?'0':'f.scrollHeight'};
  })()`);
  const signature = `[...document.querySelectorAll('.conversation-timeline [data-conversation-item-id]')].map(e=>e.dataset.conversationItemId).join('|')`;
  const waitPage = (parameter) => {
    let arrived;
    const pending = new Promise((resolve,reject)=>{
      const timer=setTimeout(()=>reject(Error('No history request reached the backend: '+parameter)),15000);
      arrived=()=>{clearTimeout(timer);resolve();};
    });
    const release=holdScope(route=>{
      const query=new URLSearchParams(route.split('?')[1]);
      return route.includes('/'+chat.id+'/events?') && query.has('generation') && query.has(parameter);
    },arrived);
    return {release, pending};
  };
  const held = waitPage('before_offset'), initial=await js(signature);
  try {await wheel(true);await held.pending;await wheel(false);}
  finally {held.release();}
  await new Promise(r=>setTimeout(r,400));
  const reversedPageIgnored=(await js(signature))===initial && await js(contains(last));
  const lastProcess = `[...document.querySelectorAll('.conversation-process')].at(-1)`;
  await js(`window.retainedProcess=${lastProcess}; window.retainedProcess.firstElementChild.click()`);
  await wait("window.retainedProcess.open && !window.retainedProcess.hasAttribute('data-folding')");
  const anchors=[];
  async function readAcrossEdge(up) {
    const before=await js(signature), next=waitPage(up?'before_offset':'after_offset');
    try {
      await wheel(up); await next.pending;
      await js(`(()=>{const f=document.querySelector('.agent-messages'),v=f.getBoundingClientRect();
      const row=[...f.querySelectorAll('[data-conversation-item-id]')].find(n=>n.checkVisibility()&&n.getBoundingClientRect().bottom>v.top+2&&n.getBoundingClientRect().top<v.bottom);
      if(!row)throw Error('Missing reading anchor');
      window.readingAnchor={id:row.dataset.conversationItemId,top:row.getBoundingClientRect().top-v.top,
        height:f.scrollHeight,view:f.clientHeight,scroll:f.scrollTop,offset:row.dataset.historyOffset};
      })()`);
    } finally {next.release();}
    await wait(signature+'!=='+JSON.stringify(before));
    const observation=await js(`(()=>{const f=document.querySelector('.agent-messages'),a=window.readingAnchor;
      const n=f.querySelector('[data-conversation-item-id="'+CSS.escape(a.id)+'"]');
      return {original:a,drift:n?.checkVisibility()?Math.abs(n.getBoundingClientRect().top-f.getBoundingClientRect().top-a.top):null,
        scroll:f.scrollTop,height:f.scrollHeight,visible:[...f.querySelectorAll('[data-conversation-item-id]')].filter(e=>e.checkVisibility())
          .map(e=>({id:e.dataset.conversationItemId,y:Math.round(e.getBoundingClientRect().top-f.getBoundingClientRect().top)}))
          .filter(e=>e.y>=-100&&e.y<f.clientHeight+100).slice(0,12)}
      })()`);
    anchors.push(observation);
    return observation.drift;
  }
  const anchorDrift=await readAcrossEdge(true);
  const manualExpansionRetained=await js("window.retainedProcess.isConnected && window.retainedProcess.open");
  if(manualExpansionRetained) {
    await js("window.retainedProcess.firstElementChild.click()");
    await wait("!window.retainedProcess.open");
  }
  const probes=[];
  const probe=()=>js(`(()=>{
    const feed=document.querySelector('.agent-messages'), rails=[...feed.querySelectorAll('.role-rail')];
    const ids=[...feed.querySelectorAll('article[data-conversation-item-id]')].map(e=>e.dataset.conversationItemId);
    return {outer:Math.max(0,...rails.map(r=>r.querySelectorAll(':scope > .tool-step-batch,:scope > .activity').length)),
      processes:feed.querySelectorAll('details.conversation-process').length, duplicated:ids.length-new Set(ids).size,
      mounted:feed.querySelectorAll('*').length, latest:feed.scrollHeight-feed.clientHeight-feed.scrollTop,
      top:Math.round(feed.scrollTop), open:feed.querySelectorAll('.conversation-process[open]').length};
  })()`);
  async function traverse(direction, stop) {
    for(let i=0;i<650;i++) {
      const state=await probe();
      probes.push({direction,...state});
      if(await js(contains(stop)))return;
      await wheel(direction==='up');
      await new Promise(r=>setTimeout(r,100));
    }
    throw Error('Could not reach '+direction+' endpoint');
  }
  let downAnchorDrift;
  try {
    await traverse('up',first);
    downAnchorDrift=await readAcrossEdge(false);
    await traverse('down',last);
  } finally {fs.writeFileSync(path.join(out,'process-scroll.json'),JSON.stringify({events:rows.length,users:users.length,probes,reversedPageIgnored,manualExpansionRetained,anchorDrift,downAnchorDrift,anchors},null,2));}
  assert.ok(reversedPageIgnored,'old page committed after the reader reversed direction');
  assert.ok(manualExpansionRetained,'manually opened process remounted');
  assert.ok(anchorDrift!==null && anchorDrift<=3,'reading anchor moved '+anchorDrift);
  assert.ok(downAnchorDrift!==null && downAnchorDrift<=3,'downward reading anchor moved '+downAnchorDrift);
  assert.ok(probes.length>2);
  assert.equal(Math.max(...probes.map(p=>p.duplicated)),0,'duplicate projected message IDs');
  assert.ok(Math.max(...probes.map(p=>p.outer))<=2,'history exposed '+Math.max(...probes.map(p=>p.outer))+' consecutive top-level process rows');
  assert.equal(Math.max(...probes.map(p=>p.open)),0,'scroll opened a process');
  passed.push('long historical tool runs stay collapsed while scrolling in both directions and public messages remain reachable');
};
