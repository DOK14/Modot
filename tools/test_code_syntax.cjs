const assert=require('node:assert/strict'),path=require('node:path'),Module=require('node:module');
const {buildSync}=require('../desktop/renderer-v2/node_modules/esbuild');
const result=buildSync({entryPoints:['desktop/renderer-v2/src/syntaxEngine.ts'],bundle:true,platform:'node',format:'cjs',write:false,logLevel:'silent'});
const compiled=new Module(path.resolve('tools/.syntax-test.cjs'),module);
compiled.filename=path.resolve('tools/.syntax-test.cjs');compiled.paths=module.paths;compiled._compile(result.outputFiles[0].text,compiled.filename);
(async()=>{
 const {tokenize}=compiled.exports;
 const source='text = """\nreturn is inside a string\n"""\ndef answer():\n    return "中文 <script>"\n';
 const rows=await tokenize(source,'example.py');
 assert.equal(rows.map(row=>row.map(t=>t.text).join('')).join('\n'),source);
 const keyword=rows[4].find(t=>t.text==='return');assert.ok(keyword);
 assert.equal(keyword.light,'#D53538');assert.equal(keyword.dark,'#F67576');
 const stringReturn=rows[1].find(t=>t.text.includes('return'));assert.ok(stringReturn);
 assert.notEqual(stringReturn.light,keyword.light);
 const js='const x = `<img src=x onerror=alert(1)>`;\n// 中文 comments\n';
 const tokens=await tokenize(js,'example.js');
 assert.equal(tokens.map(row=>row.map(t=>t.text).join('')).join('\n'),js);
 assert.equal(await tokenize('x'.repeat(131073),'example.py'),null);
 assert.equal(await tokenize('x'.repeat(1001),'example.py'),null);
 assert.equal(await tokenize('plain <script>','unknown.bin'),null);
 const worker=buildSync({entryPoints:['desktop/renderer-v2/src/syntax.worker.ts'],bundle:true,platform:'node',format:'cjs',write:false,logLevel:'silent'});
 const replies=new Map();
 const self={postMessage:({id,tokens})=>replies.set(id,tokens)};
 new Function('self','require',worker.outputFiles[0].text)(self,require);
 await Promise.all([
   self.onmessage({data:{id:1,source:'x'.repeat(131073),path:'',language:'python'}}),
   self.onmessage({data:{id:2,source:'return 42',path:'small.py'}}),
 ]);
 assert.equal(replies.get(1),null,'oversized requests must settle without timing out other jobs');
 assert.ok(replies.get(2)?.[0].some(token=>token.text==='return'));
 console.log('Codex syntax colors, exact text, and independent bounded worker replies passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
