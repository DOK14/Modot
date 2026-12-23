const assert = require('node:assert/strict');
const path = require('node:path');
const vm = require('node:vm');
const { buildSync } = require('../desktop/renderer-v2/node_modules/esbuild');

function sourceExports(name) {
  const { outputFiles: [compiled] } = buildSync({
    entryPoints: [path.join(__dirname, '../desktop/renderer-v2/src', name)],
    bundle: true, platform: 'node', format: 'cjs', write: false,
  });
  const moduleBox = { exports: {} };
  vm.runInNewContext(compiled.text, { module: moduleBox, exports: moduleBox.exports, require, process });
  return moduleBox.exports;
}
const { appendMarkdown, draftMarkdownPrefix, planDraftMarkdown } = sourceExports('streamingMarkdown.ts');
const { recordDraftPaint, draftGlyphAge, proseFadeDuration } = sourceExports('draftFade.ts');

const start = '已确认入口。**阶段小';
const unfinished = planDraftMarkdown(start, true);
assert.equal(draftMarkdownPrefix(start, start.length, unfinished).text, '已确认入口。');
assert.equal(draftMarkdownPrefix(start, start.length, planDraftMarkdown(start, false)).text, start);

function snapshot(source, through, plan, previous) {
  const { text, suffix } = draftMarkdownPrefix(source, through, plan);
  return appendMarkdown(previous, text, suffix);
}
function values(node) {
  return node.value ?? (node.children || []).map(values).join('');
}
const full = '引导\n\n已确认入口。**阶段小结 _逐字_**。';
const plan = planDraftMarkdown(full, true);
let previous;
for(let end = 1; end <= full.length; end++){
  const current = snapshot(full, end, plan, previous);
  assert.ok(full.startsWith(current.source),'the cached source excludes borrowed delimiters');
  assert.ok(!values(current.tail.tree).includes('**'),'literal delimiters must not appear during reveal');
  if(values(current.tail.tree).includes('阶')){
    const strong = current.tail.tree.children.flatMap(node=>node.children || []).find(node=>node.type==='strong');
    assert.ok(strong && values(strong).startsWith('阶'),'the first visible grapheme already has its styling');
  }
  previous = current;
}
const literal = '字面符号 \\*\\*原样，数值 A_B。';
assert.equal(planDraftMarkdown(literal,true).available,literal.length);
const longLiteral = '普通文字 **' + '日'.repeat(130);
assert.equal(planDraftMarkdown(longLiteral,true).available,longLiteral.length);
const inlineCode = '用 \x60a*b\x60 查看结果';
const link = '查看 [资料](https://example.com/file.md) 后继续。';
for(const [source, atomic] of [[inlineCode,'inlineCode'],[link,'link']]){
  const afterOpen=source.search(/[\x60\[]/)+2;
  const preview=snapshot(source,afterOpen,planDraftMarkdown(source,true));
  assert.ok(!values(preview.tail.tree).includes(atomic==='inlineCode'?'a':'资'));
  assert.ok(snapshot(source,source.length,planDraftMarkdown(source,true)).tail.tree.children[0].children.some(node=>node.type===atomic));
}
console.log('Streaming Markdown holds unfinished markers and styles visible graphemes without changing their source offsets.');

const ending = '引导\n\n工具后段 FINAL_END';
const open = appendMarkdown(undefined,ending);
const split = appendMarkdown(open,ending+'\n');
const canonical = appendMarkdown(split,ending);
const visibleOffset = part => part.origin + part.tree.children.at(-1).position.start.offset;
assert.notEqual(open.tail.start,split.tail.start);
assert.equal(visibleOffset(open.tail),visibleOffset(split.tail));
assert.equal(visibleOffset(split.tail),visibleOffset(canonical.tail));

const first = recordDraftPaint({source:'',ranges:[],now:0},ending,true,20);
const newline = recordDraftPaint(first,ending+'\n',true,100);
const trimmed = recordDraftPaint(newline,ending,true,160);
const later = recordDraftPaint(trimmed,ending+'。',true,200);
assert.equal(draftGlyphAge(trimmed,visibleOffset(canonical.tail)),140);
assert.equal(draftGlyphAge(later,visibleOffset(canonical.tail)),180);
assert.equal(draftGlyphAge(later,ending.length),0);
const expired = recordDraftPaint(later,later.source,true,300);
assert.equal(draftGlyphAge(expired,visibleOffset(canonical.tail)),proseFadeDuration);
