// Uses installed Vite/React/Electron, independent outputs and no backend/model calls.
const path=require('node:path'),fs=require('node:fs'),Module=require('node:module');
const {pathToFileURL}=require('node:url');const {spawnSync}=require('node:child_process');
const crypto=require('node:crypto');
const root=path.resolve(__dirname,'..'),task=path.join(root,'.scratch/l0-frontend-adaptation');
const fromRenderer=Module.createRequire(path.join(root,'desktop/renderer-v2/package.json'));
(async()=>{
  const before=process.argv.includes('--baseline'),phase=before?'before':'after';
  const source=before?JSON.parse(fs.readFileSync(path.join(task,'next-source-before.json'),'utf8')).root:root;
  const {build}=await import(pathToFileURL(fromRenderer.resolve('vite')).href);
  const output=path.join(task,'branch-dist/next-batch/fixture-'+phase);
  await build({configFile:path.join(source,'desktop/renderer-v2/vite.config.ts'),root:path.join(task,'fixtures/usability'),
    resolve:{alias:[{find:'@front',replacement:path.join(source,'desktop/renderer-v2/src')},...['react','react/jsx-runtime','react-dom/client','@tanstack/react-query'].map(name=>({find:new RegExp('^'+name+'$'),replacement:fromRenderer.resolve(name)}))]},
    build:{outDir:output,emptyOutDir:true},logLevel:'warn'});
  const files={};
  for(const directory of [path.join(source,'desktop/renderer-v2/src'),path.join(task,'fixtures/usability'),output]){
    const walk=folder=>{for(const e of fs.readdirSync(folder,{withFileTypes:true})){const p=path.join(folder,e.name);if(e.isDirectory())walk(p);else files[p]=crypto.createHash('sha256').update(fs.readFileSync(p)).digest('hex');}};walk(directory);
  }
  fs.writeFileSync(path.join(task,`next-fixture-${phase}-build.json`),JSON.stringify({createdAt:new Date().toISOString(),source,output,files},null,2));
  const electron=require(path.join(root,'desktop/node_modules/electron'));
  const env={...process.env,NEXT_FIXTURE_DIR:output,NEXT_PHASE:phase,NEXT_TASK:task};delete env.ELECTRON_RUN_AS_NODE;
  const result=spawnSync(electron,[path.join(task,'next-fixture-electron.cjs')],{cwd:root,env,windowsHide:true,stdio:'inherit'});
  if(result.error)throw result.error;process.exitCode=result.status??1;
})().catch(e=>{console.error(e);process.exitCode=1;});
