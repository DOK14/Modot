// 仅加载在监看小窗（内置浏览器与外部桌面共用）。目标本身没有接收画面或操作小窗的接口。
const { ipcRenderer } = require('electron');
const byId = id => document.getElementById(id);
let lastBlobUrl = null;
let hasLoadedPicture = false;
let pendingOverlay = null;
let frameSeq = 0;

function bytesToDataUrl(bytes, mime = 'image/jpeg') {
  if (!bytes) return '';
  const arr = bytes instanceof Uint8Array
    ? bytes
    : new Uint8Array(bytes.buffer || bytes, bytes.byteOffset || 0, bytes.byteLength || bytes.length || 0);
  if (!arr.length) return '';
  let bin = '';
  const step = 0x8000;
  for (let i = 0; i < arr.length; i += step) {
    bin += String.fromCharCode.apply(null, arr.subarray(i, i + step));
  }
  return `data:${mime || 'image/jpeg'};base64,${btoa(bin)}`;
}

function renderOverlay(overlay) {
  const box = byId('focus-box');
  const dot = byId('focus-dot');
  if (!box || !dot) return;
  if (!hasLoadedPicture || !overlay) {
    box.style.display = 'none';
    dot.style.display = 'none';
    return;
  }
  if (overlay.box) {
    box.style.display = 'block';
    box.style.left = overlay.box.left;
    box.style.top = overlay.box.top;
    box.style.width = overlay.box.width;
    box.style.height = overlay.box.height;
  } else {
    box.style.display = 'none';
  }
  if (overlay.pointer) {
    dot.style.display = 'block';
    dot.style.left = overlay.pointer.left;
    dot.style.top = overlay.pointer.top;
  } else {
    dot.style.display = 'none';
  }
}

function applyOverlay(overlay) {
  pendingOverlay = overlay || null;
  renderOverlay(pendingOverlay);
}

function clearPicture() {
  ++frameSeq;
  hasLoadedPicture = false;
  pendingOverlay = null;
  if (lastBlobUrl) {
    URL.revokeObjectURL(lastBlobUrl);
    lastBlobUrl = null;
  }
  const image = byId('picture');
  if (image) {
    image.onload = null;
    image.onerror = null;
    image.removeAttribute('src');
  }
  const waiting = byId('waiting');
  if (waiting) waiting.hidden = false;
  renderOverlay(null);
}

function display(bytes, mime = 'image/jpeg', directDataUrl = '') {
  const image = byId('picture');
  if (!image) return;
  const safeDataUrl = typeof directDataUrl === 'string' && directDataUrl.startsWith('data:image/') ? directDataUrl : '';
  if (!safeDataUrl && !bytes) {
    clearPicture();
    return;
  }
  const seq = ++frameSeq;
  if (safeDataUrl) {
    image.onload = () => {
      if (seq !== frameSeq) return;
      if (image.naturalWidth > 0 && image.naturalHeight > 0) {
        if (lastBlobUrl) {
          URL.revokeObjectURL(lastBlobUrl);
          lastBlobUrl = null;
        }
        hasLoadedPicture = true;
        const waiting = byId('waiting');
        if (waiting) waiting.hidden = true;
        renderOverlay(pendingOverlay);
      }
    };
    image.onerror = () => {
      if (seq !== frameSeq) return;
      if (!hasLoadedPicture) {
        const waiting = byId('waiting');
        if (waiting) waiting.hidden = false;
        renderOverlay(null);
      }
    };
    image.src = safeDataUrl;
    return;
  }

  const nextBlob = URL.createObjectURL(new Blob([bytes], { type: mime || 'image/jpeg' }));
  image.onload = () => {
    if (seq !== frameSeq) {
      URL.revokeObjectURL(nextBlob);
      return;
    }
    if (lastBlobUrl && lastBlobUrl !== nextBlob) {
      URL.revokeObjectURL(lastBlobUrl);
    }
    lastBlobUrl = nextBlob;
    if (image.naturalWidth > 0 && image.naturalHeight > 0) {
      hasLoadedPicture = true;
      const waiting = byId('waiting');
      if (waiting) waiting.hidden = true;
      renderOverlay(pendingOverlay);
    }
  };
  image.onerror = () => {
    URL.revokeObjectURL(nextBlob);
    if (seq !== frameSeq) return;
    // Fallback to inline data: URL if blob: fails to decode (e.g. packaged app.asar opaque-origin quirks).
    const fallbackUrl = bytesToDataUrl(bytes, mime || 'image/jpeg');
    if (fallbackUrl) {
      display(null, mime, fallbackUrl);
      return;
    }
    if (!hasLoadedPicture) {
      const waiting = byId('waiting');
      if (waiting) waiting.hidden = false;
      renderOverlay(null);
    }
  };
  image.src = nextBlob;
}

ipcRenderer.on('monitor:state', (_, { activity, site, folded, reset, english, title, caption, waiting }) => {
  if (reset) clearPicture();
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
  if (payload && typeof payload === 'object' && !ArrayBuffer.isView(payload) && (payload.dataUrl || payload.bytes)) {
    pendingOverlay = payload.overlay || null;
    display(payload.bytes || null, payload.mime || 'image/jpeg', payload.dataUrl || '');
    if (hasLoadedPicture) renderOverlay(pendingOverlay);
    return;
  }
  display(payload, mime || 'image/jpeg', '');
});

ipcRenderer.on('monitor:overlay', (_, overlay) => applyOverlay(overlay || null));

window.addEventListener('DOMContentLoaded', () => {
  byId('fold').onclick = () => ipcRenderer.send('monitor:fold');
  byId('close').onclick = () => ipcRenderer.send('monitor:close');
});
