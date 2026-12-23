// Simulate a reader repeatedly scrolling an actual conversation to a known record.
module.exports = async function scrollHistoryUntil(js, condition, direction = "older") {
  const older = direction === "older";
  for (let attempt=0; attempt<90; attempt++) {
    if (await js(condition)) return;
    await js(`(()=>{const feed=document.querySelector(".agent-messages");
      feed.dispatchEvent(new WheelEvent("wheel",{deltaY:${older?-80:80},bubbles:true}));
      feed.scrollTop=${older?"0":"feed.scrollHeight"};})()`);
    await new Promise(resolve=>setTimeout(resolve,120));
  }
  throw Error("Could not reach retained conversation record: "+condition);
};
