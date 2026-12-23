// 前端真实联调：jsdom 加载 demo/job-queue 的真实页面，fetch 直接打到真实服务。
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
  else { fails.push(n); console.log('FAIL', n, '|', String(x).slice(0, 200)); }
};

const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
// dangerously：让注入的 <script> 真正按脚本执行（函数声明才会进全局）；
// 页面里的 <script src> 不会跑，因为 jsdom 默认不加载外部资源。
const dom = new JSDOM(html, { url: BASE + '/', runScripts: 'dangerously', pretendToBeVisual: true });
const w = dom.window;
const d = w.document;

// fetch 打到真实服务（不 mock）
w.fetch = (input, init) => {
  const url = String(input).startsWith('http') ? String(input) : BASE + String(input);
  return fetch(url, init);
};
// jsdom 没实现 confirm/alert；删除前有确认框，这里等价于「点了确定」
w.confirm = () => true;
w.alert = () => {};

for (const f of ['app.js']) {
  const s = d.createElement('script');
  s.textContent = fs.readFileSync(path.join(ROOT, f), 'utf8');
  d.body.appendChild(s);
}
// 脚本是后注入的，DOMContentLoaded 可能已经过去；没初始化就补一次（只补一次，避免绑两遍）
await sleep(300);
if (typeof w.bindEvents === 'function'
    && !(d.getElementById('job-count') || {}).textContent?.includes('条')) {
  w.bindEvents();
  w.refreshAll();
}
await sleep(700);

const $ = (id) => d.getElementById(id);
const jobs = () => [...d.querySelectorAll('#job-list .job')];
const cardOf = (name) => jobs().find((el) => el.textContent.includes(name));

chk('健康状态已显示', /正常|ok/i.test($('health-status').textContent), $('health-status').textContent);
chk('初始列表为空', $('job-list').textContent.includes('没有任务') || jobs().length === 0,
  $('job-list').textContent.slice(0, 80));

// ---- 提交三个不同优先级的任务
async function submit(name, priority, maxAttempts = 3) {
  $('job-name').value = name;
  $('job-priority').value = String(priority);
  $('job-max-attempts').value = String(maxAttempts);
  $('job-payload').value = JSON.stringify({ name });
  $('job-form').dispatchEvent(new w.Event('submit', { bubbles: true, cancelable: true }));
  await sleep(400);
}
await submit('low', 1);
await submit('mid', 5);
await submit('high', 9);

chk('提交后列表出现三条', jobs().length === 3, jobs().length);
chk('统计条 total=3', $('stat-total').textContent === '3', $('stat-total').textContent);
chk('统计条 pending=3', $('stat-pending').textContent === '3', $('stat-pending').textContent);

// ---- 领取：应拿到 high
$('claim-button').click();
await sleep(600);
chk('领取后 high 变 running',
  (cardOf('high') || {}).className?.includes('job--running'), (cardOf('high') || {}).textContent?.slice(0, 90));
chk('统计条 running=1', $('stat-running').textContent === '1', $('stat-running').textContent);
chk('领取后该任务自动展开，能直接看到详情',
  !!cardOf('high')?.querySelector('.job__detail'), cardOf('high')?.innerHTML?.slice(0, 120));

// ---- 完成·成功
const okBtn = cardOf('high')?.querySelector('button[data-action="finish-ok"]');
chk('running 任务上有「完成·成功」按钮', !!okBtn);
okBtn.click();
await sleep(600);
chk('完成后 high 变 succeeded',
  (cardOf('high') || {}).className?.includes('job--succeeded'), (cardOf('high') || {}).className);
chk('统计条 succeeded=1', $('stat-succeeded').textContent === '1', $('stat-succeeded').textContent);

// ---- 再领一次 → mid，标记失败 → retrying
$('claim-button').click();
await sleep(600);
chk('第二次领取拿到 mid', (cardOf('mid') || {}).className?.includes('job--running'),
  (cardOf('mid') || {}).className);
const failBtn = cardOf('mid')?.querySelector('button[data-action="finish-fail"]');
chk('有「完成·失败」按钮', !!failBtn);
failBtn.click();
await sleep(600);
chk('失败后 mid 变 retrying', (cardOf('mid') || {}).className?.includes('job--retrying'),
  (cardOf('mid') || {}).className);
chk('retrying 上出现「人工重试」按钮',
  !!cardOf('mid')?.querySelector('button[data-action="retry"]'));

// ---- 详情：收起 → 再展开（此时 mid 已被领取过又失败，展开状态取决于点了几次）
const midEl = () => jobs().find((el) => (el.querySelector('.job__name') || {}).textContent === 'mid');
midEl().querySelector('button[data-action="toggle"]').click();   // 收起
await sleep(400);
const collapsed = !midEl()?.querySelector('.job__detail');
chk('点一次收起详情', collapsed, midEl()?.innerHTML?.slice(0, 120));

midEl().querySelector('button[data-action="toggle"]').click();   // 重新展开（会重新拉详情）
await sleep(900);
chk('再展开后仍有尝试记录表', !!midEl()?.querySelector('table.attempts'),
  'toast=' + ($('toast').textContent || '(空)')
  + ' | 各卡片: ' + jobs().map((el) => (el.dataset.jobId || '?')
    + (el.querySelector('.job__detail') ? '[展开]' : '')).join(','));

// ---- 人工重试 → 回 pending
cardOf('mid')?.querySelector('button[data-action="retry"]')?.click();
await sleep(600);
chk('人工重试后 mid 回 pending', (cardOf('mid') || {}).className?.includes('job--pending'),
  (cardOf('mid') || {}).className);

// ---- 筛选
$('filter-status').value = 'succeeded';
$('filter-status').dispatchEvent(new w.Event('change', { bubbles: true }));
await sleep(600);
chk('筛选 succeeded 只剩一条', jobs().length === 1, jobs().length);
$('filter-status').value = 'dead';
$('filter-status').dispatchEvent(new w.Event('change', { bubbles: true }));
await sleep(600);
chk('筛选 dead 时显示空提示', $('job-list').textContent.includes('没有任务'),
  $('job-list').textContent.slice(0, 80));
$('filter-status').value = '';
$('filter-status').dispatchEvent(new w.Event('change', { bubbles: true }));
await sleep(600);
chk('恢复全部后又看到三条', jobs().length === 3, jobs().length);

// ---- 删除
cardOf('low')?.querySelector('button[data-action="delete"]')?.click();
await sleep(700);
chk('删除后只剩两条', jobs().length === 2, jobs().length);
chk('统计条 total=2', $('stat-total').textContent === '2', $('stat-total').textContent);

console.log('\n前端真实联调：通过 %d，失败 %d %s', pass, fails.length, JSON.stringify(fails));
dom.window.close();
process.exit(fails.length ? 1 : 0);
