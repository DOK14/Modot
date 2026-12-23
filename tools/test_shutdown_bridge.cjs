// Real bridge transport with a local HTTP server; only Electron view setup is stubbed.
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),http=require('node:http'),assert=require('node:assert/strict');
const file=path.resolve(__dirname,'../desktop/bridge-v2.cjs'),mod={exports:{}};
const fakeElectron={ipcMain:{handle(){}},dialog:{},shell:{},app:{isPackaged:false,getPath:()=>__dirname}};
const load=name=>name==='electron'?fakeElectron:name.startsWith('./')?()=>({command(){}}):require(name);
vm.runInNewContext('(function(require,module,exports,__dirname){'+fs.readFileSync(file,'utf8')+'\n})',{URL,Buffer,process,setTimeout,clearTimeout})(load,mod,mod.exports,path.dirname(file));
let quitting=false,calls=[],mode='ok';
const server=http.createServer((req,res)=>{calls.push(req.url);if(mode==='close'){req.socket.destroy();return;}if(mode==='close-during-quit'){quitting=true;req.socket.destroy();return;}res.end(JSON.stringify({ok:true}));});
(async()=>{try{await new Promise(r=>server.listen(0,'127.0.0.1',r));const bridge=mod.exports({getWindow:()=>null,port:server.address().port,readToken:()=>'owned-fixture',root:__dirname,isQuitting:()=>quitting});
 assert.equal((await bridge.request({path:'/api/v2/bootstrap'})).status,200);
 quitting=true;const before=calls.length;assert.equal((await bridge.request({path:'/api/v2/bootstrap'})).status,503);assert.equal(calls.length,before);
 assert.equal((await bridge.request({path:'/api/v2/lifecycle',method:'POST',body:{confirm:true}})).status,200);assert.equal(calls.at(-1),'/api/v2/lifecycle');
 quitting=false;mode='close-during-quit';assert.equal((await bridge.request({path:'/api/v2/bootstrap'})).status,503);
 quitting=false;mode='close';await assert.rejects(bridge.request({path:'/api/v2/bootstrap'}),e=>e.code==='ECONNRESET');
 console.log(JSON.stringify({ok:true,cases:['healthy request','stop new polling during quit','allow lifecycle cleanup','inflight close during quit','normal disconnect still rejects']}));
 }catch(e){console.log(JSON.stringify({ok:false,error:e.stack}));process.exitCode=1;}finally{server.close();}})();
