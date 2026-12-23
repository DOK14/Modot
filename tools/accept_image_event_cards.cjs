const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {execFileSync} = require("node:child_process");
const {createHash} = require("node:crypto");

module.exports = async ({win, js, wait, click, request, out, passed, setFixture, zoomOnly=false}) => {
  const api = (route, body) => body === undefined ? js(`window.workbench.request({path:${JSON.stringify(route)}})`) : request(route,body);
  const post = async (route, body) => {
    const reply = await api(route,body);
    assert.equal(reply.status,200,JSON.stringify(reply.body));
    return reply.body;
  };
  const workspace = path.join(out,"layout");
  fs.mkdirSync(workspace);
  const makeImage = (file,color) => execFileSync(process.env.HARNESS_PYTHON,["-c",
    "from PIL import Image,ImageDraw; import sys; im=Image.new('RGB',(400,210),'#f4f6f9'); d=ImageDraw.Draw(im); d.rectangle((0,0,399,32),fill='#273447'); d.text((13,10),'HARNESS / LAYOUT CHECK',fill='white'); d.rounded_rectangle((12,45,105,198),8,fill='#dfe6ef'); d.rounded_rectangle((118,45,388,114),8,fill=sys.argv[2]); d.rounded_rectangle((118,128,388,198),8,fill='white'); d.text((131,151),'Delivery sidebar - fixture',fill='#273447'); im.save(sys.argv[1])",file,color],{windowsHide:true});
  const screenshot = path.join(workspace,"layout.png");
  makeImage(screenshot,"orange");
  makeImage(path.join(workspace,"narrow.png"),"blue");
  fs.writeFileSync(path.join(workspace,"broken.png"),fs.readFileSync(screenshot).subarray(0,-12));
  fs.writeFileSync(path.join(workspace,"oversize.png"),Buffer.alloc(2*1024*1024+1));
  const initial = "WIDTH = 60\n";
  fs.writeFileSync(path.join(workspace,"layout.py"),initial);
  fs.writeFileSync(path.join(workspace,"notes.txt"),"Check narrow layout first.\n");
  for(const args of [["init","-b","agent/image-case"],["add","."],
    ["-c","user.name=Harness","-c","user.email=fixture@example.invalid","commit","-m","Layout fixture"]]) {
    execFileSync(process.env.HARNESS_GIT,args,{cwd:workspace,windowsHide:true});
  }
  const project = await post("/api/v2/projects",{name:"图片动作验收项目"});
  const resources = `/api/v2/projects/${project.id}/resources`;
  const resource = await post(resources,{path:workspace,kind:"code"});
  const permission = resources+`/${resource.id}/permission`;
  await post(permission,{permission:"read",write:true,confirm:true});
  const base = "/api/v2/conversations/threads";
  const thread = await post(base,{title:"图片动作验收 · 同轮读图与改代码",projectId:project.id});
  const root = `${base}/${thread.id}`;
  const noVision = await post(base,{title:"图片动作验收 · 模型不支持视觉",projectId:project.id});
  await post(`${base}/${noVision.id}/scope`,{projectId:project.id,resourceIds:[resource.id]});
  const attachment = await post(root+"/attachments",{name:"attached.png",data:fs.readFileSync(screenshot).toString("base64")});
  await post(root+"/scope",{projectId:project.id,resourceIds:[resource.id]});
  const requests = new Map();
  const imageCounts = new Map();
  const followup = process.env.HARNESS_TEST_IMAGE_EVENT_FOLLOWUP === "1";
  const prompts = ["图片验收一：读取文字、查看布局，再修改代码。","图片验收二：并发查看两张图和同一张图的重复读取。",
    "图片验收三：验证损坏图和过大图。","图片验收四：验证不支持视觉时的提示。","图片验收五：读取附件并生成可审查的图片成果。",
    "图片验收六：裁剪附件里的橙色块，缩放为 40×20 并导出 JPEG。"];
  const read = (name,rid=resource.id)=>["read_project_resource",{resource_id:rid,path:name}];
  const batch = (res,content,calls) => {
    const tool_calls = calls.map(([name,args],index)=>({index,id:`image-fixture-${index}`,type:"function",function:{name,arguments:JSON.stringify(args)}}));
    res.writeHead(200,{"Content-Type":"text/event-stream"});
    res.end(`data: ${JSON.stringify({choices:[{delta:{content,tool_calls},finish_reason:tool_calls.length?"tool_calls":"stop"}]})}\n\ndata: [DONE]\n\n`);
  };
  setFixture((body,res)=>{
    const prompt = [...body.messages].reverse().find(m=>m.role==="user"&&typeof m.content==="string"&&prompts.some(p=>m.content.includes(p)));
    if(!prompt)return false;
    const round = prompts.findIndex(p=>prompt.content.includes(p));
    const step = requests.get(round)||0;
    requests.set(round,step+1);
    imageCounts.set(round,Math.max(imageCounts.get(round)||0,body.messages.flatMap(m=>Array.isArray(m.content)?m.content:[]).filter(p=>p.type==="image_url").length));
    if(round===3&&imageCounts.get(round)){
      res.writeHead(400,{"Content-Type":"application/json"});
      res.end(JSON.stringify({error:{code:"image_not_supported",message:"This model does not support image input"}}));
      return true;
    }
    if (step > 0) {
      const content = `图片验收回执 ${round+1}。`;
      if (body.stream) {
        batch(res, content, []);
      } else {
        res.writeHead(200, {"Content-Type": "application/json"});
        res.end(JSON.stringify({choices: [{message: {role: "assistant", content}, finish_reason: "stop"}]}));
      }
      return true;
    }
    const calls = [
      [read("notes.txt"),read("layout.png"),["write_project_file",{resource_id:resource.id,relative_path:"layout.py",expected_revision:createHash("sha256").update(initial).digest("hex"),text:"WIDTH = 72\n"}]],
      [read("layout.png"),read("layout.png"),["inspect_code",{resource_id:resource.id,relative_path:"narrow.png"}]],
      [read("broken.png"),read("oversize.png")], [read("layout.png")],
      [read("attached.png",attachment.id),["publish_artifact",{source_attachment_id:attachment.id,title:"布局图成果"}]],
      [["transform_image",{source_attachment_id:attachment.id,crop:[145,60,260,105],width:40,height:20,format:"jpeg",title:"橙色布局块"}]],
    ];
    batch(res,"我会核对这一组图片和对应的项目资料。",calls[round]);
    return true;
  });
  const cards = '[data-event-card="imageView"]';
  const select = async id=>{
    const group = `document.querySelector('[data-project-group="${project.id}"] .sidebar-project-toggle')`;
    await wait(`!!${group}`);
    await js(`if (${group}.getAttribute('aria-expanded') === 'false') ${group}.click()`);
    const selector = `[data-conversation-id="${id}"] > button`;
    await wait(`!!document.querySelector(${JSON.stringify(selector)})`);
    await js(`document.querySelector(${JSON.stringify(selector)}).click()`);
  };
  const send = async (round,id=thread.id)=>{
    await post(`${base}/${id}/send`,{crew:"l0",text:prompts[round]});
    const expected=round===3?"模型接口拒收图片输入":`图片验收回执 ${round+1}。`;
    await wait(`document.querySelector('#feed').textContent.includes(${JSON.stringify(expected)})`,45000);
    await wait(`(async()=>{const r=await window.workbench.request({path:${JSON.stringify(base)}});return !r.body.threads.find(t=>t.id===${JSON.stringify(id)}).runtime?.active})()`);
  };
  const revealImage = async card => {
    // A completed turn folds its tool cards. Open the owning process before using its thumbnail.
    await js(`(()=>{const card=${card}; for(let el=card?.parentElement;el;el=el.parentElement){
      if(el.matches('details[data-expanded=false]')) el.querySelector(':scope > summary')?.click();
    } card?.scrollIntoView({block:'center'});})()`);
  };
  const openImage = async card => {
    await revealImage(card);
    const button = `(${card})?.querySelector('button.conversation-image-zoom')`;
    await wait(`(${button})?.getClientRects().length && !(${button}).closest('[inert]')`);
    assert.equal(await js(`(${button}).getAttribute('aria-label')`), '放大 layout.png');
    await js(`(${button}).click()`);
    await wait("!!document.querySelector('dialog[aria-label=大图预览][open] img')");
  };
  const actionList = async ()=>(await api(root+"/evidence")).body.actions;
  const journal = path.join(process.env.HARNESS_DATA,"runs",thread.id,"events.jsonl");
  const eventRows = () => fs.readFileSync(journal,"utf8").trim().split(/\r?\n/).map(line=>JSON.parse(line));
  const shot = async name=>fs.writeFileSync(path.join(out,name),(await win.webContents.capturePage()).toPNG());
  try {
    await select(thread.id);
    await send(0);
    assert.equal(fs.readFileSync(path.join(workspace,"layout.py"),"utf8"),"WIDTH = 72\n");
    assert.equal(imageCounts.get(0),1);
    const card = `document.querySelector(${JSON.stringify(cards)})`;
    await wait(`!!${card}`);
    await wait(`!!(${card})?.closest('.conversation-process')`);
    await revealImage(card);
    await wait(`!!${card}.querySelector('img') && ${card}.textContent.includes('已交给模型')`);
    assert.equal(await js(`${card}.closest('.tool-step-batch')`),null);
    assert.equal(await js(`document.querySelectorAll(${JSON.stringify(cards)}).length`),1);
    const original = (await actionList()).find(a=>a.tool==="read_project_resource"&&a.state==="completed"&&(a.summary||"").includes("图片"));
    const action = original?.id || (await api(root+"/evidence?tool=read_project_resource")).body.actions[0].id;
    const preview = root+`/evidence/${action}/image`;
    const before = (await api(preview+"?full=1")).body;
    assert.equal(before.name,"layout.png");
    assert.equal((await api(preview+"?meta=1")).body.dataUrl,undefined);
    makeImage(screenshot,"green");
    assert.equal((await api(preview+"?full=1")).body.dataUrl,before.dataUrl);
    assert.doesNotMatch((await api(root+`/evidence/${action}/output?format=readable`)).body.text,/base64|data_url/);
    await shot("01-image-card.png");
    await openImage(card);
    assert.equal(await js("document.querySelector('dialog[aria-label=大图预览][open] img').src"),before.dataUrl);
    await shot("02-image-zoom.png");
    await post(permission,{permission:"none",confirm:true});
    assert.equal((await api(preview+"?full=1")).status,403);
    await wait(`!${card}.querySelector('img') && !document.querySelector('dialog[aria-label=大图预览][open]')`);
    await post(permission,{permission:"read",write:true,confirm:true});
    passed.push("real model image delivery, independent timeline card, mixed tools, immutable full preview after disk replacement, zoom and immediate API revocation");
    if(zoomOnly)return;
    await send(1);
    assert.equal(await js(`document.querySelectorAll(${JSON.stringify(cards)}).length`),4);
    assert.equal(imageCounts.get(1),4);
    await send(2);
    assert.equal(imageCounts.get(2),4);
    await select(noVision.id);
    await send(3,noVision.id);
    assert.equal(imageCounts.get(3),1);
    assert.doesNotMatch(await js(`document.querySelector(${JSON.stringify(cards)}).textContent`),/已交给模型/);
    await select(thread.id);
    await send(4);
    const allCards = await js(`document.querySelectorAll(${JSON.stringify(cards)}).length`);
    assert.equal(allCards,7);
    const artifactCard = `document.querySelector('[data-event-card="imageArtifact"]')`;
    await wait(`!!${artifactCard}`);
    await js(`${artifactCard}.scrollIntoView({block:'center'})`);
    await wait(`!!${artifactCard}.querySelector('img')`);
    await click("查看成果版本");
    await wait("document.querySelector('.artifact-pane')?.textContent.includes('布局图成果')");
    await new Promise(resolve=>{win.webContents.once("did-finish-load",resolve);win.webContents.reload();});
    await wait(`document.querySelectorAll(${JSON.stringify(cards)}).length===${allCards}`);
    const artifact = (await api(root+"/artifacts")).body.artifacts.find(a=>a.title==="布局图成果");
    assert.ok(artifact?.versions[0].source.actionId);
    const artifactPreview = root+`/evidence/${artifact.versions[0].source.actionId}/image`;
    await post(root+`/artifacts/${artifact.id}/permission`,{permission:"none",confirm:true});
    assert.equal((await api(artifactPreview)).status,403);
    await post(root+`/artifacts/${artifact.id}/permission`,{permission:"read",confirm:true});
    await click("外观");
    await wait("!!document.querySelector('.settings-dialog [aria-label=主题]')");
    await js("(()=>{const e=document.querySelector('.settings-dialog [aria-label=主题]');e.value='dark';e.dispatchEvent(new Event('change',{bubbles:true}));})()");
    await wait("document.documentElement.dataset.theme==='dark'");
    await click("关闭");
    const [width,height]=win.getContentSize();
    win.setContentSize(710,660);
    await js(`${card}.scrollIntoView({block:'center'})`);
    await wait(`!!${card}.querySelector('img')`);
    assert.ok(await js(`${card}.querySelector('img').getBoundingClientRect().right <= innerWidth`));
    await shot("03-image-card-dark-narrow.png");
    win.setContentSize(width,height);
    passed.push("parallel and repeated reads, invalid and unsupported images, real published attachment with pinned artifact navigation and revocation, dark/narrow rendering, and reload without duplicates");
    const issues = [];
    const check = async (name, test) => {
      try { await test(); passed.push(name); }
      catch (error) { issues.push(`${name}\n${error.stack}`); }
    };
    if (followup) {
      await check("real isolated crop and resize preserves source pixels, provenance and a pinned JPEG review card", async()=>{
        await send(5);
        const transform = (await actionList()).find(a=>a.tool==="transform_image");
        assert.equal(transform?.state,"completed",JSON.stringify(transform));
        const transformed = (await api(root+"/artifacts")).body.artifacts.find(a=>a.title==="橙色布局块");
        const result = transformed?.versions[0];
        assert.equal(result?.mime,"image/jpeg");
        assert.equal(result.source.actionId,transform.id);
        assert.deepEqual([result.inputResource.id,result.inputResource.width,result.inputResource.height],[attachment.id,400,210]);
        assert.deepEqual(result.operation.crop,[145,60,260,105]);
        const previewPath = root+`/evidence/${transform.id}/image`;
        const cropped = (await api(previewPath+"?full=1")).body;
        assert.equal(cropped.versionId,result.id);
        const output = path.join(out,"04-cropped-resized.jpg");
        fs.writeFileSync(output,Buffer.from(cropped.dataUrl.split(",")[1],"base64"));
        const observed = JSON.parse(execFileSync(process.env.HARNESS_PYTHON,["-c",
          "from PIL import Image; import sys,json; im=Image.open(sys.argv[1]); print(json.dumps([im.format,list(im.size),list(im.getpixel((20,10)))]))",output],{encoding:"utf8",windowsHide:true}));
        assert.deepEqual(observed.slice(0,2),["JPEG",[40,20]]);
        assert.ok(observed[2][0]>240 && observed[2][1]>145 && observed[2][1]<185 && observed[2][2]<25,observed[2]);
        const transformCard = `Array.from(document.querySelectorAll('[data-event-card="imageArtifact"]')).at(-1)`;
        await wait(`document.querySelectorAll('[data-event-card="imageArtifact"]').length===2`);
        await js(`(${transformCard}).scrollIntoView({block:'center'})`);
        await wait(`(${transformCard})?.querySelector('img')?.alt==='橙色布局块'`);
        await shot("05-transform-card.png");
        await js(`Array.from((${transformCard}).querySelectorAll('button')).find(b=>b.textContent==='查看成果版本').click()`);
        await wait("document.querySelector('.artifact-pane')?.textContent.includes('40×20')");
      });
      await check("removing an attachment in Electron clears both previews and denies historical originals while preserving the published artifact", async()=>{
        const attachedCard = `Array.from(document.querySelectorAll(${JSON.stringify(cards)})).at(-1)`;
        const attachmentAction = eventRows().find(a=>a.impact?.imageView?.source?.resourceId===attachment.id)?.action_id;
        assert.ok(attachmentAction);
        await js(`(${attachedCard}).scrollIntoView({block:'center'})`);
        await wait(`(${attachedCard})?.querySelector('img')?.alt==='attached.png'`);
        await click("添加到消息");
        const existing = 'section[aria-label="已有附件"] button[title="attached.png"]';
        await wait(`!!document.querySelector(${JSON.stringify(existing)})`);
        await js(`document.querySelector(${JSON.stringify(existing)}).click()`);
        const draftTile = '[data-attachment-id="' + attachment.id + '"]:has(.attachment-remove)';
        await wait(`!!document.querySelector(${JSON.stringify(draftTile + ' .attachment-thumbnail')})`);
        await js(`document.querySelector(${JSON.stringify(draftTile + ' .attachment-thumbnail')}).click()`);
        const previewDialog = 'dialog[aria-label="attached.png"][open]';
        await wait(`!!document.querySelector(${JSON.stringify(previewDialog + ' img')})`);
        await post(root+"/attachments",{remove:attachment.id});
        assert.ok(!(await api(root+"/attachments")).body.attachments.some(a=>a.id===attachment.id));
        assert.equal((await api(root+"/attachments",{preview:attachment.id})).status,404);
        assert.equal((await api(root+`/evidence/${attachmentAction}/image?full=1`)).status,403);
        assert.equal((await api(artifactPreview+"?full=1")).status,200);
        const reloaded = new Promise(resolve=>win.webContents.once("did-finish-load",resolve));
        win.webContents.reload();
        await reloaded;
        await wait(`!document.querySelector(${JSON.stringify(previewDialog + ' img')})`);
        await wait(`!!(${attachedCard})`);
        await wait(`!(${attachedCard})?.querySelector('img')`);
      });
      await check("history back/forward shows one pinned image card and its delivery receipt when the log is split between pages", async()=>{
        const rows = eventRows();
        const confirmation = rows.findIndex(row=>row.act==="image"&&row.action_id===action);
        assert.ok(confirmation>0);
        // Add history ballast after the real turns so the older-page boundary lands on the real confirmation.
        const count = 700-(rows.length-confirmation);
        assert.ok(count>500);
        const tail = Array.from({length:count},(_,index)=>({act:index%2?"say":"user",text:`历史分页验收补齐 ${index+1}`,
          role:index%2?"executor":"user",run_id:(Math.floor(index/2)+1).toString(16).padStart(32,"e"),seq:rows.at(-1).seq+index+1,at:Date.now()/1000}));
        fs.appendFileSync(journal,tail.map(row=>JSON.stringify(row)).join("\n")+"\n");
        const reload = new Promise(resolve=>win.webContents.once("did-finish-load",resolve));
        win.webContents.reload();await reload;
        await wait(`document.querySelector('#feed')?.textContent.includes('历史分页验收补齐 ${count}')`);
        assert.equal(await js(`document.querySelectorAll(${JSON.stringify(cards)}).length`),0);
        const scrollHistory=require("./scroll_history_electron.cjs");
        await scrollHistory(js,`!!document.querySelector(${JSON.stringify(cards)})`);
        const originalCard = `document.querySelector(${JSON.stringify(cards)})`;
        await wait(`!!${originalCard}`);
        assert.equal(await js(`document.querySelectorAll(${JSON.stringify(cards)}).length`),1);
        await js(`${originalCard}.scrollIntoView({block:'center'})`);
        await wait(`!!${originalCard}.querySelector('img')`);
        await openImage(originalCard);
        assert.equal(await js("document.querySelector('dialog[aria-label=大图预览][open] img').src"),before.dataUrl);
        await click("关闭大图");
        const delivered = await js(`${originalCard}.textContent.includes('已交给模型')`);
        await shot("06-paged-history.png");
        await scrollHistory(js,`document.querySelector('#feed')?.textContent.includes('历史分页验收补齐 ${count}')`,"newer");
        await wait(`document.querySelector('#feed')?.textContent.includes('历史分页验收补齐 ${count}')`);
        assert.ok(delivered,"older card lost the actual model-delivery confirmation at the page boundary");
      });
    }
    fs.writeFileSync(path.join(out,"cases.json"),JSON.stringify({thread:thread.id,prompts,workspace},null,2));
    const settings = {HARNESS_DATA:"%~dp0data",HARNESS_USER_DATA:"%~dp0profile",HARNESS_MODELS:"%~dp0models.json",
      HARNESS_CREDS:"%~dp0no-credentials",HARNESS_HOOKS:"%~dp0no-user-hooks.json",HARNESS_HABITS:"%~dp0owned-habits.md",
      HARNESS_HABITS_INDEX:"%~dp0owned-habits-index.json",HARNESS_PORT:"18984",HARNESS_START_HIDDEN:"",HARNESS_COMPILED_CORE:"",
      HARNESS_API_KEY:"",HARNESS_MODEL:"",HARNESS_BASE_URL:"",HARNESS_PYTHON:process.env.HARNESS_PYTHON,HARNESS_GIT:process.env.HARNESS_GIT};
    fs.writeFileSync(path.join(out,"Open-Harness-Image-Cases.bat"),["@echo off","setlocal DisableDelayedExpansion",
      ...Object.entries(settings).map(([key,value])=>`set "${key}=${value}"`),
      `call "${path.resolve(__dirname,"../desktop/start.bat")}"`,""].join("\r\n"));
    if (issues.length) throw Error(issues.join("\n\n"));
  } finally {setFixture(null);}
};
