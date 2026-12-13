// 仅加载在监看小窗。网页本身没有接收画面或操作小窗的接口。
const { ipcRenderer } = require('electron');
const byId = id => document.getElementById(id);
let lastFrame;
function display(bytes) {
  const image = byId('picture');
  if (lastFrame) URL.revokeObjectURL(lastFrame);
  lastFrame = bytes && URL.createObjectURL(new Blob([bytes], { type: 'image/jpeg' }));
  if (lastFrame) image.src = lastFrame;
  else image.removeAttribute('src');
  byId('waiting').hidden = !!lastFrame;
}

ipcRenderer.on('monitor:state', (_, { activity, site, folded, reset, english }) => {
  if (reset) display(null);
  document.documentElement.lang = english ? 'en' : 'zh-CN';
  document.title = english ? 'Modot · Browser monitor' : 'Modot · 浏览器监看';
  byId('activity').textContent = activity || (english ? 'Using the browser' : '正在操作网页');
  byId('site').textContent = site;
  byId('caption').textContent = english ? 'Browser monitor' : '内置浏览器监看';
  byId('waiting').textContent = english ? 'Waiting for the page…' : '等待网页画面…';
  const fold = byId('fold'), close = byId('close');
  fold.setAttribute('aria-expanded', String(!folded));
  fold.title = folded ? (english ? 'Expand' : '展开') : (english ? 'Collapse' : '收起');
  close.title = english ? 'Hide for this turn' : '本轮不再显示';
  for (const button of [fold, close]) button.setAttribute('aria-label', button.title);
});
ipcRenderer.on('monitor:picture', (_, bytes) => display(bytes));
window.addEventListener('DOMContentLoaded', () => {
  byId('fold').onclick = () => ipcRenderer.send('monitor:fold');
  byId('close').onclick = () => ipcRenderer.send('monitor:close');
});
