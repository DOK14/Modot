// Actual packaged application, private data, local fixtures, no desktop input.
const fs=require('node:fs'),path=require('node:path'),cp=require('node:child_process'),assert=require('node:assert/strict'),crypto=require('node:crypto');
const {Driver,wait}=require('./electron_cdp.cjs');
const exe=path.resolve(process.env.HARNESS_PACKAGED_EXE),out=path.resolve(process.env.HARNESS_TEST_ROOT,'permission-package-'+Date.now());
const resources=path.join(path.dirname(exe),'resources'),backend=path.join(resources,'app.asar.unpacked','backend'),python=path.join(resources,'app.asar.unpacked','python','python.exe');
const result={realModelCalls:0,desktopInputUsed:false,passed:[]};let d,approval;
const env={...process.env,PYTHONUTF8:'1',HARNESS_APP:backend,HARNESS_DATA:path.join(out,'profile','data'),HARNESS_MODELS:path.join(out,'no-models.json'),HARNESS_CREDS:path.join(out,'no-credentials.env')};
(async()=>{try{
 d=await new Driver({exe,out,env:{HARNESS_DATA:env.HARNESS_DATA}}).start();
 assert.equal((await d.request('/api/v2/permissions')).body.mode,'ask');
 const thread=(await d.request('/api/v2/conversations/threads',{title:'OWNED_PERMISSION_ACCEPTANCE'})).body;
 const chatPolicy='/api/v2/conversations/threads/'+thread.id+'/permissions';
 await wait(()=>d.evaluate("(()=>{const b=document.querySelector('[data-conversation-id=\""+thread.id+"\"] > button');if(!b)return false;b.click();return true})()"));
 await wait(()=>d.evaluate("JSON.parse(localStorage.getItem('workbench-v2-conversation-selected'))==="+JSON.stringify(thread.id)));
 await d.click('权限');
 assert.deepEqual(await d.evaluate("Array.from(document.querySelectorAll('.composer-permissions-menu [role=menuitemradio]')).map(b=>b.getAttribute('aria-label'))"),['请求批准','帮我批准','完全访问权限']);
 await d.click('帮我批准');await wait(()=>d.evaluate("!document.querySelector('#cgatesel').disabled&&!document.querySelector('.composer-permissions-menu')"));await wait(async()=>(await d.request(chatPolicy)).body.mode==='auto');
 await d.click('权限');await d.click('请求批准');await wait(()=>d.evaluate("!document.querySelector('#cgatesel').disabled&&!document.querySelector('.composer-permissions-menu')"));await wait(async()=>(await d.request(chatPolicy)).body.mode==='ask');
 result.passed.push('packaged composer offers only three approval modes; actual ask/auto persistence');

 let ended=false,code=null,stdout='',stderr='';
 const script=[`import sys,json;sys.path.insert(0,${JSON.stringify(backend)})`,'from loop import permissions as P','from loop.tools import set_call',
  `set_call(dict(runId='f'*32,sessionId=${JSON.stringify(thread.id)},actionId='e'*32,tool='owned-package-fixture'))`,
  "P.authorize(dict(kind='owned-package-approval',arguments=dict(fixture='EXACT_PACKAGED_ACTION')))","print(json.dumps(dict(consumed=True)),flush=True)"].join('\n');
 approval=cp.spawn(python,['-I','-c',script],{cwd:backend,env,windowsHide:true,stdio:['ignore','pipe','pipe']});
 approval.stdout.on('data',b=>stdout+=b);approval.stderr.on('data',b=>stderr+=b);approval.on('exit',v=>{ended=true;code=v;});
 await wait(()=>d.evaluate("document.querySelector('#cgatesel')?.textContent.includes('1')"));
 await d.click('权限');await d.evaluate("Array.from(document.querySelectorAll('.composer-permissions-menu button')).find(b=>b.textContent.startsWith('权限与批准记录')).click()");
 await wait(()=>d.evaluate("Array.from(document.querySelectorAll('.permission-review button')).some(b=>b.textContent==='批准这一次'&&!b.disabled)"));
 assert.ok(await d.evaluate("document.querySelector('.permission-review pre').textContent.includes('EXACT_PACKAGED_ACTION')"));
 await d.click('批准这一次');await wait(()=>ended);
 assert.equal(code,0,stderr);assert.equal(JSON.parse(stdout).consumed,true);
 await wait(()=>d.evaluate("document.querySelector('.permission-review').textContent.includes('已批准并使用')"));
 fs.writeFileSync(path.join(out,'permission-review.json'),JSON.stringify(await d.evaluate("({text:document.querySelector('.permission-review').textContent,action:document.querySelector('.permission-review pre').textContent})"),null,2));
 result.passed.push('actual packaged backend action waits; hidden UI displays full arguments and approves once; durable consumed receipt');
 await d.click('关闭');
 const asar=await import(require('node:url').pathToFileURL(path.resolve(__dirname,'../desktop/node_modules/@electron/asar/lib/asar.js')).href),archive=path.join(resources,'app.asar');
 const manifest=JSON.parse(asar.extractFile(archive,'release-manifest.json'));let matched=0;
 for(const [file,hash] of Object.entries(manifest.files)){
  let src;
  if(file.startsWith('backend/'))src=path.resolve(__dirname,'..',file.slice(8));
  else if(file.startsWith('renderer-v2/dist/')||require('../desktop/release-files.json').desktop.includes(file))src=path.resolve(__dirname,'../desktop',file);
  else continue;
  assert.equal(crypto.createHash('sha256').update(fs.readFileSync(src)).digest('hex'),hash,src);
  assert.equal(crypto.createHash('sha256').update(asar.extractFile(archive,file.split('/').join(path.sep))).digest('hex'),hash,file);matched++;
 }
 for(const name of ['permissions','safe_executor','sandbox_windows'])assert.ok(manifest.files[`backend/loop/${name}.py`]);
 result.sourceHashes=matched;result.passed.push('shipped backend, desktop and built frontend hashes match source and ASAR');
 const native=[`import sys,json,tempfile,socket;sys.path.insert(0,${JSON.stringify(backend)})`,'from pathlib import Path','from loop.safe_executor import start',
 "with tempfile.TemporaryDirectory(prefix='owned-package-isolation-') as td:",
 " root=Path(td);work=root/'work';work.mkdir();outside=root/'outside.txt';outside.write_text('owned canary')",
 " (work/'inside.txt').write_text('owned input')",
 " listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen()",
 ` body="import pathlib,json,os,socket\\nr={'inside':pathlib.Path('inside.txt').read_text(),'secret':os.getenv('SYNTHETIC_API_KEY')}\\ntry:pathlib.Path(OUTSIDE).read_text();r['outside_blocked']=False\\nexcept OSError:r['outside_blocked']=True\\ns=socket.socket();s.settimeout(1)\\ntry:s.connect(('127.0.0.1',PORT));r['network_blocked']=False\\nexcept OSError:r['network_blocked']=True\\npathlib.Path('generated.txt').write_text('staged')\\nprint(json.dumps(r))".replace('\\\\n','\\n').replace('OUTSIDE',repr(str(outside))).replace('PORT',str(listener.getsockname()[1]))`,
 " (work/'check.py').write_text(body,encoding='utf8')",
 " p=start([sys.executable,'check.py'],cwd=work,env={'SYNTHETIC_API_KEY':'owned-only'})",
 " out,err=p.communicate(timeout=30);assert p.returncode==0,(out,err)",
 " r=json.loads(out);assert r['inside']=='owned input' and r['secret'] is None and r['outside_blocked'] and r['network_blocked'],r",
 " assert not (work/'generated.txt').exists() and not p.base.exists();listener.close();print(json.dumps(r))"].join('\n');
 const nativeRun=cp.spawnSync(python,['-I','-c',native],{cwd:backend,env,windowsHide:true,encoding:'utf8',timeout:120000});
 assert.equal(nativeRun.status,0,nativeRun.stderr+'\n'+nativeRun.stdout);
 result.nativeIsolation=JSON.parse(nativeRun.stdout);result.passed.push('shipped Python runtime executes real isolated code: external file and direct socket blocked, environment clean, no source writeback and cleanup confirmed');
 result.ok=true;
}catch(e){result.ok=false;result.error=e.stack;process.exitCode=1;}finally{
 if(approval&&approval.exitCode===null)approval.kill();await d?.abort();fs.mkdirSync(out,{recursive:true});fs.writeFileSync(path.join(out,'result.json'),JSON.stringify(result,null,2));console.log(JSON.stringify({out,...result}));
}})();
