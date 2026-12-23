// Real packaged extension manager through hidden CDP; no desktop input.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const {Driver,wait}=require('./electron_cdp.cjs');
const exe=path.resolve(process.env.HARNESS_PACKAGED_EXE),out=path.resolve(process.env.HARNESS_TEST_ROOT,'ecosystem-package-'+Date.now());
const result={passed:[],realModelCalls:0,desktopInputUsed:false};let d;
(async()=>{try{
  const root=path.join(out,'owned-package');
  fs.mkdirSync(path.join(root,'.claude-plugin'),{recursive:true});
  fs.mkdirSync(path.join(root,'skills/manual'),{recursive:true});
  fs.mkdirSync(path.join(root,'hooks'),{recursive:true});
  fs.writeFileSync(path.join(root,'.claude-plugin/plugin.json'),JSON.stringify({name:'owned-extension'}));
  fs.writeFileSync(path.join(root,'skills/manual/SKILL.md'),'---\nname: manual\ndescription: owned example\ndisable-model-invocation: true\n---\nOWNED_MANUAL_SKILL_FINAL_STEP');
  fs.writeFileSync(path.join(root,'hooks/observe.py'),'print("OWNED_HOOK")');
  fs.writeFileSync(path.join(root,'hooks/hooks.json'),JSON.stringify({hooks:{PostToolUse:[{matcher:'read_file',hooks:[{type:'command',command:'python ./hooks/observe.py'}]}]}}));
  d=await new Driver({exe,out}).start();
  const preview=await d.request('/api/v2/plugins/preview',{path:root});
  assert.equal(preview.status,200,JSON.stringify(preview.body));assert.equal(preview.body.format,'claude');assert.equal(preview.body.hooks.length,1);
  const installed=await d.request('/api/v2/plugins/install',{path:root,fingerprint:preview.body.fingerprint});
  assert.equal(installed.status,200,JSON.stringify(installed.body));
  assert.equal(installed.body.skillsEnabled,false);assert.equal(installed.body.hooksEnabled,false);
  await d.click('扩展');
  await wait(()=>d.evaluate("!!document.querySelector('[aria-label=\"启用技能 owned-extension\"]')"));
  await d.evaluate("document.querySelector('[aria-label=\"启用技能 owned-extension\"]').click();true");
  await wait(()=>d.evaluate("document.querySelector('[aria-label=\"启用技能 owned-extension\"]')?.checked&&!document.querySelector('[aria-label=\"启用技能 owned-extension\"]')?.disabled"));
  await wait(()=>d.evaluate(`(()=>{const summary=Array.from(document.querySelectorAll('[data-plugin-id] summary')).find(e=>e.textContent==='技能与兼容详情');if(!summary)return false;summary.parentElement.open=true;return Array.from(summary.parentElement.querySelectorAll('button')).some(e=>e.textContent==='加入对话草稿'&&e.getClientRects().length&&!e.disabled)})()`),10000);
  await d.click('加入对话草稿');
  await wait(()=>d.evaluate("document.querySelector('#agent-composer')?.value.includes('OWNED_MANUAL_SKILL_FINAL_STEP')"));
  assert.equal((await d.request('/api/v2/conversations/threads')).body.threads.length,0);
  result.passed.push('packaged Claude manifest and nested Hook preview; default disabled');
  result.passed.push('explicit manual-only skill inserts whole draft without starting a task');
  result.ok=true;
}catch(error){result.ok=false;result.error=error.stack;result.pluginUI=await d?.evaluate("document.querySelector('[data-plugin-id]')?.outerHTML.slice(0,3500)").catch(()=>null);process.exitCode=1;}
finally{await d?.abort();fs.mkdirSync(out,{recursive:true});fs.writeFileSync(path.join(out,'result.json'),JSON.stringify(result,null,2));console.log(JSON.stringify({out,...result}));}})();
