// MODOT_NODE_HOVER_FILE and optional MODOT_NODE_HOVER_ROOT open a real checkout read-only.
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { Driver, wait } = require('./electron_cdp.cjs');

const desk = path.resolve(__dirname, '../desktop');
const out = fs.mkdtempSync(path.join(process.env.MODOT_LANGUAGE_CASES || os.tmpdir(), 'node-hover-'));
const fixture = path.join(out, 'fixture');
const sample = 'import path from "node:path";\nimport fs from "node:fs";\npath.join("a", "b");\nfs.statSync(".");\n';
const route = '/api/v2/plugins/applications/code-workroom/languages/typescript';
const editor = "document.querySelector('.workroom-text-editor .cm-content')?.cmTile?.root?.view";
const quote = JSON.stringify;
const checks = [];
const driver = new Driver({
  exe: process.env.HARNESS_PACKAGED_EXE || require(path.join(desk, 'node_modules/electron')),
  entry: process.env.HARNESS_PACKAGED_EXE ? undefined : desk,
  out: path.join(out, 'electron'),
  env: {
    HARNESS_DATA: path.join(out, 'data'),
    ...Object.fromEntries(['HARNESS_PYTHON', 'HARNESS_GIT', 'PYTHONPATH'].filter(k => process.env[k]).map(k => [k, process.env[k]])),
    PYTHONUTF8: '1', PYTHONDONTWRITEBYTECODE: '1',
  },
});
const js = (expr) => driver.evaluate(expr);
const page = (name, args) => driver.page.call(name, args);
async function api(url, body) {
  const r = await driver.request(url, body);
  assert.equal(r.status, 200, url);
  return r.body;
}
async function click(selector) {
  const el = 'document.querySelector(' + quote(selector) + ')';
  await wait(() => js('!!' + el + '?.getClientRects().length'), 12000);
  await js(el + '.click()');
}
async function open(name, root, file) {
  const p = await api('/api/v2/projects', { name });
  const resourceUrl = '/api/v2/projects/' + p.id + '/resources';
  const res = await api(resourceUrl, { kind: 'code', path: root });
  await api(resourceUrl + '/' + res.id + '/permission', { permission:'read', execute:false, write:false, confirm:true });
  const thread = await api('/api/v2/conversations/threads', { title:name, projectId:p.id });
  await api('/api/v2/conversations/threads/' + thread.id + '/scope', {projectId:p.id, resourceIds:[res.id]});
  await js('localStorage.setItem("workbench-v2-conversation-selected",' + quote(quote(thread.id)) + ')');
  await page('Page.reload');
  await click(".surface-navigation [aria-label='工作间']");
  const relative = path.relative(root, file).split(path.sep);
  for (let i = 1; i <= relative.length; i++) {
    await click('.file-row[title=' + quote(relative.slice(0, i).join('/')) + ']');
  }
  const size = fs.readFileSync(file, 'utf8').replace(/\r\n/g, '\n').length;
  await wait(() => js(editor + '?.state.doc.length === ' + size), 10000);
}
async function hover(call) {
  const pointExpr = '(() => { const v=' + editor + ', word=' + quote(call) + ';' +
    'const start=v.state.doc.toString().indexOf(word); if(start<0)throw Error("Call not found");' +
    'const pos=start+word.indexOf(".")+2, r=v.coordsAtPos(pos);' +
    'if(!r || !v.contentDOM.contains(document.elementFromPoint(r.left,(r.top+r.bottom)/2))) {' +
    'v.dispatch({effects:v.constructor.scrollIntoView(pos,{y:"center",x:"center"})});return null;}' +
    'return {x:r.left,y:(r.top+r.bottom)/2}; })()';
  await page('Input.dispatchMouseEvent', {type:'mouseMoved',x:5,y:10});
  const selector = "document.querySelector('.workroom-symbol-hover')";
  await wait(() => js('!' + selector), 5000);
  const point = await wait(() => js(pointExpr), 12000);
  await page('Input.dispatchMouseEvent', {type:'mouseMoved',...point});
  const tooltip = await wait(() => js('(() => {const el=' + selector +
    ';return el && {signature:el.querySelector("code")?.textContent,documentation:el.querySelector("div")?.textContent||""};})()'), 20000);
  return { signature:tooltip.signature, documentation:tooltip.documentation.slice(0,300) };
}
async function check(name, call, verify) {
  const record = {name, call, passed:false};
  try {
    record.tooltip = await hover(call);
    verify(record.tooltip);
    record.passed = true;
  } catch (err) { record.error = err.message; }
  checks.push(record);
}
function fingerprint(dir) {
  const paths = [ 'package.json', 'package-lock.json', 'npm-shrinkwrap.json', 'pnpm-lock.yaml', 'yarn.lock', 'node_modules' ];
  return paths.map(name => {
    const f = path.join(dir, name);
    if (!fs.existsSync(f)) return null;
    const st = fs.lstatSync(f);
    return st.isFile() ? createHash('sha256').update(fs.readFileSync(f)).digest('hex') : st.mtimeMs;
  });
}
function ownDeclarations(folder) {
  fs.mkdirSync(folder,{recursive:true});
  fs.writeFileSync(path.join(folder,'package.json'), JSON.stringify({name:'@types/node',version:'1.0.0',types:'index.d.ts'}));
  fs.writeFileSync(path.join(folder,'index.d.ts'),
    'declare module "node:path" {\n/** Project-only join documentation. */\nexport function join(segment: "PROJECT_JOIN"): "project-result";\n}\n' +
    'declare module "node:fs" {\n/** Project-only stat documentation. */\nexport function statSync(target: "PROJECT_STAT"): "project-stat";\n}\n');
}
async function run() {
  fs.mkdirSync(fixture);
  const synthetic = path.join(fixture, 'calls.mjs');
  fs.writeFileSync(synthetic,sample);
  const file = process.env.MODOT_NODE_HOVER_FILE ? path.resolve(process.env.MODOT_NODE_HOVER_FILE) : synthetic;
  const root = path.resolve(process.env.MODOT_NODE_HOVER_ROOT || path.dirname(file));
  const relative = path.relative(root,file);
  assert.ok(relative && !path.isAbsolute(relative) && !relative.split(path.sep).includes('..'));
  const before = fingerprint(path.dirname(file));
  const source = fs.readFileSync(file);
  await driver.start();
  const data = (await api('/api/health?full=1')).paths.data;
  const dataRelative = path.relative(out,data);
  assert.ok(dataRelative && !path.isAbsolute(dataRelative) && !dataRelative.split(path.sep).includes('..'));
  const pluginDir = path.join(data,'runs','workbench','plugins');
  const state = await api(route);
  await js('window.workbench.language(' + quote({op:'change',language:'typescript',action:'install',revision:state.revision}) + ')');
  const compilerImages = fs.readdirSync(pluginDir).filter(name => /^editor-ts-/.test(name));
  assert.equal(compilerImages.length,1);
  await page('Emulation.setDeviceMetricsOverride', {width:1250,height:830,deviceScaleFactor:1,mobile:false});
  await page('Emulation.setFocusEmulationEnabled', {enabled:true});
  await open('Node built-ins',root,file);
  await check(relative, 'path.join(', ({signature,documentation}) => {
    assert.match(signature, /\bjoin\b.*string/);
    assert.match(documentation, /join/i);
  });
  await check(relative, 'fs.statSync(', ({signature,documentation}) => {
    assert.match(signature, /\bstatSync\b.*(?:PathLike|Stats|StatSyncFn)/);
    assert.match(documentation, /stat|file/i);
  });
  assert.deepEqual(fs.readFileSync(file),source);
  assert.deepEqual(fingerprint(path.dirname(file)),before);
  checks.push({name:'Original source and dependency files preserved',passed:true});
  const project = path.join(fixture,'nested');
  fs.mkdirSync(project);
  const own = path.join(project,'calls.mjs');
  fs.writeFileSync(own,sample+'fs.readdirSync(".");\n');
  const projectTypes = path.join(project,'node_modules','@types','node');
  ownDeclarations(projectTypes);
  await open('Nested project declarations',fixture,own);
  for (const [call,marker,docs] of [['path.join(','PROJECT_JOIN','Project-only join'],['fs.statSync(','PROJECT_STAT','Project-only stat']]) {
    await check('Nested project declarations',call,({signature,documentation}) => {
      assert.ok(signature.includes(marker),signature);
      assert.ok(documentation.includes(docs),documentation);
    });
  }
  await check('A pinned project Node version defines its own API surface','fs.readdirSync(',({signature,documentation})=>{
    assert.equal(signature,'any');
    assert.equal(documentation,'');
  });
  // Only this disposable checkout changes on disk. The editor stays on its existing tab.
  const heldTypes = path.join(out,'held-node');
  fs.renameSync(projectTypes,heldTypes);
  await check('Project removed its declarations','path.join(',({signature,documentation})=>{
    assert.match(signature, /\bjoin\b.*string/);
    assert.match(documentation, /normalize/i);
  });
  fs.renameSync(heldTypes,projectTypes);
  await check('Project declarations restored without reopening','path.join(',({signature,documentation})=>{
    assert.match(signature,/PROJECT_JOIN/);
    assert.match(documentation,/Project-only/);
  });
  const ambient = path.join(out,'ambient');
  fs.mkdirSync(ambient);
  const mixed = path.join(ambient,'mixed.mjs');
  fs.writeFileSync(mixed,sample+'import { statSync as 查状态 } from "node:fs";\n查状态(".");\n');
  fs.writeFileSync(path.join(ambient,'jsconfig.json'),JSON.stringify({compilerOptions:{types:[],allowJs:true}}));
  fs.writeFileSync(path.join(ambient,'contracts.d.ts'),
    'declare module "node:path" {\n/** Locally authored path documentation. */\nexport function join(part: "LOCAL"): 123;\n}\n');
  await open('Project ambient declarations',ambient,mixed);
  await check('Locally authored module takes precedence','path.join(',({signature,documentation})=>{
    assert.match(signature,/"LOCAL"/);
    assert.match(documentation,/Locally authored/);
  });
  await check('Other explicit Node import still has fallback','fs.statSync(',({signature,documentation})=>{
    assert.match(signature,/statSync.*(?:StatSyncFn|PathLike)/);
    assert.match(documentation,/stat|file/i);
  });
  await check('Renamed ESM import','查状态(',({signature,documentation})=>{
    assert.match(signature,/StatSyncFn|PathLike|Stats/);
    assert.match(documentation,/stat|file/i);
  });
  const common = path.join(ambient,'calls.cjs');
  fs.writeFileSync(common,'const local = require("path");\nlocal.join("a","b");\n');
  await open('CommonJS built-in',ambient,common);
  await check('Bare CommonJS require','local.join(',({signature,documentation})=>{
    assert.match(signature,/\bjoin\b.*string/);
    assert.match(documentation,/normalize/i);
  });
  const forwarding = path.join(ambient,'facade.mjs');
  fs.writeFileSync(path.join(ambient,'native.mjs'),'export { default as filesystem } from "node:fs";\n');
  fs.writeFileSync(forwarding,'import { filesystem } from "./native.mjs";\nfilesystem.statSync(".");\n');
  await open('Re-exported built-in',ambient,forwarding);
  await check('Built-in through a local re-export','filesystem.statSync(',({signature,documentation})=>{
    assert.match(signature,/StatSyncFn|PathLike|Stats/);
    assert.match(documentation,/stat|file/i);
  });
  const installed = await api(route);
  await js('window.workbench.language(' + quote({op:'change',language:'typescript',action:'uninstall',revision:installed.revision}) + ')');
  await wait(() => !fs.existsSync(path.join(pluginDir,compilerImages[0])),10000);
  assert.equal((await api(route)).installed,false);
  assert.ok(fs.existsSync(path.join(projectTypes,'index.d.ts')));
  assert.deepEqual(fingerprint(path.dirname(file)),before);
  checks.push({name:'Uninstall released the managed compiler and preserved project declarations',passed:true});
}
(async () => {
  try { await run(); }
  catch (err) { checks.push({name:'setup or navigation',passed:false,error:err.stack}); }
  finally { await driver.abort(); }
  const result = { passed:checks.every(c=>c.passed), checks };
  fs.writeFileSync(path.join(out,'result.json'), JSON.stringify(result,null,2));
  console.log(path.join(out,'result.json'));
  if (!result.passed) process.exitCode = 1;
})();
