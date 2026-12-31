// Real bridge transport with a local HTTP server; only Electron view setup is stubbed.
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),http=require('node:http'),assert=require('node:assert/strict');
const file=path.resolve(__dirname,'../desktop/bridge-v2.cjs'),mod={exports:{}};
const { EventEmitter } = require("node:events");
const { pathToFileURL } = require("node:url");
const handlers = new Map();
const app = Object.assign(new EventEmitter(), {isPackaged: false, getPath: () => __dirname});
const fakeElectron={ipcMain:{handle(name, handler){handlers.set(name, handler);}},dialog:{},shell:{},app};
const profile = fs.mkdtempSync(path.join(require("node:os").tmpdir(), "bridge-shutdown-"));
const desktop = path.join(profile, "桌面 Modot #1", "desktop");
const load=name=>name==='electron'?fakeElectron:name.startsWith('./')?()=>({command(){}}):require(name);
vm.runInNewContext('(function(require,module,exports,__dirname){'+fs.readFileSync(file,'utf8')+'\n})',{URL,Buffer,process,setTimeout,clearTimeout})(load,mod,mod.exports,desktop);
let quitting=false,calls=[],mode='ok';
const server=http.createServer((req,res)=>{calls.push(req.url);if(mode==='close'){req.socket.destroy();return;}if(mode==='close-during-quit'){quitting=true;req.socket.destroy();return;}res.end(JSON.stringify({ok:true}));});
(async()=>{try{await new Promise(r=>server.listen(0,'127.0.0.1',r));
 const url = pathToFileURL(path.join(desktop, "renderer-v2/dist/index.html")).href;
 const frame = {url: url + "?port=" + server.address().port};
 const sender = {mainFrame: frame};
 const bridge=mod.exports({getWindow:()=>({webContents: sender}),port:server.address().port,readToken:()=>'owned-fixture',root:profile,isQuitting:()=>quitting});
 const fromPage = (event) => handlers.get("workbench:request")(event, {path: "/api/v2/bootstrap"});
 const event = {sender, senderFrame: frame};
 assert.equal((await fromPage(event)).status, 200);
 const received = calls.length;
 assert.throws(() => fromPage({...event, senderFrame: {...frame}}), /Invalid sender/);
 assert.throws(() => fromPage({...event, sender: {...sender}}), /Invalid sender/);
 const invalidOrigins = [
   "https://example.invalid/",
   "file://remote.invalid/index.html",
   url + ".other",
   ...(process.platform === "win32" ? [] : [url.replace("index.html","INDEX.html")]),
 ];
 for (const other of invalidOrigins) {
   frame.url = other;
   assert.throws(() => fromPage(event), /Invalid renderer origin/);
 }
 assert.equal(calls.length, received);
 if (process.platform === "win32") {
   frame.url = url.replace("index.html","INDEX.html");
   assert.equal((await fromPage(event)).status, 200);
 }
 assert.equal((await bridge.request({path:'/api/v2/bootstrap'})).status,200);
 quitting=true;const before=calls.length;assert.equal((await bridge.request({path:'/api/v2/bootstrap'})).status,503);assert.equal(calls.length,before);
 assert.equal((await bridge.request({path:'/api/v2/lifecycle',method:'POST',body:{confirm:true}})).status,200);assert.equal(calls.at(-1),'/api/v2/lifecycle');
 quitting=false;mode='close-during-quit';assert.equal((await bridge.request({path:'/api/v2/bootstrap'})).status,503);
 quitting=false;mode='close';await assert.rejects(bridge.request({path:'/api/v2/bootstrap'}),e=>e.code==='ECONNRESET');
 console.log(JSON.stringify({ok:true,cases:['renderer URL and frame identity','healthy request','stop new polling during quit','allow lifecycle cleanup','inflight close during quit','normal disconnect still rejects']}));
 }catch(e){console.log(JSON.stringify({ok:false,error:e.stack}));process.exitCode=1;}finally{
   app.emit("will-quit");
   server.close();
   fs.rmSync(profile, {recursive: true, force: true});
 }})();
