const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {execFileSync} = require("node:child_process");
const {createHash} = require("node:crypto");

module.exports = async ({js, wait, request, out, passed, setFixture}) => {
  const get = route => js(`window.workbench.request({path:${JSON.stringify(route)}})`);
  const post = async (route, body) => {
    const response = await request(route, body);
    assert.equal(response.status, 200, JSON.stringify(response.body));
    return response.body;
  };
  const root = path.join(out, "edit-recovery-workspace");
  fs.mkdirSync(root);
  const file = path.join(root, "calc.py");
  const original = "# 保留的用户内容\r\n" + "# stable context\r\n".repeat(135) + "def answer():\r\n    return 1\r\n";
  fs.writeFileSync(file, original);
  for (const args of [["init","-b","agent/edit-fixture"], ["add","."],
    ["-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-m","initial"]])
    execFileSync(process.env.HARNESS_GIT, args, {cwd:root,windowsHide:true});
  const permission = await get("/api/v2/permissions");
  await post("/api/v2/permissions",{mode:"full",expectedRevision:permission.body.revision,confirm:true});
  const project = await post("/api/v2/projects",{name:"局部编辑与恢复"});
  const resources = `/api/v2/projects/${project.id}/resources`;
  const resource = await post(resources,{path:root,kind:"code"});
  await post(`${resources}/${resource.id}/permission`,{permission:"read",write:true,execute:true,confirm:true});
  const base = "/api/v2/conversations/threads";
  const sha = text => createHash("sha256").update(text).digest("hex");
  const local = {resource_id:resource.id,relative_path:"calc.py"};
  const argv = [process.env.HARNESS_PYTHON,"-c","from pathlib import Path; assert 'return 2' in Path('calc.py').read_text(encoding='utf-8'); print('SCOPED_CHECK_OK')"];
  const turn = {executor:0,protect:0};
  let checkRevision, properRevision, processId;
  const answer = (res,text) => {
    res.writeHead(200,{"Content-Type":"text/event-stream"});
    res.end("data: "+JSON.stringify({choices:[{delta:{content:text},finish_reason:"stop"}]})+"\n\ndata: [DONE]\n\n");
  };
  const failures = [];
  setFixture((body,res,tool) => {
    const all = JSON.stringify(body.messages);
    if (!/EDIT_RECOVERY_(MAIN|PROTECT)/.test(all)) return false;
    const protect = all.includes("EDIT_RECOVERY_PROTECT");
    const role = protect ? "protect" : "executor";
    const send = (name,args) => tool(res,name,args,`fixture-${role}-${turn[role]}`);
    const last = body.messages.at(-1);
    const result = last?.role === "tool" ? JSON.parse(last.content) : {};
    const edit = (prior,oldText,newText) => send("edit_project_file",{...local,expected_revision:prior,old_text:oldText,new_text:newText});
    try {
      if (!protect) {
        switch (turn.executor++) {
          case 0: send("write_project_file",{...local,expected_revision:sha(original),text:"placeholder"}); break;
          case 1:
            assert.equal(result.code,"unsafe_replacement");
            assert.equal(fs.readFileSync(file,"utf8"),original);
            edit(sha(original),"    return 1","    return 9"); break;
          case 2:
            assert.equal(result.ok,true);
            send("undo_own_project_write",{resource_id:resource.id,source_operation_id:result.operationId}); break;
          case 3:
            assert.equal(result.authorizationMode,"own_write");
            assert.equal(fs.readFileSync(file,"utf8"),original);
            edit(result.revision,"    return 1","    return 2"); break;
          case 4:
            assert.equal(result.ok,true);
            properRevision=result.revision;
            checkRevision=result.projectRevision;
            send("run_project_check",{resource_id:resource.id,expected_revision:checkRevision,
              argv:[process.env.HARNESS_GIT,"-C",root,"stash","push"]}); break;
          case 5:
            assert.equal(result.code,"check_changes_git_state");
            assert.equal(fs.readFileSync(file,"utf8"),original.replace("return 1","return 2"));
            send("run_project_check",{resource_id:resource.id,expected_revision:checkRevision,argv}); break;
          case 6:
            assert.equal(result.verification.status,"passed");
            processId=result.process.id;
            send("run_project_check",{resource_id:resource.id,expected_revision:checkRevision,
              scope_reason:"Verify a distinct secondary output command for this fixture",
              argv:[process.env.HARNESS_PYTHON,"-c","print('OTHER_REAL_CHECK')"]}); break;
          case 7:
            assert.equal(result.ok,true,JSON.stringify(result));
            assert.equal(result.verification.status,"passed");
            send("run_project_check",{resource_id:resource.id,expected_revision:checkRevision,argv}); break;
          case 8:
            assert.equal(result.code,"verification_closed");
            send("read_check_output",{resource_id:resource.id,process_id:processId,after:0}); break;
          default:
            assert.match(result.text,/SCOPED_CHECK_OK/);
            send("run_project_check",{resource_id:resource.id,expected_revision:checkRevision,argv}); break;
        }
      } else {
        switch (turn.protect++) {
          case 0: edit(properRevision,"    return 2","    return 8"); break;
          case 1:
            assert.equal(result.ok,true);
            fs.appendFileSync(file,"# 外部保存\r\n");
            send("undo_own_project_write",{resource_id:resource.id,source_operation_id:result.operationId}); break;
          case 2:
            assert.equal(result.code,"external_edit");
            edit(properRevision,"    return 2","    return 3"); break;
          default:
            assert.equal(result.code,"revision_conflict");
            answer(res,"检测到外部保存，保留现有文件。");
        }
      }
    } catch (error) {
      failures.push(error);
      answer(res,"测试回执不匹配。");
    }
    return true;
  });
  try {
    for (const marker of ["MAIN","PROTECT"]) {
      const thread = await post(base,{title:`编辑回归 ${marker}`,projectId:project.id});
      const route = base+"/"+thread.id;
      await post(route+"/scope",{projectId:project.id,resourceIds:[resource.id]});
      const select = `[data-conversation-id="${thread.id}"] > button`;
      await wait(`!!document.querySelector(${JSON.stringify(select)})`);
      await js(`document.querySelector(${JSON.stringify(select)}).click()`);
      await post(route+"/send",{text:`EDIT_RECOVERY_${marker} 安全编辑并核对结果。`});
      const progress = `window.workbench.request({path:${JSON.stringify(route+"/progress")}})`;
      const expectedState=marker==="PROTECT" ? "interrupted" : "completed";
      await wait(`${progress}.then(r=>r.body.runtime.state===${JSON.stringify(expectedState)} && !r.body.runtime.active)`,120000);
      if (failures.length) throw failures[0];
      if (marker==="MAIN") {
        assert.equal(fs.readFileSync(file,"utf8"),original.replace("return 1","return 2"));
        const {body} = await get(route+"/code-operations");
        assert.equal(body.operations.filter(op=>op.operation==="check").length,2);
        assert.equal(turn.executor,10);
        await wait("document.querySelector('#feed').textContent.includes('重复检查未扩大验证范围')");
        passed.push("whole-file truncation blocked; scoped CRLF edit and same-run undo preserve all untouched bytes");
        passed.push("interleaved distinct check and receipt read do not restart the same check");
        passed.push("mutating Git stash is refused before launch and keeps the edited bytes");
      } else {
        assert.equal(fs.readFileSync(file,"utf8"),original.replace("return 1","return 8")+"# 外部保存\r\n");
        const {body} = await get(route+"/code-operations");
        assert.equal(body.operations.find(op=>op.operation==="restore").state,"failed");
        passed.push("an external save blocks automatic undo and stale edit without losing the user's bytes");
      }
    }
  } finally {
    setFixture(null);
  }
};
