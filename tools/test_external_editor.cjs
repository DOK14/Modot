const assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path'),Module=require('node:module'),{EventEmitter}=require('node:events');
const root=fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(),'modot-editor-'))),spawned=[],responses=[];
const file=path.resolve(__dirname,'../desktop/external-editor.cjs'),box=new Module(file,module);
box.filename=file;box.paths=Module._nodeModulePaths(path.dirname(file));
box.require=name=>name==='node:child_process'?{spawn:(exe,args,options)=>{spawned.push({exe,args,options});const c=new EventEmitter();c.unref=()=>{};queueMicrotask(()=>c.emit('spawn'));return c;}}:require(name);
box._compile(fs.readFileSync(file,'utf8'),file);
const factory=()=>box.exports({app:{getPath:()=>root},getWindow:()=>null,dialog:{showOpenDialog:async()=>{assert.ok(responses.length);return responses.shift();}}});
(async()=>{
 const api=factory();responses.push({canceled:true,filePaths:[]});assert.equal(await api.selected(),null);assert.equal(spawned.length,0);
 const vs=path.join(root,'devenv.exe');fs.writeFileSync(vs,'fixture');responses.push({canceled:false,filePaths:[vs]});assert.equal(await api.selected(),vs);
 assert.equal(await factory().selected(),vs,'choice survives module/app restart');
 const target=path.join(root,'a & b.py');await api.open(vs,target,12,root);
 assert.deepEqual(spawned[0].args,['/Edit',target]);assert.equal(spawned[0].options.shell,false);assert.equal(spawned[0].options.windowsHide,true);
 responses.push({canceled:true,filePaths:[]});assert.equal(await api.choose(),null);assert.equal(await factory().selected(),vs);
 const code=path.join(root,'Code.exe');fs.writeFileSync(code,'fixture');responses.push({canceled:false,filePaths:[code]});await api.choose();await api.open(code,target,12,root);
 assert.deepEqual(spawned[1].args,['--goto',target+':12']);
 fs.unlinkSync(code);responses.push({canceled:true,filePaths:[]});assert.equal(await api.selected(),null,'removed program offers selection; never a protocol fallback');
 fs.writeFileSync(path.join(root,'external-editor.json'),'invalid');await assert.rejects(()=>api.selected(),/重新选择/);
 responses.push({canceled:false,filePaths:[vs]});await api.choose();assert.equal(await api.selected(),vs);
 // Simulate macOS .app bundle picking & launching (embedded VS Code CLI + generic open -a fallback)
 const origPlatform=Object.getOwnPropertyDescriptor(process,'platform');
 Object.defineProperty(process,'platform',{value:'darwin',configurable:true});
 try{
  const vsApp=path.join(root,'Visual Studio Code.app');
  const vsCli=path.join(vsApp,'Contents','Resources','app','bin','code');
  fs.mkdirSync(path.dirname(vsCli),{recursive:true});
  fs.writeFileSync(path.join(vsApp,'Contents','Info.plist'),'<plist/>');
  fs.writeFileSync(vsCli,'#!/bin/sh');
  const realVsApp=fs.realpathSync(vsApp);
  responses.push({canceled:false,filePaths:[vsApp]});
  assert.equal(await api.choose(),realVsApp);
  await api.open(realVsApp,target,42,root);
  assert.equal(spawned[2].exe,path.join(realVsApp,'Contents','Resources','app','bin','code'));
  assert.deepEqual(spawned[2].args,['--goto',target+':42']);
  const zedApp=path.join(root,'Zed.app');
  fs.mkdirSync(path.join(zedApp,'Contents'),{recursive:true});
  fs.writeFileSync(path.join(zedApp,'Contents','Info.plist'),'<plist/>');
  const realZedApp=fs.realpathSync(zedApp);
  responses.push({canceled:false,filePaths:[zedApp]});
  assert.equal(await api.choose(),realZedApp);
  await api.open(realZedApp,target,7,root);
  assert.equal(spawned[3].exe,'/usr/bin/open');
  assert.deepEqual(spawned[3].args,['-a',realZedApp,target]);
  const badDir=path.join(root,'NotAnApp.app');
  fs.mkdirSync(badDir,{recursive:true});
  responses.push({canceled:false,filePaths:[badDir]});
  await assert.rejects(()=>api.choose(),/请选择可用的应用程序/);
 }finally{
  Object.defineProperty(process,'platform',origPlatform);
 }
 console.log('PASS external editor: explicit choice, persistence, cancellation, safe arguments, missing/corrupt selection, macOS .app bundles');
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(()=>{
 const resolved=fs.realpathSync(root),base=fs.realpathSync(os.tmpdir());assert.equal(path.dirname(resolved),base);assert.ok(path.basename(resolved).startsWith('modot-editor-'));fs.rmSync(resolved,{recursive:true,force:true});
});
