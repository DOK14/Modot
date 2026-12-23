const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {transformSync}=require('../desktop/renderer-v2/node_modules/esbuild');
const source=fs.readFileSync(path.join(__dirname,'../desktop/renderer-v2/src/resourceOpeners.ts'),'utf8');
const moduleBox={exports:{}};
vm.runInNewContext(transformSync(source,{loader:'ts',format:'cjs'}).code,{module:moduleBox,exports:moduleBox.exports,URL});
const {parseResourceLink:parse,resourceOpeners,registerResourceOpener}=moduleBox.exports;

assert.equal(parse('https://example.com/release/video.mp4')?.kind,'web');
assert.equal(parse('https://example.com/blob/main/file.ts#L9')?.kind,'web');
assert.equal(parse('http://example.com/')?.kind,'web');
assert.equal(parse('mailto:hello@example.com')?.kind,'mail');
assert.equal(parse('file:///C:/Project/hello%20world.ts#L42')?.path,'C:/Project/hello world.ts');
assert.equal(parse('file:///C:/Project/hello%20world.ts#L42')?.line,42);
assert.equal(parse('README.md:15')?.line,15);
assert.equal(parse('C:/demo/readme.md:20:3')?.line,20);
assert.equal(parse('./docs/指南.md#L12')?.path,'./docs/指南.md');
for(const value of ['javascript:alert(1)','data:text/html,a','https://person:secret@example.com/',
  'file://another-host/share/file.md','//other-host/a.md','#heading','../%00.txt']){
  assert.equal(parse(value),undefined,value);
}

let received;
const file={...parse('./footage.mp4'),conversationId:'thread',label:'足迹',
  file:{conversationId:'thread',resourceId:'root',path:'footage.mp4',scopeRevision:'rev',revision:'',mode:'binary',mimeType:'video/mp4'}};
const web={...parse('https://example.com/footage.mp4'),conversationId:'thread',label:'网页'};
const unregister=registerResourceOpener({
  id:'fixture-video',label:'在视频工作间打开',
  accepts:target=>target.kind==='file'&&target.file?.mimeType==='video/mp4',
  open:target=>{received=target.file;},
});
assert.equal(resourceOpeners(web,[]).length,0);
assert.equal(resourceOpeners({...file,file:undefined},[]).length,0);
const removeUnscoped=registerResourceOpener({id:'fixture-file',label:'打开文件',accepts:target=>target.kind==='file',open:()=>{}});
assert.equal(resourceOpeners({...file,file:undefined},[]).length,0);
removeUnscoped();
const actions=resourceOpeners(file,[]);
assert.equal(actions.length,1);
actions[0].open(file);
assert.equal(received.resourceId,'root');
assert.equal(received.path,'footage.mp4');
unregister();
assert.equal(resourceOpeners(file,[]).length,0);

const replySource=fs.readFileSync(path.join(__dirname,'../desktop/renderer-v2/src/replyFiles.ts'),'utf8');
const replyBox={exports:{}};
const req=(id)=>{
  if(id==='./resourceOpeners')return moduleBox.exports;
  if(id==='./editorSnippets')return {documentLanguage:p=>/\.ts$/i.test(p)?'typescript':'plaintext'};
  throw Error('Unexpected import '+id);
};
vm.runInNewContext(transformSync(replySource,{loader:'ts',format:'cjs'}).code,{module:replyBox,exports:replyBox.exports,require:req,URL});
const {indexReplyFiles,replyFileHref}=replyBox.exports;
const emptyFiles=indexReplyFiles([]);
for(const valid of [
  'EndfieldKatsu-0.5.0-zh-en-win-x64.zip',
  'EndfieldKatsu-0.5.0-zh-en-win-x64.zip.sha256',
  'part1.rar',
  'backup.7z',
  'C:\\Program Files\\7-Zip\\7z.exe',
  'C:\\Program Files (x86)\\Tool\\demo.zip',
  'D:\\Downloads\\EndfieldKatsu',
  'D:\\Downloads\\作品 (最终版)\\',
]){
  assert.ok(replyFileHref(valid,emptyFiles,true),`Expected link for ${valid}`);
}
assert.ok(replyFileHref('/Users/alice/Downloads/EndfieldKatsu',emptyFiles,true),'Expected POSIX user dir in inline code');
for(const invalid of [
  'v1.1.16',
  '0.5.0',
  '127.0.0.1',
  'foo/bar',
  '/api/v2/workroom/linked-file',
  '7z x part1.rar',
  'C:\\tools\\7z.exe -o D:\\out',
  'user@example.com',
  'example.com/archive.zip',
]){
  assert.equal(replyFileHref(invalid,emptyFiles,true),undefined,`Did not expect link for ${invalid}`);
}

(async()=>{
  const os=require('node:os');
  const linkedFileActions=require('../desktop/linked-file-actions.cjs');
  const tmp=fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(),'linked-actions-')));
  const subDir=path.join(tmp,'EndfieldKatsu');
  fs.mkdirSync(subDir);
  const zipPath=path.join(subDir,'demo.zip');
  fs.writeFileSync(zipPath,'PK\x03\x04demo');
  const exePath=path.join(subDir,'tool.exe');
  fs.writeFileSync(exePath,'MZdemo');
  const events=[];
  const act=linkedFileActions({
    request:async({path:urlPath})=>{
      const q=new URLSearchParams(urlPath.split('?')[1]);
      const p=q.get('path');
      if(p===subDir)return {status:200,body:{absolutePath:subDir,defaultOpen:true,mode:'directory'}};
      if(p===zipPath)return {status:200,body:{absolutePath:zipPath,defaultOpen:true,mode:'binary'}};
      if(p===exePath)return {status:200,body:{absolutePath:exePath,defaultOpen:false,mode:'binary'}};
      return {status:404,body:{error:'not found'}};
    },
    getWindow:()=>null,
    dialog:{},
    shell:{
      showItemInFolder:p=>events.push(['reveal',p]),
      openPath:async p=>{events.push(['open',p]);return '';},
    },
    externalEditor:{pick:async()=>null,open:async()=>({})},
    dataRoot:tmp,
  });
  const base={conversationId:'c1',resourceId:'local',scopeRevision:'local'};
  await act({...base,action:'reveal',path:zipPath,absolutePath:zipPath});
  await act({...base,action:'open',path:zipPath,absolutePath:zipPath});
  await act({...base,action:'reveal',path:exePath,absolutePath:exePath});
  await assert.rejects(()=>act({...base,action:'open',path:exePath,absolutePath:exePath}),/选择打开应用/);
  await act({...base,action:'open',path:subDir,absolutePath:subDir});
  await act({...base,action:'reveal',path:subDir,absolutePath:subDir});
  await assert.rejects(()=>act({...base,action:'save',path:subDir,absolutePath:subDir}),/普通文件|不支持/);
  await assert.rejects(()=>act({...base,action:'choose',path:subDir,absolutePath:subDir}),/普通文件|不支持/);
  assert.deepEqual(events,[
    ['reveal',zipPath],
    ['open',zipPath],
    ['reveal',exePath],
    ['open',subDir],
    ['reveal',subDir],
  ]);
  fs.rmSync(tmp,{recursive:true,force:true});
  console.log('Resource links distinguish web and scoped files, and a registered media opener receives the resolved resource.');
})().catch(error=>{console.error(error);process.exitCode=1;});
