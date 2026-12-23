const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

module.exports = async ({win, js, wait, input, click, request, out, passed, holdScope, setFixture}) => {
  const base = "/api/v2/conversations/threads";
  const first = "检查词法分析器的边界";
  const second = "检查换行和文件末尾";
  const late = "检查需要很久才收到回执的输入";
  const failure = "检查空的输入文本";
  const response = "编译器检查已完成。";
  win.webContents.setBackgroundThrottling(false);
  setFixture((body,res) => {
    if (!body.messages.some(m=>typeof m.content==="string"&&[first,second,late].some(text=>m.content.includes(text)))) return false;
    res.writeHead(200,{"Content-Type":"text/event-stream"});
    res.end("data: "+JSON.stringify({choices:[{delta:{content:response},finish_reason:"stop"}]})+"\n\ndata: [DONE]\n\n");
    return true;
  });
  function suspend(route, method) {
    let enter;
    const entered = new Promise(resolve=>{enter=resolve;});
    const release = holdScope(route,enter,method);
    return {entered,release};
  }
  const pending = "document.querySelector('[data-pending-message]')";
  const echoCount = text => `Array.from(document.querySelectorAll("#feed .msg.user .body"),
    row=>row.textContent.trim()).filter(value=>value===${JSON.stringify(text)}).length`;
  async function verifySendBeforeRelease(text, gate) {
    try {
      await input(text);
      await wait("!document.querySelector('#go')?.disabled");
      await js(`(()=>{
        window.sendProbe={at:performance.now(),visibleAt:null,animated:false};
        const observe=new MutationObserver(()=>{
          const bubble=${pending};
          if(bubble&&bubble.checkVisibility()){
            window.sendProbe.visibleAt=performance.now();
            window.sendProbe.animated=bubble.getAnimations({subtree:true}).length>0;
            observe.disconnect();
          }
        });
        observe.observe(document.querySelector('#feed'),{childList:true,subtree:true});
        document.querySelector('#go').click();
      })()`);
      await gate.entered;
      const recorded=await js("window.sendProbe");
      assert.ok(recorded.visibleAt!==null && recorded.animated,
        "the confirmed send must animate before the backend releases its first response");
      assert.equal(await js(echoCount(text)),1,
        JSON.stringify(await js("Array.from(document.querySelectorAll('#feed .msg.user .body'),row=>row.textContent.trim())")));
      return Math.round(recorded.visibleAt-recorded.at);
    } finally {gate.release();}
  }
  const firstLatency=await verifySendBeforeRelease(first,suspend(base,"POST"));
  await wait("document.querySelector('#feed')?.innerText.includes("+JSON.stringify(response)+")");
  await wait("!"+pending+" && "+echoCount(first)+"===1");
  await wait("document.querySelector('#agent-composer')?.value==='' && !document.querySelector('#stop')");
  const thread = await js("document.querySelector('[data-conversation-id] > [aria-current=page]').parentElement.dataset.conversationId");
  const route = base + "/" + thread;
  passed.push("first message starts animating when submitted while creation is still waiting; published once");

  const followupLatency=await verifySendBeforeRelease(second,suspend(route+"/execution","GET"));
  await wait("!"+pending+" && "+echoCount(second)+"===1");
  await wait("document.querySelector('#agent-composer')?.value==='' && !document.querySelector('#stop')");
  passed.push("existing chat animates before execution and history replies, with one bubble after delivery");

  const receipt = suspend(route+"/send","POST");
  try {
    await input(late);
    await wait("!document.querySelector('#go')?.disabled");
    await click("发送");
    await receipt.entered;
    await wait("!"+pending+" && "+echoCount(late)+"===1",15000);
  } finally {receipt.release();}
  await wait("document.querySelector('#agent-composer')?.value==='' && !document.querySelector('#stop')");
  assert.equal(await js(echoCount(late)),1);
  passed.push("history can publish the user message before the IPC receipt without creating a second copy");

  const revision=await js("window.workbench.request({path:"+JSON.stringify(route+"/execution")+"}).then(r=>r.body.next.revision)");
  const feedHeight=await js("document.querySelector('#feed').clientHeight");
  const held = suspend(route + "/execution","GET");
  try {
    await input(failure);
    await wait("!document.querySelector('#go')?.disabled");
    await click("发送");
    await held.entered;
    await wait(pending+"?.checkVisibility()");
    const change=await request(route + "/execution",{crew:"l0",expectedRevision:revision,maxTurns:7});
    assert.equal(change.status,200,JSON.stringify(change.body));
  } finally {held.release();}
  await wait("!"+pending+" && document.querySelector('#composer-feedback[role=alert]')?.textContent.trim().length");
  assert.equal(await js("document.querySelector('#agent-composer').value"),failure);
  assert.equal(await js(echoCount(failure)),0);
  assert.equal(await js("!!document.querySelector('#sbar')"),false);
  assert.equal(await js("document.querySelector('#feed').clientHeight"),feedHeight);
  passed.push("a real stale execution receipt retracts the pending bubble, preserves the draft and shows the error in the composer");
  fs.writeFileSync(path.join(out,"send-animation.json"),JSON.stringify({firstLatency,followupLatency},null,2));
};
