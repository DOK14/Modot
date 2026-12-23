const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const root = path.resolve(__dirname, '..');
const source = path.join(root, 'desktop/renderer-v2/src');
const fromRenderer = Module.createRequire(path.join(source, 'main.tsx'));
const {buildSync} = fromRenderer('esbuild');
const React = fromRenderer('react');
const {renderToStaticMarkup} = fromRenderer('react-dom/server');
let query = {};
let request = () => {throw Error('Static presentation checks must not request backend');};
class APIError extends Error {
  constructor(status, code, message) { super(message); this.status = status; this.code = code; }
}
function load(name) {
  const filename = path.join(source, name);
  const result = buildSync({entryPoints: [filename], bundle: true, platform: 'node', format: 'cjs', write: false,
    jsx: 'automatic', loader: {'.css': 'empty'}, external: ['react', 'react/jsx-runtime', '@tanstack/react-query', './client', './useSourceSyntax', './UiLanguage']});
  const box = new Module(filename, module);
  box.filename = filename;
  box.paths = Module._nodeModulePaths(source);
  box.require = name => name === '@tanstack/react-query' ? {useQuery: options => typeof query === 'function' ? query(options) : query}
    : name === './client' ? {APIError, api: (...args) => request(...args), queryString: encodeURIComponent}
    : name === './UiLanguage' ? displayLanguage
    : name === './useSourceSyntax' ? {MAX_SYNTAX_CHARS:0}
    : fromRenderer(name);
  box._compile(result.outputFiles[0].text, filename);
  return box.exports;
}
// Static rendering cannot load the language setting through the Electron bridge.
const {translator} = load('uiMessages.ts');
const chinese = {locale: 'zh-CN', t: translator('zh-CN')};
const displayLanguage = {useUiLanguage: () => chinese};
const cases = JSON.parse(fs.readFileSync(path.join(root, '.scratch/l0-frontend-adaptation/fixtures/progress.json'), 'utf8'));
const fixture = name => structuredClone(cases.find(row => row.name === name).data);
const {valid} = load('validate.ts');
const {presentRun, roleStatus} = load('runPresentation.ts');
const {RoleHeartbeat} = load('RoleHeartbeat.tsx');
const {StageProgress} = load('StageProgress.tsx');
const {CompletionSummary} = load('CompletionSummary.tsx');
const {ExecutionControl} = load('ExecutionControl.tsx');
const render = (component, props) => renderToStaticMarkup(React.createElement(component, props));
let count = 0;
const check = (name, fn) => {fn(); count++; console.log('PASS ' + name);};
check('all synthetic input cases satisfy the existing progress protocol', () => {
  for (const row of cases) assert.equal(valid('StageOverview', row.data), true, row.name);
});
check('reliable L0 collapses only roles with explicit same-run disabled evidence', () => {
  const view = presentRun(fixture('l0'));
  assert.equal(view.state, 'ready');
  assert.deepEqual(view.roles.map(([role]) => role), ['executor']);
  assert.deepEqual(view.inactive.map(([role]) => role), ['planner', 'reviewer']);
});
check('legacy three-role and missing-crew records retain their roles', () => {
  for (const name of ['legacy-multiple', 'legacy-missing-crew'])
    assert.deepEqual(presentRun(fixture(name)).roles.map(([role]) => role), ['planner', 'executor', 'reviewer']);
});
check('missing sources, contradictory attempts and wrong source identity remain visible', () => {
  assert.ok(presentRun(fixture('missing-role-source')).roles.some(([role]) => role === 'planner'));
  assert.ok(presentRun(fixture('conflicting-role')).roles.some(([role]) => role === 'reviewer'));
  const data = fixture('l0'); data.run.roles.planner.source.runId = 'other-run';
  assert.ok(presentRun(data).roles.some(([role]) => role === 'planner'));
  data.run.roles.planner.source.runId = data.run.id; data.run.roles.planner.source.role = 'reviewer';
  assert.ok(presentRun(data).roles.some(([role]) => role === 'planner'));
});
check('unknown role and unknown status have visible conservative presentation', () => {
  const data = fixture('unknown-role-state');
  assert.ok(presentRun(data).roles.some(([role]) => role === 'auditor'));
  assert.equal(roleStatus('auditor', data.run.roles.auditor, data.runtime).label, '状态待核对');
});
check('new conversation, loading, disconnect and missing current facts have distinct states', () => {
  assert.equal(presentRun(undefined, {empty: true}).state, 'idle');
  assert.equal(presentRun(undefined, {loading: true}).state, 'loading');
  assert.equal(presentRun(fixture('l0'), {error: true}).state, 'disconnected');
  assert.equal(presentRun(fixture('catching-up')).state, 'pending');
  assert.equal(presentRun(fixture('wrong-run')).state, 'unknown');
});
check('heartbeat verifies both runtime identities before exposing current results', () => {
  const data = fixture('l0'); query = {data, isPending: false};
  const html = render(RoleHeartbeat, {conversationId: 'a', runtime: {...data.runtime, run_id: 'new-run'}, summaryRole: 'executor', summaryRunId: data.run.id});
  assert.match(html, /当前轮进展待核对/);
  assert.doesNotMatch(html, /执行已结束|收尾显示中|业务检查失败/);
});
check('disconnect is not overwritten by stale animation or approval props', () => {
  const data = fixture('l0'); query = {data, error: Error('offline'), isPending: false};
  const html = render(RoleHeartbeat, {conversationId: 'a', runtime: data.runtime, summaryRole: 'executor', summaryRunId: data.run.id, awaitingApproval: true});
  assert.match(html, /进展连接中断/); assert.doesNotMatch(html, /收尾显示中|等待安全批准|执行已结束/);
});
check('stop confirmation remains authoritative during summary display', () => {
  const data = fixture('stopping'); query = {data, isPending: false};
  const html = render(RoleHeartbeat, {conversationId: 'a', runtime: data.runtime, summaryRole: 'executor', summaryRunId: data.run.id, awaitingApproval: true});
  assert.match(html, /data-state="stopping"/); assert.doesNotMatch(html, /收尾显示中|等待安全批准/);
});
check('a recorded native end is available before progress refresh, pinned to the current run', () => {
  const data = fixture('l0');
  const runtime = {...data.runtime, active:true};
  query = {data, isPending:false};
  const nativeEnd = {seq:1, act:'end', run_id:runtime.run_id, status:'failed'};
  assert.match(render(RoleHeartbeat, {conversationId:'a',runtime,nativeEnd}), /data-run-outcome="failed".*未成功结束/);
  assert.doesNotMatch(render(RoleHeartbeat, {conversationId:'a',runtime,nativeEnd:{...nativeEnd,run_id:'old'}}), /data-run-outcome/);
});
check('L0 without delegated tools still exposes details and a round-level evidence button', () => {
  const data = fixture('l0'); data.isDelegated = false; data.run.actionCount = 0;
  query = {data, isPending: false}; const html = render(StageProgress, {conversationId: 'a', onInspect: () => {}});
  assert.match(html, /查看本轮证据/); assert.match(html, /查看未启用角色/);
  assert.match(html, /业务检查失败/);
});
check('inactive runtime never paints a role record as still running', () => {
  const data = fixture('l0'); data.run.roles.executor.state = 'running';
  assert.deepEqual(roleStatus('executor', data.run.roles.executor, data.runtime), {state: 'unknown', label: '待核对'});
});
check('separate runtime refreshes are reconciled before painting live role state', () => {
  const data = fixture('l0');
  const view = presentRun(data, {requireCurrentRuntime: true, currentRuntime: {...data.runtime, active: true, state: 'running'}});
  assert.equal(view.state, 'pending');
});
if (process.argv.includes('--complete')) {
  check('missing completion and missing check summary remain explicit', () => {
    assert.match(render(CompletionSummary, {}), /尚未提供交付状态/);
    const data = fixture('l0').completion; delete data.checkSummary;
    assert.match(render(CompletionSummary, {data}), /尚无检查摘要/);
  });
  check('unknown gaps, overflow and failed check facts remain visible without inferred acceptance', () => {
    const data = fixture('l0').completion;
    data.pending.push(...Array.from({length: 4}, (_, i) => ({kind: 'future-gap', id: '' + i, role: 'auditor', state: 'unknown', text: '未知缺口' + i})));
    const html = render(CompletionSummary, {data, compact: true});
    assert.match(html, /本轮已结束 · 有失败或未确认检查/); assert.match(html, /业务检查失败/);
    assert.match(html, /未知缺口3/); assert.match(html, /查看其余 2 项/); assert.doesNotMatch(html, /验收通过/);
  });
  check('native completion displays the three facts independently and retains pending details', () => {
    const data = fixture('l0').completion;
    data.facts = {run: '本轮已结束', checks: '交付检查 · 1 项通过、1 项失败', acceptance: '未配置运行内验收'};
    const html = render(CompletionSummary, {data, compact: true});
    assert.match(html, /<dt>运行状态<\/dt><dd>本轮已结束<\/dd>/);
    assert.match(html, /<dt>检查结果<\/dt><dd>交付检查 · 1 项通过、1 项失败<\/dd>/);
    assert.match(html, /<dt>需求验收<\/dt><dd>未配置运行内验收<\/dd>/);
    assert.match(html, /业务检查失败/);
  });
  check('recorded configuration is never taken from editable next settings', () => {
    const view = JSON.parse(fs.readFileSync(path.join(root, '.scratch/l0-frontend-adaptation/fixtures/execution.json'), 'utf8'));
    const html = render(ExecutionControl, {view, initial: view.next, disabled: false, onSave: async value => value});
    assert.match(html, /已记录运行配置/); assert.match(html, /0 表示不限/); assert.match(html, /13 轮.*27 次/);
    delete view.current.config;
    assert.match(render(ExecutionControl, {view, initial: view.next, disabled: false, onSave: async value => value}), /未提供运行配置/);
  });
  check('supported gap kinds offer a lookup using the reported ID', () => {
    const id = 'a'.repeat(32);
    const data = {...fixture('l0').completion, pending:[
      {kind:'check',id,role:'executor',state:'unknown',text:'原检查'},
      {kind:'check',id:'acceptance',role:'executor',state:'unknown',text:'验收缺项'},
      {kind:'requirement',id,role:'executor',state:'unknown',text:'验收项'},
      {kind:'future-gap',id,role:'executor',state:'unknown',text:'未来类型'},
    ]};
    const html = render(CompletionSummary, {data, onInspectGap:()=>{}});
    assert.deepEqual(html.match(/aria-label="查看检查日志 · [^"]+"/g), [
      'aria-label="查看检查日志 · 原检查"',
    ]);
    assert.match(html, /aria-label="查看原始证据 · 验收项"/);
    assert.doesNotMatch(html, /aria-label="查看原始证据 · 未来类型"/);
  });
}

async function verifyCheckEvidence() {
  const {findCheckEvidence, matchesCheckEvidence, readRecordedCheckLog} = load('checkEvidence.ts');
  const operationId = 'a'.repeat(32);
  const source = {threadId:'conversation', sessionId:'conversation', runId:'run', actionId:'original-action'};
  const operation = {id:operationId, operation:'check', source, beforeRevision:'original-version', workspaceId:'workspace'};
  const base = '/api/v2/conversations/threads/conversation/code-operations';
  const {signal} = new AbortController();
  const reads = [];
  request = async url => {
    reads.push(url);
    if (url === base) return {operations:[], hasMore:true, nextBefore:30};
    assert.equal(url,base+'?before=30');
    return {operations:[operation], hasMore:false, nextBefore:null};
  };
  const reference = await findCheckEvidence('conversation','run',operationId,signal);
  for (const [owner, runId, id] of [['conversation','other-run',operationId], ['other-conversation','run',operationId], ['conversation','run','b'.repeat(32)]]) {
    request = async () => ({operations:[operation], hasMore:false, nextBefore:null});
    assert.equal(await findCheckEvidence(owner,runId,id,signal),null);
  }
  const action = {id:source.actionId, conversationId:source.threadId, runId:source.runId, tool:'run_project_check', identityKind:'action', impact:{operationId}};
  check('check lookup follows pagination and verifies the exact operation, conversation, run and action', () => {
    assert.deepEqual(reads,[base,base+'?before=30']);
    assert.deepEqual(reference,{actionId:source.actionId,revision:operation.beforeRevision,workspaceId:operation.workspaceId});
    const matches = value => matchesCheckEvidence(value,source.threadId,source.runId,operationId,source.actionId);
    assert.equal(matches(action),true);
    assert.equal(matches({...action,runId:'different-run'}),false);
    assert.equal(matches({...action,tool:'read_check_output'}),false);
    assert.equal(matches({...action,impact:{operationId:'b'.repeat(32)}}),false);
  });

  const evidenceRevision = 'recorded-action-version';
  const proof = {...action, state:'completed', evidenceRevision, impact:{operationId, process:{id:'process'}}, review:{restricted:false}};
  const process = {id:'process', kind:'check', workspaceId:operation.workspaceId, conversationId:source.threadId,
    operationId, source, revision:operation.beforeRevision};
  const args = {conversationId:source.threadId, runId:source.runId, operationId, target:reference, evidenceRevision, after:4000, signal};
  const details = '/api/v2/conversations/threads/conversation/evidence/original-action?fileOffset=0';
  const log = base + '/' + operationId + '/output?after=4000';
  const pages = [];
  request = async url => {
    pages.push(url);
    if (url === details) return proof;
    assert.equal(url,log);
    return {process, text:'retained log page', next:4030, hasMore:false};
  };
  const page = await readRecordedCheckLog(args);
  request = async url => {
    if (url === details) return proof;
    assert.equal(url,log+'&evidenceRevision='+evidenceRevision);
    return {process,text:'pinned page',next:4011,hasMore:false};
  };
  assert.equal((await readRecordedCheckLog({...args,pinRevision:true})).text,'pinned page');
  const revoked = {...proof,review:{restricted:true}};
  request = async url => {
    assert.equal(url,details,'denial must stop before a log read');
    return revoked;
  };
  await assert.rejects(() => readRecordedCheckLog(args),{code:'resource_denied'});
  let allowed = true;
  request = async url => {
    if (url === details) return allowed ? proof : revoked;
    allowed = false;
    return {process, text:'revoked log page', next:4030, hasMore:false};
  };
  await assert.rejects(() => readRecordedCheckLog(args),{code:'resource_denied'});
  request = async url => url === details ? proof : {process:{...process,revision:'wrong-version'}, text:'other version', next:4030};
  await assert.rejects(() => readRecordedCheckLog(args),{code:'wrong_source'});
  check('recorded check pages stay bound to the original process and push no text after a read grant is revoked', () => {
    assert.deepEqual(pages,[details,log,details]);
    assert.equal(page.text,'retained log page');
    assert.equal(page.evidenceRevision,evidenceRevision);
  });
}

const replayArg = process.argv.indexOf('--replay');
if (replayArg !== -1) {
  const replays = JSON.parse(fs.readFileSync(process.argv[replayArg + 1], 'utf8'));
  for (const {name, data, facts} of replays) {
    check('recorded progress renders in both app surfaces for ' + name, () => {
      assert.equal(valid('StageOverview', data), true);
      query = {data, isPending: false};
      for (const html of [
        render(StageProgress, {conversationId: 'a', onInspect: () => {}}),
        render(RoleHeartbeat, {conversationId: 'a', runtime: data.runtime}),
      ]) {
        for (const [label, value] of [['运行状态', facts.run], ['检查结果', facts.checks], ['需求验收', facts.acceptance]]) {
          assert.ok(html.includes('<dt>' + label + '</dt><dd>' + value + '</dd>'), label);
        }
      }
    });
  }
}

const complete = process.argv.includes('--complete');
if (complete) verifyContextPresentation();
(complete ? verifyCheckEvidence() : Promise.resolve()).then(() => {
  console.log(JSON.stringify({passed:count, mode:complete?'01-04,07-08':'01-02', externalModelCalls:0}));
}).catch(error=>{console.error(error);process.exitCode=1;});

function verifyContextPresentation() {
  const {ContextInspection} = load('ContextInspection.tsx');
  const {ContextResultEvidence} = load('ContextResultEvidence.tsx');
  const model = {name:'recorded model',endpoint:'http://127.0.0.1',source:'fixture'};
  const prefs = {effective:{facts:false},sources:{},layers:[],revision:'old-preferences',notice:''};
  const result = {name:'inspect_code',status:'clipped',version:'retained-page-version',actionId:'recorded-action'};
  const snapshot = {id:'request-id',runId:'run-id',role:'executor',at:20,state:'prepared',model,
    requestVersion:'full-request-version',systemVersion:'full-system-version',messageCount:3,preferences:prefs,
    sources:[{name:'old rules',status:'future_status',version:'full-source-version',note:'recorded source note'}],
    results:[result,{name:'inspect_code',status:'failed',version:'another-page'},{...result,name:'run_shell'}]};
  const data = {snapshot,snapshots:[{id:snapshot.id,runId:snapshot.runId,role:snapshot.role,at:snapshot.at,model}],
    offset:0,hasMore:false,totalSnapshots:1,preferences:{...prefs,effective:{facts:true},revision:'current-preferences'},
    authority:{},managementNotice:''};
  check('old context snapshots distinguish prepared requests, source versions, unclassified states and historical preferences', () => {
    assert.equal(valid('ContextView',data),true);
    query = {data};
    const html = render(ContextInspection,{conversationId:'thread',forceOpen:true});
    assert.match(html,/已构建请求。送达暂无可核对记录。/);
    assert.match(html,/full-request-version/);
    assert.match(html,/full-source-version/);
    assert.match(html,/无法核对.*future_status/);
    assert.match(html,/保留节选/);
    assert.match(html,/保留失败回执/);
    assert.match(html,/<strong>会话事实区头部<\/strong> · 关闭/);
    assert.match(html,/<code>old-preferences<\/code>/);
    assert.doesNotMatch(html,/current-preferences|已发送请求|模型已理解/);
    assert.equal((html.match(/查看原动作回执/g)||[]).length,1);
  });
  check('context evidence hides a cached body if scope, identity, retention or evidence version is unverified', () => {
    const proof = {id:result.actionId,identityKind:'action',runId:'earlier-run',conversationId:'thread',
      tool:result.name,input:{resource_id:'allowed-resource'},review:{restricted:false},evidenceRevision:'action-version'};
    const output = {text:'retained page body',next:4000,hasMore:true,complete:true,bytes:6000,evidenceRevision:proof.evidenceRevision};
    const html = (action,page,enabled) => {
      query = options => {
        if (options.queryKey[0] === 'context-result-review') return {data:action};
        assert.equal(options.enabled,enabled);
        return {data:page};
      };
      return render(ContextResultEvidence,{conversationId:'thread',result});
    };
    assert.match(html(proof,output,true),/retained page body.*继续查看原回执/);
    for (const [action,page,enabled,notice] of [
      [{...proof,review:{restricted:true}},output,false,/已超出当前读取范围/],
      [{...proof,conversationId:'other'},output,false,/身份或资料范围无法核对/],
      [proof,{...output,bytes:undefined},true,/正文未保留/],
      [proof,{...output,evidenceRevision:'different'},true,/版本暂时无法核对/],
    ]) {
      const markup = html(action,page,enabled);
      assert.match(markup,notice);
      assert.doesNotMatch(markup,/retained page body/);
    }
    query = {};
  });
}
