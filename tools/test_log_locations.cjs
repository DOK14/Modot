const assert=require('node:assert/strict'),path=require('node:path'),Module=require('node:module');
const root=path.resolve(__dirname,'..'),file=path.join(root,'desktop/renderer-v2/src/logLocations.ts'),fromRenderer=Module.createRequire(path.join(root,'desktop/renderer-v2/package.json'));
const built=fromRenderer('esbuild').buildSync({entryPoints:[file],bundle:true,platform:'node',format:'cjs',write:false});
const loaded=new Module(file,module);loaded.filename=file;loaded._compile(built.outputFiles[0].text,file);const {logLocations,logDisplayText}=loaded.exports;
const cases=[
 ['python','  File "src/alpha.py", line 9',[['src/alpha.py',9]]],
 ['windows spaces','C:\\my work\\目录\\a.ts:12:3',[['C:\\my work\\目录\\a.ts',12]]],
 ['relative','./src/app.ts(9,2): error E1',[['./src/app.ts',9]]],
 ['UNC','\\\\server\\share\\a.cpp:18',[['\\\\server\\share\\a.cpp',18]]],
 ['quoted path','"my file.ts":7',[['my file.ts',7]]],
 ['ANSI','\x1b[31mC:\\work\\a.py:04\x1b[0m',[['C:\\work\\a.py',4]]],
 ['several','one.ts:3 two.py:4',[['one.ts',3],['two.py',4]]],
 ['repeat','one.ts:3 one.ts:3',[['one.ts',3],['one.ts',3]]],
 ['unicode','错误😀 File "目录/é.py", line 7',[['目录/é.py',7]]],
 ['URL','https://example.invalid/file.ts:99',[]],
 ['python URL','File "https://example.invalid/x.py", line 7',[]],
 ['virtual file','File "<stdin>", line 7',[]],
 ['incomplete','File "test.py", line ',[]],
 ['zero','src/app.ts:0',[]],
 ['unsafe number','src/app.ts:99999999999999999999',[]],
 ['ordinary text','检查结束 123 个记录',[]],
];
for(const [name,text,wanted] of cases){const result=logLocations(text);assert.deepEqual(result.map(v=>[v.path,v.line]),wanted,name);assert.deepEqual(logLocations(text),result,'stateless '+name);for(const row of result){assert.ok(row.start>=0&&row.end>row.start);assert.equal(row.text,logDisplayText(text));}console.log('PASS '+name);}
const original='\x1b]8;;https://example.invalid\x07src/a.ts:3\x1b]8;;\x07';assert.equal(logDisplayText(original),'src/a.ts:3');assert.equal(original.includes('\x1b'),true);console.log(JSON.stringify({passed:cases.length+1}));
