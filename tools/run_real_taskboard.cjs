// Keep the Windows GUI process attached and capture its actual exit/diagnostics.
const cp=require('node:child_process'),path=require('node:path'),fs=require('node:fs');
if(!process.env.HARNESS_ELECTRON||!process.env.HARNESS_TEST_ROOT)throw Error('Explicit Electron and acceptance root required');
const prefix=path.join(process.env.HARNESS_TEST_ROOT,'taskboard-driver-'+Date.now());
const stdout=fs.openSync(prefix+'.out','w'),stderr=fs.openSync(prefix+'.err','w');
const env={...process.env};delete env.ELECTRON_RUN_AS_NODE;
const child=cp.spawn(env.HARNESS_ELECTRON,['tools/accept_real_taskboard.cjs'],{cwd:path.resolve(__dirname,'..'),env,windowsHide:true,stdio:['ignore',stdout,stderr]});
fs.closeSync(stdout);fs.closeSync(stderr);
console.log(JSON.stringify({driver:prefix,pid:child.pid}));
child.on('error',error=>{console.log(error.message);process.exitCode=1;});
child.on('exit',code=>{console.log(JSON.stringify({exitCode:code,driver:prefix}));process.exitCode=code===0?0:1;});
