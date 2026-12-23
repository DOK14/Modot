// Pointer regressions must exercise CodeMirror's painted selection and the language plugin in Electron.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { Driver, wait, sleep } = require('./electron_cdp.cjs');

const desk = path.resolve(__dirname, '../desktop');
const out = fs.mkdtempSync(path.join(process.env.MODOT_LANGUAGE_CASES || os.tmpdir(), 'editor-pointer-'));
const file = 'caller.mjs';
const source = 'import { scaleValue } from "./math.mjs";\n\nconst note = "          PICK_THIS          ";\nconst result = scaleValue(3);\nconst library = [3].map(scaleValue);\n';
const doc = 'Double an input before formatting.';
const route = '/api/v2/plugins/applications/code-workroom/languages/typescript';
const view = "document.querySelector('.workroom-text-editor .cm-content')?.cmTile?.root?.view";
const results = [];
let driver;
async function check(name, test) {
  try { results.push({ name, passed:true, detail:await test() }); }
  catch (error) { results.push({ name, passed:false, error:error.message }); }
}
async function run() {
  const packaged = process.env.HARNESS_PACKAGED_EXE;
  driver = new Driver({
    exe: packaged || require(path.join(desk,'node_modules/electron')),
    entry: packaged ? undefined : desk,
    out: path.join(out,'electron'),
    env: {
      HARNESS_DATA:path.join(out,'data'),
      ...Object.fromEntries(['HARNESS_PYTHON','HARNESS_GIT','PYTHONPATH'].filter(k=>process.env[k]).map(k=>[k,process.env[k]])),
      PYTHONUTF8:'1', PYTHONDONTWRITEBYTECODE:'1'
    }
  });
  await driver.start();
  const js=expr=>driver.evaluate(expr);
  const page=(name,params)=>driver.page.call(name,params);
  const api=async(url,body)=>{const response=await driver.request(url,body);assert.equal(response.status,200,url);return response.body;};
  const click=async(selector)=>{
    const el='document.querySelector('+JSON.stringify(selector)+')';
    await wait(()=>js('!!'+el+'?.getClientRects().length'),10000);
    await js(el+'.click()');
  };
  const mouse=(type,point,extra={})=>page('Input.dispatchMouseEvent',{type,x:point.x,y:point.y,...extra});
  const coords=(pos)=>js('(()=>{const r='+view+'.coordsAtPos('+pos+');return {x:r.left,y:(r.top+r.bottom)/2};})()');
  const selected=()=>js('(()=>{const v='+view+', r=v.state.selection.main;return v.state.sliceDoc(r.from,r.to)})()');
  const setPlugin=async action=>{
    const state=await api(route);
    await js('window.workbench.language('+JSON.stringify({op:'change',language:'typescript',action,revision:state.revision})+')');
    assert.equal((await api(route)).enabled, action!=='disable');
  };
  const p=await api('/api/v2/projects',{name:'Editor pointer',createFolder:true}), root=p.resources[p.folderResourceId].path;
  assert.ok(!path.relative(out,root).startsWith('..'));
  fs.writeFileSync(path.join(root,file),source);
  fs.writeFileSync(path.join(root,'math.mjs'),'/** '+doc+'\n * @param {number} value\n */\nexport function scaleValue(value) { return value * 2; }\n');
  const thread=await api('/api/v2/conversations/threads',{title:'Pointer',projectId:p.id});
  await api('/api/v2/conversations/threads/'+thread.id+'/scope',{projectId:p.id,resourceIds:[p.folderResourceId]});
  await setPlugin('install');
  await js("localStorage.setItem('workbench-v2-conversation-selected',"+JSON.stringify(JSON.stringify(thread.id))+");true");
  await page('Page.reload');
  await page('Emulation.setDeviceMetricsOverride',{width:1250,height:830,deviceScaleFactor:1,mobile:false});
  await page('Emulation.setFocusEmulationEnabled',{enabled:true});
  await click(".surface-navigation [aria-label='工作间']");
  await click('.file-row[title="caller.mjs"]');
  await wait(()=>js(view+'?.state.doc.toString()==='+JSON.stringify(source)),10000);
  const first=source.indexOf('PICK_THIS')-2, last=first+'  PICK_THIS  '.length;
  // Sample identical blank glyph cells inside and outside the range, on the same active line.
  async function sample(points) {
    const png=(await page('Page.captureScreenshot',{format:'png',fromSurface:true})).data;
    return js('('+ (async function(image,points){
      const raw=Uint8Array.from(atob(image),x=>x.charCodeAt(0));
      const bitmap=await createImageBitmap(new Blob([raw],{type:'image/png'}));
      const canvas=document.createElement('canvas');canvas.width=bitmap.width;canvas.height=bitmap.height;
      const ctx=canvas.getContext('2d');ctx.drawImage(bitmap,0,0);bitmap.close();
      return points.map(p=>[...ctx.getImageData(Math.floor(p.x*canvas.width/innerWidth),Math.floor(p.y*canvas.height/innerHeight),1,1).data].slice(0,3));
    }).toString()+')('+JSON.stringify(png)+','+JSON.stringify(points)+')');
  }
  for(const theme of ['dark','light']){
    await check(theme+' character drag has a visible, range-sized fill',async()=>{
      await page('Emulation.setEmulatedMedia',{features:[{name:'prefers-color-scheme',value:theme}]});
      await wait(()=>js("document.querySelector('.workbench')?.dataset.theme==='"+theme+"'"),5000);
      const start=await coords(first), end=await coords(last);
      await mouse('mouseMoved',start);await mouse('mousePressed',start,{button:'left',buttons:1,clickCount:1});
      await mouse('mouseMoved',end,{button:'left',buttons:1});await mouse('mouseReleased',end,{button:'left',clickCount:1});
      assert.equal(await selected(),source.slice(first,last));
      await sleep(120);
      const colors=await sample([await coords(first+1),await coords(first-2)]);
      assert.ok(Math.max(...colors[0].map((c,i)=>Math.abs(c-colors[1][i])))>=32,'Selected and unselected pixels: '+JSON.stringify(colors));
      return colors;
    });
  }
  await check('line-number click selects that source line',async()=>{
    const point=await js("(()=>{const g=[...document.querySelectorAll('.cm-lineNumbers .cm-gutterElement')].find(x=>x.textContent==='4').getBoundingClientRect();return {x:(g.left+g.right)/2,y:(g.top+g.bottom)/2}})()");
    await mouse('mousePressed',point,{button:'left',buttons:1,clickCount:1});
    await mouse('mouseReleased',point,{button:'left',clickCount:1});
    assert.equal((await selected()).replace(/\n$/,''),source.split('\n')[3]);return 4;
  });
  const tooltip=()=>js("document.querySelector('.cm-tooltip-hover')?.textContent || ''");
  async function hover(pos,pattern){
    await mouse('mouseMoved',{x:12,y:60});await wait(async()=>!(await tooltip()),5000);
    await mouse('mouseMoved',await coords(pos));
    return wait(async()=>{const value=await tooltip();return pattern.test(value)&&value;},7000);
  }
  await check('hover on an imported .mjs function includes its signature and JSDoc',async()=>{
    const text=await hover(source.indexOf('scaleValue(3)')+3,/Double an input before formatting/);
    assert.match(text,/scaleValue/);assert.match(text,/number/);return text;
  });
  await check('hover on a library method resolves its actual signature',async()=>{
    const text=await hover(source.indexOf('.map(')+2,/\bmap\b/);assert.match(text,/callbackfn/);return text.slice(0,180);
  });
  await check('disabling the plugin removes symbol hover and preserves the editor',async()=>{
    await setPlugin('disable');await wait(async()=>!(await tooltip()),5000);
    await mouse('mouseMoved',await coords(source.indexOf('scaleValue(3)')+3));await sleep(600);
    assert.equal(await tooltip(),'');assert.equal(await js(view+'.state.doc.toString()'),source);return true;
  });
}
(async()=>{try{await run();}catch(error){results.push({name:'setup',passed:false,error:error.stack});}
finally{if(driver)await driver.abort();}
const report={passed:results.length>0&&results.every(x=>x.passed),checks:results};
fs.writeFileSync(path.join(out,'result.json'),JSON.stringify(report,null,2));console.log(JSON.stringify(results));console.log(path.join(out,'result.json'));
if(!report.passed)process.exitCode=1;})();
