// 前端真实联调：jsdom 加载 demo/csv-lab 的真实页面，fetch 直接打到真实服务（不 mock）。
import fs from 'fs';
import path from 'path';
import { JSDOM } from 'jsdom';

const ROOT = process.env.STATIC_ROOT;
const BASE = process.env.BASE;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let pass = 0;
const fails = [];
const chk = (n, c, x = '') => {
  if (c) { pass++; console.log('PASS', n); }
  else { fails.push(n); console.log('FAIL', n, '|', String(x).slice(0, 220)); }
};

const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
const dom = new JSDOM(html, { url: BASE + '/', runScripts: 'dangerously', pretendToBeVisual: true });
const w = dom.window;
const d = w.document;

w.fetch = (input, init) => {
  const url = String(input).startsWith('http') ? String(input) : BASE + String(input);
  return fetch(url, init);
};
w.confirm = () => true;      // 删除有二次确认
w.alert = () => {};

const s = d.createElement('script');
s.textContent = fs.readFileSync(path.join(ROOT, 'app.js'), 'utf8');
d.body.appendChild(s);

await sleep(400);
if (typeof w.boot === 'function' && !(d.getElementById('footer-db') || {}).textContent) {
  await w.boot();
}
await sleep(800);

const $ = (id) => d.getElementById(id);
const hidden = (id) => !!($(id) || {}).hidden;

chk('页脚显示库路径与版本（说明健康检查通了）',
  /\.db/i.test($('footer-db').textContent || ''), $('footer-db').textContent);
chk('初始统计为 0 个数据集', ($('stat-datasets').textContent || '') === '0', $('stat-datasets').textContent);

// ── 粘 CSV 并导入
const CSV = '姓名, 年龄 ,注册日期,备注,备注\n'
  + '张三,28,2024-01-05,"他说，""你好""",a\n'
  + '李四,,2023-12-31,"多行\n内容",b\n'
  + '王五,35,2022/06/07,,c\n';
$('dataset-name').value = 'people';
$('csv-input').value = CSV;
$('import-btn').click();
await sleep(900);

chk('导入后出现结构卡片', !hidden('schema-card'), $('import-hint').textContent);
chk('表名显示为 ds_people', ($('schema-table').textContent || '') === 'ds_people', $('schema-table').textContent);
chk('行数 3 / 列数 5',
  ($('schema-rows').textContent || '') === '3' && ($('schema-cols').textContent || '') === '5',
  $('schema-rows').textContent + '/' + $('schema-cols').textContent);

const schemaRows = [...d.querySelectorAll('#schema-body tr')];
chk('结构表列出 5 列', schemaRows.length === 5, schemaRows.length);
const schemaText = schemaRows.map((r) => r.textContent).join(' ');
chk('结构表能看到「原名 → 清洗后」与类型',
  schemaText.includes('年龄') && schemaText.includes('integer') && schemaText.includes('备注_2'),
  schemaText.slice(0, 160));

chk('SQL 框自动填了带真实表名的查询',
  (($('sql-input').value || '').includes('ds_people')), $('sql-input').value);
chk('统计条 → 1 个数据集 3 行',
  ($('stat-datasets').textContent || '') === '1' && ($('stat-rows').textContent || '') === '3',
  $('stat-datasets').textContent + '/' + $('stat-rows').textContent);

// ── 执行查询
$('run-btn').click();
await sleep(900);
chk('结果卡片出现', !hidden('result-card'));
chk('结果表有 3 行数据', d.querySelectorAll('#result-body tr').length === 3,
  d.querySelectorAll('#result-body tr').length);
const heads = [...d.querySelectorAll('#result-head th')].map((th) => (th.textContent || '').trim());
chk('结果表头 = 行号列 + 5 个数据列',
  heads.length === 6 && heads[0] === '#', heads.join('|'));
const resultText = ($('result-body').textContent || '');
chk('结果里能看到引号内逗号那格的原值', resultText.includes('他说，'), resultText.slice(0, 120));
chk('结果里能看到内嵌换行那条记录', resultText.includes('多行'), resultText.slice(0, 160));

// ── 被拒的查询：原因要原样显示
$('sql-input').value = 'DELETE FROM ds_people';
$('run-btn').click();
await sleep(900);
chk('被拒时出现错误卡片', !hidden('error-card'), $('error-title').textContent);
const errText = ($('error-card').textContent || '');
chk('错误里带上了被拒的关键词与原因', errText.includes('DELETE'), errText.slice(0, 200));
chk('错误码显示为 query_rejected', errText.includes('query_rejected'), $('error-code').textContent);

// ── 恢复成正常查询后再删
$('sql-input').value = 'SELECT COUNT(*) AS n FROM "ds_people"';
$('run-btn').click();
await sleep(800);
chk('聚合查询也能跑', ($('result-body').textContent || '').includes('3'), $('result-body').textContent);

$('delete-btn').click();
await sleep(900);
chk('删除后结构卡片收起', hidden('schema-card'), $('schema-card').hidden);
chk('删除后统计回到 0', ($('stat-datasets').textContent || '') === '0', $('stat-datasets').textContent);
chk('删除后列表为空或提示',
  (($('dataset-list').textContent || '').includes('还没有') || d.querySelectorAll('#dataset-list li').length === 0
    || d.querySelectorAll('#dataset-list .empty').length > 0), $('dataset-list').textContent.slice(0, 100));

console.log('\n前端真实联调：通过 %d，失败 %d %s', pass, fails.length, JSON.stringify(fails));
dom.window.close();
process.exit(fails.length ? 1 : 0);
