const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

module.exports = async ({ js, wait, click, request, passed, first }) => {
  const response = await request("/api/v2/conversations/threads", {title:"等待确认的侧线"});
  assert.equal(response.status, 200, JSON.stringify(response.body));
  const id = response.body.id;
  const directory = path.join(process.env.HARNESS_DATA, "runs", id);
  const run = "e".repeat(32);
  const question = "版本已经变化。要保留已更新的规则吗？";
  const rows = [
    {act:"user",text:"先读取运费规则",role:"user"},
    {act:"agent_thought_chunk",text:"核对版本与业务规则",role:"executor",turn:1},
    {act:"ask_human",question},
    {act:"role_phase",role:"executor",state:"waiting_human"},
    {act:"error",error:"执行者返回了空回复"},
    {act:"ask_human",role:"planner",question:"规划者需要确认验收范围",action_id:"1".repeat(32)},
    {act:"needs_human",role:"planner",why:"规划者需要确认验收范围",action_id:"1".repeat(32)},
    {act:"action",role:"planner",tool:"planner_fixture",summary:"规划者工具等待批准",state:"waiting_approval",action_id:"2".repeat(32)},
    {act:"role_phase",role:"planner",state:"failed",reason:"规划模型服务超时"},
    {act:"not_run",role:"executor",tool:"legacy_approval_fixture",state:"waiting_approval",action_id:"3".repeat(32)},
    {act:"needs_human",why:"执行者等待批准当前操作"},
    {act:"ask_human",role:"reviewer",question:"测试者需要确认检查环境"},
    {act:"action",role:"reviewer",tool:"review_fixture",summary:"测试者工具等待批准",state:"waiting_approval",action_id:"4".repeat(32)},
    {act:"context_blocked",role:"reviewer",reason:"测试者上下文容量不足"},
    {act:"role_phase",role:"reviewer",state:"failed",reason:"测试者上下文容量不足"},
    {act:"role_phase",role:"reviewer",state:"failed",reason:"测试模型服务超时"},
    {act:"end",status:"needs_human"},
    {act:"user",role:"user",run_id:null,text:"旧会话发起复核"},
    {act:"ask_human",role:"reviewer",run_id:null,question:"旧会话的测试者需要确认"},
  ];
  fs.writeFileSync(path.join(directory, "events.jsonl"), rows.map((row, index)=>
    JSON.stringify({seq:index+1,run_id:run,...row})).join("\n")+"\n");
  const select = async ident => {
    const button = "document.querySelector("+JSON.stringify('[data-conversation-id="'+ident+'"] > button')+")";
    await wait("!!"+button);
    await js(button+".click()");
    await wait(button+"?.getAttribute('aria-current')==='page'");
  };
  const message = text => "[...document.querySelectorAll('.conversation-timeline article')].find(article=>article.textContent.includes("+JSON.stringify(text)+"))";
  try {
    await select(id);
    await wait("!!("+message(question)+")");
    const measure = item => {
      const rail = item.closest(".role-rail");
      const center = node => {
        const rect = node.getBoundingClientRect();
        return (rect.left + rect.right) / 2;
      };
      return {
        role:rail?.dataset.railRole ?? null,
        joinedPrevious:!!rail?.querySelector("article.activity"),
        line:rail ? getComputedStyle(rail,"::before").content : null,
        gap:Math.abs(center(item)-center(document.querySelector(".legacy-composer"))),
      };
    };
    const examples = [
      [question, "executor"], ["执行者返回了空回复", "executor"],
      ["规划者需要确认验收范围", "planner"], ["规划者工具等待批准", "planner"],
      ["规划模型服务超时", "planner"], ["legacy_approval_fixture", "executor"],
      ["执行者等待批准当前操作", "executor"], ["测试者需要确认检查环境", "reviewer"],
      ["测试者工具等待批准", "reviewer"], ["测试者上下文容量不足", "reviewer"],
      ["测试模型服务超时", "reviewer"], ["旧会话的测试者需要确认", "reviewer"],
    ];
    const verify = async () => {
      for (const [text,role] of examples) {
        const node = message(text);
        assert.equal(await js("!!("+node+")"),true,text);
        const actual = await js("("+measure.toString()+")("+node+")");
        assert.equal(actual.role,role,text+JSON.stringify(actual));
        assert.equal(actual.line,"none",JSON.stringify(actual));
        assert.ok(actual.gap<=1,JSON.stringify(actual));
      }
      assert.equal(await js("("+measure.toString()+")("+message(question)+").joinedPrevious"),true);
      assert.equal(await js("!!("+message("先读取运费规则")+").closest('.role-rail')"),false);
      for (const text of ["规划者需要确认验收范围","测试者上下文容量不足"]) {
        assert.equal(await js("[...document.querySelectorAll('.conversation-timeline article')].filter(e=>e.textContent.includes("+JSON.stringify(text)+")).length"),1);
      }
      assert.match(await js("("+message("legacy_approval_fixture")+").querySelector('summary').textContent"),/等待批准/);
    };
    await verify();
    await click("收起会话侧栏");
    await verify();
    await click("展开会话侧栏");
    await verify();
    passed.push("questions, approval waits and errors for all three roles share the role rail and composer center, without duplicate wait or error messages");
  } finally {
    await select(first.id);
  }
};
