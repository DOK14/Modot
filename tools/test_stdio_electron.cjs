// Reproduce the actual Electron console call site after its launcher's pipe closes.
// Child errors are captured to an owned result file, never a native modal.
const fs=require('node:fs'),path=require('node:path'),cp=require('node:child_process'),assert=require('node:assert/strict');
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
if(process.argv.includes('--child')){
 const {app,dialog}=require('electron'),vm=require('node:vm'),{createRequire}=require('node:module');
 const out=process.env.STDIO_TEST_OUT;
 let finished=false;
 const finish=(error,kind)=>{if(finished)return;finished=true;fs.writeFileSync(path.join(out,'result.json'),JSON.stringify({ok:!error,code:error?.code,message:error?.message,kind}));app.exit(error?1:0);};
 dialog.showErrorBox=(title,message)=>finish(Object.assign(Error(message),{code:'NATIVE_ERROR_DIALOG'}),'native-dialog');
 process.on('uncaughtException',error=>finish(error,'uncaughtException'));
 const main=path.resolve(__dirname,'../desktop/main.js'),source=fs.readFileSync(main,'utf8'),req=createRequire(main);
 // Execute the actual production installation statement, when present, and log call site.
 if(source.includes("require('./stdio-guard.cjs')()"))req('./stdio-guard.cjs')();
 const log=source.match(/^function log\(\.\.\.a\) \{.*\}$/m)?.[0];assert.ok(log,'production log seam');
 vm.runInThisContext(log,{filename:main});
 app.whenReady().then(async()=>{fs.writeFileSync(path.join(out,'ready'),'ready');while(!fs.existsSync(path.join(out,'go')))await sleep(10);
   if(process.env.STDIO_TEST_CHANNEL==='unexpected')process.nextTick(()=>process.stdout.emit('error',Object.assign(Error('owned non-pipe error'),{code:'EACCES'})));
   else{global.log('owned backend log after launcher exit');console.error('owned stderr after launcher exit');Promise.reject(Error('owned rejection logged by Electron default handler'));}
   setTimeout(()=>finish(),200);
 });
}else{
 const root=process.env.HARNESS_TEST_ROOT,exe=process.env.HARNESS_ELECTRON;if(!root||!exe)throw Error('test root and Electron required');
 const out=path.join(root,'stdio-'+Date.now()),results=[];fs.mkdirSync(out,{recursive:true});
 (async()=>{try{for(const channel of ['healthy','stdout','stderr','unexpected']){
   const folder=path.join(out,channel);fs.mkdirSync(folder);const env={...process.env,STDIO_TEST_OUT:folder,STDIO_TEST_CHANNEL:channel};delete env.ELECTRON_RUN_AS_NODE;
   const child=cp.spawn(exe,[__filename,'--child'],{env,windowsHide:true,stdio:['ignore','pipe','pipe']});
   child.stdout.resume();child.stderr.resume();const ended=new Promise(resolve=>child.once('exit',(code)=>resolve(code)));
   const until=Date.now()+10000;while(!fs.existsSync(path.join(folder,'ready'))){if(child.exitCode!==null)throw Error('child exited before ready');if(Date.now()>until){child.kill();throw Error('ready timeout');}await sleep(10);}
   if(channel==='stdout')child.stdout.destroy();if(channel==='stderr')child.stderr.destroy();await sleep(40);fs.writeFileSync(path.join(folder,'go'),'go');
   const code=await Promise.race([ended,sleep(5000).then(()=>{child.kill();throw Error('exit timeout');})]);const result=JSON.parse(fs.readFileSync(path.join(folder,'result.json')));results.push({channel,exitCode:code,...result});
   if(channel==='unexpected')assert.equal(result.code,'EACCES');else assert.ok(result.ok,JSON.stringify(result));
 }console.log(JSON.stringify({out,ok:true,results}));}catch(e){console.log(JSON.stringify({out,ok:false,error:e.message,results}));process.exitCode=1;}finally{fs.writeFileSync(path.join(out,'result.json'),JSON.stringify({results},null,2));}})();
}
