// Same existing renderer, preload, IPC bridge and backend; isolated version cores, hidden window.
const {app,BrowserWindow}=require('electron');
const fs=require('node:fs'),path=require('node:path'),http=require('node:http');
const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const spec=JSON.parse(fs.readFileSync(process.env.MODOT_FIXED_SPEC,'utf8'));
const out=spec.output;fs.mkdirSync(out,{recursive:true});
app.setPath('userData',path.join(out,'electron-profile'));
app.commandLine.appendSwitch('no-proxy-server');
let win,backend,quitting=false; const rows=[],failures=[];let finished=false;let summary={};
const local=http.createServer(async(req,res)=>{
  if(req.method==='GET'){res.setHeader('Content-Type','application/json');return res.end(JSON.stringify({data:[{id:'fixed-patch-replay',object:'model'}]}));}
  let raw='';for await(const chunk of req)raw+=chunk;
  try{const body=JSON.parse(raw);await respond(body,res);}catch(error){failures.push(error.stack);reply(res,'Fixture failed; retain evidence.');}
});
function reply(res,content){res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');}
function tool(res,name,args){rows.push({at:Date.now(),role:'executor',name,args});res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{tool_calls:[{index:0,id:'fixed-'+rows.length,type:'function',function:{name,arguments:JSON.stringify(args)}}]},finish_reason:'tool_calls'}]})+'\n\ndata: [DONE]\n\n');}
let thread,resource,route,directory,step=0;
async function respond(body,res){
  const names=new Set(body.tools?.map(t=>t.function?.name));
  for(const name of ['request_scout','submit_candidate_review','publish_review_candidate'])assert.ok(!names.has(name),'L0 helper leak: '+name);
  const last=[...body.messages].reverse().find(m=>m.role==='tool');
  const value=last?JSON.parse(last.content):{};
  rows.push({at:Date.now(),role:'executor',kind:'request',lastTool:last?.name,step});
  assert.ok(value.ok!==false,JSON.stringify(value).slice(0,2500));
  const files=Object.keys(spec.patch);
  switch(step++){
    case 0:return tool(res,'inspect_code',{resource_id:resource.id,relative_path:files[0]});
    case 1:return tool(res,'write_project_file',{resource_id:resource.id,relative_path:files[0],expected_revision:value.revision,text:spec.patch[files[0]]});
    case 2:return tool(res,'inspect_code',{resource_id:resource.id,relative_path:files[1]});
    case 3:return tool(res,'write_project_file',{resource_id:resource.id,relative_path:files[1],expected_revision:value.revision,text:spec.patch[files[1]]});
    case 4:
      if(spec.progress){return reply(res,'补丁已写入；目标和回归检查尚未执行，接下来继续验证。');}
      step++; // Same successful path, no intermediate progress text.
    case 5:return tool(res,'run_project_check',{resource_id:resource.id,argv:spec.argv.public,timeout:120});
    case 6:assert.equal(value.verification?.status,'passed',JSON.stringify(value));return tool(res,'run_project_check',{resource_id:resource.id,argv:spec.argv.hidden,timeout:120,scope_reason:'补充此前未覆盖的 PostgreSQL 排除约束序列化与错误码传递'});
    default:
      if(step===8)assert.equal(value.verification?.status,'passed',JSON.stringify(value));
      return reply(res,'固定补丁与所有检查完成。');
  }
}
function request(route,body){return win.webContents.executeJavaScript(`window.workbench.request(${JSON.stringify({path:route,method:body===undefined?'GET':'POST',...(body===undefined?{}:{body})})})`);}
async function post(route,body){const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;}
async function finish(error){
  if(finished)return;finished=true;quitting=true;
  if(win&&!win.isDestroyed())try{fs.writeFileSync(path.join(out,'screen.png'),(await win.webContents.capturePage()).toPNG());}catch{}
  fs.writeFileSync(path.join(out,'fixture-actions.json'),JSON.stringify(rows,null,2));
  fs.writeFileSync(path.join(out,'result.json'),JSON.stringify({version:spec.version,scenario:spec.progress?'intermediate-progress':'fixed-success',
    thread:thread?.id,resource:resource?.id,directory,steps:step,...summary,failures,error:error?.stack||null},null,2));
  console.log(JSON.stringify({output:out,error:error?.message||null,failures:failures.length}));
  local.close();
  if(backend&&backend.exitCode===null){backend.stdin.write('stop\n');await Promise.race([new Promise(r=>backend.once('exit',r)),new Promise(r=>setTimeout(r,15000))]);}
  app.exit(error?1:0);
}
app.on('window-all-closed',()=>{});
app.whenReady().then(async()=>{
  await new Promise(r=>local.listen(0,'127.0.0.1',r));
  const env={...process.env,HARNESS_APP:spec.core,HARNESS_DATA:path.join(out,'data'),HARNESS_USER_DATA:path.join(out,'profile'),
    HARNESS_MODELS:path.join(out,'models.json'),HARNESS_CREDS:path.join(out,'no-credentials'),HARNESS_HOOKS:path.join(out,'no-hooks'),
    HARNESS_HABITS:path.join(out,'owned-habits.md'),HARNESS_HABITS_INDEX:path.join(out,'owned-habits-index.json'),
    HARNESS_SKILLS:path.join(out,'owned-skills'),HARNESS_API_KEY:'local-fixture',HARNESS_MODEL:'fixed-patch-replay',
    HARNESS_BASE_URL:`http://127.0.0.1:${local.address().port}/v1`,
    HARNESS_POLICY:'trusted',HARNESS_CTX:'131072',
    PYTHONUTF8:'1',GIT_CONFIG_GLOBAL:spec.emptyGitConfig,GIT_CONFIG_NOSYSTEM:'1'};
  for(const k of ['OPENAI_API_KEY','DEEPSEEK_API_KEY','GLM_API_KEY','KIMI_API_KEY'])delete env[k];
  backend=spawn(spec.python,['-I','bin/owned-process.py','--server','--port',String(spec.port),'--policy','trusted'],{cwd:spec.core,env,windowsHide:true,stdio:['pipe','pipe','pipe']});
  const log=fs.createWriteStream(path.join(out,'backend.log'));backend.stdout.pipe(log);backend.stderr.pipe(log);
  const tokenFile=path.join(out,'data/api-token');const readToken=()=>fs.readFileSync(tokenFile,'utf8').trim();
  const end=Date.now()+30000;while(!fs.existsSync(tokenFile)){assert.ok(Date.now()<end,'backend boot timed out');await new Promise(r=>setTimeout(r,100));}
  const bridge=require(path.join(spec.repo,'desktop/bridge-v2.cjs'))({getWindow:()=>win,port:spec.port,readToken,root:spec.core,reconnectBackend:()=>{},isQuitting:()=>quitting});
  win=new BrowserWindow({show:false,width:1280,height:850,webPreferences:{preload:path.join(spec.repo,'desktop/preload-v2.cjs'),contextIsolation:true,nodeIntegration:false,sandbox:true}});
  await win.loadFile(path.join(spec.repo,'desktop/renderer-v2/dist/index.html'),{query:{token:readToken(),port:String(spec.port)}});
  const limit=Date.now()+30000;while(true){try{if((await request('/api/health?full=1')).status===200)break;}catch{}assert.ok(Date.now()<limit);await new Promise(r=>setTimeout(r,100));}
  const project=await post('/api/v2/projects',{name:'固定补丁对照 · '+spec.version});
  resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:spec.workspace});
  await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
  thread=await post('/api/v2/conversations/threads',{projectId:project.id,title:spec.version+' · '+(spec.progress?'中间进展续接':'同补丁固定检查')});
  route='/api/v2/conversations/threads/'+thread.id;directory=path.join(out,'data/runs',thread.id);
  await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
  const cfg=(await request(route+'/execution')).body;
  await post(route+'/execution',{expectedRevision:cfg.next.revision,crew:'l0',charter:'off',maxTurns:30,modelCalls:120});
  const started=Date.now();await post(route+'/send',{text:'FIXED_PATCH_COMPARE: 将给定的同一份旧通过补丁完整应用，运行固定目标回归和附加检查后交付。无需新设计或修改测试。'});
  let progress;const deadline=Date.now()+210000;
  do{await new Promise(r=>setTimeout(r,150));progress=(await request(route+'/progress')).body;assert.ok(Date.now()<deadline,'scenario exceeded fixed 210s test budget');}while(progress.runtime.active||progress.runtime.state==='running');
  summary={seconds:(Date.now()-started)/1000,runtime:progress.runtime,patchMatch:Object.entries(spec.patch).every(([f,text])=>fs.readFileSync(path.join(spec.workspace,f)).equals(Buffer.from(text,'utf8')))};
  fs.writeFileSync(path.join(out,'role-state.json'),JSON.stringify(JSON.parse(fs.readFileSync(path.join(directory,'session.json'),'utf8')),null,2));
  if(failures.length)throw Error(failures[0]);
  assert.equal(summary.patchMatch,true,'same sealed production files required');
  if(!spec.progress)assert.equal(progress.runtime.state,'completed',JSON.stringify(progress.runtime));
  await finish();
}).catch(finish);
setTimeout(()=>finish(Error('fixed-patch Electron watchdog')),300000).unref();
