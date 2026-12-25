// 零服务器应用自检更新器（主进程专用，支持纯 Node 单元测试）：
// 1. 按应用自身 updateChannel（harness / clihub）严格隔离更新频道，绝不跨通道错推；
// 2. 优先拉取 GitHub Pages 静态清单（0 API 限流），失败依次回退 raw 分支与 GitHub Releases API（按 tag 前缀过滤）；
// 3. 仅信任 HTTPS 及受控下载域名，支持 HTTPS_PROXY 隧道代理，下载后强制核对 SHA-256 再交给系统安装程序。
const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const net = require("node:net");
const path = require("node:path");
const tls = require("node:tls");

const DEFAULT_REPO = "DOK14/Modot";
const DEFAULT_PAGES_BASE = "https://dok14.github.io/Modot";
const DEFAULT_RAW_BASE = "https://raw.githubusercontent.com/DOK14/Modot/gh-pages";
const DEFAULT_ALLOWED_HOSTS = Object.freeze([
  "github.com",
  "api.github.com",
  "objects.githubusercontent.com",
  "release-assets.githubusercontent.com",
  "github-releases.githubusercontent.com",
  "raw.githubusercontent.com",
  "dok14.github.io",
]);
const AUTO_CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000;
const MAX_MANIFEST_BYTES = 512 * 1024;
const MAX_INSTALLER_BYTES = 1024 * 1024 * 1024;
const MAX_REDIRECTS = 6;
const REQUEST_TIMEOUT_MS = 20_000;
const DOWNLOAD_TIMEOUT_MS = 10 * 60 * 1000;

function platformKey(platform = process.platform, arch = process.arch) {
  return `${platform}-${arch}`;
}

function normalizeChannel(raw) {
  return raw === "clihub" ? "clihub" : "harness";
}

function defaultUpdateConfig(channel) {
  const ch = normalizeChannel(channel);
  return {
    repo: DEFAULT_REPO,
    manifestUrls: [
      `${DEFAULT_PAGES_BASE}/updates/${ch}.json`,
      `${DEFAULT_RAW_BASE}/updates/${ch}.json`,
    ],
    releaseUrl: `https://github.com/${DEFAULT_REPO}/releases`,
    allowedHosts: [...DEFAULT_ALLOWED_HOSTS],
  };
}

function resolveProductIdentity(desktopDir = __dirname) {
  let pkg = {};
  try {
    pkg = JSON.parse(fs.readFileSync(path.join(desktopDir, "package.json"), "utf8"));
  } catch {}

  let clihubProduct = null;
  if (process.env.MODOT_PRODUCT === "clihub") {
    try {
      clihubProduct = JSON.parse(fs.readFileSync(path.join(desktopDir, "clihub", "product.json"), "utf8"));
    } catch {}
  }

  const effective = clihubProduct?.packageOverrides ? { ...pkg, ...clihubProduct.packageOverrides } : pkg;
  const appId = String(effective.appId || effective.build?.appId || "");
  const name = String(effective.name || "");
  const channel = normalizeChannel(
    effective.updateChannel ||
      (name === "modot-cli-hub" || appId === "org.modot.clihub.desktop" ? "clihub" : "harness"),
  );
  const productName =
    String(effective.productName || "").trim() ||
    (channel === "clihub" ? "Modot CLI Hub" : "Modot Harness");
  const version = String(effective.version || "0.0.0").trim();
  const baseCfg = defaultUpdateConfig(channel);
  const customCfg = effective.updateConfig && typeof effective.updateConfig === "object" ? effective.updateConfig : {};
  const repo = typeof customCfg.repo === "string" && /^[A-Za-z0-9._-]+\/[A-Za-z0-9._-]+$/.test(customCfg.repo)
    ? customCfg.repo
    : baseCfg.repo;

  const envManifest = String(process.env.MODOT_UPDATE_MANIFEST_URL || "").trim();
  const manifestUrls = envManifest
    ? [envManifest]
    : Array.isArray(customCfg.manifestUrls) && customCfg.manifestUrls.length
      ? customCfg.manifestUrls.filter((u) => typeof u === "string" && u.trim()).map((u) => u.trim())
      : baseCfg.manifestUrls;

  const allowedHosts = new Set(baseCfg.allowedHosts);
  if (Array.isArray(customCfg.allowedHosts)) {
    for (const h of customCfg.allowedHosts) {
      if (typeof h === "string" && h.trim()) allowedHosts.add(h.trim().toLowerCase());
    }
  }
  for (const rawUrl of manifestUrls) {
    try {
      const parsed = new URL(rawUrl);
      allowedHosts.add(parsed.hostname.toLowerCase());
    } catch {}
  }

  const releaseUrl =
    typeof customCfg.releaseUrl === "string" && customCfg.releaseUrl.trim()
      ? customCfg.releaseUrl.trim()
      : `https://github.com/${repo}/releases`;

  return {
    channel,
    productName,
    version,
    repo,
    manifestUrls,
    releaseUrl,
    allowedHosts: [...allowedHosts],
    usingEnvOverride: Boolean(envManifest),
  };
}

function parseSemver(raw) {
  const cleaned = String(raw || "")
    .trim()
    .replace(/^(?:clihub-|harness-)?v/i, "");
  const match = /^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/.exec(cleaned);
  if (!match) return null;
  const pre = match[4]
    ? match[4].split(".").map((part) => (/^\d+$/.test(part) ? Number(part) : part))
    : [];
  return { major: Number(match[1]), minor: Number(match[2]), patch: Number(match[3]), pre };
}

function compareSemver(aRaw, bRaw) {
  const a = parseSemver(aRaw);
  const b = parseSemver(bRaw);
  if (!a || !b) return 0;
  for (const key of ["major", "minor", "patch"]) {
    if (a[key] !== b[key]) return a[key] > b[key] ? 1 : -1;
  }
  if (a.pre.length === 0 && b.pre.length === 0) return 0;
  if (a.pre.length === 0) return 1;
  if (b.pre.length === 0) return -1;
  const len = Math.max(a.pre.length, b.pre.length);
  for (let i = 0; i < len; i += 1) {
    if (i >= a.pre.length) return -1;
    if (i >= b.pre.length) return 1;
    const x = a.pre[i];
    const y = b.pre[i];
    if (x === y) continue;
    const xNum = typeof x === "number";
    const yNum = typeof y === "number";
    if (xNum && yNum) return x > y ? 1 : -1;
    if (xNum !== yNum) return xNum ? -1 : 1;
    return String(x) > String(y) ? 1 : -1;
  }
  return 0;
}

function isLocalhostAllowed() {
  return process.env.MODOT_UPDATE_ALLOW_LOCALHOST === "1";
}

function assertTrustedUrl(rawUrl, allowedHosts) {
  let url;
  try {
    url = new URL(String(rawUrl || ""));
  } catch {
    throw Error("更新地址格式无效");
  }
  if (url.username || url.password) throw Error("更新地址不允许包含凭据");
  const host = url.hostname.toLowerCase();
  const local = host === "127.0.0.1" || host === "localhost" || host === "::1";
  if (url.protocol === "http:") {
    if (!local || !isLocalhostAllowed()) throw Error("更新地址必须使用 HTTPS");
  } else if (url.protocol !== "https:") {
    throw Error("更新地址协议不受支持");
  }
  const allowSet = new Set((allowedHosts || DEFAULT_ALLOWED_HOSTS).map((h) => h.toLowerCase()));
  if (!local && !allowSet.has(host)) {
    throw Error(`更新下载域名不在信任白名单内：${host}`);
  }
  return url;
}

function validateFileName(fileName) {
  if (
    typeof fileName !== "string" ||
    !/^[A-Za-z0-9._-]{1,180}\.(?:exe|dmg|zip)$/i.test(fileName) ||
    fileName.includes("..")
  ) {
    throw Error("安装包文件名无效");
  }
  return fileName;
}

function validateSha256(value) {
  if (value === undefined || value === null || value === "") return "";
  const text = String(value).trim().toLowerCase();
  if (!/^[0-9a-f]{64}$/.test(text)) throw Error("更新清单中的 SHA-256 摘要格式无效");
  return text;
}

function resolveProxyUrl(targetUrl) {
  const host = targetUrl.hostname.toLowerCase();
  if (host === "127.0.0.1" || host === "localhost" || host === "::1") return null;
  const noProxy = String(process.env.NO_PROXY || process.env.no_proxy || "");
  if (noProxy) {
    for (const item of noProxy.split(",")) {
      const rule = item.trim().toLowerCase().replace(/^\./, "");
      if (rule && (host === rule || host.endsWith("." + rule))) return null;
    }
  }
  const raw =
    targetUrl.protocol === "https:"
      ? process.env.HTTPS_PROXY || process.env.https_proxy || process.env.HTTP_PROXY || process.env.http_proxy
      : process.env.HTTP_PROXY || process.env.http_proxy;
  if (!raw || !raw.trim()) return null;
  try {
    const parsed = new URL(raw.trim());
    if (parsed.protocol === "http:" || parsed.protocol === "https:") return parsed;
  } catch {}
  return null;
}

function openRequestStream(url, { headers, timeoutMs, signal }, onResponse, onError) {
  const proxy = resolveProxyUrl(url);
  if (!proxy || url.protocol === "http:") {
    const mod = url.protocol === "https:" ? https : http;
    const req = mod.request(
      {
        protocol: url.protocol,
        hostname: url.hostname,
        port: url.port || (url.protocol === "https:" ? 443 : 80),
        path: url.pathname + url.search,
        method: "GET",
        headers,
        timeout: timeoutMs,
      },
      onResponse,
    );
    req.on("timeout", () => req.destroy(Error("请求超时")));
    req.on("error", onError);
    if (signal) {
      if (signal.aborted) {
        req.destroy(Error("已取消"));
        return;
      }
      signal.addEventListener("abort", () => req.destroy(Error("已取消")), { once: true });
    }
    req.end();
    return;
  }

  // 通过 HTTP CONNECT 代理隧道发起 HTTPS 请求，兼容国内代理环境。
  const targetPort = Number(url.port) || 443;
  const proxyAuth =
    proxy.username || proxy.password
      ? "Basic " + Buffer.from(`${decodeURIComponent(proxy.username)}:${decodeURIComponent(proxy.password)}`).toString("base64")
      : "";
  const connectHeaders = {
    Host: `${url.hostname}:${targetPort}`,
    ...(proxyAuth ? { "Proxy-Authorization": proxyAuth } : {}),
  };
  const proxyMod = proxy.protocol === "https:" ? https : http;
  const connectReq = proxyMod.request({
    hostname: proxy.hostname,
    port: proxy.port || (proxy.protocol === "https:" ? 443 : 80),
    method: "CONNECT",
    path: `${url.hostname}:${targetPort}`,
    headers: connectHeaders,
    timeout: timeoutMs,
  });
  let aborted = false;
  const onAbort = () => {
    aborted = true;
    connectReq.destroy(Error("已取消"));
  };
  if (signal) {
    if (signal.aborted) return onError(Error("已取消"));
    signal.addEventListener("abort", onAbort, { once: true });
  }
  connectReq.on("timeout", () => connectReq.destroy(Error("代理连接超时")));
  connectReq.on("error", onError);
  connectReq.on("connect", (res, socket) => {
    if (aborted) {
      socket.destroy();
      return;
    }
    if (res.statusCode !== 200) {
      socket.destroy();
      onError(Error(`代理隧道建立失败（HTTP ${res.statusCode}）`));
      return;
    }
    const tlsSocket = tls.connect({ socket, servername: url.hostname });
    const req = https.request(
      {
        hostname: url.hostname,
        port: targetPort,
        path: url.pathname + url.search,
        method: "GET",
        headers,
        createConnection: () => tlsSocket,
        timeout: timeoutMs,
      },
      onResponse,
    );
    req.on("timeout", () => req.destroy(Error("请求超时")));
    req.on("error", onError);
    if (signal) {
      signal.addEventListener("abort", () => req.destroy(Error("已取消")), { once: true });
    }
    req.end();
  });
  connectReq.end();
}

function fetchBuffer(rawUrl, { allowedHosts, headers = {}, maxBytes = MAX_MANIFEST_BYTES, timeoutMs = REQUEST_TIMEOUT_MS, signal } = {}, redirects = 0) {
  return new Promise((resolve, reject) => {
    let url;
    try {
      url = assertTrustedUrl(rawUrl, allowedHosts);
    } catch (err) {
      return reject(err);
    }
    const reqHeaders = {
      "User-Agent": "Modot-Desktop-Updater/1.0",
      Accept: "application/json, text/plain, */*",
      ...headers,
    };
    openRequestStream(
      url,
      { headers: reqHeaders, timeoutMs, signal },
      (res) => {
        const status = res.statusCode || 0;
        if (status >= 300 && status < 400 && res.headers.location) {
          res.resume();
          if (redirects >= MAX_REDIRECTS) return reject(Error("更新地址重定向次数过多"));
          let next;
          try {
            next = new URL(res.headers.location, url).href;
          } catch {
            return reject(Error("无效的重定向地址"));
          }
          fetchBuffer(next, { allowedHosts, headers, maxBytes, timeoutMs, signal }, redirects + 1).then(resolve, reject);
          return;
        }
        if (status !== 200) {
          res.resume();
          return reject(Error(`HTTP ${status}`));
        }
        const chunks = [];
        let total = 0;
        res.on("data", (chunk) => {
          total += chunk.length;
          if (total > maxBytes) {
            res.destroy(Error("更新清单体积超限"));
            return;
          }
          chunks.push(chunk);
        });
        res.on("end", () => resolve(Buffer.concat(chunks)));
        res.on("error", reject);
      },
      reject,
    );
  });
}

function hashFileSha256(filePath) {
  return new Promise((resolve, reject) => {
    const hash = crypto.createHash("sha256");
    const stream = fs.createReadStream(filePath);
    stream.on("data", (chunk) => hash.update(chunk));
    stream.on("error", reject);
    stream.on("end", () => resolve(hash.digest("hex").toLowerCase()));
  });
}

function downloadFileToPath(rawUrl, destPath, { allowedHosts, expectedSha256 = "", onProgress, signal, timeoutMs = DOWNLOAD_TIMEOUT_MS } = {}, redirects = 0) {
  return new Promise((resolve, reject) => {
    let url;
    try {
      url = assertTrustedUrl(rawUrl, allowedHosts);
    } catch (err) {
      return reject(err);
    }
    const reqHeaders = { "User-Agent": "Modot-Desktop-Updater/1.0" };
    let activeRes = null;
    let out = null;
    let partPath = "";
    let finished = false;
    const cleanupPart = () => {
      if (!partPath) return;
      const target = partPath;
      partPath = "";
      try { fs.rmSync(target, { force: true }); } catch {}
    };
    const fail = (err) => {
      if (finished) return;
      finished = true;
      const stream = out;
      out = null;
      const res = activeRes;
      activeRes = null;
      try { res?.destroy(); } catch {}
      if (stream) {
        let settled = false;
        const finishReject = () => {
          if (settled) return;
          settled = true;
          clearTimeout(fallbackTimer);
          cleanupPart();
          reject(err);
        };
        const fallbackTimer = setTimeout(finishReject, 500);
        if (typeof fallbackTimer.unref === "function") fallbackTimer.unref();
        if (stream.closed) {
          finishReject();
        } else {
          stream.once("close", finishReject);
          stream.once("error", () => {});
          try { stream.destroy(); } catch { finishReject(); }
        }
        return;
      }
      cleanupPart();
      reject(err);
    };
    openRequestStream(
      url,
      { headers: reqHeaders, timeoutMs, signal },
      (res) => {
        if (finished) {
          res.resume();
          return;
        }
        const status = res.statusCode || 0;
        if (status >= 300 && status < 400 && res.headers.location) {
          res.resume();
          if (redirects >= MAX_REDIRECTS) return fail(Error("下载重定向次数过多"));
          let next;
          try {
            next = new URL(res.headers.location, url).href;
          } catch {
            return fail(Error("无效的下载重定向地址"));
          }
          downloadFileToPath(
            next,
            destPath,
            { allowedHosts, expectedSha256, onProgress, signal, timeoutMs },
            redirects + 1,
          ).then(resolve, reject);
          return;
        }
        if (status !== 200) {
          res.resume();
          return fail(Error(`下载失败（HTTP ${status}）`));
        }
        const total = Number(res.headers["content-length"] || 0);
        if (total > MAX_INSTALLER_BYTES) {
          res.resume();
          return fail(Error("安装包体积超出允许上限"));
        }
        activeRes = res;
        try {
          fs.mkdirSync(path.dirname(destPath), { recursive: true });
          partPath = `${destPath}.partial-${process.pid}-${Date.now()}`;
          out = fs.createWriteStream(partPath);
        } catch (err) {
          return fail(err);
        }
        const hash = crypto.createHash("sha256");
        let received = 0;
        res.on("data", (chunk) => {
          if (finished || !out) return;
          received += chunk.length;
          if (received > MAX_INSTALLER_BYTES) {
            fail(Error("安装包体积超出允许上限"));
            return;
          }
          hash.update(chunk);
          if (!out.write(chunk)) {
            res.pause();
            out.once("drain", () => {
              if (!finished) res.resume();
            });
          }
          if (onProgress) onProgress({ received, total });
        });
        res.on("error", fail);
        res.on("aborted", () => fail(Error("下载连接被中断")));
        res.on("close", () => {
          if (!finished && !res.complete) {
            fail(Error("下载提前中断，已丢弃不完整文件"));
          }
        });
        out.on("error", fail);
        res.on("end", () => {
          if (finished || !out) return;
          if (!res.complete || (total > 0 && received !== total)) {
            fail(Error("安装包下载不完整，已自动丢弃截断文件"));
            return;
          }
          const stream = out;
          stream.once("close", () => {
            if (finished) return;
            const actualSha = hash.digest("hex").toLowerCase();
            if (expectedSha256 && actualSha !== expectedSha256.toLowerCase()) {
              fail(Error("安装包 SHA-256 校验未通过，已自动丢弃损坏文件"));
              return;
            }
            try {
              fs.rmSync(destPath, { force: true });
              fs.renameSync(partPath, destPath);
              partPath = "";
            } catch (err) {
              fail(err);
              return;
            }
            finished = true;
            out = null;
            activeRes = null;
            resolve({ path: destPath, size: received, sha256: actualSha });
          });
          stream.end();
        });
      },
      fail,
    );
  });
}

function validateManifest(raw, expectedChannel, allowedHosts) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw Error("更新清单格式无效");
  if (raw.channel !== expectedChannel) {
    throw Error(`更新频道不匹配（清单为 ${String(raw.channel || "未知")}，当前应用为 ${expectedChannel}）`);
  }
  const version = String(raw.version || "").trim();
  if (!parseSemver(version)) throw Error(`更新清单版本号无效：${version}`);
  const releaseUrl = raw.releaseUrl ? assertTrustedUrl(raw.releaseUrl, allowedHosts).href : "";
  const platforms = {};
  if (raw.platforms && typeof raw.platforms === "object") {
    for (const [key, item] of Object.entries(raw.platforms)) {
      if (!item || typeof item !== "object") continue;
      if (!item.url) continue;
      const url = assertTrustedUrl(item.url, allowedHosts).href;
      const fileName = validateFileName(item.fileName || path.posix.basename(new URL(url).pathname));
      const sha256 = validateSha256(item.sha256);
      const mirrors = Array.isArray(item.mirrors)
        ? item.mirrors
            .filter((m) => typeof m === "string" && m.trim())
            .map((m) => assertTrustedUrl(m.trim(), allowedHosts).href)
        : [];
      const size = Number.isFinite(Number(item.size)) && Number(item.size) > 0 ? Number(item.size) : 0;
      platforms[key] = { fileName, url, mirrors, sha256, size };
    }
  }
  return {
    schemaVersion: Number(raw.schemaVersion || 1),
    channel: expectedChannel,
    productName: String(raw.productName || "").trim(),
    version,
    tag: String(raw.tag || "").trim(),
    publishedAt: String(raw.publishedAt || "").trim(),
    releaseUrl,
    notes: String(raw.notes || "").trim().slice(0, 8000),
    platforms,
  };
}

function parseSha256Sums(text) {
  const map = new Map();
  for (const line of String(text || "").split(/\r?\n/)) {
    const m = /^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$/.exec(line);
    if (m) map.set(path.posix.basename(m[2]), m[1].toLowerCase());
  }
  return map;
}

function extractTagVersionForChannel(tagName, channel) {
  const tag = String(tagName || "").trim();
  if (channel === "clihub") {
    const m = /^clihub-v(.+)$/i.exec(tag);
    return m && parseSemver(m[1]) ? m[1] : null;
  }
  // Harness 频道严格排除 clihub-* tag，接受 harness-vX.Y.Z 或纯 vX.Y.Z
  if (/^clihub-/i.test(tag)) return null;
  const m = /^(?:harness-)?v(.+)$/i.exec(tag);
  return m && parseSemver(m[1]) ? m[1] : null;
}

async function fetchFromGitHubReleasesApi(identity, { signal, apiBaseUrl = "https://api.github.com" } = {}) {
  const url = `${apiBaseUrl.replace(/\/$/, "")}/repos/${identity.repo}/releases?per_page=25`;
  const buf = await fetchBuffer(url, {
    allowedHosts: identity.allowedHosts,
    headers: { Accept: "application/vnd.github+json" },
    signal,
  });
  const list = JSON.parse(buf.toString("utf8"));
  if (!Array.isArray(list)) throw Error("GitHub Releases 响应格式无效");

  let best = null;
  for (const rel of list) {
    if (!rel || rel.draft || rel.prerelease) continue;
    const ver = extractTagVersionForChannel(rel.tag_name, identity.channel);
    if (!ver) continue;
    if (!best || compareSemver(ver, best.version) > 0) {
      best = { rel, version: ver };
    }
  }
  if (!best) throw Error(`未在仓库中找到 ${identity.channel} 频道的已发布版本`);

  const { rel, version } = best;
  const assets = Array.isArray(rel.assets) ? rel.assets : [];

  // 若该 Release 附带了 <channel>-update.json，优先直接采用它。
  const manifestAsset = assets.find((a) => a && a.name === `${identity.channel}-update.json` && a.browser_download_url);
  if (manifestAsset) {
    const mbuf = await fetchBuffer(manifestAsset.browser_download_url, {
      allowedHosts: identity.allowedHosts,
      signal,
    });
    return validateManifest(JSON.parse(mbuf.toString("utf8")), identity.channel, identity.allowedHosts);
  }

  // 否则自动从 Release 资产提取各平台安装包与可选 SHA256SUMS.txt。
  let sums = new Map();
  const sumAsset = assets.find((a) => a && /^sha256sums\.txt$/i.test(String(a.name || "")) && a.browser_download_url);
  if (sumAsset) {
    try {
      const sbuf = await fetchBuffer(sumAsset.browser_download_url, {
        allowedHosts: identity.allowedHosts,
        maxBytes: 64 * 1024,
        signal,
      });
      sums = parseSha256Sums(sbuf.toString("utf8"));
    } catch {}
  }

  const platforms = {};
  for (const asset of assets) {
    if (!asset || typeof asset.name !== "string" || !asset.browser_download_url) continue;
    const name = asset.name;
    const lower = name.toLowerCase();
    let key = null;
    if (lower.endsWith(".exe") && !lower.includes("uninstaller")) {
      key = lower.includes("arm64") ? "win32-arm64" : "win32-x64";
    } else if (lower.endsWith(".dmg")) {
      key = lower.includes("x64") || lower.includes("intel") ? "darwin-x64" : "darwin-arm64";
    }
    if (!key || platforms[key]) continue;
    try {
      const safeName = validateFileName(name);
      const safeUrl = assertTrustedUrl(asset.browser_download_url, identity.allowedHosts).href;
      platforms[key] = {
        fileName: safeName,
        url: safeUrl,
        mirrors: [],
        sha256: sums.get(safeName) || "",
        size: Number(asset.size || 0),
      };
    } catch {}
  }

  return validateManifest(
    {
      schemaVersion: 1,
      channel: identity.channel,
      productName: identity.productName,
      version,
      tag: String(rel.tag_name || ""),
      publishedAt: String(rel.published_at || ""),
      releaseUrl: rel.html_url || identity.releaseUrl,
      notes: String(rel.body || ""),
      platforms,
    },
    identity.channel,
    identity.allowedHosts,
  );
}

function createUpdater({
  desktopDir = __dirname,
  userDataDir,
  platform = process.platform,
  arch = process.arch,
  githubApiBaseUrl = "https://api.github.com",
  openPath,
  showItemInFolder,
  openExternal,
  onStateChange,
} = {}) {
  const identity = resolveProductIdentity(desktopDir);
  const currentPlatform = platformKey(platform, arch);
  const prefsFile = userDataDir ? path.join(userDataDir, "app-update-prefs.json") : null;
  const downloadsDir = userDataDir ? path.join(userDataDir, "updates") : null;

  let prefs = { autoCheck: true, dismissedVersion: "", lastCheckedAt: 0 };
  if (prefsFile) {
    try {
      const loaded = JSON.parse(fs.readFileSync(prefsFile, "utf8"));
      if (loaded && typeof loaded === "object") {
        if (typeof loaded.autoCheck === "boolean") prefs.autoCheck = loaded.autoCheck;
        if (typeof loaded.dismissedVersion === "string") prefs.dismissedVersion = loaded.dismissedVersion;
        if (typeof loaded.lastCheckedAt === "number" && Number.isFinite(loaded.lastCheckedAt)) {
          prefs.lastCheckedAt = loaded.lastCheckedAt;
        }
      }
    } catch {}
  }

  function savePrefs() {
    if (!prefsFile) return;
    try {
      fs.mkdirSync(path.dirname(prefsFile), { recursive: true });
      const tmp = `${prefsFile}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify(prefs, null, 2));
      fs.renameSync(tmp, prefsFile);
    } catch {}
  }

  let state = {
    channel: identity.channel,
    productName: identity.productName,
    currentVersion: identity.version,
    platform: currentPlatform,
    repo: identity.repo,
    releaseUrl: identity.releaseUrl,
    autoCheck: prefs.autoCheck,
    dismissedVersion: prefs.dismissedVersion,
    lastCheckedAt: prefs.lastCheckedAt,
    status: "idle", // idle | checking | up-to-date | available | downloading | downloaded | error
    latest: null,
    asset: null,
    source: "",
    progress: null,
    downloadedPath: "",
    downloadedSha256: "",
    error: "",
  };

  let checkPromise = null;
  let downloadController = null;
  let startupTimer = null;

  function snapshot() {
    return {
      ...state,
      autoCheck: prefs.autoCheck,
      dismissedVersion: prefs.dismissedVersion,
      lastCheckedAt: prefs.lastCheckedAt,
      latest: state.latest ? { ...state.latest } : null,
      asset: state.asset ? { ...state.asset, mirrors: [...state.asset.mirrors] } : null,
      progress: state.progress ? { ...state.progress } : null,
    };
  }

  function updateState(patch) {
    state = { ...state, ...patch };
    if (typeof onStateChange === "function") {
      try {
        onStateChange(snapshot());
      } catch {}
    }
    return snapshot();
  }

  async function fetchManifest({ signal } = {}) {
    const errors = [];
    for (const url of identity.manifestUrls) {
      try {
        const buf = await fetchBuffer(url, { allowedHosts: identity.allowedHosts, signal });
        const manifest = validateManifest(JSON.parse(buf.toString("utf8")), identity.channel, identity.allowedHosts);
        return { manifest, source: url };
      } catch (err) {
        errors.push(`${url}: ${err.message}`);
      }
    }
    if (!identity.usingEnvOverride) {
      try {
        const manifest = await fetchFromGitHubReleasesApi(identity, { signal, apiBaseUrl: githubApiBaseUrl });
        return { manifest, source: "github-releases-api" };
      } catch (err) {
        errors.push(`github-api: ${err.message}`);
      }
    }
    throw Error(errors[errors.length - 1] || "无法连接到更新源");
  }

  async function check({ manual = true } = {}) {
    if (downloadController) return snapshot();
    if (checkPromise) return checkPromise;
    if (!manual && !prefs.autoCheck) return snapshot();
    if (!manual && prefs.lastCheckedAt && Date.now() - prefs.lastCheckedAt < AUTO_CHECK_INTERVAL_MS) {
      return snapshot();
    }
    updateState({ status: "checking", error: "" });
    checkPromise = (async () => {
      try {
        const { manifest, source } = await fetchManifest();
        if (downloadController) return snapshot();
        prefs.lastCheckedAt = Date.now();
        savePrefs();
        const newer = compareSemver(manifest.version, identity.version) > 0;
        const asset = manifest.platforms[currentPlatform] || null;
        if (!newer) {
          if (downloadController) return snapshot();
          return updateState({
            status: "up-to-date",
            latest: {
              version: manifest.version,
              tag: manifest.tag,
              publishedAt: manifest.publishedAt,
              releaseUrl: manifest.releaseUrl || identity.releaseUrl,
              notes: manifest.notes,
            },
            asset,
            source,
            error: "",
          });
        }
        // 如果之前已经下载好同版本且文件还在，直接保持 downloaded 状态
        let downloadedPath = "";
        let downloadedSha256 = "";
        if (downloadsDir && asset) {
          const candidate = path.join(downloadsDir, asset.fileName);
          if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
            if (!asset.sha256) {
              downloadedPath = candidate;
            } else {
              const digest = await hashFileSha256(candidate);
              if (digest === asset.sha256) {
                downloadedPath = candidate;
                downloadedSha256 = digest;
              }
            }
          }
        }
        if (downloadController) return snapshot();
        return updateState({
          status: downloadedPath ? "downloaded" : "available",
          latest: {
            version: manifest.version,
            tag: manifest.tag,
            publishedAt: manifest.publishedAt,
            releaseUrl: manifest.releaseUrl || identity.releaseUrl,
            notes: manifest.notes,
          },
          asset,
          source,
          downloadedPath,
          downloadedSha256,
          progress: null,
          error: "",
        });
      } catch (err) {
        if (downloadController) return snapshot();
        return updateState({
          status: "error",
          error: manual ? `检查更新失败：${err.message}` : "",
        });
      } finally {
        checkPromise = null;
      }
    })();
    return checkPromise;
  }

  async function download() {
    if (downloadController) return snapshot();
    if (!state.asset || !state.latest) {
      const checked = await check({ manual: true });
      if (checked.status !== "available" && checked.status !== "downloaded") return checked;
    }
    if (state.status === "downloaded" && state.downloadedPath && fs.existsSync(state.downloadedPath)) {
      return snapshot();
    }
    const asset = state.asset;
    if (!asset) {
      return updateState({
        status: "error",
        error: `当前平台（${currentPlatform}）暂未提供直链安装包，请前往 Releases 页面手动下载。`,
      });
    }
    if (!downloadsDir) throw Error("未配置更新下载目录");
    const destPath = path.join(downloadsDir, validateFileName(asset.fileName));
    const urls = [asset.url, ...(asset.mirrors || [])];
    downloadController = new AbortController();
    let lastProgressPush = 0;
    updateState({ status: "downloading", progress: { received: 0, total: asset.size || 0, percent: 0 }, error: "" });
    try {
      let lastError = null;
      for (const candidateUrl of urls) {
        if (downloadController.signal.aborted) throw Error("已取消下载");
        try {
          const result = await downloadFileToPath(candidateUrl, destPath, {
            allowedHosts: identity.allowedHosts,
            expectedSha256: asset.sha256,
            signal: downloadController.signal,
            onProgress: ({ received, total }) => {
              const now = Date.now();
              if (now - lastProgressPush < 120 && (!total || received < total)) return;
              lastProgressPush = now;
              const effectiveTotal = total || asset.size || 0;
              const percent = effectiveTotal > 0 ? Math.min(100, Math.round((received / effectiveTotal) * 100)) : 0;
              updateState({ progress: { received, total: effectiveTotal, percent } });
            },
          });
          return updateState({
            status: "downloaded",
            downloadedPath: result.path,
            downloadedSha256: result.sha256,
            progress: { received: result.size, total: result.size, percent: 100 },
            error: "",
          });
        } catch (err) {
          lastError = err;
          if (downloadController.signal.aborted) break;
        }
      }
      throw lastError || Error("下载未完成");
    } catch (err) {
      const aborted = downloadController?.signal?.aborted;
      return updateState({
        status: aborted ? "available" : "error",
        progress: null,
        error: aborted ? "" : `下载更新失败：${err.message}`,
      });
    } finally {
      downloadController = null;
    }
  }

  function cancelDownload() {
    if (downloadController) {
      downloadController.abort();
      return snapshot();
    }
    return snapshot();
  }

  async function install() {
    if (!state.downloadedPath || !fs.existsSync(state.downloadedPath)) {
      throw Error("尚未下载可用的更新安装包");
    }
    if (downloadsDir) {
      const realDest = fs.realpathSync(state.downloadedPath);
      const realRoot = fs.realpathSync(downloadsDir);
      if (!realDest.startsWith(realRoot + path.sep)) throw Error("更新文件路径异常");
    }
    if (state.asset?.sha256) {
      const digest = await hashFileSha256(state.downloadedPath);
      if (digest !== state.asset.sha256) {
        try { fs.rmSync(state.downloadedPath, { force: true }); } catch {}
        updateState({ status: "available", downloadedPath: "", downloadedSha256: "" });
        throw Error("安装包校验摘要发生变化，请重新下载");
      }
    }
    if (typeof openPath !== "function") throw Error("当前环境不支持直接拉起安装程序");
    const errText = await openPath(state.downloadedPath);
    if (errText) throw Error(`无法启动安装程序：${errText}`);
    return { ok: true, path: state.downloadedPath };
  }

  function reveal() {
    if (!state.downloadedPath || !fs.existsSync(state.downloadedPath)) {
      throw Error("尚未找到已下载的安装包");
    }
    if (typeof showItemInFolder === "function") showItemInFolder(state.downloadedPath);
    return { ok: true, path: state.downloadedPath };
  }

  async function openRelease() {
    const target = state.latest?.releaseUrl || identity.releaseUrl;
    const validated = assertTrustedUrl(target, identity.allowedHosts);
    if (typeof openExternal !== "function") throw Error("当前环境不支持打开外部链接");
    await openExternal(validated.href);
    return { ok: true, url: validated.href };
  }

  function setAutoCheck(enabled) {
    prefs.autoCheck = Boolean(enabled);
    savePrefs();
    return updateState({ autoCheck: prefs.autoCheck });
  }

  function dismiss(version) {
    prefs.dismissedVersion = String(version || state.latest?.version || "").trim();
    savePrefs();
    return updateState({ dismissedVersion: prefs.dismissedVersion });
  }

  function scheduleStartupCheck(delayMs = 8000) {
    if (
      process.env.HARNESS_TEST_ROOT ||
      process.env.MODOT_DISABLE_UPDATE_CHECK === "1" ||
      !prefs.autoCheck
    ) {
      return;
    }
    clearTimeout(startupTimer);
    startupTimer = setTimeout(() => {
      startupTimer = null;
      void check({ manual: false });
    }, delayMs);
    if (typeof startupTimer.unref === "function") startupTimer.unref();
  }

  function dispose() {
    if (startupTimer) {
      clearTimeout(startupTimer);
      startupTimer = null;
    }
    if (downloadController) {
      downloadController.abort();
      downloadController = null;
    }
  }

  async function handleCommand(command) {
    const cmd = command && typeof command === "object" ? command : {};
    switch (cmd.action) {
      case "status":
        return snapshot();
      case "check":
        return check({ manual: true });
      case "download":
        return download();
      case "cancel-download":
        return cancelDownload();
      case "install":
        return install();
      case "reveal":
        return reveal();
      case "open-release":
        return openRelease();
      case "set-auto-check":
        return setAutoCheck(cmd.enabled);
      case "dismiss":
        return dismiss(cmd.version);
      default:
        throw Error("未知的更新命令");
    }
  }

  return {
    identity,
    status: snapshot,
    check,
    download,
    cancelDownload,
    install,
    reveal,
    openRelease,
    setAutoCheck,
    dismiss,
    scheduleStartupCheck,
    handleCommand,
    dispose,
  };
}

module.exports = {
  DEFAULT_REPO,
  DEFAULT_PAGES_BASE,
  DEFAULT_ALLOWED_HOSTS,
  defaultUpdateConfig,
  resolveProductIdentity,
  parseSemver,
  compareSemver,
  assertTrustedUrl,
  validateManifest,
  extractTagVersionForChannel,
  parseSha256Sums,
  createUpdater,
};
