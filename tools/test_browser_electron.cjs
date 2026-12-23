// Opt-in external HTTPS browsing test. No provider or desktop input.
const {app,BrowserWindow}=require('electron'),fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
if(!process.env.HARNESS_TEST_ROOT)throw Error('Explicit acceptance root required');
const out=path.join(process.env.HARNESS_TEST_ROOT,'browser-'+Date.now());fs.mkdirSync(out);
app.setPath('userData',path.join(out,'profile'));app.commandLine.appendSwitch('no-proxy-server');
const passed=[],records=[];let window;
const address=new URL(process.env.HARNESS_TEST_BROWSER_HTTPS||'https://example.com/');
assert.equal(address.protocol,'https:');
const pageTitle=process.env.HARNESS_TEST_BROWSER_TITLE||'Example Domain';
const http=require('node:http');
const page=http.createServer((req,res)=>{res.writeHead(200,{'Content-Type':'text/html'});res.end('<title>Local build</title><p>Preview ready</p>');});
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
app.whenReady().then(async()=>{
  try{
    window=new BrowserWindow({show:false,width:1000,height:760,webPreferences:{sandbox:true,contextIsolation:true,nodeIntegration:false}});
    await window.loadURL('data:text/html,<p>Browser host</p>');
    const browser=require('../desktop/browser-view.cjs')({getWindow:()=>window,record:r=>records.push(r)});
    let state=await browser.command({operation:'open',url:address.href});const id=state.id;
    const command=(operation,body={})=>browser.command({operation,id,...body});
    const wait=async(test)=>{const deadline=Date.now()+25000;while(Date.now()<deadline){state=await command('state');if(test(state))return;await sleep(100);}throw Error('Browser did not reach expected state: '+JSON.stringify(state));};
    await command('bounds',{x:100,y:120,width:800,height:580,visible:true});
    await wait(s=>!s.loading&&s.title.includes(pageTitle));
    const view=window.contentView.children.find(v=>v.webContents?.getURL()===address.href);assert.ok(view);
    const contents=view.webContents;
    assert.equal(await contents.executeJavaScript('typeof window.workbench'),'undefined');
    assert.equal(await contents.executeJavaScript('typeof require'),'undefined');
    assert.equal(window.isVisible(),false);assert.equal(contents.getLastWebPreferences().sandbox,true);
    passed.push('Actual HTTPS page loads in hidden sandboxed native view without tool bridge or Node');
    const quote=await command('quote');assert.ok(quote.text.length>0);assert.equal(quote.url,address.href);
    assert.equal(quote.text,await contents.executeJavaScript("document.body.innerText.slice(0,12000)"));
    assert.ok(records.some(r=>r.operation==='quote'&&r.text===quote.text));
    const next=new URL(address);next.searchParams.set('harness-browser','two');
    await command('navigate',{url:next.href});await wait(s=>!s.loading&&s.canBack);
    await command('back');await wait(s=>s.url===address.href&&!s.loading&&s.canForward);
    await command('forward');await wait(s=>s.url.includes('harness-browser=two')&&!s.loading);
    await command('refresh');await wait(s=>!s.loading);
    passed.push('Actual URL navigation, back, forward, refresh and source-bound page quote work');
    await assert.rejects(command('navigate',{url:'file:///C:/Windows/win.ini'}));
    await assert.rejects(command('navigate',{url:'javascript:alert(1)'}));
    await assert.rejects(command('navigate',{url:'http://user:password@example.invalid/'}));
    await assert.rejects(command('navigate',{url:'ws://localhost:8080/'}));
    await new Promise(resolve=>page.listen(0,'127.0.0.1',resolve));
    const url='http://127.0.0.1:'+page.address().port+'/';
    await command('navigate',{url});await wait(s=>!s.loading&&s.title==='Local build');
    assert.match((await command('quote')).text,/Preview ready/);
    passed.push('Typed HTTP page loads from a local development server; credentials and non-page schemes are rejected');
    await contents.executeJavaScript("(()=>{const a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['blocked file']));a.download='blocked.txt';a.click();})()",true);
    await wait(s=>s.notice.includes('未保存'));
    assert.ok(records.some(r=>r.operation==='download-blocked'));
    passed.push('Unsafe navigation is rejected; unsupported external download reports an explicit unsaved result');
    await window.webContents.reload();await sleep(200);await assert.rejects(command('quote'));
    passed.push('Parent reload closes the browser and its old instance cannot quote another page');
    fs.writeFileSync(path.join(out,'result.json'),JSON.stringify({passed,records,error:null},null,2));console.log(JSON.stringify({out,passed,error:null}));
  }catch(error){fs.writeFileSync(path.join(out,'result.json'),JSON.stringify({passed,records,error:error.stack},null,2));console.log(JSON.stringify({out,passed,error:error.stack}));process.exitCode=1;}
  finally{if(page.listening)page.close();if(window&&!window.isDestroyed())window.destroy();app.quit();}
});
setTimeout(()=>{process.exitCode=1;app.quit();},90000).unref();
