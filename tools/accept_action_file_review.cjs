const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

module.exports = async ({ win, js, wait, request, passed, out, setFixture }) => {
  const get = route => js("window.workbench.request({path:"+JSON.stringify(route)+"})");
  const post = async (route, body) => {
    const result = await request(route, body);
    assert.equal(result.status, 200, JSON.stringify(result.body));
    return result.body;
  };
  const base = "/api/v2/conversations/threads";
  const code = path.join(out, "shipping");
  const quote = "shipping/rules/quote.py";
  const second = "tests/shipping/quote.py";
  const long = "docs/shipping/remote-area-shipping-rate-exceptions-and-verification-guide.txt";
  const original = "BASE_FEE = 8\n";
  const edited = "BASE_FEE = 12\n";
  for (const [name,text] of Object.entries({
    [quote]:original, [second]:"assert True\n", [long]:"Old delivery guide.\n",
    "apply_rules.py":[
      "from pathlib import Path",
      "Path("+JSON.stringify(quote)+").write_bytes("+JSON.stringify(edited)+".encode('utf-8'))",
      "Path('shipping/rules/remote.py').write_bytes(b'REMOTE_FEE = 4\\n')",
      "Path("+JSON.stringify(second)+").write_text('assert 12 > 8\\n', encoding='utf-8')",
      "Path("+JSON.stringify(long)+").unlink()",
      "print('Shipping rules and tests updated')",
    ].join("\n"),
  })) {
    const target = path.join(code,name);
    fs.mkdirSync(path.dirname(target),{recursive:true});
    fs.writeFileSync(target,text);
  }
  for(const args of [["init","-b","agent/review-graph"],["add","."],
    ["-c","user.name=Harness Demo","-c","user.email=demo@example.invalid","commit","-m","Demo baseline"]])
    execFileSync(process.env.HARNESS_GIT,args,{cwd:code,windowsHide:true});
  const project = await post("/api/v2/projects",{name:"调用审查验收 · 运费规则"});
  const resources = "/api/v2/projects/"+project.id+"/resources";
  const resource = await post(resources,{path:code,kind:"code"});
  const permission = resources+"/"+resource.id+"/permission";
  await post(permission,{permission:"read",write:true,execute:true,confirm:true});
  const actors = {};
  for(const [key,title] of Object.entries({
    MULTI:"多文件分支 · 更新运费规则", READ:"只读 · 核对报价规则", CONFLICT:"版本冲突 · 拒绝覆盖",
  })){
    const thread = await post(base,{title,projectId:project.id});
    const route = base+"/"+thread.id;
    await post(route+"/scope",{projectId:project.id,resourceIds:[resource.id]});
    actors[key]={id:thread.id,route,title,step:0,receipts:[]};
  }
  const input = {resource_id:resource.id};
  const inspect = ["inspect_code",{...input,relative_path:quote}];
  const hash = text=>createHash("sha256").update(text).digest("hex");
  const write = (text,expected)=>["write_project_file",{...input,relative_path:quote,text,expected_revision:expected}];
  const prompts = {
    MULTI:"运行运费规则更新脚本，核对规则、测试和旧说明的变更。",
    READ:"读取当前报价规则，保持文件原样。",
    CONFLICT:"尝试用旧报价版本覆盖基础运费，检查系统是否拒绝。",
  };
  setFixture((body,res,tool)=>{
    const user = [...body.messages].reverse().find(message=>message.role==="user")?.content;
    const key = typeof user==="string"&&Object.keys(prompts).find(key=>user.includes(prompts[key]));
    if(!key)return false;
    const actor=actors[key],step=actor.step++;
    const last=body.messages.at(-1);
    const result=last?.role==="tool"?JSON.parse(last.content):null;
    if(result)actor.receipts.push(result);
    let action;
    if(key==="MULTI") action=[inspect,["run_project_check",{...input,argv:[process.env.HARNESS_PYTHON,"apply_rules.py"],
      expected_revision:result?.projectRevision}],write("BASE_FEE = 12\nREMOTE_FEE = 4\n",hash(edited)),
      ["list_plugins",{}]][step];
    if(key==="READ"&&step===0)action=inspect;
    if(key==="CONFLICT")action=[write("BASE_FEE = 9\n",hash(original)),inspect][step];
    if(action)tool(res,...action,"graph-"+key+"-"+step);
    else {
      const message={MULTI:"更新脚本已结束。审查里可按目录查看运行期间观察到的变化，随后单独写入了偏远附加费。",
        READ:"已读取报价规则，基础运费为 12，偏远地区附加费为 4。",
        CONFLICT:"旧版本写入已被拒绝。重新读取后确认基础运费仍为 12，偏远地区附加费仍为 4。"}[key];
      res.writeHead(200,{"Content-Type":"text/event-stream"});
      res.end("data: "+JSON.stringify({choices:[{delta:{content:message},finish_reason:"stop"}]})+"\n\ndata: [DONE]\n\n");
    }
    return true;
  });
  const select = async key=>{
    const selector='[data-conversation-id="'+actors[key].id+'"] > button';
    await wait("!!document.querySelector("+JSON.stringify(selector)+")");
    await js("document.querySelector("+JSON.stringify(selector)+").click()");
    await wait("document.querySelector("+JSON.stringify(selector)+").getAttribute('aria-current')==='page'");
  };
  const run = async key=>{
    const actor=actors[key];
    await select(key);
    await post(actor.route+"/send",{crew:"l0",text:prompts[key]});
    await wait("window.workbench.request({path:"+JSON.stringify(base)+"}).then(r=>r.body.threads.find(t=>t.id==="+JSON.stringify(actor.id)+")?.runtime?.state==='completed')",55000);
    const page=await get(actor.route+"/evidence?order=asc");
    assert.equal(page.status,200,JSON.stringify(page.body));
    actor.actions=page.body.actions;
  };
  const button = (label,root="document")=>js("Array.from("+root+".querySelectorAll('button')).find(b=>!b.closest('[hidden]')&&(b.textContent.trim()==="+
    JSON.stringify(label)+"||b.getAttribute('aria-label')==="+JSON.stringify(label)+")).click()");
  const close = ()=>button("关闭证据审查");
  const panel = "document.querySelector('.evidence-inspector')";
  const theme = async value=>{
    await js("document.querySelector('.application-settings-trigger').click()");
    await wait("!!document.querySelector('.settings-dialog [aria-label=主题]')");
    await js("(()=>{const s=document.querySelector('.settings-dialog [aria-label=主题]');s.value="+JSON.stringify(value)+";s.dispatchEvent(new Event('change',{bubbles:true}));})()");
    await wait("document.documentElement.dataset.theme==="+JSON.stringify(value));
    await button("返回","document.querySelector('.settings-dialog')");
  };
  const inspectAction = async action=>{
    const selector='[data-evidence-action="'+action.id+'"]';
    await require('./open_timeline_evidence.cjs')(js,wait);
    await button("全部步骤",panel);
    await wait("!!document.querySelector("+JSON.stringify(selector)+")");
    await js("document.querySelector("+JSON.stringify(selector)+").click()");
    await wait("!!document.querySelector('.action-file-source')");
  };
  const count = async n=>wait("document.querySelectorAll('.action-file-lines [marker-end]').length==="+n);
  const snapshot = async name=>{
    await js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
    fs.writeFileSync(path.join(out,name),(await win.webContents.capturePage()).toPNG());
  };

  try{
    await theme("dark");
    await run("MULTI");
    const multi = actors.MULTI.actions.find(action=>action.tool==="run_project_check");
    const writeAction = actors.MULTI.actions.find(action=>action.tool==="write_project_file");
    const noFile = actors.MULTI.actions.find(action=>action.tool==="list_plugins");
    assert.equal(actors.MULTI.receipts.length,4);
    assert.ok(actors.MULTI.receipts.slice(0,3).every(receipt=>receipt.ok),JSON.stringify(actors.MULTI.receipts));
    assert.equal(fs.readFileSync(path.join(code,quote),"utf8"),"BASE_FEE = 12\nREMOTE_FEE = 4\n");
    await inspectAction(multi);
    await count(4);
    assert.equal(await js("document.querySelectorAll('[data-review-edge=observed]').length"),4);
    assert.ok(await js("Array.from(document.querySelectorAll('.action-file-tree button')).filter(b=>b.textContent==='quote.py').length===2"));
    assert.ok(await js("!document.querySelector('.evidence-inspector progress,.evidence-detail-card pre')"));
    const darkColor=await js("getComputedStyle(document.querySelector('.action-file-source')).color");
    await snapshot("01-multiple-files.png");
    await js("document.querySelector('.action-file-folder button[title=\"shipping/rules/\"]').focus()");
    assert.ok(await js("document.activeElement.matches('.action-file-folder button')&&document.activeElement.tabIndex===0"));
    await js("document.activeElement.click()");
    await wait("!!document.querySelector('[data-review-edge=folder] button[aria-expanded=false]')");
    await count(3);
    await js("document.querySelector('[data-review-edge=folder] button').click()");
    await count(4);
    await button("查看保留差异 "+quote,panel);
    await wait("!!document.querySelector('.code-review-drawer:not([hidden]) .source-code-reader')&&document.querySelector('.code-review-drawer:not([hidden])').innerText.includes('BASE_FEE = 12')");
    assert.ok(await js("!document.querySelector('.code-review-drawer:not([hidden])').innerText.includes('REMOTE_FEE = 4')"));
    await button("收起代码审查");
    await inspectAction(writeAction);
    await count(1);
    assert.ok(await js("!!document.querySelector('[data-review-edge=modified]')"));
    await button("查看本轮调用",panel);
    await wait("document.querySelectorAll('.evidence-inspector [data-evidence-action]').length>=4");
    assert.deepEqual(await js("Array.from(document.querySelectorAll('.evidence-inspector [data-evidence-action]')).map(b=>b.dataset.evidenceAction)"),
      actors.MULTI.actions.map(action=>action.id));
    assert.ok(await js("Array.from(document.querySelectorAll('.evidence-inspector [data-evidence-action]')).some(b=>b.textContent.includes("+JSON.stringify(quote)+"))"));
    await js("document.querySelector('[data-evidence-action=\""+noFile.id+"\"]').click()");
    await wait("document.querySelector('.action-file-review')?.textContent.includes('未记录具体文件')");
    await count(0);
    await close();
    await button("查看代码改动");
    await js("(()=>{const select=document.querySelector('.code-review-drawer:not([hidden]) [aria-label=代码审查范围]');select.value='run';select.dispatchEvent(new Event('change',{bubbles:true}));})()");
    await wait("!!document.querySelector('.code-review-drawer:not([hidden]) [aria-label="+JSON.stringify("文件操作 "+quote)+"]')");
    await js("document.querySelector('.code-review-drawer:not([hidden]) [aria-label="+JSON.stringify("文件操作 "+quote)+"]').click()");
    await js("document.querySelector('.review-file-options[open] details > summary').click()");
    await wait("document.querySelector('.review-file-options[open] details')?.innerText.includes('运行项目检查')");
    assert.ok(await js("!document.querySelector('.code-review-drawer:not([hidden])').innerText.includes('核对来源操作')"));
    await button("收起代码审查");
    passed.push("action review: observed branches, verified write, folder focus and toggle, retained diff and per-file provenance");

    await run("READ");
    await inspectAction(actors.READ.actions.find(action=>action.tool==="inspect_code"));
    await count(1);
    await button("查看读取记录 "+quote,panel);
    await wait("document.querySelector('[aria-label=\"保留的读取记录\"]')?.innerText.includes('REMOTE_FEE = 4')");
    await snapshot("02-read-only.png");
    await close();
    await run("CONFLICT");
    assert.equal(actors.CONFLICT.receipts[0].code,"revision_conflict");
    assert.ok(actors.CONFLICT.receipts[1].text.includes("REMOTE_FEE = 4"));
    assert.equal(fs.readFileSync(path.join(code,quote),"utf8"),"BASE_FEE = 12\nREMOTE_FEE = 4\n");
    await inspectAction(actors.CONFLICT.actions.find(action=>action.tool==="write_project_file"));
    await count(1);
    assert.ok(await js("!!document.querySelector('[data-review-edge=conflict]')&&!document.querySelector('[data-review-edge=conflict] button')"));
    await snapshot("03-conflict.png");
    passed.push("action review: real read receipt and revision conflict without a write or fake diff");

    await theme("light");
    assert.notEqual(await js("getComputedStyle(document.querySelector('.action-file-source')).color"),darkColor);
    win.setContentSize(470,740);
    win.webContents.setZoomFactor(1.6);
    await count(1);
    await wait("document.querySelector('.action-file-source').getBoundingClientRect().bottom < document.querySelector('.action-file-tree').getBoundingClientRect().top");
    assert.ok(await js("document.querySelector('.evidence-inspector').scrollWidth<=document.querySelector('.evidence-inspector').clientWidth"));
    await snapshot("04-narrow-light.png");
    const revoke = await post(permission,{permission:"none",confirm:true});
    assert.ok(revoke);
    await wait("document.querySelector('.action-file-review')?.textContent.includes('已不在读取范围内')");
    await count(0);
    assert.ok(await js("!document.querySelector('.evidence-detail-card').innerText.includes('quote.py')"));
    const conflict = actors.CONFLICT.actions.find(action=>action.tool==="write_project_file");
    assert.equal((await get(actors.CONFLICT.route+"/evidence/"+conflict.id+"/output")).status,403);
    await post(permission,{permission:"read",write:true,execute:true,confirm:true});
    await count(1);
    passed.push("action review: light and dark themes, narrow layout and revoked file edges, path and raw output");
    win.webContents.setZoomFactor(1);
    await theme("dark");
    fs.writeFileSync(path.join(out,"cases.json"),JSON.stringify(Object.fromEntries(
      Object.entries(actors).map(([key,actor])=>[key,{id:actor.id,title:actor.title,actions:actor.actions.map(({id,tool,state})=>({id,tool,state}))}])
    ),null,2));
  }finally{
    setFixture(null);
  }
};
