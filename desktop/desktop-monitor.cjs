// 外部 Windows 桌面窗口的独立置顶实时监看小窗（「小窗视奸」）：
// - 复用 browser-monitor.html 的无边框深色浮窗，始终不抢焦点（focusable: false + showInactive）；
// - 通过主进程已鉴权的 /api/v2/desktop/monitor-frame 低频采样单窗画面，不进模型截图上下文；
// - 默认当 Agent 在后台/遮挡状态操控外部应用时自动浮出，也可由用户一键显隐或本轮关闭。
const { BrowserWindow, screen } = require('electron');
const path = require('node:path');

const width = 392, height = 268, bar = 42;
const sampleIntervalMs = 220;
const autoShowDelayMs = 380;

function clampPct(value) {
  if (!Number.isFinite(value)) return 0;
  return Math.max(0, Math.min(100, value));
}

function computeOverlay(focus, bounds) {
  const b = bounds || focus?.targetBounds;
  let originX = 0, originY = 0, refW = 0, refH = 0;
  if (Array.isArray(b) && b.length === 4) {
    originX = Number(b[0]) || 0;
    originY = Number(b[1]) || 0;
    refW = Number(b[2]) || 0;
    refH = Number(b[3]) || 0;
  } else if (b && typeof b === 'object') {
    originX = Number(b.x) || 0;
    originY = Number(b.y) || 0;
    refW = Number(b.w ?? b.width) || 0;
    refH = Number(b.h ?? b.height) || 0;
  }
  if (refW <= 0 || refH <= 0) return null;

  let box = null;
  if (Array.isArray(focus?.elementBounds) && focus.elementBounds.length === 4) {
    const [rawX, rawY, rawW, rawH] = focus.elementBounds.map(Number);
    if (rawW > 0 && rawH > 0) {
      const relX = rawX >= originX && rawX <= originX + refW ? rawX - originX : rawX;
      const relY = rawY >= originY && rawY <= originY + refH ? rawY - originY : rawY;
      const leftPct = clampPct((relX / refW) * 100);
      const topPct = clampPct((relY / refH) * 100);
      const wPct = Math.max(1.5, Math.min(100 - leftPct, (rawW / refW) * 100));
      const hPct = Math.max(2, Math.min(100 - topPct, (rawH / refH) * 100));
      box = { left: `${leftPct}%`, top: `${topPct}%`, width: `${wPct}%`, height: `${hPct}%` };
    }
  }

  let pointer = null;
  if (Array.isArray(focus?.pointerXY) && focus.pointerXY.length === 2) {
    const [rawX, rawY] = focus.pointerXY.map(Number);
    const relX = rawX >= originX && rawX <= originX + refW ? rawX - originX : rawX;
    const relY = rawY >= originY && rawY <= originY + refH ? rawY - originY : rawY;
    pointer = { left: `${clampPct((relX / refW) * 100)}%`, top: `${clampPct((relY / refH) * 100)}%` };
  }
  return box || pointer ? { box, pointer } : null;
}

function parseDataUrl(dataUrl) {
  if (typeof dataUrl !== 'string') return null;
  const idx = dataUrl.indexOf(';base64,');
  if (!dataUrl.startsWith('data:') || idx <= 5) return null;
  return {
    mime: dataUrl.slice(5, idx),
    bytes: Buffer.from(dataUrl.slice(idx + 8), 'base64'),
  };
}

module.exports = function desktopMonitor({ getWindow, displayLanguage, request }) {
  let popup = null;
  let lastPosition = null;
  let ready = false;
  let showing = false;
  let folded = false;
  let pinned = false;
  let dismissedKey = '';
  let timer = null;
  let autoShowTimer = null;
  let sampling = false;
  let hasPicture = false;
  let lastLive = false;
  let revision = 0;
  let attachedHost = null;

  function onHostNavigation(event, _url, inPlace, mainFrame) {
    const isSameDoc = typeof inPlace === 'boolean' ? inPlace : Boolean(event?.isSameDocument);
    const isMain = typeof mainFrame === 'boolean' ? mainFrame : (event?.isMainFrame !== false);
    if (isMain && !isSameDoc) stop();
  }

  function onHostGone() {
    stop();
  }

  function detachHost() {
    if (attachedHost && !attachedHost.isDestroyed()) {
      try {
        attachedHost.webContents?.removeListener('did-start-navigation', onHostNavigation);
        attachedHost.webContents?.removeListener('render-process-gone', onHostGone);
        attachedHost.removeListener('closed', onHostGone);
      } catch {}
    }
    attachedHost = null;
  }

  function attachHost() {
    const host = getWindow?.();
    if (!host || host.isDestroyed()) {
      detachHost();
      return;
    }
    if (attachedHost === host) return;
    detachHost();
    attachedHost = host;
    host.webContents?.on('did-start-navigation', onHostNavigation);
    host.webContents?.on('render-process-gone', onHostGone);
    host.on('closed', onHostGone);
  }

  let current = {
    conversationId: '',
    runId: '',
    targetId: '',
    title: '',
    activity: '',
    focus: null,
    active: false,
  };

  function isTestHidden() {
    if (process.env.HARNESS_START_HIDDEN === '1') return true;
    const host = getWindow?.();
    if (!host || host.isDestroyed()) return true;
    try {
      if (host.webContents?.isOffscreen?.()) return true;
    } catch {}
    return false;
  }

  function clearAutoShow() {
    if (autoShowTimer) {
      clearTimeout(autoShowTimer);
      autoShowTimer = null;
    }
  }

  function pause() {
    ++revision;
    clearAutoShow();
    sampling = false;
    hasPicture = false;
    lastLive = false;
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
  }

  function rectOverlapArea(a, b) {
    const ix = Math.max(0, Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x));
    const iy = Math.max(0, Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y));
    return ix * iy;
  }

  function normalizeTargetBounds(tb) {
    if (Array.isArray(tb) && tb.length === 4) {
      return { x: Number(tb[0]) || 0, y: Number(tb[1]) || 0, w: Number(tb[2]) || 0, h: Number(tb[3]) || 0 };
    }
    if (tb && typeof tb === 'object') {
      return {
        x: Number(tb.x) || 0,
        y: Number(tb.y) || 0,
        w: Number(tb.w ?? tb.width) || 0,
        h: Number(tb.h ?? tb.height) || 0,
      };
    }
    return null;
  }

  function rectContainsPoint(r, px, py) {
    return px >= r.x && px <= r.x + r.w && py >= r.y && py <= r.y + r.h;
  }

  function currentAvoidPoint() {
    const ptr = current.focus?.pointerXY;
    if (Array.isArray(ptr) && ptr.length === 2) {
      const x = Number(ptr[0]), y = Number(ptr[1]);
      if (Number.isFinite(x) && Number.isFinite(y)) return { x, y };
    }
    const eb = current.focus?.elementBounds;
    if (Array.isArray(eb) && eb.length === 4) {
      const x = Number(eb[0]) + Number(eb[2]) / 2;
      const y = Number(eb[1]) + Number(eb[3]) / 2;
      if (Number.isFinite(x) && Number.isFinite(y)) return { x, y };
    }
    return null;
  }

  function place(win, { dodgePoint = false } = {}) {
    const host = getWindow?.();
    const refBounds = lastPosition || (host && !host.isDestroyed() ? host.getBounds() : { x: 0, y: 0, width: 800, height: 600 });
    const area = screen.getDisplayMatching(refBounds).workArea;
    const h = folded ? bar : height;
    const right = area.x + area.width - width;
    const bottom = area.y + area.height - h;
    const avoidPt = currentAvoidPoint();
    if (lastPosition && !dodgePoint) {
      const x = Math.max(area.x, Math.min(right, lastPosition.x));
      const y = Math.max(area.y, Math.min(bottom, lastPosition.y));
      const curRect = { x, y, w: width, h };
      if (!avoidPt || !rectContainsPoint(curRect, avoidPt.x, avoidPt.y)) {
        win.setBounds({ x, y, width, height: h });
        return;
      }
    }
    // 优先顺序：右下 -> 左下 -> 右上 -> 左上（把左上角留到最后，避免盖住微信/QQ/聊天的左上会话列表）
    const candidates = [
      { x: Math.max(area.x, right - 20), y: Math.max(area.y, bottom - 20), w: width, h },
      { x: area.x + 20, y: Math.max(area.y, bottom - 20), w: width, h },
      { x: Math.max(area.x, right - 20), y: area.y + 20, w: width, h },
      { x: area.x + 20, y: area.y + 20, w: width, h },
    ];
    const tb = normalizeTargetBounds(current.focus?.targetBounds);
    let chosen = candidates[0];
    let bestScore = Infinity;
    for (const c of candidates) {
      let score = tb && tb.w > 0 && tb.h > 0 ? rectOverlapArea(c, tb) : 0;
      if (avoidPt && rectContainsPoint(c, avoidPt.x, avoidPt.y)) {
        score += 1e12;
      }
      if (score < bestScore) {
        bestScore = score;
        chosen = c;
        if (score === 0) break;
      }
    }
    win.setBounds({ x: chosen.x, y: chosen.y, width, height: h });
  }

  function dodgeIfCoveringTarget(win) {
    if (!win || win.isDestroyed() || !showing) return;
    const avoidPt = currentAvoidPoint();
    if (!avoidPt) return;
    const b = win.getBounds();
    const curRect = { x: b.x, y: b.y, w: b.width, h: b.height };
    if (rectContainsPoint(curRect, avoidPt.x, avoidPt.y)) {
      place(win, { dodgePoint: true });
    }
  }

  function runKey() {
    return `${current.conversationId}:${current.runId || current.targetId}`;
  }

  function create() {
    attachHost();
    const win = new BrowserWindow({
      width,
      height,
      show: false,
      frame: false,
      resizable: false,
      focusable: false,
      alwaysOnTop: true,
      skipTaskbar: true,
      fullscreenable: false,
      backgroundColor: '#191817',
      webPreferences: {
        sandbox: true,
        contextIsolation: true,
        nodeIntegration: false,
        preload: path.join(__dirname, 'browser-monitor-preload.cjs'),
      },
    });
    popup = win;
    place(win);
    win.on('moved', () => {
      if (!win.isDestroyed()) lastPosition = win.getBounds();
    });
    win.webContents.ipc.on('monitor:fold', () => {
      if (!win.isDestroyed()) lastPosition = win.getBounds();
      folded = !folded;
      pause();
      place(win);
      render(true);
    });
    win.webContents.ipc.on('monitor:close', () => {
      dismissedKey = runKey();
      pinned = false;
      win.close();
    });
    win.on('close', () => {
      if (!win.isDestroyed()) lastPosition = win.getBounds();
    });
    win.on('closed', () => {
      if (popup === win) {
        pause();
        popup = null;
        ready = false;
        showing = false;
      }
    });
    win.webContents.once('did-finish-load', () => {
      ready = true;
      render(true);
    });
    void win.loadFile(path.join(__dirname, 'browser-monitor.html'));
  }

  async function sample(version) {
    if (version !== revision || !popup || popup.isDestroyed() || !showing || folded || !current.conversationId) {
      sampling = false;
      return;
    }
    sampling = true;
    try {
      const resp = await request({
        path: `/api/v2/desktop/monitor-frame?conversationId=${encodeURIComponent(current.conversationId)}&live=1`,
        method: 'GET',
      });
      if (version !== revision || !popup || popup.isDestroyed()) return;
      if (resp?.status === 200 && resp.body?.ok && resp.body.dataUrl) {
        const parsed = parseDataUrl(resp.body.dataUrl);
        if (parsed) {
          const nextLive = Boolean(resp.body.live);
          const liveChanged = nextLive !== lastLive;
          lastLive = nextLive;
          const focus = resp.body.focus || current.focus;
          if (focus && typeof focus === 'object') {
            const prevStage = String(current.focus?.stage || '');
            const prevLabel = String(current.focus?.label || '');
            const prevTitle = String(current.title || '');
            const nextStage = String(focus.stage || '');
            const nextLabel = String(focus.label || '');
            const nextTitle = String(focus.title || current.title || '');
            current.focus = focus;
            if (nextTitle) current.title = nextTitle;
            if (nextLabel) current.activity = nextLabel;
            if (nextStage !== prevStage || nextLabel !== prevLabel || nextTitle !== prevTitle || liveChanged) {
              pushHeaderState(false);
            }
          } else if (liveChanged) {
            pushHeaderState(false);
          }
          const overlay = computeOverlay(focus, resp.body.windowBounds);
          hasPicture = true;
          popup.webContents.send('monitor:picture', {
            bytes: parsed.bytes,
            mime: parsed.mime,
            overlay,
          });
        }
      }
    } catch {
      // 网络或窗口短暂不可采时保留上一帧，不打断采样循环
    } finally {
      if (version === revision && showing && !folded) {
        timer = setTimeout(() => void sample(version), sampleIntervalMs);
      } else {
        sampling = false;
      }
    }
  }

  function hide() {
    pause();
    if (popup && !popup.isDestroyed()) {
      popup.hide();
    }
    showing = false;
  }

  function stop() {
    detachHost();
    pause();
    pinned = false;
    current = {
      conversationId: '',
      runId: '',
      targetId: '',
      title: '',
      activity: '',
      focus: null,
      active: false,
    };
    if (popup && !popup.isDestroyed()) {
      popup.destroy();
    }
    popup = null;
    ready = false;
    showing = false;
  }

  function shouldShow() {
    if (isTestHidden()) return false;
    if (!current.active || !current.focus?.active || !current.targetId.startsWith('win:')) return false;
    if (dismissedKey && dismissedKey === runKey()) return false;
    if (pinned) return true;
    const vis = String(current.focus.overlayVisibility || '');
    const stage = String(current.focus.stage || '');
    // 点击前的短暂瞬态或刚归还态不自动弹新小窗，避免刚一点击就闪出又秒关、甚至遮挡目标窗口
    if (!showing && (stage === 'preparing' || stage === 'notice' || stage === 'borrowing' || stage === 'released')) {
      return false;
    }
    const host = getWindow?.();
    const hostBlurred = host && !host.isDestroyed() && (!host.isFocused() || host.isMinimized());
    // 仅在目标窗口持续被遮挡、最小化，或用户切走了 Modot 主窗时自动浮出实时小窗
    return vis === 'occluded' || vis === 'minimized' || !!hostBlurred;
  }

  function pushHeaderState(resetFrame = false) {
    if (!popup || popup.isDestroyed() || !ready) return;
    const english = displayLanguage?.().locale === 'en';
    const stageLabels = english
      ? {
          observing: 'Inspecting',
          preparing: 'Preparing action',
          notice: 'Taking input shortly · Move mouse or Esc to cancel',
          yielding: 'Input returned to you · Waiting for idle',
          borrowing: 'Modot using mouse & keyboard · Move/Esc to reclaim',
          released: 'Modot finished · Mouse & keyboard returned',
          acted: 'Acted',
          executed: 'Acted',
          verified: 'Verified',
        }
      : {
          observing: '正在查看窗口',
          preparing: '准备执行操作',
          notice: '即将接管键鼠 · 动鼠暂缓 / 按 Esc 取消',
          yielding: '键鼠已还给你 · 等你停手继续',
          borrowing: 'Modot 正在使用键鼠 · 动鼠或按 Esc 收回',
          released: 'Modot 已用完并归还键鼠',
          acted: '已执行操作',
          executed: '已执行操作',
          verified: '已确认结果',
        };
    const stage = String(current.focus?.stage || 'observing');
    const activity =
      (stage === 'notice' || stage === 'yielding' || stage === 'borrowing' || stage === 'released')
        ? (String(current.focus?.label || '').trim() || stageLabels[stage])
        : (current.activity || stageLabels[stage] || (english ? 'Desktop monitor' : '正在操控桌面'));
    const caption =
      stage === 'notice'
        ? (english ? 'Move / Esc to cancel' : '动鼠暂缓 / Esc 取消')
        : stage === 'borrowing'
          ? (english ? 'Modot using input' : 'Modot 正在用键鼠')
          : stage === 'yielding'
            ? (english ? 'Input is yours' : '键鼠已还给你')
            : stage === 'released'
              ? (english ? 'Input returned' : '已归还键鼠')
              : lastLive
                ? (english ? 'Live view' : '桌面实时画面')
                : (english ? 'Desktop monitor' : '桌面窗口监看');
    const waiting = current.focus?.windowState === 'minimized'
      ? (english ? 'Window minimized — waiting for frame…' : '窗口已最小化 · 等待实时画面…')
      : (english ? 'Waiting for live window…' : '等待窗口实时画面…');
    popup.webContents.send('monitor:state', {
      activity,
      site: current.title || current.targetId,
      folded,
      reset: Boolean(resetFrame && !hasPicture),
      english,
      title: english ? 'Modot · Desktop monitor' : 'Modot · 桌面监看',
      caption,
      waiting,
    });
  }

  function render(immediate = false) {
    if (!shouldShow()) {
      hide();
      return;
    }
    if (!pinned && !showing && !immediate) {
      if (!autoShowTimer) {
        autoShowTimer = setTimeout(() => {
          autoShowTimer = null;
          render(true);
        }, autoShowDelayMs);
      }
      return;
    }
    clearAutoShow();
    if (!popup || popup.isDestroyed()) {
      create();
      return;
    }
    if (!ready) return;
    pushHeaderState(!hasPicture && !sampling);
    const overlay = computeOverlay(current.focus, null);
    popup.webContents.send('monitor:overlay', overlay);
    if (!showing) {
      place(popup);
      popup.showInactive();
      showing = true;
    } else {
      dodgeIfCoveringTarget(popup);
    }
    if (!folded && !sampling && !timer) {
      sampling = true;
      timer = setTimeout(() => void sample(revision), 0);
    }
  }

  function status() {
    return {
      visible: Boolean(showing && popup && !popup.isDestroyed()),
      folded,
      pinned,
      dismissed: Boolean(dismissedKey && dismissedKey === runKey()),
      targetId: current.targetId || null,
    };
  }

  function command(body) {
    const op = String(body?.operation || 'status');
    if (op === 'status') return status();
    if (op === 'close' || op === 'stop') {
      stop();
      return status();
    }
    const conversationId = typeof body?.conversationId === 'string' ? body.conversationId : '';
    const runId = typeof body?.runId === 'string' ? body.runId : '';
    const focus = body?.focus && typeof body.focus === 'object' ? body.focus : null;
    const targetId = typeof focus?.targetId === 'string' ? focus.targetId : '';
    const isExternalWin = targetId.startsWith('win:');
    const active = Boolean(body?.active && focus?.active && focus?.stage !== 'cleared' && isExternalWin);

    if (op === 'toggle') {
      attachHost();
      if (showing && popup && !popup.isDestroyed()) {
        pinned = false;
        dismissedKey = `${conversationId}:${runId || targetId}`;
        hide();
        return status();
      }
      if (!isExternalWin || !conversationId) return status();
      dismissedKey = '';
      pinned = true;
      current = {
        conversationId,
        runId,
        targetId,
        title: String(focus.title || targetId),
        activity: String(focus.label || ''),
        focus,
        active: true,
      };
      render(true);
      return status();
    }

    if (op === 'sync') {
      if (!active || !conversationId) {
        if (current.active || showing) stop();
        return status();
      }
      attachHost();
      const switchedTarget = current.targetId && current.targetId !== targetId;
      current = {
        conversationId,
        runId,
        targetId,
        title: String(focus.title || targetId),
        activity: String(focus.label || ''),
        focus,
        active: true,
      };
      if (switchedTarget) pause();
      render(showing);
      return status();
    }

    return status();
  }

  return { command, status, close: stop };
};
