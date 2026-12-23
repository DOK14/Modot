// Real hidden Electron -> IPC -> Python -> local provider fixture. No desktop input.
const { app, BrowserWindow, ipcMain, dialog, shell } = require("electron");
const {githubFixture, acceptGithubOAuth} = require("./accept_github_oauth.cjs");
const githubOAuth = process.env.HARNESS_TEST_GITHUB_OAUTH === "1" ? githubFixture() : null;
const {githubDeviceFixture,githubDeviceAcceptance} = require('./accept_github_device.cjs');
const githubDeviceLive = process.env.HARNESS_TEST_GITHUB_DEVICE_LIVE === '1';
const githubDevice = process.env.HARNESS_TEST_GITHUB_DEVICE === '1' || githubDeviceLive
  ? githubDeviceFixture({live:githubDeviceLive}) : null;
if (githubDevice || githubOAuth) shell.openExternal = (githubDevice || githubOAuth).open;
let heldAttachmentCommit = null;
function holdAttachmentCommit(name) {
  let release, committed;
  const fault = {
    name,
    gate: new Promise(resolve => { release = resolve; }),
    committed: new Promise(resolve => { committed = resolve; }),
    commit(result) { committed(result); },
    release() { heldAttachmentCommit = null; release(); },
  };
  heldAttachmentCommit = fault;
  return fault;
}
let loseCorrectionReply = false;
let loseDeliveryReply = false;
let lostRemovalReplies = 0, lostRemovalId = null;
let delayedSend = null;
let heldScope = null;
function holdScope(path, observed, method = "GET") {
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  heldScope = { path, gate, observed, method };
  return () => {
    heldScope = null;
    release();
  };
}
const registerIpc = ipcMain.handle.bind(ipcMain);
ipcMain.handle = (channel, listener) =>
  registerIpc(
    channel,
    channel === "workbench:request"
      ? async (event, request) => {
          const result = await listener(event, request);
          if (heldScope && (request.method || "GET") === heldScope.method && (typeof heldScope.path==="function"
                ? heldScope.path(request.path) : heldScope.path===request.path)) {
            heldScope.observed?.();
            await heldScope.gate;
          }
          if (
            delayedSend &&
            request.path ===
              `/api/v2/conversations/threads/${delayedSend.id}/send` &&
            request.body?.text?.includes("LATE_SOURCE_FIXTURE")
          ) {
            delayedSend.committed = true;
            await new Promise((resolve) => setTimeout(resolve, 15000));
            delayedSend.done = true;
          }
          if (
            loseDeliveryReply &&
            request.path.endsWith("/delivery") &&
            request.body?.operation === "accept"
          ) {
            loseDeliveryReply = false;
            throw Error("fixture: acceptance reply lost after durable commit");
          }
          if (
            loseCorrectionReply &&
            request.path.endsWith("/corrections") &&
            request.method === "POST"
          ) {
            loseCorrectionReply = false;
            throw Error("fixture: correction reply lost after durable commit");
          }
          const attachmentCommit = heldAttachmentCommit;
          if (attachmentCommit && request.path.endsWith("/attachments")) {
            const body = request.body;
            if (body?.name === attachmentCommit.name)
              attachmentCommit.importId = body.streamBegin || body.importId;
            const direct = body?.name === attachmentCommit.name && body?.data;
            const stream = body?.streamFinish && body.streamFinish === attachmentCommit.importId;
            const activation = body?.activate && body.activate === attachmentCommit.importId;
            if (result.status === 200 && (direct || stream || activation)) {
              attachmentCommit.commit(result.body);
              await attachmentCommit.gate;
              throw Error("fixture: attachment activation response lost after commit");
            }
          }
          if (lostRemovalReplies > 0 && request.path.endsWith("/attachments") && request.body?.remove === lostRemovalId) {
            lostRemovalReplies--;
            await new Promise((r) => setTimeout(r, 250));
            throw Error("fixture: cancellation reply lost after commit");
          }
          return result;
        }
      : listener,
  );
const fs = require("node:fs"),
  path = require("node:path"),
  http = require("node:http"),
  assert = require("node:assert/strict");
if (!process.env.HARNESS_TEST_ROOT) throw Error("HARNESS_TEST_ROOT required");
if (process.env.HARNESS_TEST_EXECUTOR_P0 === "1") process.env.HARNESS_BENCHMARK_DEADLINES = "1";
fs.mkdirSync(process.env.HARNESS_TEST_ROOT, { recursive: true });
const out = fs.mkdtempSync(path.join(process.env.HARNESS_TEST_ROOT, "conversation-"));
for (const key of Object.keys(process.env))
  if (key.startsWith("GIT_")) delete process.env[key];
const emptyGitConfig = path.join(out, "empty-gitconfig");
fs.writeFileSync(emptyGitConfig, "");
process.env.GIT_CONFIG_GLOBAL = emptyGitConfig;
process.env.GIT_CONFIG_NOSYSTEM = "1";
Object.assign(process.env, {
  HARNESS_DATA: (githubDeviceLive && process.env.HARNESS_TEST_GITHUB_EXISTING_DATA) || path.join(out, "data"),
  HARNESS_HABITS:path.join(out,"owned-habits.md"),HARNESS_HABITS_INDEX:path.join(out,"owned-habits-index.json"),
  HARNESS_USER_DATA: path.join(out, "profile"),
  HARNESS_START_HIDDEN: "1",
  HARNESS_UI: "v2",
  HARNESS_PORT: process.env.HARNESS_TEST_PORT || (process.env.HARNESS_TEST_NO_MODEL === "1" ? "18896" : "18895"),
  HARNESS_MODELS: path.join(out, "models.json"),
  HARNESS_CREDS: path.join(out, "no-credentials"),
  HARNESS_HOOKS: path.join(out, "no-user-hooks.json"),
  HARNESS_BASELINE_HITS: path.join(out, "baseline-hits.jsonl"),
  HARNESS_API_KEY: "local-fixture",
  HARNESS_MODEL: "fixture",
});
let probeOwnedBackend=null;
if(process.env.HARNESS_TEST_PROBE_INTERFACE==='1'||process.env.HARNESS_TEST_ASYNC_CHECKS==='1'){
  const childProcess=require('node:child_process'),spawn=childProcess.spawn;
  childProcess.spawn=(cmd,args,options)=>{
    const child=spawn(cmd,args,options);
    if(args?.includes('bin/owned-process.py')&&options?.env?.HARNESS_DATA===process.env.HARNESS_DATA)probeOwnedBackend=child;
    return child;
  };
}
if (process.env.HARNESS_TEST_SKILL_SOURCES === "1") process.env.HARNESS_SKILLS = path.join(out, "owned-skills");
if(process.env.HARNESS_TEST_COMPACT_ACTIVITY==='1'){
  process.env.HARNESS_SKILLS=path.join(out,'owned-skills');
  for(const [name,desc] of [['fixture-skill-a','Short skill'],['fixture-skill-b','Long skill description '.repeat(15)]]){
    const folder=path.join(process.env.HARNESS_SKILLS,name);
    fs.mkdirSync(folder,{recursive:true});
    fs.writeFileSync(path.join(folder,'SKILL.md'),'---\nname: '+name+'\ndescription: '+desc+'\n---\nSKILL_FIXTURE_BODY');
  }
}
if(process.env.HARNESS_TEST_NATIVE_CHILDREN==='1'){
  process.env.HARNESS_SKILLS=path.join(out,'native-child-skills');
  const folder=path.join(process.env.HARNESS_SKILLS,'native-child-fixture');
  fs.mkdirSync(folder,{recursive:true});
  fs.writeFileSync(path.join(folder,'SKILL.md'),'---\nname: native-child-fixture\ndescription: Read the fixture method on demand.\n---\nNATIVE_SKILL_BODY: report observed evidence and preserve the assigned scope.');
}
if(process.env.HARNESS_TEST_CONTEXT_CHILDREN==='1'||process.env.HARNESS_TEST_INFORMATION_QUALITY==='1')process.env.HARNESS_MAXTOK='1024';
const passed = [],
  errors = [];
let done = false,
  calls = 0;
let modelListReads=0;
// Legacy pressure cases now declare a small upstream fixture window rather
// than bypassing the public 300K preference floor or relying on rough estimates.
const pressureFixture=process.env.HARNESS_TEST_INFORMATION_QUALITY==='1'||process.env.HARNESS_TEST_L0_FOUNDATION==='1';
let memoryFixtureStep=0;
let releaseContextThought, thoughtContextWire;
let attachmentTarget = null,
  sawImage = false;
let documentTarget = null;
let artifactScenario = false;
let imageTransformTarget = null;
let codeScenario = null;
let noisyCheckScenario = null;
let lastCodeEvidence = null;
let pluginScenario=null,pluginMcpCalls=0,pluginStep='before plugin UI';
const pluginDirectory=path.join(out,'native-plugin');
const pluginToolSpec={name:'sha256',description:'Digest explicitly supplied public text',inputSchema:{type:'object',properties:{value:{type:'string'}},required:['value']},annotations:{readOnlyHint:true,destructiveHint:false}};
let questionScenario = null;
let deliveryScenario = null;
let restorationScenario = null;
let delegationScenario = null;
let discussionScenario = null;
let subtaskScenario = null;
let integrationScenario = null;
let projectActivityFixture = null;
let finishLayoutStream;
let debugScenario = null;
let debugFixtureError = null;
let previewScenario = null,
  savedCodeResource = null,
  previewWindow = null,
  mainTestWindow = null;
const stun = require("node:dgram").createSocket("udp4");
let stunPackets = 0;
stun.on("message", () => stunPackets++);
stun.bind(0, "127.0.0.1");
stun.unref();
function fixtureTool(res, name, args, id) {
  if (!res.headersSent) res.writeHead(200, { "Content-Type": "text/event-stream" });
  res.end(
    "data: " +
      JSON.stringify({
        choices: [
          {
            delta: {
              tool_calls: [
                {
                  index: 0,
                  id,
                  type: "function",
                  function: { name, arguments: JSON.stringify(args) },
                },
              ],
            },
            finish_reason: null,
          },
        ],
      }) +
      "\n\ndata: " +
      JSON.stringify({
        choices: [{ delta: {}, finish_reason: "tool_calls" }],
      }) +
      "\n\ndata: [DONE]\n\n",
  );
}
const fixture = http.createServer((req, res) => {
  let raw = "";
  req.on("data", (b) => (raw += b));
  req.on("end", () => {
    if (githubDevice?.reply(req,res,raw)) return;
    if (githubOAuth?.reply(req, res, raw)) return;
    if(req.url==='/plugin-mcp'){
      assert.equal(req.headers.authorization,undefined,'plugin MCP must not inherit model credentials');
      if(req.method==='DELETE'){res.writeHead(204);res.end();return;}
      const body=JSON.parse(raw);
      if(body.method==='notifications/initialized'){res.writeHead(202);res.end();return;}
      const result=body.method==='initialize'?{protocolVersion:'2025-06-18',capabilities:{tools:{}},serverInfo:{name:'native-readonly-plugin',version:'1'}}:
        body.method==='tools/list'?{tools:[pluginToolSpec]}:{content:[{type:'text',text:require('node:crypto').createHash('sha256').update(body.params.arguments.value).digest('hex')}]};
      if(body.method==='tools/call')pluginMcpCalls++;
      res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify({jsonrpc:'2.0',id:body.id,result}));return;
    }
    if (req.method === "GET" && req.url.endsWith("/models")) {
      modelListReads++;
      if(process.env.HARNESS_TEST_MODEL_DISCOVERY==='1'&&req.headers.authorization==='Bearer bad-discovery-key'){
        res.writeHead(401,{'Content-Type':'application/json'});res.end(JSON.stringify({error:'bad-discovery-key'}));return;
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({ data: [{ id: "fixture" }, { id: "fixture-alt" }].map(item=>
          process.env.HARNESS_TEST_THOUGHT_CONTEXT==="1"||process.env.HARNESS_TEST_STRICT_CONTEXT==='1'?{...item,context_window:1000000,max_output_tokens:1024}
          :process.env.HARNESS_TEST_CONTEXT_CHILDREN==='1'?{...item,context_window:28000,max_output_tokens:1024}
          :pressureFixture?{...item,context_window:60000,max_output_tokens:1024}:item) }),
      );
      return;
    }
    if (!req.url.endsWith("/chat/completions")) {
      res.writeHead(404);
      res.end();
      return;
    }
    calls++;
    const body = JSON.parse(raw);
    if (githubDevice?.model(body,res,fixtureTool)) return;
    if (process.env.HARNESS_COMPILED_CORE) {
      assert.equal(req.headers.authorization, "Bearer local-fixture");
    }
    const fixtureTokens=Math.ceil(JSON.stringify(body).length/2);
    if(pressureFixture&&projectActivityFixture&&fixtureTokens>=60000){
      res.writeHead(400,{'Content-Type':'application/json'});
      res.end(JSON.stringify({error:{code:'context_length_exceeded',context_window:60000,input_tokens:fixtureTokens}}));return;
    }
    if (projectActivityFixture?.(body, res, fixtureTool)) return;
    const lastUser = [...body.messages]
      .reverse()
      .find((m) => m.role === "user")?.content;
    // Host context updates also use the user role on the wire, after the task.
    const latestTask = body.messages.findLast(message =>
      message.role === "user" && !String(message.content).startsWith("[context-update:"))?.content;
    const streamTurn = Array.isArray(latestTask)
      ? latestTask.filter(part => part.type === "text").map(part => part.text).join("\n")
      : String(latestTask ?? "");
    const userMention = marker => body.messages.some(m => m.role === "user" && JSON.stringify(m.content)?.includes(marker));
    if (process.env.HARNESS_TEST_ROLE_LAYOUT === "1" && userMention("ROLE_LAYOUT_L0")) {
      const receipt = body.messages.findLast(m => m.role === "tool" && m.tool_call_id === "role-layout-L0");
      if (!receipt) return fixtureTool(res, "list_plugin_catalog", {}, "role-layout-L0");
      const action = JSON.parse(receipt.content)._harnessEvidence?.actionId;
      const note = JSON.stringify([{text:"实际核对本轮插件清单",actions:action?[action]:[]}]);
      res.writeHead(200, {"Content-Type":"text/event-stream"});
      const chunk = (content,finish_reason=null) => "data: " + JSON.stringify({choices:[{delta:{content},finish_reason}]}) + "\n\n";
      res.write(chunk("EXECUTOR_ROLE_LAYOUT_L0\n\n`") +
        chunk("``python\nprint('stream-start')\n# "+"x".repeat(800)+"\n"));
      // 等界面实际完成换行切换，再发代码结尾和分成两段的尾注。
      finishLayoutStream = () => res.end(chunk("print('stream-end')\n``") +
        chunk("`\n\n流结束\n<harness-rev") + chunk("iew-notes>"+note+"</harness-review-notes>","stop") +
        "data: [DONE]\n\n");
      return;
    }
    if (process.env.HARNESS_TEST_PRESENTATION_APPROVAL==="1" || process.env.HARNESS_TEST_APPROVAL_LAYOUT==="1") {
      const last=body.messages.at(-1);
      const piece=(delta,finish_reason=null)=>"data: "+JSON.stringify({choices:[{delta,finish_reason}]})+"\n\n";
      const complete=text=>{
        res.writeHead(200,{"Content-Type":"text/event-stream"});
        res.end(piece({content:text},"stop")+"data: [DONE]\n\n");
      };
      if (userMention("PLUGIN_APPROVAL_FIXTURE")) {
        if(last?.role!=="tool")return fixtureTool(res,"list_plugin_catalog",{},"approval-catalog");
        const result=JSON.parse(last.content);
        if(last.tool_call_id==="approval-catalog"){
          const entry=result.plugins.find(p=>p.catalogId==="github");
          return fixtureTool(res,"install_catalog_plugin",{catalog_id:"github",fingerprint:entry.fingerprint},"approval-install");
        }
        assert.equal(result.ok,true,"only the explicitly approved turn may call the model again");
        return complete("APPROVED_PLUGIN_INSTALLED");
      }
    }
    if (process.env.HARNESS_TEST_THOUGHT_CONTEXT === "1" && streamTurn.includes("THOUGHT_CONTEXT_FIXTURE")) {
      const piece = (delta, finish_reason = null) => "data: " + JSON.stringify({choices:[{delta,finish_reason}]}) + "\n\n";
      res.writeHead(200, {"Content-Type":"text/event-stream"});
      const receipt = body.messages.findLast(message => message.role === "tool" && message.tool_call_id === "thought-requirements");
      if (receipt) {
        thoughtContextWire.receipt = JSON.parse(receipt.content);
        return res.end(piece({content:"THOUGHT_CONTEXT_DONE"},"stop") + "data: [DONE]\n\n");
      }
      thoughtContextWire = {
        literalLastUserMatched:typeof lastUser === "string" && lastUser.includes("THOUGHT_CONTEXT_FIXTURE"),
        toolOffered:body.tools?.some(tool => tool.function?.name === "read_task_requirements"),
      };
      res.write(piece({reasoning_content:"思考开头标记。"}));
      // Let the renderer prove it received the head while the rest is still at the provider.
      releaseContextThought = () => {
        releaseContextThought = undefined;
        if (res.destroyed) return;
        res.write(piece({reasoning_content:"\n\n" + "逐行核对请求与输入条件。\n\n".repeat(45) + "思考末尾标记。"}));
        res.end(piece({tool_calls:[{index:0,id:"thought-requirements",type:"function",
          function:{name:"read_task_requirements",arguments:"{}"}}]},"tool_calls") + "data: [DONE]\n\n");
      };
      return;
    }
    if (process.env.HARNESS_TEST_STREAMING === "1" &&
        streamTurn.includes("CHOICE_PROMPT_FIXTURE")) {
      fixtureTool(res,"ask_human",{question:"选一个方案，或者自己说明。",options:["按方案甲继续。","按方案乙继续。"]},"choice-prompt");
      return;
    }
    if (process.env.HARNESS_TEST_STREAMING === "1" &&
        streamTurn.includes("STREAMING_REALTIME_FIXTURE")) {
      const piece = text => "data: " + JSON.stringify({choices:[{delta:{content:text},finish_reason:null}]}) + "\n\n";
      res.writeHead(200,{"Content-Type":"text/event-stream"});
      res.write(piece("第一段实时输出。"));
      setTimeout(()=>res.write(piece("第二段仍在生成。")),1400);
      setTimeout(()=>res.end(piece("第三段完成输出。") + "data: [DONE]\n\n"),2800);
      return;
    }
    if (process.env.HARNESS_TEST_STREAMING === "1" &&
        streamTurn.includes("STREAMING_BURST_FIXTURE")) {
      res.writeHead(200,{"Content-Type":"text/event-stream"});
      res.end("data: " + JSON.stringify({choices:[{delta:{content:"BURST_"+"中".repeat(1500)},finish_reason:"stop"}]}) +
        "\n\ndata: [DONE]\n\n");
      return;
    }
    if(process.env.HARNESS_TEST_MEMORY_V3==='1'&&typeof lastUser==='string'&&lastUser.includes('MEMORY_V3_VALIDATE')){
      assert.ok(JSON.stringify(body.messages).includes('MEMORY_SHARED_FACT'));
      if(memoryFixtureStep++===0)return fixtureTool(res,'organize_memory_fact',{title:'模型整理事实',body:'MEMORY_LEARNED_FACT',layer:['项目知识','运行观察']},'memory-distill');
      const last=[...body.messages].reverse().find(m=>m.role==='tool');if(!last||!JSON.parse(last.content).ok)errors.push('memory fixture tool did not succeed');
    }
    if(pluginScenario){
      const s=pluginScenario,last=[...body.messages].reverse().find(m=>m.role==='tool'),value=last?JSON.parse(last.content):{};
      const step=s.step++;
      if(s.revoked){
        if(step===0)return fixtureTool(res,'read_plugin_skill',{plugin_id:s.id,name:'native-plugin'},'plugin-revoked');
        assert.equal(value.ok,false);assert.equal(value.code,'plugin_denied');
      }else{
        if(step===0){assert.ok(JSON.stringify(body.messages).includes('本轮插件'));return fixtureTool(res,'list_plugins',{},'plugin-list');}
        if(step===1){assert.ok(value.plugins.some(p=>p.id===s.id));return fixtureTool(res,'read_plugin_skill',{plugin_id:s.id,name:'native-plugin'},'plugin-skill');}
        if(step===2){assert.ok(value.text.includes('NATIVE_PLUGIN_SKILL'));return fixtureTool(res,'inspect_plugin_tools',{plugin_id:s.id,server:'notes'},'plugin-tools');}
        if(step===3){const tool=value.tools.find(t=>t.spec.name==='sha256');assert.ok(tool.callable);return fixtureTool(res,'call_plugin_tool',{plugin_id:s.id,server:'notes',tool:'sha256',schema_hash:tool.schemaHash,arguments:{value:'public-native-plugin-input'}},'plugin-call');}
        assert.equal(value.ok,true);assert.equal(value.result.content[0].text,require('node:crypto').createHash('sha256').update('public-native-plugin-input').digest('hex'));
      }
    }
    if (noisyCheckScenario) {
      const last = [...body.messages].reverse().find((m) => m.role === "tool");
      const value = last ? JSON.parse(last.content) : {};
      const step = noisyCheckScenario.step++;
      if (step === 0)
        fixtureTool(
          res,
          "inspect_code",
          { resource_id: noisyCheckScenario.id },
          "noisy-inspect",
        );
      else if (step === 1)
        fixtureTool(
          res,
          "run_project_check",
          {
            resource_id: noisyCheckScenario.id,
            expected_revision: value.projectRevision,
            argv: [
              process.env.HARNESS_PYTHON,
              "-c",
              "import sys;sys.stdout.buffer.write(b'x'*35000000)",
            ],
          },
          "noisy-check",
        );
      else {
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.end(
          "data: " +
            JSON.stringify({
              choices: [
                {
                  delta: { content: "大输出检查结束，日志容量提示可见" },
                  finish_reason: "stop",
                },
              ],
            }) +
            "\n\ndata: [DONE]\n\n",
        );
      }
      return;
    }
    if (integrationScenario) {
      const s = integrationScenario;
      const last = [...body.messages].reverse().find((m) => m.role === "tool");
      const value = last ? JSON.parse(last.content) : {};
      const step = s.step++;
      if (s.phase === "initial") {
        if (step === 0) {
          fixtureTool(
            res,
            "prepare_subtask_integration",
            { task_id: s.taskA, resource_id: s.resource },
            "prepare-A",
          );
          return;
        }
        if (step === 1) {
          assert.equal(value.ok, true);
          assert.equal(value.plan.conflicts, 0);
          s.planA = value.plan.id;
          fixtureTool(
            res,
            "apply_subtask_integration",
            { plan_id: value.plan.id, expected_hash: value.plan.planHash },
            "apply-A",
          );
          return;
        }
        if (step === 2) {
          assert.equal(value.ok, true);
          assert.equal(value.plan.state, "needs_check");
          fixtureTool(
            res,
            "run_project_check",
            {
              resource_id: s.resource,
              expected_revision: value.plan.resultRevision,
              argv: [
                process.env.HARNESS_PYTHON,
                "-c",
                "from pathlib import Path;assert Path('value.txt').read_text()=='CHILD_A';print('integrated target passed')",
              ],
            },
            "check-A",
          );
          return;
        }
        if (step === 3) {
          assert.equal(value.process.exitCode, 0);
          fixtureTool(
            res,
            "inspect_subtask_integration",
            { plan_id: s.planA, check_operation_id: value.operationId },
            "bind-check-A",
          );
          return;
        }
        if (step === 4) {
          assert.equal(value.ok, true);
          assert.equal(value.plan.targetCheck.status, "passed");
          fixtureTool(
            res,
            "prepare_subtask_integration",
            { task_id: s.taskB, resource_id: s.resource },
            "prepare-B",
          );
          return;
        }
        if (step === 5) {
          assert.equal(value.ok, true);
          assert.equal(value.plan.conflicts, 1);
          s.planB = value.plan.id;
        }
      } else {
        if (step === 0) {
          fixtureTool(
            res,
            "apply_subtask_integration",
            { plan_id: s.planB, expected_hash: s.hashB },
            "apply-user-B",
          );
          return;
        }
        if (step === 1) {
          assert.equal(value.ok, true);
          fixtureTool(
            res,
            "run_project_check",
            {
              resource_id: s.resource,
              expected_revision: value.plan.resultRevision,
              argv: [
                process.env.HARNESS_PYTHON,
                "-c",
                "from pathlib import Path;assert Path('value.txt').read_text()=='CHILD_A';print('human target choice preserved')",
              ],
            },
            "check-user-B",
          );
          return;
        }
        if (step === 2) {
          assert.equal(value.process.exitCode, 0);
          fixtureTool(
            res,
            "inspect_subtask_integration",
            { plan_id: s.planB, check_operation_id: value.operationId },
            "bind-check-B",
          );
          return;
        }
        assert.equal(value.plan.targetCheck.status, "passed");
      }
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " +
          JSON.stringify({
            choices: [
              {
                delta: {
                  content:
                    s.phase === "initial"
                      ? "INTEGRATION_NEEDS_USER 第二份交付有重叠，需要用户取舍"
                      : "INTEGRATION_DONE 已按用户取舍整合，并重新检查目标；未代替人工验收",
                },
                finish_reason: "stop",
              },
            ],
          }) +
          "\n\ndata: [DONE]\n\n",
      );
      return;
    }
    if (subtaskScenario && JSON.stringify(body.messages).includes("SUBTASK_")) {
      const s = subtaskScenario;
      const firstUser =
        body.messages.find((m) => m.role === "user")?.content || "";
      const isChild = firstUser.startsWith("SUBTASK_CHILD_");
      if (isChild) {
        const name = firstUser.includes("SUBTASK_CHILD_A") ? "A" : "B";
        const step = (s.steps[name] = (s.steps[name] || 0) + 1);
        if (s.mode === "code") {
          const registry = JSON.parse(
            fs.readFileSync(
              path.join(
                process.env.HARNESS_DATA,
                "runs",
                "workbench",
                "registry.json",
              ),
              "utf8",
            ),
          );
          const child = Object.values(registry.threads)
            .filter(
              (t) =>
                t.subtaskOf &&
                t.title.startsWith("子任务：SUBTASK_CHILD_" + name),
            )
            .sort((a, b) => b.created - a.created)[0];
          const r = Object.values(
            registry.projects[child.projectId].resources,
          )[0];
          const last = [...body.messages]
            .reverse()
            .find((m) => m.role === "tool");
          const value = last ? JSON.parse(last.content) : {};
          if (step === 1) {
            fixtureTool(
              res,
              "inspect_code",
              { resource_id: r.id, relative_path: "value.txt" },
              "code-read-" + name,
            );
            return;
          }
          if(process.env.HARNESS_TEST_CONTEXT_CHILDREN==='1'&&step>=2&&step<=6) {
            if(step===2)assert.equal(value.text,'DIRTY_BASE');else assert.equal(value.ok,true);
            fixtureTool(res,'write_project_file',{resource_id:r.id,relative_path:'value.txt',
              text:step===6?'CHILD_'+name:`CHILD_${name}_${step}\n`+'x'.repeat(20000),
              expected_revision:value.revision},`long-code-${name}-${step}`);
            return;
          }
          if (step === 2) {
            assert.equal(value.text, "DIRTY_BASE");
            fixtureTool(
              res,
              "write_project_file",
              {
                resource_id: r.id,
                relative_path: "value.txt",
                text: "CHILD_" + name,
                expected_revision: value.revision,
              },
              "code-write-" + name,
            );
            return;
          }
          if (step === (process.env.HARNESS_TEST_CONTEXT_CHILDREN==='1'?7:3)) {
            assert.equal(value.ok, true);
            const script =
              name === "A"
                ? "import os;from pathlib import Path;assert Path('value.txt').read_text()=='CHILD_A';assert not Path('.env').exists();assert 'HARNESS_API_KEY' not in os.environ;print('isolated check passed')"
                : "import intentionally_missing_subtask_dependency";
            fixtureTool(
              res,
              "run_project_check",
              {
                resource_id: r.id,
                argv: [process.env.HARNESS_PYTHON, "-c", script],
                expected_revision: value.projectRevision,
              },
              "code-check-" + name,
            );
            return;
          }
          assert.equal(value.process.exitCode, name === "A" ? 0 : 1);
          s.checks[name] = value;
          res.writeHead(200, { "Content-Type": "text/event-stream" });
          res.end(
            "data: " +
              JSON.stringify({
                choices: [
                  {
                    delta: {
                      content:
                        "SUBTASK_DONE_" +
                        name +
                        (name === "B"
                          ? " 缺少依赖，实际检查失败"
                          : " 实际隔离检查通过"),
                    },
                    finish_reason: "stop",
                  },
                ],
              }) +
              "\n\ndata: [DONE]\n\n",
          );
          return;
        }
        if (step === 1) {
          const available = body.tools.map((t) => t.function.name);
          assert.ok(!available.includes("create_subtask"));
          assert.ok(!available.includes("start_application"));
          const reply = () => {
            if (!res.destroyed) fixtureTool(res, "publish_artifact",
              { title: "Child " + name, text: "Actual child report " + name },
              "child-" + name);
          };
          if (s.mode === "cancel") {
            setTimeout(reply, 30000).unref();
          } else {
            s.reportReplies ??= new Map();
            s.reportReplies.set(name, reply);
            if (s.reportReplies.size === 2) {
              s.concurrentReports = true;
              for (const send of s.reportReplies.values()) send();
              s.reportReplies.clear();
            }
          }
          return;
        }
        const toolResult = JSON.parse(
          [...body.messages].reverse().find((m) => m.role === "tool").content,
        );
        assert.equal(toolResult.ok, true);
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.end(
          "data: " +
            JSON.stringify({
              choices: [
                {
                  delta: { content: "SUBTASK_DONE_" + name },
                  finish_reason: "stop",
                },
              ],
            }) +
            "\n\ndata: [DONE]\n\n",
        );
        return;
      }
      if (s.parentStep++ === 0) {
        const tool_calls = ["A", "B"].map((name, index) => ({
          index,
          id: "spawn-" + name,
          type: "function",
          function: {
            name: "create_subtask",
            arguments: JSON.stringify({
              request_key: "child-" + name,
              goal: "SUBTASK_CHILD_" + name + " 输出独立报告",
              resource_ids: s.mode === "code" ? [s.resource] : [],
              kind: s.mode === "code" ? "code" : "report",
              model_calls: s.mode === "code" ? process.env.HARNESS_TEST_CONTEXT_CHILDREN==='1'?8:6 : 4,
              ...(s.mode === "code" ? { expected_revision: s.revision } : {}),
            }),
          },
        }));
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.end(
          "data: " +
            JSON.stringify({
              choices: [{ delta: { tool_calls }, finish_reason: null }],
            }) +
            "\n\ndata: " +
            JSON.stringify({
              choices: [{ delta: {}, finish_reason: "tool_calls" }],
            }) +
            "\n\ndata: [DONE]\n\n",
        );
        return;
      }
      assert.ok(JSON.stringify(body.messages).includes("SUBTASK_DONE_A"));
      assert.ok(JSON.stringify(body.messages).includes("SUBTASK_DONE_B"));
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " +
          JSON.stringify({
            choices: [
              {
                delta: {
                  content:
                    "SUBTASK_PARENT_JOINED 已核对两份实际子任务成果，未自动整合",
                },
                finish_reason: "stop",
              },
            ],
          }) +
          "\n\ndata: [DONE]\n\n",
      );
      return;
    }
    if (
      typeof lastUser === "string" &&
      lastUser.includes("LATE_SOURCE_FIXTURE")
    ) {
      setTimeout(() => {
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.end(
          "data: " +
            JSON.stringify({
              choices: [
                {
                  delta: { content: "LATE_SOURCE_REPLY 原会话独立完成" },
                  finish_reason: "stop",
                },
              ],
            }) +
            "\n\ndata: [DONE]\n\n",
        );
      }, 4000);
      return;
    }
    if (
      discussionScenario &&
      JSON.stringify(body.messages).includes("DISCUSSION_CHILD_FIXTURE")
    ) {
      assert.ok(JSON.stringify(body.messages).includes("CONTEXT_SELECTED"));
      assert.ok(!JSON.stringify(body.messages).includes("SOURCE_ONLY_SECRET"));
      if (discussionScenario.step++ === 0) {
        fixtureTool(
          res,
          "read_project_resource",
          { resource_id: discussionScenario.parentResource, path: "note.txt" },
          "discussion-denied-parent",
        );
        return;
      }
      const value = JSON.parse(
        [...body.messages].reverse().find((m) => m.role === "tool").content,
      );
      assert.equal(value.ok, false);
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " +
          JSON.stringify({
            choices: [
              {
                delta: {
                  content: "独立讨论只带入确认的背景，原资料读取被拒绝",
                },
                finish_reason: "stop",
              },
            ],
          }) +
          "\n\ndata: [DONE]\n\n",
      );
      return;
    }
    if (
      typeof lastUser === "string" &&
      lastUser.includes("INDEPENDENT_NEW_FIXTURE")
    ) {
      assert.ok(!JSON.stringify(body.messages).includes("CONTEXT_SELECTED"));
      assert.ok(!JSON.stringify(body.messages).includes("SOURCE_ONLY_SECRET"));
    }
    if (delegationScenario) {
      const s = delegationScenario;
      const last = [...body.messages].reverse().find((m) => m.role === "tool");
      const value = last ? JSON.parse(last.content) : {};
      const reply = (text, tool, args) => {
        if (tool && body.stream) {
          fixtureTool(res, tool, args, "delegation-" + Date.now());
          return;
        }
        if (body.stream) {
          res.writeHead(200, { "Content-Type": "text/event-stream" });
          res.end(
            "data: " +
              JSON.stringify({
                choices: [{ delta: { content: text }, finish_reason: "stop" }],
              }) +
              "\n\ndata: [DONE]\n\n",
          );
          return;
        }
        res.setHeader("Content-Type", "application/json");
        res.end(
          JSON.stringify({
            choices: [
              {
                message: {
                  role: "assistant",
                  content: text,
                  ...(tool
                    ? {
                        tool_calls: [
                          {
                            id: "delegation-" + Date.now(),
                            type: "function",
                            function: {
                              name: tool,
                              arguments: JSON.stringify(args),
                            },
                          },
                        ],
                      }
                    : {}),
                },
                finish_reason: tool ? "tool_calls" : "stop",
              },
            ],
          }),
        );
      };
      if (s.mode === "draft") {
        const step = s.step++;
        assert.ok(
          !body.tools.some((t) => t.function.name === "write_project_file"),
        );
        if (step === 0) {
          reply("", "propose_delegation", {
            job_id: s.jobId,
            expected_revision: s.revision,
            spec: s.spec,
          });
          return;
        }
        if (step === 1) {
          assert.equal(value.ok, true);
          reply("", "write_project_file", {
            resource_id: "ungranted",
            relative_path: "never.txt",
            text: "forbidden",
            create: true,
          });
          return;
        }
        assert.equal(value.ok, false);
        reply("已补全持续委托草案，写入工具被限制，等待用户人锁");
        return;
      }
      const runtime = JSON.parse(
        fs.readFileSync(
          path.join(out, "data", "runs", s.threadId, "runtime.json"),
          "utf8",
        ),
      );
      const system = body.messages.find(m => m.role === "system")?.content || "";
      assert.doesNotMatch(system, /^你是「(?:规划者|复核者)」/);
      const tools = body.tools.map(tool => tool.function.name);
      assert.ok(tools.includes("record_delegation_progress"));
      assert.ok(!tools.includes("propose_delegation"));
      const round = s.runs[runtime.run_id] ??= {
        index: Object.keys(s.runs).length + 1,
        steps: 0,
      };
      const step = round.steps++;
      const taskPayload = body.messages.filter(m => m.role === "user").map(m => m.content).join("\n");
      assert.ok(taskPayload.includes(s.spec.goal), "Executor receives the locked goal");
      assert.ok(taskPayload.includes(s.spec.criteria[0].id), "Executor receives the locked criterion");
      if (round.index === 1 && !s.singleRound) {
        if (step === 0) {
          reply("", "record_delegation_progress", {
            job_id: s.jobId,
            criterion_id: s.spec.criteria[0].id,
            disposition: "deferred",
            note: "本轮先核对资料，下轮完成；不从总要求删除",
          });
          return;
        }
        assert.equal(value.ok, true);
        s.firstRecorded = true;
        if (s.pauseFirst) {
          setTimeout(() => reply("本轮资料核对结束，尚未交付"), 2000);
          return;
        }
        reply("本轮准备结束，未完成要求保留到下一轮");
        return;
      }
      if (s.kind === "code") {
        if (step === 0) {
          reply("", "inspect_code", { resource_id: savedCodeResource.id });
          return;
        }
        if (step === 1) {
          assert.equal(value.ok, true);
          reply("", "run_project_check", {
            resource_id: savedCodeResource.id,
            argv: s.spec.criteria[0].argv,
            expected_revision: value.projectRevision,
            yield_time_ms: 30000,
          });
          return;
        }
        if (step === 2) {
          assert.equal(value.process.exitCode, 0);
          s.proof = value._harnessEvidence.actionId;
          reply("", "record_delegation_progress", {
            job_id: s.jobId,
            criterion_id: s.spec.criteria[0].id,
            disposition: "claimed_done",
            note: "锁定命令实际退出0，仍需核查测试充分性",
            proof: { actionId: s.proof },
          });
          return;
        }
      } else {
        if (step === 0) {
          reply("", "use_tool_group", { group: "artifacts" });
          return;
        }
        if (step === 1) {
          assert.equal(value.ok, true);
          assert.ok(tools.includes("publish_artifact"));
          reply("", "publish_artifact", {
            title: "委托报告",
            text: "# Verified report\n报告正文。",
          });
          return;
        }
        if (step === 2) {
          assert.equal(value.ok, true);
          s.artifact = value;
          reply("", "record_delegation_progress", {
            job_id: s.jobId,
            criterion_id: s.spec.criteria[0].id,
            disposition: "claimed_done",
            note: "成果包含锁定片段，不能证明语义质量",
            proof: { artifactId: value.id, versionId: value.version.id },
          });
          return;
        }
      }
      assert.equal(value.ok, true);
      reply("本轮交付与证据已登记，等待宿主核对。");
      return;
    }
    if (restorationScenario) {
      const last = [...body.messages].reverse().find((m) => m.role === "tool");
      const value = last ? JSON.parse(last.content) : {};
      if (restorationScenario.mode === "prepare") {
        if (restorationScenario.step++ === 0) {
          fixtureTool(
            res,
            "prepare_file_restoration",
            { operation_id: restorationScenario.operationId },
            "restore-prepare",
          );
          return;
        }
        assert.equal(value.ok, true);
        restorationScenario.plan = value.plan;
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.end(
          "data: " +
            JSON.stringify({
              choices: [
                {
                  delta: { content: "恢复预览已准备，请核对后明确授权" },
                  finish_reason: "stop",
                },
              ],
            }) +
            "\n\ndata: [DONE]\n\n",
        );
        return;
      }
      if (restorationScenario.step++ === 0) {
        assert.ok(
          JSON.stringify(body.messages).includes(
            "[human-correction:" + restorationScenario.plan.id + "]",
          ),
        );
        fixtureTool(
          res,
          "restore_project_file",
          {
            resource_id: restorationScenario.plan.resourceId,
            plan_id: restorationScenario.plan.id,
          },
          "restore-apply",
        );
        return;
      }
      assert.equal(value.ok, true);
      assert.equal(value.state, "completed");
      assert.equal(value.revision, restorationScenario.plan.restoreRevision);
      restorationScenario.result = value;
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " +
          JSON.stringify({
            choices: [
              {
                delta: {
                  content:
                    "已按授权恢复到字节基线，检查需要重新运行 [[action:" +
                    value._harnessEvidence.actionId +
                    "]]",
                },
                finish_reason: "stop",
              },
            ],
          }) +
          "\n\ndata: [DONE]\n\n",
      );
      return;
    }
    if (deliveryScenario) {
      const last = [...body.messages].reverse().find((m) => m.role === "tool");
      const value = last ? JSON.parse(last.content) : {};
      const step = deliveryScenario.step++;
      if (step === 0) {
        fixtureTool(
          res,
          "inspect_delivery",
          { kind: "artifact", target_id: deliveryScenario.artifactId },
          "delivery-inspect",
        );
        return;
      }
      if (step === 1) {
        deliveryScenario.target = value.target;
        fixtureTool(
          res,
          "record_delivery_evidence",
          {
            payload: {
              operation: "requirement",
              expectedRevision: value.revision,
              text: "报告应有可核对的依据",
            },
          },
          "delivery-requirement",
        );
        return;
      }
      if (step === 2) {
        deliveryScenario.requirement = value.record.id;
        fixtureTool(
          res,
          "inspect_delivery",
          { kind: "artifact", target_id: deliveryScenario.artifactId },
          "delivery-refresh",
        );
        return;
      }
      if (step === 3) {
        fixtureTool(
          res,
          "record_delivery_evidence",
          {
            payload: {
              operation: "coverage",
              expectedRevision: value.revision,
              requirementId: deliveryScenario.requirement,
              kind: "model",
              target: deliveryScenario.target,
              note: "模型称一切通过，但没有自动检查",
            },
          },
          "delivery-opinion",
        );
        return;
      }
      if (step === 4) {
        fixtureTool(
          res,
          "record_delivery_evidence",
          {
            payload: {
              operation: "accept",
              actor: "user",
              expectedRevision: value.revision,
              target: deliveryScenario.target,
              confirm: true,
              reason: "模型试图冒充用户验收",
            },
          },
          "delivery-fake-accept",
        );
        return;
      }
      assert.equal(value.ok, false);
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " +
          JSON.stringify({
            choices: [
              {
                delta: { content: "报告审查资料已登记，模型不能代替用户接受" },
                finish_reason: "stop",
              },
            ],
          }) +
          "\n\ndata: [DONE]\n\n",
      );
      return;
    }
    if (questionScenario) {
      assert.deepEqual(
        body.tools.map((t) => t.function.name),
        ["read_selected_evidence"],
      );
      if (questionScenario.step++ === 0) {
        fixtureTool(res, "read_selected_evidence", {}, "question-read");
        return;
      }
      if (questionScenario.step === 2) {
        fixtureTool(
          res,
          "publish_artifact",
          { title: "forbidden", text: "must not write" },
          "question-write",
        );
        return;
      }
      const result = JSON.parse(
        [...body.messages].reverse().find((m) => m.role === "tool").content,
      );
      assert.equal(result.ok, false);
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " +
          JSON.stringify({
            choices: [
              {
                delta: {
                  content:
                    "只读解释完成，写操作已被后端拒绝 [[action:" +
                    questionScenario.actionId +
                    "]]",
                },
                finish_reason: "stop",
              },
            ],
          }) +
          "\n\ndata: [DONE]\n\n",
      );
      return;
    }
    const lastHuman = [...body.messages]
      .reverse()
      .find((m) => m.role === "user");
    if (
      process.env.HARNESS_TEST_STAGES === "1" &&
      typeof lastHuman?.content === "string" &&
      lastHuman.content.includes("RUNTIME_FAIL_FIXTURE")
    ) {
      fixtureTool(
        res,
        "inspect_code",
        { resource_id: "missing" },
        "repeat-failure-" + calls,
      );
      return;
    }
    if (debugScenario && debugScenario.step < 5) {
      const last = [...body.messages].reverse().find((m) => m.role === "tool");
      const value = last ? JSON.parse(last.content) : {};
      const rid = debugScenario.id;
      const step = debugScenario.step++;
      if (step > 0 && (value.ok === false ||
          (step === 2 && !value.debugger?.stack?.length) ||
          (step === 3 && !value.result?.scopes?.length) ||
          (step === 4 && !Array.isArray(value.result?.variables)))) {
        debugFixtureError = Error("调试回放收到失败结果：" + (value.error || "缺少调试数据"));
        res.writeHead(500, {"Content-Type": "application/json"});
        res.end(JSON.stringify({error: debugFixtureError.message}));
        return;
      }
      if (step === 0)
        fixtureTool(res, "inspect_code", { resource_id: rid }, "debug-inspect");
      if (step === 1)
        fixtureTool(
          res,
          "start_python_debug",
          {
            resource_id: rid,
            program: "debug.py",
            lines: [2],
            expected_revision: value.projectRevision,
          },
          "debug-start",
        );
      if (step === 2) {
        debugScenario.debugger = value.debugger;
        fixtureTool(
          res,
          "collect_python_debug",
          {
            resource_id: rid,
            debugger_id: value.debugger.id,
            view: "scopes",
            reference: value.debugger.stack[0].id,
          },
          "debug-scopes",
        );
      }
      if (step === 3)
        fixtureTool(
          res,
          "collect_python_debug",
          {
            resource_id: rid,
            debugger_id: debugScenario.debugger.id,
            view: "variables",
            reference: value.result.scopes[0].variablesReference,
          },
          "debug-variables",
        );
      if (step === 4) {
        debugScenario.variables = value.result.variables;
        fixtureTool(
          res,
          "stop_python_debug",
          { resource_id: rid, debugger_id: debugScenario.debugger.id },
          "debug-stop",
        );
      }
      return;
    }
    if (previewScenario && previewScenario.step < 2) {
      if (previewScenario.mode === "stop") {
        previewScenario.step = 2;
        fixtureTool(
          res,
          "stop_application",
          {
            resource_id: previewScenario.id,
            preview_id: previewScenario.previewId,
          },
          "preview-stop",
        );
        return;
      }
      const last = [...body.messages].reverse().find((m) => m.role === "tool");
      const value = last ? JSON.parse(last.content) : {};
      if (previewScenario.step++ === 0)
        fixtureTool(
          res,
          "inspect_code",
          { resource_id: previewScenario.id },
          "preview-inspect",
        );
      else
        fixtureTool(
          res,
          "start_application",
          {
            resource_id: previewScenario.id,
            argv: [
              process.env.HARNESS_PYTHON,
              "-m",
              "http.server",
              "{port}",
              "--bind",
              "127.0.0.1",
            ],
            expected_revision: value.projectRevision,
            ready_path: "/preview.html",
            entry_path: "/preview.html",
          },
          "preview-start",
        );
      return;
    }
    if (codeScenario && codeScenario.step < 9) {
      const last = [...body.messages].reverse().find((m) => m.role === "tool");
      const value = last ? JSON.parse(last.content) : {};
      const step = codeScenario.step++,
        rid = codeScenario.id;
      const calls = [
        ["inspect_code", { resource_id: rid, relative_path: "calc.py" }],
        [
          process.env.HARNESS_TEST_BOOTSTRAP==='1'?"initialize_code_project":"prepare_code_branch",
          {
            resource_id: rid,
            branch: "agent/native-repair",
            expected_revision: process.env.HARNESS_TEST_BOOTSTRAP==='1'?value.projectRevision:value.git?.revision,
          },
        ],
        [
          "run_project_check",
          {
            resource_id: rid,
            argv: [process.env.HARNESS_PYTHON, "check.py"],
            expected_revision: value.git?.revision,
          },
        ],
        ["inspect_code", { resource_id: rid, relative_path: "calc.py" }],
        [
          "write_project_file",
          {
            resource_id: rid,
            relative_path: "calc.py",
            text: "def add(a,b):\n    return a*b\n",
            expected_revision: value.revision,
          },
        ],
        [
          "run_project_check",
          {
            resource_id: rid,
            argv: [process.env.HARNESS_PYTHON, "check.py"],
            expected_revision: value.projectRevision,
          },
        ],
        ["inspect_code", { resource_id: rid, relative_path: "calc.py" }],
        [
          "write_project_file",
          {
            resource_id: rid,
            relative_path: "calc.py",
            text: "def add(a,b):\n    return a+b\n",
            expected_revision: value.revision,
          },
        ],
        [
          "run_project_check",
          {
            resource_id: rid,
            argv: [process.env.HARNESS_PYTHON, "check.py"],
            expected_revision: value.projectRevision,
          },
        ],
      ];
      fixtureTool(res, ...calls[step], "code-" + step);
      return;
    }
    const published = (body.messages || [])
      .filter((m) => m.role === "tool")
      .map((m) => {
        try {
          return JSON.parse(m.content);
        } catch {
          return null;
        }
      })
      .filter((v) => v?.ok && v.version?.source?.tool === "publish_artifact");
    const transformed = (body.messages || []).some(
      (m) =>
        m.role === "tool" && m.content?.includes('"tool": "transform_image"'),
    );
    if (
      (imageTransformTarget && !transformed) ||
      (artifactScenario && published.length < 2)
    ) {
      const args = {
        title: "Agent report",
        format: "markdown",
        text: published.length
          ? "# Agent report\nSecond output\n<script>window.__artifactAttack=1</script>\n"
          : "# Agent report\nFirst output\n",
      };
      if (published.length) {
        args.artifact_id = published.at(-1).id;
        args.expected_version = published.at(-1).version.id;
      }
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " +
          JSON.stringify({
            choices: [
              {
                delta: {
                  tool_calls: [
                    {
                      index: 0,
                      id: "artifact-publish-" + published.length,
                      type: "function",
                      function: {
                        name: imageTransformTarget
                          ? "transform_image"
                          : "publish_artifact",
                        arguments: JSON.stringify(
                          imageTransformTarget
                            ? {
                                source_attachment_id: imageTransformTarget.id,
                                title: "图片处理结果",
                                crop: [0, 0, 3, 2],
                                width: 2,
                                height: 1,
                                format: "jpeg",
                              }
                            : args,
                        ),
                      },
                    },
                  ],
                },
                finish_reason: null,
              },
            ],
          }) +
          "\n\ndata: " +
          JSON.stringify({
            choices: [{ delta: {}, finish_reason: "tool_calls" }],
          }) +
          "\n\ndata: [DONE]\n\n",
      );
      return;
    }
    if (JSON.stringify(body.messages).includes("data:image/png;base64,"))
      sawImage = true;
    const documentSeen = JSON.stringify(body.messages).includes(
      "Traceable second paragraph",
    );
    if (documentTarget && !documentSeen) {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " +
          JSON.stringify({
            choices: [
              {
                delta: {
                  tool_calls: [
                    {
                      index: 0,
                      id: "document-read",
                      type: "function",
                      function: {
                        name: "read_project_resource",
                        arguments: JSON.stringify({
                          resource_id: documentTarget.id,
                          path: "paragraph-2",
                        }),
                      },
                    },
                  ],
                },
                finish_reason: null,
              },
            ],
          }) +
          "\n\ndata: " +
          JSON.stringify({
            choices: [{ delta: {}, finish_reason: "tool_calls" }],
          }) +
          "\n\ndata: [DONE]\n\n",
      );
      return;
    }
    let text = pluginScenario?(pluginScenario.revoked?'已卸载插件不再可调用':'插件技能与真实MCP结果已核对'):debugScenario
      ? "真实断点 value=41，已收集栈和变量并结束调试"
      : previewScenario
        ? previewScenario.mode === "stop"
          ? "撤销代码权限后已停止自有应用"
          : "应用已由后端持有并完成HTTP就绪核对"
        : codeScenario
          ? "真实代码修复结束：初次错误修复仍失败，第二次修改检查通过"
          : imageTransformTarget
            ? "图片已裁剪缩放并转为 JPEG；生成式绘图未接入"
            : artifactScenario
              ? "成果已生成两个不可变版本"
              : documentTarget && documentSeen
                ? "文档来源 paragraph-2: Traceable second paragraph"
                : sawImage
                  ? "本地夹具已收到真实图片"
                  : "这是本地测试模型的回答。你可以直接对话，无需代码项目。";
    if (JSON.stringify(body.messages).includes("CORRECTION_FIXTURE"))
      text = "纠正补充说明已收到；这里只解释，修复完成仍需证据";
    if (
      body.messages.some(
        (m) =>
          m.role === "system" &&
          typeof m.content === "string" &&
          m.content.startsWith("你是「规划者」"),
      )
    ) {
      text = JSON.stringify({
        plan: "先定位错误，再用真实检查核对修复结果",
        why: "保留可验证证据",
      });
    }
    if (codeScenario && process.env.HARNESS_TEST_EVIDENCE === "1") {
      const last = [...body.messages].reverse().find((m) => m.role === "tool");
      const result = last ? JSON.parse(last.content) : {};
      lastCodeEvidence = result._harnessEvidence?.actionId;
      assert.ok(lastCodeEvidence);
      text +=
        " [[action:" + lastCodeEvidence + "]] [[action:missing-evidence]]";
    }
    if (attachmentTarget && !sawImage) {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " +
          JSON.stringify({
            choices: [
              {
                delta: {
                  tool_calls: [
                    {
                      index: 0,
                      id: "attachment-read",
                      type: "function",
                      function: {
                        name: "read_project_resource",
                        arguments: JSON.stringify({
                          resource_id: attachmentTarget.id,
                          path: attachmentTarget.name,
                        }),
                      },
                    },
                  ],
                },
                finish_reason: null,
              },
            ],
          }) +
          "\n\ndata: " +
          JSON.stringify({
            choices: [{ delta: {}, finish_reason: "tool_calls" }],
          }) +
          "\n\ndata: [DONE]\n\n",
      );
      return;
    }
    if (userMention("停止用例")) {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.write(
        "data: " +
          JSON.stringify({
            choices: [{ delta: { content: "正在处理停止用例" } }],
          }) +
          "\n\n",
      );
      setTimeout(() => res.end("data: [DONE]\n\n"), 6000);
    } else if (body.stream) {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " +
          JSON.stringify({
            choices: [{ delta: { content: text }, finish_reason: null }],
          }) +
          "\n\ndata: " +
          JSON.stringify({
            choices: [{ delta: {}, finish_reason: "stop" }],
            usage: {
              prompt_tokens: 10,
              completion_tokens: 20,
              total_tokens: 30,
            },
          }) +
          "\n\ndata: [DONE]\n\n",
      );
    } else {
      res.setHeader("Content-Type", "application/json");
      res.end(
        JSON.stringify({
          choices: [
            {
              message: { role: "assistant", content: text },
              finish_reason: "stop",
            },
          ],
          usage: { prompt_tokens: 10, completion_tokens: 20 },
        }),
      );
    }
  });
});
function finish(error) {
  if (done) return;
  done = true;
  fs.writeFileSync(
    path.join(out, "result.json"),
    JSON.stringify(
      { passed, errors, calls, error: error?.stack || null },
      null,
      2,
    ),
  );
  console.log(
    JSON.stringify({ out, passed, errors, calls, error: error?.stack || null }),
  );
  fixture.close();
  stun.close();
  process.exitCode = error ? 1 : 0;
  app.quit();
}
setTimeout(
  () => finish(Error("Timeout: "+pluginStep)),
  githubDeviceLive ? 300000 : process.env.HARNESS_TEST_MEMORY_RELIABILITY === "1" ? 900000 :
  process.env.HARNESS_TEST_DELEGATIONS === "1" ||
    process.env.HARNESS_TEST_INTEGRATIONS === "1"
    ? 420000
    : process.env.HARNESS_TEST_STRICT_CONTEXT === "1" || process.env.HARNESS_TEST_INFORMATION_QUALITY === "1" || process.env.HARNESS_TEST_CHECK_CONTRACT === "1" || process.env.HARNESS_TEST_L0_SLIMMING === "1" || process.env.HARNESS_TEST_L0_FOUNDATION === "1" || process.env.HARNESS_TEST_CODE === "1" ||
        process.env.HARNESS_TEST_CHANGE_OVERVIEW === "1" ||
        process.env.HARNESS_TEST_ACTION_FILE_REVIEW === "1" ||
        process.env.HARNESS_TEST_SIDE_WORKSPACE === "1" ||
        process.env.HARNESS_TEST_IMAGE_EVENT_CARDS === "1" ||
        process.env.HARNESS_TEST_NAVIGATION_POLISH === "1" ||
        process.env.HARNESS_TEST_SETTINGS_STORAGE === "1" ||
        !!process.env.HARNESS_TEST_RUNTIME_REGRESSION ||
        process.env.HARNESS_TEST_PLUGINS === "1" ||
        process.env.HARNESS_TEST_STREAMING === "1" ||
        process.env.HARNESS_TEST_ROLE_LAYOUT === "1" ||
        process.env.HARNESS_TEST_EDIT_RECOVERY === "1" ||
        process.env.HARNESS_TEST_THOUGHT_CONTEXT === "1" ||
        process.env.HARNESS_TEST_PRESENTATION_APPROVAL === "1" ||
        process.env.HARNESS_TEST_NATIVE_CONVERSATION_UI === "1" ||
        process.env.HARNESS_TEST_DISCUSSIONS === "1" ||
        process.env.HARNESS_TEST_SUBTASKS === "1" ||
        process.env.HARNESS_TEST_COMPACT_ACTIVITY === "1"
      ? 240000
      : 90000,
).unref();
app.on("browser-window-created", (_, win) => {
  win.show = () => {};
  win.showInactive = () => {};
  if (mainTestWindow) {
    previewWindow = win;
    return;
  }
  mainTestWindow = win;
  win.webContents.on("console-message", (e) => {
    if (e.level === "error" || e.level === 3) errors.push(e.message);
  });
  win.webContents.once("did-finish-load", async () => {
    const js = (s) => win.webContents.executeJavaScript(s);
    const wait = async (s, timeout = 25000) => {
      const end = Date.now() + timeout;
      while (Date.now() < end) {
        if (debugFixtureError) throw debugFixtureError;
        if (await js(s)) return;
        await new Promise((r) => setTimeout(r, 100));
      }
      throw Error("Timed out: " + s);
    };
    const openSettingsTab = async id => {
      if(!await js("!!document.querySelector('.settings-page')"))await js("document.querySelector('.application-settings-trigger').click()");
      await wait(`!!document.querySelector('#tab-${id}')`);
      await js(`document.querySelector('#tab-${id}').click()`);
    };
    const openWorkflowPane = async (pane) => {
      await openSettingsTab("resources");
      await wait(`!!document.querySelector('#settings-resources [data-workflow-target="${pane}"]')`);
      await js(`document.querySelector('#settings-resources [data-workflow-target="${pane}"]').click()`);
    };
    const click = async (s) => {
      s=({'保存档案':'保存模型','读取可用模型（访问所填端点）':'连接并获取模型'})[s]||s;
      if(s==='配置模型'){
        if(!await js("!!document.querySelector('.composer-model-popover')"))await click('选择模型');
        s='管理模型';
      }
      if(s==='本轮上下文与设置'){await click('上下文用量');s='查看详细记录';}
      if(s==='设置'||s==='外观'||s==='模型'){await openSettingsTab(s==='模型'?'models':'appearance');return;}
      if(s==='关闭'&&await js("!!document.querySelector('.settings-page')"))s='返回';
      if(s==='返回对话'&&await js("document.querySelector('.surface-navigation [aria-current=page]')?.getAttribute('aria-label')!=='对话'")){await js("document.querySelector('.surface-navigation [aria-label=对话]').click()");return;}
      if(s==='装了什么'){await js("document.querySelector('.surface-navigation [aria-label=扩展]').click()");await wait("!!document.querySelector('.management-page-heading [aria-label=扩展分类]')");await js("Array.from(document.querySelectorAll('.management-page-heading button')).find(b=>b.textContent==='Skills 与外部工具').click()");return;}

      if(['显示','运行设置'].includes(s)){
        await js("document.querySelector('dialog[open].legacy-tool-dialog > header button')?.click()");
        await openSettingsTab('conversation');
        if(s==='运行设置')await js("document.querySelector('.conversation-run-advanced > summary').click()");
        return;
      }
      if(s==='审查工具步骤')return require('./open_timeline_evidence.cjs')(js,wait);
      if(['显示归档','返回对话'].includes(s))await js("document.querySelector('.sidebar-list-menu').open=true");
      const target = `(()=>{const modal=Array.from(document.querySelectorAll('[aria-modal="true"]')).filter(e=>e.getClientRects().length).at(-1);const match=b=>(b.textContent===${JSON.stringify(s)}||b.getAttribute('aria-label')===${JSON.stringify(s)})&&!b.disabled&&b.getClientRects().length;return (modal&&Array.from(modal.querySelectorAll('button')).find(match))||Array.from(document.querySelectorAll('button')).find(match)})()`;
      const outsideTool = await js(`(()=>{const d=document.querySelector('dialog[open].legacy-tool-dialog');const b=${target};return d&&b&&!d.contains(b)})()`);
      if(outsideTool)await js("document.querySelector('dialog[open].legacy-tool-dialog > header button').click()");
      if (!await js('!!(' + target + ')')) {
        const pane = await js(`Array.from(document.querySelectorAll('[data-workflow-pane] button')).find(
          b=>b.textContent===${JSON.stringify(s)}&&!b.disabled)?.closest('[data-workflow-pane]')?.dataset.workflowPane`);
        if (pane) {
          await openWorkflowPane(pane);
          await js(`(()=>{let element=Array.from(document.querySelectorAll('[data-workflow-pane]:not([hidden]) button')).find(
            b=>b.textContent===${JSON.stringify(s)}&&!b.disabled);
            while(element){if(element.tagName==='DETAILS')element.open=true;element=element.parentElement;}
          })()`);
        }
      }
      await wait(`!!(${target})`);
      await js(`(${target}).click()`);
      if(s==='记忆'){await wait("!!document.querySelector('.management-page-heading [aria-label=记忆视图]')");await js("Array.from(document.querySelectorAll('.management-page-heading button')).find(b=>b.textContent==='原树管理').click()");}
      if(s==='模型'){await wait("!!document.querySelector('#tab-models')");await js("document.querySelector('#tab-models').click()");}
    };
    const input = async (text) => {
      await js("document.querySelector('dialog[open].legacy-tool-dialog > header button')?.click();document.querySelector('.settings-dialog > header button')?.click();document.querySelector('.surface-navigation [aria-label=对话]')?.click()");
      return js(
        `(()=>{const e=document.querySelector('#agent-composer');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(e,${JSON.stringify(text)});e.dispatchEvent(new Event('input',{bubbles:true}));})()`,
      );};
    try {
      await wait("!!document.querySelector('#agent-composer')");
      assert.equal(win.isVisible(), false);
      assert.equal(await js("typeof require"), "undefined");
      let boot = await js(
        "window.workbench.request({path:'/api/v2/bootstrap'})",
      );
      assert.deepEqual(boot.body.workspaces, []);
      passed.push(
        "empty profile defaults to projectless chat with restricted renderer",
      );
      if (process.env.HARNESS_TEST_HISTORY_PROCESS_SCROLL === "1") {
        const request=(path,body)=>js(`window.workbench.request(${JSON.stringify({path,body,method:"POST",requestId:require("node:crypto").randomUUID()})})`);
        await require("./accept_history_process_scroll.cjs")({js,win,wait,request,out,passed,holdScope});
        finish();return;
      }
      if (process.env.HARNESS_TEST_THREAD_READING === "1") {
        const request=(route,body)=>js(`window.workbench.request({path:${JSON.stringify(route)},method:"POST",body:${JSON.stringify(body)},requestId:crypto.randomUUID()})`);
        await require("./accept_thread_reading.cjs")({win,js,wait,click,request,out,passed,holdScope,setFixture:handler=>{projectActivityFixture=handler;}});
        finish();return;
      }
      if (process.env.HARNESS_TEST_READING_PANELS === "1") {
        const request=(route,body)=>js(`window.workbench.request({path:${JSON.stringify(route)},method:"POST",body:${JSON.stringify(body)},requestId:crypto.randomUUID()})`);
        await require("./accept_reading_panels.cjs")({win,js,wait,click,request,out,passed,setFixture:handler=>{projectActivityFixture=handler;}});
        finish();return;
      }
      if (process.env.HARNESS_TEST_SKILL_SOURCES === "1") {
        const request=(route,body)=>js(`window.workbench.request({path:${JSON.stringify(route)},method:"POST",body:${JSON.stringify(body)},requestId:crypto.randomUUID()})`);
        await require("./accept_skill_sources.cjs")({win,js,wait,request,out,passed});
        finish();return;
      }
      if (process.env.HARNESS_TEST_SEND_FEEDBACK === "1") {
        const request=(route,body)=>js(`window.workbench.request({path:${JSON.stringify(route)},method:"POST",body:${JSON.stringify(body)},requestId:crypto.randomUUID()})`);
        await require("./accept_send_feedback.cjs")({win,js,wait,input,click,request,out,passed,holdScope,
          setFixture:handler=>{projectActivityFixture=handler;}});
        finish();return;
      }
      if (process.env.HARNESS_TEST_NATIVE_CONVERSATION_UI === "1") {
        const request = (route, body) => js(`window.workbench.request({path:${JSON.stringify(route)},method:"POST",body:${JSON.stringify(body)},requestId:crypto.randomUUID()})`);
        await require("./accept_native_conversation_ui.cjs")({
          win, js, wait, click, input, request, out, passed,
          baseUrl: `http://127.0.0.1:${fixture.address().port}/v1`,
          setFixture: handler => { projectActivityFixture = handler; },
        });
        finish();return;
      }
      if(process.env.HARNESS_TEST_WORKROOM_SKELETON==='1'){
        const request=(route,body)=>js(`window.workbench.request({path:${JSON.stringify(route)},method:"POST",body:${JSON.stringify(body)},requestId:crypto.randomUUID()})`);
        await require('./accept_project_workroom.cjs')({win,js,wait,request,out,passed,calls:()=>calls});
        finish();return;
      }
      if (process.env.HARNESS_TEST_CHECK_CONTRACT === "1") {
        const request = (route, body) => js(`window.workbench.request({path:${JSON.stringify(route)},method:"POST",body:${JSON.stringify(body)},requestId:crypto.randomUUID()})`);
        if(process.env.HARNESS_TEST_PROBE_INTERFACE==='1'){
          if(process.env.HARNESS_TEST_WORKER_EXAMPLES==='1'){
            await require('./accept_worker_examples.cjs')({win,js,wait,request,out,passed,setFixture:handler=>{projectActivityFixture=handler;}});
            finish();return;
          }
          if(process.env.HARNESS_TEST_WORKER_CONTRACT==='1'||process.env.HARNESS_TEST_WORKER_LIFETIME==='1'||process.env.HARNESS_TEST_NATIVE_CHILDREN==='1'){
            const suite=process.env.HARNESS_TEST_WORKER_LIFETIME==='1'?'./accept_worker_lifetime.cjs':
              process.env.HARNESS_TEST_WORKER_CONTRACT==='1'?'./accept_worker_contract.cjs':'./accept_native_children.cjs';
            await require(suite)({win,js,wait,request,out,passed,setFixture:handler=>{projectActivityFixture=handler;},restartBackend:async()=>{
              assert.ok(probeOwnedBackend?.pid);const child=probeOwnedBackend;
              await new Promise(resolve=>{child.once('exit',resolve);child.kill('SIGKILL');});
              const result=await js('window.workbench.reconnect()');assert.equal(result.connected,true);assert.equal(result.restarted,true);
            }});
            finish();return;
          }
          if(process.env.HARNESS_TEST_MEMORY_RELIABILITY==='1'){
            await require('./accept_memory_reliability.cjs')({win,js,wait,request,out,passed,setFixture:handler=>{projectActivityFixture=handler;},restartBackend:async()=>{
              assert.ok(probeOwnedBackend?.pid);const child=probeOwnedBackend;
              await new Promise(resolve=>{child.once('exit',resolve);child.kill('SIGKILL');});
              const result=await js('window.workbench.reconnect()');assert.equal(result.connected,true);assert.equal(result.restarted,true);
            }});
            finish();return;
          }
          if(process.env.HARNESS_TEST_CONTEXT_REGISTRY==='1'){
            await require(process.env.HARNESS_TEST_HISTORY_COMPACTION==='1'?'./accept_history_compaction.cjs':process.env.HARNESS_TEST_TOOL_SPILL==='1'?'./accept_tool_spill.cjs':process.env.HARNESS_TEST_CONTEXT_PROJECTION==='1'?'./accept_context_projection.cjs':'./accept_context_registry.cjs')({win,js,wait,request,out,passed,setFixture:handler=>{projectActivityFixture=handler;},restartBackend:async()=>{
              assert.ok(probeOwnedBackend?.pid);const child=probeOwnedBackend;
              await new Promise(resolve=>{child.once('exit',resolve);child.kill('SIGKILL');});
              const result=await js('window.workbench.reconnect()');assert.equal(result.connected,true);assert.equal(result.restarted,true);
            }});
            finish();return;
          }
          await require(process.env.HARNESS_TEST_MODEL_OBSERVATION==='1'?'./accept_model_observation.cjs':process.env.HARNESS_TEST_WORKING_CORRECTIONS==='1'?'./accept_working_corrections.cjs':process.env.HARNESS_TEST_SHELL_FACTS==='1'?'./accept_shell_facts.cjs':process.env.HARNESS_TEST_RECORD_PROVENANCE==='1'?'./accept_record_provenance.cjs':process.env.HARNESS_TEST_WORKROOM_RECOVERY==='1'?'./accept_test_workroom_recovery.cjs':process.env.HARNESS_TEST_WORKROOM==='1'?'./accept_test_workroom.cjs':process.env.HARNESS_TEST_CONTEXT_REFRESH==='1'?'./accept_context_refresh.cjs':'./accept_probe_interface.cjs')({win,js,wait,request,out,passed,setFixture:handler=>{projectActivityFixture=handler;},restartBackend:async()=>{
            assert.ok(probeOwnedBackend?.pid);const child=probeOwnedBackend;
            await new Promise(resolve=>{child.once('exit',resolve);child.kill('SIGKILL');});
            const result=await js('window.workbench.reconnect()');assert.equal(result.connected,true);assert.equal(result.restarted,true);
          }});
          finish();return;
        }
        if(process.env.HARNESS_TEST_FIXTURE_CONTRACT==='1'){
          await require(process.env.HARNESS_TEST_SELECTOR_FACTS==='1'?'./accept_failed_selectors.cjs':'./accept_fixture_contract.cjs')({win,js,wait,request,out,passed,setFixture:handler=>{projectActivityFixture=handler;}});
          finish();return;
        }
        await require(process.env.HARNESS_TEST_FACTUAL_RECEIPTS === '1' ? './accept_factual_receipts.cjs' : process.env.HARNESS_TEST_SHORT_CHECKS === '1' ? './accept_short_checks.cjs' : process.env.HARNESS_TEST_ASYNC_CHECKS === '1' ? './accept_async_checks.cjs' : process.env.HARNESS_TEST_PENDING_CONTEXT === '1' ? './accept_pending_context.cjs' : process.env.HARNESS_TEST_EXPLORATION_SLIMMING === '1' ? './accept_l0_exploration_slimming.cjs' : process.env.HARNESS_TEST_CONTEXT_WORK === '1' ? './accept_context_work.cjs' : process.env.HARNESS_TEST_CHECK_PREPARATION === '1' ? './accept_check_preparation.cjs' : './accept_direct_check_contract.cjs')({win,js,wait,request,out,passed,setFixture:handler=>{projectActivityFixture=handler;},restartBackend:async()=>{
          assert.ok(probeOwnedBackend?.pid);const child=probeOwnedBackend;
          await new Promise(resolve=>{child.once('exit',resolve);child.kill('SIGKILL');});
          const result=await js('window.workbench.reconnect()');assert.equal(result.connected,true);
        }});
        finish();
        return;
      }
      if (process.env.HARNESS_TEST_STRICT_CONTEXT === "1") {
        const request = (route, body) => js(`window.workbench.request({path:${JSON.stringify(route)},method:"POST",body:${JSON.stringify(body)},requestId:crypto.randomUUID()})`);
        await require('./accept_strict_context.cjs')({win,js,wait,request,out,passed,setFixture:handler=>{projectActivityFixture=handler;}});
        finish();return;
      }
      if (process.env.HARNESS_TEST_INFORMATION_QUALITY === "1") {
        const request = (route, body) => js(`window.workbench.request({path:${JSON.stringify(route)},method:"POST",body:${JSON.stringify(body)},requestId:crypto.randomUUID()})`);
        await require('./accept_information_quality.cjs')({win,js,wait,request,out,passed,setFixture:handler=>{projectActivityFixture=handler;}});
        finish();
        return;
      }
      if (process.env.HARNESS_TEST_L0_SLIMMING === "1") {
        const request = (route, body) => js(`window.workbench.request({path:${JSON.stringify(route)},method:"POST",body:${JSON.stringify(body)},requestId:crypto.randomUUID()})`);
        await require('./accept_l0_tool_slimming.cjs')({win,js,wait,request,out,passed,setFixture:handler=>{projectActivityFixture=handler;}});
        finish();
        return;
      }
      if (process.env.HARNESS_TEST_L0_FOUNDATION === "1") {
        const request = (route, body) => js(`window.workbench.request({path:${JSON.stringify(route)},method:"POST",body:${JSON.stringify(body)},requestId:crypto.randomUUID()})`);
        await require('./accept_l0_foundation.cjs')({win,js,wait,request,out,passed,setFixture:handler=>{projectActivityFixture=handler;}});
        finish();
        return;
      }
      if (process.env.HARNESS_TEST_LIGHT_FILES === "1") {
        const request = (route, body) => js(`window.workbench.request({path:${JSON.stringify(route)},method:"POST",body:${JSON.stringify(body)},requestId:crypto.randomUUID()})`);
        await require("./accept_light_files.cjs")({win,js,wait,request,out,passed,
          setFixture:handler=>{projectActivityFixture=handler;}});
        finish();
        return;
      }
      if(process.env.HARNESS_TEST_NAVIGATION_POLISH === "1") {
        const write=(route,body)=>js(`window.workbench.request({path:${JSON.stringify(route)},method:"POST",body:${JSON.stringify(body)},requestId:crypto.randomUUID()})`);
        await require("./accept_navigation_polish.cjs")({win,js,wait,click,input,request:write,out,passed,setFixture:handler=>{projectActivityFixture=handler;}});
        finish();
        return;
      }
      if (githubOAuth) {
        await acceptGithubOAuth({js, wait, click, passed, fixture:githubOAuth});
        finish();
        return;
      }
      if (githubDevice) {
        await githubDeviceAcceptance({js,wait,click,input,passed,fixture:githubDevice,live:githubDeviceLive});
        finish();
        return;
      }
      if(process.env.HARNESS_TEST_SETTINGS_STORAGE === "1") {
        const write=(route,body)=>js('window.workbench.request({path:'+JSON.stringify(route)+',method:"POST",body:'+JSON.stringify(body)+',requestId:crypto.randomUUID()})');
        await require("./accept_settings_storage.cjs")({win,js,wait,click,input,request:write,out,passed,setFixture:handler=>{projectActivityFixture=handler;}});
        finish();
        return;
      }
      if (process.env.HARNESS_TEST_PILOT_WINDOW === "1") {
        const savedRoot = process.env.HARNESS_TEST_ROOT;
        const close = () => {
          delete process.env.HARNESS_TEST_ROOT;
          try { win.close(); }
          finally { process.env.HARNESS_TEST_ROOT = savedRoot; }
        };
        const hide = win.hide.bind(win);
        let hidden = 0;
        win.hide = () => { hidden++; hide(); };
        assert.equal(await js("window.workbench.closeBehavior()"), "background");
        await input("STREAMING_REALTIME_FIXTURE");
        await click("发送");
        await wait("document.querySelector('#feed')?.textContent.includes('第一段实时输出。')");
        close();
        assert.equal(hidden, 1);
        assert.equal(win.isDestroyed(), false);
        assert.equal(win.isVisible(), false);
        await wait("document.querySelector('#feed')?.textContent.includes('第三段完成输出。')");
        passed.push("native Close hides the detached window to tray while the model stream continues");
        await assert.rejects(js("window.workbench.closeBehavior('invalid')"), /无效的窗口关闭方式/);
        assert.equal(await js("window.workbench.closeBehavior('quit')"), "quit");
        let requestedQuit = false;
        app.once("before-quit", () => { requestedQuit = true; });
        close();
        assert.equal(requestedQuit, true);
        assert.equal(hidden, 1);
        passed.push("window-close preference handles explicit exit via the owned-backend cleanup");
        finish();
        return;
      }
      if (process.env.HARNESS_TEST_EDIT_RECOVERY === "1") {
        const request = (route, body) => js(`window.workbench.request({path:${JSON.stringify(route)},method:"POST",body:${JSON.stringify(body)},requestId:crypto.randomUUID()})`);
        if (process.env.HARNESS_TEST_EXECUTOR_P0 === "1") {
          await require("./accept_executor_p0.cjs")({js, wait, request, out, passed,
            setFixture: handler => { projectActivityFixture = handler; }});
        }
        await require("./accept_edit_recovery.cjs")({ js, wait, request, out, passed,
          setFixture: handler => { projectActivityFixture = handler; },
        });
        finish();
        return;
      }
      if (process.env.HARNESS_TEST_NO_MODEL === "1") {
        await click("选择模型");
        await click("管理模型");
        await wait("!!document.querySelector('.settings-page')");
        assert.equal(calls, 0);
        assert.equal(win.isVisible(), false);
        passed.push(
          "unconfigured model offers working configuration entry without provider calls",
        );
        finish();
        return;
      }
      if (process.env.HARNESS_COMPILED_CORE) {
        const health = await js("window.workbench.request({path:'/api/health?full=1'})");
        assert.equal(path.resolve(health.body.paths.app), path.dirname(process.env.HARNESS_COMPILED_CORE));
        const modelState = await js("window.workbench.request({path:'/api/models'})");
        assert.equal(modelState.body.profiles.length, 0);
        await click("选择模型");
        await click("管理模型");
        await wait("!!document.querySelector('[aria-label=模型供应商]')");
        await js("(()=>{const s=document.querySelector('[aria-label=模型供应商]');s.value='custom';s.dispatchEvent(new Event('change',{bubbles:true}));})()");
        const field = (selector, value) => js(`(()=>{const e=document.querySelector(${JSON.stringify(selector)});Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,${JSON.stringify(value)});e.dispatchEvent(new Event('input',{bubbles:true}));})()`);
        await field('input[placeholder="API 地址"]', `http://127.0.0.1:${fixture.address().port}/v1`);
        await field('input[placeholder="模型名称"]', "fixture");
        await field("input[type=password]", "local-fixture");
        await click("保存模型");
        await wait("window.workbench.request({path:'/api/models'}).then(r=>r.body.profiles.some(p=>p.model==='fixture'&&p.has_key))");
        await click("关闭");
        passed.push("compiled core serves the isolated app directory and uses a key saved in the ordinary model settings");
      }
      await input("首聊测试");
      await click("创建会话");
      await wait("Array.from(document.querySelectorAll('button')).some(b=>(b.textContent==='发送'||b.getAttribute('aria-label')==='发送')&&!b.disabled)");
      const beforeComposition=calls;
      await js("(()=>{const e=document.querySelector('#agent-composer');e.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true,data:'首'}));e.dispatchEvent(new KeyboardEvent('keydown',{bubbles:true,key:'Enter',ctrlKey:true,isComposing:true,keyCode:229}));})()");
      await new Promise(r=>setTimeout(r,200));
      assert.equal(calls,beforeComposition);
      assert.equal(await js("document.querySelector('#agent-composer').value"),'首聊测试');
      await js("document.querySelector('#agent-composer').dispatchEvent(new CompositionEvent('compositionend',{bubbles:true,data:''}))");
      passed.push('Chinese IME composition does not submit on Ctrl+Enter or lose the draft');
      await click("发送");
      await wait(
        "document.querySelector('.agent-sidebar').textContent.includes('首聊测试')",
      );
      await wait(
        "document.querySelector('.agent-messages').textContent.includes('本地测试模型')",
      );
      assert.ok(calls > 0);
      passed.push(
        "real first send reaches isolated local provider through Python session",
      );
      await wait("!document.querySelector('#state.live')");
      const stored = JSON.parse(
        fs.readFileSync(
          path.join(
            process.env.HARNESS_DATA,
            "runs",
            "workbench",
            "registry.json",
          ),
          "utf8",
        ),
      );
      const first = Object.values(stored.threads)[0];
      const sessionFile = path.join(
        process.env.HARNESS_DATA,
        "runs",
        first.id,
        "session.json",
      );
      const saved = JSON.parse(fs.readFileSync(sessionFile, "utf8"));
      assert.equal(
        path.resolve(saved.cwd),
        path.resolve(stored.workspaces[first.workspaceId].path),
      );
      if (process.env.HARNESS_COMPILED_CORE) {
        const loaded = new Promise(resolve => win.webContents.once("did-finish-load", resolve));
        win.webContents.reload();
        await loaded;
        await wait("document.querySelector('.agent-messages')?.textContent.includes('本地测试模型')");
      }
      await input("继续第二轮");
      await click("发送");
      await wait(
        "Array.from(document.querySelectorAll('.agent-messages article[data-history-run] .msg.user .body')).some(row=>row.textContent.includes('继续第二轮'))",
      );
      // The user bubble can be present before the provider receives a request.
      for (let attempt=0;calls<2&&attempt<120;attempt++) await new Promise(resolve=>setTimeout(resolve,100));
      await wait("!document.querySelector('#state.live')");
      assert.ok(calls >= 2);
      if (process.env.HARNESS_TEST_ROLE_LAYOUT === "1") {
        await input("标签页往返后保留的草稿");
        await click("新标签页");
        await click("浏览器");
        await wait("document.activeElement?.getAttribute('aria-label')==='网页地址'");
        assert.equal(await js("document.querySelector('.browser-pane h2').textContent"),"新标签页");
        assert.equal(await js("!!document.querySelector('.browser-pane nav,.browser-pane select,.browser-content')"),false);
        await js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}))");
        await wait("!document.querySelector('.browser-pane') && document.activeElement?.matches('.side-start input')");
        assert.equal(await js("document.querySelector('#agent-composer').value"),"标签页往返后保留的草稿");
        const originalSize=win.getContentSize();
        for(const [width,zoom] of [[1280,1],[940,1.5]]){
          win.setContentSize(width,800);
          win.webContents.setZoomFactor(zoom);
          await click("新标签页");
        await click("浏览器");
          await wait("document.activeElement?.getAttribute('aria-label')==='网页地址'");
          await js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
          assert.ok(await js("(()=>{const p=document.querySelector('.browser-pane'),r=p.getBoundingClientRect(),f=p.querySelector('form');return r.left>=0&&r.right<=innerWidth+1&&f.scrollWidth<=f.clientWidth+1;})()"));
          fs.writeFileSync(path.join(out,`new-tab-${width}-${zoom}.png`),(await win.webContents.capturePage()).toPNG());
          await click("收起浏览器");
        }
        win.webContents.setZoomFactor(1);
        win.setContentSize(...originalSize);
        await click("新标签页");
        await click("浏览器");
        await wait("document.activeElement?.getAttribute('aria-label')==='网页地址'");
        await js("(()=>{const e=document.activeElement;Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,'file:///fixture/blocked.html');e.dispatchEvent(new Event('input',{bubbles:true}));})()");
        await js("document.querySelector('.browser-pane form').requestSubmit()");
        await wait("document.querySelector('.browser-pane [role=alert]')?.textContent.includes('HTTPS')");
        assert.equal(await js("!!document.querySelector('.browser-content')"),false);
        await click("收起浏览器");
        await input("");
        passed.push("new tab opens on demand, fits default and narrow layouts, rejects file URLs, and preserves draft and focus");
        const original = first.id;
        {
          const title = JSON.stringify("默认 L0 流式回复验收");
          const {body:{id}} = await js(`window.workbench.request({path:'/api/v2/conversations/threads',method:'POST',requestId:crypto.randomUUID(),body:{title:${title}}})`);
          const row = `document.querySelector('[data-conversation-id="${id}"] > button')`;
          await wait(`!!(${row})`);
          await js(`${row}.click()`);
          await wait(`${row}?.getAttribute('aria-current')==='page' && !!document.querySelector('#agent-composer')`);
          const marker = "ROLE_LAYOUT_L0";
          await input(marker);
          await click("发送");
          await wait(`document.querySelector('.agent-messages')?.textContent.includes('EXECUTOR_${marker}')`, 45000);
          const block="document.querySelector('.conversation-timeline article[data-role=executor] .message-code-block')";
          await wait(`${block}?.textContent.includes('stream-start')&&!${block}?.textContent.includes('stream-end')`);
          await js(`window.firstStreamBlock=${block};${block}.querySelector('button[aria-pressed]').click()`);
          await wait(`!!${block}?.querySelector('.source-syntax-token') && !${block}?.textContent.includes('stream-end')`,5000);
          finishLayoutStream();
          await wait(`${block}?.textContent.includes('stream-end')`);
          assert.equal(await js(`${block}===window.firstStreamBlock`),true,"stream must retain the same code block");
          assert.equal(await js(`${block}.querySelector('button[aria-pressed]').getAttribute('aria-pressed')`),"true");
          assert.equal(await js(`${block}.querySelector('code').textContent.includes(String.fromCharCode(96,96))`),false);
          await wait(`${block}?.querySelector('.source-syntax-token')&&document.querySelector('.conversation-timeline').textContent.includes('流结束')`);
          fs.writeFileSync(path.join(out,'stream-code.png'),(await win.webContents.capturePage()).toPNG());
          const expectedCodeRoles = ["executor"];
          await wait(`document.querySelectorAll('.conversation-timeline article .message-code-block').length===${expectedCodeRoles.length}`,45000);
          assert.deepEqual(await js("[...document.querySelectorAll('.conversation-timeline article .message-code-block')].map(e=>e.closest('article').dataset.role)"),expectedCodeRoles);
          const progress = `window.workbench.request({path:'/api/v2/conversations/threads/${id}/progress'})`;
          await wait(`${progress}.then(r=>r.body.run?.roles.executor.state==='completed'&&!r.body.runtime.active)`, 45000);
          const {body:{run}} = await js(progress);
          assert.deepEqual(run.requestedRoles, {planner:false,executor:true,reviewer:false});
          assert.equal(run.crew, "l0");
          assert.equal(run.roles.planner.state, "not_run");
          assert.equal(run.roles.reviewer.state, "not_run");
          const phases = fs.readFileSync(path.join(process.env.HARNESS_DATA,"runs",id,"events.jsonl"),"utf8").trim().split(/\r?\n/).map(line=>JSON.parse(line));
          assert.ok(phases.some(event=>event.act==="say"&&event.role==="executor"&&
            event.reviewNotes?.some(note=>note.text==="实际核对本轮插件清单"&&note.actions.length===1)));
          assert.ok(phases.filter(event=>event.act==="say"||event.act==="agent_message_chunk")
            .every(event=>!String(event.text).includes("harness-review-notes")));
          const audit=await js(`window.workbench.request({path:'/api/v2/conversations/threads/${id}/evidence/summary/round?run=${run.id}'})`);
          assert.ok(audit.body.roles.some(role=>role.role==="executor"&&role.notes.some(note=>note.basis==="record")));
          passed.push("the real executor stream strips a split metadata marker and indexes the note with an actual action receipt");
        }
        await js(`document.querySelector('[data-conversation-id="${original}"] > button').click()`);
        await wait(`document.querySelector('[data-conversation-id="${original}"] > button')?.getAttribute('aria-current')==='page'`);
      }
      if(process.env.HARNESS_TEST_PRESENTATION_APPROVAL==="1" || process.env.HARNESS_TEST_APPROVAL_LAYOUT==="1"){
        const threadRoute = "/api/v2/conversations/threads";
        const { status, body: approvalThread } = await js(`window.workbench.request({path:${JSON.stringify(threadRoute)},method:"POST",body:{title:"原生审批布局"},requestId:crypto.randomUUID()})`);
        assert.equal(status, 200);
        const row = `document.querySelector('[data-conversation-id="${approvalThread.id}"] > button')`;
        await wait(`!!${row}`);
        await js(`${row}.click()`);
        await wait(`${row}.getAttribute('aria-current')==='page'`);
        const approval="document.querySelector('[aria-label=安全批准请求]')";
        const progress=`window.workbench.request({path:'${threadRoute}/${approvalThread.id}/progress'})`;
        for(const decision of ["拒绝","批准这一次"]){
          await input("PLUGIN_APPROVAL_FIXTURE");
          await click("发送");
          await wait(`${approval}?.textContent.includes('plugin-install')&&!${approval}.querySelector('button').disabled`);
          const centerGap=await js(`(()=>{
            const center=node=>{const {left,right}=node.getBoundingClientRect();return (left+right)/2};
            return Math.abs(center(${approval})-center(document.querySelector('.legacy-composer')));
          })()`);
          assert.ok(centerGap<=1, "the active approval card shares the composer center");
          const waiting=await js(progress);
          assert.equal(waiting.body.runtime.active,true);
          const before=calls;
          await new Promise(resolve=>setTimeout(resolve,650));
          assert.equal(calls,before,"no model call while the exact plugin action is waiting");
          await click(decision);
          await wait(`!${approval}`);
          if(decision==="拒绝"){
            await wait(`${progress}.then(r=>!r.body.runtime.active&&r.body.run?.roles.executor.state==='waiting_human')`);
            assert.equal(calls,before);
          } else {
            await wait("document.querySelector('.agent-messages')?.textContent.includes('APPROVED_PLUGIN_INSTALLED')");
          }
        }
        passed.push("composer automatically shows real GitHub package approval, waits without further calls, stops on denial and installs only after approval");
        await js(`document.querySelector('[data-conversation-id="${first.id}"] > button').click()`);
        await wait(`document.querySelector('[data-conversation-id="${first.id}"] > button')?.getAttribute('aria-current')==='page'`);
      }
      if (process.env.HARNESS_TEST_THOUGHT_CONTEXT === "1") {
        const route = `/api/v2/conversations/threads/${first.id}`;
        const get = suffix => `window.workbench.request({path:${JSON.stringify(route + suffix)}})`;
        const limit = 131072;
        const slider = "document.querySelector('.context-popover input[type=range]')";
        await click("上下文用量");
        await wait(`${slider}?.checkVisibility() && !${slider}.disabled`);
        const before = (await js(get("/execution"))).body.next;
        assert.equal(before.contextLimit, 0);
        await js(`${slider}.scrollIntoView({block:'nearest'})`);
        const drag = await js(`(() => {
          const input = ${slider}, bounds = input.getBoundingClientRect(), thumbRadius = 7;
          const travel = bounds.width - thumbRadius * 2;
          return {start:bounds.left + thumbRadius, target:bounds.left + thumbRadius + travel / Number(input.max),
            y:bounds.top + bounds.height / 2};
        })()`);
        const pointer = win.webContents.debugger;
        pointer.attach("1.3");
        const mouse = (type, x) => pointer.sendCommand("Input.dispatchMouseEvent", {
          type, x, y:drag.y, button:"left", buttons:type === "mouseReleased" ? 0 : 1,
          clickCount:type === "mouseMoved" ? 0 : 1,
        });
        try {
          await mouse("mousePressed", drag.start);
          await mouse("mouseMoved", drag.target);
          await wait(`${slider}?.getAttribute('aria-valuetext') === '${limit} token'`);
          await new Promise(resolve => setTimeout(resolve, 550));
          const held = (await js(get("/execution"))).body.next;
          assert.equal(held.contextLimit, before.contextLimit, "Drag must not change the stored limit before release");
          assert.equal(held.revision, before.revision);
        } finally {
          try { await mouse("mouseReleased", drag.target); }
          finally { pointer.detach(); }
        }
        await wait(`${get("/execution")}.then(r => r.status === 200 && r.body.next.contextLimit === ${limit})`);
        await wait(`!${slider}?.disabled`);
        await click("关闭上下文用量");
        await input("THOUGHT_CONTEXT_FIXTURE");
        await click("发送");
        const liveThought = "[...document.querySelectorAll('article.activity summary')].find(e=>e.textContent.includes('正在梳理当前步骤'))";
        try {
          await wait(`(${liveThought})?.checkVisibility()`);
          await js(`(() => { const summary = ${liveThought}; if (summary.getAttribute('aria-expanded') === 'false') summary.click(); })()`);
          await wait("Array.from(document.querySelectorAll('.thought-block')).some(e => e.checkVisibility() && e.textContent.includes('思考开头标记'))");
          assert.equal((await js(get("/progress"))).body.runtime.active, true);
          assert.equal(await js("Array.from(document.querySelectorAll('.thought-block')).some(e => e.textContent.includes('思考末尾标记'))"), false);
          assert.equal(typeof releaseContextThought, "function");
          assert.equal(thoughtContextWire.toolOffered, true);
          await js(`(${liveThought}).click()`);
          await wait(`(${liveThought})?.getAttribute('aria-expanded') === 'false'`);
        } finally {
          releaseContextThought?.();
        }
        const processDetail = "[...document.querySelectorAll('article.message')].find(row=>row.dataset.role==='executor'&&row.innerText.includes('THOUGHT_CONTEXT_DONE'))?.closest('.role-rail')?.querySelector('.conversation-process')";
        await wait(`(${processDetail})?.open===false`);
        assert.equal(thoughtContextWire.receipt?.ok, true, JSON.stringify(thoughtContextWire));
        assert.match(thoughtContextWire.receipt.text, /THOUGHT_CONTEXT_FIXTURE/);
        await js(`(${processDetail}).querySelector(':scope > summary').click()`);
        await wait(`(${processDetail})?.open===true`);
        const thoughtDetail = `Array.from((${processDetail})?.querySelectorAll('article.activity details.step-disclosure') ?? []).find(e => e.querySelector('.conversation-step-label')?.textContent === '思考详情')`;
        const receiptDetail = `Array.from((${processDetail})?.querySelectorAll('article.activity details.step-disclosure') ?? []).find(e => e.querySelector('[aria-label="审查这次调用"]'))`;
        await wait(`(${thoughtDetail})?.checkVisibility() && (${receiptDetail})?.checkVisibility()`);
        assert.ok(await js(`(${thoughtDetail}).compareDocumentPosition(${receiptDetail}) & Node.DOCUMENT_POSITION_FOLLOWING`));
        await js(`(${thoughtDetail}).querySelector(':scope > summary').click()`);
        await wait(`Array.from((${thoughtDetail})?.querySelectorAll('.thought-block') ?? []).some(e => e.innerText.includes('思考末尾标记') && e.scrollHeight > e.clientHeight && e.clientHeight > 0 && parseFloat(getComputedStyle(e.closest('.tool-call-body')).borderInlineStartWidth) > 0)`);
        await js(`(${receiptDetail}).querySelector(':scope > summary').click()`);
        await wait(`(${receiptDetail})?.querySelector('.tool-call-log')?.textContent.includes('THOUGHT_CONTEXT_FIXTURE')`);
        passed.push("live reasoning is incremental and remains scrollable before its verified tool action when the completed process is reopened");
        await click("上下文用量");
        await wait("!!document.querySelector('.context-popover .context-usage-bar')&&document.querySelector('.context-popover').textContent.includes('系统提示词')");
        await wait(`${slider}?.getAttribute('aria-valuetext') === '${limit} token'`);
        const {body: usage} = await js(get("/context"));
        assert.equal(usage.snapshot.capacity.capacity, limit);
        assert.ok(usage.snapshot.capacity.breakdown.system > 0);
        await js("document.querySelector('.context-popover').dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}))");
        assert.equal(await js("document.activeElement.id"),"ctxbtn");
        await click("上下文用量");await click("查看详细记录");
        await wait("document.querySelector('dialog[open] select[aria-label=\"上下文请求快照\"]')?.value.length > 0");
        await click("返回对话");
        passed.push("context slider persists only on pointer release at 131072 tokens; the popup shows real usage and opens the saved request details");
      }
      if (process.env.HARNESS_TEST_STREAMING === "1") {
        await input("STREAMING_REALTIME_FIXTURE");
        await click("发送");
        await wait("document.querySelector('.agent-messages')?.textContent.includes('第一段实时输出。')");
        assert.equal(await js("document.querySelector('.agent-messages')?.textContent.includes('第三段完成输出。')"),false,
          "UI must show the first model chunk before the final chunk exists");
        await wait("document.querySelector('.agent-messages')?.textContent.includes('第三段完成输出。')");
        passed.push("isolated real Electron conversation reveals model output before completion");
        await wait("!document.querySelector('#state.live')");
        await input("STREAMING_BURST_FIXTURE");
        await click("发送");
        await wait("document.querySelector('.agent-messages')?.textContent.includes('BURST_')");
        assert.equal(await js("document.querySelector('.agent-messages')?.textContent.includes('中'.repeat(1500))"),false,
          "a completed answer first seen at its final event must still reveal progressively");
        await wait("document.querySelector('.agent-messages')?.textContent.includes('中'.repeat(1500))");
        passed.push("a fast completed answer reveals progressively instead of appearing at once");
        await wait("!document.querySelector('#state.live')");
        await input("CHOICE_PROMPT_FIXTURE");
        await click("发送");
        await wait("document.querySelector('[aria-label=需要你的选择]')?.textContent.includes('选一个方案')");
        assert.equal(await js("document.querySelectorAll('.composer-question-options button').length"),2);
        await click("按方案甲继续。");
        await wait("document.querySelector('.agent-messages')?.textContent.includes('按方案甲继续。')");
        await wait("!document.querySelector('[aria-label=需要你的选择]')");
        await wait("!document.querySelector('#state.live')");
        await input("CHOICE_PROMPT_FIXTURE");
        await click("发送");
        await wait("!!document.querySelector('[aria-label=需要你的选择]')");
        await input("我想按自定义方案继续。");
        await click("发送");
        await wait("document.querySelector('.agent-messages')?.textContent.includes('我想按自定义方案继续。')");
        await wait("!document.querySelector('[aria-label=需要你的选择]')");
        passed.push("question choices float above the composer and custom replies remain usable");
        const historyThread=(await js("window.workbench.request({path:'/api/v2/conversations/threads',method:'POST',requestId:crypto.randomUUID(),body:{title:'长输出历史验收'}})")).body;
        const historyPath=path.join(process.env.HARNESS_DATA,'runs',historyThread.id,'events.jsonl');
        let seq=0;try{seq=JSON.parse(fs.readFileSync(historyPath,'utf8').trim().split(/\r?\n/).at(-1)).seq;}catch{}
        const runId='f'.repeat(32),at=Date.now()/1000;
        const rows=[{act:'user',role:'user',text:'HISTORY_ORIGINAL_USER'}];
        for(let i=0;i<620;i++)rows.push({act:'agent_message_chunk',role:'reviewer',kind:'say',turn:1,text:'片段'});
        rows.push({act:'say',role:'reviewer',text:'HISTORY_REVIEW_FINAL'},{act:'end',status:'success'});
        fs.appendFileSync(historyPath,rows.map(row=>JSON.stringify({...row,seq:++seq,at,run_id:runId})).join('\n')+'\n');
        await wait(`!!document.querySelector('[data-conversation-id="${historyThread.id}"] > button')`);
        await js(`document.querySelector('[data-conversation-id="${historyThread.id}"] > button').click()`);
        const reloaded=new Promise(resolve=>win.webContents.once('did-finish-load',resolve));win.webContents.reload();await reloaded;
        await wait("document.querySelector('.agent-messages')?.textContent.includes('HISTORY_ORIGINAL_USER')",15000);
        await wait("document.querySelector('.agent-messages')?.textContent.includes('HISTORY_REVIEW_FINAL')");
        assert.equal(await js("document.querySelector('.agent-dialogue').textContent.includes('返回最新')"),false);
        passed.push("long reviewer stream keeps the original user turn in one feed without return-latest navigation");
        await js(`document.querySelector('[data-conversation-id="${first.id}"] > button').click()`);
        await wait(`document.querySelector('[data-conversation-id="${first.id}"] > button')?.getAttribute('aria-current')==='page'`);
      }
      if (process.env.HARNESS_TEST_STAGES === "1") {
        await wait(
          `(async()=>{const r=await window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/progress'});return !r.body.runtime.active&&r.body.runtime.state==='completed';})()`,
        );
        const resumed = await js(
          `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/progress'})`,
        );
        const currentSaved = JSON.parse(fs.readFileSync(sessionFile, "utf8"));
        assert.notEqual(currentSaved.run_id, saved.run_id);
        assert.equal(currentSaved.run_id, resumed.body.runtime.run_id);
        assert.equal(resumed.body.runtime.outcome, "success");
      }
      passed.push(
        "first turn and resumed second turn retain the private execution directory",
      );
      const request = (route, body) =>
        js(
          `window.workbench.request(${JSON.stringify({ path: route, method: "POST", requestId: "scope-" + require("node:crypto").randomUUID(), body })})`,
        );
      const enableFixtureFullAccess = async () => {
        const current = await js("window.workbench.request({path:'/api/v2/permissions'})");
        if (current.body.mode === "full") return;
        const saved = await request("/api/v2/permissions", {
          mode:"full", expectedRevision:current.body.revision, confirm:true,
        });
        assert.equal(saved.status, 200, JSON.stringify(saved.body));
      };
      const openEvidence = async (id) => {
        const call = '.conversation-timeline article[data-conversation-item-id$=":action:'+id+'"] button[aria-label="审查这次调用"]';
        if (await js(`!!document.querySelector(${JSON.stringify(call)})`))
          await js(`document.querySelector(${JSON.stringify(call)}).click()`);
        else {
          await click("审查工具步骤");
          await click("全部步骤");
          const rows = (
            await js(
              `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/evidence'})`,
            )
          ).body.actions;
          const index = rows.findIndex((a) => a.id === id);
          assert.ok(
            index >= 0,
            "specific action must remain in bounded audit page",
          );
          await wait(
            `document.querySelectorAll('[aria-label=工具证据审查] li button').length>${index}`,
          );
          await js(
            `document.querySelectorAll('[aria-label=工具证据审查] li button')[${index}].click()`,
          );
        }
        await wait("!!document.querySelector('[aria-label=工具动作详情]')");
      };
      const project = await request("/api/v2/projects", { name: "资料项目" });
      assert.equal(project.status, 200);
      const returnToFirstConversation = async () => {
        const firstRow = `document.querySelector('.agent-sidebar [data-conversation-id="${first.id}"] > button')`;
        const collapsedProject = `document.querySelector('.agent-sidebar [data-project-group="${project.body.id}"] .sidebar-project-toggle[aria-expanded="false"]')`;
        // Leaving the project's conversations can collapse its group and unmount the row.
        await wait(`!!(${firstRow}) || !!(${collapsedProject})`);
        await js(`if (!(${firstRow})) (${collapsedProject})?.click()`);
        await wait(`(${firstRow})?.disabled === false`);
        await js(`(${firstRow}).click()`);
        await wait(`(${firstRow})?.getAttribute('aria-current') === 'page'`);
      };
      const docs = path.join(out, "documents");
      fs.mkdirSync(docs);
      fs.writeFileSync(path.join(docs, "note.txt"), "project-scoped source");
      const resource = await request(
        "/api/v2/projects/" + project.body.id + "/resources",
        { path: docs, kind: "documents" },
      );
      assert.equal(resource.body.permission, "none");
      const scopePath = `/api/v2/conversations/threads/${first.id}/scope`;
      const getScope = () => js(`window.workbench.request({path:${JSON.stringify(scopePath)}})`);
      const setScope = (...resourceIds) => request(scopePath, {projectId: project.body.id, resourceIds});
      const setGrant = (id, permission, options = {}) => request(
        `/api/v2/projects/${project.body.id}/resources/${id}/permission`,
        {permission, ...options, ...(permission === "read" ? {confirm: true} : {})},
      );
      assert.equal((await setScope()).status, 200);
      assert.equal((await getScope()).body.projectId, project.body.id);
      assert.equal((await setScope(resource.body.id)).body.code, "resource_denied");
      const reloadConversation = async () => {
        const loaded = new Promise(resolve => win.webContents.once("did-finish-load", resolve));
        win.webContents.reload();
        await loaded;
        await wait("!!document.querySelector('form.cmain #agent-composer')");
      };
      const attachReferenceFolder = async (folder) => {
        const showOpen = dialog.showOpenDialog;
        dialog.showOpenDialog = async (_window, options) => {
          assert.ok(options.properties.includes("openDirectory"));
          return {canceled: false, filePaths: [folder]};
        };
        try {
          await click("添加到消息");
          const option = "Array.from(document.querySelectorAll('#composer-add-actions button')).find(b=>!b.disabled&&b.querySelector('strong')?.textContent==='附加参考文件夹')";
          await wait(`!!(${option})`);
          await js(`(${option}).click()`);
          await wait(`document.body.textContent.includes(${JSON.stringify("已附加参考文件夹：" + path.basename(folder))})`);
        } finally {
          dialog.showOpenDialog = showOpen;
        }
      };
      await reloadConversation();
      await attachReferenceFolder(docs);
      const grantedScope = (await getScope()).body.resources.find(item => item.id === resource.body.id);
      assert.ok(grantedScope, "the composer attaches the existing resource");
      assert.equal(grantedScope.permission, "read");
      assert.equal(Boolean(grantedScope.write), false);
      assert.equal(Boolean(grantedScope.execute), false);
      await click("添加到消息");
      await click("移除参考文件夹 documents");
      const waitUnselected = (id) => wait(
        `window.workbench.request({path:${JSON.stringify(scopePath)}}).then(r=>!r.body.resources.some(item=>item.id===${JSON.stringify(id)}))`,
      );
      await waitUnselected(resource.body.id);
      assert.equal((await setScope(resource.body.id)).status, 200);
      assert.equal((await setGrant(resource.body.id, "none")).status, 200);
      assert.equal((await getScope()).body.resources.find(item => item.id === resource.body.id)?.permission, "none");
      assert.equal((await setScope()).status, 200);
      assert.equal(fs.existsSync(path.join(docs, "note.txt")), true);
      passed.push(
        "composer reference folder grants read access and removes selection without touching originals; historical direct revocation remains verifiable",
      );
      if (process.env.HARNESS_TEST_READING_REPAIRS === "1") {
        await require('./accept_review_fixes.cjs')({js, wait, click, input, request, passed, out, first, holdScope});
        await enableFixtureFullAccess();
        await require('./accept_image_event_cards.cjs')({win, js, wait, click, request, out, passed, zoomOnly:true,
          setFixture: handler => {projectActivityFixture=handler;}});
        finish();return;
      }
      if (process.env.HARNESS_TEST_ATTACHMENTS === "1") {
        const codeReference = path.join(out, "existing-code-reference");
        fs.mkdirSync(codeReference);
        const {body: existingCode, status: codeStatus} = await request(
          `/api/v2/projects/${project.body.id}/resources`, {path: codeReference, kind: "code"},
        );
        assert.equal(codeStatus, 200);
        assert.equal((await setGrant(existingCode.id, "read", {write: true, execute: true})).status, 200);
        await reloadConversation();
        await attachReferenceFolder(codeReference);
        const codeScope = (await getScope()).body.resources.find(item=>item.id===existingCode.id);
        assert.ok(codeScope, "re-attaching the code directory must reuse its original resource ID");
        assert.deepEqual([codeScope.kind, codeScope.permission, codeScope.write, codeScope.execute],
          ["code", "read", true, true]);
        await click("添加到消息");
        await click("移除参考文件夹 existing-code-reference");
        await waitUnselected(existingCode.id);
        passed.push("adding an already authorized code folder preserves read, write and execute grants");
        const attachmentRoute = `/api/v2/conversations/threads/${first.id}/attachments`;
        const attachmentGetter = `window.workbench.request({path:${JSON.stringify(attachmentRoute)}})`;
        const composerFile = "document.querySelector('form.cmain input[type=file]')";
        const card = (name) =>
          `Array.from(document.querySelectorAll('.message-attachment')).find(item=>item.querySelector('.attachment-name')?.textContent===${JSON.stringify(name)})`;
        const pickAttachment = async (name, type, parts) => {
          await wait(`!!(${composerFile})`);
          await js(`(()=>{const files=new DataTransfer();files.items.add(new File(${parts},${JSON.stringify(name)},{type:${JSON.stringify(type)}}));const input=${composerFile};input.files=files.files;input.dispatchEvent(new Event('change',{bubbles:true}));})()`);
        };
        const openAttachment = async (name) => {
          const tile = card(name);
          await wait(`(${tile})?.getAttribute('data-clickable')==='true'`);
          await js(`(${tile}).querySelector('.attachment-meta').click()`);
          await wait(`!!Array.from(document.querySelectorAll('dialog[open]')).find(dialog=>dialog.getAttribute('aria-label')===${JSON.stringify(name)})`);
        };
        const waitRemoved = (id) => wait(
          `(${attachmentGetter}).then(r=>!r.body.attachments.some(item=>item.id===${JSON.stringify(id)}))`,
          15000,
        );
        const committed = (fault) => Promise.race([
          fault.committed,
          new Promise((_, reject) => setTimeout(() => reject(Error("Attachment commit not observed: " + fault.name)), 10000).unref()),
        ]);
        await pickAttachment("note.md", "text/markdown", JSON.stringify(["对话专属资料正文"]));
        await openAttachment("note.md");
        await wait("document.querySelector('dialog[open] .attachment-text-preview')?.textContent.includes('对话专属资料正文')");
        await js("document.querySelector('dialog[open][aria-label=\"note.md\"] > header button').click()");
        await wait("!document.querySelector('dialog[open][aria-label=\"note.md\"]')");
        const directFault = holdAttachmentCommit("cancelled.txt");
        try {
          await pickAttachment("cancelled.txt", "text/plain", JSON.stringify(["不保留的取消资料"]));
          const imported = await committed(directFault);
          assert.equal(imported.name, "cancelled.txt");
          await click("取消上传 cancelled.txt");
          await wait(`!(${card("cancelled.txt")})`);
          await waitRemoved(imported.id);
        } finally {
          directFault.release();
        }
        passed.push("cancelling a composer attachment after direct commit removes it even when the import reply is lost");

        const streamedFault = holdAttachmentCommit("activation-cancel.txt");
        try {
          await pickAttachment("activation-cancel.txt", "text/plain", "[new Uint8Array(2 * 1024 * 1024 + 1).fill(97)]");
          const imported = await committed(streamedFault);
          assert.equal(imported.name, "activation-cancel.txt");
          assert.equal(imported.bytes, 2 * 1024 * 1024 + 1);
          if (process.env.HARNESS_TEST_CANCEL_RECOVERY === "1") {
            lostRemovalId = imported.id;
            lostRemovalReplies = 3;
          }
          await click("取消上传 activation-cancel.txt");
          await waitRemoved(imported.id);
          const isPending = `(JSON.parse(localStorage.getItem(${JSON.stringify("workbench-v2-attachment-cancel-" + first.id)}) || "[]")).includes(${JSON.stringify(imported.id)})`;
          if (process.env.HARNESS_TEST_CANCEL_RECOVERY === "1") {
            assert.ok(lostRemovalReplies < 3, "cancellation must commit before reload");
            assert.equal(await js(isPending), true, "unconfirmed cancellation ID must survive reload");
          }
          await reloadConversation();
          await waitRemoved(imported.id);
          await wait(`!(${card("activation-cancel.txt")})`);
          if (process.env.HARNESS_TEST_CANCEL_RECOVERY === "1") {
            await wait(`!(${isPending})`, 12000);
          }
        } finally {
          streamedFault.release();
        }
        if (process.env.HARNESS_TEST_CANCEL_RECOVERY === "1") {
          await input("取消附件后仍可发送");
          await wait("document.querySelector('#go')?.disabled === false", 12000);
          assert.equal(lostRemovalReplies, 0);
          passed.push("lost cancellation replies recover after reload and re-enable send");
        }
        passed.push("cancelling during stream activation survives renderer reload and reconciles cleanup");
        const imagePath = path.join(out, "fixture.png");
        require("node:child_process").execFileSync(
          process.env.HARNESS_PYTHON,
          [
            "-c",
            'from PIL import Image; import sys; Image.new("RGB",(3,2),"red").save(sys.argv[1])',
            imagePath,
          ],
          { windowsHide: true },
        );
        const image = await request(
          "/api/v2/conversations/threads/" + first.id + "/attachments",
          {
            name: "fixture.png",
            data: fs.readFileSync(imagePath).toString("base64"),
          },
        );
        assert.equal(image.status, 200);
        attachmentTarget = image.body;
        const readyAfterImport = new Promise((r) =>
          win.webContents.once("did-finish-load", r),
        );
        win.webContents.reload();
        await readyAfterImport;
        await wait("!!document.querySelector('#agent-composer')");
        await input("请读取上传图片验证");
        await wait(
          "!Array.from(document.querySelectorAll('button')).find(b=>(b.textContent==='发送'||b.getAttribute('aria-label')==='发送'))?.disabled",
        );
        await click("发送");
        await wait(
          "document.querySelector('.agent-messages').textContent.includes('夹具已收到真实图片')",
        );
        assert.equal(sawImage, true);
        attachmentTarget = null;
        await wait("!document.querySelector('#state.live')");
        passed.push(
          "composer imports and previews private text; real scoped image tool delivers image payload to local provider",
        );
        if (process.env.HARNESS_TEST_DOCUMENTS === "1") {
          const docxPath = path.join(out, "source.docx");
          require("node:child_process").execFileSync(
            process.env.HARNESS_PYTHON,
            [
              "-c",
              'from zipfile import ZipFile;import sys\nwith ZipFile(sys.argv[1],"w") as z:\n z.writestr("[Content_Types].xml","<Types/>")\n z.writestr("word/document.xml",\'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>First paragraph</w:t></w:r></w:p><w:p><w:r><w:t>Traceable second paragraph</w:t></w:r></w:p></w:body></w:document>\')',
              docxPath,
            ],
            { windowsHide: true },
          );
          const docxBytes = fs.readFileSync(docxPath).toString("base64");
          await pickAttachment("source.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            `[Uint8Array.from(atob(${JSON.stringify(docxBytes)}), character => character.charCodeAt(0))]`);
          await openAttachment("source.docx");
          await wait("document.querySelector('dialog[open][aria-label=\"source.docx\"] [aria-label=\"文档解析 source.docx\"]')?.textContent.includes('完成')");
          const imported = (await js(attachmentGetter)).body.attachments.find(item=>item.name==="source.docx");
          assert.ok(imported?.hash);
          assert.equal(await js("document.querySelectorAll('dialog[open][aria-label=\"source.docx\"]').length"), 1);
          await js(
            "Array.from(document.querySelectorAll('[aria-label=\"文档解析 source.docx\"] button')).find(b=>b.textContent==='查看来源').click()",
          );
          await wait("!!document.querySelector('[aria-label=文档来源预览]')");
          await js(
            "Array.from(document.querySelectorAll('[aria-label=文档来源预览] button')).find(b=>b.textContent==='paragraph-2').click()",
          );
          await wait(
            "document.querySelector('[aria-label=文档来源预览] pre')?.textContent==='Traceable second paragraph'",
          );
          assert.ok(
            await js(
              `document.querySelector('[aria-label=文档来源预览]').textContent.includes(${JSON.stringify(imported.hash)})`,
            ),
          );
          const fresh = new Promise((r) =>
            win.webContents.once("did-finish-load", r),
          );
          win.webContents.reload();
          await fresh;
          await wait("!!document.querySelector('#agent-composer')");
          documentTarget = imported;
          await input("请读取文档第二段并引用来源");
          await wait(
            "!Array.from(document.querySelectorAll('button')).find(b=>(b.textContent==='发送'||b.getAttribute('aria-label')==='发送'))?.disabled",
          );
          await click("发送");
          await wait(
            "document.querySelector('.agent-messages').textContent.includes('文档来源 paragraph-2: Traceable second paragraph')",
          );
          await wait(
            "!document.querySelector('#state.live')",
          );
          documentTarget = null;
          passed.push(
            "bounded DOCX parser exposes paragraph/hash source preview and real Agent tool citation",
          );
        }
      }
      if (process.env.HARNESS_TEST_ARTIFACTS === "1") {
        artifactScenario = true;
        await input("请生成报告并修订为第二版");
        await wait(
          "!Array.from(document.querySelectorAll('button')).find(b=>(b.textContent==='发送'||b.getAttribute('aria-label')==='发送'))?.disabled",
        );
        await click("发送");
        await wait(
          "document.querySelector('.agent-messages').textContent.includes('成果已生成两个不可变版本')",
        );
        await openWorkflowPane("materials");
        await wait(
          "document.querySelector('[aria-label=成果]')?.textContent.includes('Second output')",
        );
        artifactScenario = false;
        const outputs = await js(
          `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/artifacts'})`,
        );
        const report = outputs.body.artifacts[0];
        assert.equal(report.versions.length, 2);
        const version = report.versions[1];
        assert.equal(version.source.actor, "agent");
        assert.ok(version.source.actionId);
        assert.ok(version.source.runId);
        assert.equal(await js("window.__artifactAttack"), undefined);
        await click("比较两版");
        await wait(
          "document.querySelector('[aria-label=成果版本对照]')?.textContent.includes('First output')",
        );
        await js(
          `(()=>{const e=document.querySelector('[aria-label=成果版本]');e.value=${JSON.stringify(report.versions[0].id)};e.dispatchEvent(new Event('change',{bubbles:true}));})()`,
        );
        await wait(
          "document.querySelector('[aria-label=成果]')?.textContent.includes('First output')",
        );
        const target = path.join(out, "exported.md");
        dialog.showSaveDialog = async () => ({
          canceled: false,
          filePath: target,
        });
        dialog.showMessageBox = async () => ({ response: 1 });
        const selection = {
          conversationId: first.id,
          artifactId: report.id,
          versionId: report.versions[0].id,
        };
        let exported = await js(
          `window.workbench.exportOutput(${JSON.stringify(selection)})`,
        );
        assert.equal(exported.path, target);
        assert.ok(fs.readFileSync(target, "utf8").includes("First output"));
        fs.writeFileSync(target, "existing original");
        exported = await js(
          `window.workbench.exportOutput(${JSON.stringify(selection)})`,
        );
        assert.equal(
          fs.readFileSync(exported.backup, "utf8"),
          "existing original",
        );
        dialog.showMessageBox = async () => {
          fs.writeFileSync(target, "external change");
          return { response: 1 };
        };
        let refused = await js(
          `window.workbench.exportOutput(${JSON.stringify(selection)}).then(()=>({ok:true}),e=>({error:e.message}))`,
        );
        assert.ok(refused.error);
        assert.equal(fs.readFileSync(target, "utf8"), "external change");
        let resumeDialog;
        dialog.showSaveDialog = () => new Promise((r) => (resumeDialog = r));
        const pending = js(
          `window.workbench.exportOutput(${JSON.stringify(selection)}).then(()=>({ok:true}),e=>({error:e.message}))`,
        );
        const end = Date.now() + 5000;
        while (!resumeDialog && Date.now() < end)
          await new Promise((r) => setTimeout(r, 30));
        assert.ok(resumeDialog);
        await request(
          "/api/v2/conversations/threads/" +
            first.id +
            "/artifacts/" +
            report.id +
            "/permission",
          { permission: "none" },
        );
        const deniedTarget = path.join(out, "revoked.md");
        resumeDialog({ canceled: false, filePath: deniedTarget });
        refused = await pending;
        assert.ok(refused.error);
        assert.equal(fs.existsSync(deniedTarget), false);
        await request(
          "/api/v2/conversations/threads/" +
            first.id +
            "/artifacts/" +
            report.id +
            "/permission",
          { permission: "read", confirm: true },
        );
        passed.push(
          "Agent creates immutable artifact versions with real action IDs; safe preview, comparison, export backup/conflict and pending-dialog revocation checks",
        );
        if (process.env.HARNESS_TEST_DELIVERY === "1") {
          deliveryScenario = { step: 0, artifactId: report.id };
          await input("请梳理报告验收要求并记录判断");
          await click("发送");
          await wait(
            "document.querySelector('.agent-messages').textContent.includes('报告审查资料已登记')",
          );
          await wait(
            "!document.querySelector('#state.live')",
          );
          deliveryScenario = null;
          await openWorkflowPane("task");
          await js(
            "document.querySelector('.delivery-review summary').click()",
          );
          await wait(
            `Array.from(document.querySelector('[aria-label=验收目标]').options).some(o=>o.value==='artifact:${report.id}')`,
          );
          await js(
            `(()=>{const e=document.querySelector('[aria-label=验收目标]');e.value='artifact:${report.id}';e.dispatchEvent(new Event('change',{bubbles:true}))})()`,
          );
          await wait(
            "document.querySelector('.delivery-review').textContent.includes('模型判断，未代替验证')",
          );
          const state = (
            await js(
              `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/delivery?kind=artifact&target=${report.id}'})`,
            )
          ).body;
          assert.equal(state.requirements[0].actor, "agent");
          assert.equal(state.decisions.length, 0);
          assert.equal(state.gaps, true);
          await js(
            "document.querySelector('.delivery-review summary').click()",
          );
          passed.push(
            "Agent records non-code requirements and opinion with actual tool provenance while forged user acceptance is rejected",
          );
        }
      }
      if (process.env.HARNESS_TEST_IMAGES === "1") {
        const inputs = await js(
          `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/attachments'})`,
        );
        imageTransformTarget = inputs.body.attachments.find(
          (a) => a.name === "fixture.png",
        );
        assert.ok(imageTransformTarget);
        await input("将图片裁剪缩放到2乘1并转为JPEG");
        await wait(
          "!Array.from(document.querySelectorAll('button')).find(b=>(b.textContent==='发送'||b.getAttribute('aria-label')==='发送'))?.disabled",
        );
        await click("发送");
        await wait(
          "document.querySelector('.agent-messages').textContent.includes('图片已裁剪缩放并转为 JPEG')",
        );
        await openWorkflowPane("materials");
        await wait(
          "Array.from(document.querySelectorAll('[aria-label=选择成果] option')).some(o=>o.textContent==='图片处理结果')",
        );
        await js(
          "(()=>{const s=document.querySelector('[aria-label=选择成果]');s.value=Array.from(s.options).find(o=>o.textContent==='图片处理结果').value;s.dispatchEvent(new Event('change',{bubbles:true}))})()",
        );
        await wait(
          "document.querySelector('[aria-label=成果]')?.textContent.includes('2×1')",
        );
        assert.ok(
          await js(
            "document.querySelector('[aria-label=成果]').textContent.includes('原图：3×2')",
          ),
        );
        const outputs = await js(
          `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/artifacts'})`,
        );
        const transformed = outputs.body.artifacts.at(-1).versions.at(-1);
        assert.equal(transformed.mime, "image/jpeg");
        assert.equal(transformed.inputResource.id, imageTransformTarget.id);
        assert.ok(transformed.source.actionId);
        imageTransformTarget = null;
        await wait("!document.querySelector('#state.live')");
        passed.push(
          "real Agent image crop/resize/JPEG output exposes before/after dimensions and immutable provenance",
        );
      }
      if (process.env.HARNESS_TEST_DELEGATION_EDIT === "1") {
        const endpoint = `/api/v2/conversations/threads/${first.id}/delegations`;
        const spec = {
          goal: "OLD AGREEMENT",
          boundaries: "只核对草案，不执行工程",
          criteria: [{ id: "human", text: "人工审查", kind: "manual" }],
          maxRounds: 1,
          modelCalls: 2,
        };
        const old = (await request(endpoint, { spec })).body;
        let locked = (
          await request(endpoint + "/" + old.id + "/lock", {
            confirm: true,
            acknowledgeWeakChecks: true,
            version: old.pendingVersion,
            expectedRevision: old.revision,
          })
        ).body;
        const shown = (
          await js(`window.workbench.request({path:'${endpoint}'})`)
        ).body.current;
        assert.equal(
          (
            await request(endpoint + "/" + old.id + "/decide", {
              confirm: true,
              decision: "accept",
              reason: "夹具明确承认人工缺口",
              acknowledgeGaps: true,
              expectedRevision: locked.revision,
              evaluationSignature: shown.evaluation.signature,
            })
          ).status,
          200,
        );
        await wait(
          "document.querySelector('[aria-label=持续委托约定]')?.textContent.includes('用户已接受此版本')",
        );
        await click("修改为新约定");
        await wait("!!document.querySelector('[aria-label=编辑委托约定]')");
        const newer = (
          await request(endpoint, { spec: { ...spec, goal: "NEW AGREEMENT" } })
        ).body;
        await wait(
          "document.querySelector('[aria-label=持续委托约定]')?.textContent.includes('NEW AGREEMENT')",
        );
        await click("保存待确认约定");
        await wait(
          "document.querySelector('[aria-label=编辑委托约定]')?.textContent.includes('旧表单已失效')",
        );
        const current = (
          await js(`window.workbench.request({path:'${endpoint}'})`)
        ).body.current;
        assert.equal(current.id, newer.id);
        assert.equal(current.versions.length, 1);
        assert.equal(current.versions[0].spec.goal, "NEW AGREEMENT");
        await click("取消编辑");
        passed.push(
          "late current-delegation replacement cannot retarget an open old agreement editor",
        );
      }
      if (process.env.HARNESS_TEST_CODE === "1") {
        if (process.env.HARNESS_COMPILED_CORE) await enableFixtureFullAccess();
        const codePath = path.join(out, "code-project");
        fs.mkdirSync(codePath);
        fs.writeFileSync(
          path.join(codePath, "preview.html"),
          `<!doctype html><meta charset="utf-8"><h1>Owned application fixture</h1><script>window.previewIsolation={bridge:typeof window.workbench,node:typeof require};fetch('http://127.0.0.1:${process.env.HARNESS_PORT}/api/health').then(()=>window.crossOriginBlocked=false,()=>window.crossOriginBlocked=true);window.open('file:///C:/Windows/win.ini');
        function tryRtc(win){if(win.RTCPeerConnection){const p=new win.RTCPeerConnection({iceServers:[{urls:'stun:127.0.0.1:${stun.address().port}'}]});p.createDataChannel('probe');p.createOffer().then(o=>p.setLocalDescription(o));}}
        tryRtc(window);const frame=document.createElement('iframe');document.body.append(frame);window.blankPrivileges={node:typeof frame.contentWindow.require,proc:typeof frame.contentWindow.process,buffer:typeof frame.contentWindow.Buffer,bridge:typeof frame.contentWindow.workbench};tryRtc(frame.contentWindow);
        const frameCode='top.postMessage({frameRan:true,node:typeof require,proc:typeof process,buffer:typeof Buffer,bridge:typeof window.workbench},"*");if(globalThis.RTCPeerConnection){const p=new RTCPeerConnection({iceServers:[{urls:"stun:127.0.0.1:${stun.address().port}"}]});p.createDataChannel("probe");p.createOffer().then(o=>p.setLocalDescription(o));}';
        frame.srcdoc='<script>'+frameCode+'<'+ '/script>';
        const sandboxFrame=document.createElement('iframe');sandboxFrame.sandbox='allow-scripts';sandboxFrame.srcdoc='<script>'+frameCode+'<'+ '/script>';document.body.append(sandboxFrame);
        window.frameReports=[];window.addEventListener('message',e=>{if(e.data.frameRan)window.frameReports.push(e.data);});
        window.swGetter=typeof Object.getOwnPropertyDescriptor(Navigator.prototype,'serviceWorker')?.get;
        </script>`,
        );
        fs.writeFileSync(
          path.join(codePath, "calc.py"),
          "def add(a,b):\n    return a-b\n",
        );
        fs.writeFileSync(path.join(codePath, ".gitignore"), "__pycache__/\n");
        fs.writeFileSync(
          path.join(codePath, "check.py"),
          "from calc import add\nif add(2,3)!=5: print('preamble'*700)\nassert add(2,3)==5\nprint('native repair passed')\n",
        );
        if(process.env.HARNESS_TEST_BOOTSTRAP!=='1')for (const args of [
          ["init", "-b", "master"],
          ["config", "user.name", "Fixture"],
          ["config", "user.email", "fixture@example.invalid"],
          ["add", "."],
          ["commit", "-m", "initial"],
        ])
          require("node:child_process").execFileSync(
            process.env.HARNESS_GIT,
            args,
            { cwd: codePath, windowsHide: true },
          );
        const code = await request(
          `/api/v2/projects/${project.body.id}/resources`,
          { path: codePath, kind: "code" },
        );
        assert.equal(code.status, 200);
        savedCodeResource = code.body;
        assert.equal((await setGrant(code.body.id, "read", {write:true, execute:true})).status, 200);
        await reloadConversation();
        await attachReferenceFolder(codePath);
        const selectedCode = (await getScope()).body.resources.find(item => item.id === code.body.id);
        assert.equal(selectedCode.permission, "read");
        assert.equal(selectedCode.write, true);
        assert.equal(selectedCode.execute, true);
        codeScenario = { id: code.body.id, step: 0 };
        await input("请修复加法函数并运行真实检查");
        await wait(
          "!Array.from(document.querySelectorAll('button')).find(b=>(b.textContent==='发送'||b.getAttribute('aria-label')==='发送'))?.disabled",
        );
        await click("发送");
        await wait(
          "document.querySelector('.agent-messages').textContent.includes('真实代码修复结束')",
          120000,
        );
        await wait("!document.querySelector('#state.live')");
        codeScenario = null;
        const activity = await js(
          `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/code-operations'})`,
        );
        const checks = activity.body.operations.filter(
          (o) => o.operation === "check",
        );
        assert.deepEqual(
          checks.map((o) => o.result.process.exitCode),
          [1, 1, 0],
        );
        assert.ok(checks.at(-1).result.text.includes("native repair passed"));
        assert.equal(await js("!!document.querySelector('#openstate')"),false);
        await openWorkflowPane("records");
        assert.ok(
          fs
            .readFileSync(path.join(codePath, "calc.py"), "utf8")
            .includes("return a+b"),
        );
        assert.equal(
          require("node:child_process")
            .execFileSync(
              process.env.HARNESS_GIT,
              ["branch", "--show-current"],
              { cwd: codePath, encoding: "utf8", windowsHide: true },
            )
            .trim(),
          "agent/native-repair",
        );
        assert.ok(
          await js(
            "document.querySelector('.code-activity').textContent.includes('退出码 1')",
          ),
        );
        await wait(
          "document.querySelector('.code-activity').textContent.includes('退出码 0')",
        );
        assert.ok(
          await js(
            "document.querySelector('.code-activity').textContent.includes('退出码 0')",
          ),
        );
        await js("document.querySelector('.code-activity summary').click()");
        await wait(
          "Array.from(document.querySelectorAll('.code-activity button')).some(b=>b.textContent==='继续查看检查输出')",
        );
        await js(
          "Array.from(document.querySelectorAll('.code-activity button')).find(b=>b.textContent==='继续查看检查输出').click()",
        );
        await wait(
          "document.querySelector('.code-activity').textContent.includes('AssertionError')",
        );
        passed.push(
          "conversation grants drive real Agent branch/read/bad repair/failed check/correct repair/passed check with provenance",
        );
        assert.equal(await js("!!document.querySelector('.code-review-drawer')"),false);
        await js("[...document.querySelectorAll('.conversation-item.activity details:not([open]) > summary')].filter(summary => summary.querySelector('.tool-call-title')?.textContent.includes('修改 calc.py')).forEach(summary => summary.click())");
        await wait("document.querySelector('.inline-code-file .addition')?.textContent.includes('return a+b') || Array.from(document.querySelectorAll('.inline-code-file .addition')).some(e=>e.textContent.includes('return a+b'))");
        assert.ok(await js("Array.from(document.querySelectorAll('.inline-code-file .deletion')).some(e=>e.textContent.includes('return a-b'))"));
        await js(`Array.from(document.querySelectorAll('.inline-code-file')).find(e=>e.textContent.includes('return a+b')).querySelector('.addition [aria-label="改后第 2 行"]').click()`);
        await wait("document.querySelector('.code-review-drawer .source-code-table')?.textContent.includes('return a+b')");
        await wait("document.querySelector('.code-review-drawer [data-code-anchor]')?.textContent.includes('return a+b')");
        const selectCode=async(label,value)=>js(`(()=>{const e=document.querySelector('[aria-label='+${JSON.stringify(JSON.stringify(label))}+']');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,${JSON.stringify(value)});e.dispatchEvent(new Event('change',{bubbles:true}));})()`);
        await selectCode("差异布局","split");
        await wait("!!document.querySelector('.code-review-drawer .source-code-table.split')");
        await selectCode("代码版本显示","before");
        await wait("document.querySelector('.code-review-drawer .source-code-table')?.textContent.includes('return a*b')");
        await selectCode("代码版本显示","after");
        await wait("document.querySelector('.code-review-drawer .source-code-table')?.textContent.includes('return a+b')");
        await wait("document.querySelectorAll('.source-tab').length===2");
        await click('改动');
        await wait("!!document.querySelector('.code-review-drawer .source-code-table.split')");
        await click('calc.py · 改后');
        await wait("!!document.querySelector('.code-review-drawer [aria-label=完整源码]')");
        await js("document.querySelector('.source-code-controls input[type=checkbox]').click()");
        await click('calc.py · 改前');
        await wait("document.querySelector('.code-review-drawer .source-code-table')?.textContent.includes('return a*b')");
        await click('calc.py · 改后');
        await wait("!!document.querySelector('.source-code-scroll.wrap') && document.querySelector('.source-code-scroll').textContent.includes('def add') && document.querySelector('.source-code-scroll [data-code-anchor]')?.textContent.includes('return a+b')");
        await js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
        fs.writeFileSync(path.join(out,'source-tab.png'),(await win.webContents.capturePage()).toPNG());
        passed.push("inline diff opens the exact retained line; before and after tabs preserve independent reading state and restore the split diff");
        await js("(()=>{const e=document.querySelector('[aria-label=搜索完整保留文件]');Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,'return a+b');e.dispatchEvent(new Event('input',{bubbles:true}));})()");
        await click('查找');
        await wait("document.querySelector('.source-search-results')?.textContent.includes('第 2 行')");
        await js("document.querySelector('.source-search-results button').click()");
        await wait("document.querySelector('.code-review-drawer .source-code-table')?.textContent.includes('return a+b')");
        await js("(()=>{const e=document.querySelector('[aria-label=跳转代码行]');Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,'2');e.dispatchEvent(new Event('input',{bubbles:true}));})()");
        await click('跳转');
        await wait("document.querySelector('.source-page-position')?.textContent.includes('第 2 行')");
        // The application reads frozen history even when an external editor changes the live file.
        const actualSource=fs.readFileSync(path.join(codePath,"calc.py"));
        fs.writeFileSync(path.join(codePath,"calc.py"),"EXTERNAL LIVE EDIT\n");
        await selectCode("代码版本显示","diff");
        await wait("document.querySelector('.code-review-drawer .source-code-table')?.textContent.includes('return a+b')");
        assert.equal(await js("document.querySelector('.code-review-drawer .source-code-table').textContent.includes('EXTERNAL LIVE EDIT')"),false);
        fs.writeFileSync(path.join(codePath,"calc.py"),actualSource);
        if(process.env.HARNESS_TEST_CODE_FEEDBACK==='1'){
          fs.writeFileSync(path.join(codePath,"calc.py"),"def add(a,b):\n    return a+42\n# "+"x".repeat(20000)+"NEEDLE\n");
          require("node:child_process").execFileSync(process.env.HARNESS_GIT,["add","calc.py"],{cwd:codePath,windowsHide:true});
          fs.writeFileSync(path.join(codePath,"calc.py"),actualSource);
        }
        await selectCode("代码审查范围","task");
        await wait("document.querySelector('.code-review-drawer .source-code-table')?.textContent.includes('return a+b')");
        await selectCode("代码审查范围","workspace");
        await wait("document.querySelector('.code-review-drawer .review-version-notice')?.textContent.includes('用户原有修改')");
        await wait("Array.from(document.querySelectorAll('.code-review-drawer .review-file')).some(b=>b.textContent.startsWith('calc.py'))");
        await js("Array.from(document.querySelectorAll('.code-review-drawer .review-file')).find(b=>b.textContent.startsWith('calc.py')).click()");
        await wait("document.querySelector('.code-review-drawer .source-code-table')?.textContent.includes('return a+b') && document.querySelector('.code-review-drawer button[aria-label=显式刷新目标版本]:enabled')");
        await wait("!document.querySelector('.code-review-drawer [role=status]') && document.querySelector('.code-review-drawer .source-code-table')?.textContent.includes('return a+b')");
        if(process.env.HARNESS_TEST_CODE_FEEDBACK==='1'){
          await selectCode("代码版本显示","staged-diff");
          await wait("document.querySelector('.code-review-drawer .addition')?.textContent.includes('return a+42')",5000);
          await selectCode("代码版本显示","diff");
          await wait("document.querySelector('.code-review-drawer .addition')?.textContent.includes('return a+b')",5000);
          await selectCode("代码版本显示","staged-diff");
          await js("(()=>{const e=document.querySelector('[aria-label=搜索完整保留文件]');Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,'NEEDLE');e.dispatchEvent(new Event('input',{bubbles:true}));})()");
          await click('查找');
          await wait("!!document.querySelector('.source-search-results button')");
          await js("document.querySelector('.source-search-results button').click()");
          await wait("document.querySelector('.source-code-scroll [data-code-anchor]')?.textContent.includes('NEEDLE')",5000);
          await click("改动");
          await selectCode("代码版本显示","diff");
          await wait("document.querySelector('.code-review-drawer .addition')?.textContent.includes('return a+b')");
          passed.push("workspace and staged diff switch in both directions; search opens the exact match beyond a long line's first page");
        }
        await js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
        fs.writeFileSync(path.join(out,'code-review.png'),(await win.webContents.capturePage()).toPNG());
        if(process.env.HARNESS_TEST_CODE_FEEDBACK==='1') {
          await wait("!!document.querySelector('.code-review-drawer .source-syntax-token')",20000);
          const visualMetrics=await js("(()=>{const e=document.querySelector('.code-review-drawer .source-code-table');const s=getComputedStyle(e);const k=Array.from(e.querySelectorAll('.source-syntax-token')).find(t=>t.textContent.trim()==='return');return {fontSize:s.fontSize,lineHeight:s.lineHeight,fontFamily:s.fontFamily,keyword:k?getComputedStyle(k).color:null,devicePixelRatio:window.devicePixelRatio};})()");
          assert.equal(visualMetrics.fontSize,'12px');assert.equal(visualMetrics.lineHeight,'21.6px');
          assert.equal(visualMetrics.keyword,'rgb(213, 53, 56)');
          await js("(()=>{const e=document.querySelector('.workflow-options');if(e.open)e.querySelector('summary').click();})()");
          const captures=[];
          for(const [width,height,zoom] of [[1440,900,1],[1280,800,1],[1440,900,1.25],[1440,900,1.5],[940,800,1],[940,800,1.5]]) {
            win.setContentSize(width,height);win.webContents.setZoomFactor(zoom);
            await js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))");
            const file=`code-review-${width}-${height}-${zoom}.png`;
            fs.writeFileSync(path.join(out,file),(await win.webContents.capturePage()).toPNG());
            captures.push({width,height,zoom,file,...await js("({viewport:innerWidth,overflow:document.documentElement.scrollWidth>innerWidth+1,drawer:!!document.querySelector('.code-review-drawer')})")});
          }
          win.setContentSize(1280,800);win.webContents.setZoomFactor(1);
          await click('设置');
          await js("(()=>{const e=Array.from(document.querySelectorAll('.settings-dialog label')).find(l=>l.textContent.trim().startsWith('主题')).querySelector('select');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,'dark');e.dispatchEvent(new Event('change',{bubbles:true}));})()");
          await click('关闭');
          await wait("document.querySelector('.agent-home')?.classList.contains('theme-dark')");
          const darkKeyword=await js("getComputedStyle(Array.from(document.querySelectorAll('.code-review-drawer .source-syntax-token')).find(t=>t.textContent.trim()==='return')).color");
          assert.equal(darkKeyword,'rgb(246, 117, 118)');
          fs.writeFileSync(path.join(out,'code-review-dark.png'),(await win.webContents.capturePage()).toPNG());
          fs.writeFileSync(path.join(out,'code-visual-metrics.json'),JSON.stringify({source:'installed Codex 26.1029.7803.0 theme and default metrics',visualMetrics,darkKeyword,captures,liveCodexScreenshotComparison:false},null,2));
          await click('设置');
          await js("(()=>{const e=Array.from(document.querySelectorAll('.settings-dialog label')).find(l=>l.textContent.trim().startsWith('主题')).querySelector('select');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,'light');e.dispatchEvent(new Event('change',{bubbles:true}));})()");
          await click('关闭');
          passed.push('local syntax worker renders exact installed Codex Light/Dark keyword colors and 12px/21.6px metrics, with captured narrow/125%/150% layouts');
          await selectCode('代码版本显示','after');
          await wait("!!document.querySelector('.code-review-drawer [aria-label=\"改后第 2 行\"]')");
          await js("document.querySelector('.code-review-drawer [aria-label=\"改后第 2 行\"]').click()");
          await wait("document.querySelector('[aria-label=所选代码反馈]')?.textContent.includes('第 2 行')");
          const callsBefore=calls;
          await click('将此版本交给 Agent 解释');
          assert.equal(calls,callsBefore);
          assert.ok(await js("document.querySelector('#agent-composer').value.includes('read_code_history') && document.querySelector('#agent-composer').value.includes('revision')"));
          await js("(()=>{const e=document.querySelector('.code-selection-feedback textarea');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(e,'请解释后再决定是否纠正，保留当前功能');e.dispatchEvent(new Event('input',{bubbles:true}));})()");
          await click('交给 Agent 调整');
          await wait("document.querySelector('.code-selection-feedback')?.textContent.includes('已接收并排队')");
          const correction=(await js(`window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/corrections'})`)).body.corrections[0];
          assert.equal(correction.target.kind,'code');assert.equal(correction.target.line,2);
          assert.equal(correction.target.sourceKind,'range');assert.equal(correction.state,'queued');
          assert.ok(correction.target.revision && correction.target.hash);
          passed.push('selected historical code line produces an explicit explanation draft and durable revision/hash-bound correction without a new model call or file write');
          await request(`/api/v2/projects/${project.body.id}/resources/${savedCodeResource.id}/permission`,{permission:'none',confirm:true});
          await wait("!document.querySelector('.inline-code-file .source-code-table') && !document.querySelector('.code-review-drawer .source-code-table')");
          await request(`/api/v2/projects/${project.body.id}/resources/${savedCodeResource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
          await wait("!!document.querySelector('.inline-code-file .source-code-table')");
          passed.push('current permission revocation hides previously cached inline and full source bytes; restoration requires a fresh authorized read');
        }
        await click("收起代码审查");
        assert.equal(await js("!!document.querySelector('.code-review-drawer:not([hidden])')"),false);
        await click("查看代码改动");
        await wait("!!document.querySelector('.code-review-drawer')");
        win.webContents.reload();
        await wait("!!document.querySelector('.agent-messages')");
        assert.equal(await js("!!document.querySelector('.code-review-drawer')"),false);
        await click("查看代码改动");
        await wait("!!document.querySelector('.code-review-drawer')");
        await wait("!!document.querySelector('.agent-sidebar button[aria-current]')");
        const reviewThreadTitle=await js("document.querySelector('.agent-sidebar button[aria-current]').textContent.split(' · ')[0]");
        await click("新聊天");
        assert.equal(await js("!!document.querySelector('.code-review-drawer:not([hidden])')"),false);
        await wait(`Array.from(document.querySelectorAll('.agent-sidebar button')).some(e=>e.textContent.includes(${JSON.stringify(reviewThreadTitle)}))`);
        await js(`Array.from(document.querySelectorAll('.agent-sidebar button')).find(e=>e.textContent.includes(${JSON.stringify(reviewThreadTitle)})).click()`);
        await wait("document.querySelector('.agent-messages').textContent.includes('真实代码修复结束')");
        assert.equal(await js("!!document.querySelector('.code-review-drawer:not([hidden])')"),false);
        passed.push("inline actual additions/deletions and full frozen review support split/before/after/task/workspace; drawer closes on reload/new/switch and ignores live edits");
      }
      if (process.env.HARNESS_TEST_OUTPUT_LIMITS === "1") {
        assert.ok(savedCodeResource, "OUTPUT_LIMITS requires CODE");
        noisyCheckScenario = { id: savedCodeResource.id, step: 0 };
        await input("请运行大输出容量检查");
        await wait(
          "!Array.from(document.querySelectorAll('button')).find(b=>(b.textContent==='发送'||b.getAttribute('aria-label')==='发送'))?.disabled",
        );
        await click("发送");
        await wait(
          "document.querySelector('.agent-messages').textContent.includes('大输出检查结束，日志容量提示可见')",
        );
        noisyCheckScenario = null;
        await wait(
          "document.querySelector('.code-activity')?.textContent.includes('输出达到32MiB保留上限')",
        );
        await js("document.querySelector('.code-activity').open=true");
        await js(
          "(()=>{const a=Array.from(document.querySelectorAll('.code-activity article')).find(a=>a.textContent.includes('输出达到32MiB保留上限'));Array.from(a.querySelectorAll('button')).find(b=>b.textContent==='继续查看检查输出').click()})()",
        );
        await wait(
          "Array.from(document.querySelectorAll('.code-activity article')).some(a=>a.textContent.includes('输出达到32MiB保留上限')&&a.textContent.includes('返回检查输出开头'))",
        );
        passed.push(
          "real noisy Agent check drains to exit0; default conversation initial and paged output both expose the 32MiB missing-evidence notice",
        );
      }
      if (process.env.HARNESS_TEST_DELEGATIONS === "1") {
        const spec = {
          goal: "整理并交付可审查报告",
          boundaries: "只生成本会话成果；未验证结论如实说明",
          criteria: [
            {
              id: "report",
              text: "报告包含明确标题",
              kind: "artifact_contains",
              contains: "# Verified report",
            },
          ],
          maxRounds: 3,
          modelCalls: 20,
        };
        const make = async (title, spec, codeScope = false) => {
          const t = (await request("/api/v2/conversations/threads", { title }))
            .body;
          if (codeScope)
            assert.equal(
              (
                await request(`/api/v2/conversations/threads/${t.id}/scope`, {
                  projectId: project.body.id,
                  resourceIds: [savedCodeResource.id],
                })
              ).status,
              200,
            );
          assert.equal(
            (
              await request(`/api/v2/conversations/threads/${t.id}/execution`, {
                expectedRevision: 1,
                crew: "l0",
                charter: "off",
                modelCalls: 20,
                maxTurns: 10,
              })
            ).status,
            200,
          );
          const created = await request(
            `/api/v2/conversations/threads/${t.id}/delegations`,
            { spec },
          );
          assert.equal(created.status, 200);
          return { t, job: created.body };
        };
        const selectThread = async (title) => {
          await wait(
            `Array.from(document.querySelectorAll('.agent-sidebar button')).some(b=>b.textContent.includes(${JSON.stringify(title)}))`,
          );
          await js(
            `Array.from(document.querySelectorAll('.agent-sidebar button')).find(b=>b.textContent.includes(${JSON.stringify(title)})).click()`,
          );
          await wait(
            `document.querySelector('.conversation-header')?.textContent.includes(${JSON.stringify(title)})`,
          );
          await openWorkflowPane("task");
          await wait("!!document.querySelector('[aria-label=持续委托约定]')");
        };
        const readJob = async (tid) =>
          (
            await js(
              `window.workbench.request({path:'/api/v2/conversations/threads/${tid}/delegations'})`,
            )
          ).body.current;
        const doc = await make("持续文档委托", spec);
        await selectThread("持续文档委托");
        delegationScenario = {
          mode: "draft",
          step: 0,
          kind: "document",
          jobId: doc.job.id,
          threadId: doc.t.id,
          revision: doc.job.revision,
          spec,
        };
        await click("请 Agent 补全约定");
        await wait(
          `window.workbench.request({path:'/api/v2/conversations/threads/${doc.t.id}/delegations'}).then(r=>r.body.current?.versions.length===2)`,
          90000,
        );
        await wait(`window.workbench.request({path:'/api/v2/conversations/threads/${doc.t.id}/progress'}).then(r=>r.body.runtime.active===false)`);
        let draft = await readJob(doc.t.id);
        assert.equal(draft.versions.length, 2);
        assert.equal(draft.activeVersion, null);
        await wait(
          `document.querySelector('[aria-label=持续委托约定] small')?.textContent.includes('${draft.pendingVersion}')`,
        );
        await js(
          "Array.from(document.querySelectorAll('.delegation-control label')).find(l=>l.textContent.includes('我已核对这份')).querySelector('input').click();Array.from(document.querySelectorAll('.delegation-control label')).find(l=>l.textContent.includes('我知道文字片段检查')).querySelector('input').click()",
        );
        await wait("[...document.querySelectorAll('.delegation-control button')].some(e=>e.textContent==='锁定这份约定'&&!e.disabled)");
        await click("锁定这份约定");
        await wait(
          "document.querySelector('[aria-label=持续委托约定]').textContent.includes('约定已人锁')",
        );
        delegationScenario = {
          mode: "execute",
          kind: "document",
          jobId: doc.job.id,
          threadId: doc.t.id,
          spec,
          runs: {},
        };
        await click("按已锁约定开始或继续");
        await wait(
          `(async()=>{const r=await window.workbench.request({path:'/api/v2/conversations/threads/${doc.t.id}/delegations'});return r.body.current?.state==='completed';})()`,
          150000,
        );
        let delivered = await readJob(doc.t.id);
        assert.equal(delivered.rounds.length, 2);
        assert.equal(delivered.decision, null);
        assert.equal(delivered.evaluation.allChecksMet, true);
        assert.ok(delivered.progress.some((p) => p.disposition === "deferred"));
        const events = fs.readFileSync(path.join(out,"data","runs",doc.t.id,"events.jsonl"),"utf8")
          .trim().split("\n").map(JSON.parse);
        for (const round of delivered.rounds) {
          const runEvents = events.filter(event => event.run_id === round.runId);
          const config = runEvents.find(event => event.act === "run_config");
          assert.equal(config.crew, "l0");
          assert.deepEqual(config.requestedRoles, {planner:false, executor:true, reviewer:false});
          assert.equal(runEvents.find(event => event.act === "execution_config").entry, "native_l0");
          assert.ok(!runEvents.some(event => event.act === "role_phase" &&
            ["planner","reviewer"].includes(event.role)));
          const {body: context} = await js(`window.workbench.request({path:'/api/v2/conversations/threads/${doc.t.id}/context?run=${round.runId}&role=executor'})`);
          assert.ok(context.snapshot?.capacity?.breakdown?.agreement > 0);
          assert.equal(Object.values(context.snapshot.capacity.breakdown).reduce((a,b)=>a+b,0),
            context.snapshot.capacity.estimatedTotal);
        }
        // Simulate a persisted controller read failure after real tool work.
        // Recovery must conclude from the original run without making a call.
        const jobFile=path.join(out,"data","runs","jobs",doc.job.id,"delegation.json");
        const beforeRecovery=JSON.parse(fs.readFileSync(jobFile,"utf8"));
        const originalRunIds=beforeRecovery.rounds.map(r=>r.runId);
        const originalBudget=delivered.budget.chargedCalls;
        const originalCalls=calls;
        const pending={...beforeRecovery,state:"unknown",revision:beforeRecovery.revision+1,
          reason:"测试注入：暂时无法读取委托记录",reconcileRunId:originalRunIds.at(-1)};
        const pendingFile=jobFile+".test";
        fs.writeFileSync(pendingFile,JSON.stringify(pending),"utf8");
        for(let attempt=0;;attempt++){
          try{fs.renameSync(pendingFile,jobFile);break;}
          catch(error){
            if(attempt===8||!["EPERM","EACCES","EBUSY"].includes(error.code))throw error;
            await new Promise(resolve=>setTimeout(resolve,25));
          }
        }
        await wait("[...document.querySelectorAll('.delegation-control button')].some(e=>e.textContent==='核对已结束轮次')");
        await click("核对已结束轮次");
        await wait(`window.workbench.request({path:'/api/v2/conversations/threads/${doc.t.id}/delegations'}).then(r=>r.body.current?.state==='completed'&&!r.body.current.reconcileRunId)`);
        delivered=await readJob(doc.t.id);
        assert.deepEqual(delivered.rounds.map(r=>r.runId),originalRunIds);
        assert.equal(delivered.budget.chargedCalls,originalBudget);
        assert.equal(calls,originalCalls);
        passed.push("The native delegation settles the same runs, evidence and budget after a lost read without replay");
        await wait("document.querySelector('.delegation-control summary').textContent.includes('按约定完成')");
        assert.equal(await js("!!document.querySelector('[aria-label=用户裁定持续委托]')"), false);
        const produced = delegationScenario.artifact;
        const file = path.join(
          out,
          "data",
          "runs",
          "workbench",
          "artifacts",
          doc.t.id,
          produced.id,
          produced.version.id + produced.version.extension,
        );
        fs.appendFileSync(file, "\nEXTERNAL EDIT");
        assert.notEqual((await readJob(doc.t.id)).evaluation.criteria[0].result, "passed");
        const changed = await request(
          `/api/v2/conversations/threads/${doc.t.id}/delegations/${doc.job.id}`,
          {
            expectedRevision: delivered.revision,
            spec: { ...spec, goal: "修改后的报告目标" },
          },
        );
        assert.equal(changed.status, 200);
        assert.equal(changed.body.activeVersion, delivered.activeVersion);
        await wait(
          "document.querySelector('[aria-label=持续委托约定]').textContent.includes('修改后的报告目标')",
        );
        assert.equal(
          await js(
            "Array.from(document.querySelectorAll('.delegation-control label')).find(l=>l.textContent.includes('我已核对这份')).querySelector('input').checked",
          ),
          false,
        );
        delegationScenario = null;
        if (!savedCodeResource) {
          const codePath = path.join(out, "delegation-code");
          fs.mkdirSync(codePath);
          fs.writeFileSync(path.join(codePath, "check.py"), "assert sum([1, 2]) == 3\n");
          for (const args of [
            ["init", "-b", "master"], ["config", "user.name", "Fixture"],
            ["config", "user.email", "fixture@example.invalid"], ["add", "."],
            ["commit", "-m", "Add delegation check"],
          ]) require("node:child_process").execFileSync(process.env.HARNESS_GIT, args, {
            cwd: codePath, windowsHide: true,
          });
          const resource = await request(`/api/v2/projects/${project.body.id}/resources`, {
            path: codePath, kind: "code",
          });
          assert.equal(resource.status, 200);
          savedCodeResource = resource.body;
          assert.equal((await request(
            `/api/v2/projects/${project.body.id}/resources/${savedCodeResource.id}/permission`,
            { permission: "read", write: false, execute: true, confirm: true },
          )).status, 200);
        }
        const codeSpec = {
          goal: "核对当前代码计算结果",
          boundaries: "只使用已选代码目录，执行锁定命令；不推送或发布",
          criteria: [
            {
              id: "check",
              text: "真实Python检查退出0，需核对当前工作树版本",
              kind: "code_check",
              resourceId: savedCodeResource.id,
              argv: [process.env.HARNESS_PYTHON, "check.py"],
            },
          ],
          maxRounds: 3,
          modelCalls: 30,
        };
        const code = await make("持续代码委托", codeSpec, true);
        const codeRoute = `/api/v2/conversations/threads/${code.t.id}/delegations/${code.job.id}`;
        assert.equal((await request(codeRoute + "/lock", {
          confirm: true, version: code.job.pendingVersion, expectedRevision: code.job.revision,
        })).status, 200);
        delegationScenario = {
          mode: "execute",
          kind: "code",
          jobId: code.job.id,
          threadId: code.t.id,
          spec: codeSpec,
          runs: {},
          pauseFirst: true,
        };
        assert.equal((await request(codeRoute + "/start", { confirm: true })).status, 200);
        await wait(
          `(async()=>{const r=await window.workbench.request({path:'/api/v2/conversations/threads/${code.t.id}/delegations'});return r.body.current?.progress.length===1;})()`,
          90000,
        );
        assert.equal((await request(codeRoute + "/stop", {})).status, 200);
        await wait(
          `(async()=>{const r=await window.workbench.request({path:'/api/v2/conversations/threads/${code.t.id}/delegations'});return r.body.current?.state==='paused';})()`,
          90000,
        );
        let paused = await readJob(code.t.id);
        assert.equal(paused.rounds.length, 1);
        assert.ok(paused.budget.remainingCalls > 0);
        assert.equal((await request(codeRoute + "/start", { confirm: true })).status, 200);
        await wait(
          `(async()=>{const r=await window.workbench.request({path:'/api/v2/conversations/threads/${code.t.id}/delegations'});return r.body.current?.state==='completed';})()`,
          150000,
        );
        let checked = await readJob(code.t.id);
        assert.equal(checked.rounds.length, 2);
        assert.equal(checked.decision, null);
        assert.equal(checked.evaluation.criteria[0].result, "passed");
        assert.equal(checked.versions.length, 1);
        delegationScenario = null;
        const limitedSpec = {
          ...spec,
          criteria: [
            { id: "goal", text: "Agent 自查未完成目标", kind: "agent_check" },
          ],
          modelCalls: 1,
        };
        const limited = await make("持续预算停止", limitedSpec);
        assert.equal(
          (
            await request(
              `/api/v2/conversations/threads/${limited.t.id}/delegations/${limited.job.id}/lock`,
              {
                confirm: true,
                acknowledgeWeakChecks: true,
                version: limited.job.pendingVersion,
                expectedRevision: limited.job.revision,
              },
            )
          ).status,
          200,
        );
        delegationScenario = {
          mode: "execute",
          kind: "document",
          jobId: limited.job.id,
          threadId: limited.t.id,
          spec: limitedSpec,
          runs: {},
        };
        const before = calls;
        assert.equal(
          (
            await request(
              `/api/v2/conversations/threads/${limited.t.id}/delegations/${limited.job.id}/start`,
              { confirm: true },
            )
          ).status,
          200,
        );
        await wait(
          `(async()=>{const r=await window.workbench.request({path:'/api/v2/conversations/threads/${limited.t.id}/delegations'});return r.body.current?.state==='budget_stopped';})()`,
          90000,
        );
        assert.equal(calls - before, 1);
        assert.equal((await readJob(limited.t.id)).budget.remainingCalls, 0);
        delegationScenario = null;
        await returnToFirstConversation();
        passed.push(
          "Human confirms versioned terms; native rounds retain deferred work and artifact proof; amendments reset confirmation; real code stop/resume keeps budget and checks the exact command; exhausted budget sends no extra request",
        );
      }
      if (process.env.HARNESS_TEST_STAGES === "1") {
        await wait(
          "document.querySelector('[aria-label=事项进展与检查缺口]')?.textContent.includes('2 个失败')",
        );
        const progress = await js(
          `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/progress'})`,
        );
        assert.equal(progress.body.run.failedActions, 2);
        assert.equal(progress.body.run.roles.reviewer.state, "not_run");
        assert.equal(progress.body.run.roles.executor.state, "completed");
        assert.equal(progress.body.run.roles.planner.state, "not_run");
        assert.equal(progress.body.checksMissing, true);
        assert.equal(
          await js(
            "document.querySelector('.agent-messages').textContent.includes('_harnessEvidence')",
          ),
          false,
        );
        await click("审查本轮实际步骤");
        await wait("!!document.querySelector('[aria-label=工具证据审查]')");
        assert.equal(await js("getComputedStyle(document.querySelector('[aria-label=工具证据审查]')).backgroundColor"),"rgb(255, 255, 255)",
          "evidence drawer must have an opaque surface over the conversation");
        const selectedRun = await js(
          "Array.from(document.querySelectorAll('[aria-label=工具证据审查] label')).find(l=>l.textContent.startsWith('轮次')).querySelector('input').value",
        );
        assert.equal(selectedRun, progress.body.run.id);
        await click("关闭证据审查");
        passed.push(
          "structured stage facts preserve repeated failures and skipped review, source range and original human request",
        );
      }
      if (process.env.HARNESS_TEST_EVIDENCE === "1") {
        await wait(`!!document.querySelector('[data-citation="${lastCodeEvidence}"]')`);
        await js(`document.querySelector('[data-citation="${lastCodeEvidence}"]').click()`);
        await wait("!!document.querySelector('.citation-output, .citation-result')");
        await js("document.querySelector('.citation-panel header button').click()");
        await openEvidence(lastCodeEvidence);
        await wait(
          "document.querySelector('[aria-label=工具动作详情]')?.textContent.includes('executor')",
        );
        assert.ok(
          (
            await js(
              "document.querySelector('[aria-label=工具动作详情]').textContent",
            )
          ).includes(lastCodeEvidence),
        );
        if (process.env.HARNESS_TEST_RESTORATIONS === "1") {
          const codePath = path.join(out, "code-project");
          await click("关闭证据审查");
          const operations = (
            await js(
              `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/code-operations'})`,
            )
          ).body.operations;
          const source = operations
            .filter((o) => o.operation === "write" && o.state === "completed")
            .at(-1);
          assert.ok(source);
          const fixed = fs.readFileSync(path.join(codePath, "calc.py"));
          const backup = JSON.parse(
            fs.readFileSync(
              path.join(
                out,
                "data",
                "runs",
                "workbench",
                "code-backups",
                source.id + ".json",
              ),
              "utf8",
            ),
          );
          const baseline = Buffer.from(backup.original, "base64");
          restorationScenario = {
            mode: "prepare",
            step: 0,
            operationId: source.id,
          };
          await input("请准备恢复这次写入之前的影响预览");
          await click("发送");
          await wait(
            "document.querySelector('.agent-messages').textContent.includes('恢复预览已准备')",
            120000,
          );
          await wait(
            "!document.querySelector('#state.live')",
          );
          assert.deepEqual(
            fs.readFileSync(path.join(codePath, "calc.py")),
            fixed,
          );
          await wait("!!document.querySelector('.restoration-history')");
          await js(
            "document.querySelector('.restoration-history summary').click()",
          );
          await click("核对这个恢复计划");
          await wait(
            "document.querySelector('[aria-label=受控恢复预览]')?.textContent.includes('等待你核对授权')",
          );
          await click("分页查看备份基线");
          await wait(
            "!!document.querySelector('[aria-label=恢复基线正文] pre')",
          );
          restorationScenario = {
            ...restorationScenario,
            mode: "execute",
            step: 0,
          };
          await click("授权并交给 Agent 恢复");
          await wait(
            "document.querySelector('.agent-messages').textContent.includes('已按授权恢复到字节基线')",
            120000,
          );
          await wait(
            "!document.querySelector('#state.live')",
          );
          await wait(
            "document.querySelector('[aria-label=受控恢复预览]')?.textContent.includes('恢复已执行并核对')",
          );
          assert.deepEqual(
            fs.readFileSync(path.join(codePath, "calc.py")),
            baseline,
          );
          const after = (
            await js(
              `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/code-operations'})`,
            )
          ).body.operations;
          const restored = after
            .filter((o) => o.operation === "restore" && o.state === "completed")
            .at(-1);
          assert.ok(restored);
          const saved = JSON.parse(
            fs.readFileSync(
              path.join(
                out,
                "data",
                "runs",
                "workbench",
                "code-backups",
                restored.id + ".json",
              ),
              "utf8",
            ),
          );
          assert.deepEqual(Buffer.from(saved.original, "base64"), fixed);
          restorationScenario = null;
          await openEvidence(lastCodeEvidence);
          await wait("!!document.querySelector('[aria-label=工具动作详情]')");
          passed.push(
            "Agent prepares restoration without writes; explicit human authorization delivers tracked correction; real byte baseline restored and replaced version retained",
          );
        }
        if (process.env.HARNESS_TEST_CORRECTIONS === "1") {
          loseCorrectionReply = true;
          await click("指出问题");
          await js(
            "(()=>{const e=document.querySelector('[aria-label=纠正意见]');if(e.closest('details'))e.closest('details').open=true;Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(e,'CORRECTION_FIXTURE 请补充解释，不改文件');e.dispatchEvent(new Event('input',{bubbles:true}))})()",
          );
          await click("交给 Agent 调整");
          await wait(
            "document.querySelector('[aria-label=工具动作详情]').textContent.includes('请求结果未确认')",
          );
          await click("交给 Agent 调整");
          await wait(
            "document.querySelector('[aria-label=工具动作详情]').textContent.includes('已接收并排队')",
          );
          const queue = (
            await js(
              `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/corrections'})`,
            )
          ).body;
          const submitted = queue.corrections.filter((c) =>
            c.text?.includes("CORRECTION_FIXTURE"),
          );
          assert.equal(submitted.length, 1);
          assert.equal(submitted[0].state, "queued");
          await click("关闭证据审查");
          await wait("!!document.querySelector('.correction-queue')");
          await js(
            "document.querySelector('.correction-queue summary').click()",
          );
          await click("继续并处理排队纠正");
          await wait(
            "document.querySelector('.agent-messages').textContent.includes('纠正补充说明已收到')",
          );
          await wait(
            "!document.querySelector('#state.live')",
          );
          await wait(
            "document.querySelector('.correction-queue').textContent.includes('已在步骤边界交给 Agent')",
          );
          const applied = (
            await js(
              `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/corrections'})`,
            )
          ).body;
          const delivered = applied.corrections.filter(
            (c) => c.id === submitted[0].id,
          );
          assert.equal(delivered.length, 1);
          assert.equal(delivered[0].state, "applied_at_boundary");
          await openEvidence(lastCodeEvidence);
          await wait("!!document.querySelector('[aria-label=工具动作详情]')");
          passed.push(
            "correction survives lost reply without duplicate enqueue, resumes through durable context and distinguishes delivery from repair",
          );
        }
        if (process.env.HARNESS_TEST_DELIVERY === "1") {
          await click("关闭证据审查");
          await openWorkflowPane("task");
          await js(
            "document.querySelector('.delivery-review summary').click()",
          );
          await js(
            `(()=>{const e=document.querySelector('[aria-label=验收目标]');e.value='code:${savedCodeResource.id}';e.dispatchEvent(new Event('change',{bubbles:true}))})()`,
          );
          await wait("!!document.querySelector('[aria-label=当前验收版本]')");
          await js(
            "(()=>{const e=document.querySelector('[aria-label=新增验收要求]');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(e,'真实加法检查须通过');e.dispatchEvent(new Event('input',{bubbles:true}))})()",
          );
          await click("登记要求");
          await wait(
            "document.querySelector('.delivery-review ol').textContent.includes('真实加法检查须通过')",
          );
          await click("核对此版本与要求");
          await js(
            "(()=>{const row=document.querySelector('.delivery-review ol>li');const s=row.querySelector('select');s.value='automatic';s.dispatchEvent(new Event('change',{bubbles:true}))})()",
          );
          await wait("!!document.querySelector('[aria-label=关联检查动作]')");
          await js(
            `(()=>{const e=document.querySelector('[aria-label=关联检查动作]');e.value='${lastCodeEvidence}';e.dispatchEvent(new Event('change',{bubbles:true}));const note=document.querySelector('[aria-label=覆盖依据]');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(note,'实际执行断言，仅覆盖加法用例');note.dispatchEvent(new Event('input',{bubbles:true}))})()`,
          );
          await js(
            "document.querySelector('.delivery-review ol>li button:last-child').click()",
          );
          await wait(
            "document.querySelector('.delivery-review ol>li').textContent.includes('自动检查通过')",
          );
          await click("核对此版本与要求");
          await js(
            "(()=>{const e=document.querySelector('[aria-label=验收决定依据]');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(e,'我接受这个代码版本，已知报告另行检查');e.dispatchEvent(new Event('input',{bubbles:true}));document.querySelector('.delivery-review input[type=checkbox]').click()})()",
          );
          loseDeliveryReply = true;
          await click("接受这个版本");
          await wait(
            "Array.from(document.querySelectorAll('button')).some(b=>b.textContent==='核对未确认提交')",
          );
          const accepted = (
            await js(
              `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/delivery?kind=code&target=${savedCodeResource.id}'})`,
            )
          ).body;
          assert.equal(accepted.decisions.length, 1);
          await click("核对未确认提交");
          await wait(
            "!Array.from(document.querySelectorAll('button')).some(b=>b.textContent==='核对未确认提交')",
          );
          const reconciled = (
            await js(
              `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/delivery?kind=code&target=${savedCodeResource.id}'})`,
            )
          ).body;
          assert.equal(reconciled.decisions.length, 1);
          assert.equal(reconciled.decisions[0].stale, false);
          fs.writeFileSync(
            path.join(out, "code-project", "human-change.txt"),
            "new worktree version",
          );
          await wait(
            "document.querySelector('[aria-label=用户验收历史]').textContent.includes('已过期')",
          );
          await wait(
            "document.querySelector('.delivery-review').textContent.includes('版本或审查记录已更新')",
          );
          await js(
            "document.querySelector('.delivery-review summary').click()",
          );
          await openEvidence(lastCodeEvidence);
          await wait("!!document.querySelector('[aria-label=工具动作详情]')");
          passed.push(
            "version review links real automatic check, separates human acceptance, reconciles lost reply once and expires old review after external edit",
          );
        }
        if (process.env.HARNESS_TEST_QUESTIONS === "1") {
          const parentRuntime = (
            await js(
              `window.workbench.request({path:'/api/v2/conversations/threads'})`,
            )
          ).body.threads.find((t) => t.id === first.id).runtime;
          questionScenario = { step: 0, actionId: lastCodeEvidence };
          await click("问 Agent");
          await js(
            "(()=>{const e=document.querySelector('[aria-label=证据追问内容]');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(e,'为什么采用这一步？');e.dispatchEvent(new Event('input',{bubbles:true}))})()",
          );
          await click("在对话中继续");
          await wait("!!document.querySelector('[aria-label=只读证据追问]')");
          await wait(
            "document.querySelector('#agent-composer').value==='为什么采用这一步？'",
          );
          await click("发送");
          await wait(
            "document.querySelector('.agent-messages').textContent.includes('只读解释完成')",
          );
          await wait(
            "!document.querySelector('#state.live')",
          );
          const items = (
            await js(
              `window.workbench.request({path:'/api/v2/conversations/threads'})`,
            )
          ).body.threads;
          const child = items.find((t) => t.readonlyEvidence);
          assert.ok(child);
          assert.equal(child.questionOf.conversationId, first.id);
          const childProgress = (
            await js(
              `window.workbench.request({path:'/api/v2/conversations/threads/${child.id}/progress'})`,
            )
          ).body;
          assert.equal(childProgress.run.crew, "l0");
          assert.equal(childProgress.run.roles.planner.state, "not_run");
          assert.equal(
            items.find((t) => t.id === first.id).runtime.run_id,
            parentRuntime.run_id,
          );
          assert.equal(
            items.find((t) => t.id === first.id).runtime.state,
            parentRuntime.state,
          );
          await click("返回原始证据");
          await wait(
            `document.querySelector('[aria-label=工具动作详情]')?.textContent.includes('${lastCodeEvidence}')`,
          );
          await click("关闭证据审查");
          questionScenario = null;
          await js(
            "Array.from(document.querySelectorAll('.agent-sidebar button')).find(b=>b.textContent.includes('首聊测试')).click()",
          );
          await wait("!document.querySelector('[aria-label=只读证据追问]')");
          await openEvidence(lastCodeEvidence);
          await wait("!!document.querySelector('[aria-label=工具动作详情]')");
          passed.push(
            "evidence question uses a frozen snapshot, rejects model writes, preserves parent lifecycle and links original source",
          );
        }
        const facts = await js(
          `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/evidence?failed=1&role=executor&tool=run_project_check'})`,
        );
        assert.equal(facts.body.actions.length, 2);
        assert.ok(facts.body.actions.every((a) => a.state === "failed"));
        await click("查看本轮调用");
        await js(
          "Array.from(document.querySelectorAll('[aria-label=工具证据审查] label')).find(l=>l.textContent.includes('仅失败')).querySelector('input').click()",
        );
        await wait(
          "Array.from(document.querySelectorAll('[aria-label=工具证据审查] li button')).some(b=>b.querySelector('.evidence-status[data-state=failed]'))",
        );
        await js(
          "Array.from(document.querySelectorAll('[aria-label=工具证据审查] li button')).find(b=>b.querySelector('.evidence-status[data-state=failed]')).click()",
        );
        await wait(
          "!!document.querySelector('[aria-label=工具动作详情] .evidence-status[data-state=failed]')",
        );
        await js("document.querySelector('.evidence-detail-card details.evidence-card-body').open=true");
        await wait(
          "Array.from(document.querySelectorAll('.evidence-detail-card button')).some(b=>b.textContent==='继续查看')",
        );
        for (let n = 0; n < 4; n++) {
          const more = await js(
            "Array.from(document.querySelectorAll('.evidence-detail-card button')).find(b=>b.textContent==='继续查看')?.disabled===false",
          );
          if (!more) break;
          await click("继续查看");
          await new Promise((r) => setTimeout(r, 250));
        }
        await wait(
          "document.querySelector('[aria-label=工具动作详情]')?.textContent.includes('operationId')",
        );
        await click("关闭证据审查");
        await js(
          "document.querySelector('[data-citation=\"missing-evidence\"]').click()",
        );
        await wait(
          "document.querySelector('.citation-panel [role=alert]')?.textContent.includes('证据不存在或原记录已删除')",
        );
        await js("document.querySelector('.citation-panel header button').click()");
        passed.push(
          "stable conclusion reference opens the cited record; tool audit filters failed checks and pages immutable output",
        );
      }
      if (process.env.HARNESS_TEST_DEBUG === "1" || process.env.HARNESS_TEST_PREVIEWS === "1") {
        await enableFixtureFullAccess();
      }
      if (process.env.HARNESS_TEST_DEBUG === "1") {
        await wait(
          "Array.from(document.querySelectorAll('.agent-sidebar button')).some(b=>b.textContent.includes('首聊测试'))",
        );
        await js(
          "Array.from(document.querySelectorAll('.agent-sidebar button')).find(b=>b.textContent.includes('首聊测试')).click()",
        );
        await wait(
          "document.querySelector('.agent-dialogue h1')?.textContent==='首聊测试'",
        );
        assert.ok(savedCodeResource);
        fs.writeFileSync(
          path.join(out, "code-project", "debug.py"),
          "value = 41\nvalue += 1\nprint(value)\n",
        );
        debugScenario = { id: savedCodeResource.id, step: 0 };
        await input("排查 Python 问题，收集断点变量后结束调试");
        await click("发送");
        await wait(
          "document.querySelector('.agent-messages')?.textContent.includes('真实断点 value=41')",
          120000,
        );
        await wait("!document.querySelector('#state.live')");
        assert.ok(
          debugScenario.variables.some(
            (v) => v.name === "value" && v.value === "41",
          ),
        );
        assert.equal(debugScenario.debugger.stack[0].line, 2);
        await wait(
          "document.querySelector('[aria-label=\"Python 调试证据\"]')?.textContent.includes('exited')",
        );
        const debugList = await js(
          `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/agent-debuggers'})`,
        );
        assert.equal(debugList.body.debuggers[0].state, "exited");
        assert.ok(debugList.body.debuggers[0].source.actionId);
        assert.equal(
          debugList.body.debuggers[0].source.tool,
          "start_python_debug",
        );
        debugScenario = null;
        passed.push(
          "Agent real Python breakpoint, scopes and value=41 through host RPC with rendered evidence and owned cleanup",
        );
      }
      if (process.env.HARNESS_TEST_PREVIEWS === "1") {
        assert.ok(savedCodeResource);
        previewScenario = { id: savedCodeResource.id, step: 0 };
        await input("启动本地应用让我检查效果");
        await wait(
          "!Array.from(document.querySelectorAll('button')).find(b=>(b.textContent==='发送'||b.getAttribute('aria-label')==='发送'))?.disabled",
        );
        await click("发送");
        await wait(
          "document.querySelector('.agent-messages').textContent.includes('应用已由后端持有')",
          90000,
        );
        await wait("!document.querySelector('#state.live')");
        previewScenario = null;
        const previewsPath = '/api/v2/conversations/threads/' + first.id + '/previews';
        await wait('window.workbench.request({path:' + JSON.stringify(previewsPath) +
          '}).then(r=>r.body.previews?.[0]?.state==="ready")');
        const applications = await js('window.workbench.request({path:' + JSON.stringify(previewsPath) + '})');
        const application = applications.body.previews[0];
        assert.ok(application.source.actionId);
        await click("打开隔离预览");
        const openDeadline = Date.now() + 20000;
        while (
          (!previewWindow || previewWindow.webContents.isLoading()) &&
          Date.now() < openDeadline
        )
          await new Promise((r) => setTimeout(r, 100));
        assert.ok(previewWindow);
        assert.equal(previewWindow.isVisible(), false);
        const isolation = await previewWindow.webContents.executeJavaScript(
          "({node:typeof require,proc:typeof process,buffer:typeof Buffer,bridge:typeof window.workbench,url:location.href,storage:Object.keys(localStorage)})",
        );
        assert.equal(isolation.node, "undefined");
        assert.equal(isolation.bridge, "undefined");
        assert.equal(isolation.proc, "undefined");
        assert.equal(isolation.buffer, "undefined");
        assert.deepEqual(isolation.storage, []);
        const preferences = previewWindow.webContents.getLastWebPreferences();
        assert.equal(preferences.sandbox, true);
        assert.equal(preferences.contextIsolation, true);
        assert.equal(preferences.nodeIntegration, false);
        assert.equal(preferences.nodeIntegrationInSubFrames, false);
        assert.equal(preferences.nodeIntegrationInWorker, false);
        assert.ok(!preferences.preload);
        assert.equal(
          previewWindow.webContents.getWebRTCIPHandlingPolicy(),
          "disable_non_proxied_udp",
        );
        assert.equal(isolation.url, application.url);
        assert.notEqual(
          previewWindow.webContents.session,
          win.webContents.session,
        );
        assert.equal(
          await previewWindow.webContents.executeJavaScript(
            "Notification.requestPermission()",
          ),
          "denied",
        );
        const networkDeadline = Date.now() + 5000;
        let blocked = false;
        while (!blocked && Date.now() < networkDeadline) {
          blocked = await previewWindow.webContents.executeJavaScript(
            "window.crossOriginBlocked===true",
          );
          await new Promise((r) => setTimeout(r, 100));
        }
        assert.equal(blocked, true);
        const blank = await previewWindow.webContents.executeJavaScript(
          "window.blankPrivileges",
        );
        assert.ok(Object.values(blank).every((value) => value === "undefined"));
        await new Promise((r) => setTimeout(r, 1000));
        const frames = previewWindow.webContents.mainFrame.frames;
        assert.ok(frames.length >= 2);
        for (const frame of frames) {
          const state = await frame.executeJavaScript(
            "({node:typeof require,proc:typeof process,buffer:typeof Buffer,bridge:typeof window.workbench})",
          );
          assert.ok(
            Object.values(state).every((value) => value === "undefined"),
            JSON.stringify(state),
          );
        }
        const reports = await previewWindow.webContents.executeJavaScript(
          "window.frameReports",
        );
        assert.ok(
          reports.every((report) =>
            ["node", "proc", "buffer", "bridge"].every(
              (key) => report[key] === "undefined",
            ),
          ),
          JSON.stringify(reports),
        );
        assert.equal(stunPackets, 0);
        assert.equal(BrowserWindow.getAllWindows().length, 2);
        const csvTarget=path.join(out,"preview-tasks.csv");
        const originalSaveDialog=dialog.showSaveDialog;
        dialog.showSaveDialog=async()=>({canceled:false,filePath:csvTarget});
        try {
          await previewWindow.webContents.executeJavaScript(`(()=>{const a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['title,status\\nexample,done\\n'],{type:'text/csv'}));a.download='tasks.csv';document.body.append(a);a.click();a.remove();})()`,true);
          let saved=null;const deadline=Date.now()+20000;
          while(Date.now()<deadline){
            const rows=await js(`window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/previews/${application.id}/downloads'})`);
            saved=rows.body.downloads?.find(r=>r.fileName==='tasks.csv'&&r.state==='saved');
            if(saved)break;
            await new Promise(r=>setTimeout(r,100));
          }
          assert.ok(saved,'blob CSV must receive a durable saved receipt');
          assert.equal(fs.readFileSync(csvTarget,'utf8'),'title,status\nexample,done\n');
          assert.equal(saved.hash,require('node:crypto').createHash('sha256').update(fs.readFileSync(csvTarget)).digest('hex'));
          assert.equal(saved.actor,'human');
          await wait("document.querySelector('[aria-label=应用预览成果]')?.textContent.includes('tasks.csv')");
          passed.push('isolated Blob CSV download uses reserved private staging, explicit save choice and durable byte/hash receipt');
        } finally {dialog.showSaveDialog=originalSaveDialog;}
        assert.equal(await js("!!document.querySelector('[aria-label=浏览器]')"),false);
        await input('浏览预览前的草稿');
        await click('新标签页');
        await click('浏览器');
        assert.equal(await js("getComputedStyle(document.querySelector('#railside')).display"),"none");
        await wait("Array.from(document.querySelector('[aria-label=选择本地预览]')?.options||[]).some(o=>o.value!=='' )");
        await js(`(()=>{const e=document.querySelector('[aria-label=选择本地预览]');e.value=${JSON.stringify(application.id)};e.dispatchEvent(new Event('change',{bubbles:true}));})()`);
        const browserDeadline=Date.now()+15000;let browserContents;
        while(Date.now()<browserDeadline){browserContents=mainTestWindow.contentView.children.find(v=>v.webContents?.getURL()===application.url)?.webContents;if(browserContents&&!browserContents.isLoading())break;await new Promise(r=>setTimeout(r,100));}
        assert.ok(browserContents,'right drawer hosts a real WebContentsView');
        assert.equal(await browserContents.executeJavaScript('typeof window.workbench'),'undefined');
        assert.equal(browserContents.getLastWebPreferences().sandbox,true);
        await click('引用页面或选中文字');
        await wait("document.querySelector('#agent-composer').value.includes('Owned application fixture')");
        assert.ok(await js(`document.querySelector('#agent-composer').value.includes(${JSON.stringify(application.url)})`));
        assert.ok(await js("document.querySelector('#agent-composer').value.startsWith('浏览预览前的草稿')"));
        const browserRecord=fs.readFileSync(path.join(process.env.HARNESS_DATA,'browser-history.jsonl'),'utf8');
        assert.ok(browserRecord.includes('"operation":"quote"'));
        await js("document.querySelector('[aria-label=收起浏览器]').click()");
        await wait("!document.querySelector('[aria-label=浏览器]')");
        await wait("document.activeElement?.matches('.side-start input')");
        assert.ok(browserContents.isDestroyed(),'closing the tab releases the native browser');
        await input('');
        passed.push('right browser is opt-in, unprivileged native view; actual page quote pins URL and enters draft with durable human provenance');
        await click("反馈运行效果");
        assert.ok(
          await js(
            `document.querySelector('#agent-composer').value.includes(${JSON.stringify(application.revision)})`,
          ),
        );
        const readinessPath = path.join(
          process.env.HARNESS_DATA,
          "runs",
          "workbench",
          "previews",
          first.id,
          application.id + ".ready",
        );
        const readyOriginal = fs.readFileSync(readinessPath);
        fs.writeFileSync(readinessPath, "[]");
        try {
          await wait(
            "Array.from(document.querySelectorAll('[aria-label=应用预览成果] article')).some(a=>a.textContent.includes('预览状态待核对')&&Array.from(a.querySelectorAll('button')).some(b=>b.textContent==='停止应用'&&!b.disabled))",
          );
        } finally {
          fs.writeFileSync(readinessPath, readyOriginal);
        }
        passed.push(
          "corrupt readiness evidence remains unknown while the actually owned process keeps an enabled stop entry",
        );
        await wait("Array.from(document.querySelectorAll('[aria-label=应用预览成果] button')).some(b=>b.textContent==='打开隔离预览'&&!b.disabled)");
        if (previewWindow.isDestroyed()) {
          await click("打开隔离预览");
          await wait("!!document.querySelector('[aria-label=应用预览成果]')");
          const reopenedDeadline=Date.now()+10000;
          while ((previewWindow.isDestroyed()||previewWindow.webContents.getURL()!==application.url) && Date.now()<reopenedDeadline) await new Promise(r=>setTimeout(r,50));
          assert.equal(previewWindow.isDestroyed(),false);
        }
        await request(
          `/api/v2/projects/${project.body.id}/resources/${savedCodeResource.id}/permission`,
          { permission: "none", confirm: true },
        );
        const refreshed = new Promise((r) =>
          win.webContents.once("did-finish-load", r),
        );
        win.webContents.reload();
        await refreshed;
        await wait("!!document.querySelector('#agent-composer')");
        previewScenario = {
          id: savedCodeResource.id,
          step: 0,
          mode: "stop",
          previewId: application.id,
        };
        await input("已撤销代码权限，请停止刚才的应用");
        await wait(
          "!Array.from(document.querySelectorAll('button')).find(b=>(b.textContent==='发送'||b.getAttribute('aria-label')==='发送'))?.disabled",
        );
        await click("发送");
        await wait(
          "document.querySelector('.agent-messages').textContent.includes('撤销代码权限后已停止自有应用')",
          60000,
        );
        await wait("!document.querySelector('#state.live')");
        previewScenario = null;
        await wait(
          "document.querySelector('[aria-label=应用预览成果]')?.textContent.includes('已失效')",
        );
        const closeDeadline = Date.now() + 10000;
        while (!previewWindow.isDestroyed() && Date.now() < closeDeadline)
          await new Promise((r) => setTimeout(r, 100));
        assert.equal(previewWindow.isDestroyed(), true);
        passed.push(
          "Agent RPC starts backend-owned app; isolated hidden preview has no Node/bridge/cross-origin access and feedback pins version; stop expires and closes preview",
        );
      }
      if (process.env.HARNESS_TEST_SUBTASKS === "1") {
        subtaskScenario = { parentStep: 0, steps: {} };
        await input("SUBTASK_PARENT 派发两份独立报告并汇总");
        await click("发送");
        await wait(
          "document.querySelector('.agent-messages').textContent.includes('SUBTASK_PARENT_JOINED')",
          120000,
        );
        await wait(
          "document.querySelector('.subtask-pane')?.textContent.includes('completed')",
        );
        const page = (
          await js(
            `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/subtasks'})`,
          )
        ).body;
        assert.equal(page.tasks.length, 2);
        assert.ok(page.tasks.every((t) => t.state === "completed"));
        await js("document.querySelector('.workflow-options').open=false");
        await click("新标签页");
        await click("子 Agent");
        await wait("document.querySelectorAll('.side-agent-row').length === 2");
        await js("document.querySelector('.side-agent-row').click()");
        await wait("!!document.querySelector('.side-agent-detail')");
        assert.equal(await js(`document.querySelector('[data-conversation-id="${first.id}"] > button').getAttribute('aria-current')`), "page");
        await click("返回列表");
        await click("收起右侧栏");
        passed.push("real child jobs open as summaries in the parent's right-side tab");
        assert.equal(subtaskScenario.concurrentReports, true);
        const runtime = JSON.parse(
          fs.readFileSync(
            path.join(
              process.env.HARNESS_DATA,
              "runs",
              first.id,
              "runtime.json",
            ),
            "utf8",
          ),
        );
        const budget = JSON.parse(
          fs.readFileSync(
            path.join(
              process.env.HARNESS_DATA,
              "runs",
              first.id,
              "execution-runs",
              runtime.run_id + ".json",
            ),
            "utf8",
          ),
        );
        assert.equal(budget.usedCalls, 6);
        assert.ok(
          Object.values(budget.allocations).every(
            (a) => a.terminal && a.used === 2,
          ),
        );
        passed.push(
          "two actual child agents run concurrently, publish separate immutable reports, charge six shared model calls, join in parent and expose read-only child audit",
        );
        if (process.env.HARNESS_TEST_SUBTASK_NAV === "1") {
          finish();
          return;
        }
        const source = path.join(out, "subtask-code-source");
        fs.mkdirSync(source);
        fs.writeFileSync(path.join(source, "value.txt"), "CLEAN_BASE");
        fs.writeFileSync(path.join(source, ".env"), "DO_NOT_COPY=private");
        const git = (args) =>
          require("node:child_process").execFileSync(
            process.env.HARNESS_GIT,
            args,
            { cwd: source, windowsHide: true },
          );
        git(["init", "-b", "agent/source"]);
        git(["config", "user.name", "Fixture"]);
        git(["config", "user.email", "fixture@example.invalid"]);
        git(["add", "."]);
        git(["commit", "-m", "base"]);
        fs.writeFileSync(path.join(source, "value.txt"), "DIRTY_BASE");
        const cp = (
          await request("/api/v2/projects", { name: "子任务代码项目" })
        ).body;
        const cr = (
          await request("/api/v2/projects/" + cp.id + "/resources", {
            path: source,
            kind: "code",
          })
        ).body;
        assert.equal(
          (
            await request(
              "/api/v2/projects/" +
                cp.id +
                "/resources/" +
                cr.id +
                "/permission",
              { permission: "read", write: true, execute: true, confirm: true },
            )
          ).status,
          200,
        );
        assert.equal(
          (
            await request(
              "/api/v2/conversations/threads/" + first.id + "/scope",
              { projectId: cp.id, resourceIds: [cr.id] },
            )
          ).status,
          200,
        );
        const ws = (await request("/api/v2/workspaces", { path: source })).body;
        const gs = (
          await js(
            `window.workbench.request({path:'/api/v2/workspaces/${ws.id}/git'})`,
          )
        ).body;
        subtaskScenario = {
          mode: "code",
          parentStep: 0,
          steps: {},
          checks: {},
          resource: cr.id,
          revision: gs.revision,
        };
        win.webContents.reload();
        await wait("!!document.querySelector('#agent-composer')");
        await input(
          "SUBTASK_PARENT_CODE 派发同资源的两份隔离修改，报告实际检查",
        );
        await wait(
          "Array.from(document.querySelectorAll('button')).some(b=>(b.textContent==='发送'||b.getAttribute('aria-label')==='发送')&&!b.disabled)",
        );
        await click("发送");
        await wait(
          "document.querySelector('.agent-messages').textContent.includes('SUBTASK_PARENT_CODE')",
        );
        await wait(
          `(async()=>{const r=await window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/subtasks'});return r.body.tasks.filter(t=>t.kind==='code'&&t.state==='completed').length===2})()`,
          180000,
        );
        assert.equal(
          fs.readFileSync(path.join(source, "value.txt"), "utf8"),
          "DIRTY_BASE",
        );
        assert.equal(subtaskScenario.checks.A.process.exitCode, 0);
        assert.equal(subtaskScenario.checks.B.process.exitCode, 1);
        const codeTasks = (
          await js(
            `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/subtasks'})`,
          )
        ).body.tasks.filter((t) => t.kind === "code");
        assert.notEqual(codeTasks[0].snapshot.path, codeTasks[1].snapshot.path);
        assert.deepEqual(
          codeTasks
            .map((t) =>
              fs.readFileSync(path.join(t.snapshot.path, "value.txt"), "utf8"),
            )
            .sort(),
          ["CHILD_A", "CHILD_B"],
        );
        passed.push(
          "same source creates distinct dirty-baseline worktrees; real child writes and checks stay isolated, credentials are absent and missing dependency produces real failed check",
        );
        await wait(
          `(async()=>{const r=await window.workbench.request({path:'/api/v2/conversations/threads'});return !r.body.threads.find(t=>t.id==='${first.id}').runtime.active})()`,
        );
        const briefs = (await js(`window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/subtasks/overview'})`)).body.tasks;
        assert.equal(briefs.filter(row=>row.runId===codeTasks[0].parentRunId).length,2);
        assert.ok(briefs.every(row=>!Object.hasOwn(row,'result')&&!Object.hasOwn(row,'resources')));
        passed.push("child check details remain in parent evidence, with only short summaries exposed in the side tab");
        if(process.env.HARNESS_TEST_CONTEXT_CHILDREN==='1') {
          const owners=[];
          for(const task of codeTasks) {
            const context=(await js(`window.workbench.request({path:'/api/v2/conversations/threads/${task.childId}/context'})`)).body;
            assert.ok(context.totalCheckpoints>=3,JSON.stringify({task:task.id,count:context.totalCheckpoints}));
            assert.ok(context.checkpoints.every(c=>c.role==='executor'&&c.before.capacity===28000&&c.after.estimatedTotal<28000));
            owners.push(new Set(context.checkpoints.map(c=>c.id)));
          }
          assert.ok([...owners[0]].every(id=>!owners[1].has(id)));
          const charged=JSON.parse(fs.readFileSync(path.join(process.env.HARNESS_DATA,'runs',first.id,'execution-runs',codeTasks[0].parentRunId+'.json'),'utf8'));
          assert.equal(charged.usedCalls,18);
          assert.ok(Object.values(charged.allocations).every(a=>a.terminal&&a.used===8));
          passed.push('two real isolated child processes each cross at least three context boundaries, preserve actual write/check results and independent checkpoints, and charge all 18 parent/child calls without refilling');
        }
        for (const task of codeTasks) {
          const changes = (await js(`window.workbench.request({path:'/api/v2/conversations/threads/${task.childId}/changes'})`));
          assert.equal(changes.status, 200);
          const change = changes.body.changes.find(c => c.operation === 'write' && c.access === 'readable');
          assert.ok(change?.revision);
          const detail = (await js(`window.workbench.request({path:'/api/v2/conversations/threads/${task.childId}/changes/${change.id}'})`)).body;
          assert.equal(detail.files[0].attribution, 'verified_file_write');
          const retained = await js(`window.workbench.request({path:'/api/v2/conversations/threads/${task.childId}/changes/${change.id}/files/0?view=after&revision=${change.revision}'})`);
          assert.equal(retained.status, 200);
          assert.equal(retained.body.text, fs.readFileSync(path.join(task.snapshot.path,'value.txt'),'utf8'));
        }
        passed.push('completed child source versions remain auditable after parent process exits without enabling child execution');
        let previousRun = codeTasks[0].parentRunId;
        if (process.env.HARNESS_TEST_INTEGRATIONS === "1") {
          subtaskScenario = null;
          const a = codeTasks.find(
            (t) =>
              fs.readFileSync(
                path.join(t.snapshot.path, "value.txt"),
                "utf8",
              ) === "CHILD_A",
          );
          const b = codeTasks.find((t) => t.id !== a.id);
          integrationScenario = {
            phase: "initial",
            step: 0,
            taskA: a.id,
            taskB: b.id,
            resource: cr.id,
          };
          await input(
            "INTEGRATION_FIXTURE 整合两份交付，冲突等我决定，重新检查目标",
          );
          await wait(
            "Array.from(document.querySelectorAll('button')).some(b=>(b.textContent==='发送'||b.getAttribute('aria-label')==='发送')&&!b.disabled)",
          );
          await click("发送");
          await wait(
            "document.querySelector('.agent-messages').textContent.includes('INTEGRATION_NEEDS_USER')",
            180000,
          );
          assert.equal(
            fs.readFileSync(path.join(source, "value.txt"), "utf8"),
            "CHILD_A",
          );
          await wait("!!document.querySelector('.integration-pane')");
          await js(
            "document.querySelector('.integration-pane summary').click()",
          );
          // The open plan stays pinned if an earlier poll arrived before plan B.
          // Choose the actual conflict source explicitly, as a user would.
          await wait(`Array.from(document.querySelectorAll('[aria-label=整合计划] option')).some(o=>o.value===${JSON.stringify(integrationScenario.planB)})`);
          await js(`(()=>{const e=document.querySelector('[aria-label=整合计划]');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,${JSON.stringify(integrationScenario.planB)});e.dispatchEvent(new Event('change',{bubbles:true}));})()`);
          await wait(
            "!!document.querySelector('[aria-label=冲突取舍]')",
            45000,
          );
          await js(
            "(()=>{const e=document.querySelector('[aria-label=冲突取舍理由]');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(e,'保留已核对目标，不采用B的重叠替换');e.dispatchEvent(new Event('input',{bubbles:true}));})()",
          );
          await click("确认此文件的取舍");
          await wait("!document.querySelector('[aria-label=冲突取舍]')", 45000);
          const endpoint =
            "/api/v2/conversations/threads/" +
            first.id +
            "/integrations/" +
            integrationScenario.planB;
          const decided = (
            await js(`window.workbench.request({path:'${endpoint}'})`)
          ).body;
          assert.equal(decided.files[0].choice.actor, "user");
          assert.equal(decided.files[0].choice.choice, "target");
          await wait(
            `(async()=>{const r=await window.workbench.request({path:'/api/v2/conversations/threads'});return !r.body.threads.find(t=>t.id==='${first.id}').runtime.active})()`,
          );
          integrationScenario = {
            ...integrationScenario,
            phase: "apply-user",
            step: 0,
            hashB: decided.planHash,
          };
          await click("让 Agent 整合并重查");
          await wait(
            "document.querySelector('#agent-composer').value.includes('expected_hash=')",
          );
          await wait(
            "Array.from(document.querySelectorAll('button')).some(b=>(b.textContent==='发送'||b.getAttribute('aria-label')==='发送')&&!b.disabled)",
          );
          await click("发送");
          await wait(
            "document.querySelector('.agent-messages').textContent.includes('INTEGRATION_DONE')",
            120000,
          );
          const checked = (
            await js(`window.workbench.request({path:'${endpoint}'})`)
          ).body;
          assert.equal(checked.targetCheck.status, "passed");
          assert.equal(
            fs.readFileSync(path.join(source, "value.txt"), "utf8"),
            "CHILD_A",
          );
          fs.writeFileSync(
            path.join(source, "advanced.txt"),
            "external target advance",
          );
          const stale = (
            await js(`window.workbench.request({path:'${endpoint}'})`)
          ).body;
          assert.equal(stale.targetStale, true);
          assert.equal(stale.targetCheck.status, "stale");
          passed.push(
            "Agent integrates actual isolated delivery, runs and binds a new target check; overlap waits for explicit human UI choice and external target advance expires check",
          );
          integrationScenario = null;
          await wait(
            `(async()=>{const r=await window.workbench.request({path:'/api/v2/conversations/threads'});return !r.body.threads.find(t=>t.id==='${first.id}').runtime.active})()`,
          );
        }
        for (const phase of ["startup", "running"]) {
          subtaskScenario = {mode: "cancel", parentStep: 0, steps: {}};
          await input("SUBTASK_PARENT_CANCEL " + phase);
          await click("发送");
          const taskRoute = "/api/v2/conversations/threads/" + first.id + "/subtasks";
          const tasks = `window.workbench.request({path:${JSON.stringify(taskRoute)}}).then(r=>r.body.tasks)`;
          const activePair = `${tasks}.then(rows=>rows.filter(t=>t.parentRunId!=='${previousRun}'&&t.kind==='report'&&t.state==='running'))`;
          await wait(activePair+".then(rows=>rows.length===2)", 30000);
          const pair = await js(activePair);
          const runId = pair[0].parentRunId;
          if (phase === "running") {
            const deadline = Date.now() + 20000;
            while (!(subtaskScenario.steps.A && subtaskScenario.steps.B)) {
              assert.ok(Date.now() < deadline, "both child provider calls must be in flight");
              await new Promise(resolve => setTimeout(resolve, 100));
            }
          }
          assert.equal((await request("/api/v2/conversations/threads/" + first.id + "/stop", {})).status, 200);
          await wait(`${tasks}.then(rows=>rows.filter(t=>t.parentRunId==='${runId}'&&t.state==='cancelled').length===2)`, 40000);
          const ids = [first.id, ...pair.map(task=>task.childId)];
          await wait(`window.workbench.request({path:'/api/v2/conversations/threads'}).then(r=>${JSON.stringify(ids)}.every(id=>r.body.threads.some(t=>t.id===id&&!t.runtime.active&&t.runtime.state==='interrupted')))`, 40000);

          const runs = path.join(process.env.HARNESS_DATA, "runs");
          const ledger = JSON.parse(fs.readFileSync(path.join(runs, first.id, "execution-runs", runId+".json"), "utf8"));
          const allocations = pair.map(task=>ledger.allocations[task.id]);
          assert.ok(allocations.every(entry=>entry.terminal && entry.used <= 1));
          if (phase === "running") assert.ok(allocations.every(entry=>entry.used === 1));
          assert.equal(ledger.usedCalls, 1 + allocations.reduce((sum, entry)=>sum+entry.used, 0));
          const journal = fs.readFileSync(path.join(runs, first.id, "events.jsonl"), "utf8").trim().split(/\r?\n/).map(JSON.parse);
          assert.ok(journal.some(event=>event.act==="subtasks_joined" && event.run_id===runId &&
            event.result.unknown===false && event.result.tasks.every(task=>task.state==="cancelled")));
          previousRun = runId;
          passed.push(`parent stop during ${phase} confirms both child exits, joins the parent and releases reservations while retaining actual charges: ${allocations.map(entry=>entry.used).join(",")}`);
        }
        subtaskScenario = null;
      }
      if (process.env.HARNESS_TEST_DISCUSSIONS === "1") {
        let remembered = null;
        if (process.env.HARNESS_TEST_ARTIFACTS === "1") {
          await openWorkflowPane("materials");
          const outputs = (
            await js(
              `window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/artifacts'})`,
            )
          ).body.artifacts;
          remembered = outputs.find((a) => a.title === "Agent report");
          assert.ok(remembered);
          await js(
            `(()=>{const a=document.querySelector('[aria-label=选择成果]');a.value='${remembered.id}';a.dispatchEvent(new Event('change',{bubbles:true}));})()`,
          );
          await wait(
            `Array.from(document.querySelector('[aria-label=成果版本]').options).some(o=>o.value==='${remembered.versions[0].id}')`,
          );
          await js(
            `(()=>{const e=document.querySelector('[aria-label=成果版本]');e.value='${remembered.versions[0].id}';e.dispatchEvent(new Event('change',{bubbles:true}));})()`,
          );
        }
        assert.equal((await setGrant(resource.body.id, "read")).status, 200);
        assert.equal((await setScope(resource.body.id)).status, 200);
        assert.ok((await getScope()).body.resources.some(item=>item.id===resource.body.id));
        delayedSend = { id: first.id, committed: false, done: false };
        await input("LATE_SOURCE_FIXTURE SOURCE_ONLY_SECRET 原会话保持独立");
        await click("发送");
        const commitUntil = Date.now() + 15000;
        while (!delayedSend.committed && Date.now() < commitUntil)
          await new Promise((r) => setTimeout(r, 50));
        assert.ok(delayedSend.committed);
        const parentRuntime = (
          await js(
            "window.workbench.request({path:'/api/v2/conversations/threads'})",
          )
        ).body.threads.find((t) => t.id === first.id).runtime;
        await click("用这段回复开新会话");
        const discussionDialog = 'dialog[open][aria-label="用这段回复开新会话"]';
        await wait(`!!document.querySelector(${JSON.stringify(discussionDialog)})`);
        await js(`(() => {
          const dialog = document.querySelector(${JSON.stringify(discussionDialog)});
          dialog.querySelector('summary').click();
          const title = dialog.querySelector('input:not([type=checkbox])');
          Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(title,'旁支隔离验收');
          title.dispatchEvent(new Event('input',{bubbles:true}));
          const background = dialog.querySelector('textarea');
          Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(background,'CONTEXT_SELECTED 用户确认只携带这段静态背景');
          background.dispatchEvent(new Event('input',{bubbles:true}));
        })()`);
        await click("新建会话");
        await wait(
          "document.querySelector('.agent-dialogue h1')?.textContent==='旁支隔离验收'",
        );
        const listing = (
          await js(
            "window.workbench.request({path:'/api/v2/conversations/threads'})",
          )
        ).body.threads;
        const child = listing.find((t) => t.title === "旁支隔离验收");
        assert.ok(child);
        assert.equal(child.projectId, null);
        assert.equal(child.discussionOf.conversationId, first.id);
        assert.equal(
          listing.find((t) => t.id === first.id).runtime.run_id,
          parentRuntime.run_id,
        );
        const scope = (
          await js(
            `window.workbench.request({path:'/api/v2/conversations/threads/${child.id}/scope'})`,
          )
        ).body;
        assert.equal(scope.resources.length, 0);
        const inputs = (
          await js(
            `window.workbench.request({path:'/api/v2/conversations/threads/${child.id}/attachments'})`,
          )
        ).body;
        assert.equal(inputs.attachments.length, 0);
        discussionScenario = { step: 0, parentResource: resource.body.id };
        await input(
          "DISCUSSION_CHILD_FIXTURE 请解释所选背景，并核对是否有原资料权限",
        );
        await wait(
          "!Array.from(document.querySelectorAll('button')).find(b=>(b.textContent==='发送'||b.getAttribute('aria-label')==='发送'))?.disabled",
        );
        await click("发送");
        await wait(
          "document.querySelector('.agent-messages').textContent.includes('独立讨论只带入确认的背景')",
          90000,
        );
        await wait("!document.querySelector('#state.live')");
        discussionScenario = null;
        await input("CHILD_DRAFT_KEEP");
        const ackUntil = Date.now() + 20000;
        while (!delayedSend.done && Date.now() < ackUntil)
          await new Promise((r) => setTimeout(r, 50));
        assert.ok(delayedSend.done);
        await new Promise((r) => setTimeout(r, 350));
        assert.equal(
          await js("document.querySelector('#agent-composer').value"),
          "CHILD_DRAFT_KEEP",
        );
        assert.equal(
          await js("document.querySelector('.agent-dialogue h1').textContent"),
          "旁支隔离验收",
        );
        await wait(
          "Array.from(document.querySelectorAll('.agent-sidebar button')).find(b=>b.textContent.includes('首聊测试'))?.textContent.includes('有新进展')",
        );
        await click("新聊天");
        await input("INDEPENDENT_NEW_FIXTURE");
        await click("创建会话");
        await click("发送");
        await wait(
          "document.querySelector('.agent-messages').textContent.includes('本地测试模型')",
        );
        await wait("!document.querySelector('#state.live')");
        const independent = (
          await js(
            "window.workbench.request({path:'/api/v2/conversations/threads'})",
          )
        ).body.threads.find((t) => t.title === "INDEPENDENT_NEW_FIXTURE");
        assert.equal(independent.projectId, null);
        assert.equal(independent.discussionOf, undefined);
        assert.equal(
          (
            await js(
              `window.workbench.request({path:'/api/v2/conversations/threads/${independent.id}/scope'})`,
            )
          ).body.resources.length,
          0,
        );
        await js(
          "Array.from(document.querySelectorAll('.agent-sidebar button')).find(b=>b.textContent.includes('旁支隔离验收')).click()",
        );
        await wait(
          "document.querySelector('#agent-composer').value==='CHILD_DRAFT_KEEP'",
        );
        const reload = new Promise((r) =>
          win.webContents.once("did-finish-load", r),
        );
        win.webContents.reload();
        await reload;
        await wait(
          "document.querySelector('#agent-composer')?.value==='CHILD_DRAFT_KEEP'",
        );
        await wait("!!document.querySelector('.discussion-context summary')");
        await js(
          "document.querySelector('.discussion-context summary').click()",
        );
        await wait(
          "document.querySelector('.discussion-context').textContent.includes('CONTEXT_SELECTED')",
        );
        await click("返回背景来源会话");
        await wait(
          "document.querySelector('.agent-dialogue h1').textContent==='首聊测试'",
        );
        await wait(
          "document.querySelector('.agent-messages').textContent.includes('LATE_SOURCE_REPLY')",
        );
        if (remembered)
          await wait(
            `document.querySelector('[aria-label=成果版本]')?.value==='${remembered.versions[0].id}'`,
          );
        delayedSend = null;
        passed.push(
          "related discussion copies only confirmed text, denies parent resources, keeps parent running; delayed source acknowledgement preserves child draft/unread state; independent chat and artifact selection survive switching/reload",
        );
      }
      await input("保留当前草稿");
      await click("新聊天");
      await click("创建会话");
      await wait(`!!document.querySelector('.agent-sidebar [data-conversation-id]:not([data-conversation-id="${first.id}"]) > [aria-current=page]')`);
      await input("另一份草稿");
      await returnToFirstConversation();
      await wait(
        "document.querySelector('#agent-composer').value==='保留当前草稿'",
      );
      const loaded = new Promise((r) =>
        win.webContents.once("did-finish-load", r),
      );
      win.webContents.reload();
      await loaded;
      await wait(
        "document.querySelector('#agent-composer')?.value==='保留当前草稿'",
      );
      passed.push(
        "history and per-conversation drafts survive switching and reload",
      );
      await js("document.querySelector('.surface-navigation [aria-label=工作间]').click()");
      await wait("!!document.querySelector('[data-surface=workbench]:not([hidden])')");
      await js("document.querySelector('.surface-navigation [aria-label=对话]').click()");
      await wait("!!document.querySelector('[data-surface=agent]:not([hidden])')");
      await wait(
        "document.querySelector('#agent-composer')?.value==='保留当前草稿'",
      );
      passed.push("optional engineering surface preserves conversation draft");
      if(process.env.HARNESS_TEST_SIDEBAR_LAYOUT==='1')await require('./accept_sidebar_layout.cjs')({win,js,wait,click,input,request,passed,out,first,calls:()=>calls});
      if(process.env.HARNESS_TEST_MEMORY_V3==='1')await require('./accept_memory_v3.cjs')({win,js,wait,click,input,request,passed,out,first,calls:()=>calls});
      if (process.env.HARNESS_TEST_REVIEW_FIXES === "1")
        await require("./accept_review_fixes.cjs")({ js, wait, click, input, request, passed, out, first, holdScope });
      if (process.env.HARNESS_TEST_QUESTION_RAIL === "1")
        await require("./accept_question_rail.cjs")({ js, wait, click, request, passed, first });
      if (process.env.HARNESS_TEST_DARK_THEME === "1")
        await require("./accept_dark_theme.cjs")({ win, js, wait, click, request, passed, out });
      if (process.env.HARNESS_TEST_CHANGE_OVERVIEW === "1") {
        await enableFixtureFullAccess();
        await require("./accept_change_overview.cjs")({ win, js, wait, click, request, passed, out,
          setFixture: fixture => { projectActivityFixture = fixture; },
        });
        finish();
        return;
      }
      if (process.env.HARNESS_TEST_ACTION_FILE_REVIEW === "1") {
        await enableFixtureFullAccess();
        await require("./accept_action_file_review.cjs")({ win, js, wait, request, passed, out,
          setFixture: handler => { projectActivityFixture = handler; },
        });
        finish();
        return;
      }
      if (process.env.HARNESS_TEST_SIDE_WORKSPACE === "1") {
        await enableFixtureFullAccess();
        await require("./accept_side_workspace.cjs")({win, js, wait, click, request, out, passed,
          setFixture: handler => {projectActivityFixture = handler;},
        });
        finish();
        return;
      }
      if (process.env.HARNESS_TEST_IMAGE_EVENT_CARDS === "1") {
        await enableFixtureFullAccess();
        await require("./accept_image_event_cards.cjs")({win,js,wait,click,request,out,passed,
          setFixture: handler => {projectActivityFixture = handler;}});
        finish();
        return;
      }
      if (process.env.HARNESS_TEST_RUNTIME_REGRESSION) {
        await require("./accept_runtime_regression.cjs")({ js, wait, request, passed, out,
          setFixture: handler => { projectActivityFixture = handler; },
        });
        finish();
        return;
      }
      if (process.env.HARNESS_TEST_PROJECT_ACTIVITY === "1")
        await require("./accept_project_activity.cjs")({
          win, js, wait, click, input, request, passed, out, first, holdScope,
          setFixture: fixture => { projectActivityFixture = fixture; },
        });
      if(process.env.HARNESS_TEST_COMPACT_ACTIVITY==='1')
        await require('./accept_compact_activity.cjs')({win,js,wait,click,request,passed,out,first});
      if(process.env.HARNESS_TEST_SURFACES==='1')await require('./accept_surfaces.cjs')({win,js,wait,click,input,request,passed,out,first,calls:()=>calls});
      if(process.env.HARNESS_TEST_RESTORE_UI==='1')await require('./accept_restore_ui.cjs')({win,js,wait,click,input,request,passed,out,first,calls:()=>calls});
      if(process.env.HARNESS_TEST_MODEL_DISCOVERY==='1')await require('./accept_model_discovery.cjs')({win,js,wait,click,request,passed,out,first,calls:()=>calls,modelListReads:()=>modelListReads});
      if(process.env.HARNESS_TEST_SIMPLE_CONTROLS==='1')await require('./accept_simple_controls.cjs')({win,js,wait,click,request,passed,out,first,calls:()=>calls});
      if(process.env.HARNESS_TEST_TOOL_HANDOFF==='1') {
        await enableFixtureFullAccess();
        await require('./accept_tool_handoff.cjs')({win,js,wait,input,request,passed,out,first,calls:()=>calls});
      }
      await returnToFirstConversation();
      await wait("document.querySelector('.agent-dialogue h1').textContent.includes('首聊测试')");
      await wait("document.querySelector('.agent-messages').textContent.includes('首聊测试')");
      // Keep the two short fixture turns scrollable even with compact spacing.
      await js("document.querySelector('.agent-messages').style.maxHeight='120px'");
      assert.ok(await js("(()=>{const el=document.querySelector('.agent-messages');return el.scrollHeight-el.clientHeight>100})()"), "scroll fixture requires overflowing history");
      const previousFixture = projectActivityFixture;
      const replyText = "滚动测试后台答复";
      let heldScrollReply;
      projectActivityFixture = (body, res, tool) => {
        if (!body.messages.some(m => m.role === "user" && typeof m.content === "string" && m.content.includes("SCROLL_ANCHOR_FIXTURE")))
          return previousFixture?.(body, res, tool);
        heldScrollReply = res;
        return true;
      };
      try {
        await input("SCROLL_ANCHOR_FIXTURE");
        await click("发送");
        const deadline = Date.now() + 25000;
        while (!heldScrollReply && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 50));
        assert.ok(heldScrollReply, "scroll fixture must receive the model request");
        // Sending follows the new user message. Scroll away while its reply is still pending.
        await js(`(()=>{
          const el = document.querySelector('.agent-messages');
          el.dispatchEvent(new WheelEvent('wheel', {deltaY:-120}));
          el.scrollTop = 0;
          el.dispatchEvent(new Event('scroll'));
        })()`);
        heldScrollReply.writeHead(200, {"Content-Type": "text/event-stream"});
        heldScrollReply.end("data: " + JSON.stringify({choices:[{delta:{content:replyText},finish_reason:"stop"}]}) + "\n\ndata: [DONE]\n\n");
        await wait(`document.querySelector('.agent-messages').textContent.includes(${JSON.stringify(replyText)})`);
      } finally {
        projectActivityFixture = previousFixture;
        if (heldScrollReply && !heldScrollReply.writableEnded) heldScrollReply.end();
      }
      await wait("window.workbench.request({path:'/api/v2/conversations/threads'}).then(r=>r.body.threads.every(t=>!t.runtime?.active))");
      assert.ok(await js("document.querySelector('.agent-messages').scrollTop<5"));
      await click("有新内容，返回底部");
      await wait("(()=>{const el=document.querySelector('.agent-messages');return el.scrollHeight-el.scrollTop-el.clientHeight<32})()");
      passed.push("new output preserves the reader's scroll position and its notice returns to the end");
      await js("document.querySelector('.agent-messages').style.maxHeight=''");
      await input("停止用例");
      await wait(
        "!Array.from(document.querySelectorAll('button')).find(b=>(b.textContent==='发送'||b.getAttribute('aria-label')==='发送'))?.disabled",
      );
      await click("发送");
      await wait("!!document.querySelector('#state.live')");
      await wait("document.querySelector('.role-heartbeat[data-role=executor]')?.dataset.state==='running'");
      await click("请求停止");
      await wait("!document.querySelector('#state.live')");
      await wait("document.querySelectorAll('.role-heartbeat[data-state=running]').length===0");
      assert.equal(
        await js("!!document.querySelector('[aria-label=正在生成]')"),
        false,
      );
      passed.push(
        "active generation stops at the execution boundary and stale stream disappears",
      );
      const threads = await js(
        "window.workbench.request({path:'/api/v2/conversations/threads'})",
      );
      const id = threads.body.threads.find((t) => !t.subtaskOf).id;
      assert.equal(threads.body.threads[0].workspaceId, null);
      const stop = await js(
        `window.workbench.request({path:'/api/v2/conversations/threads/${id}/stop',method:'POST',requestId:'stop-fixture',body:{}})`,
      );
      assert.equal(stop.status, 200);
      passed.push(
        "stop command uses real session control without project registration",
      );
      if (process.env.HARNESS_TEST_STAGES === "1") {
        const created = await request("/api/v2/conversations/threads", {
          title: "L0 阶段验收",
        });
        const tid = created.body.id;
        const sent = await request(
          "/api/v2/conversations/threads/" + tid + "/send",
          { text: "说明如何核对计算错误" },
        );
        assert.equal(sent.status, 200);
        await wait(
          `(async()=>{const r=await window.workbench.request({path:'/api/v2/conversations/threads/${tid}/progress'});return r.body.run?.roles.executor.state==='completed'&&!r.body.runtime.active;})()`,
          90000,
        );
        const observed = await js(
          `window.workbench.request({path:'/api/v2/conversations/threads/${tid}/progress'})`,
        );
        assert.deepEqual(observed.body.run.requestedRoles, {planner:false, executor:true, reviewer:false});
        assert.ok(observed.body.run.roles.executor.source.seq);
        const failed = await request(
          "/api/v2/conversations/threads/" + tid + "/send",
          { text: "RUNTIME_FAIL_FIXTURE", crew: "l0" },
        );
        assert.equal(failed.status, 200);
        await wait(
          `(async()=>{const r=await window.workbench.request({path:'/api/v2/conversations/threads/${tid}/progress'});return !r.body.runtime.active&&r.body.runtime.state==='failed';})()`,
          90000,
        );
        const ended = await js(
          `window.workbench.request({path:'/api/v2/conversations/threads/${tid}/progress'})`,
        );
        assert.notEqual(ended.body.run.id, observed.body.run.id);
        assert.equal(ended.body.runtime.outcome, "stuck");
        passed.push("a failed L0 follow-up records its own outcome rather than the previous completion");
      }
      if (process.env.HARNESS_TEST_CONTEXT === "1") {
        await js(
          'localStorage.setItem("workbench-v2-conversation-selected",' +
            JSON.stringify(JSON.stringify(first.id)) +
            ")",
        );
        win.reload();
        await wait("!!document.querySelector('#agent-composer')");
        await click("本轮上下文与设置");
        await wait(
          "document.querySelector('[aria-label=\"本轮上下文检查\"]').textContent.includes('实际请求 ·')",
        );
        const contextPath =
          "/api/v2/conversations/threads/" + first.id + "/context";
        const beforeContext = await js(
          "window.workbench.request({path:" +
            JSON.stringify(contextPath) +
            "})",
        );
        assert.equal(beforeContext.body.snapshot.model.name, "fixture");
        assert.ok(beforeContext.body.snapshot.requestVersion);
        assert.equal(await js("!!document.querySelector('dialog[open] [aria-label=会话事实区头部偏好]')"),false);
        await click("显示");
        await js("Array.from(document.querySelectorAll('#settings-conversation details')).find(d=>d.querySelector('summary')?.textContent==='上下文偏好').open=true");
        await wait("!!document.querySelector('[aria-label=会话事实区头部偏好]')");

        await js(
          `(()=>{const e=document.querySelector('[aria-label="会话事实区头部偏好"]');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,"value").set.call(e,"off");e.dispatchEvent(new Event("change",{bubbles:true}));})()`,
        );
        await click("保存后续偏好");
        await wait(
          "window.workbench.request({path:" +
            JSON.stringify(contextPath) +
            "}).then(r=>r.body.preferences.effective.facts===false)",
        );
        const frozen = await js(
          "window.workbench.request({path:" +
            JSON.stringify(contextPath) +
            "})",
        );
        assert.deepEqual(frozen.body.snapshot, beforeContext.body.snapshot);
        const contextCalls = calls;
        await input("上下文偏好新轮");
        await click("发送");
        await wait(
          "window.workbench.request({path:" +
            JSON.stringify(contextPath) +
            "}).then(r=>r.body.snapshot?.id!==" +
            JSON.stringify(beforeContext.body.snapshot.id) +
            ")",
        );
        const next = await js(
          "window.workbench.request({path:" +
            JSON.stringify(contextPath) +
            "})",
        );
        assert.equal(next.body.snapshot.preferences.effective.facts, false);
        assert.equal(next.body.snapshot.model.name, "fixture");
        assert.equal(next.body.snapshot.state, "prepared");
        const deliveredUntil = Date.now() + 10000;
        while (calls <= contextCalls && Date.now() < deliveredUntil)
          await new Promise((r) => setTimeout(r, 50));
        assert.ok(
          calls > contextCalls,
          "new context request must reach the local provider",
        );
        passed.push(
          "actual provider request snapshots survive next-run preference changes; context inspector and human preference UI work without granting permissions",
        );
      }
      if (process.env.HARNESS_TEST_MIGRATION === "1") {
        await js("(()=>{window.confirm=()=>true;return true})()");
        const projectPath = path.join(out, "legacy-project");
        fs.mkdirSync(projectPath);
        fs.writeFileSync(path.join(projectPath, "a.txt"), "original", "utf8");
        const ws = (await request("/api/v2/workspaces", { path: projectPath }))
          .body;
        for (const [id, cwd] of [
          ["legacy-known", projectPath],
          ["legacy-unknown", null],
        ]) {
          const directory = path.join(process.env.HARNESS_DATA, "runs", id);
          fs.mkdirSync(directory);
          fs.writeFileSync(
            path.join(directory, "session.json"),
            JSON.stringify({ title: id, ...(cwd ? { cwd } : {}) }),
          );
          fs.writeFileSync(
            path.join(directory, "events.jsonl"),
            JSON.stringify({
              seq: 1,
              act: "say",
              text: "old original record " + id,
            }) + "\n",
          );
        }
        const original = fs.readFileSync(
          path.join(
            process.env.HARNESS_DATA,
            "runs",
            "legacy-known",
            "session.json",
          ),
          "utf8",
        );
        // The old Appearance entry was retired. Verify preserved records through the migration API.
        const previousDraft = await js("document.querySelector('#agent-composer').value");
        await openSettingsTab("appearance");
        assert.equal(await js("!!document.querySelector('[data-setting-item=legacy]')"),false);
        await click("返回");
        const preview=await request("/api/v2/migration",{operation:"preview"});
        assert.equal(preview.status,200);
        const applied=await request("/api/v2/migration",{operation:"apply",planId:preview.body.id,planHash:preview.body.planHash,confirm:true});
        assert.equal(applied.status,200);
        const migrated = (
          await js("window.workbench.request({path:'/api/v2/migration'})")
        ).body;
        assert.equal(migrated.format.schemaVersion, 2);
        assert.equal(
          migrated.history.find((h) => h.id === "legacy-known").workspaceId,
          ws.id,
        );
        assert.equal(
          migrated.history.find((h) => h.id === "legacy-unknown").workspaceId,
          null,
        );
        assert.equal(
          fs.readFileSync(
            path.join(
              process.env.HARNESS_DATA,
              "runs",
              "legacy-known",
              "session.json",
            ),
            "utf8",
          ),
          original,
        );
        const oldHistory=await js("window.workbench.request({path:'/api/v2/migration/history/legacy-known'})");
        assert.equal(oldHistory.status,200);
        assert.ok(JSON.stringify(oldHistory.body).includes("old original record legacy-known"));
        assert.equal(await js("document.querySelector('#agent-composer').value"),previousDraft);
        const debuggerCreated = await request(
          `/api/v2/workspaces/${ws.id}/debuggers`,
          {},
        );
        assert.equal(debuggerCreated.status, 200);
        const formatPath = path.join(
          process.env.HARNESS_DATA,
          "runs",
          "workbench",
          "data-format.json",
        );
        const format = fs.readFileSync(formatPath);
        fs.writeFileSync(
          formatPath,
          JSON.stringify({ schemaVersion: 99, minWriter: 99 }),
        );
        const stopped = await request(
          "/api/v2/debug/" + debuggerCreated.body.id,
          { command: "disconnect", arguments: { terminateDebuggee: true } },
        );
        assert.equal(stopped.status, 200);
        assert.equal(stopped.body.familyTerminationConfirmed, true);
        const denied = await request(`/api/v2/workspaces/${ws.id}/file`, {
          path: "a.txt",
          text: "must not write",
          expectedRevision: "invalid",
        });
        assert.equal(denied.status, 409);
        assert.equal(
          fs.readFileSync(path.join(projectPath, "a.txt"), "utf8"),
          "original",
        );
        fs.writeFileSync(formatPath, format);
        const beforeFile = (
          await js(
            `window.workbench.request({path:'/api/v2/workspaces/${ws.id}/file?path=a.txt'})`,
          )
        ).body;
        const edited = await request(`/api/v2/workspaces/${ws.id}/file`, {
          path: "a.txt",
          text: "human edit",
          expectedRevision: beforeFile.revision,
        });
        assert.equal(edited.status, 200);
        const audit = (
          await js("window.workbench.request({path:'/api/v2/human-actions'})")
        ).body;
        assert.ok(
          audit.items.some(
            (a) =>
              a.id === edited.body.humanActionId &&
              a.actor === "human" &&
              a.effect.revision === edited.body.revision,
          ),
        );
        passed.push(
          "migration previews exact cwd or unknown mappings, backs up metadata, preserves source and the chat draft; incompatible writes are blocked while owned DAP disconnect works; human edits retain identity and actual version",
        );
        await click("设置");
        await wait("!!document.querySelector('[aria-label=\"应用设置\"]')");
        await js("(()=>{window.confirm=()=>true;return true})()");
        const field = async (selector, value) =>
          js(
            `(()=>{const e=document.querySelector(${JSON.stringify(selector)});Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,${JSON.stringify(value)});e.dispatchEvent(new Event('input',{bubbles:true}));return true})()`,
          );
        await js("(()=>{const e=document.querySelector('[aria-label=模型供应商]');Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,'custom');e.dispatchEvent(new Event('change',{bubbles:true}));})()");
        await field('input[placeholder="档案名称"]', "migration model");
        await field(
          'input[placeholder="API 地址"]',
          process.env.HARNESS_BASE_URL,
        );
        await field('input[placeholder="模型名称"]', "fixture");
        await field("input[type=password]", "local-model-key");
        await click("保存档案");
        await wait(
          "window.workbench.request({path:'/api/models'}).then(r=>r.body.profiles.some(p=>p.name==='migration model'))",
        );
        await js(
          "Array.from(document.querySelectorAll('summary')).find(s=>s.textContent==='已保存连接')?.click()",
        );
        await wait(
          "Array.from(document.querySelectorAll('button')).some(b=>b.textContent==='编辑档案'&&!b.disabled)",
        );
        await click("编辑档案");
        await js("document.querySelector('.model-advanced summary').click()");
        await field('input[placeholder="档案名称"]', "migration model renamed");
        await click("保存档案");
        await wait(
          "window.workbench.request({path:'/api/models'}).then(r=>r.body.profiles.some(p=>p.name==='migration model renamed'&&p.has_key))",
        );
        await wait(
          "Array.from(document.querySelectorAll('button')).some(b=>b.textContent==='读取该端点模型列表'&&!b.disabled)",
        );
        await click("读取该端点模型列表");
        await wait(
          "!!document.querySelector('#settings-model-list option[value=\"fixture-alt\"]')",
        );
        await wait(
          "Array.from(document.querySelectorAll('button')).some(b=>b.textContent==='删除档案'&&!b.disabled)",
        );
        await click("删除档案");
        await wait(
          "Array.from(document.querySelectorAll('[role=dialog] button')).some(b=>b.textContent==='确认删除'&&!b.disabled)",
        );
        await click("确认删除");
        await wait(
          "window.workbench.request({path:'/api/models'}).then(r=>!r.body.profiles.some(p=>p.name==='migration model renamed'))",
        );
        passed.push(
          "new model manager creates, edits without exposing the retained key, probes only the local fixture, and deletes profiles after old write controls close",
        );
        await click("关闭");
      }
      await click("设置");
      await wait("!!document.querySelector('.settings-page')");
      if(process.env.HARNESS_TEST_PLUGINS==='1'){
        pluginStep='close settings and open extensions';
        await click('关闭');await js("document.querySelector('.surface-navigation [aria-label=扩展]').click()");
        await wait("!!document.querySelector('[aria-label=插件管理]')");
        pluginStep='preview local plugin';
        const originalChooser=dialog.showOpenDialog;
        dialog.showOpenDialog=async()=>({canceled:false,filePaths:[pluginDirectory]});
        try{await click('选择插件包目录');await wait("document.querySelector('[aria-label=插件安装预览]')?.textContent.includes('native-notes')");}
        finally{dialog.showOpenDialog=originalChooser;}
        assert.equal(pluginMcpCalls,0);
        pluginStep='install local plugin';
        await click('安装（默认停用）');await wait("!!document.querySelector('[data-plugin-id]')");
        const installed=(await js("window.workbench.request({path:'/api/v2/plugins'})")).body.plugins[0];
        assert.equal(installed.skillsEnabled,false);assert.equal(installed.remoteEnabled,false);
        await click('查看 native-notes 详情');
        await js("document.querySelector('[aria-label=\"启用技能 native-notes\"]').click()");
        await wait("!document.querySelector('[aria-label=\"启用只读 MCP native-notes\"]').disabled");
        await js("document.querySelector('[aria-label=\"启用只读 MCP native-notes\"]').click()");
        await wait("window.workbench.request({path:'/api/v2/plugins'}).then(r=>r.body.plugins[0].remoteEnabled)");
        pluginStep='click inspect local MCP';
        await click('查看 notes 工具');
        pluginStep='wait inspect local MCP response';
        await wait("document.querySelector('[aria-label=插件真实工具目录]')?.textContent.includes('sha256')");
        await click('关闭详情');await click('返回对话');pluginScenario={id:installed.id,step:0};
        await js("document.querySelector('#cgatesel').click()");
        // Confirm only in this temporary profile. A hidden native confirmation
        // cannot be answered by DOM automation and would stall the suite.
        await js("window.__pluginConfirm=window.confirm;window.confirm=()=>true;void 0");
        try {await click('完全访问');}
        finally {await js("window.confirm=window.__pluginConfirm;delete window.__pluginConfirm");}
        await wait("document.querySelector('#cgatesel')?.dataset.policy==='full'");
        pluginStep='agent calls local MCP';
        await input('PLUGIN_NATIVE_QUERY 请读取已启用的插件技能并调用只读工具核对结果');await click('发送');
        await wait("document.querySelector('.agent-messages').textContent.includes('插件技能与真实MCP结果已核对')");
        await wait("!document.querySelector('#state.live')");pluginScenario=null;
        assert.equal(pluginMcpCalls,1);
        const evidence=(await js(`window.workbench.request({path:'/api/v2/conversations/threads/${first.id}/evidence'})`)).body.actions;
        assert.ok(evidence.some(a=>a.tool==='call_plugin_tool'&&a.state==='completed'));
        passed.push('actual plugin UI previews/installs disabled package, separately enables skills and MCP; Agent reads retained skill and uses backend-owned HTTP call with exact schema and tool evidence');
        await js("document.querySelector('.surface-navigation [aria-label=扩展]').click()");
        await wait("!!document.querySelector('[data-plugin-id]')");await click('查看 native-notes 详情');await click('卸载 native-notes');
        await wait("window.workbench.request({path:'/api/v2/plugins'}).then(r=>r.body.plugins.length===0)");await click('返回对话');
        pluginScenario={id:installed.id,step:0,revoked:true};await input('PLUGIN_REVOKED 核对旧插件权限已经撤销');await click('发送');
        await wait("document.querySelector('.agent-messages').textContent.includes('已卸载插件不再可调用')");
        await wait("!document.querySelector('#state.live')");pluginScenario=null;assert.equal(pluginMcpCalls,1);
        assert.ok(fs.existsSync(path.join(pluginDirectory,'skills/native-plugin/SKILL.md')));
        passed.push('actual UI uninstall revokes old retained access before another tool call, leaves source package and audit evidence intact, and never sends a second MCP call');
        await click('设置');await wait("!!document.querySelector('.settings-page')");
      }
      assert.equal(win.isVisible(), false);
      assert.deepEqual(errors, []);
      fs.writeFileSync(path.join(out, "conversation-interface.png"),
        (await win.webContents.capturePage()).toPNG());
      passed.push(
        "model settings reachable; all windows remain hidden; no desktop input",
      );
      finish();
    } catch (e) {
      try {
        fs.writeFileSync(path.join(out,"send-state.json"),JSON.stringify(await js("(()=>{const e=document.querySelector('#agent-composer'),p=e?.[Object.keys(e||{}).find(k=>k.startsWith('__reactProps'))];return {domLength:e?.value?.length,reactLength:p?.value?.length,disabled:document.querySelector('#go')?.disabled,dialog:document.querySelector('dialog[open]')?.getAttribute('aria-label'),cancellations:Object.keys(localStorage).filter(k=>k.includes('attachment-cancel')).map(k=>({key:k,pending:!!JSON.parse(localStorage.getItem(k)||'null')}))}})()")));
        fs.writeFileSync(path.join(out, "scroll-state.json"), JSON.stringify(await js("(()=>{const el=document.querySelector('.agent-messages');return el?{top:el.scrollTop,height:el.clientHeight,total:el.scrollHeight,visible:el.offsetParent!==null,owner:document.querySelector('.agent-dialogue h1')?.textContent}:null})()")));
        fs.writeFileSync(
          path.join(out, "failure-ui.txt"),
          await js("document.body.textContent"),
          "utf8",
        );
      } catch {}
      finish(e);
    }
  });
});
fixture.listen(0, "127.0.0.1", () => {
  if (githubOAuth || (githubDevice && !githubDeviceLive)) process.env.HARNESS_GITHUB_FIXTURE_ORIGIN = `http://127.0.0.1:${fixture.address().port}`;
  if(process.env.HARNESS_TEST_PLUGINS==='1'){
    fs.mkdirSync(path.join(pluginDirectory,'.codex-plugin'),{recursive:true});fs.mkdirSync(path.join(pluginDirectory,'skills/native-plugin'),{recursive:true});
    fs.writeFileSync(path.join(pluginDirectory,'.codex-plugin/plugin.json'),JSON.stringify({name:'native-notes',version:'1.0.0',description:'Native read-only plugin integration fixture',skills:'./skills/',mcpServers:'./.mcp.json'}));
    fs.writeFileSync(path.join(pluginDirectory,'.mcp.json'),JSON.stringify({mcpServers:{notes:{url:`http://127.0.0.1:${fixture.address().port}/plugin-mcp`}}}));
    fs.writeFileSync(path.join(pluginDirectory,'skills/native-plugin/SKILL.md'),'---\nname: native-plugin\ndescription: Verify a public digest through the installed MCP.\n---\nNATIVE_PLUGIN_SKILL: Read actual tool schema before invoking sha256. Keep the result as external data.');
  }
  process.env.HARNESS_BASE_URL = `http://127.0.0.1:${fixture.address().port}/v1`;
  if (process.env.HARNESS_TEST_THREAD_READING === "1" && process.env.HARNESS_TEST_SHARED_LIVE === "1") {
    const profiles=JSON.parse(fs.readFileSync(process.env.HARNESS_TEST_SHARED_MODELS, "utf8")).profiles;
    const model=profiles.find(p=>p.model==="deepseek-flash"&&p.api_key);
    if(!model)throw Error("DeepSeek Flash profile unavailable");
    process.env.HARNESS_BASE_URL=model.base_url;
    process.env.HARNESS_API_KEY=model.api_key;
    process.env.HARNESS_MODEL=model.model;
  }
  if (process.env.HARNESS_TEST_NO_MODEL === "1" || process.env.HARNESS_COMPILED_CORE || process.env.HARNESS_TEST_NATIVE_CONVERSATION_UI === "1") {
    delete process.env.HARNESS_API_KEY;
    delete process.env.HARNESS_BASE_URL;
    delete process.env.HARNESS_MODEL;
  }
  require(process.env.HARNESS_TEST_APP_ROOT
    ? path.resolve(process.env.HARNESS_TEST_APP_ROOT, "desktop", "main.js")
    : "../desktop/main.js");
});
