// node tools/accept_ordinary_check_inputs.cjs <existing runtime checkout> <fresh output directory>
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const {once} = require('node:events');
const {execFileSync, spawn} = require('node:child_process');
const {Driver, wait} = require('./electron_cdp.cjs');

const [runtime, output] = process.argv.slice(2).map(p => path.resolve(p));
const source = path.resolve(__dirname, '..');
const inputs = path.join(runtime, 'out/multi-session-pilot-20261118/inputs');
const python = path.join(inputs, 'cpython-3.13.17/tools');
fs.mkdirSync(output);
const evidence = {rounds:[], assertions:[]};
const save = () => fs.writeFileSync(path.join(output,'receipt.json'), JSON.stringify(evidence,null,2));
let driver, round, route, rid, folder, serial=0;
const model = http.createServer(async (req,res) => {
  try {
    if (req.method === 'GET') {res.end('{"data":[{"id":"fixed"}]}');return;}
    let raw='';
    for await (const chunk of req) raw += chunk;
    const request=JSON.parse(raw), previous=round.calls.at(-1);
    if (previous) {
      const msg=request.messages.findLast(m=>m.role==='tool' && m.tool_call_id===previous.id);
      assert.ok(msg,'tool response in next input: '+previous.name);
      previous.reply=JSON.parse(msg.content);
    }
    const next=round.steps.shift();
    const call=next ? await next(previous?.reply) : null;
    let delta, reason;
    if (call) {
      const [name,args]=call, id='test-'+ ++serial;
      assert.ok(request.tools.some(t=>t.function.name===name));
      round.calls.push({name,id,args});
      delta={tool_calls:[{index:0,id,type:'function',function:{name,arguments:JSON.stringify(args)}}]};
      reason='tool_calls';
    } else {round.done=true;delta={content:'本轮核对结束。'};reason='stop';}
    save();
    res.writeHead(200,{'Content-Type':'text/event-stream'});
    res.end('data: '+JSON.stringify({choices:[{index:0,delta,finish_reason:null}]})+'\n\n' +
      'data: '+JSON.stringify({choices:[{index:0,delta:{},finish_reason:reason}]})+'\n\ndata: [DONE]\n\n');
  } catch(error) {evidence.error=String(error.stack);save();res.writeHead(500);res.end('fixture failed');}
});
async function api(route,body) {
  const res=await driver.request(route,body);
  assert.equal(res.status,200,route+' '+JSON.stringify(res.body).slice(0,250));
  return res.body;
}
async function turns(name,steps) {
  round={name,steps:[...steps],calls:[],done:false};evidence.rounds.push(round);
  await api(route+'/send',{text:name});
  await wait(async()=>evidence.error || round.done && !(await api(route+'/progress')).runtime.active,90000);
  assert.ok(!evidence.error,evidence.error);
}
const inspect=()=>['inspect_code',{resource_id:rid,relative_path:'.',include_check_revision:true}];
const userName='会话记录.md', managedName='会话记录 (2).md';
async function afterPublication() {
  const row=await driver.request(route+'/record/sync',{});
  assert.equal(row.status,202);
  await wait(async()=>{
    const meta=await api(route+'/record');
    if(meta.status!=='saved'||meta.relativePath!==managedName)return false;
    return fs.readFileSync(path.join(folder,managedName),'utf8').includes(round.name);
  },12000);
  return inspect();
}
function check(script,attrs={}) {
  return ['run_project_check',{resource_id:rid,script,purpose:'exploration',yield_time_ms:0,...attrs}];
}
function settle(r) {
  if (r.background && ['starting','running','finalizing'].includes(r.execution?.state)) {
    assert.ok(round.calls.length<25);
    round.steps.unshift(settle);
    return ['read_check_output',{resource_id:rid,...(r.processId?{process_id:r.processId}:{operation_id:r.operationId}),wait_ms:10000}];
  }
  return round.steps.shift()(r);
}
function pass(r,word) {
  assert.equal(r.execution?.exitCode,0,JSON.stringify(r).slice(0,650));
  assert.equal(r.execution.sourceRevisionAfter,r.execution.sourceRevision);
  assert.ok(r.text.includes(word),r.text);
}
function stale(r) {
  assert.equal(r.code,'revision_conflict',JSON.stringify(r).slice(0,500));
  assert.equal(r.execution?.executed,false);assert.ok(!r.processId&&!r.execution?.processId);
}
const business="from pathlib import Path\nassert Path('会话记录.md').read_text(encoding='utf-8') == 'USER'\nassert [p.name for p in Path('.').glob('*.md')] == ['会话记录.md']\nprint('SUM='+str(sum(map(int,Path('input.csv').read_text().splitlines()[1:]))))";
const recordRead=marker=>"from pathlib import Path\nrecords=[p for p in Path('.').glob('*.md') if 'Modot record' in p.read_text(encoding='utf-8')]\nassert len(records)==1\nassert "+JSON.stringify(marker)+" in records[0].read_text(encoding='utf-8')\nprint('CURRENT_RECORD')";
const backendEnv={...process.env,PYTHONPATH:[source,path.join(inputs,'pydeps313')].join(path.delimiter),
  PYTHONUTF8:'1',HARNESS_DATA:path.join(output,'data'),HARNESS_SANDBOX_PYTHON_ROOT:python,
  HARNESS_GIT:path.join(inputs,'mingit-2.56.1/cmd/git.exe')};
function backend(code,...args) {
  return execFileSync(path.join(python,'python.exe'),['-B','-c',code,...args],
    {encoding:'utf8',cwd:source,windowsHide:true,env:backendEnv});
}
async function publishDialogue(r,threadId,marker) {
  // Append through the ordinary session API and wait for the real Markdown publisher.
  backend('import sys\nfrom loop import paths\nfrom loop.session import Session\nSession(path=paths.data_root()/"runs"/sys.argv[1]).emit("say", role="executor", run_id=sys.argv[2], text=sys.argv[3])',
    threadId,r._harnessEvidence.runId,marker);
  assert.equal((await driver.request(route+'/record/sync',{})).status,202);
  await wait(async()=>{const m=await api(route+'/record');return m.status==='saved'&&fs.readFileSync(path.join(folder,managedName),'utf8').includes(marker);},9000);
}
async function publishWhileRunning(r,threadId,marker) {
  const directory=path.join(backendEnv.HARNESS_DATA,'runs','workbench','processes');
  const running=()=>fs.readdirSync(directory).filter(n=>/^[a-f0-9]{32}\.json$/.test(n)).some(n=>{
    const p=JSON.parse(fs.readFileSync(path.join(directory,n),'utf8'));
    return p.operationId===r.operationId && p.state==='running';
  });
  await wait(running,20000);
  await publishDialogue(r,threadId,marker);
  assert.ok(running(),'publication must overlap the command');
  return settle(r);
}
async function main() {
  model.listen(0,'127.0.0.1');await once(model,'listening');
  driver=new Driver({exe:path.join(runtime,'desktop/node_modules/electron/dist/electron.exe'),entry:path.join(source,'desktop'),
    out:path.join(output,'electron'),profile:path.join(output,'profile'),env:{
      HARNESS_DATA:path.join(output,'data'),HARNESS_PYTHON:path.join(python,'python.exe'),
      HARNESS_SANDBOX_PYTHON_ROOT:python,HARNESS_GIT:path.join(inputs,'mingit-2.56.1/cmd/git.exe'),
      PYTHONPATH:path.join(inputs,'pydeps313'),PYTHONUTF8:'1',PYTHONDONTWRITEBYTECODE:'1',
      HARNESS_BASE_URL:'http://127.0.0.1:'+model.address().port+'/v1',HARNESS_MODEL:'fixed',
      HARNESS_SKILLS:path.join(output,'skills'),HARNESS_API_KEY:'local-fixture',HARNESS_CTX:'131072'}});
  await driver.start();
  evidence.mainWindowHandle=execFileSync('powershell.exe',['-NoProfile','-Command',
    '[Diagnostics.Process]::GetProcessById('+driver.child.pid+').MainWindowHandle.ToInt64()'],{encoding:'utf8',windowsHide:true}).trim();
  assert.equal(evidence.mainWindowHandle,'0');
  const before=await api('/api/v2/permissions');assert.equal(before.mode,'ask');
  route='/api/v2/conversations/threads';
  const thread=await api(route,{title:'普通文件与会话记录的输入边界',workFolder:true});route+='/'+thread.id;
  const own=(await api(route+'/scope')).resources.find(r=>r.kind==='code');
  ({id:rid,path:folder}=own);assert.ok(own.write&&own.execute);
  assert.ok(path.resolve(folder).startsWith(output+path.sep));assert.ok(!fs.existsSync(path.join(folder,'.git')));
  fs.writeFileSync(path.join(folder,'input.csv'),'amount\n3\n4\n5\n');
  fs.writeFileSync(path.join(folder,userName),'USER');
  let prior, current, recordOperation, workOperation;
  await turns('第一批_蓝鸟',[afterPublication, r=>{
    prior=r;assert.ok(r.recordCheckRevision);
    return ['read_project_resource',{resource_id:rid,path:managedName}];
  },r=>{
    assert.equal(r.recordCheckRevision,prior.recordCheckRevision);
    evidence.assertions.push('real file read returns the record-inclusive pin');
    return check(recordRead('第一批_蓝鸟'),{expected_revision:r.recordCheckRevision});
  },settle,r=>{pass(r,'CURRENT_RECORD');evidence.assertions.push('full snapshot reads actual managed record');}]);
  await turns('第二批_白鹭',[afterPublication,r=>{
    current=r;assert.equal(r.checkRevision,prior.checkRevision);assert.notEqual(r.recordCheckRevision,prior.recordCheckRevision);
    return check(business,{expected_revision:prior.checkRevision,purpose:'acceptance'});
  },settle,r=>{
    pass(r,'SUM=12');workOperation=r.operationId;
    evidence.assertions.push('old business version runs with user namesake, excluding only generated record');
    return check(recordRead('第二批_白鹭'),{expected_revision:prior.recordCheckRevision});
  },settle,r=>{
    stale(r);evidence.assertions.push('stale record-inclusive version rejected before spawn');
    return check(business,{expected_revision:'non-git'});
  },settle,r=>{
    stale(r);evidence.assertions.push('a generic non-Git marker never authorizes a versioned check');
    return check(recordRead('第二批_白鹭'),{include_conversation_record:true,purpose:'acceptance'});
  },settle,r=>{
    pass(r,'CURRENT_RECORD');recordOperation=r.operationId;assert.equal(r.execution.sourceRevision,current.recordCheckRevision);
    evidence.assertions.push('fresh inclusive scope reads updated bytes by dynamic enumeration');
    return check(business);
  },settle,r=>{
    pass(r,'SUM=12');evidence.assertions.push('switching the same task back never exposes the previous record copy');
    return check(business,{writable_copy:true});
  },settle,r=>{pass(r,'SUM=12');evidence.assertions.push('writable sandbox observes same boundary');}]);
  await wait(async()=>{
    const meta=await api(route+'/record');
    return meta.status==='saved' && meta.syncedRevision && !current.recordCheckRevision.endsWith(meta.syncedRevision);
  },15000);
  const code='import json,sys\nfrom loop.code_service import executor_verification\nprint(json.dumps(executor_verification(*sys.argv[1:],include_review_receipts=True)))';
  const ledger=JSON.parse(backend(code,thread.id,round.calls[0].reply._harnessEvidence.runId));
  const resource=ledger.resources.find(x=>x.resourceId===rid);
  assert.equal(resource.status,'incomplete',JSON.stringify(resource));
  assert.ok(resource.checks.some(x=>x.operationId===workOperation && x.status==='passed'),JSON.stringify(resource));
  assert.ok(resource.pending.some(x=>x.operationId===recordOperation && x.status==='stale'),JSON.stringify(resource));
  evidence.ledger=resource;evidence.assertions.push('closing review preserves business pass and reopens stale record evidence');
  fs.writeFileSync(path.join(folder,'input.csv'),'amount\n9\n4\n5\n');
  await turns('第三批_业务变更',[()=>check(business,{expected_revision:prior.checkRevision}),settle,r=>{
    stale(r);evidence.assertions.push('business edit invalidates old business version');return check(business);
  },settle,r=>{pass(r,'SUM=18');}]);
  const pause='\nimport time\ntime.sleep(4)';
  await turns('在途业务检查',[afterPublication,r=>check(business+pause,{expected_revision:r.checkRevision}),
    r=>publishWhileRunning(r,thread.id,'进程中_业务资料未变'),r=>{
      pass(r,'SUM=18');evidence.assertions.push('dialogue published during a real process preserves its business receipt');
    }]);
  await turns('在途记录检查',[afterPublication,r=>check(recordRead(round.name)+pause,{expected_revision:r.recordCheckRevision}),
    r=>publishWhileRunning(r,thread.id,'进程中_记录输入已更新'),r=>{
      assert.equal(r.execution.exitCode,0);assert.notEqual(r.execution.sourceRevision,r.execution.sourceRevisionAfter);
      const persisted=backend('import sys\nfrom loop.code_service import operation\nprint(operation(*sys.argv[1:])["result"]["verification"]["status"])',
        thread.id,r.operationId).trim();
      assert.equal(persisted,'stale');assert.match(r.summary,/\bstale\b/);
      evidence.assertions.push('dialogue published during an inclusive process invalidates its zero-exit receipt');
    }]);
  // Hold only this checkout's gate so both requests reach the real pre-PID path.
  let gate;
  try {
    let owner, inclusive, recordPin;
    await turns('准备中再发同一项检查',[afterPublication,async r=>{
      gate=spawn(path.join(python,'python.exe'),['-B','-u','-c',
        'import sys\nfrom loop import workbench as W\nfrom loop.filelock import FileLock\nwith FileLock(W.writer_lock_path(sys.argv[1])):\n print("held",flush=True)\n sys.stdin.readline()',folder],
        {cwd:source,env:backendEnv,windowsHide:true,stdio:['pipe','pipe','inherit']});
      assert.equal(String((await once(gate.stdout,'data'))[0]).trim(),'held');
      recordPin=r.recordCheckRevision;
      return check(business);
    },r=>{
      assert.equal(r.execution?.state,'starting');owner=r.operationId;
      return check(recordRead(round.name),{expected_revision:recordPin});
    },async r=>{
      assert.equal(r.execution?.state,'starting');inclusive=r.operationId;
      await publishDialogue(r,thread.id,'准备中只更新会话记录');return check(business);
    },r=>{
      assert.equal(r.operationId,owner,'business request must join its existing preparation across publication');
      assert.equal(r.reused,true);
      gate.stdin.end();
      return ['read_check_output',{resource_id:rid,operation_id:owner,wait_ms:10000}];
    },settle,r=>{
      pass(r,'SUM=18');return ['read_check_output',{resource_id:rid,operation_id:inclusive,wait_ms:10000}];
    },settle,r=>{
      stale(r);
      const dir=path.join(backendEnv.HARNESS_DATA,'runs','workbench','processes');
      const processes=fs.readdirSync(dir).filter(n=>/^[a-f0-9]{32}\.json$/.test(n))
        .map(n=>JSON.parse(fs.readFileSync(path.join(dir,n),'utf8')));
      assert.equal(processes.filter(p=>p.operationId===owner).length,1);
      assert.equal(processes.filter(p=>p.operationId===inclusive).length,0);
      evidence.assertions.push('preparing business requests share one operation across publication; the record-pinned preparation never spawns');
    }]);
  } finally { if(gate && !gate.stdin.writableEnded)gate.stdin.end(); }
  const after=await api('/api/v2/permissions');assert.equal(after.mode,'ask');
  evidence.permissionMode=after.mode;evidence.approvalDelta=after.requests.length-before.requests.length;
  assert.equal(evidence.approvalDelta,0);evidence.passed=true;
}
main().catch(e=>{evidence.error=String(e.stack);process.exitCode=1}).finally(async()=>{
  save();if(driver)await driver.abort();model.closeAllConnections();model.close();
});
