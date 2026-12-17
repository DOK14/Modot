// 仅加载在监看小窗（内置浏览器与外部桌面共用）。目标本身没有接收画面或操作小窗的接口。
const { ipcRenderer } = require('electron');
const byId = id => document.getElementById(id);
let lastFrame;

function display(bytes, mime = 'image/jpeg') {
  const image = byId('picture');
  if (lastFrame) URL.revokeObjectURL(lastFrame);
  lastFrame = bytes && URL.createObjectURL(new Blob([bytes], { type: mime || 'image/jpeg' }));
  if (lastFrame) image.src = lastFrame;
  else image.removeAttribute('src');
  byId('waiting').hidden = !!lastFrame;
  if (!lastFrame) applyOverlay(null);
}

function applyOverlay(overlay) {
  const box = byId('focus-box');
  const dot = byId('focus-dot');
  if (!box || !dot) return;
  if (overlay?.box) {
    box.style.display = 'block';
    box.style.left = overlay.box.left;
    box.style.top = overlay.box.top;
    box.style.width = overlay.box.width;
    box.style.height = overlay.box.height;
  } else {
    box.style.display = 'none';
  }
  if (overlay?.pointer) {
    dot.style.display = 'block';
    dot.style.left = overlay.pointer.left;
    dot.style.top = overlay.pointer.top;
  } else {
    dot.style.display = 'none';
  }
}

ipcRenderer.on('monitor:state', (_, { activity, site, folded, reset, english, title, caption, waiting }) => {
  if (reset) display(null);
  document.documentElement.lang = english ? 'en' : 'zh-CN';
  document.title = title || (english ? 'Modot · Browser monitor' : 'Modot · 浏览器监看');
  byId('activity').textContent = activity || (english ? 'Using the browser' : '正在操作网页');
  byId('site').textContent = site || '';
  byId('caption').textContent = caption || (english ? 'Browser monitor' : '内置浏览器监看');
  byId('waiting').textContent = waiting || (english ? 'Waiting for the page…' : '等待网页画面…');
  const fold = byId('fold'), close = byId('close');
  fold.setAttribute('aria-expanded', String(!folded));
  fold.title = folded ? (english ? 'Expand' : '展开') : (english ? 'Collapse' : '收起');
  close.title = english ? 'Hide for this turn' : '本轮不再显示';
  for (const button of [fold, close]) button.setAttribute('aria-label', button.title);
});

ipcRenderer.on('monitor:picture', (_, payload, mime) => {
  if (payload && typeof payload === 'object' && !ArrayBuffer.isView(payload) && payload.bytes) {
    display(payload.bytes, payload.mime || 'image/jpeg');
    applyOverlay(payload.overlay || null);
    return;
  }
  display(payload, mime || 'image/jpeg');
});

ipcRenderer.on('monitor:overlay', (_, overlay) => applyOverlay(overlay || null));

window.addEventListener('DOMContentLoaded', () => {
  byId('fold').onclick = () => ipcRenderer.send('monitor:fold');
  byId('close').onclick = () => ipcRenderer.send('monitor:close');
});
