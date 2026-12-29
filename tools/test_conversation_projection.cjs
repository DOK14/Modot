const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const { buildSync, transformSync } = require('../desktop/renderer-v2/node_modules/esbuild');
const source = fs.readFileSync(path.join(__dirname, '../desktop/renderer-v2/src/conversationProjection.ts'), 'utf8');
const moduleBox = { exports: {} };
vm.runInNewContext(transformSync(source, { loader:'ts', format:'cjs' }).code,
  { module:moduleBox, exports:moduleBox.exports });
const { projectConversation: project } = moduleBox.exports;
const { pendingQuestion } = moduleBox.exports;
const { recordedNativeRuns } = moduleBox.exports;
const videoLink = '[打开视频成果](retained-output:a/b)';
const videoDuringStream = project([
  {seq:1, run_id:'video', act:'agent_message_chunk', turn:3, text:'我继续核对'},
  {seq:2, run_id:'video', act:'video_generation_result', text:videoLink},
  {seq:3, run_id:'video', act:'agent_message_chunk', turn:3, text:'项目配置'},
  {seq:4, run_id:'video', act:'say', turn:3, text:'我继续核对项目配置'},
]);
const streamedReply = videoDuringStream.filter(item => item.event.act !== 'video_generation_result');
assert.equal(streamedReply.map(item => item.text).join(''), '我继续核对项目配置');
assert.equal(streamedReply.at(-1).roleSummary, true);
const publishedVideos = videoDuringStream.filter(item => item.event.act === 'video_generation_result');
assert.equal(publishedVideos.length, 1);
assert.equal(publishedVideos[0].text, videoLink);
assert.equal(publishedVideos[0].kind, 'message');
assert.equal(publishedVideos[0].roleSummary, undefined);
const mixed = [
  {seq:1,run_id:'mixed',act:'user',text:'检查插件'},
  {seq:2,run_id:'mixed',act:'agent_message_chunk',role:'planner',turn:1,text:'先看目录'},
  {seq:3,run_id:'mixed',act:'agent_thought_chunk',role:'planner',turn:1,text:'核对插件名称'},
  {seq:4,run_id:'mixed',act:'agent_message_chunk',role:'planner',turn:1,text:'再核对安装清单'},
  {seq:5,run_id:'mixed',act:'say',role:'planner',turn:1,toolPrelude:true,text:'先看目录再核对安装清单'},
  {seq:6,run_id:'mixed',act:'action',role:'planner',action_id:'catalog',summary:'查看内置目录'},
  {seq:7,run_id:'mixed',act:'agent_thought_chunk',role:'planner',turn:2,text:'梳理安装边界'},
  {seq:8,run_id:'mixed',act:'agent_message_chunk',role:'planner',turn:2,text:'按已验证目录继续'},
  {seq:9,run_id:'mixed',act:'say',role:'planner',turn:2,roleSummary:true,text:'按已验证目录继续'},
  {seq:10,run_id:'mixed',act:'agent_thought_chunk',role:'executor',turn:1,text:'核对批准要求'},
  {seq:11,run_id:'mixed',act:'agent_message_chunk',role:'executor',turn:1,text:'检查安装条件'},
  {seq:12,run_id:'mixed',act:'action',role:'executor',action_id:'install',summary:'检查安装权限'},
];
assert.deepEqual(Array.from(project(mixed),x=>x.explanation||x.text),[
  '检查插件','先看目录再核对安装清单','核对插件名称','查看内置目录',
  '梳理安装边界','按已验证目录继续','核对批准要求','检查安装条件','检查安装权限',
]);
const mixedDuringStream = project(mixed.slice(0,4));
assert.equal(mixedDuringStream[1].streaming,true);
assert.equal(mixedDuringStream[2].pendingExplanation,false);
assert.deepEqual(JSON.parse(JSON.stringify(mixedDuringStream[1].thoughtBoundaries)),
  [{offset:mixed[1].text.length,thoughtId:mixedDuringStream[2].id}]);
const leading = project(mixed.slice(0,8));
assert.equal(leading.find(item=>item.explanation==='梳理安装边界').pendingExplanation,false);
const visibleProgressRows = [
  {seq:1,run_id:'show-progress',act:'agent_thought_chunk',turn:1,text:'先确定要检查的入口'},
  {seq:2,run_id:'show-progress',act:'agent_message_chunk',turn:1,text:'核对仓库导入条件。'},
  {seq:3,run_id:'show-progress',act:'say',turn:1,toolPrelude:true,text:'核对仓库导入条件。'},
  {seq:4,run_id:'show-progress',act:'action',turn:1,tool:'search_project_code',action_id:'find',summary:'搜索项目代码',state:'running'},
  {seq:5,run_id:'show-progress',act:'action',turn:1,tool:'search_project_code',action_id:'find',summary:'搜索项目代码',state:'completed'},
];
for (const events of [visibleProgressRows.slice(0,4), visibleProgressRows]) {
  const steps = project(events);
  assert.equal(steps.filter(item => (item.purpose ?? item.text).includes('核对仓库导入条件')).length,1);
  assert.equal(steps.find(item => item.kind === 'message').text,'核对仓库导入条件。');
  assert.equal(steps.find(item => item.thoughtOnly).explanation,'先确定要检查的入口');
  assert.equal(steps.find(item => item.event.action_id === 'find').text,'搜索项目代码');
}
const promptRows=[{seq:1,run_id:'q',act:'user',text:'需要建议'},
  {seq:2,run_id:'q',act:'ask_human',question:'选择下一步',options:['方案一','方案二']},
  {seq:3,run_id:'q',act:'end',status:'needs_human'}];
assert.deepEqual(JSON.parse(JSON.stringify(pendingQuestion(promptRows,'q'))),{question:'选择下一步',options:['方案一','方案二']});
assert.equal(pendingQuestion([...promptRows,{seq:4,run_id:'next',act:'user',text:'已选'}],'next'),null);
assert.equal(pendingQuestion([...promptRows,{seq:4,run_id:'q',act:'end',status:'success'}],'q'),null);
const begin = { seq:1, act:'tool_start', action_id:'a', role:'executor', run_id:'r', summary:'读取登录配置' };
const end = { ...begin, seq:2, act:'tool', ok:false, summary:'登录配置读取失败' };
const reply = { seq:3, act:'say', text:'请补充配置位置', role:'executor', run_id:'r' };
const result = project([begin, end, end, reply]);
assert.equal(result.length, 2);
assert.equal(result[0].text, '登录配置读取失败');
assert.equal(result[0].event.ok, false);
assert.equal(result[0].id, project([begin])[0].id);
assert.equal(result[1].text, reply.text);
const children = project([
  {...reply, sourceOffset:0, agent_id:'child-a'},
  {...reply, sourceOffset:0, agent_id:'child-b'},
]);
assert.equal(children.length, 2);
assert.notEqual(children[0].id, children[1].id);
const explanation = project([{seq:1,act:'think',reasoning:'检查来源',role:'reviewer'},
  {seq:2,act:'tool',action_id:'x',role:'reviewer',summary:'核对测试记录'}]);
assert.equal(explanation.length, 1);
assert.equal(explanation[0].explanation, '检查来源');
assert.equal(explanation[0].text, '核对测试记录');
const liveThought = {seq:1,run_id:'r',act:'agent_thought_chunk',kind:'think',turn:1,text:'第一段思考'};
const moreThought = {...liveThought,seq:2,text:'第二段思考'};
const thoughtAction = {...begin,seq:4};
const live = project([liveThought,moreThought])[0];
assert.equal(live.pendingExplanation,true);
assert.equal(live.explanation,'第一段思考第二段思考');
const attached = project([liveThought,moreThought,{seq:3,run_id:'r',act:'llm',reasoning:'第一段思考'},thoughtAction]);
assert.equal(attached.length,1);
assert.equal(attached[0].id,live.id);
assert.equal(attached[0].explanation,live.explanation);
assert.equal(attached[0].event.action_id,'a');
assert.equal(project([liveThought,{seq:2,run_id:'r',act:'end'}])[0].pendingExplanation,false);
for(const role of ['planner','reviewer'])for(const state of ['failed','paused','waiting_human']){
  const result=project([{...liveThought,role},{seq:2,run_id:'r',act:'role_phase',role,state}]);
  assert.equal(result[0].pendingExplanation,false);
  assert.equal(result[0].explanation,liveThought.text);
  assert.notEqual(result[0].text,'正在梳理当前步骤');
}
const chunks = [{seq:1,run_id:'r',act:'agent_message_chunk',kind:'say',turn:1,text:'开始'},
  {seq:2,run_id:'r',act:'agent_message_chunk',kind:'say',turn:1,text:'处理'}];
assert.equal(project(chunks).length,1);
assert.equal(project(chunks)[0].text,'开始处理');
const finished = project([...chunks,{seq:3,run_id:'r',act:'say',text:'开始处理。'}]);
assert.equal(finished.length,1);
assert.equal(finished[0].id,project(chunks)[0].id);
assert.equal(finished[0].streaming,false);
const boldParts = [
  {seq:1,act:'agent_message_chunk',run_id:'inline',turn:1,text:'同一模型回复应当包含 **连续'},
  {seq:2,act:'agent_thought_chunk',run_id:'inline',turn:1,text:'核对上下文'},
  {seq:3,act:'agent_message_chunk',run_id:'inline',turn:1,text:'的加粗** 和尾句。'},
];
const activeBold = project(boldParts);
const body = rows => Array.from(project(rows).filter(item=>item.kind==='message'),item=>item.text);
assert.equal(project(boldParts.slice(0,2))[0].streaming,true);
assert.deepEqual(Array.from(activeBold.filter(item=>item.kind==='message'),item=>item.text),
  ['同一模型回复应当包含 **连续的加粗** 和尾句。']);
assert.equal(activeBold[0].id,project(boldParts.slice(0,1))[0].id);
assert.equal(activeBold.find(item=>item.thoughtOnly).explanation,'核对上下文');
for (const thought of [{act:'think'},{act:'llm',reasoning:'核对上下文'},{act:'delta',kind:'think'}]) {
  assert.deepEqual(body([boldParts[0],{...boldParts[1],...thought},boldParts[2]]),[activeBold[0].text]);
}
for (const other of [{turn:2},{turn:undefined},{role:'reviewer'},{childId:'other'},{run_id:'other'},
    {act:'tool_start',action_id:'inline-tool',text:''}]) {
  assert.deepEqual(body([boldParts[0],{...boldParts[1],...other},boldParts[2]]),
    [boldParts[0].text,boldParts[2].text]);
}
const lateRows = [
  {seq:1, sourceOffset:10, act:'agent_message_chunk', run_id:'late', turn:1, text:'前文'},
  {seq:2, sourceOffset:20, act:'tool_start', run_id:'late', turn:1, action_id:'read'},
  {seq:3, sourceOffset:30, act:'agent_message_chunk', run_id:'late', turn:2, text:'下一段'},
  {seq:4, sourceOffset:40, act:'say', run_id:'late', turn:1, text:'前文收束', toolPrelude:true},
  {seq:5, sourceOffset:50, act:'tool', run_id:'late', turn:1, action_id:'read', ok:false},
];
const lateProjection = project([...lateRows, lateRows[3], lateRows[4]]);
assert.deepEqual(Array.from(lateProjection, item=>[item.kind,item.text,item.streaming]),[
  ['message','前文收束',false], ['activity','调用 工具',undefined], ['message','下一段',true],
]);
assert.equal(lateProjection[0].id, project(lateRows.slice(0,1))[0].id);
assert.equal(lateProjection[1].event.state, 'failed');
const owned = project([lateRows[0], {...lateRows[0], childId:'child'},
  {seq:2, run_id:'late', childId:'child', act:'end', status:'success'}]);
assert.equal(owned[0].streaming, true);
assert.equal(owned[1].streaming, false);
const nativeConfig = {crew:'l0',purpose:'execute'};
assert.deepEqual([...recordedNativeRuns([
  {act:'execution_config',run_id:'native',config:nativeConfig},
  {act:'execution_config',run_id:'native',childId:'child',config:{crew:'l3'}},
  {act:'execution_config',run_id:'legacy',config:{crew:'l3',purpose:'execute'}},
  {act:'execution_config',run_id:'draft',config:{crew:'l0',purpose:'delegation_draft'}},
  {act:'execution_config',run_id:'native-draft',entry:'native_l0',config:{crew:'l0',purpose:'delegation_draft'}},
],{runId:'outside-window',config:nativeConfig})],['outside-window','native','native-draft']);
assert.deepEqual([...recordedNativeRuns([], {
  runId:'draft-outside-window',entry:'native_l0',config:{crew:'l0',purpose:'delegation_draft'},
})],['draft-outside-window']);
assert.equal(project([...chunks,{seq:4,run_id:'r',act:'paused'}])[0].streaming,false);
assert.equal(project([{seq:1,act:'delta',text:'旧'}, {seq:2,act:'delta',text:'流'}])[0].text,'旧流');
const repeatedTurn = project([...chunks,{seq:3,run_id:'r',act:'say',text:'阶段一'},
  {...chunks[0],seq:4,text:'阶段二'}]);
assert.equal(repeatedTurn.length,2);
assert.notEqual(repeatedTurn[0].id,repeatedTurn[1].id);
assert.equal(project([end, begin])[0].event.ok, false);
assert.equal(project([{...reply,role:'planner'},{...reply,role:'reviewer'}]).length,2);
assert.equal(project([{seq:1,act:'context_compaction',state:'preparing'}])[0].text,'正在整理上下文，完成后继续');
assert.equal(project([{seq:1,act:'context_compaction',state:'preparing'},
  {seq:2,act:'context_compaction',state:'completed'}]).length,0);
assert.equal(project([{seq:1,act:'context_compaction',state:'preparing'},
  {seq:2,act:'context_blocked',reason:'容量不足'}])[0].text,'容量不足');
const roleActions = project([
  {seq:1,act:'action',role:'planner',action_id:'p',state:'running',summary:'读取需求文件',args:{path:'spec.md'}},
  {seq:2,act:'action',role:'planner',action_id:'p',state:'failed'},
]);
assert.equal(roleActions.length,1);
assert.equal(roleActions[0].text,'读取需求文件');
assert.equal(roleActions[0].event.state,'failed');
assert.equal(roleActions[0].event.args.path,'spec.md');
assert.equal(project([
  {seq:1,act:'action',action_id:'p',state:'failed'},
  {seq:2,act:'tool',action_id:'p',ok:true},
])[0].event.state,'unknown');
const large = Array.from({length:25000},(_,i)=>[
  {seq:i*2+1,act:'action',action_id:String(i),state:'running'},
  {seq:i*2+2,act:'tool',action_id:String(i),ok:true},
]).flat();
assert.equal(project(large).length,25000);
assert.equal(new Set(project(large).map(x=>x.id)).size,25000);
const batchBox = {exports:{}};
vm.runInNewContext(buildSync({entryPoints:[path.join(__dirname,'../desktop/renderer-v2/src/toolActivityGroups.ts')],
  bundle:true, write:false, format:'cjs'}).outputFiles[0].text,
  {module:batchBox,exports:batchBox.exports});
const {groupConversationSteps, batchLabel, batchTitle, readableProcess} = batchBox.exports;
const processRows = readableProcess(project([
  {seq:1,run_id:'commands',act:'agent_thought_chunk',turn:1,text:'梳理验证目标'},
  {seq:2,run_id:'commands',act:'say',turn:1,toolPrelude:true,text:'确认子进程能看到草稿。'},
  {seq:3,run_id:'commands',act:'action',turn:1,tool:'run_project_shell',action_id:'launch',state:'running',
    operationId:'job',backgroundPending:true},
  {seq:4,run_id:'commands',act:'action',turn:2,tool:'project_process',action_id:'poll1',state:'completed',operationId:'job'},
  {seq:5,run_id:'commands',act:'action',turn:3,tool:'project_process',action_id:'poll2',state:'completed',operationId:'job'},
  {seq:6,run_id:'commands',act:'action',turn:4,tool:'project_process',action_id:'stop',processAction:'stop',state:'completed',operationId:'job'},
  {seq:7,run_id:'commands',act:'action',turn:4,tool:'download_project_file',action_id:'download',state:'failed'},
  {seq:8,run_id:'commands',act:'action',tool:'run_project_shell',action_id:'launch',state:'failed',
    operationId:'job',backgroundProcess:true,checkState:'cancelled'},
]));
assert.deepEqual(Array.from(processRows, item=>item.event.action_id || item.text),
  ['确认子进程能看到草稿。','launch','stop','download']);
assert.equal(processRows[0].progressThought.explanation,'梳理验证目标');
assert.equal(processRows[1].event.checkState,'cancelled');
assert.equal(groupConversationSteps(processRows)[1].batch,false);
assert.equal(batchTitle(processRows.slice(2),label=>label),'运行与检查 · 文件下载');
const batches = project([
  {seq:1,run_id:'b',act:'say',toolPrelude:true,text:'先读现有规则并修改。',turn:1},
  {seq:2,run_id:'b',act:'action',tool:'inspect_code',state:'completed',action_id:'read',turn:1},
  {seq:3,run_id:'b',act:'action',tool:'write_project_file',state:'completed',action_id:'write',turn:1},
  {seq:4,run_id:'b',act:'say',toolPrelude:true,text:'再跑检查。',turn:2},
  {seq:5,run_id:'b',act:'action',tool:'run_project_check',state:'failed',action_id:'check',turn:2},
  {seq:6,run_id:'b',act:'needs_human',action_id:'check',why:'请确认。'},
  {seq:7,run_id:'b',role:'reviewer',act:'action',tool:'inspect_code',state:'completed',action_id:'review',turn:2},
  {seq:8,run_id:'next',act:'action',tool:'inspect_code',state:'completed',action_id:'next',turn:2},
]);
const steps = groupConversationSteps(batches);
assert.deepEqual(Array.from(steps, group => group.batch ? group.items.length : group.items[0].text),
  ['先读现有规则并修改。', 2, '再跑检查。', 1, '请确认。', 1, 1]);
assert.equal(batchLabel(steps[1].items, false), '代码改动与工具调用 · 2 步');
assert.match(batchLabel(steps[3].items, false), /1 步失败/);
const compactSteps = groupConversationSteps(batches.map(item=>item.text==='再跑检查。'
  ? {...item,event:{...item.event,toolPreludeFallback:true}} : item), () => true);
assert.deepEqual(Array.from(compactSteps, group => Array.from(group.items, item => item.event.action_id || item.text)),
  [['先读现有规则并修改。'],['read','write'],['再跑检查。','check'],['check'],['review'],['next']]);
assert.ok(!compactSteps[0].batch,'authored progress stays outside the tool batch');
assert.ok(!compactSteps[3].batch,'a user decision remains outside the previous tool step');
const mixedTurnSteps = groupConversationSteps(project([
  {seq:1,run_id:'b',act:'action',tool:'inspect_code',state:'completed',action_id:'read',turn:1},
  {seq:2,run_id:'b',act:'tool',tool:'inspect_code',ok:true},
  {seq:3,run_id:'b',act:'action',tool:'run_project_check',state:'running',action_id:'next',turn:2},
]));
assert.deepEqual(Array.from(mixedTurnSteps, group=>group.items.length),[2,1]);

// Project the same action/start/tool sequence used by the chat, including generated notes.
const desktopRows = rows => readableProcess(project(rows.map((row,i) =>
  ({seq:i+1,act:'action',role:'executor',state:'completed',run_id:'desktop',...row}))));
const desktopStep = (id, turn, target, extra={}) => ({
  action_id:id, turn, tool:'desktop_act', args:{target_id:target}, ...extra,
});
const desktopGroups = rows => groupConversationSteps(desktopRows(rows), () => true);
const stepsOf = groups => Array.from(groups, g =>
  Array.from(g.items.filter(i=>!i.event.toolPreludeFallback), i=>i.event.action_id || i.text));
const generated = turn => ({act:'say',turn,toolPrelude:true,toolPreludeFallback:true,text:'接下来会执行这批工具操作。'});
const desktopChain = desktopGroups([
  generated(1),
  {tool:'desktop_open_page',turn:1,action_id:'open',approvalRefs:['auto-open'],desktopMeta:{targetId:'tab:A',title:'收件箱'}},
  generated(2),
  desktopStep('act',2,'tab:A',{state:'running'}),
  desktopStep('act',2,'tab:A',{state:'failed',approvalRefs:['auto-act'],desktopMeta:{targetId:'tab:A',errorCode:'control_not_found'}}),
  desktopStep('act',2,'tab:A',{act:'tool',state:undefined,ok:false}),
  generated(3),
  desktopStep('read',3,'tab:A',{tool:'desktop_observe',eventCard:'imageView',approvalRefs:['auto-capture'],desktopMeta:{targetId:'tab:A',title:'正文',imageSent:true}}),
  desktopStep('other',3,'tab:B',{desktopMeta:{targetId:'tab:B',title:'正文'}}),
  desktopStep('again',3,'tab:A'),
  {act:'say',turn:4,toolPrelude:true,text:'我现在核对第二封邮件。'},
  desktopStep('after',4,'tab:A'),
  {act:'say',turn:5,text:'已完成。'},
]);
assert.deepEqual(stepsOf(desktopChain),[['open','act','read'],['other'],['again'],['我现在核对第二封邮件。'],['after'],['已完成。']]);
const firstSteps = desktopChain[0].items.filter(item=>item.kind==='activity');
assert.equal(firstSteps[1].event.state,'failed');
assert.equal(firstSteps[1].event.desktopMeta.errorCode,'control_not_found');
assert.deepEqual(firstSteps[1].event.approvalRefs,['auto-act']);
assert.equal(firstSteps[2].event.desktopMeta.imageSent,true);
assert.equal(firstSteps[2].event.eventCard,'imageView');
assert.ok(firstSteps.every(item=>item.event.run_id==='desktop' && item.event.action_id));
const withDetail = desktopRows([
  desktopStep('start',1,'win:A'),
  {act:'agent_thought_chunk',turn:2,text:'核对目标窗口'},
  generated(2),desktopStep('end',2,'win:A'),
]);
const compactDetail = groupConversationSteps(withDetail, () => true);
assert.equal(compactDetail.length,1);
assert.deepEqual(Array.from(compactDetail[0].items, i=>i.id),Array.from(withDetail,i=>i.id));
assert.equal(compactDetail[0].items.find(i=>i.thoughtOnly).explanation,'核对目标窗口');
assert.equal(groupConversationSteps(withDetail,i=>!i.thoughtOnly).length,3);
assert.equal(groupConversationSteps(withDetail.map(i=>i.thoughtOnly ? {...i,pendingExplanation:true} : i),()=>true).length,3);
for (const boundary of [
  {run_id:'other'}, {role:'reviewer'}, {childId:'sub'}, {agent_id:'sub'},
  {tool:'desktop_list_targets'}, {args:{}}, {tool:'inspect_code'}, {state:'waiting_approval'},
  {approvalRefs:['grant'],state:'waiting_approval'}, {tool:'desktop_request_input'}, {tool:'desktop_wait',desktopMeta:{until:'user_resumed'}},
  {desktopMeta:{ambiguousTargets:[{targetId:'tab:A'},{targetId:'tab:B'}]}},
]) {
  const grouped = desktopGroups([desktopStep('first',1,'hwnd:A'),desktopStep('boundary',1,'hwnd:A',boundary),desktopStep('last',1,'hwnd:A')]);
  assert.deepEqual(stepsOf(grouped),[['first'],['boundary'],['last']],JSON.stringify(boundary));
}
console.log('Desktop receipts group consecutive actions by run, actor and target, preserving prose, failures and evidence.');

// Exercise the card itself. A later click must not inherit verification from a previous fill.
{
  const Module = require('node:module');
  const filename = path.join(__dirname,'../desktop/renderer-v2/src/DesktopActivityCards.tsx');
  const deps = Module.createRequire(filename);
  const React = deps('react');
  const {renderToStaticMarkup} = deps('react-dom/server');
  const card = new Module(filename, module);
  card.require = name => name === './UiLanguage' ? {useUiLanguage:()=>({t:(s,v)=>s.replace('{n}',v?.n??'')})}
    : name === '@tanstack/react-query' ? {useQueryClient:()=>({})} : name === './client' ? {} : deps(name);
  card._compile(buildSync({entryPoints:[filename],bundle:true,platform:'node',format:'cjs',jsx:'automatic',
    write:false,loader:{'.css':'empty'},external:['react','react/jsx-runtime','./UiLanguage','./client','@tanstack/react-query']}).outputFiles[0].text, filename);
  const render = (...steps) => renderToStaticMarkup(React.createElement(card.exports.DesktopReceiptCard,{
    items:desktopRows(steps),active:true,onEvidence(){},
  }));
  const fill = desktopStep('fill',1,'win:A',{desktopMeta:{action:'set_value',highlightLabel:'输入内容',valueMatched:true}});
  const click = desktopStep('click',2,'win:A',{desktopMeta:{action:'invoke',highlightLabel:'点开邮件'}});
  const unconfirmed = desktopStep('bad',1,'win:A',{state:'failed',desktopMeta:{
    action:'set_value',valueMatched:false,errorCode:'value_unconfirmed',
  }});
  assert.match(render(fill), /输入值已核对/);
  assert.doesNotMatch(render(fill,click), /输入值已核对|已验证结果/);
  const retry = render(unconfirmed,click);
  assert.match(retry,/1 步失败/);
  assert.match(retry,/未能核对输入值/);
  assert.doesNotMatch(retry,/输入值不匹配/);
  assert.match(retry,/已执行.*点开邮件/);
}
const checkEvents = [
  {seq:1,run_id:'checks',act:'action',action_id:'check',tool:'run_project_check',state:'running',backgroundPending:true},
  {seq:2,run_id:'checks',act:'action',action_id:'stop',tool:'stop_project_check',state:'completed'},
  {seq:3,run_id:'checks',act:'end',status:'success'},
  {seq:4,run_id:'checks',act:'action',action_id:'check',tool:'run_project_check',state:'failed',backgroundCheck:true,checkState:'cancelled'},
];
const waitingForExit = project(checkEvents.slice(0,3));
assert.equal(waitingForExit.find(item=>item.event.action_id==='check').event.state,'running');
const settledChecks = project(checkEvents);
const cancelledCheck = settledChecks.find(item=>item.event.action_id==='check');
assert.equal(settledChecks.filter(item=>item.event.action_id==='check').length,1);
assert.equal(batchLabel([cancelledCheck], false), '工具调用 · 1 步 · 1 步已取消');
assert.equal(batchLabel([cancelledCheck, ...steps[3].items], false), '工具调用 · 2 步 · 1 步已取消 · 1 步失败');
assert.equal(settledChecks.find(item=>item.event.action_id==='stop').text,'请求停止检查');
assert.equal(batchBox.exports.evidenceActionState({tool:'run_project_check',state:'failed',impact:{verification:{status:'cancelled'}}}),'cancelled');
assert.equal(batchBox.exports.evidenceActionState({tool:'run_project_check',state:'failed'}),'failed');

const uncertainCheck = [
  {seq:1,run_id:'uncertain',act:'action',action_id:'check',tool:'run_project_check',state:'running'},
  {seq:2,run_id:'uncertain',act:'action',action_id:'check',tool:'run_project_check',state:'unknown',
    backgroundPending:true,error:'启动回执未确认'},
  {seq:3,run_id:'uncertain',act:'tool',action_id:'check',tool:'run_project_check',state:'unknown',
    backgroundPending:true,ok:false},
];
const originalCheck = project(uncertainCheck)[0];
assert.equal(originalCheck.event.state,'unknown');
assert.equal(originalCheck.event.backgroundPending,true);
const published = {seq:4,run_id:'uncertain',act:'action',action_id:'check',tool:'run_project_check',backgroundCheck:true};
const confirmed = project([...uncertainCheck,{...published,state:'completed',checkState:'passed'}]);
assert.equal(confirmed.length,1);
assert.equal(confirmed[0].id,originalCheck.id);
assert.equal(confirmed[0].event.state,'completed');
assert.equal(confirmed[0].event.ok,undefined);
assert.equal(confirmed[0].event.error,undefined);
assert.equal(confirmed[0].event.backgroundPending,false);
const unknownAfterRestart = project([...uncertainCheck,{...published,state:'unknown',checkState:'unknown',error:'检查持有者已退出'}])[0];
assert.equal(unknownAfterRestart.event.state,'unknown');
assert.equal(unknownAfterRestart.event.error,'检查持有者已退出');
assert.equal(unknownAfterRestart.event.backgroundPending,false);
const expiredCheck = project([...uncertainCheck,{...published,state:'failed',checkState:'timed_out'}])[0];
assert.equal(batchLabel([expiredCheck,cancelledCheck,...steps[3].items],false),'工具调用 · 3 步 · 1 步已取消 · 1 步已超时 · 1 步失败');
const auditTimeout = batchBox.exports.evidenceActionState({tool:'run_project_check',state:'failed',impact:{verification:{status:'timed_out'}}});
assert.equal(batchBox.exports.callResult(auditTimeout),'已超时');
assert.equal(batchBox.exports.evidenceActionState({tool:'inspect_code',state:'failed',impact:{verification:{status:'timed_out'}}}),'failed');
const mixedImages = project([
  {seq:1,run_id:'r',act:'say',toolPrelude:true,text:'先读取，然后改。',turn:1},
  {seq:2,run_id:'r',act:'action',tool:'read_project_resource',action_id:'text',state:'completed',turn:1},
  {seq:3,run_id:'r',act:'action',tool:'read_project_resource',action_id:'pic',state:'running',turn:1},
  {seq:4,run_id:'r',act:'action',tool:'write_project_file',action_id:'write',state:'completed',turn:1},
  {seq:5,run_id:'r',act:'action',tool:'read_project_resource',action_id:'pic',state:'completed',turn:1,eventCard:'imageView'},
  {seq:6,run_id:'r',act:'image',action_id:'pic',role:'executor'},
  {seq:7,run_id:'r',act:'image',action_id:'pic',role:'executor'},
]);
const mixedGroups = groupConversationSteps(mixedImages);
assert.deepEqual(Array.from(mixedGroups, group=>[group.batch,group.items[0].event.action_id]),
  [[false,undefined],[true,'text'],[false,'pic'],[true,'write']]);
assert.equal(mixedImages.find(item=>item.event.action_id==='pic').event.imageQueued,true);
console.log('Projection: action replacement, replay deduplication, stable identity, child isolation and explanation attachment passed.');
const cssDir = path.join(__dirname, '../desktop/renderer-v2/src');
const manifestCss = fs.readFileSync(path.join(cssDir, 'conversation-base.css'), 'utf8');
const bundledCss = manifestCss.replace(/@import\s+["']([^"']+)["'];/g, (_, rel) =>
  fs.readFileSync(path.join(cssDir, rel), 'utf8'));
const conversationCss = require('../desktop/renderer-v2/node_modules/postcss').parse(bundledCss);
function splitTopLevelSelectors(selectorText) {
  const parts = [];
  let depth = 0;
  let start = 0;
  for (let i = 0; i < selectorText.length; i++) {
    const ch = selectorText[i];
    if (ch === '(' || ch === '[') depth++;
    else if (ch === ')' || ch === ']') depth--;
    else if (ch === ',' && depth === 0) {
      parts.push(selectorText.slice(start, i).trim());
      start = i + 1;
    }
  }
  parts.push(selectorText.slice(start).trim());
  return parts;
}
function isBalancedPrefixWrap(selector, prefix) {
  if (!selector.startsWith(prefix) || !selector.endsWith(')')) return false;
  let depth = 0;
  for (let i = prefix.length - 1; i < selector.length; i++) {
    if (selector[i] === '(') depth++;
    else if (selector[i] === ')') {
      depth--;
      if (depth === 0 && i !== selector.length - 1) return false;
    }
  }
  return depth === 0;
}
function isZeroSpecScopedWhere(selector) {
  if (!isBalancedPrefixWrap(selector, ':where(')) return false;
  const inner = selector.slice(':where('.length, -1).trim();
  const branches = splitTopLevelSelectors(inner);
  return branches.length > 0 && branches.every(branch => /^\.legacy-conversation(?:\s|[.:\[#>])/.test(branch));
}
const selectors = [];
let standardScopedCount = 0;
let zeroSpecScopedCount = 0;
conversationCss.walkRules(rule => {
  for (let parent = rule.parent; parent; parent = parent.parent)
    if (parent.type === 'atrule' && /keyframes$/i.test(parent.name)) return;
  const parts = splitTopLevelSelectors(rule.selector.trim());
  if (parts.every(isZeroSpecScopedWhere)) {
    zeroSpecScopedCount++;
  } else {
    assert.match(rule.selector, /^:where\(\.legacy-conversation\):is\(/);
    assert.ok(rule.selector.includes(', :where(.legacy-conversation) :is('));
    for (const part of parts) {
      assert.ok(
        isBalancedPrefixWrap(part, ':where(.legacy-conversation):is(') ||
          isBalancedPrefixWrap(part, ':where(.legacy-conversation) :is('),
        `Unscoped conversation selector: ${part}`,
      );
    }
    standardScopedCount++;
  }
  selectors.push(rule.selector);
});
assert.ok(standardScopedCount > 0 && zeroSpecScopedCount > 0);
assert.equal(isZeroSpecScopedWhere(':where(.legacy-conversation .msg .body > code, .leaked)'), false);
assert.equal(isBalancedPrefixWrap(':where(.legacy-conversation):is(.a), .leaked', ':where(.legacy-conversation):is('), false);
for (const selector of ['.shell', '#feed', '.composer']) {
  assert.ok(selectors.some(value => value.includes(selector)));
}
console.log('React conversation base styles are scoped to chat and the Workroom dock.');
const recoveryEvents=[
  {seq:1,run_id:'recovery',act:'agent_message_chunk',role:'executor',turn:1,text:'截断内容'},
  {seq:2,run_id:'recovery',act:'provider_stream_interrupted',role:'executor'},
  {seq:3,run_id:'recovery',act:'provider_recovery',role:'executor',state:'waiting'},
  {seq:4,run_id:'recovery',act:'agent_message_chunk',role:'executor',turn:1,text:'恢复后的完整内容'},
  {seq:5,run_id:'recovery',act:'say',role:'executor',turn:1,text:'恢复后的完整内容'},
  {seq:6,run_id:'recovery',act:'provider_recovery',role:'executor',state:'recovered'},
];
const recoveryRows=project(recoveryEvents);
assert.ok(!recoveryRows.some(x=>x.text?.includes('截断内容恢复')));
assert.equal(recoveryRows.filter(x=>x.text==='恢复后的完整内容').length,1);
assert.ok(recoveryRows.some(x=>x.text==='正在重连上游，任务进度保留'));
assert.deepEqual(JSON.parse(JSON.stringify(project([...recoveryEvents,...recoveryEvents]))),JSON.parse(JSON.stringify(recoveryRows)));
console.log('Recovery projection keeps interrupted text separate and deduplicates replay.');

const verifiedNetworking=project([
  {seq:1,run_id:'net',act:'say',text:'我下载了',turn:1},
  {seq:2,run_id:'net',act:'action',action_id:'get',state:'running',tool:'download_project_file',turn:1},
  {seq:3,run_id:'net',act:'network_activity',action_id:'get',networkHost:'files.example.org',networkKind:'download',networkOperation:'GET',networkState:'connecting'},
  {seq:4,run_id:'net',act:'network_activity',action_id:'get',networkHost:'files.example.org',networkKind:'download',networkOperation:'GET',networkState:'received',httpStatus:200,bytesReceived:12},
  {seq:5,run_id:'net',act:'action',action_id:'get',state:'completed',tool:'download_project_file',turn:1},
  {seq:6,run_id:'net',act:'action',action_id:'denied',state:'failed',tool:'download_project_file',turn:1},
  {seq:7,run_id:'net',act:'background_wait',turn:2,state:'waiting'},
  {seq:8,run_id:'net',act:'background_wait',turn:2,state:'ready'},
  {seq:9,run_id:'net',act:'provider_recovery',requestId:'same',state:'waiting'},
  {seq:10,run_id:'net',act:'provider_recovery',requestId:'same',state:'waiting'},
  {seq:11,run_id:'net',act:'provider_recovery',requestId:'same',state:'recovered'},
]);
assert.equal(verifiedNetworking.filter(item=>item.event.observedNetwork).length,1);
const receivedNetwork=verifiedNetworking.find(item=>item.event.action_id==='get');
assert.equal(receivedNetwork.event.eventCard,'network');
assert.equal(receivedNetwork.event.state,'completed');
assert.equal(receivedNetwork.event.observedNetwork.bytes,12);
assert.equal(receivedNetwork.event.observedNetwork.httpStatus,200);
assert.deepEqual(Array.from(verifiedNetworking.filter(item=>item.event.act==='background_wait'),item=>item.event.state),['ready']);
assert.deepEqual(Array.from(verifiedNetworking.filter(item=>item.event.act==='provider_recovery'),item=>item.event.state),['recovered']);

const longDraft = {seq:1,act:'agent_message_chunk',run_id:'long',turn:1,text:' 🧪正文的完整尾段\n'};
const truncatedSay = {seq:2,act:'say',run_id:'long',turn:1,text:'🧪正文',truncated:true,
  full_len:[...longDraft.text.trim()].length};
const settledLong = project([longDraft,truncatedSay])[0];
assert.equal(settledLong.id,project([longDraft])[0].id);
assert.equal(settledLong.text,longDraft.text.trim());
assert.equal(settledLong.event.truncated,false);
assert.equal(settledLong.streaming,false);

const prelude = project([longDraft,{seq:2,act:'action',run_id:'long',turn:1,action_id:'tool'},
  {...truncatedSay,seq:3,toolPrelude:true}]);
assert.equal(prelude.length,2);
assert.equal(prelude[0].text,longDraft.text.trim());
assert.equal(prelude[0].event.toolPrelude,true);

const unmatched = project([{...longDraft,text:'🧪正文'},truncatedSay])[0];
assert.equal(unmatched.text,truncatedSay.text);
assert.equal(unmatched.event.truncated,true);

const interruptedLong = project([
  longDraft,{seq:2,act:'action',run_id:'long',turn:1,action_id:'tool'},
  {seq:3,act:'provider_stream_interrupted',run_id:'long'},
  {...truncatedSay,seq:4},
]);
assert.equal(interruptedLong.at(-1).text,truncatedSay.text);
assert.equal(interruptedLong.at(-1).event.truncated,true);

const partialPage = project([
  {seq:1,act:'agent_message_chunk',run_id:'long',turn:1,text:'可见部分'},
  {seq:2,act:'agent_thought_chunk',run_id:'long',role:'reviewer',turn:1,text:'已有解释'},
  {seq:3,act:'agent_message_chunk',run_id:'long',turn:1,text:'尾段'},
  {...truncatedSay,seq:4,text:'页外开头可见部分尾段',truncated:false},
]);
assert.equal(partialPage[0].text,'页外开头可见部分');
assert.equal(partialPage[2].text,'尾段');
console.log('Long replies keep the verified stream at settlement and leave incomplete history marked.');

const duringPrepare = project([
  {seq:1, act:'agent_thought_chunk', run_id:'prep', role:'executor', turn:1, text:'准备写文件'},
  {seq:2, act:'tool_prepare', run_id:'prep', role:'executor', turn:1, tool:'write_project_file'},
]);
assert.equal(duringPrepare.length, 2);
assert.equal(duringPrepare[1].event.act, 'tool_prepare');
assert.equal(duringPrepare[1].event.state, 'running');
const afterToolStarts = project([
  {seq:1, act:'agent_thought_chunk', run_id:'prep', role:'executor', turn:1, text:'准备写文件'},
  {seq:2, act:'tool_prepare', run_id:'prep', role:'executor', turn:1, tool:'write_project_file'},
  {seq:3, act:'action', run_id:'prep', role:'executor', turn:1, action_id:'a1', tool:'write_project_file', state:'running'},
]);
assert.equal(afterToolStarts.length, 1);
assert.equal(afterToolStarts[0].event.action_id, 'a1');
assert.equal(afterToolStarts[0].explanation, '准备写文件');
console.log('Transient tool_prepare displays live while streaming args and vanishes cleanly without breaking thought pairing.');

// Stage-aware provider recovery & non-spamming provider_stream_interrupted projection
const stagedRecovery = project([
  {seq:1, at:100, run_id:'r-stage', act:'tool_prepare', role:'executor', turn:1, tool:'write_project_file'},
  {seq:2, at:105, run_id:'r-stage', act:'provider_stream_interrupted', role:'executor', turn:1, retrying:true},
  {seq:3, at:106, run_id:'r-stage', act:'provider_recovery', role:'executor', requestId:'req-1', state:'waiting', errorKind:'incomplete_stream', stage:'streaming', modelName:'models/gemini-4-neon', attempt:1},
  {seq:4, at:112, run_id:'r-stage', act:'provider_stream_interrupted', role:'executor', turn:1, retrying:true},
  {seq:5, at:113, run_id:'r-stage', act:'provider_recovery', role:'executor', requestId:'req-1', state:'waiting', errorKind:'network', requestSent:false, stage:'connecting', attempt:2},
  {seq:6, at:130, run_id:'r-stage', act:'provider_stream_interrupted', role:'executor', turn:1, retrying:false},
  {seq:7, at:131, run_id:'r-stage', act:'provider_recovery', role:'executor', requestId:'req-1', state:'exhausted', errorKind:'network', attempt:3},
]);
const interruptedItems = stagedRecovery.filter(item => item.event.act === 'provider_stream_interrupted');
assert.equal(interruptedItems.length, 1, 'repeated stream interrupts in same turn update in place without spamming');
assert.equal(interruptedItems[0].text, '上次响应中断，未执行其中的工具；已停止自动重试');
const recoveryItems = stagedRecovery.filter(item => item.event.act === 'provider_recovery');
assert.equal(recoveryItems.length, 1);
assert.equal(recoveryItems[0].event.recoveryStartedAt, 106, 'earliest recovery timestamp preserved across retries');
assert.equal(recoveryItems[0].event.modelName, 'models/gemini-4-neon', 'modelName preserved across updates');
assert.equal(recoveryItems[0].text, '上游暂不可用，进度已保存');
assert.equal(stagedRecovery.filter(item => item.event.act === 'tool_prepare').length, 0);

const repeatedDrafts = project(['same', 'same', 'distinct'].flatMap((text, n) => [
  {seq:2*n+1, run_id:'retry', act:'agent_message_chunk', turn:1, text},
  {seq:2*n+2, run_id:'retry', act:'provider_stream_interrupted', turn:1, retrying:true},
]).concat([
  {seq:7, run_id:'retry', act:'provider_recovery', requestId:'retry', state:'recovered'},
  {seq:8, run_id:'retry', act:'agent_message_chunk', turn:2, text:'same'},
  {seq:9, run_id:'retry', act:'provider_stream_interrupted', turn:2, retrying:false},
]));
assert.deepEqual(Array.from(repeatedDrafts.filter(x => x.kind === 'message'), x => x.text), ['same', 'distinct', 'same']);
assert.ok(!repeatedDrafts.some(x => x.text.includes('正在重新请求')));

const waitingLabels = {
  incomplete_stream: '响应输出中断，正在重试，任务进度保留',
  no_first_chunk: '请求已发送但未收到首段响应，正在重试，任务进度保留',
  heartbeat_timeout: '上游仅返回保活无有效输出，正在重试，任务进度保留',
  rate_limit: '模型服务限流，等待重试，任务进度保留',
};
for (const [errorKind, expectedText] of Object.entries(waitingLabels)) {
  const rows = project([
    {seq:1, at:200, run_id:'r-kind', act:'provider_recovery', role:'executor', requestId:`req-${errorKind}`, state:'waiting', errorKind},
  ]);
  assert.equal(rows[0].text, expectedText);
}
const offlineRow = project([
  {seq:1, at:200, run_id:'r-net', act:'provider_recovery', role:'executor', requestId:'req-net', state:'waiting', errorKind:'network', requestSent:false},
]);
assert.equal(offlineRow[0].text, '等待网络恢复，任务进度保留');

// Verify ComposerRunStatus (presentRunStatus + formatStatusSummary) and AgentWaitingPresence (deriveWaitingState)
function loadRendererModule(entryRel) {
  const res = buildSync({
    entryPoints: [path.join(__dirname, '../desktop/renderer-v2/src', entryRel)],
    bundle: true,
    write: false,
    format: 'cjs',
    platform: 'node',
    jsx: 'automatic',
    loader: { '.css': 'empty' },
    external: ['react', 'react-dom', 'react/jsx-runtime'],
  });
  const mod = { exports: {} };
  const fakeRequire = id => {
    if (id === 'react' || id === 'react-dom' || id === 'react/jsx-runtime') {
      return {
        useEffect: () => {}, useMemo: fn => fn(), useState: v => [typeof v === 'function' ? v() : v, () => {}],
        createContext: v => ({ Provider: () => null, _v: v }), useContext: () => ({ t: s => s }),
        forwardRef: fn => fn, memo: fn => fn, createElement: () => null,
        jsx: () => null, jsxs: () => null, Fragment: () => null,
      };
    }
    throw new Error('Unexpected require: ' + id);
  };
  vm.runInNewContext(res.outputFiles[0].text, { module: mod, exports: mod.exports, require: fakeRequire, window: {} });
  return mod.exports;
}

const { presentRunStatus, formatStatusSummary } = loadRendererModule('ComposerRunStatus.tsx');
const { deriveWaitingState } = loadRendererModule('AgentWaitingPresence.tsx');
const { translator } = loadRendererModule('uiMessages.ts');
const tZh = translator('zh-CN');

// 1) Waiting for first chunk shows actual model & anchor timestamp
const waitFirstEvents = [
  {seq:1, at:1000, run_id:'run-1', act:'user', text:'hello'},
  {seq:2, at:1001, run_id:'run-1', act:'model_request_sent', role:'executor', requestId:'rq1', attempt:1, modelName:'models/gemini-4-neon'},
];
const sFirst = presentRunStatus({ runtime: { run_id: 'run-1', active: true, state: 'running' }, events: waitFirstEvents, runtimeReadFailed: false, awaitingApproval: false });
assert.equal(sFirst.kind, 'running');
assert.equal(sFirst.label, '等待首段响应');
assert.equal(sFirst.modelName, 'models/gemini-4-neon');
assert.equal(sFirst.startedAtMs, 1001000);
assert.equal(formatStatusSummary(sFirst, 12, tZh), '等待首段响应 · models/gemini-4-neon · 12 秒');

// 2) Mid-stream interrupt -> retry attempt 2 sent -> both ComposerRunStatus and AgentWaitingPresence stay aligned
const retrySentEvents = [
  ...waitFirstEvents,
  {seq:3, at:1010, run_id:'run-1', act:'provider_recovery', role:'executor', requestId:'rq1', state:'waiting', errorKind:'incomplete_stream', modelName:'models/gemini-4-neon', attempt:1},
  {seq:4, at:1012, run_id:'run-1', act:'model_request_sent', role:'executor', requestId:'rq1', attempt:2, modelName:'models/gemini-4-neon'},
];
const sRetry = presentRunStatus({ runtime: { run_id: 'run-1', active: true, state: 'running' }, events: retrySentEvents, runtimeReadFailed: false, awaitingApproval: false });
const backoff = presentRunStatus({runtime:{run_id:'run-1', active:true, state:'running'}, events:retrySentEvents.slice(0,-1)});
assert.equal(backoff.label, '输出中断 · 正在重试');
assert.equal(backoff.startedAtMs, 1010000);
assert.equal(sRetry.kind, 'running');
assert.equal(sRetry.label, '等待首段响应');
assert.equal(sRetry.attempt, 2);
assert.equal(sRetry.startedAtMs, 1012000);
assert.equal(formatStatusSummary(sRetry, 25, tZh), '等待首段响应 · 第 2 次 · models/gemini-4-neon · 25 秒');

const waitPresence = deriveWaitingState({
  events: retrySentEvents,
  items: project(retrySentEvents),
  active: true,
  runId: 'run-1',
  runStatus: 'running',
  hasOutcome: false,
});
assert.ok(waitPresence, 'AgentWaitingPresence reappears when retry attempt has been sent');
assert.equal(waitPresence.phase, 'waiting_model');
assert.equal(waitPresence.modelLabel, 'models/gemini-4-neon');
assert.equal(waitPresence.attempt, 2);
assert.equal(waitPresence.startedAt, 1012000);

// 3) Paused on provider_unavailable displays paused + model + total attempts
const pausedEvents = [
  ...retrySentEvents,
  {seq:5, at:1060, run_id:'run-1', act:'provider_recovery', role:'executor', requestId:'rq1', state:'exhausted', errorKind:'network', modelName:'models/gemini-4-neon', attempt:4},
  {seq:6, at:1060, run_id:'run-1', act:'provider_unavailable', role:'executor', requestId:'rq1', errorKind:'network', modelName:'models/gemini-4-neon', attempt:4},
  {seq:7, at:1060, run_id:'run-1', act:'end', role:'executor', status:'paused'},
];
const sPaused = presentRunStatus({
  runtime: { run_id: 'run-1', active: false, state: 'paused' },
  end: pausedEvents.at(-1),
  events: pausedEvents,
  runtimeReadFailed: false,
  awaitingApproval: false,
});
assert.equal(sPaused.kind, 'failed');
assert.equal(sPaused.label, '已暂停 · 模型服务暂不可用');
assert.equal(formatStatusSummary(sPaused, undefined, tZh), '已暂停 · 模型服务暂不可用 · 共 4 次 · models/gemini-4-neon');

// 4) Finalized formal reply before `end` lands must NOT resurrect continuing waiting/optical eye
const finalizedReplyEvents = [
  {seq:1, at:2000, run_id:'run-2', act:'user', text:'总结一下'},
  {seq:2, at:2001, run_id:'run-2', act:'model_request_sent', role:'executor', requestId:'rq2', attempt:1, modelName:'models/gemini-4-neon'},
  {seq:3, at:2003, run_id:'run-2', act:'say', role:'executor', text:'这是正式总结正文，已经完整输出。'},
];
assert.equal(
  deriveWaitingState({
    events: finalizedReplyEvents,
    items: project(finalizedReplyEvents),
    active: true,
    runId: 'run-2',
    runStatus: 'running',
    hasOutcome: false,
  }),
  null,
  'Finalized formal reply before end event must not emit continuing waiting state',
);
const preludeEvents = [
  {seq:1, at:2000, run_id:'run-3', act:'user', text:'查文件'},
  {seq:2, at:2001, run_id:'run-3', act:'say', role:'executor', toolPrelude:true, text:'我先查看代码。'},
];
assert.equal(
  deriveWaitingState({
    events: preludeEvents,
    items: project(preludeEvents),
    active: true,
    runId: 'run-3',
    runStatus: 'running',
    hasOutcome: false,
  })?.phase,
  'continuing',
  'Tool prelude message before tool call still keeps continuing waiting state',
);

// 5) ProviderError immediately following provider_recovery(failed) is deduplicated and quota 403 maps cleanly
const quotaFailEvents = [
  {seq:1, at:3000, run_id:'run-q', act:'user', text:'继续写报告'},
  {seq:2, at:3001, run_id:'run-q', act:'model_request_sent', role:'executor', requestId:'rqq', attempt:1, modelName:'claude-fable-5-2'},
  {seq:3, at:3002, run_id:'run-q', act:'provider_recovery', role:'executor', state:'failed', requestId:'rqq', attempt:1, errorKind:'auth', httpStatus:403, detail:'insufficient_user_quota: Not enough quota'},
  {seq:4, at:3003, run_id:'run-q', act:'error', error:'ProviderError: 模型接口 HTTP 403（insufficient_user_quota: Not enough quota）'},
  {seq:5, at:3004, run_id:'run-q', act:'end', status:'error', why:'模型接口 HTTP 403'},
];
const quotaItems = project(quotaFailEvents);
assert.equal(quotaItems.filter(it => it.kind === 'error').length, 0, 'Duplicate ProviderError box should be suppressed when provider_recovery already covered it');
const quotaRec = quotaItems.find(it => it.event.act === 'provider_recovery');
assert.ok(quotaRec, 'Expected structured provider_recovery card');
assert.equal(quotaRec.text, '模型余额或配额不足');

// 6) Attachment-only user event (empty text + attachments) must still project into the timeline
const attOnlyEvents = [
  {seq:1, at:4000, run_id:'run-att', act:'user', text:'', attachments:[{id:'a1', name:'粘贴文档.md', mime:'text/markdown', bytes:2400}]},
  {seq:2, at:4001, run_id:'run-att', act:'say', role:'executor', roleSummary:true, text:'已收到文档。'},
];
const attOnlyItems = project(attOnlyEvents);
const attUser = attOnlyItems.find(it => it.role === 'user');
assert.ok(attUser, 'Attachment-only user message must not be dropped by timeline projection');
assert.equal(attUser.text, '');
assert.equal(attUser.event.attachments?.[0]?.name, '粘贴文档.md');

// 7) model_output_continued across turns (e.g. Grok incomplete_stream confirmation or length continuation)
// must merge in-place into ONE final reply instead of rendering both turn 8 draft and turn 9 say.
const contConfirmEvents = [
  {seq:1, at:5000, run_id:'run-cont1', act:'user', text:'实测一下'},
  {seq:2, at:5001, run_id:'run-cont1', act:'agent_thought_chunk', role:'executor', turn:8, text:'已获取结果'},
  {seq:3, at:5002, run_id:'run-cont1', act:'agent_message_chunk', role:'executor', turn:8, text:'「跨会话实测」这条独立分支已经跑完。'},
  {seq:4, at:5060, run_id:'run-cont1', act:'llm', role:'executor', turn:8, reasoning:'已获取结果'},
  {seq:5, at:5060, run_id:'run-cont1', act:'model_output_continued', role:'executor', turn:8, chars:18, reason:'incomplete_stream'},
  {seq:6, at:5065, run_id:'run-cont1', act:'agent_thought_chunk', role:'executor', turn:9, text:'正在核对上一段正文是否完整。'},
  {seq:7, at:5070, run_id:'run-cont1', act:'say', role:'executor', turn:9, roleSummary:true, t:'16:49:54', model:'grok-4.7', text:'「跨会话实测」这条独立分支已经跑完。'},
  {seq:8, at:5070, run_id:'run-cont1', act:'end', status:'success'},
];
const contConfirmItems = project(contConfirmEvents);
const contConfirmReplies = contConfirmItems.filter(it => it.kind === 'message' && it.role !== 'user');
assert.equal(contConfirmReplies.length, 1, 'Incomplete-stream confirmation must render a single merged reply');
assert.equal(contConfirmReplies[0].text, '「跨会话实测」这条独立分支已经跑完。');
assert.equal(contConfirmReplies[0].streaming, false);
assert.equal(contConfirmReplies[0].roleSummary, true);
assert.equal(contConfirmReplies[0].event.t, '16:49:54');
assert.equal(contConfirmReplies[0].id, project(contConfirmEvents.slice(0, 3)).find(it => it.kind === 'message' && it.role !== 'user').id,
  'Finalized continuation reply preserves original streamed item id for zero-jump settling');

// 7b) Length/incomplete continuation where turn 9 streams additional chunks
const contTailEvents = [
  {seq:1, at:5100, run_id:'run-cont2', act:'agent_message_chunk', role:'executor', turn:1, text:'第一部分正文'},
  {seq:2, at:5105, run_id:'run-cont2', act:'model_output_continued', role:'executor', turn:1, chars:6, reason:'length'},
  {seq:3, at:5106, run_id:'run-cont2', act:'agent_thought_chunk', role:'executor', turn:2, text:'接着补完后半段'},
  {seq:4, at:5107, run_id:'run-cont2', act:'agent_message_chunk', role:'executor', turn:2, text:'以及第二部分结尾。'},
  {seq:5, at:5108, run_id:'run-cont2', act:'say', role:'executor', turn:2, roleSummary:true, text:'第一部分正文以及第二部分结尾。'},
];
const contTailReplies = project(contTailEvents).filter(it => it.kind === 'message');
assert.equal(contTailReplies.length, 1, 'Multi-turn continued stream must collapse into one canonical reply');
assert.equal(contTailReplies[0].text, '第一部分正文以及第二部分结尾。');
assert.equal(contTailReplies[0].streaming, false);

// 7c) Continuation interrupted by a tool call before final say removes stale pre-tool draft and keeps final say after tool
const contToolEvents = [
  {seq:1, at:5200, run_id:'run-cont3', act:'agent_message_chunk', role:'executor', turn:1, text:'先说一半'},
  {seq:2, at:5201, run_id:'run-cont3', act:'model_output_continued', role:'executor', turn:1, chars:4, reason:'incomplete_stream'},
  {seq:3, at:5202, run_id:'run-cont3', act:'action', role:'executor', turn:2, action_id:'act-cont', tool:'inspect_code', state:'completed', summary:'核对文件'},
  {seq:4, at:5203, run_id:'run-cont3', act:'say', role:'executor', turn:3, roleSummary:true, text:'先说一半，核对后完整结论如下。'},
];
const contToolItems = project(contToolEvents);
const contToolReplies = contToolItems.filter(it => it.kind === 'message');
assert.equal(contToolReplies.length, 1);
assert.equal(contToolReplies[0].text, '先说一半，核对后完整结论如下。');
assert.ok(contToolItems.indexOf(contToolReplies[0]) > contToolItems.findIndex(it => it.event.action_id === 'act-cont'),
  'Final say after intervening tool call must stay ordered after the tool');

// 7d) Continuation ended without say still preserves partial text as non-streaming
const contAbortedItems = project([
  {seq:1, at:5300, run_id:'run-cont4', act:'agent_message_chunk', role:'executor', turn:1, text:'截断前内容'},
  {seq:2, at:5301, run_id:'run-cont4', act:'model_output_continued', role:'executor', turn:1, chars:5, reason:'length'},
  {seq:3, at:5302, run_id:'run-cont4', act:'end', status:'budget'},
]);
assert.equal(contAbortedItems.length, 1);
assert.equal(contAbortedItems[0].text, '截断前内容');
assert.equal(contAbortedItems[0].streaming, false);

console.log('Stage-aware recovery projection, ComposerRunStatus, and AgentWaitingPresence checks passed.');
