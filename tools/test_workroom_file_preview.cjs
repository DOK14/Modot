// Exercise the workroom file tree, renderer and local backend in a hidden, fresh Electron profile.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const crypto = require("node:crypto");
const { execFileSync } = require("node:child_process");
const { Driver, wait } = require("./electron_cdp.cjs");

const desktop = path.resolve(__dirname, "../desktop");
const out = fs.mkdtempSync(path.join(process.env.MODOT_PREVIEW_CASES || os.tmpdir(), "binary-preview-"));
const fixture = path.join(out, "project");
const packaged = process.env.HARNESS_PACKAGED_EXE;
const driver = new Driver({
  exe: packaged || process.env.HARNESS_ELECTRON || require(path.join(desktop, "node_modules/electron")),
  entry: packaged ? undefined : desktop,
  out: path.join(out, "electron"),
  env: {
    HARNESS_DATA: path.join(out, "data"),
    ...(!packaged && Object.fromEntries(["HARNESS_PYTHON", "HARNESS_GIT", "PYTHONPATH"]
      .filter(k => process.env[k]).map(k => [k,process.env[k]]))),
    PYTHONUTF8:"1",
  },
});
const checks = [];
const q = JSON.stringify;
const js = expr => driver.evaluate(expr);
const fileRow = name => ".file-row[title=" + q(name) + "]";
const reader = ".workroom-file-page";
const get = (sel, expr) => js("document.querySelector(" + q(sel) + ")?." + expr);
const text = sel => get(sel, "textContent");
const editor = "document.querySelector('.workroom-text-editor .cm-content')?.cmTile?.root?.view";
async function click(sel) {
  await wait(() => get(sel, "getClientRects().length"), 12000);
  await get(sel, "click()");
}
async function api(route, body, status=200) {
  const r = await driver.request(route, body);
  assert.equal(r.status, status, route.split("?")[0] + " " + (r.body?.code || ""));
  return r.body;
}
async function test(name, fn) {
  try { const detail = await fn(); checks.push({name,passed:true,detail}); }
  catch (e) { checks.push({name,passed:false,error:e.message}); throw e; }
}
const bytes = Buffer.alloc(2*1024*1024 + 2053, 65);
Buffer.from([0,1,2,3,65,66,67,68]).copy(bytes);
function fixtures() {
  fs.mkdirSync(fixture);
  fs.copyFileSync(process.env.MODOT_PREVIEW_IMAGE || path.join(desktop,"icons","modot.png"),path.join(fixture,"real-asset.bin"));
  fs.copyFileSync(path.join(desktop,"icons","modot.ico"),path.join(fixture,"icon.ico"));
  fs.writeFileSync(path.join(fixture,"raw.dat"),bytes);
  fs.writeFileSync(path.join(fixture,"small.bin"),Buffer.concat([Buffer.alloc(75000,65),Buffer.from([0])]));
  fs.writeFileSync(path.join(fixture,"bad.png"),Buffer.from("89504e470d0a1a0a00010203","hex"));
  fs.writeFileSync(path.join(fixture,"limit.png"),fs.readFileSync(path.join(fixture,"bad.png")));
  fs.truncateSync(path.join(fixture,"limit.png"),32*1024*1024+1);
  fs.writeFileSync(path.join(fixture,"doc.pdf"),"%PDF-1.7\nSome printable bytes\n");
  fs.writeFileSync(path.join(fixture,"wide.txt"), Buffer.from("\ufeff中文","utf16le"));
  fs.writeFileSync(path.join(fixture,"large.txt"),"中文🙂".repeat(240000));
  fs.writeFileSync(path.join(fixture,"source.js"),"const value = 1;\n");
  const make = [
    "from PIL import Image",
    "from pathlib import Path",
    "import sys",
    "d=Path(sys.argv[1]); im=Image.new('RGB',(32,18),(11,91,201))",
    "for ext in ('png','jpg','bmp','webp','tiff'): im.save(d/('swatch.'+ext))",
    "im.save(d/'anim.gif',save_all=True,append_images=[Image.new('RGB',im.size,(3,5,8))],duration=80,loop=0)",
  ].join("\n");
  execFileSync(process.env.MODOT_FIXTURE_PYTHON || process.env.HARNESS_PYTHON || "python",["-B","-c",make,fixture],{windowsHide:true});
}
async function run() {
  fixtures();
  await driver.start();
  await js("window.workbench.displayLanguage('zh-CN')");
  const health = await api("/api/health?full=1");
  assert.equal(fs.realpathSync(health.paths.data),fs.realpathSync(packaged ? path.join(driver.profile,"data") : path.join(out,"data")));
  if (packaged) {
    const resources = path.resolve(path.dirname(packaged),process.platform === "darwin" ? "../Resources" : "resources");
    assert.equal(fs.realpathSync(health.paths.app),fs.realpathSync(path.join(resources,"app.asar.unpacked","backend")));
  }
  const project = await api("/api/v2/projects",{name:"二进制预览"});
  const resources = "/api/v2/projects/"+project.id+"/resources";
  const res = await api(resources,{kind:"code",path:fixture});
  await api(resources+"/"+res.id+"/permission",{permission:"read",execute:false,write:false,confirm:true});
  const th = await api("/api/v2/conversations/threads",{title:"预览",projectId:project.id});
  await api("/api/v2/conversations/threads/"+th.id+"/scope",{projectId:project.id,resourceIds:[res.id]});
  await driver.page.call("Page.reload");
  const row = '[data-conversation-id="' + th.id + '"] > button';
  const toggle = '.sidebar-project-toggle[aria-label="二进制预览"][aria-expanded=false]';
  await wait(async () => await get(row, "getClientRects().length") || await get(toggle, "getClientRects().length"));
  if (!(await get(row, "getClientRects().length"))) await click(toggle);
  await click(row);
  await wait(async () => (await text(".conversation-header"))?.includes("预览"));
  await click(".surface-navigation [aria-label='工作间']");
  await wait(() => get(fileRow("raw.dat"),"getClientRects().length"));
  const scope = await api("/api/v2/workroom?conversationId="+th.id);
  const binding = await api("/api/v2/workroom/open",{conversationId:th.id,resourceId:res.id,scopeRevision:scope.scopeRevision});
  const route = name => "/api/v2/workspaces/"+binding.workspaceId+"/file?path="+encodeURIComponent(name);
  const image = reader+" img";
  const hex = reader+" .workroom-binary-bytes";
  async function openImage(name) {
    await click(fileRow(name));
    await wait(() => js("(()=>{const i=document.querySelector("+q(image)+");return i?.alt==="+q(name)+" && i.complete && i.naturalWidth>0})()"),10000);
    assert.ok(!(await get(".workroom-save","getClientRects().length")));
    return text(reader+" footer");
  }
  await test("Actual project asset, identified from its bytes with no image extension",async()=>{
    const meta = await openImage("real-asset.bin");
    assert.match(meta,/PNG/);
    const len=fs.statSync(path.join(fixture,"real-asset.bin")).size;
    const size=await js("(()=>{const i=document.querySelector("+q(image)+");return [i.naturalWidth,i.naturalHeight]})()");
    const bounds=await js("(()=>{const i=document.querySelector("+q(image)+"),r=i.getBoundingClientRect(),p=i.parentElement.getBoundingClientRect();return [r.width,r.height,p.width,p.height]})()");
    assert.ok(bounds[0]>0 && bounds[1]>0 && bounds[0]<=bounds[2]+1 && bounds[1]<=bounds[3]+1,String(bounds));
    return {bytes:len,display:size,meta};
  });
  for(const [name,format] of [["swatch.png","PNG"],["swatch.jpg","JPEG"],["swatch.bmp","BMP"],["swatch.webp","WEBP"],["swatch.tiff","TIFF"],["icon.ico","ICO"],["anim.gif","GIF"]]) {
    await test("Decode "+format+" from the tree",async()=>{
      const meta=await openImage(name); assert.ok(meta.includes(format),meta);
      if(name!=="icon.ico") assert.ok(meta.includes("32 × 18"), meta);
      if(name==="anim.gif") assert.ok(meta.includes("首帧"));
      if(name==="swatch.png") {
        const pixel=await js("(()=>{const c=document.createElement('canvas');const g=c.getContext('2d');g.drawImage(document.querySelector("+q(image)+"),0,0);return Array.from(g.getImageData(0,0,1,1).data)})()");
        assert.deepEqual(pixel,[11,91,201,255]);
      }
      return meta;
    });
  }
  await test("Image, original file bytes, and return to the same image",async()=>{
    await driver.click("查看字节"); await wait(async()=> (await text(hex))?.startsWith("00000000  47 49 46"));
    await driver.click("返回图片"); await wait(()=>get(image,"naturalWidth"));
    assert.equal(await get(image,"alt"),"anim.gif");
  });
  await test("Multi-megabyte binary pages, printable second page, back navigation",async()=>{
    await click(fileRow("raw.dat"));
    await wait(async()=> (await text(hex))?.startsWith("00000000  00 01 02 03 41 42 43 44"));
    const first=await text(hex); assert.equal(first.split("\n").length,64);
    await click(reader+" [data-file-next]");
    await wait(async()=> (await text(hex))?.startsWith("00000400  41 41"));
    await click(reader+" [data-file-previous]"); await wait(async()=> (await text(hex))===first);
  });
  await test("Same-length external edit invalidates previous pages and restart reads new bytes",async()=>{
    const f=path.join(fixture,"raw.dat");const old=fs.statSync(f);bytes[0]=7;fs.writeFileSync(f,bytes);fs.utimesSync(f,old.atime,old.mtime);
    await click(reader+" [data-file-next]");await wait(()=>get(reader+' [role="alert"]',"textContent"));assert.ok(!(await text(hex)));
    await driver.click("从头读取"); await wait(async()=> (await text(hex))?.startsWith("00000000  07 01 02"));
  });
  for (const [name, hint, prefix] of [["bad.png","无法解码","89 50 4e"],["limit.png","超出预览","89 50 4e"],["doc.pdf","","25 50 44 46"],["wide.txt","","ff fe"],["small.bin","","41 41"]]) {
    await test("Read bytes of "+name,async()=>{
      await click(fileRow(name));
      await wait(async()=> (await text(".editor-toolbar > span"))===name && (await text(hex))?.startsWith("00000000  "+prefix));
      if(hint) assert.ok((await text(reader)).includes(hint));
    });
  }
  await test("Existing large UTF-8 reader pages preserve full code points",async()=>{
    await click(fileRow("large.txt"));
    const first=await api(route("large.txt")+"&view=page");
    await wait(async()=> (await text(reader+" pre"))===first.text);
    await click(reader+" [data-file-next]");
    const next=await api(route("large.txt")+"&view=page&after="+first.nextOffset+"&revision="+first.revision);
    await wait(async()=> (await text(reader+" pre"))===next.text);
    assert.ok(!(first.text+next.text).includes("\ufffd"));
  });
  await test("Switching through a preview preserves a text draft; no workspace or chat write",async()=>{
    await click(fileRow("source.js"));await wait(()=>js(editor+"?.state.doc.length"));
    await js("(()=>{const v="+editor+";v.dispatch({changes:{from:0,insert:'// draft\\n'}})})()");
    await openImage("swatch.png");await click(fileRow("source.js"));
    await wait(()=>js(editor+"?.state.doc.toString().startsWith('// draft')"));
    assert.equal(fs.readFileSync(path.join(fixture,"source.js"),"utf8"),"const value = 1;\n");
    assert.ok(!(await js("Object.values(localStorage).some(v=>v.includes('data:image/png;base64,'))")));
    const linked=await api("/api/v2/workroom/linked-file?conversationId="+th.id+"&path=swatch.png");assert.equal(linked.mode,"binary");
  });
  await test("Binary saves and paths outside workspace rejected, file remains identical",async()=>{
    const f=path.join(fixture,"swatch.png"), before=fs.readFileSync(f);
    const rev=crypto.createHash("sha256").update(before).digest("hex");
    const saved=await api(route("swatch.png"),{path:"swatch.png",text:"replacement",expectedRevision:rev},415);assert.equal(saved.code,"binary");
    assert.deepEqual(fs.readFileSync(f),before);
    const denials=[];
    for(const p of ["../external.bin",".git/config"]) {
      let result;
      try { result=await driver.request(route(p)+"&view=bytes"); }
      catch(error) {
        assert.match(error.message,/API route not exposed/);denials.push("desktop route rejected");continue;
      }
      assert.equal(result.status,403);assert.equal(result.body.code,"invalid_path");denials.push(result.body.code);
    }
    return denials;
  });
  await test("Disk changes to binary while an unsaved draft is open",async()=>{
    const f=path.join(fixture,"source.js"), replacement=fs.readFileSync(path.join(fixture,"swatch.png"));
    fs.writeFileSync(f,replacement);
    await wait(async()=> (await text(".editor-toolbar"))?.includes("现有草稿已保留"),16000);
    assert.ok(await js(editor+"?.state.doc.toString().startsWith('// draft')"));
    assert.deepEqual(fs.readFileSync(f),replacement);
  });
}
run().catch(e=>{process.exitCode=1; console.error(e.stack);}).finally(async()=>{
  await driver.close();
  fs.writeFileSync(path.join(out,"result.json"),JSON.stringify({packaged:!!packaged,passed:checks.filter(x=>x.passed).length,checks,ok:!process.exitCode},null,2));
  console.log(out);
});
