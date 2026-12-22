// 在 Modot 的网页不可见时，镜像当前操作的 WebContents。监看不走模型截图通道，
// 也不重新打开网址，因此能显示原页的滚动位置、动画、登录态和模拟指针。
const { BaseWindow, BrowserWindow, screen } = require('electron');
const path = require('node:path');

const width = 392, height = 268, bar = 42;
const hostEvents = ['focus', 'blur', 'minimize', 'restore', 'show', 'hide'];

module.exports = function browserMonitor({ isOnScreen, displayLanguage, macDesktopHost = null }) {
  let host, target, run, dismissed, popup, lastPosition;
  let folded = false, ready = false, showing = false, activity = '', english = false;
  let timer, revision = 0;
  let renderWindow, renderedTab = null, wasThrottled;

  function useNativeMacPanel() {
    return Boolean(
      (process.platform === 'darwin' || macDesktopHost?.forceNativePanel) &&
      macDesktopHost?.available?.() &&
      typeof macDesktopHost.monitorPanelSync === 'function'
    );
  }

  function computeRect() {
    const area = screen.getDisplayMatching(lastPosition || host.getBounds()).workArea;
    const h = folded ? bar : height;
    const right = area.x + area.width - width, bottom = area.y + area.height - h;
    const x = Math.max(area.x, Math.min(right, lastPosition?.x ?? right - 20));
    const y = Math.max(area.y, Math.min(bottom, lastPosition?.y ?? bottom - 20));
    return { x, y, width, height: h };
  }

  function pause() {
    ++revision;
    clearTimeout(timer);
    timer = null;
  }

  // Windows 上，显示过再 hide() 的主窗可能不再为新文档提供画面。
  // 只把正在监看的原视图交给从未显示的窗口，不重新加载网址或改变网页尺寸。
  function renderInBackground(tab) {
    if (renderedTab === tab) return;
    pause();
    if (renderedTab) {
      const { view } = renderedTab;
      renderWindow.contentView.removeChildView(view);
      if (!host.isDestroyed() && view.webContents && !view.webContents.isDestroyed()) {
        view.setVisible(isOnScreen(renderedTab) && !renderedTab.blocked);
        host.contentView.addChildView(view);
        // 网页自己弹出的子页可能启用了后台限速，交还时恢复它原来的设置。
        if (wasThrottled) view.webContents.setBackgroundThrottling(true);
      }
    }
    renderedTab = tab;
    if (tab) {
      if (!renderWindow) {
        const [width, height] = host.getContentSize();
        renderWindow = new BaseWindow({
          width, height, show: false, frame: false, focusable: false, skipTaskbar: true,
        });
      }
      wasThrottled = tab.view.webContents.getBackgroundThrottling();
      tab.view.setVisible(true);
      host.contentView.removeChildView(tab.view);
      renderWindow.contentView.addChildView(tab.view);
      // 换窗后重新应用网页的后台绘制设置。否则侧栏还没传来尺寸时，静态页可能一直没有首帧。
      tab.view.webContents.setBackgroundThrottling(false);
    } else {
      renderWindow.destroy();
      renderWindow = null;
    }
  }

  // 同时最多采一帧，收起、换页或退回前台时丢弃尚未返回的旧帧。
  async function sample(version) {
    const wc = target.view.webContents;
    try {
      const image = await wc.capturePage();
      if (version !== revision || image.isEmpty()) return;
      const frame = image.getSize().width > width * 2
        ? image.resize({ width: width * 2, quality: 'good' }) : image;
      const jpeg = frame.toJPEG(82);
      if (useNativeMacPanel()) {
        const res = await macDesktopHost.monitorPanelSync({
          panelId: 'browser',
          runKey: String(run || ''),
          show: true,
          live: true,
          imageBase64: jpeg.toString('base64'),
        });
        if (res?.dismissed) {
          dismissed = run;
          showing = false;
          pause();
          return;
        }
        if (typeof res?.folded === 'boolean') folded = res.folded;
        if (Array.isArray(res?.bounds) && res.bounds.length === 4) {
          lastPosition = { x: res.bounds[0], y: res.bounds[1], width: res.bounds[2], height: res.bounds[3] };
        }
      } else {
        popup.webContents.send('monitor:picture', jpeg);
      }
    } catch {
      if (version === revision && !useNativeMacPanel() && popup && !popup.isDestroyed()) {
        popup.webContents.send('monitor:picture', null);
      }
    } finally {
      if (version === revision && showing && (useNativeMacPanel() || !folded)) {
        timer = setTimeout(() => sample(version), 160);
      }
    }
  }

  function place(win) {
    win.setBounds(computeRect());
  }

  function create() {
    const win = new BrowserWindow({
      width, height, show: false, frame: false, resizable: false, focusable: false,
      alwaysOnTop: true, skipTaskbar: true, fullscreenable: false, backgroundColor: '#191817',
      ...(process.platform === 'darwin' ? { type: 'panel', acceptFirstMouse: true } : {}),
      webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false,
        preload: path.join(__dirname, 'browser-monitor-preload.cjs') },
    });
    if (process.platform === 'darwin') {
      try {
        win.setAlwaysOnTop(true, 'floating');
        win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
      } catch {}
      if (typeof macDesktopHost?.configureNonActivatingPanel === 'function') {
        void Promise.resolve(macDesktopHost.configureNonActivatingPanel(win)).catch(() => {});
      }
    }
    popup = win;
    place(win);
    win.on('moved', () => { lastPosition = win.getBounds(); });
    win.webContents.ipc.on('monitor:fold', () => {
      lastPosition = win.getBounds();
      folded = !folded;
      pause();
      place(win);
      sync();
    });
    win.webContents.ipc.on('monitor:close', () => win.close());
    win.on('close', () => {
      dismissed = run;
      lastPosition = win.getBounds();
    });
    win.on('closed', () => {
      if (popup === win) {
        pause();
        popup = null;
        ready = showing = false;
      }
    });
    win.webContents.once('did-finish-load', () => { ready = true; sync(); });
    void win.loadFile(path.join(__dirname, 'browser-monitor.html'));
  }

  function sync() {
    if (!target) return;
    if (target.blocked || target.view.webContents.isDestroyed() || host.isDestroyed()) return stop();
    renderInBackground(!host.isVisible() && !host.isMinimized() ? target : null);
    const foreground = host.isVisible() && !host.isMinimized() && host.isFocused() && isOnScreen(target);
    if (foreground || dismissed === run) {
      if (showing) {
        pause();
        if (useNativeMacPanel()) {
          void macDesktopHost.monitorPanelHide({ panelId: 'browser', destroy: false, resetDismissed: false }).catch(() => {});
        } else if (popup && !popup.isDestroyed()) {
          popup.hide();
        }
        showing = false;
      }
      return;
    }
    const wc = target.view.webContents;
    const site = URL.parse(wc.getURL())?.hostname || wc.getTitle();
    if (useNativeMacPanel()) {
      const wasShowing = showing;
      const rect = computeRect();
      showing = true;
      void macDesktopHost.monitorPanelSync({
        panelId: 'browser',
        runKey: String(run || ''),
        show: true,
        resetFrame: !timer,
        forcePlace: !wasShowing,
        bounds: [rect.x, rect.y, rect.width, rect.height],
        activity: activity || (english ? 'Browser monitor' : '正在操作网页'),
        site,
        caption: english ? 'Live view' : '网页实时画面',
        waiting: english ? 'Waiting for live page…' : '等待网页画面…',
      }).catch(() => {});
      if (!timer) timer = setTimeout(() => sample(revision), 0);
      return;
    }
    if (!popup) create();
    if (!ready) return;
    popup.webContents.send('monitor:state', { activity, site, folded, reset: !timer, english });
    if (!showing) {
      popup.showInactive();
      if (process.platform === 'darwin') {
        try { popup.moveTop(); } catch {}
        if (typeof macDesktopHost?.configureNonActivatingPanel === 'function') {
          void Promise.resolve(macDesktopHost.configureNonActivatingPanel(popup)).catch(() => {});
        }
      }
      showing = true;
    }
    if (!folded && !timer) timer = setTimeout(() => sample(revision), 0);
  }

  function follow(win, tab, spec) {
    if (process.env.HARNESS_START_HIDDEN === '1') return;
    if (host !== win) {
      stop();
      host = win;
      for (const event of hostEvents) host.on(event, sync);
    }
    if (target !== tab) pause();
    target = tab;
    run = spec.monitorRun || tab.id;
    activity = spec.highlight_label || spec.label || '';
    english = displayLanguage?.().locale === 'en';
    sync();
  }

  function stop(tab, owner) {
    if (!target || (tab && tab !== target) || (owner && owner !== run)) return;
    pause();
    for (const event of hostEvents) host.removeListener(event, sync);
    renderInBackground(null);
    target = host = null;
    if (useNativeMacPanel()) {
      void macDesktopHost.monitorPanelHide({ panelId: 'browser', destroy: false, resetDismissed: true }).catch(() => {});
    }
    if (popup) popup.destroy();
    ready = showing = folded = false;
  }
  return { follow, stop, sync, renders: tab => renderedTab === tab };
};
