// Use the same tool-card action a reader uses, including actions folded into a run.
module.exports = async function openTimelineEvidence(js, wait) {
  const target = "Array.from(document.querySelectorAll('.conversation-timeline button[aria-label=\"审查这次调用\"],.conversation-timeline button[aria-label=\"查看本轮证据\"]')).at(-1)";
  await wait(`!!(${target})`);
  await js(`(()=>{for(let group=(${target}).closest('details');group;group=group.parentElement.closest('details'))group.open=true;})()`);
  await wait(`!!(${target})?.getClientRects().length`);
  await js(`(${target}).click()`);
};
