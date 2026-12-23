const fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),crypto=require('node:crypto');
const {pathToFileURL}=require('node:url'),{spawnSync}=require('node:child_process');
const root=path.resolve(__dirname,'..'),task=path.join(root,'.scratch/l0-frontend-adaptation'),fromRenderer=Module.createRequire(path.join(root,'desktop/renderer-v2/package.json'));
(async()=>{
 const phase=process.argv.includes('--baseline')?'before':process.argv.includes('--preview')?'preview-after':'after';
 const pointer=phase==='before'?'round3-source-before.json':phase==='preview-after'?'round3-preview-after.json':null;
 const source=pointer?JSON.parse(fs.readFileSync(path.join(task,pointer),'utf8')).root:root;
 const fixture=path.join(task,'fixtures/round3'),output=path.resolve(task,'branch-dist/round3','fixture-'+phase);
 if(!output.startsWith(path.resolve(task,'branch-dist/round3')+path.sep))throw Error('Unexpected fixture output');
 const {build}=await import(pathToFileURL(fromRenderer.resolve('vite')).href);
 await build({configFile:path.join(source,'desktop/renderer-v2/vite.config.ts'),root:fixture,
  plugins:[{name:'r3-settings-context',enforce:'pre',resolveId(id,importer){if(id==='./ApplicationSettings'&&importer?.replaceAll('\\','/').endsWith('/TerminalPane.tsx'))return path.join(fixture,'settings.ts');}}],
  resolve:{alias:[{find:'@front',replacement:path.join(source,'desktop/renderer-v2/src')},{find:/^@xterm\/xterm$/,replacement:path.join(fixture,'xterm.ts')},{find:'native-xterm',replacement:fromRenderer.resolve('@xterm/xterm')},...['react','react/jsx-runtime','react-dom/client','@tanstack/react-query'].map(n=>({find:new RegExp('^'+n+'$'),replacement:fromRenderer.resolve(n)}))]},build:{outDir:output,emptyOutDir:true},logLevel:'error'});
 const files={};for(const folder of [path.join(source,'desktop/renderer-v2/src'),fixture,output]){const walk=dir=>{for(const e of fs.readdirSync(dir,{withFileTypes:true})){const p=path.join(dir,e.name);if(e.isDirectory())walk(p);else files[p]=crypto.createHash('sha256').update(fs.readFileSync(p)).digest('hex');}};walk(folder);}
 fs.writeFileSync(path.join(task,`round3-fixture-${phase}-build.json`),JSON.stringify({source,output,files},null,2));
 const env={...process.env,R3_TASK:task,R3_PHASE:phase,R3_DIR:output};delete env.ELECTRON_RUN_AS_NODE;
 const run=spawnSync(require(path.join(root,'desktop/node_modules/electron')),[path.join(task,'round3-electron.cjs')],{cwd:root,env,windowsHide:true,stdio:'inherit'});if(run.error)throw run.error;process.exitCode=run.status??1;
})().catch(e=>{console.error(e);process.exitCode=1;});
