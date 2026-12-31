// macOS 原生桌面主进程宿主（Codex 风格同进程托管）：
// - 直接在 Modot.app Electron 主进程内加载 mac-desktop-native.node（链接 libmodot_mac_desktop.dylib），
//   使 ScreenCaptureKit / AXUIElement / CGEvent / Apple Vision 全部归属 Modot.app 同一 PID，
//   彻底消除脱离主包的 CLI 子进程触发 macOS TCC -3801 的问题；
// - 同时为 Python 后端（经 /mac-desktop/* 鉴权回环桥）与独立悬浮小窗（desktop-monitor.cjs 同进程直读 SCStream）提供服务。
const fs = require('node:fs');
const path = require('node:path');

function parseMacTarget(targetId) {
  const raw = String(targetId || '');
  if (!raw.startsWith('mac:')) return null;
  const parts = raw.split(':');
  if (parts.length !== 3) return null;
  const pid = Number.parseInt(parts[1], 10);
  const windowNumber = Number.parseInt(parts[2], 10);
  if (!Number.isFinite(pid) || !Number.isFinite(windowNumber) || pid <= 0 || windowNumber <= 0) {
    return null;
  }
  return { pid, windowNumber };
}

function candidateAddonPaths(packageRoot) {
  const list = [];
  if (process.env.MODOT_MAC_DESKTOP_ADDON) {
    list.push(path.resolve(process.env.MODOT_MAC_DESKTOP_ADDON));
  }
  if (process.resourcesPath) {
    list.push(path.join(process.resourcesPath, 'app.asar.unpacked', 'backend', 'bin', 'mac-desktop-native.node'));
  }
  if (packageRoot) {
    const cleanRoot = String(packageRoot).replace(/app\.asar([/\\]?)$/, 'app.asar.unpacked$1');
    list.push(path.join(cleanRoot, 'backend', 'bin', 'mac-desktop-native.node'));
    list.push(path.join(path.dirname(cleanRoot), 'bin', 'mac-desktop-native.node'));
  }
  list.push(path.resolve(__dirname, '..', 'bin', 'mac-desktop-native.node'));
  return [...new Set(list)];
}

module.exports = function createMacDesktopHost({ packageRoot = '', loader = null } = {}) {
  let addon = null;
  let addonPath = '';
  let loadError = '';
  let loaded = false;

  function ensureLoaded() {
    if (loaded) return addon;
    loaded = true;
    if (process.platform !== 'darwin' && !loader && !process.env.MODOT_MAC_DESKTOP_ADDON) {
      loadError = 'non_darwin';
      return null;
    }
    if (typeof loader === 'function') {
      try {
        addon = loader();
        addonPath = '<injected>';
        return addon;
      } catch (err) {
        loadError = err?.message || String(err);
        addon = null;
        return null;
      }
    }
    for (const candidate of candidateAddonPaths(packageRoot)) {
      if (!fs.existsSync(candidate)) continue;
      try {
        // eslint-disable-next-line global-require, import/no-dynamic-require
        const mod = require(candidate);
        if (mod && typeof mod.call === 'function') {
          addon = mod;
          addonPath = candidate;
          loadError = '';
          return addon;
        }
      } catch (err) {
        loadError = err?.message || String(err);
      }
    }
    if (!loadError) loadError = 'mac_native_addon_missing';
    return null;
  }

  function available() {
    return Boolean(ensureLoaded());
  }

  function status() {
    const ok = available();
    return {
      ok,
      available: ok,
      platform: process.platform,
      hostPid: process.pid,
      hostMode: ok ? 'in_process_dylib' : 'unavailable',
      addonPath: addonPath || null,
      error: ok ? null : loadError || 'mac_native_addon_unavailable',
    };
  }

  async function call(method, params = {}) {
    const mod = ensureLoaded();
    if (!mod) {
      return {
        ok: false,
        errorCode: 'mac_native_addon_unavailable',
        error: loadError || 'macOS 主进程原生桌面扩展未加载',
      };
    }
    try {
      const payload = JSON.stringify({ method: String(method || ''), params: params || {} });
      const raw = await mod.call(payload);
      if (typeof raw === 'string') {
        return JSON.parse(raw);
      }
      if (raw && typeof raw === 'object') return raw;
      return { ok: false, errorCode: 'invalid_native_reply', error: 'macOS 原生桥返回格式无效' };
    } catch (err) {
      return {
        ok: false,
        errorCode: 'mac_native_call_failed',
        error: err?.message || String(err),
      };
    }
  }

  async function captureFrame(targetId, { maxWidth = 784 } = {}) {
    const parsed = parseMacTarget(targetId);
    if (!parsed) {
      return { ok: false, errorCode: 'invalid_target', error: `无效的 macOS 目标标识：${targetId}` };
    }
    return call('capture_frame', {
      pid: parsed.pid,
      windowNumber: parsed.windowNumber,
      max_width: Number(maxWidth) || 784,
    });
  }

  async function stopStream(targetId = '') {
    if (!addon) return { ok: true, skipped: true };
    const parsed = parseMacTarget(targetId);
    return call('stop_stream', parsed ? { windowNumber: parsed.windowNumber } : {});
  }

  async function configureNonActivatingPanel(win) {
    if (!win || win.isDestroyed?.() || !available()) {
      return { ok: false, skipped: true };
    }
    let viewPtr = '';
    try {
      const h = win.getNativeWindowHandle?.();
      if (Buffer.isBuffer(h) && h.length >= 8) {
        viewPtr = h.readBigUInt64LE(0).toString();
      }
    } catch {}
    let windowNumber = 0;
    try {
      const mid = String(win.getMediaSourceId?.() || '');
      const m = mid.match(/^window:(\d+):/);
      if (m) windowNumber = Number.parseInt(m[1], 10) || 0;
    } catch {}
    return call('configure_nonactivating_panel', { windowNumber, viewPtr });
  }

  async function monitorPanelSync(params = {}) {
    if (!available()) return { ok: false, skipped: true };
    return call('monitor_panel_sync', params);
  }

  async function monitorPanelSample(params = {}) {
    if (!available()) return { ok: false, skipped: true };
    return call('monitor_panel_sample', params);
  }

  async function monitorPanelHide(params = {}) {
    if (!addon) return { ok: true, skipped: true };
    return call('monitor_panel_hide', params);
  }

  async function monitorPanelStatus(panelId = 'desktop') {
    if (!available()) return { ok: false, skipped: true };
    return call('monitor_panel_status', { panelId });
  }

  function shutdown() {
    if (addon && typeof addon.shutdown === 'function') {
      try {
        addon.shutdown();
      } catch {}
    }
  }

  return {
    available,
    status,
    call,
    captureFrame,
    stopStream,
    configureNonActivatingPanel,
    monitorPanelSync,
    monitorPanelSample,
    monitorPanelHide,
    monitorPanelStatus,
    shutdown,
    parseMacTarget,
  };
};
