const fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),crypto=require('node:crypto');
const {pathToFileURL}=require('node:url'),{spawnSync}=require('node:child_process');
const root=path.resolve(__dirname,'..'),task=path.join(root,'.scratch/l0-frontend-adaptation'),installed=Module.createRequire(path.join(root,'desktop/renderer-v2/package.json'));
(async()=>{
 const source=JSON.parse(fs.readFileSync(path.join(task,'round5-source-after.json'),'utf8')).root,fixture=path.join(task,'fixtures/round4'),parent=path.join(task,'branch-dist/round5-replay');fs.mkdirSync(parent,{recursive:true});const output=fs.mkdtempSync(path.join(parent,'fixture-'));
 const {build}=await import(pathToFileURL(installed.resolve('vite')).href);await build({configFile:path.join(source,'desktop/renderer-v2/vite.config.ts'),root:fixture,
  plugins:[{name:'r4-context-fixture',enforce:'pre',resolveId(id,importer){if(id==='./ApplicationSettings'&&importer?.replaceAll('\\','/').includes('/renderer-v2/src/'))return path.join(fixture,'settings.ts');}}],
  resolve:{alias:[{find:'@front',replacement:path.join(source,'desktop/renderer-v2/src')},{find:/^@xterm\/xterm$/,replacement:path.join(fixture,'xterm.ts')},{find:'native-xterm',replacement:installed.resolve('@xterm/xterm')},...['react','react/jsx-runtime','react-dom/client','@tanstack/react-query'].map(name=>({find:new RegExp('^'+name+'$'),replacement:installed.resolve(name)}))]},build:{outDir:output,emptyOutDir:true},logLevel:'error'});
 const files={};for(const folder of [path.join(source,'desktop/renderer-v2/src'),fixture,output]){const walk=dir=>{for(const e of fs.readdirSync(dir,{withFileTypes:true})){const p=path.join(dir,e.name);if(e.isDirectory())walk(p);else files[p]=crypto.createHash('sha256').update(fs.readFileSync(p)).digest('hex');}};walk(folder);}
 for(const file of [__filename,path.join(task,'round3-electron.cjs'),path.join(task,'round5-replay-fixture-driver.cjs')])files[file]=crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
 const state=path.join(task,'round5-replay-fixture-state');fs.mkdirSync(state,{recursive:true});fs.writeFileSync(path.join(task,'round5-replay-fixture-build.json'),JSON.stringify({source,output,files},null,2));
 const env={...process.env,R3_TASK:state,R3_PHASE:'implementation',R3_DIR:output};delete env.ELECTRON_RUN_AS_NODE;
 const run=spawnSync(require(path.join(root,'desktop/node_modules/electron')),[path.join(task,'round5-replay-fixture-driver.cjs')],{cwd:root,env,windowsHide:true,stdio:'inherit'});if(run.error)throw run.error;
 const result=JSON.parse(fs.readFileSync(path.join(state,'round3-fixture-implementation-result.json'),'utf8'));fs.writeFileSync(path.join(task,'round5-replay-fixture-result.json'),JSON.stringify(result,null,2));process.exitCode=run.status??1;
})().catch(error=>{console.error(error);process.exitCode=1;});
