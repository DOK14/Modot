// Real filesystem writes with an injected Windows open failure at the build seam.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
if(process.platform!=='win32')throw Error('Windows-specific build boundary test');
const root=process.env.HARNESS_TEST_ROOT;if(!root)throw Error('HARNESS_TEST_ROOT required');
const dir=fs.mkdtempSync(path.join(path.resolve(root),'package-io-test-'));
const target=path.join(dir,'Harness.exe'),other=path.join(dir,'unrelated.exe');
process.env.HARNESS_BUILD_EXE=target;
const write=fs.promises.writeFile.bind(fs.promises);let attempts=0,mode='transient';
fs.promises.writeFile=async(file,...args)=>{
  attempts++;
  if(file===other||mode==='permission'||mode==='permanent'||mode==='transient'&&attempts===1){
    const error=Error('injected Windows open failure');error.code=mode==='permission'?'EPERM':'UNKNOWN';error.syscall='open';throw error;
  }
  return write(file,...args);
};
require('../desktop/scripts/windows-package-io.cjs');
(async()=>{
  await fs.promises.writeFile(target,'COMPLETE_BUILD_BYTES');
  assert.equal(attempts,2);assert.equal(fs.readFileSync(target,'utf8'),'COMPLETE_BUILD_BYTES');
  mode='transient';attempts=0;await assert.rejects(fs.promises.writeFile(other,'UNRELATED'),{code:'UNKNOWN'});assert.equal(attempts,1);assert.equal(fs.existsSync(other),false);
  mode='permission';attempts=0;await assert.rejects(fs.promises.writeFile(target,'DENIED'),{code:'EPERM'});assert.equal(attempts,1);assert.equal(fs.readFileSync(target,'utf8'),'COMPLETE_BUILD_BYTES');
  mode='permanent';attempts=0;await assert.rejects(fs.promises.writeFile(target,'PERMANENT'),{code:'UNKNOWN'});assert.equal(attempts,7);
  assert.equal(fs.readFileSync(target,'utf8'),'COMPLETE_BUILD_BYTES');
  console.log(JSON.stringify({out:dir,passed:4,ok:true,scope:'exact fresh output, transient open, unrelated target, permission error and finite retry cap'}));
})().catch(e=>{console.error(e);process.exitCode=1;});
