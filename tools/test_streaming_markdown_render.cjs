const assert = require("node:assert/strict");
const fs = require("node:fs");
const { createRequire } = require("node:module");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const vm = require("node:vm");

const renderer = path.resolve(__dirname, "../desktop/renderer-v2");
const deps = createRequire(path.join(renderer, "package.json"));
const { transformSync } = deps("esbuild");
const React = deps("react");
const { renderToStaticMarkup } = deps("react-dom/server");
const loadPlugin = name => import(pathToFileURL(deps.resolve(name)).href);

function load(file, imports) {
  const module = { exports: {} };
  const source = fs.readFileSync(path.join(renderer, "src", file), "utf8");
  const { code } = transformSync(source, { loader: file.endsWith("tsx") ? "tsx" : "ts",
    format: "cjs", jsx: "automatic" });
  vm.runInNewContext(code, {
    module, exports: module.exports, structuredClone, URL, performance,
    require(name) {
      if (name in imports) return imports[name];
      throw Error("Unexpected import: " + name);
    },
  }, { filename: file });
  return module.exports;
}

async function main() {
  const [{ unified }, { default: gfm }, { default: parse }, { default: Markdown }] =
    await Promise.all(["unified", "remark-gfm", "remark-parse", "react-markdown"].map(loadPlugin));
  const inputLengths = [];
  const stream = load("streamingMarkdown.ts", {
    unified: { unified() {
      const processor = unified();
      const original = processor.parse;
      processor.parse = function (source) {
        inputLengths.push(source.length);
        return original.call(this, source);
      };
      return processor;
    }},
    "remark-gfm": gfm,
    "remark-parse": parse,
  });
  const { appendMarkdown } = stream;
  const openers = load("resourceOpeners.ts", {});
  const runtime = deps("react/jsx-runtime");
  const links = [];
  const actions = {activate: (event, link) => event.activate=link, showMenu: (event, link) => event.menu=link};
  function click(props) {
    const event={};
    props.onClick(event);
    props.onContextMenu(event);
    assert.deepEqual(event.menu,event.activate);
    return event.activate;
  }
  const { Message, ReplyFiles } = load("Message.tsx", {
    react: React,
    "react/jsx-runtime": {...runtime, jsxs(tag,props,...args) {
      if(tag==="a")links.push(props);
      return runtime.jsxs(tag,props,...args);
    }},
    "react-markdown": Markdown,
    "remark-gfm": gfm,
    "./streamingMarkdown": stream,
    "./draftFade": load("draftFade.ts", {}),
    "./resourceOpeners": openers,
    "./replyFiles": load("replyFiles.ts", {"./resourceOpeners":openers,"./editorSnippets":load("editorSnippets.ts",{})}),
    "./MessageArtifact": { MessageArtifact: ({label}) => React.createElement("span", null, label) },
    "./MermaidDiagram": { MermaidDiagram: ({source}) => React.createElement("div", {"data-diagram":true}, source) },
    "./ResourceLinks": { ResourceLinkOwner: React.createContext(undefined), useResourceLinks: () => actions },
    "./FileTypeIcon": { FileTypeIcon: ({path}) => React.createElement("i",{"data-file":path}) },
    "./AnswerCitation": { AnswerCitationLink: ({id}) => React.createElement("button", {"data-citation":id}) },
    "./CodeBlock": { CodeBlock: ({text}) => React.createElement("pre", null, text) },
    "./message-reading.css": {},
  });
  const render = (text, streaming, evidence) => renderToStaticMarkup(React.createElement(Message, {
    text, streaming, onEvidence: evidence ? () => {} : undefined,
  }));

  const first = "首段 [说明][ref]\n\n";
  const body = first + "1. 一项\n\n2. 二项\n\n另一个段落\n";
  const before = appendMarkdown(undefined,body);
  const next = appendMarkdown(before,body+"进展");
  assert.equal(next.stable[0],before.stable[0]);
  const completedReference = body+"\n[ref]: https://example.test/ref\n";
  const references = appendMarkdown(next,completedReference);
  assert.equal(references.documentReferences,true);
  assert.equal(references.stable.length,0);
  for (const streaming of [true,false]) {
    const html = render(completedReference,streaming);
    assert.match(html,/href="https:\/\/example.test\/ref"/);
    assert.equal((html.match(/<ol\b/g) || []).length,1);
    assert.equal((html.match(/<li\b/g) || []).length,2);
  }

  const fullRows = "首段\n\n| 名称 | 值 |\n| --- | --- |\n| 已确认 | 1 |\n";
  const partialRow = fullRows+"| 等待换行 | 2 |";
  assert.doesNotMatch(render(partialRow,true),/等待换行/);
  assert.match(render(partialRow+"\n",true),/等待换行/);
  assert.match(render(partialRow,false),/等待换行/);

  const prefix = "首段\r\n\r\n下一段\r\n\r\n";
  const fenced = appendMarkdown(undefined,prefix+"`");
  const closed = appendMarkdown(fenced,prefix+"```js\r\nconsole.log('测🚀')\r\n```");
  assert.equal(closed.stable[0],fenced.stable[0]);
  assert.match(render(closed.source,false),/console\.log/);
  assert.doesNotMatch(render(closed.source,true),/```/);
  const replacement = appendMarkdown(closed,"新的实际内容");
  assert.equal(replacement.stable.length,0);
  assert.equal(replacement.tail.tree.children[0].children[0].value,"新的实际内容");

  const opened = appendMarkdown(undefined,"前文\n\n```python\nprint('首行')\n");
  assert.ok(opened.openFence);
  const beforeFenceAppends = inputLengths.length;
  const continued = appendMarkdown(opened,opened.source+"print('中");
  const moreCode = appendMarkdown(continued,continued.source+"文 🚀')\n\n");
  assert.equal(inputLengths.length,beforeFenceAppends);
  assert.equal(moreCode.stable[0],opened.stable[0]);
  assert.equal(moreCode.tail.tree.children[0].value,"print('首行')\nprint('中文 🚀')\n");
  const confirmedClose = appendMarkdown(moreCode,moreCode.source+"```\n\n围栏结束。\n");
  assert.equal(inputLengths.length,beforeFenceAppends+1);
  assert.equal(confirmedClose.openFence,undefined);
  assert.equal(confirmedClose.tail.tree.children[0].type,"paragraph");

  const evidenceText = "含 [[action:step_a]]。\n\n后续内容\n";
  assert.match(render(evidenceText,true,true),/data-citation="step_a"/);
  assert.doesNotMatch(render(evidenceText,true,false),/data-citation=/);
  assert.doesNotMatch(render("[外部](javascript:alert(1))\n\n<img src=x>\n",true),/<img|href="javascript:/);

  const files = [
    {resourceId:"a",path:"out/pelican-riding-a-bicycle.html"},
    {resourceId:"b",path:"other/main.ts"},
    {resourceId:"a",path:"src/main.ts"},
    {resourceId:"a",path:"out/测试 1.txt"},
  ];
  const filename="pelican-riding-a-bicycle.html";
  assert.doesNotMatch(render(filename,false),/data-file/); // user or unrelated Markdown
  for(const streaming of [false,true]){
    const reply=(text,value=files)=>{
      links.length=0;
      return renderToStaticMarkup(React.createElement(ReplyFiles.Provider,{value},
        React.createElement(Message,{text,streaming,fade:streaming,onEvidence:()=>{}})));
    };
    const html=reply("见 `"+filename+"`、src/main.ts:20 和 `out/测试 1.txt`。\n\n[源文件](other/main.ts#L3) 和 "+filename+"。");
    assert.equal((html.match(/data-file=/g)||[]).length,5);
    assert.match(html,/<code>pelican-riding-a-bicycle\.html<\/code>/);
    assert.deepEqual(links.map(click).map(t=>[t.resourceId,t.path,t.line]),[
      ["a",files[0].path,undefined], ["a","src/main.ts",20], ["a",files[3].path,undefined],
      ["b","other/main.ts",3], ["a",files[0].path,undefined],
    ]);
    reply("src/main.ts:20、C:/demo/notes.md，`C:\\my\\file.py#L9`",[]);
    assert.deepEqual(links.map(click).map(t=>t.path),["src/main.ts","C:/demo/notes.md","C:/my/file.py"]);
    reply("`"+filename+"` 和 `C:\\Program Files\\路径\\文档.md`",[]);
    assert.deepEqual(links.map(click).map(t=>t.path),[filename,"C:/Program Files/路径/文档.md"]);
    reply("[根目录]("+filename+")，`"+filename+":7`");
    assert.deepEqual(links.map(click).map(t=>[t.resourceId,t.path,t.line]),[
      [undefined,filename,undefined],["a",files[0].path,7],
    ]);
    assert.doesNotMatch(reply("`main.ts` 和 main.ts:20"),/data-file/);
    assert.doesNotMatch(reply("src/main.ts",[...files,{resourceId:"b",path:"src/main.ts"}]),/data-file/);
    const untouched=reply("普通变量 foo.bar 和 3.14、公式$1 / 2.0 + src/main.ts $，`read('src/main.ts')`、`x = 'file.py'`、Node.js、`console.log`、example.com:80、example.com/docs/file.html、`https://example.com/main.ts`\n\n```ts\nsrc/main.ts\n```\n\n[`src/main.ts`](https://example.com/) [[action:step_a]]");
    assert.doesNotMatch(untouched,/data-file/);
    assert.equal((untouched.match(/<a /g)||[]).length,1);
    assert.match(untouched,/data-citation="step_a"/);
  }

  const flowchart = "```mermaid\nflowchart TD\n A --> B\n";
  assert.doesNotMatch(render(flowchart,true), /data-diagram/);
  assert.match(render(flowchart+"```",false), /data-diagram/);

  // Compare the live, partitioned tree to a single parse at every complete line.
  const fullParser = unified().use(parse).use(gfm).freeze();
  const compareTree = tree => JSON.stringify(tree,(key,value) => key === "position" ? undefined : value);
  for (const document of [
    "前文\n\n标题\n----\n\n1. 外层\n\n   后续段落\n\n   - 子项\n\n2. 同一列表\n\n收尾\n",
    "前文\r\n\r\n> 引用\r\n>\r\n> ~~~py\r\n> print(1)\r\n> ~~~\r\n\r\n收尾\r\n",
    "前文[^tip]\n\n后文\n\n[^tip]: 后到的脚注\n\n最后一段\n",
    "前文\n\n````js\n```\nconst x = '🚀';\n\n````\n\n最后一段\n",
  ]) {
    let live;
    let accumulated = "";
    for (const line of document.match(/[^\n]*\n/g)) {
      accumulated += line;
      live = appendMarkdown(live,accumulated);
      const children = [...live.stable,live.tail].flatMap(part => part.tree.children);
      assert.equal(compareTree(children),compareTree(fullParser.parse(accumulated).children),accumulated);
    }
  }

  inputLengths.length=0;
  let cached;
  let source="";
  let previousFullParse=0;
  for (let i=0;i<160;i++) {
    source+=`第 ${i} 段。 ${"混合 text reading ".repeat(10)}\n\n`;
    previousFullParse+=source.length;
    cached=appendMarkdown(cached,source);
  }
  const tailParse=inputLengths.reduce((sum, length)=>sum+length,0);
  assert.equal(cached.stable.length,159);
  assert.equal(inputLengths.length,160);
  assert.ok(tailParse < previousFullParse/30);
  console.log(JSON.stringify({ stableBlocks:cached.stable.length, previewUpdates:inputLengths.length,
    finalSourceChars:source.length, baselineFullParseChars:previousFullParse, incrementalParseChars:tailParse,
    openFenceAppendsWithoutMarkdownParse:2 }));
}

main().catch(error=>{console.error(error);process.exitCode=1;});
